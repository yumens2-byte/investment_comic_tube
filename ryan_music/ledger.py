"""Idempotent publish ledger with fail-closed duplicate and unknown-outcome guards."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ryan_music.security import validate_reupload_tag


class DuplicatePublishError(RuntimeError):
    """Raised when an entry with the same ledger key already exists."""


def build_ledger_key(
    track_slug: str, publish_date_kst: str, reupload_tag: str | None = None
) -> str:
    tag = validate_reupload_tag(reupload_tag)
    base = f"{track_slug.strip()}@{publish_date_kst.strip()}"
    return f"{base}#{tag}" if tag else base


class PublishLedger:
    """JSON file ledger persisted in `artifacts/ryan_music/ledger.json`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._entries: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._entries = {}
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Ledger file {self.path} must be a JSON object")
        self._entries = data

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._entries, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def get(self, key: str) -> dict[str, Any] | None:
        return self._entries.get(key)

    def assert_not_claimed(self, key: str) -> None:
        existing = self._entries.get(key)
        if existing is not None:
            status = existing.get("status", "unknown")
            raise DuplicatePublishError(
                f"Ledger key {key!r} already exists with status={status!r}. "
                "To intentionally re-upload, specify a unique --reupload-tag "
                "after verifying YouTube Studio."
            )

    def claim_uploading(
        self,
        key: str,
        *,
        track_slug: str,
        title: str,
        publish_at: str,
        sha256: str,
    ) -> None:
        self.assert_not_claimed(key)
        self._entries[key] = {
            "status": "uploading",
            "track_slug": track_slug,
            "title": title,
            "publish_at": publish_at,
            "sha256": sha256,
            "claimed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.save()

    def mark_published(self, key: str, *, video_id: str) -> None:
        entry = self._entries.setdefault(key, {})
        entry["status"] = "published"
        entry["video_id"] = video_id
        entry["published_at"] = datetime.now(timezone.utc).isoformat()
        self.save()

    def mark_unknown(self, key: str, *, error_summary: str) -> None:
        entry = self._entries.setdefault(key, {})
        entry["status"] = "unknown"
        entry["error"] = error_summary
        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.save()
