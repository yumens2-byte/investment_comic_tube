"""YouTube 운영 브릿지 — 재생목록 4종 · 썸네일 · 고정댓글 CTA · 주간 Analytics (수동 전용, 신규).

역할
    기존 운영 코드(`src/publisher.py` · `scripts/bullbear_publish.py` · `scripts/collect_performance.py`)를
    한 줄도 수정하지 않고, 이미 업로드된 영상과 앞으로의 시리즈 영상에 "기초 체력" 세팅을 채운다.

    1. probe            현재 refresh token 의 실제 부여 스코프(tokeninfo) · 채널 휴대전화 인증 상태
                        (channels.list status.longUploadsStatus) · 업로드 재생목록 ID 를 읽기 전용으로 점검.
    2. playlists        재생목록 4종(황소 vs 곰 / 70초 데일리 시황 / 시장 코믹스 / 롱폼 분석)을 제목 기준으로
                        찾아 없으면 만든다(playlists.insert, youtube.force-ssl). 멱등.
    3. add-to-playlist  영상 1개 이상을 시리즈 재생목록에 추가한다(playlistItems.insert). 이미 있으면 건너뜀.
    4. set-thumbnail    영상에 커스텀 썸네일을 설정한다(thumbnails.set). 16:9 · 1280x720 이상 · 2MB 이하 검증.
    5. comment          시리즈 표준 CTA 댓글을 단다(commentThreads.insert). 같은 문안이 이미 있으면 건너뜀.
                        ※ YouTube Data API 는 댓글 "고정"을 지원하지 않는다 — 고정은 YouTube Studio 에서 1탭.
    6. sync             시리즈 하나를 지정해 "재생목록 추가 → 썸네일 → CTA 댓글"을 영상 여러 개에 일괄 적용.
    7. analytics        YouTube Analytics API(v2) 주간 리포트 — 채널 합계·일별·상위 영상(조회수·시청시간·
                        지속률·구독 증감)을 JSON 아티팩트와 step summary 로 남긴다(읽기 전용).

안전 원칙
    - workflow_dispatch 전용(스케줄·push 트리거 없음). dry_run=true 면 쓰기 호출 0회.
    - 새 Secret 없음. 기존 `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` / `YOUTUBE_REFRESH_TOKEN` 만 사용.
    - 토큰 값·access token 은 어떤 출력·아티팩트에도 남기지 않는다.
    - 같은 작업을 두 번 실행해도 중복 재생목록 항목·중복 댓글이 생기지 않도록 먼저 조회한다.
    - 403 이 스코프 부족인지 채널 휴대전화 인증 때문인지 구분해 안내한다.

종료 코드
    0 성공 / 1 기타 오류 / 2 입력·차단(검증 실패) / 4 권한·동의 필요(스코프 부족 또는 채널 휴대전화 인증)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "1.0.0"

KST = ZoneInfo("Asia/Seoul")
TOKEN_URI = "https://oauth2.googleapis.com/token"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_PERMISSION = 4

SCOPE_UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
SCOPE_FORCE_SSL = "https://www.googleapis.com/auth/youtube.force-ssl"
SCOPE_ANALYTICS = "https://www.googleapis.com/auth/yt-analytics.readonly"

DEFAULT_ARTIFACT_DIR = "artifacts/youtube_ops"
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
MIN_THUMBNAIL_WIDTH = 1280
MIN_THUMBNAIL_HEIGHT = 720

# ---------------------------------------------------------------------------
# 재생목록 4종 설계 (제목은 "제목 일치" 로 찾는다 — 바꾸면 새 재생목록이 생긴다)
# marketcomic 은 기존 운영 재생목록 제목을 그대로 쓴다. src/publisher.py 의
# PLAYLIST_TITLE 기본값(EDT_UNIVERSE_INVEST_AREA99)과 같아야 일간 라인이 같은 곳에 쌓인다.
# ---------------------------------------------------------------------------
PLAYLISTS = {
    "bullbear": {
        "title": "🐂 황소 vs 곰 | 미장 데일리 쇼츠",
        "description": (
            "매일 아침 9시, 어제 미국장의 승자는 황소인가 곰인가.\n"
            "황소 vs 곰 17초 전투 쇼츠를 한곳에 모았습니다.\n"
            "미국장이 열린 다음 날 아침 9시(KST)에 새 편이 올라옵니다.\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
        "privacy": "public",
    },
    "marketbrief": {
        "title": "📈 70초 데일리 시황 | 오늘 미장 3줄",
        "description": (
            "매일 아침 70초, 오늘 미국장을 3줄로 끝내는 데일리 시황 쇼츠 모음.\n"
            "S&P 500 · 나스닥 · VIX · 금리, 꼭 봐야 할 숫자만 빠르게.\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
        "privacy": "public",
    },
    "marketcomic": {
        "title": "EDT_UNIVERSE_INVEST_AREA99",
        "description": (
            "미국 시장 지표를 히어로 전투 코믹으로 풀어내는 EDT 투자코믹 시리즈.\n"
            "매일 오전 10시 17분(KST) 업로드.\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
        "privacy": "public",
    },
    "longform": {
        "title": "📊 롱폼 분석 | 미장 깊이보기",
        "description": (
            "미국장을 깊이 들여다보는 롱폼 분석 영상 모음.\n"
            "하루의 숫자 뒤에 있는 이유를 설명합니다.\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
        "privacy": "public",
    },
}

# 설명란·고정댓글 표준 CTA 문안. {playlist_url} 이 없으면 재생목록 이름으로 안내한다.
CTA_PRESETS = {
    "bullbear": {
        "comment": (
            "🐂 황소가 오늘 미장을 이겼습니다.\n"
            "다음 편은 내일 아침 9시! 구독하고 내일 결과를 가장 먼저 확인하세요.\n"
            "▶ 전편 모아보기: {playlist_url}"
        ),
        "comment_no_url": "▶ 전편은 채널 재생목록 「{playlist_title}」에서 모아볼 수 있습니다.",
        "description_footer": (
            "▶ 황소 vs 곰 시리즈 전편 보기: {playlist_url}\n"
            "⏰ 매일 아침 9시(KST) 새 전투 공개 · 구독하고 놓치지 마세요\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
    },
    "marketbrief": {
        "comment": (
            "오늘 미장 3줄 요약 끝! 내일 아침도 70초로 만나요.\n"
            "구독하면 내일 시황도 바로 알려드립니다.\n"
            "▶ 지난 시황 모아보기: {playlist_url}"
        ),
        "comment_no_url": "▶ 지난 시황은 채널 재생목록 「{playlist_title}」에서 모아볼 수 있습니다.",
        "description_footer": (
            "▶ 70초 데일리 시황 전편 보기: {playlist_url}\n"
            "⏰ 매일 아침 70초 · 구독하고 오늘 미장을 놓치지 마세요\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
    },
    "marketcomic": {
        "comment": (
            "오늘의 시장 히어로, 어떠셨나요? 내일 편도 기대해 주세요.\n"
            "구독하고 전편을 재생목록에서 이어 보세요.\n"
            "▶ 전편 모아보기: {playlist_url}"
        ),
        "comment_no_url": "▶ 전편은 채널 재생목록 「{playlist_title}」에서 이어 볼 수 있습니다.",
        "description_footer": (
            "▶ EDT 투자코믹 전편 보기: {playlist_url}\n"
            "⏰ 매일 오전 10시 17분(KST) 새 편 공개 · 구독하고 놓치지 마세요\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
    },
    "longform": {
        "comment": (
            "끝까지 봐 주셔서 감사합니다.\n"
            "구독하고 다음 분석 영상도 가장 먼저 받아 보세요.\n"
            "▶ 분석 시리즈 전편 보기: {playlist_url}"
        ),
        "comment_no_url": "▶ 분석 시리즈는 채널 재생목록 「{playlist_title}」에서 이어 볼 수 있습니다.",
        "description_footer": (
            "▶ 미장 깊이보기 전편 보기: {playlist_url}\n"
            "⏰ 구독하면 다음 분석 영상을 가장 먼저 받아 봅니다\n"
            "※ 투자 판단의 근거가 아닙니다."
        ),
    },
}

ANALYTICS_TOTAL_METRICS = (
    "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,"
    "subscribersGained,subscribersLost,likes,comments,shares"
)
ANALYTICS_DAILY_METRICS = "views,estimatedMinutesWatched,subscribersGained,subscribersLost"
ANALYTICS_VIDEO_METRICS = "views,estimatedMinutesWatched,averageViewPercentage,subscribersGained,subscribersLost"
TOP_VIDEOS = 10


class OpsError(RuntimeError):
    """입력 오류·검증 실패로 작업을 진행하지 않는다 (exit 2)."""


class PermissionRequired(RuntimeError):
    """토큰 스코프 부족 또는 채널 휴대전화 인증 필요 (exit 4)."""


# ---------------------------------------------------------------------------
# 자격증명 · 서비스
# ---------------------------------------------------------------------------
def _load_credentials(env: dict | None = None):
    env = os.environ if env is None else env
    client_id = env.get("YOUTUBE_CLIENT_ID")
    client_secret = env.get("YOUTUBE_CLIENT_SECRET")
    refresh_token = env.get("YOUTUBE_REFRESH_TOKEN")
    if not all([client_id, client_secret, refresh_token]):
        raise OpsError("YouTube 자격증명 누락(YOUTUBE_CLIENT_ID/SECRET/REFRESH_TOKEN)")
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    # scopes 를 넘기지 않는다 — 넘기면 갱신 요청에 그대로 실려 invalid_scope 로 실패한다.
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
    )
    try:
        creds.refresh(Request())
    except RefreshError as exc:
        if "invalid_grant" in str(exc).lower():
            raise PermissionRequired(
                "refresh token 이 만료·폐기됐습니다(invalid_grant). PC 에서 scripts/issue_youtube_token.py 로 "
                "재발급해 GitHub Secrets YOUTUBE_REFRESH_TOKEN 을 교체하세요."
            ) from exc
        raise
    return creds


def _youtube_service(creds):
    from googleapiclient.discovery import build

    return build("youtube", "v3", credentials=creds)


def _analytics_service(creds):
    from googleapiclient.discovery import build

    return build("youtubeAnalytics", "v2", credentials=creds)


def _http_status(exc) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _http_body(exc) -> str:
    content = getattr(exc, "content", None)
    if isinstance(content, bytes):
        try:
            return content.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return str(exc)
    return str(exc)


def _raise_for_google(exc, *, action: str) -> None:
    """Google API 예외를 사람이 읽을 수 있는 OpsError/PermissionRequired 로 변환한다."""
    status = _http_status(exc)
    body = _http_body(exc)
    low = body.lower()
    if status == 403 and "thumbnails" in low and "custom video thumbnails" in low:
        raise PermissionRequired(
            "썸네일 403: 토큰 스코프 문제가 아니라 채널 휴대전화 인증이 필요합니다 "
            "(The authenticated user doesn't have permissions to upload and set custom video thumbnails). "
            "YouTube Studio → https://www.youtube.com/verify 에서 '투자히어로 EDTUnivers' 채널을 "
            "휴대전화로 인증한 뒤 다시 실행하세요."
        ) from exc
    if status == 403 and (
        "insufficient authentication scopes" in low
        or "insufficientpermissions" in low
        or "insufficient permissions" in low
    ):
        raise PermissionRequired(
            f"{action}: 토큰 스코프가 부족합니다(HTTP 403). PC 에서 scripts/issue_youtube_token.py 로 "
            "재발급(youtube.force-ssl · yt-analytics.readonly 포함) 후 YOUTUBE_REFRESH_TOKEN 을 교체하세요."
        ) from exc
    if status == 401:
        raise PermissionRequired(
            f"{action}: 인증 실패(HTTP 401). YOUTUBE_REFRESH_TOKEN 재발급이 필요할 수 있습니다."
        ) from exc
    if status == 404:
        raise OpsError(f"{action}: 대상 없음(HTTP 404) — 영상·재생목록 ID 를 확인하세요.")
    if status == 403:
        raise OpsError(f"{action}: 요청 거부(HTTP 403). {body[:300]}")
    if status == 400:
        raise OpsError(f"{action}: 잘못된 요청(HTTP 400). {body[:300]}")
    raise OpsError(f"{action}: YouTube API 오류(HTTP {status}). {body[:300]}")


def _call(fn, *, action: str, retries: int = 2, sleep=time.sleep):
    """일시적 5xx·429 는 재시도하고, 실패는 _raise_for_google 로 변환한다."""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            status = _http_status(exc)
            if status in (429, 500, 502, 503, 504) and attempt < retries:
                attempt += 1
                sleep(2 * attempt)
                continue
            if status is None:
                raise
            _raise_for_google(exc, action=action)


# ---------------------------------------------------------------------------
# 1. probe
# ---------------------------------------------------------------------------
def fetch_token_scopes(access_token: str, *, session=None) -> list[str]:
    """access token 으로 OAuth tokeninfo 를 조회해 실제 부여 스코프 목록을 돌려준다."""
    getter = session.get if session is not None else __import__("requests").get
    resp = getter(TOKENINFO_URL, params={"access_token": access_token}, timeout=30)
    if getattr(resp, "status_code", 0) != 200:
        raise OpsError(f"tokeninfo 조회 실패(HTTP {getattr(resp, 'status_code', '?')})")
    data = resp.json()
    scopes = data.get("scope") or ""
    if isinstance(scopes, list):
        return [s for s in scopes if s]
    return [s for s in str(scopes).split() if s]


def interpret_channel_status(long_uploads_status: str | None) -> str:
    """channels.list status.longUploadsStatus → 운영자용 판정."""
    value = (long_uploads_status or "").strip().lower()
    if value == "allowed":
        return "verified — 커스텀 썸네일·장시간 업로드 가능"
    if value == "eligible":
        return "not_verified — 휴대전화 인증 전. thumbnails.set 이 403 이 된다 (https://www.youtube.com/verify)"
    if value == "disallowed":
        return "disallowed — YouTube 가 기능을 막은 상태 (YouTube 지원 필요)"
    return f"unknown({long_uploads_status})"


def probe(youtube, creds, *, tokeninfo_session=None) -> dict:
    scopes = fetch_token_scopes(creds.token, session=tokeninfo_session)
    resp = _call(
        lambda: youtube.channels().list(part="snippet,status,contentDetails,statistics", mine=True).execute(),
        action="probe channels.list",
    )
    items = resp.get("items") or []
    if not items:
        raise OpsError("channels.list 결과 0건 — 이 토큰의 Google 계정에 YouTube 채널이 없습니다")
    ch = items[0]
    snippet = ch.get("snippet") or {}
    status = ch.get("status") or {}
    stats = ch.get("statistics") or {}
    uploads = ((ch.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
    has_upload = SCOPE_UPLOAD in scopes
    has_force_ssl = SCOPE_FORCE_SSL in scopes
    has_analytics = SCOPE_ANALYTICS in scopes
    return {
        "version": VERSION,
        "channel": {
            "title": snippet.get("title"),
            "id_masked": (ch.get("id") or "")[:4] + "***" if ch.get("id") else None,
            "long_uploads_status": status.get("longUploadsStatus"),
            "long_uploads_verdict": interpret_channel_status(status.get("longUploadsStatus")),
            "privacy_status": status.get("privacyStatus"),
            "is_linked": status.get("isLinked"),
            "uploads_playlist_id": uploads,
            "subscriber_count": stats.get("subscriberCount"),
            "view_count": stats.get("viewCount"),
            "video_count": stats.get("videoCount"),
        },
        "scopes": scopes,
        "capabilities": {
            "upload": has_upload,
            "force_ssl__playlist_thumbnail_comment_read": has_force_ssl,
            "analytics_readonly__weekly_report": has_analytics,
        },
    }


def probe_summary_lines(result: dict) -> list[str]:
    ch = result["channel"]
    caps = result["capabilities"]
    mark = lambda ok: "✅" if ok else "❌"  # noqa: E731
    return [
        f"### YouTube Ops Probe v{result['version']}",
        f"- 채널: {ch.get('title')} ({ch.get('id_masked')})",
        f"- 구독자 {ch.get('subscriber_count')} · 영상 {ch.get('video_count')} · 누적 조회 {ch.get('view_count')}",
        f"- 채널 인증(longUploadsStatus): `{ch.get('long_uploads_status')}` → {ch.get('long_uploads_verdict')}",
        f"- 업로드 재생목록(uploads): `{ch.get('uploads_playlist_id')}`",
        f"- {mark(caps['upload'])} youtube.upload (업로드)",
        f"- {mark(caps['force_ssl__playlist_thumbnail_comment_read'])} youtube.force-ssl (재생목록·댓글·조회·썸네일)",
        f"- {mark(caps['analytics_readonly__weekly_report'])} yt-analytics.readonly (주간 Analytics 리포트)",
    ]


# ---------------------------------------------------------------------------
# 2. playlists
# ---------------------------------------------------------------------------
def playlist_url(playlist_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def list_my_playlists(youtube) -> dict[str, dict]:
    """내 채널의 재생목록을 제목 → {id,title} 로 돌려준다(페이지네이션)."""
    found: dict[str, dict] = {}
    page_token = None
    while True:
        kwargs = {"part": "snippet,status", "mine": True, "maxResults": 50}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = _call(lambda k=kwargs: youtube.playlists().list(**k).execute(), action="playlists.list")
        for item in resp.get("items") or []:
            title = ((item.get("snippet") or {}).get("title")) or ""
            found[title] = {"id": item.get("id"), "title": title}
        page_token = resp.get("nextPageToken")
        if not page_token:
            return found


def validate_slug(slug: str) -> dict:
    if slug not in PLAYLISTS:
        raise OpsError(f"알 수 없는 시리즈 '{slug}' — 가능: {', '.join(PLAYLISTS)}")
    return PLAYLISTS[slug]


def ensure_playlist(youtube, slug: str, *, existing: dict[str, dict] | None = None, dry_run: bool = False) -> dict:
    """시리즈 재생목록을 제목 일치로 찾고, 없으면 만든다. 반환 {slug,id,title,url,status}."""
    spec = validate_slug(slug)
    title = spec["title"]
    existing = list_my_playlists(youtube) if existing is None else existing
    hit = existing.get(title)
    if hit and hit.get("id"):
        return {"slug": slug, "id": hit["id"], "title": title, "url": playlist_url(hit["id"]), "status": "exists"}
    if dry_run:
        return {"slug": slug, "id": None, "title": title, "url": None, "status": "would_create"}
    body = {
        "snippet": {"title": title, "description": spec["description"]},
        "status": {"privacyStatus": spec.get("privacy", "public")},
    }
    created = _call(lambda: youtube.playlists().insert(part="snippet,status", body=body).execute(),
                    action=f"playlists.insert[{slug}]")
    pid = created.get("id")
    if not pid:
        raise OpsError(f"playlists.insert[{slug}] 응답에 id 가 없습니다")
    return {"slug": slug, "id": pid, "title": title, "url": playlist_url(pid), "status": "created"}


def ensure_all_playlists(youtube, *, dry_run: bool = False) -> list[dict]:
    existing = list_my_playlists(youtube)
    out = []
    for slug in PLAYLISTS:
        row = ensure_playlist(youtube, slug, existing=existing, dry_run=dry_run)
        out.append(row)
        if row["id"]:
            existing[row["title"]] = {"id": row["id"], "title": row["title"]}
    return out


# ---------------------------------------------------------------------------
# 3. add-to-playlist
# ---------------------------------------------------------------------------
def add_video_to_playlist(youtube, playlist_id: str, video_id: str, *, dry_run: bool = False) -> str:
    """이미 있으면 'already', 새로 넣으면 'added', dry_run 이면 'would_add'."""
    resp = _call(
        lambda: youtube.playlistItems().list(
            part="id", playlistId=playlist_id, videoId=video_id, maxResults=1
        ).execute(),
        action="playlistItems.list",
    )
    if resp.get("items"):
        return "already"
    if dry_run:
        return "would_add"
    body = {"snippet": {"playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
    _call(lambda: youtube.playlistItems().insert(part="snippet", body=body).execute(),
          action="playlistItems.insert")
    return "added"


# ---------------------------------------------------------------------------
# 4. set-thumbnail
# ---------------------------------------------------------------------------
def validate_thumbnail_file(path: str | Path) -> Path:
    """썸네일 규격 검증: JPEG/PNG · 16:9 · 1280x720 이상 · 2MB 이하."""
    p = Path(path)
    if not p.exists():
        raise OpsError(f"썸네일 파일이 없습니다: {p}")
    size = p.stat().st_size
    if size > MAX_THUMBNAIL_BYTES:
        raise OpsError(f"썸네일이 2MB 상한을 넘습니다 ({size:,} bytes)")
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        Image = None  # type: ignore
    if Image is not None:
        try:
            with Image.open(p) as im:
                fmt, (w, h) = im.format, im.size
        except Exception as exc:  # noqa: BLE001
            raise OpsError(f"썸네일 이미지를 열 수 없습니다: {type(exc).__name__}") from exc
        if fmt not in ("JPEG", "PNG"):
            raise OpsError(f"썸네일 형식은 JPEG/PNG 만 허용합니다 (현재 {fmt})")
        if w < MIN_THUMBNAIL_WIDTH or h < MIN_THUMBNAIL_HEIGHT:
            raise OpsError(f"썸네일 해상도가 낮습니다 ({w}x{h}) — {MIN_THUMBNAIL_WIDTH}x{MIN_THUMBNAIL_HEIGHT} 이상 필요")
        if abs((w / h) - (16 / 9)) > 0.02:
            raise OpsError(f"썸네일이 16:9 가 아닙니다 ({w}x{h})")
    return p


def download_thumbnail(url: str, dest_dir: str | Path, *, session=None) -> Path:
    if not str(url).startswith("https://"):
        raise OpsError("thumbnail_url 은 https:// 여야 합니다")
    getter = session.get if session is not None else __import__("requests").get
    resp = getter(url, timeout=60, allow_redirects=True)
    if getattr(resp, "status_code", 0) != 200:
        raise OpsError(f"썸네일 다운로드 실패(HTTP {getattr(resp, 'status_code', '?')})")
    content = resp.content
    if len(content) > MAX_THUMBNAIL_BYTES:
        raise OpsError("내려받은 썸네일이 2MB 상한을 넘습니다")
    suffix = ".png" if url.lower().split("?")[0].endswith(".png") else ".jpg"
    dest = Path(dest_dir) / f"thumbnail{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    return dest


def set_thumbnail(youtube, video_id: str, image_path: str | Path, *, media_factory=None, dry_run: bool = False) -> dict:
    """영상 썸네일 설정. 성공 시 {'status':'set'}, dry_run {'status':'would_set'}."""
    from googleapiclient.http import MediaFileUpload

    path = validate_thumbnail_file(image_path)
    if dry_run:
        return {"status": "would_set", "video_id": video_id, "file": path.name}
    mimetype = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    factory = media_factory or MediaFileUpload
    media = factory(str(path), mimetype=mimetype, resumable=False)

    def _do():
        try:
            return youtube.thumbnails().set(videoId=video_id, media_body=media).execute()
        except Exception as exc:  # noqa: BLE001
            status = _http_status(exc)
            body = _http_body(exc).lower()
            if status == 403 and "custom video thumbnails" in body:
                raise PermissionRequired(
                    f"썸네일 403({video_id}): 토큰 스코프가 아니라 채널 휴대전화 인증 문제입니다. "
                    "YouTube Studio → https://www.youtube.com/verify 에서 '투자히어로 EDTUnivers' 채널을 "
                    "휴대전화 인증한 뒤 다시 실행하세요."
                ) from exc
            raise

    result = _call(_do, action="thumbnails.set")
    return {"status": "set", "video_id": video_id, "file": path.name, "response_has_items": bool(result)}


# ---------------------------------------------------------------------------
# 5. comment
# ---------------------------------------------------------------------------
def build_comment_text(slug: str, playlist_url_value: str | None = None) -> str:
    spec = validate_slug(slug)
    preset = CTA_PRESETS[slug]
    url = (playlist_url_value or "").strip()
    if url:
        return preset["comment"].format(playlist_url=url)
    line = preset["comment_no_url"].format(playlist_title=spec["title"])
    # "{playlist_url}" 줄을 재생목록 이름 안내로 바꾼다.
    body = preset["comment"].rsplit("\n", 1)[0]
    return body + "\n" + line


def build_description_footer(slug: str, playlist_url_value: str | None = None) -> str:
    validate_slug(slug)
    footer = CTA_PRESETS[slug]["description_footer"]
    if playlist_url_value:
        return footer.format(playlist_url=playlist_url_value)
    return footer.format(playlist_url="[재생목록 생성 후 URL 입력]")


def list_top_level_comments(youtube, video_id: str) -> list[str]:
    texts: list[str] = []
    page_token = None
    while True:
        kwargs = {"part": "snippet", "videoId": video_id, "maxResults": 100, "textFormat": "plainText"}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = _call(lambda k=kwargs: youtube.commentThreads().list(**k).execute(), action="commentThreads.list")
        for item in resp.get("items") or []:
            top = (((item.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {})
            text = top.get("textOriginal") or top.get("textDisplay") or ""
            texts.append(text)
        page_token = resp.get("nextPageToken")
        if not page_token:
            return texts


def normalize_comment(text: str) -> str:
    return " ".join((text or "").split())


def insert_comment(youtube, video_id: str, text: str, *, dry_run: bool = False) -> dict:
    """최상위 댓글 작성. 같은 문안이 이미 있으면 'already' (중복 방지)."""
    text = (text or "").strip()
    if not text:
        raise OpsError("댓글 문안이 비었습니다")
    if len(text) > 10000:
        raise OpsError("댓글 문안이 YouTube 상한(10,000자)을 넘습니다")
    existing = list_top_level_comments(youtube, video_id)
    target = normalize_comment(text)
    if any(normalize_comment(t) == target for t in existing):
        return {"status": "already", "video_id": video_id}
    if dry_run:
        return {"status": "would_comment", "video_id": video_id}
    body = {
        "snippet": {
            "videoId": video_id,
            "topLevelComment": {"snippet": {"textOriginal": text}},
        }
    }
    try:
        resp = youtube.commentThreads().insert(part="snippet", body=body).execute()
    except Exception as exc:  # noqa: BLE001
        status = _http_status(exc)
        body_text = _http_body(exc).lower()
        if status == 403 and "commentsdisabled" in body_text:
            raise OpsError(f"댓글이 비활성화된 영상입니다({video_id})") from exc
        if status is None:
            raise
        _raise_for_google(exc, action="commentThreads.insert")
        resp = {}
    comment_id = (((resp.get("snippet") or {}).get("topLevelComment") or {}).get("id")) if resp else None
    return {"status": "inserted", "video_id": video_id, "comment_id": comment_id,
            "pin_note": "API 는 고정 미지원 — YouTube Studio 앱에서 1탭 고정"}


# ---------------------------------------------------------------------------
# 6. sync
# ---------------------------------------------------------------------------
def parse_video_ids(raw: str | None) -> list[str]:
    ids = []
    for token in str(raw or "").replace("\n", ",").split(","):
        t = token.strip()
        if t and t not in ids:
            if not (3 <= len(t) <= 64) or any(
                c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for c in t
            ):
                raise OpsError(f"video_id 형식이 올바르지 않습니다: {t!r}")
            ids.append(t)
    if not ids:
        raise OpsError("video_id 가 필요합니다 (쉼표로 구분)")
    return ids


def sync_series(
    youtube,
    *,
    series: str,
    video_ids: list[str],
    thumbnail_path: str | Path | None = None,
    with_comment: bool = False,
    playlist_url_value: str | None = None,
    dry_run: bool = False,
    media_factory=None,
) -> dict:
    """시리즈 하나에 대해 재생목록 추가 → (썸네일) → (CTA 댓글) 을 영상별로 일괄 적용."""
    validate_slug(series)
    existing = list_my_playlists(youtube)
    pl = ensure_playlist(youtube, series, existing=existing, dry_run=dry_run)
    pl_url = pl.get("url") or playlist_url_value
    comment_text = build_comment_text(series, pl_url) if with_comment else None
    ids = []
    rows = []
    try:
        for vid in video_ids:
            row = {"video_id": vid}
            row["playlist"] = add_video_to_playlist(youtube, pl["id"], vid, dry_run=dry_run) if pl["id"] \
                else "would_add"
            if thumbnail_path:
                row["thumbnail"] = set_thumbnail(
                    youtube, vid, thumbnail_path, media_factory=media_factory, dry_run=dry_run
                )["status"]
            if with_comment and comment_text:
                row["comment"] = insert_comment(youtube, vid, comment_text, dry_run=dry_run)
            rows.append(row)
            ids.append(vid)
    except PermissionRequired as exc:
        # 일부 성공 후 권한 문제로 멈춘 경우에도 무엇이 끝났는지 남긴다.
        exc.partial_rows = rows  # type: ignore[attr-defined]
        raise
    return {
        "version": VERSION,
        "action": "sync",
        "series": series,
        "playlist": {"id": pl["id"], "title": pl["title"], "url": pl_url, "status": pl["status"]},
        "comment_text": comment_text,
        "dry_run": dry_run,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# 7. analytics
# ---------------------------------------------------------------------------
def resolve_window(*, days: int = 7, start_date: str | None = None, end_date: str | None = None,
                   today_kst: date | None = None) -> tuple[str, str]:
    today = today_kst or datetime.now(KST).date()
    if start_date or end_date:
        if not (start_date and end_date):
            raise OpsError("start_date 와 end_date 는 함께 지정해야 합니다")
        try:
            s = date.fromisoformat(start_date)
            e = date.fromisoformat(end_date)
        except ValueError as exc:
            raise OpsError("날짜는 YYYY-MM-DD 형식이어야 합니다") from exc
        if s > e:
            raise OpsError("start_date 가 end_date 보다 늦습니다")
        if e > today:
            raise OpsError("end_date 가 오늘 이후입니다")
        return s.isoformat(), e.isoformat()
    if days < 1 or days > 365:
        raise OpsError("days 는 1~365 사이여야 합니다")
    e = today - timedelta(days=1)  # 어제(KST)까지 — 당일은 집계가 불완전
    s = e - timedelta(days=days - 1)
    return s.isoformat(), e.isoformat()


def _rows_to_dicts(resp: dict) -> list[dict]:
    headers = [h.get("name") for h in (resp.get("columnHeaders") or [])]
    out = []
    for row in resp.get("rows") or []:
        out.append({headers[i]: row[i] for i in range(min(len(headers), len(row)))})
    return out


def _analytics_query(analytics, **kwargs) -> dict:
    base = {"ids": "channel==MINE"}
    base.update({k: v for k, v in kwargs.items() if v is not None})
    return _call(lambda: analytics.reports().query(**base).execute(), action="youtubeAnalytics.reports.query")


def collect_weekly_analytics(
    analytics,
    youtube,
    *,
    days: int = 7,
    start_date: str | None = None,
    end_date: str | None = None,
    today_kst: date | None = None,
) -> dict:
    start, end = resolve_window(days=days, start_date=start_date, end_date=end_date, today_kst=today_kst)
    total_resp = _analytics_query(
        analytics, startDate=start, endDate=end, metrics=ANALYTICS_TOTAL_METRICS
    )
    daily_resp = _analytics_query(
        analytics, startDate=start, endDate=end, metrics=ANALYTICS_DAILY_METRICS, dimensions="day",
        sort="day",
    )
    videos_resp = _analytics_query(
        analytics, startDate=start, endDate=end, metrics=ANALYTICS_VIDEO_METRICS, dimensions="video",
        sort="-views", maxResults=TOP_VIDEOS,
    )
    total_rows = _rows_to_dicts(total_resp)
    totals = total_rows[0] if total_rows else {}
    daily = _rows_to_dicts(daily_resp)
    videos = _rows_to_dicts(videos_resp)

    # 영상 제목 보강 (실패해도 리포트는 유지)
    titles: dict[str, str] = {}
    ids = [v.get("video") for v in videos if v.get("video")]
    if ids:
        try:
            vr = _call(lambda: youtube.videos().list(part="snippet", id=",".join(ids[:50])).execute(),
                       action="videos.list")
            for item in vr.get("items") or []:
                titles[item.get("id")] = (item.get("snippet") or {}).get("title") or ""
        except Exception:  # noqa: BLE001
            titles = {}

    channel_stats = {}
    try:
        cr = _call(lambda: youtube.channels().list(part="statistics", mine=True).execute(), action="channels.list")
        items = cr.get("items") or []
        if items:
            channel_stats = items[0].get("statistics") or {}
    except Exception:  # noqa: BLE001
        channel_stats = {}

    for v in videos:
        v["title"] = titles.get(v.get("video"), "")

    return {
        "version": VERSION,
        "action": "analytics",
        "start_date": start,
        "end_date": end,
        "days": (date.fromisoformat(end) - date.fromisoformat(start)).days + 1,
        "totals": totals,
        "daily": daily,
        "top_videos": videos,
        "channel_statistics": {
            k: channel_stats.get(k) for k in ("subscriberCount", "viewCount", "videoCount") if k in channel_stats
        },
    }


def _fmt_int(v) -> str:
    try:
        return f"{int(round(float(v))):,}"
    except (TypeError, ValueError):
        return "-"


def _fmt_float(v, digits: int = 1) -> str:
    try:
        return f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def analytics_summary_lines(result: dict) -> list[str]:
    t = result["totals"]
    seen = int(t.get("views") or 0)
    gained = int(t.get("subscribersGained") or 0)
    lost = int(t.get("subscribersLost") or 0)
    lines = [
        f"### YouTube 주간 Analytics ({result['start_date']} ~ {result['end_date']}, {result['days']}일 · KST)",
        f"- 조회수: {_fmt_int(t.get('views'))}",
        f"- 시청 시간: {_fmt_float(t.get('estimatedMinutesWatched'))}분",
        f"- 평균 시청 지속률: {_fmt_float(t.get('averageViewPercentage'))}% · 평균 시청 시간 {_fmt_float(t.get('averageViewDuration'), 0)}초",
        f"- 구독자: +{_fmt_int(gained)} / -{_fmt_int(lost)} (순증 {gained - lost:+d})",
        f"- 좋아요 {_fmt_int(t.get('likes'))} · 댓글 {_fmt_int(t.get('comments'))} · 공유 {_fmt_int(t.get('shares'))}",
    ]
    cs = result.get("channel_statistics") or {}
    if cs:
        lines.append(
            f"- 채널 누적: 구독자 {_fmt_int(cs.get('subscriberCount'))} · 영상 {_fmt_int(cs.get('videoCount'))} · 조회 {_fmt_int(cs.get('viewCount'))}"
        )
    if result.get("daily"):
        lines.append("")
        lines.append("| 날짜 | 조회수 | 시청(분) | 구독 + | 구독 − |")
        lines.append("|---|---:|---:|---:|---:|")
        for d in result["daily"]:
            lines.append(
                f"| {d.get('day')} | {_fmt_int(d.get('views'))} | {_fmt_float(d.get('estimatedMinutesWatched'))} | "
                f"{_fmt_int(d.get('subscribersGained'))} | {_fmt_int(d.get('subscribersLost'))} |"
            )
    if result.get("top_videos"):
        lines.append("")
        lines.append("| # | 제목 | 조회수 | 시청(분) | 지속률 | 구독 순증 |")
        lines.append("|---|---|---:|---:|---:|---:|")
        for i, v in enumerate(result["top_videos"], 1):
            net = int(v.get("subscribersGained") or 0) - int(v.get("subscribersLost") or 0)
            title = (v.get("title") or v.get("video") or "").replace("|", "｜")[:60]
            lines.append(
                f"| {i} | {title} | {_fmt_int(v.get('views'))} | {_fmt_float(v.get('estimatedMinutesWatched'))} | "
                f"{_fmt_float(v.get('averageViewPercentage'))}% | {net:+d} |"
            )
    if not seen:
        lines.append("")
        lines.append("- 조회수 0 — 기간에 공개 영상이 없거나 Analytics 집계 지연(보통 24~72시간) 상태입니다.")
    return lines


# ---------------------------------------------------------------------------
# 출력 헬퍼
# ---------------------------------------------------------------------------
def write_json_artifact(path: str | Path, payload: dict) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def emit_summary(lines: list[str], env: dict | None = None) -> None:
    env = os.environ if env is None else env
    path = env.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)


def _write_github_outputs(values: dict, env: dict | None = None) -> None:
    env = os.environ if env is None else env
    path = env.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for k, v in values.items():
            fh.write(f"{k}={v}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="YouTube 운영 브릿지 — 재생목록·썸네일·댓글·주간 Analytics")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="action", required=True)

    sub.add_parser("probe", help="토큰 스코프·채널 인증 상태 점검")

    sp = sub.add_parser("playlists", help="재생목록 4종 멱등 생성")
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("add-to-playlist", help="영상 → 시리즈 재생목록")
    sp.add_argument("--series", required=True)
    sp.add_argument("--video-ids", required=True)
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("set-thumbnail", help="영상 썸네일 설정")
    sp.add_argument("--video-ids", required=True)
    sp.add_argument("--thumbnail-url", default="")
    sp.add_argument("--thumbnail-path", default="")
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("comment", help="시리즈 표준 CTA 댓글")
    sp.add_argument("--series", required=True)
    sp.add_argument("--video-ids", required=True)
    sp.add_argument("--playlist-url", default="")
    sp.add_argument("--text", default="", help="직접 문안(있으면 preset 대신 사용)")
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("sync", help="재생목록+썸네일+댓글 일괄 적용")
    sp.add_argument("--series", required=True)
    sp.add_argument("--video-ids", required=True)
    sp.add_argument("--playlist-url", default="")
    sp.add_argument("--thumbnail-url", default="")
    sp.add_argument("--thumbnail-path", default="")
    sp.add_argument("--with-comment", action="store_true")
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("analytics", help="주간 Analytics 리포트")
    sp.add_argument("--days", type=int, default=7)
    sp.add_argument("--start-date", default="")
    sp.add_argument("--end-date", default="")
    return p


def _resolve_thumbnail_file(args, artifact_dir: Path, session=None) -> str | None:
    if getattr(args, "thumbnail_path", ""):
        return validate_thumbnail_file(args.thumbnail_path).as_posix()
    if getattr(args, "thumbnail_url", ""):
        return download_thumbnail(args.thumbnail_url, artifact_dir / "dl", session=session).as_posix()
    return None


def run(args, *, creds=None, youtube=None, analytics=None, artifact_dir: Path | None = None,
        session=None, media_factory=None, env: dict | None = None) -> tuple[int, list[str]]:
    """action 실행. (종료코드, 요약 줄) 반환 — main 이 요약을 출력/기록한다."""
    artifact_dir = artifact_dir or Path(os.environ.get("YOUTUBE_OPS_ARTIFACT_DIR", DEFAULT_ARTIFACT_DIR))
    action = args.action

    if action == "probe":
        creds = creds or _load_credentials(env)
        youtube = youtube or _youtube_service(creds)
        result = probe(youtube, creds, tokeninfo_session=session)
        write_json_artifact(artifact_dir / "probe.json", result)
        return EXIT_OK, probe_summary_lines(result)

    if action == "playlists":
        youtube = youtube or _youtube_service(creds or _load_credentials(env))
        rows = ensure_all_playlists(youtube, dry_run=args.dry_run)
        write_json_artifact(artifact_dir / "playlists.json", {"version": VERSION, "playlists": rows})
        lines = [f"### YouTube 재생목록 4종 (dry_run={args.dry_run})", "", "| 시리즈 | 제목 | 상태 | URL |", "|---|---|---|---|"]
        for r in rows:
            lines.append(f"| {r['slug']} | {r['title']} | {r['status']} | {r['url'] or '-'} |")
        _write_github_outputs({f"{r['slug']}_playlist_url": r["url"] or "" for r in rows}, env)
        return EXIT_OK, lines

    if action == "add-to-playlist":
        youtube = youtube or _youtube_service(creds or _load_credentials(env))
        ids = parse_video_ids(args.video_ids)
        pl = ensure_playlist(youtube, args.series, dry_run=args.dry_run)
        rows = []
        for vid in ids:
            status = add_video_to_playlist(youtube, pl["id"], vid, dry_run=args.dry_run) if pl["id"] else "would_add"
            rows.append({"video_id": vid, "status": status})
        result = {"version": VERSION, "action": "add-to-playlist", "series": args.series, "playlist": pl,
                  "dry_run": args.dry_run, "rows": rows}
        write_json_artifact(artifact_dir / "add_to_playlist.json", result)
        lines = [f"### 재생목록 추가 — {args.series} ({pl['url'] or 'dry_run'})", ""] + \
                [f"- {r['video_id']}: {r['status']}" for r in rows]
        return EXIT_OK, lines

    if action == "set-thumbnail":
        youtube = youtube or _youtube_service(creds or _load_credentials(env))
        ids = parse_video_ids(args.video_ids)
        path = _resolve_thumbnail_file(args, artifact_dir, session=session)
        if not path:
            raise OpsError("thumbnail_url 또는 thumbnail_path 가 필요합니다")
        rows = [{"video_id": vid, **set_thumbnail(youtube, vid, path, media_factory=media_factory,
                                                  dry_run=args.dry_run)} for vid in ids]
        result = {"version": VERSION, "action": "set-thumbnail", "file": Path(path).name,
                  "dry_run": args.dry_run, "rows": rows}
        write_json_artifact(artifact_dir / "set_thumbnail.json", result)
        lines = [f"### 썸네일 설정 (dry_run={args.dry_run})", ""] + \
                [f"- {r['video_id']}: {r['status']}" for r in rows]
        return EXIT_OK, lines

    if action == "comment":
        youtube = youtube or _youtube_service(creds or _load_credentials(env))
        ids = parse_video_ids(args.video_ids)
        text = (args.text or "").strip() or build_comment_text(args.series, args.playlist_url or None)
        rows = [{"video_id": vid, **insert_comment(youtube, vid, text, dry_run=args.dry_run)} for vid in ids]
        result = {"version": VERSION, "action": "comment", "series": args.series, "text": text,
                  "dry_run": args.dry_run, "rows": rows}
        write_json_artifact(artifact_dir / "comment.json", result)
        lines = [f"### CTA 댓글 {'(dry_run)' if args.dry_run else ''}", f"- 문안: {text.splitlines()[0]} …", ""] + \
                [f"- {r['video_id']}: {r['status']}" for r in rows]
        if not args.dry_run:
            lines.append("- 참고: API 는 댓글 고정을 지원하지 않습니다 — YouTube Studio 앱에서 1탭 고정 필요")
        return EXIT_OK, lines

    if action == "sync":
        youtube = youtube or _youtube_service(creds or _load_credentials(env))
        ids = parse_video_ids(args.video_ids)
        path = _resolve_thumbnail_file(args, artifact_dir, session=session)
        result = sync_series(youtube, series=args.series, video_ids=ids, thumbnail_path=path,
                             with_comment=args.with_comment, playlist_url_value=args.playlist_url or None,
                             dry_run=args.dry_run, media_factory=media_factory)
        write_json_artifact(artifact_dir / "sync.json", result)
        lines = [f"### YouTube Ops Sync — {args.series} (dry_run={args.dry_run})",
                 f"- 재생목록: {result['playlist']['title']} → {result['playlist']['url'] or 'dry_run'} ({result['playlist']['status']})"]
        for r in result["rows"]:
            parts = [f"재생목록:{r.get('playlist')}"]
            if "thumbnail" in r:
                parts.append(f"썸네일:{r['thumbnail']}")
            if "comment" in r:
                parts.append(f"댓글:{r['comment']['status']}")
            lines.append(f"- {r['video_id']}: " + " · ".join(parts))
        return EXIT_OK, lines

    if action == "analytics":
        if youtube is None or analytics is None:
            creds = creds or _load_credentials(env)
            youtube = youtube or _youtube_service(creds)
            analytics = analytics or _analytics_service(creds)
        result = collect_weekly_analytics(
            analytics, youtube, days=args.days,
            start_date=args.start_date or None, end_date=args.end_date or None,
        )
        write_json_artifact(artifact_dir / "analytics_weekly.json", result)
        return EXIT_OK, analytics_summary_lines(result)

    raise OpsError(f"알 수 없는 action: {action}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        code, lines = run(args)
    except PermissionRequired as exc:
        rows = getattr(exc, "partial_rows", None)
        print(f"[permission_required] {exc}", file=sys.stderr)
        if rows:
            print("[partial] 이미 완료된 항목:", file=sys.stderr)
            for r in rows:
                print(f"  - {json.dumps(r, ensure_ascii=False)}", file=sys.stderr)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write(f"\n### ⚠️ YouTube 권한 필요\n- {exc}\n")
        return EXIT_PERMISSION
    except OpsError as exc:
        print(f"[blocked] {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    emit_summary(lines)
    return code


if __name__ == "__main__":
    sys.exit(main())
