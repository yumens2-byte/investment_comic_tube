"""Gemini 기반 정적 이미지 생성.

Imagen(`generate_images`)은 Developer API(API 키) 모드에서 사용할 수 없고
2026-08-17자로 종료됐다. 이미지 생성은 `generate_content` + 이미지 지원 모델로
수행하며, 응답은 parts 안의 inline_data(바이트)로 돌아온다.

API 미설정/실패 시 (빈 리스트, 사유) 를 반환한다.
renderer는 빈 리스트를 받으면 텍스트카드로 자동 폴백하고,
사유는 main에서 episodes.degraded_reason 으로 기록된다.
"""

from __future__ import annotations

from src.pipeline_control import generate as guarded_generate, current, ControlError, make_client

import concurrent.futures
import contextvars
import hashlib
import logging
import os
import threading
from pathlib import Path

from src.characters import HERO_APPEARANCE, get_villain_appearance
from src.quota import is_quota_exhausted

logger = logging.getLogger(__name__)

IMAGE_MODEL = "gemini-3.1-flash-image"
IMAGE_LITE_MODEL = "gemini-3.1-flash-lite-image"
DEFAULT_IMAGE_SIZE = "1K"

# 비용 절감 A안: 4슬롯 EDT 기본 구성에서 핵심 컷(0=훅 클로즈업, 3=클라이맥스 대결)은
# 고품질 IMAGE_MODEL, 보조 컷(1=빌런 위협, 2=히어로 등장)은 IMAGE_LITE_MODEL 을 사용한다.
EDT_SLOT_MODELS = (
    IMAGE_MODEL,
    IMAGE_LITE_MODEL,
    IMAGE_LITE_MODEL,
    IMAGE_MODEL,
)

# 비용 통제: 비트 수와 무관하게 생성할 이미지 장수. renderer 가 비트에 재사용한다.
DEFAULT_IMAGE_COUNT = int(os.getenv("IMAGE_COUNT", "3"))

# 캐릭터 외형 일관성용 레퍼런스 이미지 슬롯.
# 파일이 있으면 매 생성 요청에 참조 이미지로 함께 넣어 회차 간 EDT 외형을 고정한다.
# 파일이 없으면 텍스트 프롬프트만으로 생성한다(기존 동작 유지).
# 주의: 참조 이미지는 입력 토큰이 추가 과금된다(이미지당 약 1120토큰).
REFERENCE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}


def _scene_omits_hero(scene: str | None) -> bool:
    """장면 지시문이 히어로 미등장을 명시하면(예: 슬롯 1 빌런 단독 컷) 레퍼런스 첨부를 생략한다."""
    return bool(scene and "not visible" in scene.lower())


def _resolve_slot_model(
    idx: int,
    total: int,
    track: str | None,
    model_name: str | None,
    slot_models: list[str] | tuple[str, ...] | None,
) -> str:
    if model_name:
        return model_name
    if slot_models and idx < len(slot_models) and slot_models[idx]:
        return slot_models[idx]
    if track != "GOC" and total == len(EDT_SLOT_MODELS):
        return EDT_SLOT_MODELS[idx]
    return IMAGE_MODEL


def _load_reference_images(reference_dir: str | None = None) -> list[tuple[bytes, str]]:
    """레퍼런스 이미지를 (바이트, mime) 목록으로 읽는다. 없으면 빈 목록."""
    ref_dir = Path(reference_dir or os.getenv("REFERENCE_DIR", "assets/reference"))
    if not ref_dir.is_dir():
        return []

    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
    refs: list[tuple[bytes, str]] = []
    for path in sorted(ref_dir.iterdir()):
        suffix = path.suffix.lower()
        if suffix not in REFERENCE_EXTENSIONS:
            continue
        try:
            refs.append((path.read_bytes(), mime_map[suffix]))
        except OSError as e:
            logger.warning("reference_image_read_failed path=%s reason=%s", path, e)
    return refs


def _build_prompt(script_data: dict, scene: str | None = None, has_reference: bool = False) -> str:
    villain = script_data.get("villain", "Unknown")
    theme = script_data.get("theme", "")
    scene_line = (
        f"Scene to depict: {scene} "
        if scene
        else f"The tiger hero confronts {villain} in a dramatic market battle scene. "
    )
    if script_data.get("track") == "GOC":
        hero = (
            "Guardian of Capital (GOC), the capital-protection heroine. "
            "Use the supplied reference as the exact design: human face and human ears, long blonde hair, "
            "blue eyes, ornate white-and-gold armor, large white feathered wings, and dark red cape. "
            "Preserve the reference's equipment and left/right arrangement; do not invent a weapon."
        )
        scene_line = f"Scene to depict from GOC's protective perspective: {scene or 'GOC assesses market risk.'} "
    elif _scene_omits_hero(scene):
        hero = ""
    else:
        hero = HERO_APPEARANCE + " "
    return (
        "Vertical 9:16 comic-style illustration for a financial-market story "
        "called 'EDT Universe'. "
        f"{hero}"
        f"{get_villain_appearance(villain)} "
        f"{scene_line}"
        f"Theme: {theme}. "
        "Keep the art style, character designs and colour palette perfectly consistent "
        "with the described characters across every scene. "
        + (
            ("Use the provided reference as the definitive look of GOC. " if script_data.get("track") == "GOC" else
             "Use the provided reference image(s) as the definitive look of the hero EDT: match his face, fur pattern, suit and chainsaw exactly. ")
            if has_reference
            else ""
        )
        +
        "CRITICAL: the image must contain absolutely NO text, NO letters, NO words, "
        "NO numbers, NO captions, NO speech bubbles, NO signage, NO watermarks and "
        "NO logos of any kind, in any language. Purely visual illustration only. "
        "Compose exactly one continuous scene from one camera viewpoint. "
        "Character anatomy, equipment and environment must continue naturally to every edge. No split panels, horizontal scene boundaries, inset scenes, or separate background strips. Do not reserve an empty area for text. "
        "No blank bands, solid-color margins, or empty gray space."
    )


def _extract_image_bytes(response) -> list[bytes]:
    """generate_content 응답의 parts 에서 이미지 바이트만 뽑아낸다."""
    images: list[bytes] = []
    parts = getattr(response, "parts", None) or []
    for part in parts:
        inline = getattr(part, "inline_data", None)
        data = getattr(inline, "data", None) if inline is not None else None
        if data:
            images.append(data)
    return images


def generate_scene_images(
    script_data: dict,
    output_dir: str = "artifacts/images",
    scenes: list[str] | None = None,
    count: int = 2,
    model_name: str | None = None,
    image_size: str | None = None,
    slot_models: list[str] | tuple[str, ...] | None = None,
) -> tuple[list[str | None], str | None]:
    """비트별 장면 이미지를 생성해 (경로 목록, 실패 사유) 를 반환한다.

    scenes 가 주어지면 각 장면 지시문마다 이미지를 1장씩 생성한다.
    실패한 장면은 목록에서 None 이며, renderer 가 해당 장면을 건너뛴다.
    사유가 None 이면 전부 정상 생성된 것이다.
    """
    scene_list: list[str | None] = list(scenes) if scenes else [None] * count
    total = len(scene_list)

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.warning("image_generation_skipped reason=no_api_key")
        return [None] * total, "image:no_api_key"

    try:
        from google import genai
    except ImportError:
        logger.warning("image_generation_skipped reason=google_genai_not_installed")
        return [None] * total, "image:google_genai_not_installed"

    from google.genai import types

    client = (genai.Client(api_key=api_key, http_options=types.HttpOptions(
        retry_options=types.HttpRetryOptions(attempts=1))) if model_name else
        (make_client(api_key) if current() else genai.Client(api_key=api_key)))
    track = script_data.get("track")
    if track == "GOC":
        ref_dir = Path(os.getenv("GOC_REFERENCE_DIR", "assets/reference/goc"))
        references = _load_reference_images(str(ref_dir))
        if not references:
            raise ValueError(f"GOC reference image required: {ref_dir}")
    else:
        references = _load_reference_images()
    if references:
        logger.info("reference_images_loaded count=%s", len(references))

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_size = image_size or DEFAULT_IMAGE_SIZE

    paths: list[str | None] = [None] * total
    errors: list[str | None] = [None] * total
    quota_aborted = threading.Event()

    def _generate_one(idx: int, scene: str | None) -> None:
        if quota_aborted.is_set():
            errors[idx] = "quota_exhausted"
            return
        from src.asset_store import restore, save
        slot_model = _resolve_slot_model(idx, total, track, model_name, slot_models)
        slot_refs = [] if (track != "GOC" and _scene_omits_hero(scene)) else references
        asset_inputs = {
            "script": script_data,
            "scene": scene,
            "model": slot_model,
            "size": effective_size,
            "references": [hashlib.sha256(data).hexdigest() for data, _ in slot_refs],
        }
        asset_path = out_dir / f"scene_{idx}.png"
        if restore("image", idx, asset_inputs, asset_path):
            paths[idx] = str(asset_path)
            return
        prompt = _build_prompt(script_data, scene, bool(slot_refs))
        contents: list = [
            types.Part.from_bytes(data=data, mime_type=mime) for data, mime in slot_refs
        ]
        contents.append(prompt)
        try:
            kwargs = {
                "model": slot_model,
                "contents": contents,
                "config": types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    image_config=types.ImageConfig(aspect_ratio="9:16", image_size=effective_size),
                ),
            }
            response = guarded_generate(client, "image", idx, **kwargs)
            image_bytes = _extract_image_bytes(response)
        except ControlError:
            raise
        except Exception as e:  # noqa: BLE001 - 외부 API 실패는 렌더링 폴백으로 흡수
            err = f"{type(e).__name__}"
            logger.warning("image_generation_call_failed index=%s model=%s reason=%s: %s", idx, slot_model, err, e)
            if is_quota_exhausted(e):
                quota_aborted.set()
                errors[idx] = "quota_exhausted"
                logger.warning("image_generation_aborted reason=quota_exhausted remaining=%s", total - idx - 1)
            else:
                errors[idx] = err
            return

        if not image_bytes:
            errors[idx] = "no_inline_image_in_response"
            logger.warning("image_generation_empty index=%s model=%s", idx, slot_model)
            return

        asset_path.write_bytes(image_bytes[0])
        if current():
            from src.content_quality import validate_image_assets
            validate_image_assets([str(asset_path)], expected_slots=1)
        save("image", idx, asset_inputs, asset_path)
        paths[idx] = str(asset_path)

    # 슬롯 0은 먼저 실행해 한도 소진(429) 시 남은 호출을 즉시 차단한다(fail-fast).
    if total > 0:
        _generate_one(0, scene_list[0])
    if total > 1 and not quota_aborted.is_set():
        workers = min(3, total - 1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, _generate_one, idx, scene_list[idx])
                for idx in range(1, total)
            ]
            for fut in futures:
                fut.result()

    ok_count = sum(1 for p in paths if p)
    models_used = sorted({_resolve_slot_model(i, total, track, model_name, slot_models) for i in range(total)})
    logger.info("image_generation_finished count=%s total=%s models=%s size=%s",
                ok_count, total, ",".join(models_used), effective_size)

    if ok_count == 0:
        last_error = "quota_exhausted" if quota_aborted.is_set() else next((e for e in reversed(errors) if e), "unknown")
        return paths, f"image:{last_error}"
    if ok_count < total:
        return paths, f"image:partial_{ok_count}of{total}"
    return paths, None
