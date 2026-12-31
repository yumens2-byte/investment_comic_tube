"""CLI: Render a 9:16 Music Short from catalog and optionally schedule-upload to YouTube.

Safety guards (matching bullbear_publish.py invariants):
1. Defaults to `--dry-run` (0 YouTube API calls). Pass `--live` to publish.
2. Live upload ALWAYS enforces `privacyStatus="private"` + strictly future `publishAt`.
3. Claims `artifacts/ryan_music/ledger.json` BEFORE upload (fail-closed duplicate block).
4. Any upload exception or missing `video_id` marks ledger `unknown` (forbids re-upload).
5. Uses ONLY `RYAN_YOUTUBE_REFRESH_TOKEN` via `ryan_music.youtube_client`.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from ryan_music.config import (
    ARTIFACTS_DIR,
    DEFAULT_LEDGER_PATH,
    DEFAULT_YOUTUBE_CATEGORY_ID,
    EXIT_AUTH_REQUIRED,
    EXIT_BLOCKED,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_UNKNOWN,
    KST,
    MAX_DESCRIPTION_CHARS,
    MAX_DOWNLOAD_BYTES,
    MAX_TITLE_CHARS,
    PLAYLISTS,
)
from ryan_music.ledger import DuplicatePublishError, PublishLedger, build_ledger_key
from ryan_music.security import (
    ValidationError,
    mask_secrets,
    sha256_file,
    validate_drive_file_id,
    validate_future_publish_at,
    validate_reupload_tag,
)
from ryan_music.shorts_renderer import (
    DEFAULT_CLIP_SEC,
    ShortRenderSpec,
    get_track_entry,
    load_catalog,
    render_short_video,
)
from ryan_music.youtube_client import AuthRequiredError, get_youtube_service

DRIVE_DOWNLOAD_URL = "https://drive.google.com/uc?export=download&confirm=t&id={file_id}"


def download_drive_file(file_id: str, dest: Path, max_bytes: int = MAX_DOWNLOAD_BYTES) -> Path:
    fid = validate_drive_file_id(file_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = DRIVE_DOWNLOAD_URL.format(file_id=fid)
    with requests.get(url, stream=True, timeout=60) as resp:
        if resp.status_code != 200:
            raise ValidationError(
                f"Drive download failed for {fid} (HTTP {resp.status_code})"
            )
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            raise ValidationError(
                f"Drive file {fid} returned HTML instead of binary (check public read link or pass local file)"
            )
        total = 0
        with dest.open("wb") as fp:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValidationError(
                        f"Drive file {fid} exceeds max size {max_bytes} bytes"
                    )
                fp.write(chunk)
    return dest


def build_youtube_metadata(
    track: dict[str, Any],
    catalog: dict[str, Any],
    *,
    publish_at: str,
    title_override: str | None = None,
    playlist_32m_url: str | None = None,
) -> dict[str, Any]:
    preset = track["shorts_preset"]
    title = (title_override or preset["youtube_title"]).strip()
    if not title or len(title) > MAX_TITLE_CHARS:
        raise ValidationError(
            f"YouTube title must be 1..{MAX_TITLE_CHARS} chars (got {len(title)})"
        )

    channel_meta = catalog.get("channel", {})
    season1_url = channel_meta.get("season1_playlist_url", "")
    pl_line = (
        f"🎧 32분 풀 플레이리스트: {playlist_32m_url}"
        if playlist_32m_url
        else f"🎧 32분 풀 플레이리스트: {channel_meta.get('playlist_32m_title', 'EDT UNIVERSE')}"
    )
    chapter_note = (
        f" (32분 플리 {track['playlist_chapter']} 시작)"
        if track.get("playlist_chapter")
        else ""
    )
    tags = list(preset.get("tags", []))
    hashtags = " ".join(f"#{t.lstrip('#')}" for t in tags[:8])

    description = (
        f"{preset['hook_line1']} {preset['hook_line2']}.\n"
        f"RYU RYAN — [{track['release']}] ({track['release_date']} 발매 예정) 수록곡 '{track['title']}'{chapter_note}.\n\n"
        f"{pl_line}\n"
        f"📖 EDT 세계관 시즌1 본편: {season1_url}\n\n"
        f"* 본 음원은 AI 음악 도구(Suno)로 제작되었습니다.\n"
        f"{hashtags}"
    )[:MAX_DESCRIPTION_CHARS]

    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": DEFAULT_YOUTUBE_CATEGORY_ID,
            "defaultLanguage": "ko",
            "defaultAudioLanguage": "ko",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at,
            "selfDeclaredMadeForKids": False,
        },
    }


def _default_media_upload(mp4_path: Path) -> Any:
    from googleapiclient.http import MediaFileUpload

    return MediaFileUpload(str(mp4_path), mimetype="video/mp4", resumable=True)


def upload_scheduled_short(
    youtube: Any,
    mp4_path: Path,
    body: dict[str, Any],
    *,
    media_factory: Any = _default_media_upload,
) -> str:
    """Upload MP4 strictly as private + publishAt and return video_id."""
    status = body.get("status", {})
    if status.get("privacyStatus") != "private":
        raise ValidationError("Safety block: privacyStatus MUST be 'private'")
    validate_future_publish_at(str(status.get("publishAt") or ""))

    media = media_factory(mp4_path)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = req.execute()
    video_id = (resp or {}).get("id")
    if not video_id:
        raise RuntimeError("YouTube upload response missing video_id")
    return str(video_id)


def run_publish_pipeline(
    args: argparse.Namespace,
    *,
    youtube_service_factory: Any = get_youtube_service,
    media_factory: Any = _default_media_upload,
) -> tuple[int, dict[str, Any]]:
    catalog = load_catalog()
    track = get_track_entry(args.track)
    preset = track["shorts_preset"]
    covers = catalog.get("covers", {})
    cover_meta = covers.get(track["cover_key"], {})

    work_dir = Path(args.output_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    # Validate publish_at strictly (even in dry_run when provided, or required in --live)
    publish_dt: datetime | None = None
    if args.publish_at:
        publish_dt = validate_future_publish_at(args.publish_at)
    elif args.live:
        raise ValidationError("--publish-at (future RFC3339 timestamp) is required for --live mode")

    reupload_tag = validate_reupload_tag(args.reupload_tag)

    # Resolve audio & cover sources
    if args.audio_file:
        audio_path = Path(args.audio_file)
        if not audio_path.exists():
            raise ValidationError(f"Audio file not found: {audio_path}")
    else:
        drive_audio_id = args.drive_audio_id or track["drive_id"]
        audio_path = download_drive_file(drive_audio_id, work_dir / f"{track['slug']}_src.media")

    if args.cover_file:
        cover_path = Path(args.cover_file)
        if not cover_path.exists():
            raise ValidationError(f"Cover file not found: {cover_path}")
    else:
        drive_cover_id = args.drive_cover_id or cover_meta.get("drive_id", "")
        cover_path = download_drive_file(drive_cover_id, work_dir / f"{track['slug']}_cover.jpg")

    out_mp4 = work_dir / f"short_{track['slug']}.mp4"
    qa_png = work_dir / f"short_{track['slug']}_qa.png"

    spec = ShortRenderSpec(
        slug=track["slug"],
        output_mp4=out_mp4,
        audio_path=audio_path,
        cover_path=cover_path,
        pill_text=preset["pill_text"],
        hook_line1=preset["hook_line1"],
        hook_line2=preset["hook_line2"],
        track_title=track["title"],
        subtitle=preset["subtitle"],
        cta_text=preset["cta_text"],
        accent_primary=tuple(preset["accent_primary"]),
        accent_secondary=tuple(preset["accent_secondary"]),
        clip_sec=args.clip_sec,
        min_start_sec=float(preset.get("min_start_sec", 22.0)),
        explicit_start_sec=args.start_sec,
        qa_frame_path=qa_png,
    )
    render_info = render_short_video(spec)
    file_sha256 = sha256_file(out_mp4)

    effective_publish_at = args.publish_at or "2099-01-01T00:00:00Z"
    yt_body = build_youtube_metadata(
        track,
        catalog,
        publish_at=effective_publish_at,
        title_override=args.title,
        playlist_32m_url=args.playlist_32m_url,
    )

    result: dict[str, Any] = {
        "mode": "live" if args.live else "dry_run",
        "track_slug": track["slug"],
        "render": render_info,
        "sha256": file_sha256,
        "youtube_payload": yt_body,
    }

    if not args.live:
        result["status"] = "dry_run_ok"
        return EXIT_OK, result

    assert publish_dt is not None
    publish_date_kst = publish_dt.astimezone(KST).strftime("%Y-%m-%d")
    ledger_key = build_ledger_key(track["slug"], publish_date_kst, reupload_tag)
    ledger = PublishLedger(Path(args.ledger_path))
    ledger.assert_not_claimed(ledger_key)

    youtube = youtube_service_factory()
    ledger.claim_uploading(
        ledger_key,
        track_slug=track["slug"],
        title=yt_body["snippet"]["title"],
        publish_at=args.publish_at,
        sha256=file_sha256,
    )
    try:
        video_id = upload_scheduled_short(
            youtube, out_mp4, yt_body, media_factory=media_factory
        )
    except Exception as exc:
        err = mask_secrets(str(exc))
        ledger.mark_unknown(ledger_key, error_summary=err)
        result["status"] = "unknown"
        result["ledger_key"] = ledger_key
        result["error"] = err
        return EXIT_UNKNOWN, result

    ledger.mark_published(ledger_key, video_id=video_id)
    result["status"] = "published"
    result["ledger_key"] = ledger_key
    result["video_id"] = video_id
    result["target_playlist"] = PLAYLISTS.get(track.get("target_playlist_slug", "shorts_ost"), {}).get("title")
    return EXIT_OK, result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="RYAN RYU | EDT 세계관·음악 — Music-to-Shorts Renderer & Scheduled Publisher"
    )
    p.add_argument("--track", required=True, help="Track slug from ryan_music/catalog.json")
    p.add_argument("--audio-file", help="Local audio/mp4 file path (overrides Drive download)")
    p.add_argument("--cover-file", help="Local cover image path (overrides Drive download)")
    p.add_argument("--drive-audio-id", help="Override Google Drive audio file ID")
    p.add_argument("--drive-cover-id", help="Override Google Drive cover file ID")
    p.add_argument("--clip-sec", type=float, default=DEFAULT_CLIP_SEC, help="Clip duration seconds (default 24.0)")
    p.add_argument("--start-sec", type=float, default=None, help="Explicit start offset (skip auto peak detect)")
    p.add_argument("--publish-at", help="Future RFC3339 publishAt timestamp (required in --live)")
    p.add_argument("--title", help="Optional custom YouTube title override (<=100 chars)")
    p.add_argument("--playlist-32m-url", help="32m playlist URL to embed in description")
    p.add_argument("--reupload-tag", help="Optional tag to intentionally allow re-upload on same date")
    p.add_argument("--output-dir", default=str(ARTIFACTS_DIR / "renders"), help="Output directory")
    p.add_argument("--ledger-path", default=str(DEFAULT_LEDGER_PATH), help="Ledger JSON path")
    p.add_argument("--live", action="store_true", help="Actually upload as private+publishAt (default: dry-run)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        code, result = run_publish_pipeline(args)
    except AuthRequiredError as exc:
        print(json.dumps({"status": "auth_required", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_AUTH_REQUIRED
    except (ValidationError, DuplicatePublishError, KeyError) as exc:
        print(json.dumps({"status": "blocked", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_BLOCKED
    except Exception as exc:
        print(json.dumps({"status": "error", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
