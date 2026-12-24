#!/usr/bin/env python3
"""Shared helpers for the offline RAG evaluation tools.

No secrets are read or printed here: provider keys live in the process
environment and only their presence/names are inspected.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import main  # noqa: E402
from service.rag_query import usage_from_response  # noqa: E402

PROVIDER_ORDER = ("google", "openrouter", "opencode", "nvidia", "tokenharbor")
PROVIDER_KEY_BASE = {
    "google": "GOOGLE_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "opencode": "OPENCODE_GO_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "tokenharbor": "TOKENHARBOR_API_KEY",
}


def parse_model_spec(spec: str):
    """Parse ``provider/model[@effort]`` into (provider, model, effort)."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("empty model spec")
    effort = None
    if "@" in raw:
        raw, effort = raw.rsplit("@", 1)
        effort = effort.strip().lower() or None
    if "/" not in raw:
        raise ValueError(f"model spec must be provider/model: {spec!r}")
    provider, model = raw.split("/", 1)
    provider = provider.strip().lower()
    model = model.strip()
    if provider not in PROVIDER_ORDER or not model:
        raise ValueError(f"invalid model spec: {spec!r}")
    return provider, model, effort


def provider_has_key(core, provider: str) -> bool:
    if provider == "google":
        return bool(getattr(core, "google_api_keys", None)
                    or getattr(core, "google_api_key", ""))
    return bool((getattr(core, "llm_api_keys", {}) or {}).get(provider))


def missing_key_names(core) -> list:
    """Names of the base key variables for providers without a key."""
    return [PROVIDER_KEY_BASE[p] for p in PROVIDER_ORDER
            if not provider_has_key(core, p)]


def candidate_models(core) -> list:
    """Configured default pairs for providers whose key is present."""
    result = []
    defaults = getattr(core, "default_model", {}) or {}
    efforts = getattr(core, "reasoning_effort", {}) or {}
    for provider in PROVIDER_ORDER:
        if not provider_has_key(core, provider):
            continue
        model = str(defaults.get(provider) or "").strip()
        if not model:
            continue
        result.append({
            "provider": provider,
            "model": model,
            "reasoning_effort": str(efforts.get(provider) or "").strip()
            or None,
        })
    return result


def pair_id(provider: str, model: str) -> str:
    return f"{provider}/{model}"


def model_identity(provider: str, model: str) -> tuple:
    return (str(provider).strip().lower(), str(model).strip())


async def call_provider(core, provider: str, model: str, messages: list, *,
                        reasoning_effort: str = None,
                        temperature: float = 0.0,
                        max_tokens: int = 1600) -> dict:
    """One provider call through the existing role/provider seam.

    The provider layer owns key rotation, retries and deadlines. No token
    usage is written to any database by this helper.
    """
    provider = str(provider or "").strip().lower()
    model = str(model or "").strip()
    if provider not in PROVIDER_ORDER or not model:
        raise ValueError(f"invalid provider/model: {provider!r}/{model!r}")
    if not provider_has_key(core, provider):
        raise RuntimeError(f"provider key missing: {PROVIDER_KEY_BASE[provider]}")
    main.select_api_key_for_new_summary(core, provider)
    model_cfg = main.get_model_generation_config(core, model, provider)
    effort = (str(reasoning_effort).strip().lower()
              if reasoning_effort is not None
              else str(model_cfg.get("reasoning_effort") or "").strip().lower())
    request_params = {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "max_completion_tokens": min(
            int(max_tokens),
            int(model_cfg.get("output_max_tokens") or max_tokens)),
    }
    if effort:
        request_params["reasoning_effort"] = effort
    started = time.monotonic()
    response = await main.execute_gemini_request(
        core, request_params, provider=provider)
    elapsed = round(time.monotonic() - started, 4)
    text = str(main._first_choice_text(response) or "")
    prompt_chars = sum(len(str(item.get("content") or ""))
                       for item in messages)
    usage = usage_from_response(response, prompt_chars, len(text))
    return {
        "text": text,
        "usage": usage,
        "model": model,
        "provider": provider,
        "reasoning_effort": effort or None,
        "elapsed_sec": elapsed,
    }


def parse_json_object(text: str):
    """Extract the first JSON object from a model answer; raise ValueError."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty response")
    fence = raw.find("```")
    if fence >= 0:
        end = raw.find("```", fence + 3)
        if end > fence:
            raw = raw[fence + 3:end].strip()
            if raw.lower().startswith("json"):
                raw = raw[4:].lstrip()
    try:
        value = json.loads(raw)
    except ValueError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            raise
        value = json.loads(raw[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("response is not a JSON object")
    return value


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_json(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def write_private_text(path: str, text: str) -> None:
    path = str(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def write_private_json(path: str, value) -> None:
    write_private_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
