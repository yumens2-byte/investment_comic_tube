import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts.healthcheck import (
    EXPECTED_CRON,
    EXPECTED_MODELS,
    EXPECTED_PRIVACY,
    Report,
    _trading_elapsed,
    check_code_constants,
    check_runtime_health,
    check_workflow_config,
)

GOOD_WORKFLOW = """
on:
  schedule:
    - cron: '31 22 * * 1-5'
    - cron: '37 3 * * 2-6'
env_block:
  PIPELINE_SCHEDULE_ROLE: ${{ github.event_name == 'schedule' && github.event.schedule == '37 3 * * 2-6' && 'backup' || 'primary' }}
  GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
  YOUTUBE_CLIENT_ID: ${{ secrets.YOUTUBE_CLIENT_ID }}
  YOUTUBE_CLIENT_SECRET: ${{ secrets.YOUTUBE_CLIENT_SECRET }}
  YOUTUBE_REFRESH_TOKEN: ${{ secrets.YOUTUBE_REFRESH_TOKEN }}
  SUPABASE_URL: ${{ secrets.SUPABASE_URL }}
  SUPABASE_SERVICE_ROLE_KEY: ${{ secrets.SUPABASE_SERVICE_ROLE_KEY }}
  YOUTUBE_DEFAULT_PRIVACY: public
"""


def _run_workflow_check(text: str) -> Report:
    r = Report()
    with patch.object(Path, "exists", return_value=True), \
         patch.object(Path, "read_text", return_value=text):
        check_workflow_config(r)
    return r


class WorkflowConfigCheckTest(unittest.TestCase):
    def test_good_config_passes(self):
        self.assertEqual(_run_workflow_check(GOOD_WORKFLOW).failures, [])

    def test_wrong_cron_is_detected(self):
        r = _run_workflow_check(GOOD_WORKFLOW.replace(EXPECTED_CRON, "0 23 * * 1-5"))
        self.assertTrue(any("cron" in f for f in r.failures))

    def test_private_privacy_is_detected(self):
        r = _run_workflow_check(GOOD_WORKFLOW.replace(EXPECTED_PRIVACY, "private"))
        self.assertTrue(any("privacy" in f for f in r.failures))

    def test_duplicate_cron_is_detected(self):
        text = GOOD_WORKFLOW.replace(
            "    - cron: '31 22 * * 1-5'",
            "    - cron: '31 22 * * 1-5'\n    - cron: '0 1 * * *'\n    - cron: '0 12 * * *'",
        )
        r = _run_workflow_check(text)
        self.assertTrue(any("중복 실행" in f for f in r.failures))

    def test_dn2026_0113_missing_backup_cron_is_detected(self):
        r = _run_workflow_check(GOOD_WORKFLOW.replace("    - cron: '37 3 * * 2-6'\n", ""))
        self.assertTrue(any("cron" in f for f in r.failures))

    def test_dn2026_0113_backup_cron_without_role_is_detected(self):
        r = _run_workflow_check(GOOD_WORKFLOW.replace("&& 'backup'", "&& 'primary'"))
        self.assertTrue(any("cron_backup_role" in f for f in r.failures))

    def test_missing_secret_wiring_is_detected(self):
        r = _run_workflow_check(GOOD_WORKFLOW.replace("secrets.SUPABASE_URL", "secrets.WRONG"))
        self.assertTrue(any("workflow_secret_wiring" in f for f in r.failures))

    def test_missing_file_is_detected(self):
        r = Report()
        with patch.object(Path, "exists", return_value=False):
            check_workflow_config(r)
        self.assertTrue(any("workflow_file" in f for f in r.failures))


class CodeConstantCheckTest(unittest.TestCase):
    def test_current_code_matches_expected_models(self):
        r = Report()
        check_code_constants(r)
        self.assertEqual(r.failures, [], f"모델명/계약 불일치: {r.failures}")

    def test_expected_models_cover_all_ai_modules(self):
        self.assertEqual(
            set(EXPECTED_MODELS),
            {"src.story", "src.director", "src.image_generator", "src.tts"},
        )

    def test_stale_model_name_is_detected(self):
        r = Report()
        with patch("src.director.NARRATION_MODEL", "gemini-2.5-flash"):
            check_code_constants(r)
        self.assertTrue(any("NARRATION_MODEL" in f for f in r.failures))

    def test_wrong_episode_base_is_detected(self):
        r = Report()
        with patch.dict("src.drive_manager.DEFAULT_STATE", {"episode": 102}):
            check_code_constants(r)
        self.assertTrue(any("episode_base" in f for f in r.failures))


def _runtime_report(rows):
    r = Report()
    client = MagicMock()
    client.table.return_value.select.return_value.order.return_value.limit.return_value.execute.return_value = (
        MagicMock(data=rows)
    )
    with patch("src.db_client.get_client", return_value=client):
        check_runtime_health(r)
    return r


class RuntimeHealthCheckTest(unittest.TestCase):
    def _row(self, **kw):
        base = {
            "episode_no": 1,
            "status": "published",
            "youtube_video_id": "abc123",
            "degraded_reason": None,
            "updated_at": "2099-01-01T00:00:00+00:00",
            "villain": "Debt Titan",
        }
        base.update(kw)
        return base

    def test_healthy_latest_episode_passes(self):
        self.assertEqual(_runtime_report([self._row()]).failures, [])

    def test_failed_episode_is_detected(self):
        r = _runtime_report([self._row(status="failed", youtube_video_id=None)])
        self.assertTrue(any("runtime_latest" in f for f in r.failures))

    def test_missing_video_id_is_detected(self):
        r = _runtime_report([self._row(status="rendered", youtube_video_id=None)])
        self.assertTrue(any("runtime_latest" in f for f in r.failures))

    def test_degraded_episode_raises_warning_not_failure(self):
        r = _runtime_report([self._row(status="published_degraded", degraded_reason="tts:quota_exhausted")])
        self.assertEqual(r.failures, [])
        self.assertTrue(any("runtime_quality" in w for w in r.warnings))

    def test_stale_episode_is_detected(self):
        r = _runtime_report([self._row(updated_at="2020-01-01T00:00:00+00:00")])
        self.assertTrue(any("runtime_freshness" in f for f in r.failures))

    def test_villain_lock_in_raises_warning(self):
        rows = [self._row(episode_no=n, villain="Debt Titan") for n in range(5, 0, -1)]
        r = _runtime_report(rows)
        self.assertTrue(any("villain_variety" in w for w in r.warnings))

    def test_varied_villains_pass(self):
        villains = ["Debt Titan", "Chaos Reaper", "Bull Brute", "Debt Titan", "Chaos Reaper"]
        rows = [self._row(episode_no=5 - i, villain=v) for i, v in enumerate(villains)]
        r = _runtime_report(rows)
        self.assertFalse(any("villain_variety" in w for w in r.warnings))

    def test_empty_table_warns_but_does_not_fail(self):
        r = _runtime_report([])
        self.assertEqual(r.failures, [])
        self.assertTrue(any("runtime_latest" in w for w in r.warnings))


class TradingElapsedTest(unittest.TestCase):
    def test_weekday_elapsed_equals_wall_clock(self):
        ready = datetime(2026, 12, 22, 22, 15, tzinfo=timezone.utc)  # 화요일 세션 데이터 사용 가능
        now = datetime(2026, 12, 23, 16, 15, tzinfo=timezone.utc)
        self.assertAlmostEqual(
            _trading_elapsed(ready, now).total_seconds() / 3600,
            (now - ready).total_seconds() / 3600,
            places=6,
        )

    def test_weekend_hours_are_excluded(self):
        # 2026-12-21 오탐 실측: 금요일 세션 데이터(12-18 22:15 UTC) 후 월요일 07:57 UTC
        ready = datetime(2026, 12, 18, 22, 15, tzinfo=timezone.utc)
        now = datetime(2026, 12, 21, 7, 57, tzinfo=timezone.utc)
        self.assertAlmostEqual((now - ready).total_seconds() / 3600, 57.7, places=1)
        trading = _trading_elapsed(ready, now).total_seconds() / 3600
        self.assertAlmostEqual(trading, 9.7, places=1)
        self.assertLess(trading, 18)

    def test_us_holiday_is_excluded(self):
        # 목요일(12-24) 세션 후 성탄절(금 12-25) + 주말을 지난 월요일 07:57 UTC
        ready = datetime(2026, 12, 24, 22, 15, tzinfo=timezone.utc)
        now = datetime(2026, 12, 28, 7, 57, tzinfo=timezone.utc)
        self.assertGreater((now - ready).total_seconds() / 3600, 80)
        trading = _trading_elapsed(ready, now).total_seconds() / 3600
        self.assertAlmostEqual(trading, 9.7, places=1)

    def test_monday_market_hours_resume_the_clock(self):
        ready = datetime(2026, 12, 18, 22, 15, tzinfo=timezone.utc)
        # 월요일 장 개장 직후(ET 10:30) -- 금요일 저녁 6.75h + 월요일 10.5h = 17.25h → 임계치 미만
        after_open = datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc)
        self.assertLess(_trading_elapsed(ready, after_open), timedelta(hours=18))
        # 월요일 장중(ET 12:00) -- 18.75h → 임계치 초과 (진짜 지연은 잡힌다)
        during = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)
        self.assertGreater(_trading_elapsed(ready, during), timedelta(hours=18))


def _session_row(observed):
    return {
        "episode_no": 82,
        "status": "published",
        "youtube_video_id": "VF5abc",
        "degraded_reason": None,
        "updated_at": "2026-12-18T16:02:00+00:00",
        "villain": "Bull Brute",
        "market_snapshot": {"SPX": {"observed_date": observed}},
    }


class RuntimeFreshnessWeekendTest(unittest.TestCase):
    def _report(self, observed: str, now: datetime) -> Report:
        r = Report()
        client = MagicMock()
        client.table.return_value.select.return_value.order.return_value.limit.return_value.execute.return_value = (
            MagicMock(data=[_session_row(observed)])
        )
        with patch("src.db_client.get_client", return_value=client), \
             patch("scripts.healthcheck._utcnow", return_value=now):
            check_runtime_health(r)
        return r

    def _freshness_failures(self, r: Report):
        return [f for f in r.failures if "runtime_freshness" in f]

    def test_2026_12_21_weekend_false_positive_is_gone(self):
        # 최신 회차 세션 12-17(목), 12-21 07:57 UTC(월 16:57 KST) -- 실제 FAIL 났던 조합
        r = self._report("2026-12-17", datetime(2026, 12, 21, 7, 57, tzinfo=timezone.utc))
        self.assertEqual(self._freshness_failures(r), [])

    def test_saturday_and_sunday_after_friday_session_pass(self):
        for now in (
            datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc),
        ):
            with self.subTest(now=now.isoformat()):
                r = self._report("2026-12-17", now)
                self.assertEqual(self._freshness_failures(r), [])

    def test_weekday_ontime_passes_then_one_missed_day_fails(self):
        # 최신 세션 12-21(월). 다음 세션 12-22(화) 데이터는 12-22 22:15 UTC 사용 가능
        on_time = self._report("2026-12-21", datetime(2026, 12, 23, 1, 47, tzinfo=timezone.utc))
        self.assertEqual(self._freshness_failures(on_time), [])
        # 하루 누락: 12-24 01:47 UTC = 데이터 사용 가능 후 27.5시간 → 여전히 FAIL
        missed = self._report("2026-12-21", datetime(2026, 12, 24, 1, 47, tzinfo=timezone.utc))
        self.assertTrue(self._freshness_failures(missed))

    def test_monday_during_market_hours_still_fails(self):
        # 금요일 세션(12-18) 미발행 상태로 월요일 장중(12-21 17:00 UTC)까지 가면 FAIL
        r = self._report("2026-12-17", datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc))
        self.assertTrue(self._freshness_failures(r))

    def test_holiday_week_gap_does_not_fail(self):
        # 최신 세션 12-23(수), 성탄절(금)·주말 지나 월요일 07:57 UTC -- 거래일 기준 9.7시간
        r = self._report("2026-12-23", datetime(2026, 12, 28, 7, 57, tzinfo=timezone.utc))
        self.assertEqual(self._freshness_failures(r), [])


if __name__ == "__main__":
    unittest.main()
