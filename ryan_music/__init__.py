"""Isolated automation suite for the 'RYAN RYU | EDT 세계관·음악' YouTube channel.

Design rule:
    This package is strictly isolated from the existing '투자히어로 EDTUnivers'
    pipelines (`main.py`, `src/*`, `scripts/*`). It uses its own OAuth secret
    namespace (`RYAN_YOUTUBE_REFRESH_TOKEN`), its own artifact directory
    (`artifacts/ryan_music/`), and its own GitHub Actions workflows so existing
    production pipelines are never affected.
"""

__version__ = "1.0.0"
