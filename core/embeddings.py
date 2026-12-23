"""Local ONNX Runtime encoder for RAG embeddings.

No network access at inference time and no torch/transformers dependency: the
forward pass uses `onnxruntime` on CPU, tokenization uses the Rust `tokenizers`
library and pooling/normalization use `numpy`. One session is loaded lazily per
process and all CPU work runs on a dedicated single-worker executor, so a
Telegram question never blocks on an archive batch. The model profile (identity,
revision, ONNX variant, dimension, token limit and instruction prefixes) comes
from `CoreConfig` via `profile_from_core`; nothing about E5 is hard-coded in
retrieval.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

MANIFEST_FILE = "model_manifest.json"
TOKENIZER_FILE = "tokenizer.json"
CONFIG_FILE = "config.json"


class EmbeddingError(RuntimeError):
    """The local embedding model is missing, invalid or failed inference."""


@dataclass(frozen=True)
class EmbeddingProfile:
    model_id: str
    revision: str
    onnx_variant: str
    dimension: int
    max_tokens: int
    query_prefix: str = ""
    passage_prefix: str = ""
    pooling: str = "mean"
    normalize: bool = True
    chunker_version: str = "1"

    @property
    def fingerprint(self) -> str:
        return embedding_fingerprint(
            self.model_id, self.revision, self.onnx_variant, self.dimension,
            max_tokens=self.max_tokens, query_prefix=self.query_prefix,
            passage_prefix=self.passage_prefix, pooling=self.pooling,
            normalize=self.normalize, chunker_version=self.chunker_version)


def embedding_fingerprint(model_id: str, revision: str, variant: str,
                          dimension: int, *, max_tokens: int = 0,
                          query_prefix: str = "", passage_prefix: str = "",
                          pooling: str = "mean", normalize: bool = True,
                          chunker_version: str = "") -> str:
    """Stable profile identity stored with each generation (never secrets).

    The fingerprint covers every value that changes the vector space or the
    text that is embedded, not only the model name: prefixes, pooling,
    normalization, token limit and chunker version all force a reindex.
    """
    payload = json.dumps(
        [str(model_id), str(revision), str(variant), int(dimension),
         int(max_tokens), str(query_prefix), str(passage_prefix),
         str(pooling), bool(normalize), str(chunker_version)],
        separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def profile_from_core(core) -> EmbeddingProfile:
    return EmbeddingProfile(
        model_id=str(getattr(core, "rag_embedding_model", "")),
        revision=str(getattr(core, "rag_embedding_revision", "")),
        onnx_variant=str(getattr(core, "rag_embedding_onnx_variant", "")),
        dimension=int(getattr(core, "rag_embedding_dim", 0) or 0),
        max_tokens=int(getattr(core, "rag_embedding_max_tokens", 512) or 512),
        query_prefix=str(getattr(core, "rag_embedding_query_prefix", "") or ""),
        passage_prefix=str(getattr(core, "rag_embedding_passage_prefix", "") or ""),
        pooling=str(getattr(core, "rag_embedding_pooling", "mean") or "mean"),
        normalize=bool(getattr(core, "rag_embedding_normalize", True)),
        chunker_version=str(getattr(core, "rag_chunker_version", "1") or "1"),
    )


def apply_prefix(prefix: str, text: str) -> str:
    prefix = str(prefix or "")
    if not prefix:
        return str(text)
    if prefix.endswith((" ", "\t", "\n")):
        return prefix + str(text)
    return prefix + " " + str(text)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def build_manifest(model_dir: str, profile: EmbeddingProfile,
                   files: tuple = None) -> dict:
    """Describe the files on disk (sizes + sha256) for validation."""
    names = list(files or (profile.onnx_variant, TOKENIZER_FILE, CONFIG_FILE))
    entries = {}
    for name in names:
        path = os.path.join(model_dir, name)
        if not os.path.isfile(path):
            raise EmbeddingError(f"model file missing: {name}")
        entries[name] = {
            "size": os.path.getsize(path),
            "sha256": sha256_file(path),
        }
    return {
        "model_id": profile.model_id,
        "revision": profile.revision,
        "onnx_variant": profile.onnx_variant,
        "dimension": profile.dimension,
        "max_tokens": profile.max_tokens,
        "files": entries,
    }


def write_manifest(model_dir: str, profile: EmbeddingProfile) -> dict:
    manifest = build_manifest(model_dir, profile)
    path = os.path.join(model_dir, MANIFEST_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return manifest


def validate_model_dir(model_dir: str, profile: EmbeddingProfile) -> dict:
    """Refuse a partial or mismatched model; returns the validated manifest."""
    if not model_dir or not os.path.isdir(model_dir):
        raise EmbeddingError(f"model directory not found: {model_dir!r}")
    if not profile.model_id or not profile.onnx_variant:
        raise EmbeddingError("embedding profile has no model id / ONNX variant")
    if profile.dimension <= 0 or profile.max_tokens <= 0:
        raise EmbeddingError("embedding profile has invalid dimension/max tokens")
    manifest_path = os.path.join(model_dir, MANIFEST_FILE)
    if not os.path.isfile(manifest_path):
        raise EmbeddingError(
            f"model manifest missing: {MANIFEST_FILE} (run tools/rag_model.py)")
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        raise EmbeddingError(f"model manifest unreadable: {type(exc).__name__}") from exc
    for key, expected in (
            ("model_id", profile.model_id),
            ("revision", profile.revision),
            ("onnx_variant", profile.onnx_variant),
            ("dimension", profile.dimension),
            ("max_tokens", profile.max_tokens)):
        if str(manifest.get(key)) != str(expected):
            raise EmbeddingError(
                f"model manifest mismatch for {key}: configured {expected!r}, "
                f"manifest {manifest.get(key)!r}")
    files = manifest.get("files") or {}
    required = (profile.onnx_variant, TOKENIZER_FILE, CONFIG_FILE)
    for name in required:
        entry = files.get(name)
        if not entry:
            raise EmbeddingError(f"model manifest does not list {name}")
        path = os.path.join(model_dir, name)
        if not os.path.isfile(path):
            raise EmbeddingError(f"model file missing: {name}")
        if int(entry.get("size", -1)) != os.path.getsize(path):
            raise EmbeddingError(f"model file size mismatch: {name}")
        expected_sha = str(entry.get("sha256") or "")
        if not expected_sha or sha256_file(path) != expected_sha:
            raise EmbeddingError(f"model file checksum mismatch: {name}")
    config_path = os.path.join(model_dir, CONFIG_FILE)
    try:
        with open(config_path, encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError) as exc:
        raise EmbeddingError("model config.json unreadable") from exc
    hidden = config.get("hidden_size")
    if hidden is not None and int(hidden) != profile.dimension:
        raise EmbeddingError(
            f"model config hidden_size={hidden}, profile dimension="
            f"{profile.dimension}")
    max_pos = config.get("max_position_embeddings")
    if max_pos is not None and profile.max_tokens > int(max_pos):
        raise EmbeddingError(
            f"model config max_position_embeddings={max_pos} is below "
            f"profile max_tokens={profile.max_tokens}")
    return manifest


def pack_vector(vector) -> bytes:
    arr = np.asarray(vector, dtype=np.float32).reshape(-1)
    return arr.tobytes()


def unpack_vector(blob) -> np.ndarray:
    return np.frombuffer(bytes(blob), dtype=np.float32)


@dataclass
class EmbeddingBatch:
    vectors: list          # list[list[float]], normalized when configured
    tokens: int
    batches: int
    duration_sec: float
    dimension: int


class LocalEmbedder:
    """One lazily loaded ONNX session + dedicated single-worker executor."""

    def __init__(self, profile: EmbeddingProfile, model_dir: str, *,
                 threads: int = 1, batch_size: int = 16,
                 session_factory=None, tokenizer_factory=None,
                 validate_files: bool = True):
        self.profile = profile
        self.model_dir = model_dir
        self.threads = max(1, min(2, int(threads or 1)))
        self.batch_size = max(1, int(batch_size or 16))
        self._session_factory = session_factory
        self._tokenizer_factory = tokenizer_factory
        self._validate_files = bool(validate_files)
        self._session = None
        self._tokenizer = None
        self._load_lock = threading.Lock()
        self._executor = None
        self._async_lock = None
        self._closed = False
        self._manifest = None

    # ── loading ────────────────────────────────────────────────────────────
    def _load_sync(self):
        if self._session is not None and self._tokenizer is not None:
            return
        with self._load_lock:
            if self._session is not None and self._tokenizer is not None:
                return
            if self._validate_files:
                self._manifest = validate_model_dir(
                    self.model_dir, self.profile)
            tokenizer_path = os.path.join(self.model_dir, TOKENIZER_FILE)
            model_path = os.path.join(self.model_dir,
                                      self.profile.onnx_variant)
            if self._tokenizer_factory is not None:
                tokenizer = self._tokenizer_factory(tokenizer_path)
            else:
                try:
                    from tokenizers import Tokenizer
                except Exception as exc:
                    raise EmbeddingError(
                        "tokenizers is not installed") from exc
                if not os.path.isfile(tokenizer_path):
                    raise EmbeddingError("tokenizer.json missing")
                try:
                    tokenizer = Tokenizer.from_file(tokenizer_path)
                except Exception as exc:
                    raise EmbeddingError(
                        f"tokenizer load failed: {type(exc).__name__}") from exc
            if self._session_factory is not None:
                session = self._session_factory(model_path, self.threads)
            else:
                try:
                    import onnxruntime as ort
                except Exception as exc:
                    raise EmbeddingError(
                        "onnxruntime is not installed") from exc
                if not os.path.isfile(model_path):
                    raise EmbeddingError(
                        f"ONNX model missing: {self.profile.onnx_variant}")
                options = ort.SessionOptions()
                options.intra_op_num_threads = self.threads
                options.inter_op_num_threads = 1
                options.graph_optimization_level = (
                    ort.GraphOptimizationLevel.ORT_ENABLE_ALL)
                try:
                    session = ort.InferenceSession(
                        model_path, sess_options=options,
                        providers=["CPUExecutionProvider"])
                except Exception as exc:
                    raise EmbeddingError(
                        f"ONNX session failed: {type(exc).__name__}") from exc
            self._tokenizer = tokenizer
            self._session = session

    # ── tokenization / inference ───────────────────────────────────────────
    def prepare_text(self, kind: str, text: str) -> str:
        if kind == "query":
            return apply_prefix(self.profile.query_prefix, text)
        if kind == "passage":
            return apply_prefix(self.profile.passage_prefix, text)
        raise ValueError(f"unknown embedding kind: {kind!r}")

    def _encode_ids(self, text: str) -> list:
        self._load_sync()
        try:
            encoding = self._tokenizer.encode(
                str(text), add_special_tokens=True)
            return list(encoding.ids)
        except TypeError:
            encoding = self._tokenizer.encode(str(text))
            return list(encoding.ids)

    def count_tokens(self, text: str) -> int:
        """Model tokenizer count (with special tokens), not character length."""
        return len(self._encode_ids(text))

    def _session_input_names(self) -> set:
        try:
            return {item.name for item in self._session.get_inputs()}
        except Exception:
            return {"input_ids", "attention_mask", "token_type_ids"}

    def _pad_id(self) -> int:
        try:
            token = self._tokenizer.token_to_id("<pad>")
            if token is not None:
                return int(token)
        except Exception:
            pass
        return 0

    def _embed_batch_sync(self, texts: list):
        self._load_sync()
        max_tokens = int(self.profile.max_tokens)
        pad_id = self._pad_id()
        encoded = []
        for text in texts:
            ids = self._encode_ids(text)
            if len(ids) > max_tokens:
                raise EmbeddingError(
                    f"input has {len(ids)} tokens, model limit is {max_tokens}")
            encoded.append(ids)
        if not encoded:
            return [], 0
        width = max(1, max(len(ids) for ids in encoded))
        input_ids = np.full((len(encoded), width), pad_id, dtype=np.int64)
        attention = np.zeros((len(encoded), width), dtype=np.int64)
        for row, ids in enumerate(encoded):
            input_ids[row, :len(ids)] = ids
            attention[row, :len(ids)] = 1
        feed = {
            "input_ids": input_ids,
            "attention_mask": attention,
            "token_type_ids": np.zeros_like(input_ids),
        }
        names = self._session_input_names()
        feed = {key: value for key, value in feed.items() if key in names}
        try:
            outputs = self._session.run(None, feed)
        except Exception as exc:
            raise EmbeddingError(
                f"ONNX inference failed: {type(exc).__name__}") from exc
        if not outputs:
            raise EmbeddingError("ONNX session returned no outputs")
        hidden = np.asarray(outputs[0], dtype=np.float32)
        if hidden.ndim != 3 or hidden.shape[0] != len(texts):
            raise EmbeddingError(
                f"unexpected ONNX output shape: {tuple(hidden.shape)}")
        if hidden.shape[2] != int(self.profile.dimension):
            raise EmbeddingError(
                f"ONNX output dimension {hidden.shape[2]} != profile "
                f"{self.profile.dimension}")
        if self.profile.pooling == "cls":
            pooled = hidden[:, 0, :]
        else:
            mask = attention.astype(np.float32)[..., None]
            numerator = (hidden * mask).sum(axis=1)
            denominator = np.clip(mask.sum(axis=1), 1e-9, None)
            pooled = numerator / denominator
        if self.profile.normalize:
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            pooled = pooled / np.maximum(norms, 1e-12)
        if not np.all(np.isfinite(pooled)):
            raise EmbeddingError("ONNX output contains non-finite values")
        tokens = int(sum(len(ids) for ids in encoded))
        return pooled.astype(np.float32).tolist(), tokens

    def embed_sync(self, texts: list, *, kind: str) -> EmbeddingBatch:
        if self._closed:
            raise EmbeddingError("embedder is closed")
        prepared = [self.prepare_text(kind, text) for text in texts]
        if not prepared:
            return EmbeddingBatch([], 0, 0, 0.0, self.profile.dimension)
        if not self._validate_files:
            self._load_sync()
        start = time.monotonic()
        vectors = []
        total_tokens = 0
        batches = 0
        for offset in range(0, len(prepared), self.batch_size):
            batch = prepared[offset:offset + self.batch_size]
            part, tokens = self._embed_batch_sync(batch)
            if len(part) != len(batch):
                raise EmbeddingError(
                    f"vector count {len(part)} != batch size {len(batch)}")
            for vector in part:
                if len(vector) != int(self.profile.dimension):
                    raise EmbeddingError(
                        f"vector dimension {len(vector)} != profile "
                        f"{self.profile.dimension}")
            vectors.extend(part)
            total_tokens += tokens
            batches += 1
        return EmbeddingBatch(vectors, total_tokens, batches,
                              time.monotonic() - start,
                              self.profile.dimension)

    # ── async single-worker seam ───────────────────────────────────────────
    def _get_executor(self):
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="rag-embed")
        return self._executor

    async def _run_locked(self, fn):
        if self._closed:
            raise EmbeddingError("embedder is closed")
        if self._async_lock is None:
            self._async_lock = asyncio.Semaphore(1)
        loop = asyncio.get_running_loop()
        async with self._async_lock:
            if self._closed:
                raise EmbeddingError("embedder is closed")
            return await loop.run_in_executor(self._get_executor(), fn)

    async def embed(self, texts: list, *, kind: str) -> EmbeddingBatch:
        return await self._run_locked(
            functools.partial(self.embed_sync, list(texts), kind=kind))

    async def run_blocking(self, fn, *args, **kwargs):
        """Run CPU work (e.g. tokenizer-aware chunking) on the same worker.

        This keeps tokenization and lazy model loading off the Telegram event
        loop and serializes them with inference on the single-worker executor.
        """
        return await self._run_locked(functools.partial(fn, *args, **kwargs))

    async def embed_query(self, text: str) -> EmbeddingBatch:
        return await self.embed([text], kind="query")

    async def embed_passages(self, texts: list) -> EmbeddingBatch:
        return await self.embed(texts, kind="passage")

    async def warm_up(self) -> EmbeddingBatch:
        return await self.embed_query("warmup")

    def close(self) -> None:
        self._closed = True
        if self._executor is not None:
            # Do not null _session/_tokenizer here: an already running worker
            # may still be inside ONNX/tokenizer code when shutdown is forced.
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
