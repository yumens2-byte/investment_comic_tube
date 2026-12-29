"""EDT Market Shorts Production Pipeline 고도화(Phase 1~3) 회귀 테스트."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


class PreflightGateTest(unittest.TestCase):
    def test_manual_dispatch_always_runs(self):
        from scripts.preflight_gate import evaluate_preflight

        should_run, event, _ = evaluate_preflight(
            event_name="workflow_dispatch",
            now=datetime(2026, 12, 27, 10, 0, tzinfo=KST),  # 일요일이어도 수동은 통과
        )
        self.assertTrue(should_run)
        self.assertIsNone(event)

    def test_weekend_us_session_skips_immediately(self):
        from scripts.preflight_gate import evaluate_preflight

        # KST 일요일(12/27) -> US 토요일(12/26), KST 월요일(12/28) -> US 일요일(12/27)
        for day in (27, 28):
            should_run, event, _ = evaluate_preflight(
                event_name="schedule",
                role="primary",
                now=datetime(2026, 12, day, 7, 35, tzinfo=KST),
            )
            self.assertFalse(should_run)
            self.assertEqual(event, "pipeline_skipped_us_market_holiday")

    def test_backup_before_min_kst_hour_is_blocked(self):
        from scripts.preflight_gate import evaluate_preflight

        # 화요일 KST 02:32 (전날 예비 cron 지연으로 자정 넘긴 사고 재현)
        should_run, event, _ = evaluate_preflight(
            event_name="schedule",
            role="backup",
            backup_min_kst_hour=9,
            now=datetime(2026, 12, 29, 2, 32, tzinfo=KST),
        )
        self.assertFalse(should_run)
        self.assertEqual(event, "pipeline_skipped_backup_too_early")

    def test_backup_after_window_skips_when_primary_started(self):
        from scripts.preflight_gate import evaluate_preflight

        with patch("scripts.preflight_gate._has_published_today_rest", return_value=False), \
             patch("scripts.preflight_gate._slot_exists_rest", return_value=True):
            should_run, event, _ = evaluate_preflight(
                event_name="schedule",
                role="backup",
                backup_min_kst_hour=9,
                now=datetime(2026, 12, 29, 12, 40, tzinfo=KST),
                supabase_url="https://example.supabase.co",
                supabase_key="service-key",
            )
        self.assertFalse(should_run)
        self.assertEqual(event, "pipeline_skipped_backup_not_needed")

    def test_db_failure_fails_open_to_main_pipeline(self):
        from scripts.preflight_gate import evaluate_preflight

        with patch("scripts.preflight_gate._has_published_today_rest", side_effect=OSError("timeout")):
            should_run, event, _ = evaluate_preflight(
                event_name="schedule",
                role="primary",
                now=datetime(2026, 12, 29, 7, 35, tzinfo=KST),
                supabase_url="https://example.supabase.co",
                supabase_key="service-key",
            )
        self.assertTrue(should_run)
        self.assertIsNone(event)


class BackupWindowGuardTest(unittest.TestCase):
    def test_backup_window_blocks_early_morning_and_allows_midday(self):
        import main

        with patch.dict(os.environ, {"PIPELINE_BACKUP_MIN_KST_HOUR": "9"}):
            self.assertFalse(main._is_backup_window_open(datetime(2026, 12, 29, 2, 30, tzinfo=KST)))
            self.assertTrue(main._is_backup_window_open(datetime(2026, 12, 29, 12, 37, tzinfo=KST)))

    def test_run_today_skips_early_backup_without_running_pipeline(self):
        import main

        with patch.dict(os.environ, {"PIPELINE_SCHEDULE_ROLE": "backup", "PIPELINE_BACKUP_MIN_KST_HOUR": "9"}), \
             patch.object(main, "configure_logging"), \
             patch.object(main, "validate_us_session_day"), \
             patch.object(main, "_is_backup_window_open", return_value=False), \
             patch.object(main, "main") as pipeline:
            self.assertEqual(main.run_today(), 0)
            pipeline.assert_not_called()


class PublishScheduleAndCtaTest(unittest.TestCase):
    def test_commute_publish_at_scheduled_before_0830_kst(self):
        from src.publisher import resolve_publish_schedule

        with patch.dict(os.environ, {"YOUTUBE_PUBLISH_TIME_KST": "08:30"}):
            # KST 2026-12-29 07:35 -> 08:30 KST == 2026-12-28T23:30:00Z
            privacy, publish_at = resolve_publish_schedule(
                "public", now=datetime(2026, 12, 29, 7, 35, tzinfo=KST)
            )
        self.assertEqual(privacy, "private")
        self.assertEqual(publish_at, "2026-12-28T23:30:00Z")

    def test_past_0830_falls_back_to_immediate_public(self):
        from src.publisher import resolve_publish_schedule

        with patch.dict(os.environ, {"YOUTUBE_PUBLISH_TIME_KST": "08:30"}):
            privacy, publish_at = resolve_publish_schedule(
                "public", now=datetime(2026, 12, 29, 8, 29, tzinfo=KST)
            )
        self.assertEqual(privacy, "public")
        self.assertIsNone(publish_at)

    def test_private_pilot_never_sets_publish_at(self):
        from src.publisher import resolve_publish_schedule

        with patch.dict(os.environ, {"YOUTUBE_PUBLISH_TIME_KST": "08:30"}):
            privacy, publish_at = resolve_publish_schedule(
                "private", now=datetime(2026, 12, 29, 7, 35, tzinfo=KST)
            )
        self.assertEqual(privacy, "private")
        self.assertIsNone(publish_at)

    def test_post_cta_comment_includes_playlist_url_and_swallows_errors(self):
        from src.publisher import post_cta_comment

        youtube = MagicMock()
        self.assertTrue(post_cta_comment(youtube, "VID123456", "PL999", {}))
        body = youtube.commentThreads.return_value.insert.call_args.kwargs["body"]
        self.assertIn("https://www.youtube.com/playlist?list=PL999", body["snippet"]["topLevelComment"]["snippet"]["textOriginal"])

        youtube.commentThreads.return_value.insert.return_value.execute.side_effect = RuntimeError("quota")
        self.assertFalse(post_cta_comment(youtube, "VID123456", "PL999", {}))

    def test_upload_chunk_is_8mb(self):
        from src.upload_state import CHUNK

        self.assertEqual(CHUNK, 8 * 1024 * 1024)


class ImageOptionATieringTest(unittest.TestCase):
    @patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
    @patch("google.genai.Client")
    def test_four_slot_edt_tiers_models_and_omits_ref_for_hero_absent_slot(self, client_cls):
        from src.image_generator import IMAGE_LITE_MODEL, IMAGE_MODEL, generate_scene_images
        from src.story import SLOT_SCENES

        calls = {}

        def fake_gen(**kwargs):
            # 장면 지시문으로 어느 슬롯인지 식별
            prompt_text = kwargs["contents"][-1]
            for i, scene in enumerate(SLOT_SCENES):
                if scene in prompt_text:
                    calls[i] = kwargs
                    break
            part = MagicMock()
            part.inline_data.data = b"\x89PNGfake"
            resp = MagicMock()
            resp.parts = [part]
            return resp

        client_cls.return_value.models.generate_content.side_effect = fake_gen

        with tempfile.TemporaryDirectory() as directory:
            paths, reason = generate_scene_images(
                {"villain": "Debt Titan", "theme": "긴축", "track": "EDT"},
                output_dir=directory,
                scenes=SLOT_SCENES,
            )

        self.assertIsNone(reason)
        self.assertEqual(len(paths), 4)
        self.assertEqual(calls[0]["model"], IMAGE_MODEL)
        self.assertEqual(calls[1]["model"], IMAGE_LITE_MODEL)
        self.assertEqual(calls[2]["model"], IMAGE_LITE_MODEL)
        self.assertEqual(calls[3]["model"], IMAGE_MODEL)
        # 전 슬롯 9:16 1K 명시
        for idx in range(4):
            self.assertEqual(calls[idx]["config"].image_config.image_size, "1K")
            self.assertEqual(calls[idx]["config"].image_config.aspect_ratio, "9:16")
        # 슬롯 1(빌런 단독, EDT 미등장)은 레퍼런스 이미지 바이트 미첨부
        self.assertEqual(len(calls[1]["contents"]), 1)
        # 슬롯 0·2·3은 assets/reference/edt_hero.png 첨부
        self.assertGreater(len(calls[0]["contents"]), 1)
        self.assertGreater(len(calls[2]["contents"]), 1)
        self.assertGreater(len(calls[3]["contents"]), 1)


class TtsSilenceTrimTest(unittest.TestCase):
    def test_trim_silence_removes_long_head_and_tail_padding(self):
        from src.tts import PCM_SAMPLE_RATE, PCM_SAMPLE_WIDTH, _trim_silence_pcm

        silence = b"\x00\x00" * PCM_SAMPLE_RATE  # 1초 무음
        speech = b"\x00\x10" * int(PCM_SAMPLE_RATE * 0.5)  # 0.5초 음성(amp=4096)
        raw = silence + speech + silence  # 총 2.5초
        trimmed = _trim_silence_pcm(raw)
        trimmed_sec = len(trimmed) / (PCM_SAMPLE_RATE * PCM_SAMPLE_WIDTH)
        # 0.08 + 0.50 + 0.12 = 0.70초 부근으로 줄어들어야 한다
        self.assertAlmostEqual(trimmed_sec, 0.70, places=2)


class RendererOptimizationTest(unittest.TestCase):
    @patch("src.renderer._run_ffmpeg")
    def test_single_pass_bgm_and_loudnorm_uses_one_ffmpeg_call(self, run_ff):
        from src.renderer import _apply_bgm_and_normalize

        with tempfile.TemporaryDirectory() as d:
            vid = Path(d) / "out.mp4"
            vid.write_bytes(b"orig")
            bgm = Path(d) / "bgm.mp3"
            bgm.write_bytes(b"bgm")

            def fake_run(cmd, _log, append=False):
                Path(cmd[-1]).write_bytes(b"mixed_norm")

            run_ff.side_effect = fake_run
            ok = _apply_bgm_and_normalize(str(vid), str(bgm), Path(d) / "ff.log")
            self.assertTrue(ok)
            self.assertEqual(run_ff.call_count, 1)
            cmd = run_ff.call_args.args[0]
            fc = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("amix=", fc)
            self.assertIn("loudnorm=", fc)
            self.assertEqual(cmd[cmd.index("-ar") + 1], "48000")
            self.assertEqual(vid.read_bytes(), b"mixed_norm")

    @patch("src.renderer._run_ffmpeg")
    def test_normalize_audio_sets_48khz_sample_rate(self, run_ff):
        from src.renderer import _normalize_audio

        with tempfile.TemporaryDirectory() as d:
            vid = Path(d) / "out.mp4"
            vid.write_bytes(b"orig")

            def fake_run(cmd, _log, append=False):
                Path(cmd[-1]).write_bytes(b"norm")

            run_ff.side_effect = fake_run
            _normalize_audio(str(vid), Path(d) / "ff.log")
            cmd = run_ff.call_args.args[0]
            self.assertEqual(cmd[cmd.index("-ar") + 1], "48000")
            self.assertEqual(vid.read_bytes(), b"norm")

    @patch("src.renderer._run_ffmpeg")
    def test_outro_cache_skips_second_ffmpeg_encode_across_mtime_change(self, run_ff):
        from src.renderer import _render_outro_segment

        with tempfile.TemporaryDirectory() as d:
            brand = Path(d) / "brand"
            brand.mkdir()
            cover = brand / "cover.png"
            cover.write_bytes(b"fake-cover")
            cache_dir = Path(d) / "cache"

            def fake_run(cmd, _log, append=False):
                Path(cmd[-1]).write_bytes(b"encoded-outro")

            run_ff.side_effect = fake_run
            with patch.dict(os.environ, {"BRAND_DIR": str(brand), "OUTRO_CACHE_DIR": str(cache_dir)}):
                seg1 = Path(d) / "outro1.mp4"
                seg2 = Path(d) / "outro2.mp4"
                seg3 = Path(d) / "outro3.mp4"
                self.assertTrue(_render_outro_segment(seg1, Path(d) / "ff.log", append=True))
                # 새 CI 러너 checkout 처럼 mtime 이 바뀌어도 파일 내용이 같으면 캐시 히트해야 한다
                os.utime(cover, (1700000000, 1700000000))
                self.assertTrue(_render_outro_segment(seg2, Path(d) / "ff.log", append=True))
                self.assertEqual(run_ff.call_count, 1)
                self.assertEqual(seg2.read_bytes(), b"encoded-outro")
                # 파일 내용이 실제로 바뀌면 캐시가 무효화되고 재렌더링해야 한다
                cover.write_bytes(b"updated-cover")
                self.assertTrue(_render_outro_segment(seg3, Path(d) / "ff.log", append=True))
                self.assertEqual(run_ff.call_count, 2)

    @patch("src.renderer._concat_segments")
    @patch("src.renderer._render_outro_segment", return_value=False)
    @patch("src.renderer._render_segment")
    @patch("src.renderer._render_hook_segment", return_value=3.0)
    def test_parallel_render_preserves_segment_order(self, _hook, _seg, _outro, concat):
        from src import renderer

        scenes = [{"image": "i0", "caption": "훅", "audio": None, "is_hook": True}] + [
            {"image": f"i{n}", "caption": f"c{n}", "audio": None, "is_hook": False} for n in range(1, 5)
        ]
        with patch.dict(os.environ, {"RENDER_MAX_WORKERS": "3"}), tempfile.TemporaryDirectory() as d:
            renderer._render_storyboard(scenes, str(Path(d) / "out.mp4"), Path(d) / "ff.log")
        ordered = [p.name for p in concat.call_args.args[0]]
        self.assertEqual(ordered, [f"segment_{i}.mp4" for i in range(5)])


class EpisodeStateCacheTest(unittest.TestCase):
    @patch("src.drive_manager.get_client")
    def test_cache_deduplicates_supabase_fetches_and_invalidates_on_update(self, get_client):
        from src.drive_manager import episode_state_cache, fetch_latest_episode_state, update_episode

        client = MagicMock()
        client.table.return_value.select.return_value.in_.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[{"episode_no": 86, "status": "published", "villain": "Debt Titan", "story_state": None, "market_snapshot": None, "degraded_reason": None}]
        )
        client.table.return_value.update.return_value.eq.return_value.select.return_value.execute.return_value = MagicMock(
            data=[{"id": "ep-0086-abcd"}]
        )
        get_client.return_value = client

        with episode_state_cache():
            s1 = fetch_latest_episode_state()
            s1["recent_cliffhangers"] = ["mutated"]
            s2 = fetch_latest_episode_state()
            self.assertEqual(s1["episode"], 86)
            self.assertNotIn("recent_cliffhangers", s2)
            self.assertEqual(client.table.return_value.select.call_count, 1)
            update_episode("ep-0086-abcd", status="published")
            fetch_latest_episode_state()
            self.assertEqual(client.table.return_value.select.call_count, 2)

    @patch("src.drive_manager.get_client")
    def test_has_published_today_uses_kst_midnight_boundary(self, get_client):
        from src.drive_manager import has_published_today

        client = MagicMock()
        gte = client.table.return_value.select.return_value.in_.return_value.gte
        gte.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
        get_client.return_value = client

        # 수요일 KST 07:31 == 화요일 UTC 22:31 -> KST 자정은 화요일 UTC 15:00
        wed_kst = datetime(2026, 12, 30, 7, 31, tzinfo=KST)
        self.assertFalse(has_published_today(now=wed_kst))
        gte.assert_called_once_with("market_as_of", "2026-12-29T15:00:00+00:00")


class ContentUpgradeTest(unittest.TestCase):
    def test_ep86_red_day_does_not_produce_breakout_buy_contradiction(self):
        from src.market_regime import VILLAIN_BULL_BRUTE, VILLAIN_DEBT_TITAN, select_theme, select_villain

        ep86_market = {
            "TNX": {"close": 5.04, "change_pct": 0.16, "dev_pct": 1.16},
            "VIX": {"close": 15.43, "change_pct": 4.12, "dev_pct": -24.15},
            "NASDAQ": {"close": 25090.63, "change_pct": -0.38, "dev_pct": 3.25},
            "SPX": {"close": 7418.97, "change_pct": -0.16, "dev_pct": 2.37},
            "DXY": {"close": 106.4, "change_pct": 0.32, "dev_pct": 0.81},
        }
        villain, theme, _ = select_villain(ep86_market)
        self.assertEqual(villain, VILLAIN_DEBT_TITAN)
        self.assertEqual(theme, "고금리 압박과 방어선 시험")
        # 설령 Bull Brute 가 회전 등으로 선택돼도 하락장 테마는 '추격 경계'여야 한다
        self.assertEqual(select_theme(VILLAIN_BULL_BRUTE, ep86_market), "고점 숨 고르기와 추격 경계")

    def test_sector_etf_fact_tokens_resolve_and_advice_filter_works(self):
        from src.market_facts import resolve
        from src.story import ALLOWED_CAPTION_CHARS, FORBIDDEN_ADVICE

        snap = {"SOXX": {"close": 225.4, "change_pct": -1.85}, "TLT": {"close": 91.2, "change_pct": 0.6}}
        self.assertEqual(resolve("{{FACT:SOXX.change_pct}}", snap), "반도체 ETF 1.85% 하락")
        self.assertEqual(resolve("{{FACT:TLT.close}}", snap), "미 장기국채 ETF 91.20달러")

        self.assertIsNotNone(FORBIDDEN_ADVICE.search("지금 바로 매수하세요"))
        self.assertIsNotNone(FORBIDDEN_ADVICE.search("무조건 수익 보장합니다"))
        self.assertIsNone(FORBIDDEN_ADVICE.search("추격 매수보다 분할 대응을 점검한다"))
        self.assertIsNone(ALLOWED_CAPTION_CHARS.match("오늘 나스닥 급락 🔥"))
        self.assertIsNotNone(ALLOWED_CAPTION_CHARS.match("[긴급] 반도체 ETF 1.85% 하락"))

    def test_live_workflow_passes_healthcheck_config_and_keeps_user_choices(self):
        from scripts.healthcheck import Report, check_workflow_config

        r = Report()
        check_workflow_config(r)
        self.assertEqual(r.failures, [], f"pipeline.yml healthcheck 실패: {r.failures}")
        wf_text = Path(".github/workflows/pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("YOUTUBE_PUBLISH_TIME_KST: ${{ vars.YOUTUBE_PUBLISH_TIME_KST || '08:30' }}", wf_text)
        self.assertIn("vars.CAPTION_LAYOUT_POLICY || 'legacy-v1'", wf_text)


if __name__ == "__main__":
    unittest.main()
