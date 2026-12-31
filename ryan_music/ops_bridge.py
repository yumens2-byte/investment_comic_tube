"""Isolated YouTube Ops Bridge for 'RYAN RYU | EDT 세계관·음악'.

Actions:
- probe           : Inspect OAuth scopes, channel stats, and phone verification status (read-only)
- playlists       : Ensure all 5 canonical RYAN RYU playlists exist (idempotent exact-title match)
- add-to-playlist : Add video IDs to a canonical playlist (idempotent)
- comment         : Post standard CTA top-level comment (idempotent duplicate check)
- sync            : Run add-to-playlist + optional comment in one call
- analytics       : Pull YouTube Analytics API v2 weekly report (views, watch time, avg view %, subs)

Safety:
- Uses ONLY `RYAN_YOUTUBE_REFRESH_TOKEN` (never touches `YOUTUBE_REFRESH_TOKEN`).
- `--dry-run` performs 0 write API calls.
- Exit codes: 0 OK / 1 Error / 2 Blocked / 4 Auth or Scope required.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ryan_music.config import (
    ARTIFACTS_DIR,
    CTA_PRESETS,
    EXIT_AUTH_REQUIRED,
    EXIT_BLOCKED,
    EXIT_ERROR,
    EXIT_OK,
    KST,
    PLAYLISTS,
)
from ryan_music.security import ValidationError, mask_secrets, validate_video_id
from ryan_music.youtube_client import (
    AuthRequiredError,
    build_credentials,
    get_analytics_service,
    get_token_scopes,
    get_youtube_service,
)

SCOPE_FORCE_SSL = "https://www.googleapis.com/auth/youtube.force-ssl"
SCOPE_ANALYTICS = "https://www.googleapis.com/auth/yt-analytics.readonly"


def list_owned_playlists(youtube: Any) -> dict[str, str]:
    """Return mapping {exact_title: playlist_id} for all owned playlists."""
    found: dict[str, str] = {}
    page_token: str | None = None
    while True:
        req = youtube.playlists().list(
            part="snippet", mine=True, maxResults=50, pageToken=page_token
        )
        resp = req.execute()
        for item in resp.get("items", []):
            title = (item.get("snippet") or {}).get("title", "")
            pid = item.get("id", "")
            if title and pid and title not in found:
                found[title] = pid
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return found


def list_playlist_video_ids(youtube: Any, playlist_id: str) -> set[str]:
    vids: set[str] = set()
    page_token: str | None = None
    while True:
        resp = (
            youtube.playlistItems()
            .list(
                part="contentDetails",
                playlistId=playlist_id,
                maxResults=50,
                pageToken=page_token,
            )
            .execute()
        )
        for item in resp.get("items", []):
            vid = (item.get("contentDetails") or {}).get("videoId")
            if vid:
                vids.add(vid)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return vids


def action_probe(youtube: Any, access_token: str | None = None) -> dict[str, Any]:
    scopes = get_token_scopes(access_token) if access_token else []
    ch_resp = (
        youtube.channels()
        .list(part="snippet,statistics,status,contentDetails", mine=True)
        .execute()
    )
    items = ch_resp.get("items", [])
    if not items:
        raise AuthRequiredError("No YouTube channel found for RYAN_YOUTUBE_REFRESH_TOKEN")
    ch = items[0]
    long_uploads = (ch.get("status") or {}).get("longUploadsStatus", "unknown")
    return {
        "action": "probe",
        "channel_id": ch.get("id"),
        "channel_title": (ch.get("snippet") or {}).get("title"),
        "statistics": ch.get("statistics", {}),
        "long_uploads_status": long_uploads,
        "phone_verified": long_uploads in ("allowed", "eligible"),
        "scopes": scopes,
        "has_force_ssl": SCOPE_FORCE_SSL in scopes,
        "has_analytics": SCOPE_ANALYTICS in scopes,
    }


def action_playlists(youtube: Any, *, dry_run: bool) -> dict[str, Any]:
    existing = list_owned_playlists(youtube)
    results = []
    for slug, cfg in PLAYLISTS.items():
        title = cfg["title"]
        if title in existing:
            pid = existing[title]
            results.append(
                {
                    "slug": slug,
                    "title": title,
                    "status": "exists",
                    "playlist_id": pid,
                    "url": f"https://www.youtube.com/playlist?list={pid}",
                }
            )
        elif dry_run:
            results.append({"slug": slug, "title": title, "status": "would_create"})
        else:
            resp = (
                youtube.playlists()
                .insert(
                    part="snippet,status",
                    body={
                        "snippet": {"title": title, "description": cfg["description"]},
                        "status": {"privacyStatus": "public"},
                    },
                )
                .execute()
            )
            pid = resp["id"]
            results.append(
                {
                    "slug": slug,
                    "title": title,
                    "status": "created",
                    "playlist_id": pid,
                    "url": f"https://www.youtube.com/playlist?list={pid}",
                }
            )
    return {"action": "playlists", "dry_run": dry_run, "playlists": results}


def action_add_to_playlist(
    youtube: Any, *, series: str, video_ids: list[str], dry_run: bool
) -> dict[str, Any]:
    if series not in PLAYLISTS:
        raise ValidationError(f"Unknown series {series!r}. Choices: {', '.join(PLAYLISTS)}")
    validated = [validate_video_id(v) for v in video_ids]
    if not validated:
        raise ValidationError("At least one valid video_id is required")

    target_title = PLAYLISTS[series]["title"]
    existing = list_owned_playlists(youtube)
    playlist_id = existing.get(target_title)
    if not playlist_id:
        if dry_run:
            return {
                "action": "add-to-playlist",
                "dry_run": True,
                "series": series,
                "playlist_title": target_title,
                "status": "playlist_missing_would_create_first",
                "videos": [{"video_id": v, "status": "would_add"} for v in validated],
            }
        raise ValidationError(
            f"Playlist {target_title!r} not found. Run `--action playlists` first."
        )

    present = list_playlist_video_ids(youtube, playlist_id)
    out = []
    for vid in validated:
        if vid in present:
            out.append({"video_id": vid, "status": "already"})
        elif dry_run:
            out.append({"video_id": vid, "status": "would_add"})
        else:
            youtube.playlistItems().insert(
                part="snippet",
                body={
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": vid},
                    }
                },
            ).execute()
            out.append({"video_id": vid, "status": "added"})

    return {
        "action": "add-to-playlist",
        "dry_run": dry_run,
        "series": series,
        "playlist_id": playlist_id,
        "playlist_url": f"https://www.youtube.com/playlist?list={playlist_id}",
        "videos": out,
    }


def action_comment(
    youtube: Any,
    *,
    series: str,
    video_ids: list[str],
    playlist_url: str | None,
    comment_text: str | None,
    dry_run: bool,
) -> dict[str, Any]:
    if series not in CTA_PRESETS and not comment_text:
        raise ValidationError(f"Unknown series {series!r} and no --comment-text provided")
    validated = [validate_video_id(v) for v in video_ids]
    if not validated:
        raise ValidationError("At least one valid video_id is required")

    target_url = playlist_url or PLAYLISTS.get(series, {}).get("title", "")
    text = (comment_text or CTA_PRESETS[series].format(playlist_url=target_url)).strip()

    out = []
    for vid in validated:
        existing_resp = (
            youtube.commentThreads()
            .list(part="snippet", videoId=vid, maxResults=20)
            .execute()
        )
        already = any(
            (
                (item.get("snippet", {})
                .get("topLevelComment", {})
                .get("snippet", {})
                .get("textOriginal", "")
                .strip())
                == text
            )
            for item in existing_resp.get("items", [])
        )
        if already:
            out.append({"video_id": vid, "status": "already"})
        elif dry_run:
            out.append({"video_id": vid, "status": "would_comment", "preview": text[:120]})
        else:
            resp = (
                youtube.commentThreads()
                .insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "videoId": vid,
                            "topLevelComment": {"snippet": {"textOriginal": text}},
                        }
                    },
                )
                .execute()
            )
            out.append({"video_id": vid, "status": "commented", "comment_id": resp.get("id")})
    return {"action": "comment", "dry_run": dry_run, "videos": out}


def action_analytics(
    analytics: Any, *, days: int = 7, now_kst: datetime | None = None
) -> dict[str, Any]:
    if days < 1 or days > 90:
        raise ValidationError("days must be between 1 and 90")
    ref = (now_kst or datetime.now(KST)).date()
    end_date = ref - timedelta(days=1)  # exclude today due to YouTube 24-72h lag
    start_date = end_date - timedelta(days=days - 1)

    resp = (
        analytics.reports()
        .query(
            ids="channel==MINE",
            startDate=start_date.isoformat(),
            endDate=end_date.isoformat(),
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,subscribersLost",
            dimensions="day",
            sort="day",
        )
        .execute()
    )
    headers = [h.get("name") for h in resp.get("columnHeaders", [])]
    rows = [dict(zip(headers, r)) for r in resp.get("rows", [])]
    totals = {
        "views": sum(int(r.get("views", 0)) for r in rows),
        "estimatedMinutesWatched": round(sum(float(r.get("estimatedMinutesWatched", 0)) for r in rows), 2),
        "subscribersGained": sum(int(r.get("subscribersGained", 0)) for r in rows),
        "subscribersLost": sum(int(r.get("subscribersLost", 0)) for r in rows),
    }
    return {
        "action": "analytics",
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "days": days,
        "totals": totals,
        "daily": rows,
    }


def parse_video_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="RYAN RYU | EDT 세계관·음악 — Isolated YouTube Ops Bridge"
    )
    p.add_argument(
        "--action",
        required=True,
        choices=["probe", "playlists", "add-to-playlist", "comment", "sync", "analytics"],
    )
    p.add_argument("--series", default="shorts_ost", choices=list(PLAYLISTS.keys()))
    p.add_argument("--video-ids", default="", help="Comma-separated YouTube video IDs")
    p.add_argument("--playlist-url", default="", help="Playlist URL for CTA comment")
    p.add_argument("--comment-text", default="", help="Custom comment override")
    p.add_argument("--with-comment", action="store_true", help="Include CTA comment in sync")
    p.add_argument("--days", type=int, default=7, help="Analytics lookback window in days")
    p.add_argument("--dry-run", action="store_true", help="Read/validate only, 0 write calls")
    p.add_argument("--report-out", default="", help="Optional JSON report path")
    return p


def run_ops_bridge(
    args: argparse.Namespace,
    *,
    youtube: Any | None = None,
    analytics: Any | None = None,
    access_token: str | None = None,
) -> dict[str, Any]:
    creds = None
    if youtube is None and args.action != "analytics":
        creds = build_credentials()
        youtube = get_youtube_service(creds)
        access_token = creds.token

    if args.action == "probe":
        result = action_probe(youtube, access_token=access_token)
    elif args.action == "playlists":
        result = action_playlists(youtube, dry_run=args.dry_run)
    elif args.action == "add-to-playlist":
        result = action_add_to_playlist(
            youtube,
            series=args.series,
            video_ids=parse_video_ids(args.video_ids),
            dry_run=args.dry_run,
        )
    elif args.action == "comment":
        result = action_comment(
            youtube,
            series=args.series,
            video_ids=parse_video_ids(args.video_ids),
            playlist_url=args.playlist_url or None,
            comment_text=args.comment_text or None,
            dry_run=args.dry_run,
        )
    elif args.action == "sync":
        vids = parse_video_ids(args.video_ids)
        pl_res = action_add_to_playlist(
            youtube, series=args.series, video_ids=vids, dry_run=args.dry_run
        )
        comm_res = None
        if args.with_comment:
            comm_res = action_comment(
                youtube,
                series=args.series,
                video_ids=vids,
                playlist_url=args.playlist_url or pl_res.get("playlist_url"),
                comment_text=args.comment_text or None,
                dry_run=args.dry_run,
            )
        result = {"action": "sync", "dry_run": args.dry_run, "playlist": pl_res, "comment": comm_res}
    elif args.action == "analytics":
        if analytics is None:
            creds = creds or build_credentials()
            scopes = get_token_scopes(creds.token) if creds.token else []
            if scopes and SCOPE_ANALYTICS not in scopes:
                raise AuthRequiredError(
                    f"Missing {SCOPE_ANALYTICS} scope on RYAN_YOUTUBE_REFRESH_TOKEN. "
                    "Re-issue token with yt-analytics.readonly scope."
                )
            analytics = get_analytics_service(creds)
        result = action_analytics(analytics, days=args.days)
    else:
        raise ValidationError(f"Unsupported action: {args.action}")

    if args.report_out:
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_ops_bridge(args)
    except AuthRequiredError as exc:
        print(json.dumps({"status": "auth_required", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_AUTH_REQUIRED
    except ValidationError as exc:
        print(json.dumps({"status": "blocked", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_BLOCKED
    except Exception as exc:
        msg = mask_secrets(str(exc))
        status_code = EXIT_AUTH_REQUIRED if "insufficientPermissions" in msg or "403" in msg else EXIT_ERROR
        print(json.dumps({"status": "error", "error": msg}, ensure_ascii=False, indent=2))
        return status_code

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
