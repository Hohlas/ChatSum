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


# Variants generated locally from a Hugging Face fp32 ONNX file. The upstream
# repo ships an AVX512-only qint8 file, which is not usable on older CPUs; a
# dynamic int8 quantization of the fp32 graph runs on AVX2/SSE too.
QUANTIZED_SOURCES = {
    "model_int8.onnx": "model.onnx",
}


def _quantize_dynamic(source: str, target: str) -> None:
    try:
        from onnxruntime.quantization import QuantType, quantize_dynamic
    except Exception as exc:
        raise EmbeddingError(
            "onnx is required to build the quantized model "
            "(pip install onnx)") from exc
    tmp = target + ".part"
    quantize_dynamic(source, tmp, weight_type=QuantType.QInt8,
                     per_channel=True)
    os.replace(tmp, target)


def ensure_model(profile: EmbeddingProfile, model_dir: str,
                 revision: str = None, verify_only: bool = False,
                 keep_source: bool = False) -> dict:
    revision = revision or profile.revision
    os.makedirs(model_dir, exist_ok=True)
    base = (f"https://huggingface.co/{profile.model_id}/resolve/"
            f"{revision}")
    if verify_only:
        return validate_model_dir(model_dir, profile)
    target_path = os.path.join(model_dir, profile.onnx_variant)
    source_name = QUANTIZED_SOURCES.get(profile.onnx_variant)
    if source_name:
        if not os.path.isfile(target_path) or os.path.getsize(target_path) == 0:
            source_path = os.path.join(model_dir, source_name)
            if (not os.path.isfile(source_path)
                    or os.path.getsize(source_path) == 0):
                _download(f"{base}/onnx/{source_name}", source_path)
            print(f"quantize {source_name} -> {profile.onnx_variant} ...")
            _quantize_dynamic(source_path, target_path)
            if not keep_source:
                try:
                    os.remove(source_path)
                except OSError:
                    pass
    else:
        if not os.path.isfile(target_path) or os.path.getsize(target_path) == 0:
            _download(f"{base}/onnx/{profile.onnx_variant}", target_path)
    for name, url in ((TOKENIZER_FILE, f"{base}/{TOKENIZER_FILE}"),
                      (CONFIG_FILE, f"{base}/{CONFIG_FILE}")):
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
    parser.add_argument("--keep-source", action="store_true",
                        help="keep the downloaded fp32 ONNX after quantization")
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
                                verify_only=args.verify_only,
                                keep_source=args.keep_source)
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
