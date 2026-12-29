"""황소 vs 곰 데일리 쇼츠 — Drive → YouTube 예약 발행 브릿지 (신규, 설계 v2.0 §6-1).

역할
    피클이 Drive `EDT_Shorts_Production/BullBear_Inbox/`에 올린 완성 mp4(file_id 또는 공개 URL)와
    meta.json(meta_id 또는 meta_json)을 내려받아, 기존 `YOUTUBE_REFRESH_TOKEN`(src.publisher
    .get_youtube_service, 무수정 재사용)으로 YouTube에 **private + publishAt 예약** 업로드만 한다.

안전장치 (설계 v2.0 §6-5)
    1. publishAt 누락·형식 오류·과거 시각 → 업로드 전 중단 (즉시 공개 사고 방지).
    2. 항상 privacyStatus=private 로만 넣는다. meta 가 public/unlisted 를 요청하면 중단.
    3. meta.sha256(필수)과 내려받은 mp4 의 SHA-256 이 다르면 중단. 50MB 상한 초과 시 중단.
    4. 같은 원장 키( run_date, reupload_tag 지정 시 `run_date#tag` )의 원장 기록이 이미 있으면
       (업로드 착수 이력 포함) 즉시 실패.
    5. 업로드 착수 후 예외·응답 video_id 누락은 '결과 불명'으로 기록하고 **재업로드 금지**
       (원장을 unknown 으로 남기고 비정상 종료 → 사람이 YouTube Studio 에서 확인).

원장
    브릿지 측 2차 원장은 `artifacts/bullbear/ledger.json` (워크플로가 Actions cache 로 실행 간 보존).
    정본 원장은 피클 워크스페이스의 `work/bull-bear-shorts/ledger/{YYYY-MM}.jsonl` 이다.

meta.json 계약(필수 키)
    title(str, ≤100자), publish_at(RFC3339, 미래 시각, 예 "2026-12-17T00:00:00Z" = 09:00 KST),
    sha256(hex64, mp4 해시). 선택: description, tags(list[str]), category_id(기본 "27"),
    size(byte), run_date(YYYY-MM-DD, KST 공개일 · 없으면 publish_at 에서 계산),
    reupload_tag(영숫자/하이픈/언더스코어 1~16자).

reupload_tag (같은 공개일 재업로드)
    같은 run_date 의 정상 발행을 중복 차단하는 규칙은 그대로 두고, 사람이 명시적으로
    재업로드를 지시한 경우에만 meta 에 reupload_tag 를 넣어 원장 키를
    `{run_date}#{reupload_tag}` 로 분리한다. 태그가 없으면 원장 키는 예전과 100% 동일하게
    run_date 이므로 자동 스케줄의 중복 차단은 바뀌지 않는다.

종료 코드
    0 성공(또는 dry_run 통과) / 2 발행 차단(검증·중복) / 3 업로드 결과 불명 / 1 기타 오류.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

VERSION = "1.1.0"
MAX_BYTES = 50 * 1024 * 1024
MAX_META_BYTES = 1024 * 1024
KST = ZoneInfo("Asia/Seoul")
DEFAULT_CATEGORY_ID = "27"
DEFAULT_LEDGER_PATH = "artifacts/bullbear/ledger.json"

DRIVE_DOWNLOAD_URL = "https://drive.google.com/uc?export=download&confirm=t&id={file_id}"

_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REUPLOAD_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
_PUBLISH_AT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_UNKNOWN = 3

# 업로드 API 오류 본문을 로그에 남길 때의 상한·마스킹 규칙
MAX_ERROR_BODY_CHARS = 400
_REDACTED = "[REDACTED]"
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]+)")
_SECRET_KV_RE = re.compile(
    r"(?i)([\"']?)(access_token|refresh_token|id_token|client_secret|api_key)"
    r"([\"']?\s*[=:]\s*[\"']?)([^\s\"'&,;}]+)"
)
# OAuth 토큰·API 키·JWT 처럼 길게 이어진 토큰 유사 문자열
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-./+=]{24,}")


class BridgeError(RuntimeError):
    """발행 전 단계에서 확인된 차단 사유 (사람이 읽을 수 있는 메시지)."""


class DuplicatePublish(BridgeError):
    """같은 KST 공개일에 이미 업로드 착수 이력이 있다."""


class UploadOutcomeUnknown(BridgeError):
    """업로드 착수 후 결과를 확정할 수 없다 — 재업로드 금지."""


def drive_download_url(file_id: str) -> str:
    file_id = (file_id or "").strip()
    if not _FILE_ID_RE.fullmatch(file_id):
        raise BridgeError("file_id 형식이 올바르지 않습니다")
    return DRIVE_DOWNLOAD_URL.format(file_id=quote(file_id))


def resolve_video_url(*, file_id: str | None = None, mp4_url: str | None = None) -> str:
    file_id = (file_id or "").strip()
    mp4_url = (mp4_url or "").strip()
    if file_id and mp4_url:
        raise BridgeError("file_id 와 mp4_url 은 동시에 지정할 수 없습니다")
    if file_id:
        return drive_download_url(file_id)
    if mp4_url:
        if not mp4_url.startswith("https://"):
            raise BridgeError("mp4_url 은 https:// 여야 합니다")
        return mp4_url
    raise BridgeError("file_id 또는 mp4_url 이 필요합니다")


def resolve_meta(
    *, meta_json: str | None = None, meta_id: str | None = None, session=None
) -> dict:
    meta_json = meta_json or ""
    meta_id = (meta_id or "").strip()
    if meta_json.strip() and meta_id:
        raise BridgeError("meta_json 과 meta_id 는 동시에 지정할 수 없습니다")
    if meta_json.strip():
        text = meta_json
    elif meta_id:
        url = drive_download_url(meta_id)
        getter = session.get if session is not None else requests.get
        try:
            resp = getter(url, timeout=60, allow_redirects=True)
        except Exception as exc:  # noqa: BLE001
            raise BridgeError(f"meta 다운로드 실패: {type(exc).__name__}") from exc
        if getattr(resp, "status_code", 200) != 200:
            raise BridgeError(f"meta 다운로드 실패 HTTP {getattr(resp, 'status_code', '?')}")
        text = getattr(resp, "text", "") or ""
        if len(text.encode("utf-8")) > MAX_META_BYTES:
            raise BridgeError("meta.json 이 1MB 를 넘습니다")
    else:
        raise BridgeError("meta_json 또는 meta_id 가 필요합니다")
    try:
        meta = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise BridgeError("meta JSON 파싱 실패") from exc
    if not isinstance(meta, dict):
        raise BridgeError("meta JSON 최상위는 객체여야 합니다")
    return meta


def parse_publish_at(value) -> datetime:
    """publish_at 을 UTC datetime 으로 정규화한다. 없거나 형식이 틀리면 차단."""
    if not isinstance(value, str) or not value.strip():
        raise BridgeError("meta.publish_at 누락 — 즉시 공개 사고 방지를 위해 업로드를 중단합니다")
    raw = value.strip()
    if not _PUBLISH_AT_RE.fullmatch(raw):
        raise BridgeError("meta.publish_at 형식 오류(RFC3339 오프셋 필요, 예 2026-12-17T00:00:00Z)")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BridgeError("meta.publish_at 해석 실패") from exc
    if parsed.tzinfo is None:
        raise BridgeError("meta.publish_at 에 시간대 오프셋이 필요합니다")
    return parsed.astimezone(timezone.utc)


def validate_meta(meta: dict, *, now: datetime | None = None) -> dict:
    """meta.json 을 검증하고 정규화된 값으로 돌려준다 (fail-closed)."""
    title = str(meta.get("title") or "").strip()
    if not title:
        raise BridgeError("meta.title 누락")
    if len(title) > 100:
        raise BridgeError("meta.title 이 YouTube 상한 100자를 넘습니다")

    publish_dt = parse_publish_at(meta.get("publish_at"))
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if publish_dt <= now.astimezone(timezone.utc):
        raise BridgeError("meta.publish_at 이 이미 지난 시각입니다 — 예약 업로드 불가")

    privacy = str(meta.get("privacy") or meta.get("privacy_status") or "private").strip().lower()
    if privacy != "private":
        raise BridgeError("이 브릿지는 private 예약 업로드만 허용합니다(privacy=private)")

    sha256 = str(meta.get("sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(sha256):
        raise BridgeError("meta.sha256 누락 또는 형식 오류 — 해시 검증 불가로 중단")

    run_date = str(meta.get("run_date") or "").strip()
    if not run_date:
        run_date = publish_dt.astimezone(KST).date().isoformat()
    if not _DATE_RE.fullmatch(run_date):
        raise BridgeError("meta.run_date 형식 오류(YYYY-MM-DD)")

    reupload_tag = str(meta.get("reupload_tag") or "").strip()
    if reupload_tag and not _REUPLOAD_TAG_RE.fullmatch(reupload_tag):
        raise BridgeError("meta.reupload_tag 형식 오류(영숫자/하이픈/언더스코어 1~16자)")
    # 태그가 없으면 예전과 같은 run_date 키 — 자동 스케줄 중복 차단 유지
    ledger_key = f"{run_date}#{reupload_tag}" if reupload_tag else run_date

    description = meta.get("description") or ""
    if not isinstance(description, str):
        raise BridgeError("meta.description 은 문자열이어야 합니다")
    tags_raw = meta.get("tags") or []
    if not isinstance(tags_raw, list) or not all(isinstance(t, str) for t in tags_raw):
        raise BridgeError("meta.tags 는 문자열 배열이어야 합니다")

    size = meta.get("size")
    if size is not None:
        try:
            size = int(size)
        except (TypeError, ValueError) as exc:
            raise BridgeError("meta.size 형식 오류") from exc
        if size <= 0 or size > MAX_BYTES:
            raise BridgeError("meta.size 가 50MB 상한을 벗어났습니다")

    category_id = str(meta.get("category_id") or meta.get("categoryId") or DEFAULT_CATEGORY_ID)

    return {
        "title": title,
        "description": description,
        "tags": [t for t in tags_raw if t.strip()],
        "category_id": category_id,
        "publish_at": publish_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "publish_dt": publish_dt,
        "sha256": sha256,
        "size": size,
        "run_date": run_date,
        "reupload_tag": reupload_tag or None,
        "ledger_key": ledger_key,
    }


def download_media(
    url: str, dest: Path | str, *, max_bytes: int = MAX_BYTES, session=None, timeout: int = 120
) -> dict:
    """스트리밍 다운로드(상한 초과 즉시 중단). 반환: {"size", "sha256"}."""
    get = session.get if session is not None else requests.get
    try:
        resp = get(url, stream=True, timeout=timeout, allow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        raise BridgeError(f"미디어 다운로드 실패: {type(exc).__name__}") from exc
    with resp:
        status = getattr(resp, "status_code", 200)
        if status != 200:
            raise BridgeError(f"미디어 다운로드 실패 HTTP {status}")
        headers = getattr(resp, "headers", {}) or {}
        ctype = str(headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            raise BridgeError("다운로드 응답이 HTML 문서입니다 — Drive 공유 설정 확인 필요")
        declared = headers.get("Content-Length")
        if declared is not None:
            try:
                if int(declared) > max_bytes:
                    raise BridgeError("영상이 50MB 상한을 넘습니다")
            except ValueError:
                pass
        digest = hashlib.sha256()
        size = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise BridgeError("영상이 50MB 상한을 넘습니다")
                digest.update(chunk)
                fh.write(chunk)
    if size == 0:
        raise BridgeError("내려받은 영상이 0바이트입니다")
    return {"size": size, "sha256": digest.hexdigest()}


def build_insert_body(meta: dict) -> dict:
    """videos.insert 본문. publishAt 이 없으면 절대 만들지 않는다."""
    publish_at = meta.get("publish_at")
    if not publish_at:
        raise BridgeError("publishAt 누락 — 즉시 공개 사고 방지를 위해 업로드를 중단합니다")
    return {
        "snippet": {
            "title": meta["title"],
            "description": meta.get("description") or "",
            "tags": list(meta.get("tags") or []),
            "categoryId": meta.get("category_id") or DEFAULT_CATEGORY_ID,
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at,
            "selfDeclaredMadeForKids": False,
        },
    }


def _default_media_factory(video_path: str):
    from googleapiclient.http import MediaFileUpload

    return MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True, chunksize=1024 * 1024)


def sanitize_error_text(text) -> str:
    """오류 본문 문자열에서 토큰·시크릿류를 마스킹한다 (로그 출력 전용)."""
    try:
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8", errors="replace")
        elif not isinstance(text, str):
            text = str(text)
    except Exception:  # noqa: BLE001
        return ""
    text = _BEARER_RE.sub(lambda m: m.group(1) + _REDACTED, text)
    text = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{_REDACTED}", text)
    text = _LONG_TOKEN_RE.sub(_REDACTED, text)
    return text


def extract_api_error_detail(exc) -> str:
    """HttpError/ResumableUploadError 등 resp·content 를 가진 예외에서 안전한 오류 요약을 뽑는다.

    resp.status 와 content(JSON error.errors[0].reason / error.message, 없으면 본문 앞 400자)를
    사용하고, 토큰류는 마스킹한다. 추출 자체가 실패해도 예외를 던지지 않아 원래 예외 흐름을
    깨지 않는다. resp·content 가 없는 일반 예외는 빈 문자열을 돌려준다.
    """
    try:
        resp = getattr(exc, "resp", None)
        content = getattr(exc, "content", None)
        if resp is None and content is None:
            return ""
        status = None
        if resp is not None:
            status = getattr(resp, "status", None)
            if status is None:
                status = getattr(resp, "status_code", None)
        if isinstance(content, (bytes, bytearray)):
            body_text = bytes(content).decode("utf-8", errors="replace")
        elif isinstance(content, str):
            body_text = content
        else:
            body_text = ""
        reason = ""
        message = ""
        if body_text.strip():
            try:
                payload = json.loads(body_text)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict):
                err = payload.get("error")
                if isinstance(err, dict):
                    if isinstance(err.get("message"), str):
                        message = err["message"]
                    errors = err.get("errors")
                    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                        if isinstance(errors[0].get("reason"), str):
                            reason = errors[0]["reason"]
                elif isinstance(err, str):
                    message = err
        parts = []
        if status is not None:
            parts.append(f"HTTP {status}")
        if reason:
            parts.append(f"reason={sanitize_error_text(reason)}")
        if message:
            parts.append(f"message={sanitize_error_text(message)[:MAX_ERROR_BODY_CHARS]}")
        if not reason and not message and body_text.strip():
            snippet = sanitize_error_text(body_text.strip())[:MAX_ERROR_BODY_CHARS]
            parts.append(f"body={snippet}")
        return " · ".join(parts)[: MAX_ERROR_BODY_CHARS * 2]
    except Exception:  # noqa: BLE001
        return ""


def upload_scheduled(youtube, video_path: str | Path, body: dict, *, media_factory=None) -> str:
    """private + publishAt 예약 업로드 1회. 착수 후 예외는 결과 불명(재업로드 금지)."""
    status = (body or {}).get("status") or {}
    if not status.get("publishAt") or status.get("privacyStatus") != "private":
        raise BridgeError("업로드 본문에 publishAt/private 가 없습니다 — 중단")
    media = (media_factory or _default_media_factory)(str(video_path))
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    try:
        while response is None:
            _progress, response = request.next_chunk()
    except Exception as exc:  # noqa: BLE001
        detail = extract_api_error_detail(exc)
        suffix = f" | API 오류: {detail}" if detail else ""
        raise UploadOutcomeUnknown(
            f"업로드 착수 후 예외({type(exc).__name__}) — 결과 불명, 재업로드 금지. YouTube Studio 확인 필요{suffix}"
        ) from exc
    video_id = (response or {}).get("id") if isinstance(response, dict) else None
    if not video_id:
        raise UploadOutcomeUnknown("업로드 응답에 video_id 없음 — 결과 불명, 재업로드 금지")
    return str(video_id)


def load_ledger(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BridgeError("브릿지 원장 파일을 읽을 수 없습니다 — 중복 확인 불가로 중단") from exc
    if not isinstance(data, dict):
        raise BridgeError("브릿지 원장 형식 오류 — 중복 확인 불가로 중단")
    return data


def save_ledger(path: str | Path, ledger: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def check_not_published(ledger: dict, run_date: str) -> None:
    """같은 공개일에 업로드 착수 이력이 있으면 즉시 실패."""
    entry = ledger.get(run_date)
    if not entry:
        return
    status = entry.get("status") if isinstance(entry, dict) else "?"
    if status == "uploaded" and entry.get("video_id"):
        raise DuplicatePublish(
            f"{run_date} 은 이미 발행 완료(video_id={entry.get('video_id')}) — 중복 업로드 차단"
        )
    raise DuplicatePublish(
        f"{run_date} 에 업로드 착수 기록({status})이 있습니다 — 중복 업로드 차단, 사람 확인 필요"
    )


def _get_youtube():
    from src.publisher import get_youtube_service

    service = get_youtube_service()
    if service is None:
        raise BridgeError("YouTube 자격증명 누락(YOUTUBE_CLIENT_ID/SECRET/REFRESH_TOKEN)")
    return service


def publish(
    *,
    file_id: str | None = None,
    mp4_url: str | None = None,
    meta_json: str | None = None,
    meta_id: str | None = None,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
    dry_run: bool = False,
    youtube_service=None,
    session=None,
    now: datetime | None = None,
    media_factory=None,
) -> dict:
    """다운로드 → 검증 → (dry_run 아니면) private+publishAt 예약 업로드."""
    raw_meta = resolve_meta(meta_json=meta_json, meta_id=meta_id, session=session)
    meta = validate_meta(raw_meta, now=now)
    run_date = meta["run_date"]
    ledger_key = meta["ledger_key"]

    ledger = load_ledger(ledger_path)
    check_not_published(ledger, ledger_key)

    url = resolve_video_url(file_id=file_id, mp4_url=mp4_url)
    with tempfile.TemporaryDirectory(prefix="bullbear_bridge_") as tmp:
        video_path = Path(tmp) / f"final_{run_date}.mp4"
        info = download_media(url, video_path, session=session)
        if info["sha256"] != meta["sha256"]:
            raise BridgeError("영상 SHA-256 이 meta.sha256 과 다릅니다 — 다른 파일이거나 전송 오류")
        if meta["size"] is not None and info["size"] != meta["size"]:
            raise BridgeError("영상 크기가 meta.size 와 다릅니다")

        if dry_run:
            return {
                "status": "dry_run",
                "run_date": run_date,
                "ledger_key": ledger_key,
                "publish_at": meta["publish_at"],
                "title": meta["title"],
                "size": info["size"],
                "sha256": info["sha256"],
            }

        body = build_insert_body(meta)
        if not (body.get("status") or {}).get("publishAt"):
            raise BridgeError("publishAt 누락 — 업로드 중단")

        youtube = youtube_service if youtube_service is not None else _get_youtube()
        started_at = datetime.now(timezone.utc).isoformat()
        ledger[ledger_key] = {
            "status": "uploading",
            "video_id": None,
            "publish_at": meta["publish_at"],
            "sha256": meta["sha256"],
            "updated_at": started_at,
        }
        save_ledger(ledger_path, ledger)
        try:
            video_id = upload_scheduled(youtube, video_path, body, media_factory=media_factory)
        except UploadOutcomeUnknown as exc:
            ledger[ledger_key] = {
                "status": "unknown",
                "video_id": None,
                "publish_at": meta["publish_at"],
                "sha256": meta["sha256"],
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "error": type(exc).__name__,
            }
            save_ledger(ledger_path, ledger)
            raise
        ledger[ledger_key] = {
            "status": "uploaded",
            "video_id": video_id,
            "publish_at": meta["publish_at"],
            "sha256": meta["sha256"],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            save_ledger(ledger_path, ledger)
        except OSError as exc:
            raise BridgeError(
                f"업로드는 성공(video_id={video_id})했으나 원장 저장 실패 — 재실행 금지, 수동 기록 필요"
            ) from exc
        return {
            "status": "uploaded",
            "run_date": run_date,
            "ledger_key": ledger_key,
            "video_id": video_id,
            "publish_at": meta["publish_at"],
            "title": meta["title"],
        }


def _write_github_outputs(result: dict, env: dict | None = None) -> None:
    env = os.environ if env is None else env
    out_path = env.get("GITHUB_OUTPUT")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as fh:
            for key in ("status", "video_id", "publish_at", "run_date", "ledger_key"):
                value = str(result.get(key) or "")
                if value and "\n" not in value:
                    fh.write(f"{key}={value}\n")
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        lines = [
            "### 황소 vs 곰 브릿지 결과",
            f"- 상태: `{result.get('status')}`",
            f"- 공개일(KST): `{result.get('run_date')}`",
            f"- 원장 키: `{result.get('ledger_key') or result.get('run_date')}`",
            f"- publishAt: `{result.get('publish_at')}`",
        ]
        if result.get("video_id"):
            lines.append(f"- video_id: `{result.get('video_id')}`")
            lines.append(f"- URL: https://www.youtube.com/watch?v={result.get('video_id')}")
        if result.get("title"):
            lines.append(f"- 제목: {result.get('title')}")
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def _flag(value: str | None) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "y", "on")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="황소 vs 곰 데일리 쇼츠 Drive→YouTube 예약 발행 브릿지")
    p.add_argument("--file-id", default=None, help="Drive mp4 파일 ID (공개 읽기 링크로 내려받음)")
    p.add_argument("--mp4-url", default=None, help="mp4 직접 다운로드 https URL (file_id 대체)")
    p.add_argument("--meta-id", default=None, help="Drive meta.json 파일 ID")
    p.add_argument("--meta-json", default=None, help="meta.json 문자열 직접 전달")
    p.add_argument("--ledger", default=None, help="브릿지 원장 JSON 경로")
    p.add_argument("--dry-run", action="store_true", help="다운로드·검증·중복 확인까지만 수행")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    file_id = args.file_id or os.getenv("BULLBEAR_FILE_ID") or None
    mp4_url = args.mp4_url or os.getenv("BULLBEAR_MP4_URL") or None
    meta_id = args.meta_id or os.getenv("BULLBEAR_META_ID") or None
    meta_json = args.meta_json or os.getenv("BULLBEAR_META_JSON") or None
    ledger_path = args.ledger or os.getenv("BULLBEAR_LEDGER_PATH") or DEFAULT_LEDGER_PATH
    dry_run = bool(args.dry_run or _flag(os.getenv("BULLBEAR_DRY_RUN")))
    try:
        result = publish(
            file_id=file_id,
            mp4_url=mp4_url,
            meta_json=meta_json,
            meta_id=meta_id,
            ledger_path=ledger_path,
            dry_run=dry_run,
        )
    except UploadOutcomeUnknown as exc:
        print(f"[bullbear-bridge] 업로드 결과 불명: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    except DuplicatePublish as exc:
        print(f"[bullbear-bridge] 중복 차단: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    except BridgeError as exc:
        print(f"[bullbear-bridge] 발행 차단: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    except Exception as exc:  # noqa: BLE001
        detail = extract_api_error_detail(exc)
        suffix = f" | API 오류: {detail}" if detail else ""
        print(f"[bullbear-bridge] 오류: {type(exc).__name__}: {exc}{suffix}", file=sys.stderr)
        return EXIT_ERROR
    _write_github_outputs(result)
    print(json.dumps(result, ensure_ascii=False))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
