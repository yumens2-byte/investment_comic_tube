"""Security, secret masking, and strict input validation helpers."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

MAX_ERROR_BODY_CHARS = 400
_REDACTED = "[REDACTED]"
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]+)")
_SECRET_KV_RE = re.compile(
    r"(?i)([\"']?)(access_token|refresh_token|id_token|client_secret|api_key)"
    r"([\"']?\s*[=:]\s*[\"']?)([^\s\"'&,;}]+)"
)
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-./+=]{28,}")

_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_REUPLOAD_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class ValidationError(ValueError):
    """Raised when input or safety preconditions fail."""


def mask_secrets(text: str, max_chars: int = MAX_ERROR_BODY_CHARS) -> str:
    """Mask OAuth tokens, bearer headers, and secret key-value pairs in logs."""
    cleaned = _BEARER_RE.sub(rf"\1{_REDACTED}", str(text))
    cleaned = _SECRET_KV_RE.sub(rf"\1\2\3{_REDACTED}", cleaned)
    cleaned = _LONG_TOKEN_RE.sub(_REDACTED, cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "...[truncated]"
    return cleaned


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_drive_file_id(file_id: str) -> str:
    fid = (file_id or "").strip()
    if not _FILE_ID_RE.match(fid):
        raise ValidationError(f"Invalid Google Drive file_id format: {fid!r}")
    return fid


def validate_video_id(video_id: str) -> str:
    vid = (video_id or "").strip()
    if not _VIDEO_ID_RE.match(vid):
        raise ValidationError(f"Invalid YouTube video_id format: {vid!r}")
    return vid


def validate_reupload_tag(tag: str | None) -> str | None:
    if not tag:
        return None
    cleaned = tag.strip()
    if not _REUPLOAD_TAG_RE.match(cleaned):
        raise ValidationError(
            "reupload_tag must be 1..16 alphanumeric/hyphen/underscore characters"
        )
    return cleaned


def validate_future_publish_at(
    publish_at: str, now_utc: datetime | None = None
) -> datetime:
    """Validate RFC3339 timestamp and guarantee it is strictly in the future."""
    raw = (publish_at or "").strip()
    if not _RFC3339_RE.match(raw):
        raise ValidationError(
            f"publish_at must be a valid RFC3339 timestamp with timezone offset (got {raw!r})"
        )
    iso_str = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(iso_str)
    except ValueError as exc:
        raise ValidationError(f"Invalid publish_at timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        raise ValidationError("publish_at must include timezone offset")
    ref = now_utc or datetime.now(timezone.utc)
    if parsed.astimezone(timezone.utc) <= ref.astimezone(timezone.utc):
        raise ValidationError(
            f"publish_at must be strictly in the future (got {raw}, now {ref.isoformat()})"
        )
    return parsed
