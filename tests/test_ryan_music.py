"""Regression and isolation tests for the `ryan_music` package.

Automatically discovered by existing `.github/workflows/tests.yml`
(`python -m unittest discover -s tests -q`) without modifying any existing file.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import tempfile
import unittest
import wave
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image

from ryan_music.config import (
    CATALOG_PATH,
    ENV_CLIENT_ID,
    ENV_CLIENT_SECRET,
    ENV_FALLBACK_CLIENT_ID,
    ENV_FALLBACK_CLIENT_SECRET,
    ENV_REFRESH_TOKEN,
    EXIT_AUTH_REQUIRED,
    EXIT_BLOCKED,
    EXIT_OK,
    EXIT_UNKNOWN,
    PLAYLISTS,
)
from ryan_music.ledger import DuplicatePublishError, PublishLedger, build_ledger_key
from ryan_music.ops_bridge import (
    action_add_to_playlist,
    action_analytics,
    action_comment,
    action_playlists,
    action_probe,
    main as ops_main,
)
from ryan_music.publish_shorts import (
    build_parser as publish_parser,
    build_youtube_metadata,
    main as publish_main,
    run_publish_pipeline,
    upload_scheduled_short,
)
from ryan_music.security import (
    ValidationError,
    mask_secrets,
    validate_drive_file_id,
    validate_future_publish_at,
    validate_reupload_tag,
    validate_video_id,
)
from ryan_music.shorts_renderer import (
    ShortRenderSpec,
    get_track_entry,
    load_catalog,
    render_short_video,
)
from ryan_music.youtube_client import AuthRequiredError, resolve_oauth_env


def _write_synthetic_wav(path: Path, duration_sec: float = 4.0, sr: int = 44100) -> None:
    """Create a stereo WAV with a quiet start and louder mid-section for peak detection."""
    n_samples = int(duration_sec * sr)
    frames = bytearray()
    for i in range(n_samples):
        t = i / sr
        amp = 0.08 if t < 1.0 else 0.45
        val = int(
            32767
            * amp
            * (0.6 * math.sin(2 * math.pi * 110.0 * t) + 0.4 * math.sin(2 * math.pi * 440.0 * t))
        )
        val = max(-32767, min(32767, val))
        sample_bytes = val.to_bytes(2, byteorder="little", signed=True)
        frames.extend(sample_bytes)
        frames.extend(sample_bytes)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


def _write_synthetic_cover(path: Path, size: int = 400) -> None:
    img = Image.new("RGB", (size, size), (24, 34, 62))
    img.save(path, format="JPEG", quality=90)


class TestCatalogAndSecurity(unittest.TestCase):
    def test_catalog_has_all_10_tracks_with_valid_metadata(self) -> None:
        catalog = load_catalog(CATALOG_PATH)
        tracks = catalog["tracks"]
        self.assertEqual(len(tracks), 10)
        slugs = [t["slug"] for t in tracks]
        self.assertEqual(len(set(slugs)), 10)
        for t in tracks:
            validate_drive_file_id(t["drive_id"])
            self.assertIn(t["cover_key"], catalog["covers"])
            self.assertIn(t["target_playlist_slug"], PLAYLISTS)
            preset = t["shorts_preset"]
            self.assertLessEqual(len(preset["youtube_title"]), 100)
            self.assertEqual(len(preset["accent_primary"]), 3)
            self.assertEqual(len(preset["accent_secondary"]), 3)

    def test_oauth_isolation_never_reuses_sister_channel_refresh_token(self) -> None:
        # Even if YOUTUBE_REFRESH_TOKEN is present, RYAN_YOUTUBE_REFRESH_TOKEN is mandatory
        env = {
            "YOUTUBE_REFRESH_TOKEN": "sister-channel-token-must-never-be-used",
            ENV_FALLBACK_CLIENT_ID: "cid-123",
            ENV_FALLBACK_CLIENT_SECRET: "csec-456",
        }
        with self.assertRaises(AuthRequiredError):
            resolve_oauth_env(env)

        # Providing RYAN_YOUTUBE_REFRESH_TOKEN succeeds and can reuse client ID/secret
        env[ENV_REFRESH_TOKEN] = "ryan-channel-refresh-token"
        cid, csec, rtok = resolve_oauth_env(env)
        self.assertEqual((cid, csec, rtok), ("cid-123", "csec-456", "ryan-channel-refresh-token"))

        # Explicit RYAN client credentials take precedence over fallback
        env[ENV_CLIENT_ID] = "ryan-cid"
        env[ENV_CLIENT_SECRET] = "ryan-csec"
        self.assertEqual(resolve_oauth_env(env), ("ryan-cid", "ryan-csec", "ryan-channel-refresh-token"))

    def test_secret_masking(self) -> None:
        raw = (
            "Authorization: Bearer ya29.superSecretTokenValue1234567890 "
            'refresh_token="1//09abcdefGHIJKLMNOPQRSTUVWXYZ12345"'
        )
        masked = mask_secrets(raw)
        self.assertNotIn("ya29.superSecretTokenValue", masked)
        self.assertNotIn("09abcdefGHIJKLMNOPQRSTUVWXYZ", masked)
        self.assertIn("[REDACTED]", masked)

    def test_validators(self) -> None:
        self.assertEqual(validate_video_id("lycRnkg-Fkw"), "lycRnkg-Fkw")
        with self.assertRaises(ValidationError):
            validate_video_id("bad")

        self.assertEqual(validate_reupload_tag("r2-fix"), "r2-fix")
        with self.assertRaises(ValidationError):
            validate_reupload_tag("invalid tag with spaces!")

        now = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        parsed = validate_future_publish_at("2027-01-15T00:00:00Z", now_utc=now)
        self.assertEqual(parsed.year, 2027)
        with self.assertRaises(ValidationError):
            validate_future_publish_at("2026-12-31T23:59:59Z", now_utc=now)
        with self.assertRaises(ValidationError):
            validate_future_publish_at("not-a-date", now_utc=now)


class TestLedgerGuards(unittest.TestCase):
    def test_ledger_claim_publish_duplicate_and_reupload_tag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger_path = Path(td) / "ledger.json"
            ledger = PublishLedger(ledger_path)
            k1 = build_ledger_key("recompile", "2027-01-29")
            ledger.claim_uploading(
                k1,
                track_slug="recompile",
                title="Test",
                publish_at="2027-01-29T12:00:00Z",
                sha256="a" * 64,
            )
            with self.assertRaises(DuplicatePublishError):
                ledger.assert_not_claimed(k1)

            ledger.mark_published(k1, video_id="abc12345678")
            reloaded = PublishLedger(ledger_path)
            self.assertEqual(reloaded.get(k1)["status"], "published")
            self.assertEqual(reloaded.get(k1)["video_id"], "abc12345678")

            # Distinct reupload tag is allowed
            k2 = build_ledger_key("recompile", "2027-01-29", reupload_tag="r2")
            reloaded.assert_not_claimed(k2)

    def test_ledger_unknown_blocks_reupload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = PublishLedger(Path(td) / "ledger.json")
            key = build_ledger_key("rise_up_edt", "2027-01-15")
            ledger.claim_uploading(
                key,
                track_slug="rise_up_edt",
                title="T",
                publish_at="2027-01-15T00:00:00Z",
                sha256="b" * 64,
            )
            ledger.mark_unknown(key, error_summary="network reset")
            with self.assertRaises(DuplicatePublishError):
                ledger.claim_uploading(
                    key,
                    track_slug="rise_up_edt",
                    title="T",
                    publish_at="2027-01-15T00:00:00Z",
                    sha256="b" * 64,
                )


class TestRendererAndPublisher(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_end_to_end_render_and_dry_run_publish(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wav_path = tmp / "sample.wav"
            cover_path = tmp / "cover.jpg"
            _write_synthetic_wav(wav_path, duration_sec=4.0)
            _write_synthetic_cover(cover_path)

            out_dir = tmp / "out"
            parser = publish_parser()
            args = parser.parse_args(
                [
                    "--track",
                    "recompile",
                    "--audio-file",
                    str(wav_path),
                    "--cover-file",
                    str(cover_path),
                    "--clip-sec",
                    "2.0",
                    "--publish-at",
                    "2099-01-29T13:00:00Z",
                    "--output-dir",
                    str(out_dir),
                    "--ledger-path",
                    str(tmp / "ledger.json"),
                ]
            )
            fake_factory = MagicMock()
            code, res = run_publish_pipeline(args, youtube_service_factory=fake_factory)
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(res["status"], "dry_run_ok")
            fake_factory.assert_not_called()

            mp4 = Path(res["render"]["output_mp4"])
            qa_png = Path(res["render"]["qa_frame_path"])
            self.assertTrue(mp4.exists())
            self.assertTrue(qa_png.exists())

            # Verify ffprobe stream geometry & audio sample rate
            probe = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type,codec_name,width,height,sample_rate,channels",
                        "-of",
                        "json",
                        str(mp4),
                    ],
                    text=True,
                )
            )
            streams = {s["codec_type"]: s for s in probe["streams"]}
            self.assertEqual(streams["video"]["codec_name"], "h264")
            self.assertEqual(streams["video"]["width"], 1080)
            self.assertEqual(streams["video"]["height"], 1920)
            self.assertEqual(streams["audio"]["codec_name"], "aac")
            self.assertEqual(str(streams["audio"]["sample_rate"]), "48000")
            self.assertEqual(int(streams["audio"]["channels"]), 2)

            # Live mode with mocked YouTube service + duplicate block + fail-closed unknown
            mock_yt = MagicMock()
            mock_yt.videos().insert().execute.return_value = {"id": "YtVidId1234"}
            args.live = True
            code_live, res_live = run_publish_pipeline(
                args,
                youtube_service_factory=lambda: mock_yt,
                media_factory=lambda p: {"mock_media": str(p)},
            )
            self.assertEqual(code_live, EXIT_OK)
            self.assertEqual(res_live["video_id"], "YtVidId1234")
            self.assertEqual(res_live["youtube_payload"]["status"]["privacyStatus"], "private")

            # Re-running same track + same publish date must be blocked by ledger
            with self.assertRaises(DuplicatePublishError):
                run_publish_pipeline(
                    args,
                    youtube_service_factory=lambda: mock_yt,
                    media_factory=lambda p: {"mock_media": str(p)},
                )

            # Mid-upload failure must mark ledger unknown and return EXIT_UNKNOWN
            args.reupload_tag = "retry1"
            failing_yt = MagicMock()
            failing_yt.videos().insert().execute.side_effect = RuntimeError("Bearer secret12345 timeout")
            code_fail, res_fail = run_publish_pipeline(
                args,
                youtube_service_factory=lambda: failing_yt,
                media_factory=lambda p: {"mock_media": str(p)},
            )
            self.assertEqual(code_fail, EXIT_UNKNOWN)
            self.assertEqual(res_fail["status"], "unknown")
            self.assertNotIn("secret12345", res_fail["error"])

    def test_upload_safety_rejects_public_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dummy.mp4"
            p.write_bytes(b"00")
            with self.assertRaises(ValidationError):
                upload_scheduled_short(
                    MagicMock(),
                    p,
                    {"status": {"privacyStatus": "public", "publishAt": "2099-01-01T00:00:00Z"}},
                )

    def test_publish_cli_blocks_live_without_publish_at(self) -> None:
        code = publish_main(["--track", "recompile", "--live"])
        self.assertEqual(code, EXIT_BLOCKED)


class TestOpsBridge(unittest.TestCase):
    def test_playlists_dry_run_and_idempotent_live(self) -> None:
        yt = MagicMock()
        existing_title = PLAYLISTS["season1_main"]["title"]
        yt.playlists().list().execute.return_value = {
            "items": [{"id": "PL_EXISTING_1", "snippet": {"title": existing_title}}]
        }
        res_dry = action_playlists(yt, dry_run=True)
        yt.playlists().insert.assert_not_called()
        statuses = {p["slug"]: p["status"] for p in res_dry["playlists"]}
        self.assertEqual(statuses["season1_main"], "exists")
        self.assertEqual(statuses["shorts_ost"], "would_create")

        yt.playlists().insert().execute.return_value = {"id": "PL_NEW_99"}
        res_live = action_playlists(yt, dry_run=False)
        statuses_live = {p["slug"]: p["status"] for p in res_live["playlists"]}
        self.assertEqual(statuses_live["season1_main"], "exists")
        self.assertEqual(statuses_live["shorts_ost"], "created")
        self.assertEqual(yt.playlists().insert().execute.call_count, 4)

    def test_add_to_playlist_and_comment_idempotency(self) -> None:
        yt = MagicMock()
        yt.playlists().list().execute.return_value = {
            "items": [{"id": "PL_OST", "snippet": {"title": PLAYLISTS["shorts_ost"]["title"]}}]
        }
        yt.playlistItems().list().execute.return_value = {
            "items": [{"contentDetails": {"videoId": "VidAlready1"}}]
        }
        res = action_add_to_playlist(
            yt, series="shorts_ost", video_ids=["VidAlready1", "VidNewItem2"], dry_run=False
        )
        by_vid = {v["video_id"]: v["status"] for v in res["videos"]}
        self.assertEqual(by_vid["VidAlready1"], "already")
        self.assertEqual(by_vid["VidNewItem2"], "added")

        yt.commentThreads().list().execute.return_value = {
            "items": [{"snippet": {"topLevelComment": {"snippet": {"textOriginal": "Hello CTA"}}}}]
        }
        comm = action_comment(
            yt,
            series="shorts_ost",
            video_ids=["VidNewItem2"],
            playlist_url=None,
            comment_text="Hello CTA",
            dry_run=False,
        )
        self.assertEqual(comm["videos"][0]["status"], "already")
        yt.commentThreads().insert.assert_not_called()

    def test_analytics_aggregation_and_probe(self) -> None:
        analytics = MagicMock()
        analytics.reports().query().execute.return_value = {
            "columnHeaders": [
                {"name": "day"},
                {"name": "views"},
                {"name": "estimatedMinutesWatched"},
                {"name": "subscribersGained"},
                {"name": "subscribersLost"},
            ],
            "rows": [
                ["2026-12-29", 120, 45.5, 4, 0],
                ["2026-12-30", 230, 82.0, 9, 1],
            ],
        }
        res = action_analytics(analytics, days=7)
        self.assertEqual(res["totals"]["views"], 350)
        self.assertEqual(res["totals"]["subscribersGained"], 13)

        yt = MagicMock()
        yt.channels().list().execute.return_value = {
            "items": [
                {
                    "id": "UC_RYAN_123",
                    "snippet": {"title": "RYAN RYU | EDT 세계관·음악"},
                    "statistics": {"subscriberCount": "100"},
                    "status": {"longUploadsStatus": "allowed"},
                }
            ]
        }
        probe = action_probe(yt, access_token=None)
        self.assertEqual(probe["channel_id"], "UC_RYAN_123")
        self.assertTrue(probe["phone_verified"])

    def test_ops_cli_exits_4_without_ryan_token(self) -> None:
        # Unset RYAN_YOUTUBE_REFRESH_TOKEN is guaranteed in CI test env -> must exit 4
        code = ops_main(["--action", "probe", "--dry-run"])
        self.assertEqual(code, EXIT_AUTH_REQUIRED)


if __name__ == "__main__":
    unittest.main()
