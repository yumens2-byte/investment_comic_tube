"""Gemini TTS 기반 한국어 내레이션 음성 합성.

TTS 모델은 오디오 전용 출력이며, 응답은 24kHz / mono / 16-bit PCM 원시 바이트다.
그대로는 재생/합성이 안 되므로 WAV 헤더를 씌워 저장한다.

API 미설정/실패 시 (None, 사유) 를 반환한다. renderer는 오디오가 없으면
고정 길이 무음 장면으로 폴백하므로 파이프라인은 죽지 않는다.
"""

from __future__ import annotations

from src.pipeline_control import generate as guarded_generate, current, ControlError, make_client

from array import array
import concurrent.futures
import contextvars
import logging
import os
import sys
import threading
import wave
from pathlib import Path

from src.quota import is_quota_exhausted

logger = logging.getLogger(__name__)

TTS_MODEL = "gemini-3.8-flash-tts"
TTS_VOICE = os.getenv("TTS_VOICE", "Charon")
TTS_MAX_ATTEMPTS = 2  # 최초 1회 + 재시도 1회

PCM_SAMPLE_RATE = 24000
PCM_CHANNELS = 1
PCM_SAMPLE_WIDTH = 2  # 16-bit

# 앞뒤 무음 트리밍(-45dB ≈ 185/32767). 앞 0.08초·뒤 0.12초만 남겨 비트 간 공백과 2번 비트 배속 왜곡을 줄인다.
SILENCE_AMPLITUDE_THRESHOLD = 185
SILENCE_KEEP_HEAD_SAMPLES = int(PCM_SAMPLE_RATE * 0.08)
SILENCE_KEEP_TAIL_SAMPLES = int(PCM_SAMPLE_RATE * 0.12)
MIN_TRIMMED_SAMPLES = int(PCM_SAMPLE_RATE * 0.30)


def _trim_silence_pcm(pcm: bytes) -> bytes:
    """24kHz 16-bit mono PCM 의 앞뒤 무음을 제거한다. 너무 짧아지면 원본 유지."""
    if not pcm or len(pcm) < PCM_SAMPLE_WIDTH * MIN_TRIMMED_SAMPLES:
        return pcm
    usable_len = len(pcm) - (len(pcm) % PCM_SAMPLE_WIDTH)
    samples = array("h")
    samples.frombytes(pcm[:usable_len])
    if sys.byteorder == "big":
        samples.byteswap()
    n = len(samples)
    first = None
    for i, val in enumerate(samples):
        if abs(val) >= SILENCE_AMPLITUDE_THRESHOLD:
            first = i
            break
    if first is None:
        return pcm
    last = n - 1
    for i in range(n - 1, first - 1, -1):
        if abs(samples[i]) >= SILENCE_AMPLITUDE_THRESHOLD:
            last = i
            break
    start = max(0, first - SILENCE_KEEP_HEAD_SAMPLES)
    end = min(n, last + 1 + SILENCE_KEEP_TAIL_SAMPLES)
    if (end - start) < MIN_TRIMMED_SAMPLES or (start == 0 and end == n):
        return pcm
    return pcm[start * PCM_SAMPLE_WIDTH : end * PCM_SAMPLE_WIDTH]


def _write_wave(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(PCM_CHANNELS)
        wf.setsampwidth(PCM_SAMPLE_WIDTH)
        wf.setframerate(PCM_SAMPLE_RATE)
        wf.writeframes(pcm)


def _extract_pcm(response) -> bytes | None:
    """TTS 응답에서 PCM 바이트를 뽑아낸다."""
    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline is not None else None
            if data:
                return data
    return None


DEFAULT_TONE = "긴장감 있고 힘 있는 톤으로 또박또박"


def synthesize_narrations(
    narrations: list[str],
    output_dir: str = "artifacts/audio",
    tones: list[str | None] | None = None,
    voice_name: str | None = None,
    model_name: str | None = None,
    max_attempts: int | None = None,
    style_mode: str = "prompt",
) -> tuple[list[str | None], str | None]:
    """내레이션 문장들을 음성 파일로 합성한다.

    반환: (문장별 wav 경로 목록(실패한 항목은 None), 폴백 사유)
    사유가 None 이면 전부 정상 합성된 것이다.

    style_mode (DN2026_0121):
      "prompt"          — 기존: 지시문+대사를 한 문장으로 보냄(기본값 불변)
      "speech_metadata" — 대사만 text, 톤은 Part.speech_metadata.style 로 분리. gemini-3.8 TTS 는
                          text 를 그대로 낭독하므로 지시문이 함께 읽히는 사고를 원천 차단한다.
    """
    if style_mode not in ("prompt", "speech_metadata"):
        raise ValueError(f"style_mode={style_mode!r}")
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.warning("tts_skipped reason=no_api_key")
        return [None] * len(narrations), "tts:no_api_key"

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        logger.warning("tts_skipped reason=google_genai_not_installed")
        return [None] * len(narrations), "tts:google_genai_not_installed"

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    client = (genai.Client(api_key=api_key, http_options=types.HttpOptions(
        retry_options=types.HttpRetryOptions(attempts=1))) if max_attempts == 1 else
        (make_client(api_key) if current() else genai.Client(api_key=api_key)))
    if current():
        client = make_client(api_key)
    config = types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name or TTS_VOICE)
            )
        ),
    )

    total = len(narrations)
    paths: list[str | None] = [None] * total
    errors: list[str | None] = [None] * total
    quota_aborted = threading.Event()
    attempts_limit = max_attempts if max_attempts is not None else TTS_MAX_ATTEMPTS

    def _synthesize_one(idx: int, line: str) -> None:
        if quota_aborted.is_set():
            errors[idx] = "quota_exhausted"
            return
        from src.asset_store import restore, save
        asset_inputs = {"line": line, "tone": tones[idx] if tones and idx < len(tones) else None,
                        "voice": voice_name or TTS_VOICE, "model": model_name or TTS_MODEL}
        if style_mode != "prompt":
            asset_inputs["style_mode"] = style_mode   # DN2026_0121: 기본 경로 캐시 키는 불변
        asset_path = out_dir / f"narration_{idx}.wav"
        if restore("tts", idx, asset_inputs, asset_path):
            paths[idx] = str(asset_path)
            return
        # 스타일 지시문이 그대로 낭독되지 않도록 낭독 구간을 명확히 분리한다
        tone = (tones[idx] if tones and idx < len(tones) and tones[idx] else DEFAULT_TONE)
        if style_mode == "speech_metadata":
            # DN2026_0121: 대본(text)과 낭독 지시(style)를 분리 — 공식 speech_metadata 방식
            prompt = [types.Content(role="user", parts=[types.Part(
                text=line, speech_metadata=types.SpeechMetadata(style=tone))])]
        else:
            prompt = (
                f"다음 대사를 {tone}으로 낭독해라. "
                f"낭독할 대사: {line}"
            )
        pcm = None
        last_err: str | None = None
        for attempt in range(attempts_limit):
            if quota_aborted.is_set():
                last_err = "quota_exhausted"
                break
            try:
                response = guarded_generate(
                    client, "tts", idx,
                    model=model_name or TTS_MODEL, contents=prompt, config=config,
                )
                pcm = _extract_pcm(response)
            except ControlError:
                raise
            except Exception as e:  # noqa: BLE001 - 외부 API 실패는 무음 장면으로 폴백
                last_err = f"{type(e).__name__}"
                logger.warning(
                    "tts_call_failed index=%s attempt=%s reason=%s: %s",
                    idx, attempt + 1, last_err, e,
                )
                if is_quota_exhausted(e):
                    quota_aborted.set()
                    last_err = "quota_exhausted"
                    logger.warning("tts_aborted reason=quota_exhausted remaining=%s", total - idx - 1)
                    break
                continue

            if pcm:
                if attempt > 0:
                    logger.info("tts_retry_succeeded index=%s attempt=%s", idx, attempt + 1)
                break
            last_err = "no_audio_in_response"
            logger.warning("tts_empty index=%s attempt=%s", idx, attempt + 1)

        if not pcm:
            errors[idx] = last_err
            return

        trimmed = _trim_silence_pcm(pcm)
        _write_wave(asset_path, trimmed)
        save("tts", idx, asset_inputs, asset_path)
        paths[idx] = str(asset_path)

    # 0번 비트는 먼저 실행해 한도 소진(429) 시 남은 호출을 즉시 차단한다(fail-fast).
    if total > 0:
        _synthesize_one(0, narrations[0])
    if total > 1 and not quota_aborted.is_set():
        if total <= 2:
            _synthesize_one(1, narrations[1])
        else:
            workers = min(3, total - 1)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(contextvars.copy_context().run, _synthesize_one, idx, narrations[idx])
                    for idx in range(1, total)
                ]
                for fut in futures:
                    fut.result()

    ok_count = sum(1 for p in paths if p)
    logger.info("tts_finished ok=%s total=%s model=%s style_mode=%s",
                ok_count, total, model_name or TTS_MODEL, style_mode)

    if ok_count == 0:
        last_error = "quota_exhausted" if quota_aborted.is_set() else next((e for e in reversed(errors) if e), "unknown")
        return paths, f"tts:{last_error}"
    if ok_count < total:
        return paths, f"tts:partial_{ok_count}of{total}"
    return paths, None
