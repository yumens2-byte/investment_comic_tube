"""Unit and end-to-end tests for the 3-Tier Canonical Character MV pipeline."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image

from ryan_music.canon_loader import load_character_canon, resolve_ref_images
from ryan_music.config import EXIT_BLOCKED, EXIT_OK
from ryan_music.mood_storyboard import (
    CanonLintError,
    TRACK_STORYBOARDS,
    build_track_storyboard,
    lint_scene_prompt,
)
from ryan_music.mv_generator import (
    BudgetExceededError,
    CostGuard,
    build_parser,
    estimate_tier_cost_usd,
    main as mv_main,
    run_mv_pipeline,
)


def _make_wav(path: Path, duration_sec: float = 4.0, sr: int = 44100) -> None:
    n = int(duration_sec * sr)
    buf = bytearray()
    for i in range(n):
        t = i / sr
        amp = 0.42 if t >= 0.5 else 0.1
        v = int(32767 * amp * (0.6 * math.sin(2 * math.pi * 120 * t) + 0.4 * math.sin(2 * math.pi * 330 * t)))
        sb = max(-32767, min(32767, v)).to_bytes(2, "little", signed=True)
        buf.extend(sb)
        buf.extend(sb)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))


def _make_keyframe(path: Path, color: tuple[int, int, int]) -> None:
    img = Image.new("RGB", (540, 960), color)
    img.save(path, format="PNG")


class TestCanonAndStoryboard(unittest.TestCase):
    def test_canon_loader_reads_existing_youtube_refs_and_main_dev(self) -> None:
        canon = load_character_canon()
        for cname in ("EDT", "FG-01", "LEV-01", "Debt Titan", "Volatility Hydra", "Algorithm Reaper", "MAIN_DEV"):
            self.assertIn(cname, canon)
            self.assertTrue(canon[cname].prompt_en)

        refs = resolve_ref_images(["EDT", "FG-01", "LEV-01", "MAIN_DEV"], canon)
        self.assertEqual(len(refs), 4)
        for p in refs:
            self.assertTrue(p.exists(), f"Missing ref file: {p}")

    def test_all_10_tracks_build_and_pass_canon_linter(self) -> None:
        self.assertEqual(len(TRACK_STORYBOARDS), 10)
        canon = load_character_canon()
        for slug in TRACK_STORYBOARDS:
            cuts = build_track_storyboard(slug, clip_sec=24.0, canon=canon)
            self.assertEqual(len(cuts), 4)
            self.assertAlmostEqual(sum(c.duration_sec for c in cuts), 24.0, places=2)
            for c in cuts:
                self.assertIn("NO text", c.full_prompt_en)

    def test_canon_linter_blocks_violations(self) -> None:
        with self.assertRaises(CanonLintError):
            lint_scene_prompt(("LEV-01",), "LEV-01 wearing a golden D emblem. NO text.")
        with self.assertRaises(CanonLintError):
            lint_scene_prompt(("LEV-01",), "LEV-01 as an animal-human tiger warrior. NO text.")
        with self.assertRaises(CanonLintError):
            lint_scene_prompt(("FG-01",), "FG-01 with a blonde ponytail. NO text.")
        with self.assertRaises(CanonLintError):
            lint_scene_prompt(("EDT",), "EDT standing on roof display text on screen. NO text.")
        with self.assertRaises(CanonLintError):
            lint_scene_prompt(("EDT",), "EDT standing on roof without directive.")


class TestCostGuardAndMVGenerator(unittest.TestCase):
    def test_cost_estimation_and_caps(self) -> None:
        self.assertAlmostEqual(estimate_tier_cost_usd("2.5d", num_cuts=4, clip_sec=24.0), 0.268, places=3)
        self.assertAlmostEqual(estimate_tier_cost_usd("i2v", num_cuts=4, clip_sec=24.0), 1.708, places=3)
        self.assertAlmostEqual(estimate_tier_cost_usd("loop", num_cuts=1, clip_sec=6.0), 0.427, places=3)

        with tempfile.TemporaryDirectory() as td:
            cg = CostGuard(Path(td) / "cost.json", run_cap_usd=1.0, month_cap_usd=1.5, month_key="2027-01")
            cg.reserve(0.6)
            self.assertAlmostEqual(cg.month_spent_usd, 0.6, places=3)
            with self.assertRaises(BudgetExceededError):
                cg.check_allowed(0.5)  # 0.6 + 0.5 > run cap 1.0

            cg2 = CostGuard(Path(td) / "cost.json", run_cap_usd=2.0, month_cap_usd=1.5, month_key="2027-01")
            with self.assertRaises(BudgetExceededError):
                cg2.check_allowed(1.0)  # 0.6 + 1.0 > month cap 1.5

    def test_dry_run_plan_makes_zero_paid_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            parser = build_parser()
            args = parser.parse_args(
                ["--track", "rise_up_edt", "--tier", "i2v", "--output-dir", td, "--cost-ledger", f"{td}/cost.json"]
            )
            fake_genai = MagicMock()
            fake_fal = MagicMock()
            code, res = run_mv_pipeline(args, genai_client=fake_genai, fal_module=fake_fal)
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(res["status"], "dry_run_plan_ok")
            self.assertEqual(len(res["cuts"]), 4)
            fake_genai.models.generate_content.assert_not_called()
            fake_fal.subscribe.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_end_to_end_25d_render_and_loop_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wav_path = tmp / "track.wav"
            _make_wav(wav_path, duration_sec=4.0)
            kf_dir = tmp / "kfs"
            kf_dir.mkdir()
            colors = [(30, 50, 120), (140, 50, 30), (60, 20, 90), (20, 90, 80)]
            for i, c in enumerate(colors, start=1):
                _make_keyframe(kf_dir / f"rise_up_cut{i}.png", c)

            parser = build_parser()
            args = parser.parse_args(
                [
                    "--track",
                    "rise_up_edt",
                    "--tier",
                    "2.5d",
                    "--audio-file",
                    str(wav_path),
                    "--keyframes-dir",
                    str(kf_dir),
                    "--clip-sec",
                    "2.0",
                    "--output-dir",
                    str(tmp / "out"),
                    "--cost-ledger",
                    str(tmp / "cost.json"),
                ]
            )
            code, res = run_mv_pipeline(args)
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(res["status"], "rendered")
            self.assertEqual(res["run_spent_usd"], 0.0)
            self.assertEqual(len(res["qa_frames"]), 4)

            mp4 = Path(res["output_mp4"])
            self.assertTrue(mp4.exists())
            probe = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type,codec_name,width,height,sample_rate",
                        "-of",
                        "json",
                        str(mp4),
                    ],
                    text=True,
                )
            )
            streams = {s["codec_type"]: s for s in probe["streams"]}
            self.assertEqual(streams["video"]["width"], 1080)
            self.assertEqual(streams["video"]["height"], 1920)
            self.assertEqual(streams["audio"]["codec_name"], "aac")
            self.assertEqual(str(streams["audio"]["sample_rate"]), "48000")

            # Also verify Tier 3 16:9 loop render
            args_loop = parser.parse_args(
                [
                    "--track",
                    "background_process",
                    "--tier",
                    "loop",
                    "--keyframes-dir",
                    str(kf_dir),
                    "--clip-sec",
                    "1.0",
                    "--output-dir",
                    str(tmp / "out_loop"),
                    "--cost-ledger",
                    str(tmp / "cost.json"),
                ]
            )
            code_l, res_l = run_mv_pipeline(args_loop)
            self.assertEqual(code_l, EXIT_OK)
            self.assertEqual(res_l["resolution"], "1920x1080")
            self.assertTrue(Path(res_l["output_mp4"]).exists())

    def test_cli_blocks_unknown_track(self) -> None:
        self.assertEqual(mv_main(["--track", "nonexistent_track"]), EXIT_BLOCKED)


if __name__ == "__main__":
    unittest.main()
