"""10-track mood-to-character 4-cut storyboard builder and strict Canon Lock Linter."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ryan_music.canon_loader import CharacterSpec, load_character_canon, resolve_ref_images

NO_TEXT_DIRECTIVE = (
    "STRICTLY NO text, NO letters, NO numbers, NO chart labels, NO subtitles, "
    "NO logos, NO watermarks, NO lip-sync singing."
)

# Forbidden pattern checks enforced by Canon Lock Linter
_D_EMBLEM_RE = re.compile(r"(?i)\b(?:golden\s+)?d[\s-]*emblem\b")
_LEV_FORBIDDEN_RE = re.compile(r"(?i)\b(tiger|animal-human|furry|mechanical\s+armor|platinum\s+white)\b")
_FG_FORBIDDEN_RE = re.compile(r"(?i)\b(ponytail|bob\s+cut|short\s+hair|blonde|silver\s+hair|retro\s+style)\b")
_TEXT_LEAK_RE = re.compile(r"(?i)\b(display\s+text|render\s+text|subtitle\s+text|with\s+caption|written\s+words)\b")


class CanonLintError(ValueError):
    """Raised when a generated MV scene prompt violates EDT Character Canon rules."""


@dataclass(frozen=True)
class SceneCut:
    cut_index: int
    start_sec: float
    duration_sec: float
    characters: tuple[str, ...]
    motion: str  # zoom_in | pan_right | punch_zoom | zoom_out | pan_left
    situation_en: str
    full_prompt_en: str
    ref_paths: tuple[str, ...]


# Complete 10-track mood x existing YouTube character storyboard table (4 cuts x 6s = 24s)
TRACK_STORYBOARDS: dict[str, dict[str, Any]] = {
    "rise_up_edt": {
        "recommended_tier": "i2v",
        "mood_en": "high-energy J-Rock storm anthem, electric blue and molten gold contrast, heavy rain",
        "cuts": [
            (
                ("EDT",),
                "zoom_in",
                "Dramatic three-quarter rear-side hero stance on a rain-drenched neon financial skyscraper rooftop at night, red cape whipping in storm wind, lightning arcing over the city skyline.",
            ),
            (
                ("EDT",),
                "punch_zoom",
                "Intense medium close-up in pouring rain as EDT grips his massive two-handed chainsaw across his chest, bright blue electric arcs erupting along the spinning chain and illuminating his fierce glowing golden eyes.",
            ),
            (
                ("EDT", "Debt Titan"),
                "pan_right",
                "Dynamic wide mid-air action clash on a rain-soaked financial avenue at night, EDT slashing with blinding blue chainsaw energy straight into the colossal Debt Titan wrapped in chains and molten lava cracks.",
            ),
            (
                ("EDT",),
                "zoom_out",
                "Epic low-angle victorious finale atop the neon financial tower as storm clouds split into golden dawn lightning, EDT raising his crackling blue chainsaw skyward in a fierce roar.",
            ),
        ],
    },
    "close_the_bell": {
        "recommended_tier": "i2v",
        "mood_en": "melancholic late-night electric piano after US market close, rainy teal and warm amber glow",
        "cuts": [
            (
                ("FG-01",),
                "zoom_in",
                "Quiet high-rise trading observatory after midnight, FG-01 calmly standing by rain-streaked glass as abstract violet holographic light panels softly fade out around her.",
            ),
            (
                ("EDT",),
                "pan_left",
                "Reflective side silhouette of EDT resting calmly indoors beside a tall window overlooking the quiet rainy financial skyline, chainsaw powered down to a faint blue glow.",
            ),
            (
                ("FG-01", "EDT"),
                "zoom_out",
                "Wide atmospheric shot of FG-01 and EDT standing peacefully apart on a quiet wet observation balcony overlooking glowing city bokeh under gentle rain.",
            ),
            (
                ("EDT",),
                "zoom_in",
                "Soft pre-dawn amber horizon breaking over rain-slicked neon towers as EDT gazes calmly toward the coming morning.",
            ),
        ],
    },
    "after_the_bell": {
        "recommended_tier": "2.5d",
        "mood_en": "introspective alternative rock, misty empty Wall Street avenue after closing bell",
        "cuts": [
            (
                ("EDT",),
                "zoom_in",
                "Empty mist-covered financial district street glowing under warm streetlights after rain, EDT standing quietly in the distance with red cape draped still.",
            ),
            (
                ("EDT",),
                "pan_right",
                "Cinematic rear tracking shot of EDT walking slowly down the rain-reflective financial avenue, ambient neon reflections shimmering in puddles.",
            ),
            (
                ("EDT",),
                "zoom_out",
                "Low-angle reflection in a wide rain puddle showing EDT's armored silhouette beneath towering foggy skyscrapers.",
            ),
            (
                ("EDT",),
                "zoom_in",
                "Calm close-up profile of EDT looking up toward clearing midnight clouds with steady golden eyes.",
            ),
        ],
    },
    "pan_ggan_nom": {
        "recommended_tier": "2.5d",
        "mood_en": "tense cyber-noir hip-hop, crimson scanning beams vs violet neon glow",
        "cuts": [
            (
                ("Algorithm Reaper",),
                "zoom_in",
                "Sinister cyber-noir financial tower corridor where Algorithm Reaper sweeps crimson data-scanning beams from its glowing eyes across the dark skyline.",
            ),
            (
                ("FG-01",),
                "punch_zoom",
                "Sharp medium shot of FG-01 emerging from neon mist, drawing her dual violet energy pistols with calm calculating focus.",
            ),
            (
                ("FG-01", "Algorithm Reaper"),
                "pan_right",
                "High-contrast rooftop standoff as FG-01 unleashes four floating violet exposure markers deflecting Algorithm Reaper's crimson scanning beams.",
            ),
            (
                ("FG-01",),
                "zoom_out",
                "Dramatic side-lit silhouette of FG-01 standing poised amid swirling violet neon smoke over the sleeping financial grid.",
            ),
        ],
    },
    "jang_close": {
        "recommended_tier": "2.5d",
        "mood_en": "resolute alternative rock ensemble gathering on night skyline before next session",
        "cuts": [
            (
                ("EDT", "FG-01", "LEV-01"),
                "zoom_out",
                "Three heroes assembling on a wind-swept skyscraper roof overlooking the neon financial district, red cape and glowing auras contrasting against dark storm clouds.",
            ),
            (
                ("EDT", "FG-01"),
                "pan_right",
                "Medium shot of EDT igniting blue chainsaw sparks alongside FG-01 charging her violet dual pistols in synchronized resolve.",
            ),
            (
                ("Volatility Hydra",),
                "punch_zoom",
                "Distant horizon erupting with violent lightning as the colossal Volatility Hydra coils above the dark downtown towers.",
            ),
            (
                ("EDT", "FG-01", "LEV-01"),
                "zoom_in",
                "Heroic silhouette of all three warriors leaping forward together off the neon tower edge toward the storm.",
            ),
        ],
    },
    "palm_knows": {
        "recommended_tier": "2.5d",
        "mood_en": "emotional cinematic soundtrack, 15-year financial developer night studio meeting EDT spirit",
        "cuts": [
            (
                ("MAIN_DEV",),
                "zoom_in",
                "Quiet 4 AM close-up of MAIN_DEV typing steadily at his illuminated mechanical keyboard with warm amber lamp light and steaming coffee.",
            ),
            (
                ("MAIN_DEV", "EDT"),
                "pan_right",
                "Poetic dual-plane frame: MAIN_DEV gazing through the rain-streaked glass window where a faint golden holographic silhouette of EDT stands guard over the neon skyline outside.",
            ),
            (
                ("MAIN_DEV",),
                "zoom_out",
                "Wide moody shot of the quiet high-rise coding studio as night rain gradually softens into faint blue-gold early dawn light.",
            ),
            (
                ("MAIN_DEV",),
                "zoom_in",
                "Focused calm side profile of MAIN_DEV putting on his studio headphones, ready to face the new day.",
            ),
        ],
    },
    "leverage_man": {
        "recommended_tier": "i2v",
        "mood_en": "explosive punk rock adrenaline, molten red-gold aura and shockwave energy",
        "cuts": [
            (
                ("LEV-01",),
                "punch_zoom",
                "Explosive power-up frame in a darkened industrial arena: LEV-01 igniting blazing red-orange hair and swirling red-gold energy aura.",
            ),
            (
                ("LEV-01",),
                "zoom_in",
                "Dynamic low-angle action shot of LEV-01 slamming his massive barbell with three glowing red-gold rings into cracked asphalt, sending molten shockwaves outward.",
            ),
            (
                ("LEV-01", "Volatility Hydra"),
                "pan_right",
                "High-velocity clash under neon lightning as LEV-01 charges straight through crackling arcs unleashed by Volatility Hydra.",
            ),
            (
                ("LEV-01",),
                "zoom_out",
                "Fierce close-up of LEV-01 silhouetted against roaring red-gold flames and sparks, sharp golden eyes blazing.",
            ),
        ],
    },
    "four_shadows": {
        "recommended_tier": "i2v",
        "mood_en": "dark horror-rap noir, glitch shadows, oppressive purple-crimson storm",
        "cuts": [
            (
                ("Debt Titan", "Volatility Hydra", "Algorithm Reaper"),
                "zoom_in",
                "Ominous dark financial canyon shrouded in violet fog where glowing molten red eyes, lightning arcs, and crimson scanner beams emerge from deep shadows.",
            ),
            (
                ("Debt Titan",),
                "pan_left",
                "Towering silhouette of Debt Titan dragging heavy iron chains down a deserted rain-slicked neon street, lava cracks pulsing darkly.",
            ),
            (
                ("Algorithm Reaper", "Volatility Hydra"),
                "punch_zoom",
                "Chaotic neon glitch storm across downtown skyscrapers as Algorithm Reaper flickers beside Volatility Hydra's crackling lightning tendrils.",
            ),
            (
                ("EDT",),
                "zoom_out",
                "Final dramatic flash cutting through pitch darkness: EDT's blinding blue electric chainsaw igniting in the storm, golden eyes piercing the shadows.",
            ),
        ],
    },
    "background_process": {
        "recommended_tier": "2.5d",
        "mood_en": "warm indie rock late-night coding flow, teal monitors and amber desk glow",
        "cuts": [
            (
                ("MAIN_DEV",),
                "zoom_in",
                "Cozy atmospheric 4 AM view of MAIN_DEV immersed in flow at his three-monitor coding desk with soft abstract code lines and warm amber lamp glow.",
            ),
            (
                ("MAIN_DEV",),
                "pan_right",
                "Close ambient shot of steaming ceramic coffee mug, mechanical keyboard, and softly glowing monitors while rain streaks down the studio glass.",
            ),
            (
                ("MAIN_DEV", "FG-01"),
                "zoom_out",
                "Dreamlike cityscape outside MAIN_DEV's window showing subtle violet neon skyline lights evoking FG-01's calm distant watch.",
            ),
            (
                ("MAIN_DEV",),
                "zoom_in",
                "Serene wide view of the glowing coding studio humming quietly like a background process against the sleeping neon city.",
            ),
        ],
    },
    "recompile": {
        "recommended_tier": "2.5d",
        "mood_en": "indie rock lo-fi breakthrough, shifting from tense red alert glow to warm golden-cyan relief",
        "cuts": [
            (
                ("MAIN_DEV",),
                "zoom_in",
                "Moody 4 AM coding studio bathed in tense dim crimson monitor reflections as MAIN_DEV focuses intently on solving a late-night challenge.",
            ),
            (
                ("MAIN_DEV",),
                "punch_zoom",
                "Breakthrough moment as warm cyan and golden light washes gently across MAIN_DEV's desk and glasses, steam rising from his coffee cup.",
            ),
            (
                ("MAIN_DEV", "EDT"),
                "pan_left",
                "Inspiring reflection across the tall studio window: golden dawn breaking over the skyline with a heroic distant silhouette of EDT standing tall.",
            ),
            (
                ("MAIN_DEV",),
                "zoom_out",
                "Peaceful golden-blue morning light entering the coding studio as MAIN_DEV leans back with quiet satisfaction.",
            ),
        ],
    },
}


def lint_scene_prompt(
    characters: tuple[str, ...], prompt_en: str, *, allow_negative_mentions: bool = True
) -> None:
    """Strictly enforce EDT Character Canon lock rules on a scene prompt."""
    # Split off negative clause when checking positive body so "no D emblem" doesn't false-positive
    positive_body = prompt_en.split("NEGATIVE:", 1)[0] if allow_negative_mentions else prompt_en

    if "EDT" not in characters and _D_EMBLEM_RE.search(positive_body):
        raise CanonLintError(
            f"Canon violation (emblem_rule): D emblem appeared in cut without EDT ({characters})."
        )
    if "LEV-01" in characters and "EDT" not in characters and _LEV_FORBIDDEN_RE.search(positive_body):
        raise CanonLintError(
            f"Canon violation (LEV-01): forbidden animal/mechanical armor token in cut ({characters})."
        )
    if "FG-01" in characters and _FG_FORBIDDEN_RE.search(positive_body):
        raise CanonLintError(
            f"Canon violation (FG-01): forbidden hairstyle/retro token in cut ({characters})."
        )
    if _TEXT_LEAK_RE.search(positive_body):
        raise CanonLintError("Canon violation: prompt requests visible screen text/captions.")
    if "NO text" not in prompt_en:
        raise CanonLintError("Canon violation: missing mandatory NO_TEXT_DIRECTIVE.")


def build_track_storyboard(
    track_slug: str,
    *,
    clip_sec: float = 24.0,
    canon: dict[str, CharacterSpec] | None = None,
) -> list[SceneCut]:
    """Assemble and lint the 4-cut canonical storyboard for a given track slug."""
    if track_slug not in TRACK_STORYBOARDS:
        avail = ", ".join(sorted(TRACK_STORYBOARDS))
        raise KeyError(f"Unknown track storyboard {track_slug!r}. Available: {avail}")

    char_canon = canon if canon is not None else load_character_canon()
    entry = TRACK_STORYBOARDS[track_slug]
    mood_en = entry["mood_en"]
    raw_cuts = entry["cuts"]
    cut_dur = round(clip_sec / len(raw_cuts), 3)

    scenes: list[SceneCut] = []
    for idx, (chars, motion, situation_en) in enumerate(raw_cuts):
        char_blocks: list[str] = []
        negatives: list[str] = []
        for cname in chars:
            spec = char_canon.get(cname)
            if spec is None:
                raise CanonLintError(f"Character {cname!r} missing from canonical character sheet.")
            char_blocks.append(spec.prompt_en)
            if spec.negative_en:
                negatives.append(spec.negative_en)

        refs = resolve_ref_images(list(chars), char_canon)
        prompt_parts = [
            f"Cinematic 9:16 anime music video frame. Mood: {mood_en}.",
            "Characters (keep EXACT canonical appearance): " + " | ".join(char_blocks) + ".",
            f"Scene action: {situation_en}",
            NO_TEXT_DIRECTIVE,
        ]
        if negatives:
            prompt_parts.append("NEGATIVE: " + "; ".join(negatives) + ".")
        full_prompt = " ".join(prompt_parts)

        lint_scene_prompt(tuple(chars), full_prompt)

        scenes.append(
            SceneCut(
                cut_index=idx + 1,
                start_sec=round(idx * cut_dur, 3),
                duration_sec=cut_dur,
                characters=tuple(chars),
                motion=motion,
                situation_en=situation_en,
                full_prompt_en=full_prompt,
                ref_paths=tuple(str(p) for p in refs),
            )
        )
    return scenes
