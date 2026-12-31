"""Read-only canonical character loader for RYAN RYU Character MV pipeline.

Design invariant:
    Strictly READ-ONLY access to existing `src/cast/_canon_data.json` and
    `assets/refs/*.png` (0 modifications to existing source/asset files).
    Adds only the main-persona developer reference `ryan_music/refs/ref_main_dev.png`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ryan_music.config import PACKAGE_DIR, REPO_ROOT

CAST_CANON_JSON = REPO_ROOT / "src" / "cast" / "_canon_data.json"
ASSETS_REFS_DIR = REPO_ROOT / "assets" / "refs"
RYAN_REFS_DIR = PACKAGE_DIR / "refs"

HERO_REF_FILES: dict[str, Path] = {
    "EDT": ASSETS_REFS_DIR / "ref_edt_rcl07b.png",
    "FG-01": ASSETS_REFS_DIR / "ref_fg01_v3.png",
    "LEV-01": ASSETS_REFS_DIR / "ref_lev01.png",
    "MAIN_DEV": RYAN_REFS_DIR / "ref_main_dev.png",
}

MAIN_DEV_CANON: dict[str, str] = {
    "prompt_en": (
        "MAIN_DEV, a Korean software developer in his late 30s at 4 AM inside a dimly lit "
        "high-rise coding studio: charcoal-black minimalist hoodie, glasses, studio over-ear "
        "headphones around his neck, sitting at a dark wood desk with three monitors displaying "
        "abstract blurred code lines, warm amber desk lamp, steaming coffee mug, rainy neon city "
        "skyline outside"
    ),
    "negative_en": "no D emblem, no armor, no weapons, no readable text, no letters, no numbers",
    "persona_kr": "15년차 금융개발자 본캐. 새벽 4시 코드와 차트 사이에서 밤을 버티는 창작자.",
}


@dataclass(frozen=True)
class CharacterSpec:
    name: str
    prompt_en: str
    negative_en: str
    ref_path: Path | None


def load_character_canon(canon_path: Path = CAST_CANON_JSON) -> dict[str, CharacterSpec]:
    """Load canonical video character specs read-only from `_canon_data.json` + MAIN_DEV."""
    raw: dict[str, Any] = json.loads(canon_path.read_text(encoding="utf-8"))
    chars_raw: dict[str, Any] = raw.get("_cast_video_canon", {}).get("characters", {})

    specs: dict[str, CharacterSpec] = {}
    for name, entry in chars_raw.items():
        ref = HERO_REF_FILES.get(name)
        specs[name] = CharacterSpec(
            name=name,
            prompt_en=str(entry.get("prompt_en", "")).strip(),
            negative_en=str(entry.get("negative_en", "")).strip(),
            ref_path=ref if (ref and ref.exists()) else None,
        )

    dev_ref = HERO_REF_FILES["MAIN_DEV"]
    specs["MAIN_DEV"] = CharacterSpec(
        name="MAIN_DEV",
        prompt_en=MAIN_DEV_CANON["prompt_en"],
        negative_en=MAIN_DEV_CANON["negative_en"],
        ref_path=dev_ref if dev_ref.exists() else None,
    )
    return specs


def resolve_ref_images(
    character_names: list[str], canon: dict[str, CharacterSpec]
) -> list[Path]:
    """Return deduplicated existing REF image paths for characters appearing in a scene."""
    paths: list[Path] = []
    seen: set[Path] = set()
    for name in character_names:
        spec = canon.get(name)
        if spec and spec.ref_path and spec.ref_path.exists() and spec.ref_path not in seen:
            seen.add(spec.ref_path)
            paths.append(spec.ref_path)
    return paths
