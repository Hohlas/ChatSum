#!/usr/bin/env python3
"""Download and verify the local RAG ONNX embedding model.

The model files are not committed to git and not part of the CSV backup. This
deployment helper downloads them once into `BOT_RAG_MODEL_DIR` (or `--dir`),
writes `model_manifest.json` with sizes/sha256 and refuses a partial or
mismatched model. It is never run at service startup.

Usage (from the repo root):
    ./venv/bin/python tools/rag_model.py
    ./venv/bin/python tools/rag_model.py --verify-only
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import build_core_config, MODEL_CONFIG_FILE  # noqa: E402
from core.embeddings import (EmbeddingError, EmbeddingProfile,  # noqa: E402
                             MANIFEST_FILE, TOKENIZER_FILE, CONFIG_FILE,
                             profile_from_core, validate_model_dir,
                             write_manifest)
from core.generation import load_model_config  # noqa: E402
from service.config import load_settings  # noqa: E402


def configured_profile() -> EmbeddingProfile:
    core = build_core_config({})
    load_model_config(core, MODEL_CONFIG_FILE)
    return profile_from_core(core)


def configured_dir() -> str:
    return (load_settings().get("BOT_RAG_MODEL_DIR")
            or "models/multilingual-e5-small").strip()


def _download(url: str, path: str) -> None:
    tmp = path + ".part"
    print(f"download {os.path.basename(path)} ...")
    with urllib.request.urlopen(url, timeout=60) as response, \
            open(tmp, "wb") as handle:
        while True:
            block = response.read(1024 * 1024)
            if not block:
                break
            handle.write(block)
    os.replace(tmp, path)


def ensure_model(profile: EmbeddingProfile, model_dir: str,
                 revision: str = None, verify_only: bool = False) -> dict:
    revision = revision or profile.revision
    os.makedirs(model_dir, exist_ok=True)
    base = (f"https://huggingface.co/{profile.model_id}/resolve/"
            f"{revision}")
    files = {
        profile.onnx_variant: f"{base}/onnx/{profile.onnx_variant}",
        TOKENIZER_FILE: f"{base}/{TOKENIZER_FILE}",
        CONFIG_FILE: f"{base}/{CONFIG_FILE}",
    }
    if verify_only:
        return validate_model_dir(model_dir, profile)
    for name, url in files.items():
        path = os.path.join(model_dir, name)
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            _download(url, path)
    manifest = write_manifest(model_dir, profile)
    validate_model_dir(model_dir, profile)
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=None,
                        help="model directory (default BOT_RAG_MODEL_DIR)")
    parser.add_argument("--variant", default=None,
                        help="ONNX file name (default profile)")
    parser.add_argument("--revision", default=None)
    parser.add_argument("--model-id", default=None)
    parser.add_argument("--dimension", type=int, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--query-prefix", default=None)
    parser.add_argument("--passage-prefix", default=None)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)
    profile = configured_profile()
    if any(value is not None for value in (
            args.revision, args.variant, args.model_id, args.dimension,
            args.max_tokens, args.query_prefix, args.passage_prefix)):
        profile = EmbeddingProfile(
            model_id=args.model_id or profile.model_id,
            revision=args.revision or profile.revision,
            onnx_variant=args.variant or profile.onnx_variant,
            dimension=args.dimension or profile.dimension,
            max_tokens=args.max_tokens or profile.max_tokens,
            query_prefix=(profile.query_prefix if args.query_prefix is None
                          else args.query_prefix),
            passage_prefix=(profile.passage_prefix
                            if args.passage_prefix is None
                            else args.passage_prefix),
            pooling=profile.pooling, normalize=profile.normalize,
            chunker_version=profile.chunker_version)
    model_dir = args.dir or configured_dir()
    try:
        manifest = ensure_model(profile, model_dir, args.revision,
                                verify_only=args.verify_only)
    except (EmbeddingError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "model_dir": model_dir, "model_id": profile.model_id,
        "revision": manifest.get("revision"),
        "variant": profile.onnx_variant, "dimension": profile.dimension,
        "fingerprint": profile.fingerprint,
        "manifest": os.path.join(model_dir, MANIFEST_FILE),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
