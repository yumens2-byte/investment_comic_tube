"""초경량 사전 게이트 (표준 라이브러리 전용, FFmpeg·pip 설치 전 실행).

목적:
  스킵될 실행(주말·이미 발행된 날·이른 새벽 예비 예약·본 실행 흔적이 있는 예비 예약)을
  apt-get / pip install 이전에 ~3초 안에 걸러내 GitHub Actions 러너 시간을 절감한다.

안전 원칙:
  - workflow_dispatch(수동/파일럿)는 항상 통과한다(should_run=true).
  - 네트워크/DB 조회 실패 시 fail-open(should_run=true)으로 넘겨, 본 파이프라인(main.py)이
    기존 fail-closed 규칙대로 최종 판정하게 한다.
  - 비밀값(키·토큰)은 절대 출력·기록하지 않는다.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
DEFAULT_TIMEOUT_SEC = 10


def _kst_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(KST)


def _supabase_request(
    base_url: str,
    service_key: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
):
    url = f"{base_url.rstrip('/')}/rest/v1/{path.lstrip('/')}"
    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Accept": "application/json",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- trusted SUPABASE_URL
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def _has_published_today_rest(now_kst: datetime, base_url: str, service_key: str) -> bool:
    day_start = now_kst.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start_utc = day_start.astimezone(timezone.utc).isoformat()
    qs = urllib.parse.urlencode(
        {
            "select": "id",
            "status": "in.(published,published_degraded)",
            "market_as_of": f"gte.{day_start_utc}",
            "limit": "1",
        }
    )
    rows = _supabase_request(base_url, service_key, f"episodes?{qs}")
    return bool(rows)


def _slot_exists_rest(now_kst: datetime, base_url: str, service_key: str, channel: str) -> bool:
    data = _supabase_request(
        base_url,
        service_key,
        "rpc/pipeline_status_v1",
        method="POST",
        payload={
            "p_channel": channel,
            "p_day": now_kst.date().isoformat(),
            "p_group": "production",
        },
    )
    return bool(isinstance(data, dict) and data.get("exists"))


def evaluate_preflight(
    *,
    event_name: str,
    role: str = "primary",
    now: datetime | None = None,
    backup_min_kst_hour: int = 9,
    supabase_url: str = "",
    supabase_key: str = "",
    channel: str = "EDT_UNIVERSE_INVEST_AREA99",
    safety_enabled: bool = True,
) -> tuple[bool, str | None, str | None]:
    """(should_run, event_code, reason) 를 반환한다."""
    if event_name != "schedule":
        return True, None, None

    now_kst = _kst_now(now)
    us_day = now_kst.date() - timedelta(days=1)

    # 1) 미국 D-1일이 토·일이면(KST 일·월) 뉴욕증시 휴장 → 즉시 스킵
    if us_day.weekday() >= 5:
        return (
            False,
            "pipeline_skipped_us_market_holiday",
            f"us_weekend kst={now_kst.date()} us={us_day}",
        )

    # 2) 예비 cron이 전날 지연으로 자정을 넘겨 새벽에 도착한 경우 본 실행 선점 차단
    if role == "backup" and backup_min_kst_hour > 0 and now_kst.hour < backup_min_kst_hour:
        return (
            False,
            "pipeline_skipped_backup_too_early",
            f"backup_before_kst_{backup_min_kst_hour:02d}h kst_hour={now_kst.hour:02d}",
        )

    # 3) Supabase 경량 REST 조회 (실패 시 fail-open → main.py 가 최종 판정)
    if supabase_url and supabase_key:
        try:
            if _has_published_today_rest(now_kst, supabase_url, supabase_key):
                if role == "backup":
                    return (
                        False,
                        "pipeline_skipped_backup_not_needed",
                        "primary_already_published",
                    )
                return False, "duplicate_publish_blocked", "already_published_today"
            if role == "backup" and safety_enabled and _slot_exists_rest(
                now_kst, supabase_url, supabase_key, channel
            ):
                return (
                    False,
                    "pipeline_skipped_backup_not_needed",
                    "primary_already_started",
                )
        except Exception as exc:  # noqa: BLE001 -- 조회 실패 시 본 파이프라인에 위임
            print(f"preflight_db_check_skipped reason={type(exc).__name__}", file=sys.stderr)

    return True, None, None


def _write_skip_log(log_dir: str, event: str, reason: str) -> None:
    path = Path(log_dir) / "pipeline.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{ts} INFO preflight_gate {event} reason={reason}\n")


def main() -> int:
    event_name = os.getenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    role = os.getenv("PIPELINE_SCHEDULE_ROLE", "primary")
    min_hour_raw = os.getenv("PIPELINE_BACKUP_MIN_KST_HOUR", "9").strip()
    try:
        min_hour = int(min_hour_raw)
    except ValueError:
        min_hour = 9

    should_run, event, reason = evaluate_preflight(
        event_name=event_name,
        role=role,
        backup_min_kst_hour=min_hour,
        supabase_url=os.getenv("SUPABASE_URL", ""),
        supabase_key=os.getenv("SUPABASE_SERVICE_ROLE_KEY", ""),
        channel=os.getenv("PIPELINE_CHANNEL_KEY", "EDT_UNIVERSE_INVEST_AREA99"),
        safety_enabled=os.getenv("OPERATIONAL_SAFETY_ENABLED", "true").lower() == "true",
    )

    if not should_run and event and reason:
        _write_skip_log(os.getenv("LOG_DIR", "logs"), event, reason)
        print(f"preflight_skip event={event} reason={reason}")
    else:
        print(f"preflight_proceed event_name={event_name} role={role}")

    gh_output = os.getenv("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as handle:
            handle.write(f"should_run={'true' if should_run else 'false'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
