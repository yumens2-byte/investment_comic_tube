"""Production 9:16 Music-to-Shorts renderer for RYAN RYU | EDT 세계관·음악.

Specs:
- 1080x1920, 30 fps, H.264 High yuv420p, AAC-LC 192 kbps 48 kHz stereo, faststart
- Automatic RMS energy peak detection for high-retention Shorts hooks
- 2-pass EBU R128 loudnorm (-14.0 LUFS, -1.5 dBTP) with smooth fade-in/out
- YouTube Shorts safe-zone layout, bass-reactive halo, and 32-band log-FFT visualizer
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from ryan_music.config import CATALOG_PATH

WIDTH = 1080
HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_CLIP_SEC = 24.0
SAMPLE_RATE_ANALYSIS = 22050

_BOLD_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansKR-Bold.ttf",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
]
_REG_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.ttf",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
]


@dataclass(frozen=True)
class ShortRenderSpec:
    slug: str
    output_mp4: Path
    audio_path: Path
    cover_path: Path
    pill_text: str
    hook_line1: str
    hook_line2: str
    track_title: str
    subtitle: str
    cta_text: str
    accent_primary: tuple[int, int, int]
    accent_secondary: tuple[int, int, int]
    clip_sec: float = DEFAULT_CLIP_SEC
    fps: int = DEFAULT_FPS
    min_start_sec: float = 22.0
    explicit_start_sec: float | None = None
    qa_frame_path: Path | None = None


def load_catalog(catalog_path: Path = CATALOG_PATH) -> dict[str, Any]:
    return json.loads(catalog_path.read_text(encoding="utf-8"))


def get_track_entry(slug: str, catalog_path: Path = CATALOG_PATH) -> dict[str, Any]:
    catalog = load_catalog(catalog_path)
    for track in catalog.get("tracks", []):
        if track.get("slug") == slug:
            return track
    available = ", ".join(t.get("slug", "") for t in catalog.get("tracks", []))
    raise KeyError(f"Unknown track slug {slug!r}. Available: {available}")


def _resolve_font_path(candidates: list[str]) -> tuple[str | None, int]:
    for path in candidates:
        if not Path(path).exists():
            continue
        if path.lower().endswith(".ttc"):
            for idx in range(8):
                try:
                    font = ImageFont.truetype(path, size=36, index=idx)
                    if "KR" in " ".join(font.getname()):
                        return path, idx
                except Exception:
                    break
            return path, 0
        return path, 0
    return None, 0


def load_font(size: int, bold: bool = True) -> ImageFont.ImageFont:
    candidates = _BOLD_FONT_CANDIDATES if bold else _REG_FONT_CANDIDATES
    path, idx = _resolve_font_path(candidates)
    if path is None:
        return ImageFont.load_default()
    return ImageFont.truetype(path, size=size, index=idx)


def decode_mono_float(media_path: Path, sr: int = SAMPLE_RATE_ANALYSIS) -> np.ndarray:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-ac",
            "1",
            "-ar",
            str(sr),
            "-f",
            "f32le",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32)


def find_best_highlight_start(
    audio_path: Path,
    clip_sec: float = DEFAULT_CLIP_SEC,
    min_start_sec: float = 22.0,
) -> tuple[float, float]:
    """Locate highest-energy window (skipping intro/outro when track is long enough)."""
    samples = decode_mono_float(audio_path, SAMPLE_RATE_ANALYSIS)
    total_sec = len(samples) / SAMPLE_RATE_ANALYSIS
    if total_sec <= clip_sec + 1.0:
        return 0.0, total_sec

    step = SAMPLE_RATE_ANALYSIS
    num_secs = max(1, int(total_sec))
    sec_rms = np.array(
        [
            float(
                np.sqrt(
                    np.mean(samples[i * step : (i + 1) * step] ** 2) + 1e-12
                )
            )
            for i in range(num_secs)
        ]
    )
    win_len = max(1, int(clip_sec))
    safe_max = max(0, num_secs - win_len - 1)
    start_lo = min(int(min_start_sec), safe_max)
    start_hi = max(start_lo, min(safe_max, max(0, num_secs - win_len - 16)))

    best_start = float(start_lo)
    best_score = -1.0
    for s in range(start_lo, start_hi + 1):
        window = sec_rms[s : s + win_len]
        head_len = min(4, len(window))
        score = float(np.mean(window) * 0.65 + np.mean(window[:head_len]) * 0.35)
        if score > best_score:
            best_score = score
            best_start = float(s)
    return best_start, total_sec


def master_audio_clip(
    src_path: Path, start_sec: float, clip_sec: float, out_wav: Path
) -> dict[str, Any]:
    """Extract segment, apply smooth fades, and 2-pass loudnorm (-14 LUFS / 48kHz stereo)."""
    fade_in = min(0.45, clip_sec * 0.15)
    fade_out = min(1.30, clip_sec * 0.25)
    fade_out_st = max(0.0, clip_sec - fade_out)
    base_af = (
        f"afade=t=in:st=0:d={fade_in:.2f},"
        f"afade=t=out:st={fade_out_st:.2f}:d={fade_out:.2f}"
    )

    p1 = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "info",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{clip_sec:.3f}",
            "-i",
            str(src_path),
            "-vn",
            "-af",
            f"{base_af},loudnorm=I=-14.0:TP=-1.5:LRA=7.0:print_format=json",
            "-f",
            "null",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p1.stderr, re.DOTALL)
    if not m:
        raise RuntimeError(f"Failed to parse loudnorm pass 1 JSON for {src_path}")
    stats = json.loads(m.group(0))

    # Guard against degenerate silent inputs where measured_I is -inf
    measured_i = str(stats.get("input_i", "-24.0"))
    if "inf" in measured_i.lower():
        ln_filter = f"{base_af},loudnorm=I=-14.0:TP=-1.5:LRA=7.0:print_format=json"
    else:
        ln_filter = (
            f"{base_af},"
            f"loudnorm=I=-14.0:TP=-1.5:LRA=7.0:"
            f"measured_I={stats['input_i']}:"
            f"measured_LRA={stats['input_lra']}:"
            f"measured_TP={stats['input_tp']}:"
            f"measured_thresh={stats['input_thresh']}:"
            f"offset={stats['target_offset']}:"
            f"linear=true:print_format=json"
        )

    p2 = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "info",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{clip_sec:.3f}",
            "-i",
            str(src_path),
            "-vn",
            "-af",
            ln_filter,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    m2 = re.search(r"\{[^{}]*\"output_i\"[^{}]*\}", p2.stderr, re.DOTALL)
    return json.loads(m2.group(0)) if m2 else stats


def compute_spectrum_frames(
    wav_path: Path, num_frames: int, fps: int = DEFAULT_FPS, n_bars: int = 32
) -> tuple[np.ndarray, np.ndarray]:
    samples = decode_mono_float(wav_path, SAMPLE_RATE_ANALYSIS)
    fft_size = 2048
    hop = max(1, int(SAMPLE_RATE_ANALYSIS / fps))
    window = np.hanning(fft_size).astype(np.float32)

    freqs = np.fft.rfftfreq(fft_size, d=1.0 / SAMPLE_RATE_ANALYSIS)
    edges = np.geomspace(55.0, 9500.0, n_bars + 1)
    bass_mask = (freqs >= 50.0) & (freqs <= 180.0)

    raw_bars = np.zeros((num_frames, n_bars), dtype=np.float32)
    bass = np.zeros(num_frames, dtype=np.float32)

    for f_idx in range(num_frames):
        center = f_idx * hop
        chunk = samples[center : center + fft_size]
        if len(chunk) < fft_size:
            chunk = np.pad(chunk, (0, fft_size - len(chunk)))
        spec = np.abs(np.fft.rfft(chunk * window))
        bass[f_idx] = float(np.mean(spec[bass_mask])) if np.any(bass_mask) else 0.0
        for b in range(n_bars):
            mask = (freqs >= edges[b]) & (freqs < edges[b + 1])
            if np.any(mask):
                raw_bars[f_idx, b] = math.log1p(float(np.mean(spec[mask])) * 3.2)

    p97 = float(np.percentile(raw_bars, 97)) + 1e-6
    bars = np.clip(raw_bars / p97, 0.05, 1.0)

    smoothed = np.zeros_like(bars)
    prev = np.full(n_bars, 0.08, dtype=np.float32)
    for i in range(num_frames):
        target = bars[i]
        alpha = np.where(target > prev, 0.55, 0.22)
        prev = prev * (1.0 - alpha) + target * alpha
        smoothed[i] = prev

    bass_norm = np.clip(bass / (float(np.percentile(bass, 95)) + 1e-6), 0.0, 1.0)
    bass_smooth = np.zeros_like(bass_norm)
    bp = 0.2
    for i in range(num_frames):
        a = 0.45 if bass_norm[i] > bp else 0.16
        bp = bp * (1.0 - a) + float(bass_norm[i]) * a
        bass_smooth[i] = bp
    return smoothed, bass_smooth


def _rounded_rect_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], radius=radius, fill=255)
    return mask


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: int,
    y: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    shadow_offset: int = 3,
    shadow_alpha: int = 185,
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    x = int(cx - tw / 2)
    draw.text(
        (x + shadow_offset, y + shadow_offset),
        text,
        font=font,
        fill=(0, 0, 0, shadow_alpha),
    )
    draw.text((x, y), text, font=font, fill=fill)


def _build_base_layers(
    spec: ShortRenderSpec,
) -> tuple[Image.Image, Image.Image, Image.Image, tuple[int, int], int]:
    cover_raw = Image.open(spec.cover_path).convert("RGB")

    bg_scale = max(WIDTH / cover_raw.width, HEIGHT / cover_raw.height)
    bw, bh = int(cover_raw.width * bg_scale), int(cover_raw.height * bg_scale)
    bg = cover_raw.resize((bw, bh), Image.Resampling.LANCZOS)
    left = (bw - WIDTH) // 2
    top = (bh - HEIGHT) // 2
    bg = bg.crop((left, top, left + WIDTH, top + HEIGHT))
    bg = bg.filter(ImageFilter.GaussianBlur(radius=34))
    bg = ImageEnhance.Brightness(bg).enhance(0.36)
    bg = ImageEnhance.Color(bg).enhance(1.15)
    canvas = bg.convert("RGBA")

    g_arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    ys = np.linspace(0.0, 1.0, HEIGHT)[:, None]
    alpha_y = np.where(
        ys < 0.25,
        165 * (1.0 - ys / 0.25) + 45,
        np.where(ys > 0.65, 45 + 175 * ((ys - 0.65) / 0.35), 45),
    )
    g_arr[:, :, 3] = np.clip(alpha_y, 0, 225).astype(np.uint8)
    canvas = Image.alpha_composite(canvas, Image.fromarray(g_arr, mode="RGBA"))

    art_size = 640
    art_x = (WIDTH - art_size) // 2
    art_y = 485
    halo_pad = 90
    halo_w = art_size + halo_pad * 2
    halo = Image.new("RGBA", (halo_w, halo_w), (0, 0, 0, 0))
    hdraw = ImageDraw.Draw(halo)
    r1, g1, b1 = spec.accent_primary
    hdraw.rounded_rectangle(
        [halo_pad - 18, halo_pad - 18, halo_w - halo_pad + 18, halo_w - halo_pad + 18],
        radius=48,
        fill=(r1, g1, b1, 180),
    )
    halo = halo.filter(ImageFilter.GaussianBlur(radius=42))

    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    wm_font = load_font(24, bold=False)
    _draw_centered_text(
        draw, WIDTH // 2, 112, "RYAN RYU  |  EDT UNIVERSE", wm_font, (220, 228, 240, 175), 2, 120
    )

    pill_font = load_font(34, bold=True)
    pb = draw.textbbox((0, 0), spec.pill_text, font=pill_font)
    pw = (pb[2] - pb[0]) + 64
    ph = 64
    px0 = (WIDTH - pw) // 2
    py0 = 175
    draw.rounded_rectangle(
        [px0, py0, px0 + pw, py0 + ph],
        radius=32,
        fill=(r1, g1, b1, 46),
        outline=(r1, g1, b1, 230),
        width=3,
    )
    _draw_centered_text(draw, WIDTH // 2, py0 + 11, spec.pill_text, pill_font, (255, 255, 255, 255), 2, 150)

    hook_font = load_font(56, bold=True)
    _draw_centered_text(draw, WIDTH // 2, 268, spec.hook_line1, hook_font, (255, 255, 255, 255), 4)
    _draw_centered_text(draw, WIDTH // 2, 344, spec.hook_line2, hook_font, (r1, g1, b1, 255), 4)

    title_font = load_font(46, bold=True)
    sub_font = load_font(30, bold=False)
    _draw_centered_text(draw, WIDTH // 2, 1158, spec.track_title, title_font, (255, 255, 255, 255), 3)
    _draw_centered_text(draw, WIDTH // 2, 1222, spec.subtitle, sub_font, (210, 220, 235, 235), 2)

    cta_font = load_font(33, bold=True)
    cb = draw.textbbox((0, 0), spec.cta_text, font=cta_font)
    cw = min(820, (cb[2] - cb[0]) + 72)
    ch = 72
    cx0 = (WIDTH - cw) // 2
    cy0 = 1488
    r2, g2, b2 = spec.accent_secondary
    draw.rounded_rectangle(
        [cx0, cy0, cx0 + cw, cy0 + ch],
        radius=36,
        fill=(14, 18, 28, 210),
        outline=(r2, g2, b2, 220),
        width=3,
    )
    _draw_centered_text(draw, WIDTH // 2, cy0 + 16, spec.cta_text, cta_font, (255, 255, 255, 255), 2, 140)

    base = Image.alpha_composite(canvas, overlay)

    side = min(cover_raw.width, cover_raw.height)
    cl = (cover_raw.width - side) // 2
    ct = (cover_raw.height - side) // 2
    sq = cover_raw.crop((cl, ct, cl + side, ct + side)).resize(
        (art_size, art_size), Image.Resampling.LANCZOS
    )
    mask = _rounded_rect_mask((art_size, art_size), radius=34)
    card = Image.new("RGBA", (art_size, art_size), (0, 0, 0, 0))
    card.paste(sq.convert("RGBA"), (0, 0), mask)
    cdraw = ImageDraw.Draw(card)
    cdraw.rounded_rectangle([1, 1, art_size - 2, art_size - 2], radius=34, outline=(255, 255, 255, 90), width=3)

    return base, halo, card, (art_x, art_y), halo_pad


def render_short_video(spec: ShortRenderSpec) -> dict[str, Any]:
    """Render a 9:16 music Short MP4 and return structured telemetry."""
    spec.output_mp4.parent.mkdir(parents=True, exist_ok=True)
    if spec.qa_frame_path is not None:
        spec.qa_frame_path.parent.mkdir(parents=True, exist_ok=True)

    if spec.explicit_start_sec is not None:
        start_sec = max(0.0, float(spec.explicit_start_sec))
        total_sec = len(decode_mono_float(spec.audio_path, SAMPLE_RATE_ANALYSIS)) / SAMPLE_RATE_ANALYSIS
    else:
        start_sec, total_sec = find_best_highlight_start(
            spec.audio_path, clip_sec=spec.clip_sec, min_start_sec=spec.min_start_sec
        )

    mastered_wav = spec.output_mp4.with_suffix(".mastered.wav")
    try:
        ln_stats = master_audio_clip(spec.audio_path, start_sec, spec.clip_sec, mastered_wav)
        num_frames = max(1, int(round(spec.fps * spec.clip_sec)))
        bars, bass = compute_spectrum_frames(mastered_wav, num_frames=num_frames, fps=spec.fps, n_bars=32)
        base, halo, card, (art_x, art_y), halo_pad = _build_base_layers(spec)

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
            str(spec.fps),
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
            str(spec.output_mp4),
        ]
        proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE)
        assert proc.stdin is not None

        time_font = load_font(24, bold=False)
        n_bars = bars.shape[1]
        bar_area_w = 700
        bar_x0 = (WIDTH - bar_area_w) // 2
        bar_gap = 8
        bar_w = (bar_area_w - bar_gap * (n_bars - 1)) // n_bars
        vis_cy = 1345
        max_bar_h = 108
        prog_x0, prog_x1, prog_y = 190, WIDTH - 190, 1432

        r1, g1, b1 = spec.accent_primary
        r2, g2, b2 = spec.accent_secondary
        qa_idx = min(num_frames - 1, max(0, int(num_frames * 0.33)))

        for f_idx in range(num_frames):
            frame = base.copy()
            halo_alpha = 0.28 + 0.65 * float(bass[f_idx])
            h_mod = halo.copy()
            a_band = h_mod.split()[3].point(lambda p: int(p * halo_alpha))
            h_mod.putalpha(a_band)
            frame.alpha_composite(h_mod, (art_x - halo_pad, art_y - halo_pad))
            frame.alpha_composite(card, (art_x, art_y))

            draw = ImageDraw.Draw(frame)
            for i in range(n_bars):
                bh = max(10, int(float(bars[f_idx, i]) * max_bar_h))
                bx = bar_x0 + i * (bar_w + bar_gap)
                t = i / max(1, n_bars - 1)
                cr = int(r1 * (1 - t) + r2 * t)
                cg = int(g1 * (1 - t) + g2 * t)
                cb = int(b1 * (1 - t) + b2 * t)
                draw.rounded_rectangle(
                    [bx, vis_cy - bh // 2, bx + bar_w, vis_cy + bh // 2],
                    radius=bar_w // 2,
                    fill=(cr, cg, cb, 235),
                )

            progress = f_idx / max(1, num_frames - 1)
            draw.rounded_rectangle([prog_x0, prog_y, prog_x1, prog_y + 8], radius=4, fill=(255, 255, 255, 60))
            fill_x = prog_x0 + max(8, int((prog_x1 - prog_x0) * progress))
            draw.rounded_rectangle([prog_x0, prog_y, fill_x, prog_y + 8], radius=4, fill=(r1, g1, b1, 245))
            draw.ellipse([fill_x - 7, prog_y - 3, fill_x + 7, prog_y + 11], fill=(255, 255, 255, 255))

            elapsed = int(f_idx / spec.fps)
            draw.text((prog_x0, prog_y + 16), f"00:{elapsed:02d}", font=time_font, fill=(215, 222, 235, 210))
            end_lbl = f"00:{int(round(spec.clip_sec)):02d}"
            eb = draw.textbbox((0, 0), end_lbl, font=time_font)
            draw.text((prog_x1 - (eb[2] - eb[0]), prog_y + 16), end_lbl, font=time_font, fill=(215, 222, 235, 210))

            rgb = frame.convert("RGB")
            if spec.qa_frame_path is not None and f_idx == qa_idx:
                rgb.save(spec.qa_frame_path, quality=92)
            proc.stdin.write(rgb.tobytes())

        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg render failed with exit code {rc} for {spec.slug}")
    finally:
        mastered_wav.unlink(missing_ok=True)

    size_bytes = spec.output_mp4.stat().st_size
    return {
        "slug": spec.slug,
        "output_mp4": str(spec.output_mp4),
        "qa_frame_path": str(spec.qa_frame_path) if spec.qa_frame_path else None,
        "track_title": spec.track_title,
        "source_duration_sec": round(total_sec, 2),
        "start_sec": round(start_sec, 2),
        "end_sec": round(start_sec + spec.clip_sec, 2),
        "clip_sec": spec.clip_sec,
        "size_bytes": size_bytes,
        "output_i_lufs": ln_stats.get("output_i"),
        "output_tp_dbtp": ln_stats.get("output_tp"),
    }
