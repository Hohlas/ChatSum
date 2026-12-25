"""Shared pure parsers for configuration values (Task 11).

Two explicit error modes preserve the two layers' current behavior:
- strict helpers raise ValueError naming the key (service/config.py);
- lenient helpers return None on missing/invalid input (core/config.py and
  main.validate_config's reporting path).
"""

from __future__ import annotations

from typing import Mapping, Optional


def _raw(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def parse_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _raw(env, name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def parse_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _raw(env, name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    """1/true/yes/on/да -> True, 0/false/no/off/нет -> False, empty -> default."""
    raw = _raw(env, name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on", "да"):
        return True
    if raw in ("0", "false", "no", "off", "нет"):
        return False
    raise ValueError(f"{name} must be a boolean (1/0), got {raw!r}")


def lenient_int(env: Mapping[str, str], name: str,
                default: Optional[int] = None) -> Optional[int]:
    raw = _raw(env, name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return None


def lenient_float(env: Mapping[str, str], name: str,
                  default: Optional[float] = None) -> Optional[float]:
    raw = _raw(env, name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return None


def lenient_bool(env: Mapping[str, str], name: str,
                 default: Optional[bool] = None) -> Optional[bool]:
    raw = _raw(env, name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on", "да"):
        return True
    if raw in ("0", "false", "no", "off", "нет"):
        return False
    return None
