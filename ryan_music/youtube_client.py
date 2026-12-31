"""Strictly isolated OAuth client for 'RYAN RYU | EDT 세계관·음악' channel.

Safety invariant:
    This module NEVER reads `YOUTUBE_REFRESH_TOKEN` (which belongs to
    '투자히어로 EDTUnivers'). Only `RYAN_YOUTUBE_REFRESH_TOKEN` is accepted so
    cross-channel upload accidents are impossible by construction.
"""

from __future__ import annotations

import os
from typing import Any

import requests

from ryan_music.config import (
    ENV_CLIENT_ID,
    ENV_CLIENT_SECRET,
    ENV_FALLBACK_CLIENT_ID,
    ENV_FALLBACK_CLIENT_SECRET,
    ENV_REFRESH_TOKEN,
)
from ryan_music.security import mask_secrets

TOKEN_URI = "https://oauth2.googleapis.com/token"
TOKENINFO_URI = "https://oauth2.googleapis.com/tokeninfo"


class AuthRequiredError(RuntimeError):
    """Raised when RYAN_YOUTUBE_REFRESH_TOKEN is missing, expired, or lacks scopes."""


def resolve_oauth_env(env: dict[str, str] | None = None) -> tuple[str, str, str]:
    """Return (client_id, client_secret, refresh_token) for RYAN RYU channel only."""
    src = os.environ if env is None else env
    refresh_token = (src.get(ENV_REFRESH_TOKEN) or "").strip()
    if not refresh_token:
        raise AuthRequiredError(
            f"Missing required secret {ENV_REFRESH_TOKEN}. "
            "RYAN RYU automation intentionally refuses to reuse YOUTUBE_REFRESH_TOKEN "
            "to prevent cross-channel uploads."
        )
    client_id = (
        src.get(ENV_CLIENT_ID) or src.get(ENV_FALLBACK_CLIENT_ID) or ""
    ).strip()
    client_secret = (
        src.get(ENV_CLIENT_SECRET) or src.get(ENV_FALLBACK_CLIENT_SECRET) or ""
    ).strip()
    if not client_id or not client_secret:
        raise AuthRequiredError(
            f"Missing OAuth client credentials ({ENV_CLIENT_ID}/{ENV_CLIENT_SECRET} "
            f"or fallback {ENV_FALLBACK_CLIENT_ID}/{ENV_FALLBACK_CLIENT_SECRET})."
        )
    return client_id, client_secret, refresh_token


def build_credentials(env: dict[str, str] | None = None) -> Any:
    """Create and refresh google.oauth2.credentials.Credentials for RYAN RYU."""
    client_id, client_secret, refresh_token = resolve_oauth_env(env)

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
    )
    try:
        creds.refresh(Request())
    except Exception as exc:
        raise AuthRequiredError(
            f"Failed to refresh {ENV_REFRESH_TOKEN}: {mask_secrets(str(exc))}"
        ) from exc
    return creds


def get_token_scopes(access_token: str, timeout: float = 15.0) -> list[str]:
    """Query Google tokeninfo endpoint for granted OAuth scopes."""
    resp = requests.get(
        TOKENINFO_URI, params={"access_token": access_token}, timeout=timeout
    )
    if resp.status_code != 200:
        raise AuthRequiredError(
            f"tokeninfo check failed (HTTP {resp.status_code}): {mask_secrets(resp.text)}"
        )
    scope_str = resp.json().get("scope", "")
    return [s for s in scope_str.split() if s]


def get_youtube_service(creds: Any | None = None) -> Any:
    from googleapiclient.discovery import build

    c = creds or build_credentials()
    return build("youtube", "v3", credentials=c, cache_discovery=False)


def get_analytics_service(creds: Any | None = None) -> Any:
    from googleapiclient.discovery import build

    c = creds or build_credentials()
    return build("youtubeAnalytics", "v2", credentials=c, cache_discovery=False)
