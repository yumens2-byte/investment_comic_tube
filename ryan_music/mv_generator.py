"""3-Tier Character Music Video (MV / Shorts) generator with strict Cost Guard.

Tiers:
- Tier 1 (`2.5d`): 4 canonical 9:16 keyframes -> FFmpeg/Pillow 2.5D Ken Burns +
  beat-flash transitions + safe-zone typography/spectrum + -14 LUFS (~$0.27/short)
- Tier 2 (`i2v`): 4 canonical 9:16 keyframes -> fal.ai i2v (4 x 6s) +
  beat-cut audio composition (~$1.71/short)
- Tier 3 (`loop`): 16:9 6-second cinematic background loop for 3m/32m playlists (~$0.43/track)

Safety:
- Read-only access to `assets/refs/` and `src/cast/_canon_data.json`.
- Fail-closed CostGuard blocks BEFORE paid API calls if run cap or monthly cap exceeded.
- Defaults to `dry_run` (0 paid API calls and 0 YouTube writes unless explicitly enabled).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance

from ryan_music.config import (
    ARTIFACTS_DIR,
    EXIT_AUTH_REQUIRED,
    EXIT_BLOCKED,
    EXIT_ERROR,
    EXIT_OK,
    KST,
)
from ryan_music.mood_storyboard import CanonLintError, SceneCut, build_track_storyboard
from ryan_music.security import ValidationError, mask_secrets, sha256_file
from ryan_music.shorts_renderer import (
    DEFAULT_CLIP_SEC,
    DEFAULT_FPS,
    HEIGHT,
    WIDTH,
    compute_spectrum_frames,
    find_best_highlight_start,
    get_track_entry,
    load_catalog,
    load_font,
    master_audio_clip,
)

# Verified unit costs from README_CAST.md
KEYFRAME_UNIT_USD = 0.067
I2V_PER_SEC_USD = 0.060
DEFAULT_RUN_CAP_USD = 2.50
DEFAULT_MONTH_CAP_USD = 15.00
DEFAULT_COST_LEDGER_PATH = ARTIFACTS_DIR / "mv_cost_ledger.json"
DEFAULT_KEYFRAME_MODEL = "gemini-3.1-flash-image"
DEFAULT_I2V_MODEL = "fal-ai/minimax/video-01-live/image-to-video"


class BudgetExceededError(RuntimeError):
    """Raised before calling any paid generation API when cost cap would be exceeded."""


def estimate_tier_cost_usd(
    tier: str, *, num_cuts: int = 4, clip_sec: float = DEFAULT_CLIP_SEC, generate_keyframes: bool = True
) -> float:
    kf_cost = (num_cuts * KEYFRAME_UNIT_USD) if generate_keyframes else 0.0
    if tier == "2.5d":
        return round(kf_cost, 3)
    if tier == "i2v":
        return round(kf_cost + clip_sec * I2V_PER_SEC_USD, 3)
    if tier == "loop":
        kf_loop = KEYFRAME_UNIT_USD if generate_keyframes else 0.0
        return round(kf_loop + min(clip_sec, 6.0) * I2V_PER_SEC_USD, 3)
    raise ValidationError(f"Unsupported tier: {tier!r}")


class CostGuard:
    """Fail-closed per-run and monthly USD spend tracker for Character MV generation."""

    def __init__(
        self,
        ledger_path: Path = DEFAULT_COST_LEDGER_PATH,
        *,
        run_cap_usd: float = DEFAULT_RUN_CAP_USD,
        month_cap_usd: float = DEFAULT_MONTH_CAP_USD,
        month_key: str | None = None,
    ) -> None:
        self.ledger_path = ledger_path
        self.run_cap_usd = float(run_cap_usd)
        self.month_cap_usd = float(month_cap_usd)
        self.month_key = month_key or datetime.now(KST).strftime("%Y-%m")
        self.run_spent_usd = 0.0
        self._data: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        if self.ledger_path.exists():
            self._data = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        else:
            self._data = {"months": {}}

    def save(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ledger_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.ledger_path)

    @property
    def month_spent_usd(self) -> float:
        return float(self._data.get("months", {}).get(self.month_key, 0.0))

    def check_allowed(self, planned_usd: float) -> None:
        if self.run_spent_usd + planned_usd > self.run_cap_usd + 1e-9:
            raise BudgetExceededError(
                f"Run cost cap exceeded: spent=${self.run_spent_usd:.3f} + "
                f"planned=${planned_usd:.3f} > cap=${self.run_cap_usd:.2f}"
            )
        if self.month_spent_usd + planned_usd > self.month_cap_usd + 1e-9:
            raise BudgetExceededError(
                f"Monthly cost cap exceeded ({self.month_key}): spent=${self.month_spent_usd:.3f} + "
                f"planned=${planned_usd:.3f} > cap=${self.month_cap_usd:.2f}"
            )

    def reserve(self, amount_usd: float) -> None:
        self.check_allowed(amount_usd)
        self.run_spent_usd = round(self.run_spent_usd + amount_usd, 4)
        months = self._data.setdefault("months", {})
        months[self.month_key] = round(float(months.get(self.month_key, 0.0)) + amount_usd, 4)
        self.save()


def _prepare_overscan_image(img_path: Path, target_w: int = WIDTH, target_h: int = HEIGHT, overscan: float = 1.14) -> Image.Image:
    """Scale and center-crop image to overscanned canvas for smooth 2.5D Ken Burns motion."""
    ow = int(round(target_w * overscan))
    oh = int(round(target_h * overscan))
    raw = Image.open(img_path).convert("RGB")
    scale = max(ow / raw.width, oh / raw.height)
    nw, nh = int(round(raw.width * scale)), int(round(raw.height * scale))
    resized = raw.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - ow) // 2
    top = (nh - oh) // 2
    return resized.crop((left, top, left + ow, top + oh))


def _sample_ken_burns_frame(overscan_img: Image.Image, progress: float, motion: str) -> Image.Image:
    """Extract a smooth 1080x1920 viewport from the overscanned image according to motion type."""
    ow, oh = overscan_img.size
    # Ease-in-out curve for cinematic smoothness
    p = 0.5 - 0.5 * float(np.cos(np.pi * np.clip(progress, 0.0, 1.0)))
    max_dx = ow - WIDTH
    max_dy = oh - HEIGHT

    if motion == "zoom_in":
        zoom = 1.0 + 0.11 * p
        vw, vh = int(WIDTH / zoom * (ow / WIDTH)), int(HEIGHT / zoom * (oh / HEIGHT))
        vw = min(ow, max(WIDTH, int(ow - max_dx * p * 0.92)))
        vh = int(round(vw * HEIGHT / WIDTH))
        x0 = (ow - vw) // 2
        y0 = (oh - vh) // 2
    elif motion == "zoom_out":
        vw = min(ow, max(WIDTH, int(ow - max_dx * (1.0 - p) * 0.92)))
        vh = int(round(vw * HEIGHT / WIDTH))
        x0 = (ow - vw) // 2
        y0 = (oh - vh) // 2
    elif motion == "punch_zoom":
        # Fast energetic push-in during first 45% then steady creep
        fast_p = min(1.0, progress * 1.8)
        eased = 1.0 - (1.0 - fast_p) ** 3
        vw = min(ow, max(WIDTH, int(ow - max_dx * (0.15 + 0.80 * eased))))
        vh = int(round(vw * HEIGHT / WIDTH))
        x0 = (ow - vw) // 2
        y0 = max(0, (oh - vh) // 2 - int(max_dy * 0.12))
    elif motion == "pan_right":
        vw, vh = WIDTH + int(max_dx * 0.25), HEIGHT + int(max_dy * 0.25)
        vw = min(ow, vw)
        vh = min(oh, int(round(vw * HEIGHT / WIDTH)))
        x0 = int((ow - vw) * p)
        y0 = (oh - vh) // 2
    elif motion == "pan_left":
        vw, vh = WIDTH + int(max_dx * 0.25), HEIGHT + int(max_dy * 0.25)
        vw = min(ow, vw)
        vh = min(oh, int(round(vw * HEIGHT / WIDTH)))
        x0 = int((ow - vw) * (1.0 - p))
        y0 = (oh - vh) // 2
    else:
        vw, vh = WIDTH, HEIGHT
        x0, y0 = max_dx // 2, max_dy // 2

    crop = overscan_img.crop((x0, y0, x0 + vw, y0 + vh))
    if crop.size != (WIDTH, HEIGHT):
        return crop.resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)
    return crop


def _build_mv_hud_overlays(track: dict[str, Any]) -> tuple[Image.Image, Image.Image]:
    """Return (persistent_bottom_hud, intro_top_hook_hud) so hero faces in Cuts 2-4 stay unobstructed."""
    preset = track["shorts_preset"]
    r1, g1, b1 = preset["accent_primary"]
    r2, g2, b2 = preset["accent_secondary"]

    ys = np.linspace(0.0, 1.0, HEIGHT)[:, None]

    # 1. Persistent bottom HUD + subtle top edge watermark only
    bot_arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    bot_scrim = np.where(ys > 0.64, 215 * ((ys - 0.64) / 0.36), 0.0)
    top_edge = np.where(ys < 0.09, 120 * (1.0 - ys / 0.09), 0.0)
    bot_arr[:, :, 3] = np.clip(bot_scrim + top_edge, 0, 225).astype(np.uint8)
    bottom_hud = Image.fromarray(bot_arr, mode="RGBA")
    bdraw = ImageDraw.Draw(bottom_hud)

    def _center(draw_obj: ImageDraw.ImageDraw, y: int, text: str, font: Any, fill: tuple[int, int, int, int], sh: int = 3) -> None:
        bb = draw_obj.textbbox((0, 0), text, font=font)
        tw = bb[2] - bb[0]
        x = int((WIDTH - tw) / 2)
        draw_obj.text((x + sh, y + sh), text, font=font, fill=(0, 0, 0, 210))
        draw_obj.text((x, y), text, font=font, fill=fill)

    wm_font = load_font(22, bold=False)
    _center(bdraw, 98, "RYAN RYU  |  EDT UNIVERSE  ·  OFFICIAL CHARACTER MV", wm_font, (230, 236, 248, 195), 2)

    title_font = load_font(42, bold=True)
    sub_font = load_font(27, bold=False)
    _center(bdraw, 1386, track["title"], title_font, (255, 255, 255, 255), 3)
    _center(bdraw, 1442, preset["subtitle"], sub_font, (220, 228, 242, 230), 2)

    cta_font = load_font(30, bold=True)
    cta_text = preset["cta_text"]
    cb = bdraw.textbbox((0, 0), cta_text, font=cta_font)
    cw = min(800, (cb[2] - cb[0]) + 64)
    ch = 64
    cx0, cy0 = (WIDTH - cw) // 2, 1492
    bdraw.rounded_rectangle(
        [cx0, cy0, cx0 + cw, cy0 + ch],
        radius=32,
        fill=(12, 16, 26, 215),
        outline=(r2, g2, b2, 235),
        width=3,
    )
    _center(bdraw, cy0 + 14, cta_text, cta_font, (255, 255, 255, 255), 2)

    # 2. Intro-only Top Hook HUD (displayed 0.0s..3.6s, smooth fade-out 3.6s..4.2s)
    top_arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    top_scrim = np.where(ys < 0.23, 195 * (1.0 - ys / 0.23), 0.0)
    top_arr[:, :, 3] = np.clip(top_scrim, 0, 210).astype(np.uint8)
    top_hud = Image.fromarray(top_arr, mode="RGBA")
    tdraw = ImageDraw.Draw(top_hud)

    pill_font = load_font(29, bold=True)
    pill_text = preset["pill_text"]
    pb = tdraw.textbbox((0, 0), pill_text, font=pill_font)
    pw = (pb[2] - pb[0]) + 52
    ph = 52
    px0, py0 = (WIDTH - pw) // 2, 142
    tdraw.rounded_rectangle(
        [px0, py0, px0 + pw, py0 + ph],
        radius=26,
        fill=(12, 16, 26, 185),
        outline=(r1, g1, b1, 240),
        width=3,
    )
    _center(tdraw, py0 + 9, pill_text, pill_font, (255, 255, 255, 255), 2)

    hook_font = load_font(48, bold=True)
    _center(tdraw, 212, preset["hook_line1"], hook_font, (255, 255, 255, 255), 4)
    _center(tdraw, 276, preset["hook_line2"], hook_font, (r1, g1, b1, 255), 4)

    return bottom_hud, top_hud


def render_25d_character_mv(
    *,
    track: dict[str, Any],
    scenes: list[SceneCut],
    keyframe_paths: list[Path],
    audio_path: Path,
    output_mp4: Path,
    clip_sec: float = DEFAULT_CLIP_SEC,
    fps: int = DEFAULT_FPS,
    explicit_start_sec: float | None = None,
    qa_dir: Path | None = None,
) -> dict[str, Any]:
    """Render Tier 1 2.5D multi-cut Character Shorts MV with Ken Burns, beat-flash, & -14 LUFS."""
    if len(keyframe_paths) != len(scenes):
        raise ValidationError(
            f"Expected {len(scenes)} keyframes matching storyboard cuts, got {len(keyframe_paths)}"
        )
    for kp in keyframe_paths:
        if not kp.exists():
            raise ValidationError(f"Keyframe image not found: {kp}")

    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    if qa_dir is not None:
        qa_dir.mkdir(parents=True, exist_ok=True)

    if explicit_start_sec is not None:
        start_sec = max(0.0, float(explicit_start_sec))
        _, total_sec = find_best_highlight_start(audio_path, clip_sec=clip_sec, min_start_sec=0.0)
    else:
        min_start = float(track["shorts_preset"].get("min_start_sec", 22.0))
        start_sec, total_sec = find_best_highlight_start(
            audio_path, clip_sec=clip_sec, min_start_sec=min_start
        )

    mastered_wav = output_mp4.with_suffix(".mastered.wav")
    qa_frames: list[str] = []
    try:
        ln_stats = master_audio_clip(audio_path, start_sec, clip_sec, mastered_wav)
        num_frames = max(1, int(round(fps * clip_sec)))
        bars, bass = compute_spectrum_frames(mastered_wav, num_frames=num_frames, fps=fps, n_bars=28)
        overscan_imgs = [_prepare_overscan_image(p) for p in keyframe_paths]
        bottom_hud, top_hud = _build_mv_hud_overlays(track)

        ffmpeg_cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{WIDTH}x{HEIGHT}",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
            "-i",
            str(mastered_wav),
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-level",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "19",
            "-preset",
            "fast",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
        proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE)
        assert proc.stdin is not None

        n_cuts = len(scenes)
        frames_per_cut = max(1, num_frames // n_cuts)
        xfade_frames = max(1, int(round(fps * 0.25)))
        qa_indices = {
            min(num_frames - 1, c * frames_per_cut + frames_per_cut // 2): c + 1
            for c in range(n_cuts)
        }
        # Show intro top hook banner during first cut (up to 4.2s, fade out over last 0.6s)
        hook_hold_sec = min(3.6, max(0.5, clip_sec * 0.16))
        hook_end_sec = min(4.2, max(0.8, clip_sec * 0.20))

        preset = track["shorts_preset"]
        r1, g1, b1 = preset["accent_primary"]
        r2, g2, b2 = preset["accent_secondary"]
        n_bars = bars.shape[1]
        bar_area_w = 620
        bar_x0 = (WIDTH - bar_area_w) // 2
        bar_gap = 8
        bar_w = (bar_area_w - bar_gap * (n_bars - 1)) // n_bars
        vis_cy = 1335
        max_bar_h = 68

        for f_idx in range(num_frames):
            cut_idx = min(n_cuts - 1, f_idx // frames_per_cut)
            local_f = f_idx - cut_idx * frames_per_cut
            local_prog = local_f / max(1, frames_per_cut - 1)

            base_rgb = _sample_ken_burns_frame(
                overscan_imgs[cut_idx], local_prog, scenes[cut_idx].motion
            )

            # Crossfade + crisp anime beat-flash at cut boundary
            if cut_idx > 0 and local_f < xfade_frames:
                blend_t = local_f / float(xfade_frames)
                prev_rgb = _sample_ken_burns_frame(
                    overscan_imgs[cut_idx - 1], 1.0, scenes[cut_idx - 1].motion
                )
                base_rgb = Image.blend(prev_rgb, base_rgb, blend_t)
                # Subtle energy flash peak right at cut entry
                flash = 1.0 + 0.24 * (1.0 - blend_t)
                base_rgb = ImageEnhance.Brightness(base_rgb).enhance(flash)
            else:
                # Subtle bass-reactive brightness breath (+0..5%)
                pulse = 1.0 + 0.05 * float(bass[f_idx])
                base_rgb = ImageEnhance.Brightness(base_rgb).enhance(pulse)

            frame_rgba = Image.alpha_composite(base_rgb.convert("RGBA"), bottom_hud)
            t_sec = f_idx / float(fps)
            if t_sec <= hook_hold_sec:
                frame_rgba = Image.alpha_composite(frame_rgba, top_hud)
            elif t_sec < hook_end_sec:
                fade_alpha = max(0.0, 1.0 - (t_sec - hook_hold_sec) / max(0.01, hook_end_sec - hook_hold_sec))
                t_mod = top_hud.copy()
                t_mod.putalpha(t_mod.split()[3].point(lambda p: int(p * fade_alpha)))
                frame_rgba = Image.alpha_composite(frame_rgba, t_mod)
            draw = ImageDraw.Draw(frame_rgba)

            # Compact translucent spectrum strip (Y: 1301..1369)
            for i in range(n_bars):
                bh = max(8, int(float(bars[f_idx, i]) * max_bar_h))
                bx = bar_x0 + i * (bar_w + bar_gap)
                t = i / max(1, n_bars - 1)
                cr = int(r1 * (1 - t) + r2 * t)
                cg = int(g1 * (1 - t) + g2 * t)
                cb = int(b1 * (1 - t) + b2 * t)
                draw.rounded_rectangle(
                    [bx, vis_cy - bh // 2, bx + bar_w, vis_cy + bh // 2],
                    radius=bar_w // 2,
                    fill=(cr, cg, cb, 225),
                )

            rgb_out = frame_rgba.convert("RGB")
            if qa_dir is not None and f_idx in qa_indices:
                cut_num = qa_indices[f_idx]
                qpath = qa_dir / f"{track['slug']}_cut{cut_num}_qa.png"
                rgb_out.save(qpath, quality=92)
                qa_frames.append(str(qpath))
            proc.stdin.write(rgb_out.tobytes())

        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg 2.5D MV render failed (exit {rc})")
    finally:
        mastered_wav.unlink(missing_ok=True)

    return {
        "tier": "2.5d",
        "track_slug": track["slug"],
        "output_mp4": str(output_mp4),
        "sha256": sha256_file(output_mp4),
        "size_bytes": output_mp4.stat().st_size,
        "source_duration_sec": round(total_sec, 2),
        "start_sec": round(start_sec, 2),
        "end_sec": round(start_sec + clip_sec, 2),
        "clip_sec": clip_sec,
        "output_i_lufs": ln_stats.get("output_i"),
        "output_tp_dbtp": ln_stats.get("output_tp"),
        "qa_frames": qa_frames,
    }


def render_cinematic_loop(
    keyframe_path: Path, output_mp4: Path, *, loop_sec: float = 6.0, fps: int = 24
) -> dict[str, Any]:
    """Render Tier 3 seamless 16:9 (1920x1080) subtle breathing loop for 3m/32m playlists."""
    if not keyframe_path.exists():
        raise ValidationError(f"Keyframe image not found: {keyframe_path}")
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    w, h = 1920, 1080
    overscan = _prepare_overscan_image(keyframe_path, target_w=w, target_h=h, overscan=1.06)
    ow, oh = overscan.size
    num_frames = max(1, int(round(loop_sec * fps)))

    proc = subprocess.Popen(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h}",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "20",
            "-preset",
            "fast",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    for f_idx in range(num_frames):
        # Symmetric cosine wave -> seamless loop start==end
        wave = 0.5 - 0.5 * float(np.cos(2.0 * np.pi * f_idx / num_frames))
        vw = int(ow - (ow - w) * wave)
        vh = int(round(vw * h / w))
        x0, y0 = (ow - vw) // 2, (oh - vh) // 2
        frame = overscan.crop((x0, y0, x0 + vw, y0 + vh)).resize((w, h), Image.Resampling.BILINEAR)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg loop render failed (exit {rc})")

    return {
        "tier": "loop",
        "output_mp4": str(output_mp4),
        "size_bytes": output_mp4.stat().st_size,
        "loop_sec": loop_sec,
        "resolution": f"{w}x{h}",
    }


def generate_keyframe_with_gemini(
    cut: SceneCut,
    out_path: Path,
    *,
    cost_guard: CostGuard,
    genai_client: Any | None = None,
    model: str = DEFAULT_KEYFRAME_MODEL,
) -> Path:
    """Generate a single canonical 9:16 keyframe via Gemini using existing REF images."""
    cost_guard.reserve(KEYFRAME_UNIT_USD)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if genai_client is None:
        api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise ValidationError("GEMINI_API_KEY is required when --generate-assets is enabled")
        from google import genai

        genai_client = genai.Client(api_key=api_key)

    contents: list[Any] = [cut.full_prompt_en]
    for rp in cut.ref_paths:
        contents.append(Image.open(rp).convert("RGB"))

    resp = genai_client.models.generate_content(model=model, contents=contents)
    # Extract first image part from response
    for cand in getattr(resp, "candidates", []) or []:
        for part in getattr(cand.content, "parts", []) or []:
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                out_path.write_bytes(inline.data)
                return out_path
    raise RuntimeError(f"Gemini keyframe response contained no image data for cut {cut.cut_index}")


def generate_i2v_clip_with_fal(
    keyframe_path: Path,
    cut: SceneCut,
    out_mp4: Path,
    *,
    cost_guard: CostGuard,
    fal_module: Any | None = None,
    model: str = DEFAULT_I2V_MODEL,
) -> Path:
    """Animate a canonical keyframe via fal.ai image-to-video with cost reservation."""
    cost_guard.reserve(round(cut.duration_sec * I2V_PER_SEC_USD, 4))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    if fal_module is None:
        if not (os.environ.get("FAL_KEY") or os.environ.get("FAL_AI_KEY")):
            raise ValidationError("FAL_AI_KEY (or FAL_KEY) is required for --tier i2v")
        import fal_client as fal_module

    image_url = fal_module.upload_file(str(keyframe_path))
    result = fal_module.subscribe(
        model,
        arguments={
            "prompt": f"{cut.situation_en} Smooth cinematic camera motion, dynamic lighting. No text.",
            "image_url": image_url,
        },
    )
    video_url = (result or {}).get("video", {}).get("url")
    if not video_url:
        raise RuntimeError(f"fal i2v returned no video url for cut {cut.cut_index}")

    import requests

    resp = requests.get(video_url, timeout=120)
    resp.raise_for_status()
    out_mp4.write_bytes(resp.content)
    return out_mp4


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="RYAN RYU | EDT 세계관·음악 — 3-Tier Canonical Character MV Generator"
    )
    p.add_argument("--track", required=True, help="Track slug from ryan_music/catalog.json")
    p.add_argument("--tier", default="2.5d", choices=["2.5d", "i2v", "loop"])
    p.add_argument("--audio-file", help="Local audio/mp4 path (required when rendering video)")
    p.add_argument("--keyframes-dir", help="Directory containing pre-generated cut1..cut4 images ($0 API mode)")
    p.add_argument("--clip-sec", type=float, default=DEFAULT_CLIP_SEC)
    p.add_argument("--start-sec", type=float, default=None)
    p.add_argument("--output-dir", default=str(ARTIFACTS_DIR / "mv"))
    p.add_argument("--cost-ledger", default=str(DEFAULT_COST_LEDGER_PATH))
    p.add_argument("--run-cap-usd", type=float, default=float(os.environ.get("RYAN_MV_RUN_CAP_USD", DEFAULT_RUN_CAP_USD)))
    p.add_argument("--month-cap-usd", type=float, default=float(os.environ.get("RYAN_MV_MONTH_CAP_USD", DEFAULT_MONTH_CAP_USD)))
    p.add_argument("--generate-assets", action="store_true", help="Call paid Gemini/fal APIs (default: dry-run/local only)")
    return p


def run_mv_pipeline(
    args: argparse.Namespace,
    *,
    genai_client: Any | None = None,
    fal_module: Any | None = None,
) -> tuple[int, dict[str, Any]]:
    load_catalog()
    track = get_track_entry(args.track)
    scenes = build_track_storyboard(args.track, clip_sec=args.clip_sec)

    planned_cost = estimate_tier_cost_usd(
        args.tier,
        num_cuts=len(scenes),
        clip_sec=args.clip_sec,
        generate_keyframes=bool(args.generate_assets and not args.keyframes_dir),
    )
    cost_guard = CostGuard(
        Path(args.cost_ledger),
        run_cap_usd=args.run_cap_usd,
        month_cap_usd=args.month_cap_usd,
    )
    if args.generate_assets:
        cost_guard.check_allowed(planned_cost)

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Pure storyboard dry-run (0 paid calls, 0 video rendering) if neither keyframes nor generate-assets given
    if not args.keyframes_dir and not args.generate_assets:
        return EXIT_OK, {
            "status": "dry_run_plan_ok",
            "track_slug": track["slug"],
            "tier": args.tier,
            "estimated_cost_usd": planned_cost,
            "run_cap_usd": args.run_cap_usd,
            "month_cap_usd": args.month_cap_usd,
            "cuts": [
                {
                    "cut_index": s.cut_index,
                    "characters": list(s.characters),
                    "motion": s.motion,
                    "ref_paths": list(s.ref_paths),
                    "prompt_preview": s.full_prompt_en[:180],
                }
                for s in scenes
            ],
        }

    # Resolve or generate keyframes
    keyframe_paths: list[Path] = []
    if args.keyframes_dir:
        kf_dir = Path(args.keyframes_dir)
        for s in scenes:
            matches = sorted(kf_dir.glob(f"*cut{s.cut_index}*.*"))
            if not matches:
                raise ValidationError(f"Missing keyframe matching '*cut{s.cut_index}*.*' in {kf_dir}")
            keyframe_paths.append(matches[0])
    else:
        for s in scenes:
            kf_out = out_dir / "keyframes" / f"{track['slug']}_cut{s.cut_index}.png"
            keyframe_paths.append(
                generate_keyframe_with_gemini(
                    s, kf_out, cost_guard=cost_guard, genai_client=genai_client
                )
            )

    if args.tier == "loop":
        res = render_cinematic_loop(
            keyframe_paths[0], out_dir / f"loop_{track['slug']}_16x9.mp4", loop_sec=min(args.clip_sec, 6.0)
        )
        res["status"] = "rendered"
        res["run_spent_usd"] = cost_guard.run_spent_usd
        return EXIT_OK, res

    if args.tier == "i2v":
        clips: list[str] = []
        for s, kp in zip(scenes, keyframe_paths):
            clip_out = out_dir / "i2v_cuts" / f"{track['slug']}_cut{s.cut_index}.mp4"
            generate_i2v_clip_with_fal(
                kp, s, clip_out, cost_guard=cost_guard, fal_module=fal_module
            )
            clips.append(str(clip_out))
        return EXIT_OK, {
            "status": "i2v_cuts_generated",
            "tier": "i2v",
            "track_slug": track["slug"],
            "clips": clips,
            "run_spent_usd": cost_guard.run_spent_usd,
        }

    # Tier 1: 2.5D render
    if not args.audio_file:
        raise ValidationError("--audio-file is required to render 2.5d MV")
    audio_path = Path(args.audio_file)
    if not audio_path.exists():
        raise ValidationError(f"Audio file not found: {audio_path}")

    res = render_25d_character_mv(
        track=track,
        scenes=scenes,
        keyframe_paths=keyframe_paths,
        audio_path=audio_path,
        output_mp4=out_dir / f"mv_25d_{track['slug']}.mp4",
        clip_sec=args.clip_sec,
        explicit_start_sec=args.start_sec,
        qa_dir=out_dir / "qa",
    )
    res["status"] = "rendered"
    res["run_spent_usd"] = cost_guard.run_spent_usd
    return EXIT_OK, res


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        code, result = run_mv_pipeline(args)
    except (ValidationError, CanonLintError, BudgetExceededError, KeyError) as exc:
        print(json.dumps({"status": "blocked", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_BLOCKED
    except Exception as exc:
        print(json.dumps({"status": "error", "error": mask_secrets(str(exc))}, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
