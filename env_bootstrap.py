"""Load the secrets/env file once, before importing main/service modules.

Kept dependency-light on purpose: it must run before `service.config` and
`main` are imported so `CHATSUM_ENV_FILE` / `CHATSUM_BOT_CONFIG` values from
the env file are visible to those modules' lazy path resolvers.
"""

from __future__ import annotations

import os

DEFAULT_ENV_FILE = "/etc/chatsum/chatsum.env"


def env_file_path(env=None) -> str:
    source = os.environ if env is None else env
    return source.get("CHATSUM_ENV_FILE") or DEFAULT_ENV_FILE


def load_env_file_once(env=None) -> str:
    """Load the env file without overriding real environment variables."""
    path = env_file_path(env)
    try:
        from dotenv import load_dotenv
    except Exception:
        return path
    load_dotenv(path, override=False)
    return path
