import logging
import sys

from src.log_mask import mask_id  # DN2026_0118
from src.collector import fetch_market_data
from src.content_quality import (
    MIN_PUBLISH_DURATION_SEC,
    VERSION as QUALITY_VERSION,
    validate_image_assets,
    validate_media_package,
    validate_rendered_video,
)
from src.director import generate_connected_script
from src.story import VERSION as STORY_GATE_VERSION  # DN2026_0089 시작 로그(STD-DEP-05)
from src.market_facts import VERSION as FACTS_GATE_VERSION  # DN2026_0089
from src.daily_hero import select_daily_hero
from src.market_regime import select_villain
from src.drive_manager import episode_state_cache, record_step_finish, record_step_start, update_episode
from src.image_generator import generate_scene_images
from src.goc import GOC_IMAGE_SLOTS, GOC_VOICE, build_goc_script, latest_edt_event
from src.logging_config import configure_logging
from src.publisher import get_youtube_service, upload_to_youtube
from src.renderer import VERSION as RENDER_VERSION, render_video  # DN2026_0092 시작 로그(STD-DEP-05)
from src.hooks import VERSION as HOOK_VERSION  # DN2026_0092
from src.validation import VERSION as SESSION_GATE_VERSION  # DN2026_0092
from src.story import BEAT_IMAGE_SLOT, SLOT_SCENES
from src.tts import synthesize_narrations
from src.validation import (
    NoNewMarketSession,
    UsMarketHoliday,
    ValidationError,
    validate_market_data,
    validate_new_market_session,
    validate_not_published_today,
    validate_render_environment,
    validate_storyboard,
    validate_us_session_day,
)

from src.pipeline_control import protected, current, reserve, ControlError
from src.market_facts import validate_provenance

logger = logging.getLogger(__name__)


@protected("full-preview", forced_hero="GOC")
def goc_video_pilot() -> int:
    """Generate GOC media from a recent EDT event without DB writes or upload."""
    configure_logging()
    try:
        validate_render_environment()
        event = latest_edt_event(max_age_days=1)
        logger.info("goc_pilot_source episode=%s market_as_of=%s",
                    event["episode_no"], event["market_as_of"])
        validate_market_data(event["market_snapshot"])
        script = build_goc_script(event)
        storyboard = script["storyboard"]
        validate_storyboard(storyboard)
        _validate_caption_layouts(storyboard)
        images, _ = generate_scene_images(script, scenes=GOC_IMAGE_SLOTS)
        validate_image_assets(images)
        audio, _ = synthesize_narrations(
            [beat["narration"] for beat in storyboard], voice_name=GOC_VOICE)
        validate_media_package(images, audio)
        video = render_video(script, scenes=_build_scenes(storyboard, images, audio),
                             require_storyboard=True)
        validate_rendered_video(video)
        logger.info("goc_video_pilot_finished video=%s source_episode=%s upload=false db_write=false",
                    video, event["episode_no"])
        return 0
    except Exception:
        logger.exception("goc_video_pilot_failed")
        return 1


def _pick_image(image_paths: list, slot: int):
    """비트의 이미지 슬롯에 대응하는 이미지를 고른다.

    비용 절감을 위해 이미지 수(기본 3장)가 비트 수(6개)보다 적으므로
    슬롯 매핑으로 재사용한다. 해당 슬롯 이미지가 실패했으면
    생성에 성공한 다른 이미지로 대체해 비트가 통째로 사라지지 않게 한다.
    """
    if not image_paths:
        return None
    if slot < len(image_paths) and image_paths[slot]:
        return image_paths[slot]
    available = [p for p in image_paths if p]
    if not available:
        return None
    return available[slot % len(available)]


def _build_scenes(storyboard, image_paths, audio_paths) -> list[dict]:
    """스토리보드 + 이미지 + 음성을 렌더러가 받는 장면 목록으로 합친다.

    이미지는 슬롯 매핑으로 재사용되며, 쓸 이미지가 하나도 없는 비트는 건너뛴다.
    """
    scenes = []
    for idx, beat in enumerate(storyboard):
        slot = BEAT_IMAGE_SLOT[idx] if idx < len(BEAT_IMAGE_SLOT) else 0
        image = _pick_image(image_paths, slot)
        if not image:
            continue
        scenes.append(
            {
                "image": image,
                "caption": beat.get("narration", ""),
                "audio": audio_paths[idx] if idx < len(audio_paths) else None,
                # 훅 비트는 renderer 가 전용 연출(펀치인/흔들림/중앙자막/SFX)을 적용한다
                "is_hook": bool(beat.get("is_hook")),
                "sfx": beat.get("sfx"),
                **({"caption_layout": beat["caption_layout"]} if "caption_layout" in beat else {}),
            }
        )
    return scenes


def _validate_caption_layouts(storyboard):
    from src.caption_policy import adaptive
    if not adaptive():
        return
    from src.caption_layout import verify_mask
    from pathlib import Path
    import json
    reports = []
    directory = Path("artifacts/caption_masks")
    for index, beat in enumerate(storyboard):
        if beat.get("is_hook"):
            continue
        if "caption_layout" not in beat:
            raise ValidationError("caption_manifest_missing")
        layout = beat["caption_layout"]
        bbox = verify_mask(beat["narration"], layout, directory)
        reports.append({"beat": index + 1, "layout": layout, "rendered_bbox": bbox, "status": "passed"})
    (directory / "validation.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")


@protected("production")
def main(*, video_pilot: bool = False, track: str = "EDT") -> int:
    if track not in ("EDT", "GOC"):
        raise ValueError("unknown hero track")
    if track == "GOC" and not video_pilot:
        raise ValueError("GOC production publication is disabled; use a video pilot")
    log_path = configure_logging()
    logger.info("pipeline_started log_file=%s quality_gate=%s story_gate=%s facts_gate=%s render=%s hook=%s session_gate=%s video_pilot=%s track=%s",
                log_path, QUALITY_VERSION, STORY_GATE_VERSION, FACTS_GATE_VERSION, RENDER_VERSION,
                HOOK_VERSION, SESSION_GATE_VERSION, video_pilot, track)

    episode_id = None
    video_id = None
    final_status = "failed"
    degraded: list[str] = []
    current_step = None
    with episode_state_cache():
        try:
            # 렌더링 환경(한글 폰트) 먼저 확인한다. 두부 자막 영상이 발행되면
            # YouTube에 영구히 남으므로 유료 API를 쓰기 전에 중단하는 것이 싸다.
            validate_render_environment()
            from src.caption_policy import adaptive, policy_name
            if adaptive():
                from src.caption_layout import font_identity
                font_identity()
            # 같은 날 두 번 돌면 같은 시세로 같은 이야기가 나간다 (Ep.1/Ep.2 사례)
            if not video_pilot:
                validate_not_published_today()

            # OAuth 토큰은 이미지/TTS 생성과 렌더링 전에 갱신해 본다. 만료되거나
            # 취소된 토큰으로 수 분간 유료 작업을 수행한 뒤 업로드에서 실패하는 일을
            # 막고, 여기서 만든 service를 실제 업로드에도 재사용한다.
            youtube_service = None if video_pilot else get_youtube_service()
            if current() and not video_pilot and youtube_service is None:
                raise ValidationError("youtube_credentials_required_before_generation")

            market_data = fetch_market_data()

            # 필수 지표가 없으면 여기서 중단한다. start_episode() 이전이므로
            # DB에 고아 회차 row가 남지 않고, YouTube에도 아무것도 올라가지 않는다.
            validate_market_data(market_data)
            # DN2026_0092: 새로 마감된 미국 거래 세션이 없으면(휴장·주말) 유료 생성 전에 스킵한다
            validate_new_market_session(market_data, enforce=not video_pilot)
            if current():
                validate_provenance(market_data)
                # 같은 날 재시도는 첫 시도에서 동결된 시세를 재사용한다 (2026-10-28 사고)
                from src.script_checkpoint import pin_market
                market_data = pin_market(track, market_data)

            cached_script = False
            from src.script_checkpoint import stable_market, freeze_context
            from src.caption_policy import LAYOUT_REVISION
            # DN2026_0113: 배치 규칙이 바뀌면 같은 날 캐시 대본(구 배치 manifest)을 재사용하지 않는다
            script_inputs = {"schema_version": 2, "track": track, "market": stable_market(market_data),
                             "caption_policy": policy_name(), "caption_layout_revision": LAYOUT_REVISION}
            if current():
                # Even final-script cache hits must still bind to the preceding story.
                from src.director import fetch_latest_episode_state, fetch_recent_cliffhangers
                previous = fetch_latest_episode_state()
                previous["recent_cliffhangers"] = fetch_recent_cliffhangers(limit=3)
                freeze_context("generation", {"schema_version": 1, "track": track,
                                               "market": stable_market(market_data), "previous": previous})
                from src.asset_store import restore
                import json
                from pathlib import Path
                cached_script = restore("script", "final", script_inputs, "artifacts/script.json")
            if cached_script:
                script_data = json.loads(Path("artifacts/script.json").read_text())
            else:
                # script 생성 시 episode row가 status=script_ready 로 선기록된다
                if track == "GOC":
                    script_data = generate_connected_script(market_data, persist=not video_pilot and not current(), track=track)
                else:
                    script_data = (generate_connected_script(market_data, persist=False) if video_pilot or current()
                                   else generate_connected_script(market_data))
                if current():
                    from src.asset_store import save
                    import json
                    from pathlib import Path
                    Path("artifacts").mkdir(exist_ok=True)
                    Path("artifacts/script.json").write_text(json.dumps(script_data, ensure_ascii=False))
                    save("script", "final", script_inputs, "artifacts/script.json")
            script_data["track"] = track
            script_data["privacy"] = "private" if video_pilot else "public"
            episode_id = script_data.get("episode_id")
            if script_data.get("degraded_reason"):
                degraded.append(script_data["degraded_reason"])

            storyboard = script_data.get("storyboard") or []
            if current():
                from src.pipeline_control import fingerprint
                if script_data.get("story_validation_hash") != fingerprint(storyboard):
                    raise ValidationError("validated_story_changed")
            validate_storyboard(storyboard)
            _validate_caption_layouts(storyboard)
            if current() and not video_pilot:
                episode_id = current().bind_episode(script_data)
                script_data["episode_id"] = episode_id
            narrations = [beat.get("narration", "") for beat in storyboard]

            step = current_step = record_step_start(episode_id, "image") if not video_pilot else None
            # 비용 통제: 비트(6개)마다가 아니라 슬롯(4개, A안 티어링)만큼만 생성한다
            image_paths, image_degraded = generate_scene_images(
                script_data, scenes=GOC_IMAGE_SLOTS if track == "GOC" else SLOT_SCENES
            )
            if image_degraded:
                degraded.append(image_degraded)
            validate_image_assets(image_paths)
            if not video_pilot:
                record_step_finish(
                    step,
                    "success" if any(image_paths) else "skipped",
                    error_code=image_degraded,
                )
            current_step = None

            step = current_step = record_step_start(episode_id, "tts") if not video_pilot else None
            tones = [beat.get("tts_tone") for beat in storyboard]
            audio_paths, tts_degraded = (
                synthesize_narrations(narrations, tones=tones, voice_name=GOC_VOICE, style_mode="speech_metadata")
                if track == "GOC"
                else synthesize_narrations(narrations, tones=tones, style_mode="speech_metadata")
            )
            if tts_degraded:
                degraded.append(tts_degraded)
            if not video_pilot:
                record_step_finish(
                    step,
                    "success" if any(audio_paths) else "skipped",
                    error_code=tts_degraded,
                )
            current_step = None

            # 품질 저하를 기록만 하고 게시하면 텍스트 카드/무음 회차가 공개될 수 있다.
            # 필수 미디어가 빠졌으면 렌더링 및 업로드를 진행하지 않는다.
            validate_media_package(image_paths, audio_paths)

            step = current_step = record_step_start(episode_id, "render") if not video_pilot else None
            scenes = _build_scenes(storyboard, image_paths, audio_paths)
            if current():
                if script_data.get("story_validation_hash") != fingerprint(storyboard):
                    raise ValidationError("validated_story_changed")
            reserve("render", "final", script_data)
            video_file = render_video(script_data, scenes=scenes, require_storyboard=True)
            validate_rendered_video(video_file, min_seconds=MIN_PUBLISH_DURATION_SEC)
            if not video_pilot:
                update_episode(episode_id, status="rendered", video_path=video_file)
            if not video_pilot:
                record_step_finish(step, "success")
            current_step = None

            if video_pilot:
                logger.info("video_pilot_finished video=%s upload=false episode_write=false control_write=%s", video_file, bool(current()))
                return 0

            step = current_step = record_step_start(episode_id, "upload")
            if current():
                from src.asset_store import save
                from src.pipeline_control import fingerprint
                if script_data.get("market_validation_hash") != fingerprint({k:v for k,v in script_data["market_snapshot"].items() if not k.startswith("_")}):
                    raise ValidationError("market_snapshot_changed")
                script_data["degraded_reason"] = ";".join(degraded) if degraded else None
                save("video", "final", script_data, video_file)
            video_id = upload_to_youtube(
                video_file, script_data, youtube_service=youtube_service
            )
            if video_id:
                final_status = "published_degraded" if degraded else "published"
            else:
                final_status = "rendered_no_upload"
            update_episode(
                episode_id,
                status=final_status,
                youtube_video_id=video_id,
                degraded_reason=";".join(degraded) if degraded else None,
            )
            record_step_finish(step, "success" if video_id else "skipped")
            current_step = None
        except NoNewMarketSession as e:
            # DN2026_0092: 휴장 스킵은 실패가 아니라 '발행할 새 시세가 없다'는 정상 판단이다.
            # 회차·step 기록 전이므로 DB 에 남길 것이 없다.
            logger.info("pipeline_skipped_no_new_session reason=%s", e)
            return 0
        except ValidationError as e:
            # 검증 실패는 버그가 아니라 '발행하지 않기로 한 정상 판단'이다.
            # traceback 대신 사유만 남기고, 부분 생성물이 있으면 실패로 기록한다.
            logger.error("pipeline_aborted_validation reason=%s", e)
            if current_step:
                record_step_finish(current_step, "failed", error_code=str(e)[:200])
            if episode_id and not video_pilot and not (current() and current().upload()):
                try:
                    update_episode(episode_id, status="aborted_validation", degraded_reason=str(e))
                except Exception:
                    logger.exception("episode_abort_record_failed")
            return 1
        except ControlError as e:
            logger.error("pipeline_control_hold reason=%s details=%s", e, e.details)
            if current_step:
                record_step_finish(current_step, "failed", error_code=str(e)[:200])
            return 1
        except Exception as e:
            logger.exception("pipeline_failed")
            # 실패한 step 을 running 으로 방치하면 관측이 어긋난다 (Ep.1 upload 고아 사례)
            if current_step:
                record_step_finish(current_step, "failed", error_code=f"{type(e).__name__}"[:200])
            if episode_id and not video_pilot and not (current() and current().upload()):
                try:
                    update_episode(
                        episode_id,
                        status="failed",
                        degraded_reason=";".join(degraded) if degraded else None,
                    )
                except Exception:
                    logger.exception("episode_failure_record_failed")
            return 1

    if degraded:
        logger.warning("pipeline_degraded reasons=%s", ";".join(degraded))
    logger.info(
        "pipeline_finished video_id=%s status=%s",
        mask_id(video_id) if video_id else "not_uploaded", final_status,  # DN2026_0118
    )
    return 0


@protected("preview")
def budget_video_pilot(track=None) -> int:
    """One-image, one-voice preview; no text generation, DB writes or upload."""
    configure_logging()
    track = track or select_daily_hero()
    try:
        validate_render_environment()
        market = fetch_market_data()
        validate_market_data(market)
        if current():
            validate_provenance(market)
        villain, theme, _ = select_villain(market, {})
        caption = "자본의 방어선을 지킨다" if track == "GOC" else "시장의 위협에 맞선다"
        script = {"track": track, "preview": True, "episode": "PREVIEW", "villain": villain,
                  "theme": theme, "market_snapshot": market}
        logger.info("budget_pilot_plan track=%s text_calls=0 image_calls=1 tts_calls=1 upload=false episode_write=false control_write=%s", track, bool(current()))
        images, _ = generate_scene_images(script, scenes=[GOC_IMAGE_SLOTS[0] if track == "GOC" else SLOT_SCENES[0]],
                                          model_name="gemini-3.1-flash-lite-image", image_size="1K")
        validate_image_assets(images, expected_slots=1)
        audio, _ = synthesize_narrations([caption], voice_name=GOC_VOICE if track == "GOC" else None,
                                        model_name="gemini-3.8-flash-lite-tts", max_attempts=1,
                                        style_mode="speech_metadata")
        if len(audio) != 1 or not audio[0]:
            raise ValidationError("미리보기 음성 생성 실패")
        reserve("render", "preview", script)
        video = render_video(script, scenes=[{"image": images[0], "caption": caption,
                            "audio": audio[0], "is_hook": False}], require_storyboard=True)
        validate_rendered_video(video)
        logger.info("budget_pilot_finished track=%s video=%s", track, video)
        return 0
    except Exception:
        logger.exception("budget_pilot_failed track=%s", track)
        return 1


RUN_TODAY_VERSION = "1.1.0"  # 1.1.0: 예비 예약 새벽 선점 차단(KST min hour) (1.0.0 DN2026_0113)


def _is_backup_window_open(now=None) -> bool:
    """예비 cron 이 전날 지연으로 자정을 넘겨 새벽에 도착한 경우 본 실행 선점을 막는다."""
    import os
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    raw = os.getenv("PIPELINE_BACKUP_MIN_KST_HOUR", "0").strip()
    try:
        min_hour = int(raw)
    except ValueError:
        min_hour = 0
    if min_hour <= 0:
        return True
    now_kst = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Seoul"))
    return now_kst.hour >= min_hour


def _primary_already_started(track: str) -> bool:
    """DN2026_0113 D3: 오늘 이미 발행됐거나 production 슬롯이 생겼으면 예비 실행은 불필요하다.

    예비 실행은 '본 예약이 아예 오지 않은 날'만 메운다. 실패 회차 재시도는 하지 않는다
    (유료 생성 중복 방지). 슬롯은 claim 시 생성되므로 본 실행·수동 실행 흔적이 모두 잡힌다.
    """
    from src.drive_manager import has_published_today
    from src.pipeline_control import Control, enabled

    if has_published_today():
        return True
    if enabled():
        return bool(Control("production", track).status().get("exists"))
    return False


def run_today() -> int:
    """예약·full 진입점. 휴장/예비 판정은 운영 슬롯 claim·OAuth·유료 호출 이전에 한다."""
    import os

    configure_logging()
    role = os.getenv("PIPELINE_SCHEDULE_ROLE", "primary")
    logger.info("run_today_started version=%s session_gate=%s role=%s",
                RUN_TODAY_VERSION, SESSION_GATE_VERSION, role)
    try:
        validate_us_session_day()
    except UsMarketHoliday as e:
        logger.info("pipeline_skipped_us_market_holiday reason=%s", e)
        return 0
    track = select_daily_hero()
    if role == "backup":
        if not _is_backup_window_open():
            logger.info("pipeline_skipped_backup_too_early reason=before_backup_window track=%s", track)
            return 0
        try:
            started = _primary_already_started(track)
        except Exception as e:  # noqa: BLE001 -- 판정 불가면 중복 과금 위험이 있어 진행하지 않는다
            logger.error("backup_gate_check_failed reason=%s", type(e).__name__)
            return 1
        if started:
            logger.info("pipeline_skipped_backup_not_needed reason=primary_already_started track=%s", track)
            return 0
        logger.warning("backup_run_started reason=primary_schedule_missing track=%s", track)
    return main(track=track)


if __name__ == "__main__":
    modes = {"--video-pilot": lambda: budget_video_pilot("EDT"),
             "--run-today": run_today,
             "--goc-video-pilot": lambda: budget_video_pilot("GOC"),
             "--daily-video-pilot": budget_video_pilot,
             "--production-video-pilot": lambda: main(video_pilot=True, track=select_daily_hero())}
    if not sys.argv[1:]:
        raise SystemExit(run_today())
    if len(sys.argv) != 2 or sys.argv[1] not in modes:
        raise SystemExit("usage: python main.py [--run-today|--video-pilot|--goc-video-pilot|--daily-video-pilot|--production-video-pilot]")
    raise SystemExit(modes[sys.argv[1]]())
