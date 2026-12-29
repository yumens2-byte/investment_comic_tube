"""episodes / step_runs 영속화 계층 (Supabase 기반).

DB 선기록 원칙 (2026-08-31 규약 적용):
  에피소드 상태(episodes)는 진행 단계마다 즉시 기록한다. 기록 실패는 상위로
  전파하여 파이프라인을 중단시킨다 -- 기록 없는 발행(고아 콘텐츠)을 막기 위함.
  step_runs는 보조 관측 데이터이므로 기록 실패가 파이프라인을 막지 않는다
  (best-effort, 실패 시 경고 로그만).
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import logging
import uuid
from datetime import datetime, timezone

from src.db_client import get_client
from src.log_mask import mask_id, redact  # DN2026_0118

logger = logging.getLogger(__name__)

_episode_state_cache: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "episode_state_cache", default=None
)


@contextlib.contextmanager
def episode_state_cache():
    """한 번의 파이프라인 실행 안에서 직전 발행 회차 조회(3회 중복)를 1회로 묶는다."""
    token = _episode_state_cache.set({})
    try:
        yield
    finally:
        _episode_state_cache.reset(token)


def invalidate_episode_state_cache() -> None:
    box = _episode_state_cache.get()
    if box is not None:
        box.clear()

# 에피소드가 하나도 없을 때의 기준값. next_ep = 이 값 + 1 이므로 0 이면 1화부터 시작한다.
DEFAULT_STATE = {
    "episode": 0,
    "villain": None,
    "theme": None,
    "story_state": None,
    "market_snapshot": None,
}


PUBLISHED_STATUSES = ["published", "published_degraded"]


class EpisodeStateUnavailable(RuntimeError):
    """발행 여부나 다음 회차를 안전하게 판단할 수 없다."""


class EpisodeUpdateConflict(RuntimeError):
    """상태 갱신 대상이 정확히 한 건이 아니다."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_story_fallback(degraded_reason) -> bool:
    return any(part.startswith("story:") for part in str(degraded_reason or "").split(";"))


def _without_fallback_story(story_state, degraded_reason):
    """폴백 대본으로 발행된 회차의 마지막 문장은 서사로 이어받지 않는다.

    Ep.31·32 는 폴백 문장 '다음 시장 신호를 기다린다' 가 unresolved 로 저장돼
    다음 회차 프롬프트의 이어가기/회피 목록을 오염시켰다. 빌런 연속·훅/엔딩 회전 정보는 유지한다.
    """
    if not isinstance(story_state, dict) or not _is_story_fallback(degraded_reason):
        return story_state
    cleaned = dict(story_state)
    cleaned["unresolved"] = None
    return cleaned


def fetch_latest_episode_state() -> dict:
    """가장 최근 발행 상태를 조회한다. 빈 테이블에서만 기본값을 반환한다."""
    box = _episode_state_cache.get()
    if box is not None and "latest" in box:
        return copy.deepcopy(box["latest"])

    logger.info("episode_state_fetch_started backend=supabase")
    try:
        client = get_client()
        # 실패한 회차는 시청자가 본 적이 없으므로 번호도 서사도 이어받지 않는다.
        # 발행된 회차만 기준으로 삼아야 번호 gap(YouTube 가 Ep.2 부터 시작)이 생기지 않는다.
        result = (
            client.table("episodes")
            .select("episode_no, status, villain, story_state, market_snapshot, degraded_reason")
            .in_("status", PUBLISHED_STATUSES)
            .order("episode_no", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as e:  # noqa: BLE001 - 조회 실패 시 번호 재사용 방지
        logger.error("episode_state_fetch_failed reason=%s", type(e).__name__)
        raise EpisodeStateUnavailable("최근 발행 회차 조회 실패") from e

    rows = result.data or []
    if not rows:
        logger.info("episode_state_fetch_finished rows=0 -- using default")
        state = dict(DEFAULT_STATE)
        if box is not None:
            box["latest"] = copy.deepcopy(state)
        return state

    latest = rows[0]
    state = dict(DEFAULT_STATE)
    state["episode"] = latest.get("episode_no", DEFAULT_STATE["episode"])
    state["villain"] = latest.get("villain")
    state["story_state"] = _without_fallback_story(latest.get("story_state"), latest.get("degraded_reason"))
    state["market_snapshot"] = latest.get("market_snapshot")
    logger.info(
        "episode_state_fetch_finished episode=%s status=%s prev_villain=%s has_story_state=%s",
        state["episode"],
        latest.get("status"),
        state["villain"],
        state["story_state"] is not None,
    )
    if box is not None:
        box["latest"] = copy.deepcopy(state)
    return state


def _reclaim_failed_episode(client, episode_no: int) -> None:
    """같은 번호로 남아 있는 실패 회차를 치운다.

    번호 재사용(발행된 회차만 기준으로 다음 번호 산출)을 도입하면서
    episode_no 의 UNIQUE 제약과 충돌하는 구멍이 생겼다: 실패한 Ep.8 이 남아 있는
    상태에서 다음 실행이 다시 8 번을 INSERT 하면 UNIQUE 위반으로 죽고,
    다음날도 같은 이유로 죽어 무한 실패에 빠진다 (2026-09-08 발견).

    발행된 회차(published*)는 절대 건드리지 않는다. 실패/중단 상태만 정리한다.
    """
    existing = (
        client.table("episodes")
        .select("id, status")
        .eq("episode_no", episode_no)
        .execute()
    )
    for row in existing.data or []:
        if row.get("status") in PUBLISHED_STATUSES:
            # 발행된 번호와 충돌 -- 번호 산출 로직이 어긋난 것이므로 덮어쓰면 안 된다
            raise RuntimeError(
                f"episode_no={episode_no} 는 이미 발행된 회차다(id={mask_id(row.get('id'))}). "
                "번호 산출 로직 확인 필요."
            )
        old_id = row.get("id")
        from src.pipeline_control import enabled
        if enabled():
            receipts = client.table("pipeline_slots").select("upload").eq("upload->>episode_id", old_id).execute()
            if receipts.data:
                raise RuntimeError("upload_receipt_protects_episode; reconcile before reclaim")
        client.table("step_runs").delete().eq("episode_id", old_id).execute()
        client.table("episodes").delete().eq("id", old_id).execute()
        logger.warning(
            "failed_episode_reclaimed episode_no=%s old_id=%s old_status=%s",
            episode_no, mask_id(old_id), row.get("status"),
        )


def start_episode(script_data: dict) -> str:
    """신규 에피소드 row를 status=script_ready 로 선기록하고 id를 반환한다."""
    episode_no = script_data.get("episode")
    episode_id = f"ep-{episode_no:04d}-{uuid.uuid4().hex[:8]}"
    now = _now_iso()

    logger.info("episode_start_started episode_no=%s id=%s", episode_no, mask_id(episode_id))
    client = get_client()
    _reclaim_failed_episode(client, episode_no)
    client.table("episodes").insert(
        {
            "id": episode_id,
            "episode_no": episode_no,
            "revision": 1,
            "status": "script_ready",
            "market_as_of": now,
            "villain": script_data.get("villain"),
            "market_snapshot": script_data.get("market_snapshot"),
            "story_state": script_data.get("story_state"),
            "created_at": now,
            "updated_at": now,
        }
    ).execute()
    invalidate_episode_state_cache()
    logger.info("episode_start_finished id=%s", mask_id(episode_id))
    return episode_id


def update_episode(episode_id: str, **fields) -> None:
    """에피소드 row를 갱신한다 (status/script_path/video_path/youtube_video_id 등)."""
    if not fields:
        return
    payload = dict(fields)
    payload["updated_at"] = _now_iso()

    logger.info("episode_update_started id=%s fields=%s", mask_id(episode_id), list(fields.keys()))
    client = get_client()
    result = client.table("episodes").update(payload).eq("id", episode_id).select("id").execute()
    rows = result.data or []
    if len(rows) != 1 or rows[0].get("id") != episode_id:
        raise EpisodeUpdateConflict(f"episode update affected {len(rows)} rows: {mask_id(episode_id)}")
    invalidate_episode_state_cache()
    logger.info("episode_update_finished id=%s status=%s", mask_id(episode_id), fields.get("status"))


def record_step_start(episode_id: str, step: str, input_hash: str | None = None) -> str | None:
    """step_runs에 시작 기록을 남긴다 (best-effort, 실패해도 파이프라인 유지)."""
    step_run_id = str(uuid.uuid4())
    try:
        client = get_client()
        client.table("step_runs").insert(
            {
                "id": step_run_id,
                "episode_id": episode_id,
                "step": step,
                "attempt": 1,
                "input_hash": input_hash or "",
                "status": "running",
                "started_at": _now_iso(),
            }
        ).execute()
    except Exception as e:  # noqa: BLE001 - 관측 데이터 실패는 파이프라인을 막지 않음
        logger.warning("step_run_start_failed step=%s reason=%s: %s", step, type(e).__name__,
                       redact(e, episode_id, step_run_id))  # DN2026_0118 R6-08
        return None
    return step_run_id


def record_step_finish(step_run_id: str | None, status: str, error_code: str | None = None) -> None:
    """step_runs에 종료 기록을 남긴다 (best-effort)."""
    if not step_run_id:
        return
    try:
        client = get_client()
        client.table("step_runs").update(
            {
                "status": status,
                "error_code": error_code,
                "finished_at": _now_iso(),
            }
        ).eq("id", step_run_id).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning("step_run_finish_failed id=%s reason=%s: %s", mask_id(step_run_id), type(e).__name__,
                       redact(e, step_run_id))


def has_published_today(now: datetime | None = None) -> bool:
    """오늘(KST 기준) 이미 발행된 회차가 있는지 확인한다.

    본 예약이 화~토 KST 07:31(전날 UTC 22:31)에 돌므로 UTC 날짜로 비교하면
    전날 KST 09:30(당일 UTC 00:30) 지연 발행과 같은 UTC 날짜로 오인된다.
    pipeline_slots(kst_date)·us_session_day_for 와 동일하게 KST 00:00(UTC 환산)을 기준으로 삼는다.
    조회 실패 시 중복 여부를 판단할 수 없으므로 파이프라인을 중단한다.
    """
    from zoneinfo import ZoneInfo

    now_kst = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Seoul"))
    kst_day_start_utc = now_kst.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    try:
        client = get_client()
        result = (
            client.table("episodes")
            .select("episode_no, market_as_of")
            .in_("status", PUBLISHED_STATUSES)
            .gte("market_as_of", kst_day_start_utc)
            .limit(1)
            .execute()
        )
    except Exception as e:  # noqa: BLE001
        logger.error("published_today_check_failed reason=%s", type(e).__name__)
        raise EpisodeStateUnavailable("당일 발행 여부 조회 실패") from e

    rows = result.data or []
    if rows:
        logger.warning("already_published_today episode_no=%s", rows[0].get("episode_no"))
        return True
    return False


def fetch_recent_cliffhangers(limit: int = 3) -> list[str]:
    """최근 발행 회차의 마지막 문장(클리프행어)을 가져온다.

    매회 '과연 EDT 는 방어선을 지켜낼까요?' 로 끝나는 반복을 끊기 위해
    프롬프트에 '이것들과 다르게 써라' 로 주입한다.
    """
    try:
        client = get_client()
        result = (
            client.table("episodes")
            .select("story_state, degraded_reason")
            .in_("status", PUBLISHED_STATUSES)
            .order("episode_no", desc=True)
            .limit(limit)
            .execute()
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("recent_cliffhangers_fetch_failed reason=%s: %s", type(e).__name__, e)
        return []

    lines = []
    for row in result.data or []:
        state = _without_fallback_story(row.get("story_state"), row.get("degraded_reason")) or {}
        text = state.get("unresolved")
        if text:
            lines.append(str(text))
    return lines
