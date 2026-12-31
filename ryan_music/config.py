"""Isolated configuration constants for RYAN RYU | EDT 세계관·음악 automation."""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
CATALOG_PATH = PACKAGE_DIR / "catalog.json"

# Isolated artifact paths (already covered by top-level `.gitignore` -> `artifacts/`)
ARTIFACTS_DIR = REPO_ROOT / "artifacts" / "ryan_music"
DEFAULT_LEDGER_PATH = ARTIFACTS_DIR / "ledger.json"

# Dedicated secret/env names — NEVER silently reuse `YOUTUBE_REFRESH_TOKEN`
# (which belongs to the sister channel '투자히어로 EDTUnivers').
ENV_REFRESH_TOKEN = "RYAN_YOUTUBE_REFRESH_TOKEN"
ENV_CLIENT_ID = "RYAN_YOUTUBE_CLIENT_ID"
ENV_CLIENT_SECRET = "RYAN_YOUTUBE_CLIENT_SECRET"
# Optional fallback ONLY for OAuth App credentials (client ID/secret), NEVER refresh token
ENV_FALLBACK_CLIENT_ID = "YOUTUBE_CLIENT_ID"
ENV_FALLBACK_CLIENT_SECRET = "YOUTUBE_CLIENT_SECRET"

# Standard YouTube API category: 10 = Music
DEFAULT_YOUTUBE_CATEGORY_ID = "10"

# Safety limits
MAX_DOWNLOAD_BYTES = 120 * 1024 * 1024
MAX_TITLE_CHARS = 100
MAX_DESCRIPTION_CHARS = 4800

# Exit codes matching existing repo ops bridge convention
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_UNKNOWN = 3
EXIT_AUTH_REQUIRED = 4

# Canonical playlists managed by RYAN RYU Ops Bridge
PLAYLISTS: dict[str, dict[str, str]] = {
    "playlist_lofi": {
        "title": "🎧 새벽 코딩·미장 플레이리스트 | EDT UNIVERSE",
        "description": (
            "새벽 코딩·야간 미국장 트레이딩·집중 작업 시 틀어두기 좋은 "
            "RYU RYAN | EDT UNIVERSE 롱폼 플레이리스트 모음.\n"
            "※ 모든 트랙은 AI 음악 도구(Suno)로 제작되었습니다."
        ),
    },
    "shorts_ost": {
        "title": "🔥 EDT UNIVERSE OST 쇼츠 | 30초 킬링파트",
        "description": (
            "EDT UNIVERSE 26y · RECOMPILE 핵심 트랙의 24초 하이라이트 쇼츠 모음.\n"
            "풀버전은 각 쇼츠의 관련 동영상(32분 플레이리스트)에서 이어 들으실 수 있습니다."
        ),
    },
    "season1_main": {
        "title": "EDT 시즌1 본편 | EDT UNIVERSE",
        "description": (
            "EDT UNIVERSE 세계관 시즌1 본편 정주행 재생목록.\n"
            "히어로와 빌런, 그리고 15년차 금융개발자의 밤을 따라갑니다."
        ),
    },
    "lore_shorts": {
        "title": "⚡ EDT 세계관 도감 & 비하인드",
        "description": (
            "EDT·FG-01·LEV-01과 빌런 설정, 트랙 비하인드를 60초로 풀어내는 세계관 도감 쇼츠."
        ),
    },
    "recompile_dev": {
        "title": "💻 RECOMPILE — 개발자의 밤",
        "description": (
            "본캐 개발자 싱글 RECOMPILE (Background Process · 다시, 컴파일) 트랙 및 코딩 쇼츠 모음."
        ),
    },
}

# Standard CTA comment presets per playlist slug
CTA_PRESETS: dict[str, str] = {
    "shorts_ost": (
        "🎧 이 곡의 풀버전이 궁금하다면 아래 '관련 동영상' 32분 플레이리스트에서 바로 이어 들으실 수 있습니다!\n"
        "▶ EDT OST 쇼츠 모아보기: {playlist_url}"
    ),
    "playlist_lofi": (
        "새벽 작업·코딩·미국장 모니터링 중 함께해 주셔서 감사합니다 🌙\n"
        "가장 마음에 드는 트랙 타임스탬프를 댓글로 남겨주세요!\n"
        "▶ 플레이리스트 전편 보기: {playlist_url}"
    ),
    "season1_main": (
        "EDT UNIVERSE 시즌1을 시청해 주셔서 감사합니다 ⚡\n"
        "▶ 시즌1 본편 정주행: {playlist_url}"
    ),
    "lore_shorts": (
        "다음 도감에서 다뤄줬으면 하는 EDT 캐릭터나 트랙이 있다면 댓글로 알려주세요!\n"
        "▶ 세계관 도감 모아보기: {playlist_url}"
    ),
    "recompile_dev": (
        "새벽 빌드·야근 파이팅입니다 💻 본캐 개발자 싱글 [RECOMPILE] 2027.01.29 정식 발매!\n"
        "▶ 개발자의 밤 모아보기: {playlist_url}"
    ),
}
