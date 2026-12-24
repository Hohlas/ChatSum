#!/usr/bin/env python3
"""Build a frozen RAG evaluation benchmark from a copy of the service DB.

The builder samples enabled indexed chats of one owner, asks a generator model
for questions over sampled evidence segments (direct / paraphrase) and for
unanswerable questions about invented, future or public facts, applies the
hygiene and absence checks from ``docs/plan.md`` and writes the dataset plus a
manifest.  Provider calls and the local embedder are injectable; the CLI wires
the normal provider seam from ``tools.rag_eval_common``.

No secret values are read or printed here.  Run only against a copy of the
production database: ``Database.connect()`` may update schema/triggers on the
opened file.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as _dt
import hashlib
import inspect
import json
import math
import os
import platform
import random
import re
import sqlite3
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import main  # noqa: E402
from core.embeddings import (EmbeddingError, LocalEmbedder,  # noqa: E402
                             profile_from_core)
from service import i18n  # noqa: E402
from service.config import Config  # noqa: E402
from service.db import Database  # noqa: E402
from service.rag_index import rag_state_needs_reindex  # noqa: E402
from tools.rag_eval_common import (  # noqa: E402
    candidate_models, call_provider, parse_json_object, sha256_file,
    sha256_json, write_private_json)

SCHEMA_VERSION = 1
MANIFEST_SCHEMA_VERSION = 1
DEFAULT_SEED = 20261224
DEFAULT_TARGET_ANSWERABLE = 140
DEFAULT_TARGET_UNANSWERABLE = 40
MAX_ATTEMPTS_PER_SEGMENT = 3
NEAR_DUPLICATE_THRESHOLD = 0.95
DEV_FRACTION = 0.20
SUPPORTED_LANGS = ("ru", "en")
SPLITS = ("dev", "test")
STRATA = ("direct", "paraphrase", "unanswerable")
ANSWERABLE_STRATA = ("direct", "paraphrase")
DEFAULT_MAX_QUESTION_CHARS = 500
GENERATION_SEED = DEFAULT_SEED

# Frozen built-in stopword list (Russian + English).  Its sorted hash is stored
# in every manifest; changing the list changes the hash and requires a rebuild.
STOPWORDS_RU = (
    "а", "без", "более", "больше", "будет", "будто", "бы", "был", "была",
    "были", "было", "быть", "в", "вам", "вас", "ведь", "весь", "вдруг", "во",
    "вот", "впрочем", "все", "всего", "всех", "всю", "вы", "где", "да", "даже",
    "два", "для", "до", "другой", "его", "ее", "ей", "ему", "если", "есть",
    "еще", "же", "за", "зачем", "здесь", "и", "из", "или", "им", "иногда",
    "их", "к", "кажется", "как", "какая", "какие", "каких", "какой", "каком",
    "какую", "когда", "конечно", "которая", "которые", "который", "куда",
    "ли", "лучше", "между", "меня", "мне", "много", "может", "можно", "мой",
    "моя", "мы", "на", "над", "надо", "наш", "не", "него", "нее", "ней",
    "нельзя", "нет", "ни", "нибудь", "никогда", "ним", "них", "ничего", "но",
    "ну", "о", "об", "один", "он", "она", "они", "опять", "от", "перед", "по",
    "под", "после", "потом", "потому", "почти", "при", "про", "раз", "разве",
    "с", "сам", "свой", "себе", "себя", "сейчас", "со", "совсем", "сколько",
    "так", "такая", "такие", "такое", "такой", "таком", "такого", "такую",
    "там", "тебя", "тем", "теперь", "то", "тогда", "того", "тоже", "только",
    "том", "тот", "три", "тут", "ты", "у", "уж", "уже", "хорошо", "хоть",
    "чей", "чья", "чьи", "чего", "чем", "через", "что", "чтоб", "чтобы",
    "чуть", "эта", "эти", "это", "этого", "этой", "этом", "этот", "эту", "я",
    "почему", "кто", "каков", "какова", "каково", "каковы", "ли", "бы",
)
STOPWORDS_EN = (
    "a", "about", "above", "after", "again", "against", "all", "am", "an",
    "and", "any", "are", "aren't", "as", "at", "be", "because", "been",
    "before", "being", "below", "between", "both", "but", "by", "can",
    "can't", "cannot", "could", "couldn't", "did", "didn't", "do", "does",
    "doesn't", "doing", "don't", "down", "during", "each", "few", "for",
    "from", "further", "had", "hadn't", "has", "hasn't", "have", "haven't",
    "having", "he", "he'd", "he'll", "he's", "her", "here", "here's", "hers",
    "herself", "him", "himself", "his", "how", "how's", "i", "i'd", "i'll",
    "i'm", "i've", "if", "in", "into", "is", "isn't", "it", "it's", "its",
    "itself", "let's", "me", "more", "most", "mustn't", "my", "myself", "no",
    "nor", "not", "of", "off", "on", "once", "only", "or", "other", "ought",
    "our", "ours", "ourselves", "out", "over", "own", "same", "shan't", "she",
    "she'd", "she'll", "she's", "should", "shouldn't", "so", "some", "such",
    "than", "that", "that's", "the", "their", "theirs", "them", "themselves",
    "then", "there", "there's", "these", "they", "they'd", "they'll",
    "they're", "they've", "this", "those", "through", "to", "too", "under",
    "until", "up", "very", "was", "wasn't", "we", "we'd", "we'll", "we're",
    "we've", "were", "weren't", "what", "what's", "when", "when's", "where",
    "where's", "which", "while", "who", "who's", "whom", "why", "why's",
    "with", "won't", "would", "wouldn't", "you", "you'd", "you'll", "you're",
    "you've", "your", "yours", "yourself", "yourselves",
    # contraction stems left after tokenizing on [^\W_]+
    "aren", "can", "couldn", "didn", "doesn", "don", "hadn", "hasn", "haven",
    "isn", "mustn", "shan", "shouldn", "wasn", "weren", "won", "wouldn",
)
STOPWORDS = frozenset(
    normalize_item for normalize_item in
    (item.casefold().replace("ё", "е")
     for item in (*STOPWORDS_RU, *STOPWORDS_EN))
    if normalize_item
)
NORMALIZATION_VERSION = 1
MIN_CONTENT_TOKEN_CHARS = 2


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


STOPWORDS_HASH = sha256_text(",".join(sorted(STOPWORDS)))
NORMALIZATION_HASH = sha256_json({
    "version": NORMALIZATION_VERSION,
    "operations": ["NFKC", "casefold", "ё->е"],
    "token_pattern": r"[^\W_]+",
    "min_content_token_chars": MIN_CONTENT_TOKEN_CHARS,
    "stopword_hash": STOPWORDS_HASH,
})


def stopword_hash() -> str:
    """Hash of the frozen built-in stopword list."""
    return STOPWORDS_HASH


def normalization_hash() -> str:
    """Hash of the normalization rules and frozen stopword list."""
    return NORMALIZATION_HASH


# ── pure normalization / tokenization / overlap helpers ─────────────────────

def normalize_text(text: str) -> str:
    """Unicode NFKC, casefold and Russian ё -> е."""
    value = unicodedata.normalize("NFKC", str(text or ""))
    return value.casefold().replace("ё", "е")


def tokenize(text: str) -> list:
    """Tokenize normalized text with the same term pattern as RAG retrieval."""
    return re.findall(r"[^\W_]+", normalize_text(text), flags=re.UNICODE)


def content_tokens(text: str) -> list:
    """Tokens of at least two characters after removing frozen stopwords."""
    return [token for token in tokenize(text)
            if len(token) >= MIN_CONTENT_TOKEN_CHARS
            and token not in STOPWORDS]


def _unique(values: Iterable[Any]) -> list:
    seen = set()
    result = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def content_ngrams(tokens_or_text, n: int = 4) -> list:
    tokens = (content_tokens(tokens_or_text)
              if isinstance(tokens_or_text, str) else list(tokens_or_text))
    n = int(n)
    if n <= 0 or len(tokens) < n:
        return []
    return [" ".join(tokens[index:index + n])
            for index in range(0, len(tokens) - n + 1)]


def content_fourgrams(tokens_or_text) -> list:
    return content_ngrams(tokens_or_text, 4)


def shared_content_unigrams(question: str, gold_text: str) -> list:
    return sorted(set(content_tokens(question)) & set(content_tokens(gold_text)))


def shared_content_fourgrams(question: str, gold_text: str) -> list:
    return sorted(set(content_fourgrams(question)) & set(content_fourgrams(gold_text)))


def content_overlap_stats(question: str, gold_text: str) -> dict:
    """Shared content unigrams/four-grams between a question and gold text."""
    unigrams = shared_content_unigrams(question, gold_text)
    fourgrams = shared_content_fourgrams(question, gold_text)
    return {
        "shared_content_unigrams": unigrams,
        "shared_content_unigrams_count": len(unigrams),
        "shared_content_fourgrams": fourgrams,
        "shared_content_fourgrams_count": len(fourgrams),
    }


# Common alias used in documentation/plan wording.
overlap_stats = content_overlap_stats


def paraphrase_accepted(question: str, gold_text: str) -> bool:
    """Paraphrase rule: <= 1 shared content unigram and 0 shared 4-grams."""
    stats = content_overlap_stats(question, gold_text)
    return (stats["shared_content_unigrams_count"] <= 1
            and stats["shared_content_fourgrams_count"] == 0)


is_paraphrase_acceptable = paraphrase_accepted


# ── near-duplicate cosine helpers ───────────────────────────────────────────

def cosine_similarity(vector_a, vector_b) -> float:
    """Cosine similarity of two numeric vectors; 0.0 for a zero vector."""
    a = [float(value) for value in vector_a]
    b = [float(value) for value in vector_b]
    if len(a) != len(b):
        raise ValueError("vector dimensions differ")
    if not a:
        return 0.0
    if not all(math.isfinite(value) for value in (*a, *b)):
        raise ValueError("vector contains non-finite values")
    dot = math.fsum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(math.fsum(x * x for x in a))
    norm_b = math.sqrt(math.fsum(y * y for y in b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return float(dot / (norm_a * norm_b))


def max_cosine_similarity(vector, accepted_vectors: Iterable) -> float:
    best = 0.0
    for other in accepted_vectors or ():
        score = cosine_similarity(vector, other)
        if score > best:
            best = score
    return best


def is_near_duplicate(vector, accepted_vectors: Iterable,
                      threshold: float = NEAR_DUPLICATE_THRESHOLD) -> bool:
    return max_cosine_similarity(vector, accepted_vectors) >= float(threshold)


def _extract_vector(result) -> list:
    """Normalize embedder output shapes into one float vector."""
    value = result
    if isinstance(value, dict):
        if "vectors" in value:
            value = value["vectors"]
        elif "vector" in value:
            value = value["vector"]
        elif "embedding" in value:
            value = value["embedding"]
    if hasattr(value, "vectors"):
        value = value.vectors
    if isinstance(value, (list, tuple)) and value and isinstance(
            value[0], (list, tuple)):
        value = value[0]
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (list, tuple)):
        raise ValueError("embedder returned an unsupported vector shape")
    vector = [float(item) for item in value]
    if not vector or not all(math.isfinite(item) for item in vector):
        raise ValueError("embedder returned an empty/non-finite vector")
    return vector


async def embed_text_vector(embedder, text: str) -> list:
    """Embed one question using the injected/local embedder (query kind)."""
    if embedder is None:
        raise ValueError("embedder is missing")
    if hasattr(embedder, "embed_query"):
        result = embedder.embed_query(str(text))
    elif hasattr(embedder, "embed"):
        try:
            result = embedder.embed([str(text)], kind="query")
        except TypeError:
            result = embedder.embed([str(text)])
    elif callable(embedder):
        result = embedder(str(text))
    else:
        raise ValueError("embedder has no callable embedding method")
    if inspect.isawaitable(result):
        result = await result
    return _extract_vector(result)


async def check_near_duplicate(embedder, question: str,
                               accepted_vectors: list, *,
                               threshold: float = NEAR_DUPLICATE_THRESHOLD,
                               vector=None) -> tuple:
    """Return ``(is_duplicate, max_similarity, vector)`` for one question."""
    if vector is None:
        vector = await embed_text_vector(embedder, question)
    best = max_cosine_similarity(vector, accepted_vectors)
    return (best >= float(threshold), best, vector)


# ── numbers, dates, quoted strings and two-token phrase extraction ──────────

_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_DMY_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[./](\d{1,2})[./](\d{4})(?!\d)")
_ANY_DATE_RE = re.compile(
    r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4})(?!\d)")
_NUMBER_RE = re.compile(
    r"(?<![\w])\d+(?:[ \t\u00a0\u202f_'\u2019,.]?\d+)*(?![\w])")
_QUOTED_RE = re.compile(
    r'"([^"]+)"|«([^»]+)»|“([^”]+)”|„([^“”]+)“|`([^`]+)`|‘([^’]+)’')


def normalize_date(value: Any) -> Optional[str]:
    """Parse ISO / dd.mm.yyyy / dd/mm/yyyy into canonical YYYY-MM-DD."""
    raw = str(value or "").strip()
    if not raw:
        return None
    match = _ISO_DATE_RE.fullmatch(raw)
    if match:
        year, month, day = (int(part) for part in match.groups())
    else:
        match = _DMY_DATE_RE.fullmatch(raw)
        if not match:
            return None
        day, month, year = (int(part) for part in match.groups())
    try:
        return _dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def extract_dates(text: str) -> list:
    normalized = normalize_text(text)
    dates = []
    for match in _ANY_DATE_RE.finditer(normalized):
        parsed = normalize_date(match.group(0))
        if parsed:
            dates.append(parsed)
    return _unique(dates)


def normalize_number(raw: Any) -> str:
    """Collapse spaces and separators in a number (6 700 -> 6700)."""
    normalized = normalize_text(raw)
    digits = re.sub(r"\D+", "", normalized)
    return digits


def extract_numbers(text: str) -> list:
    """Numbers in text after removing date spans and collapsing separators."""
    normalized = normalize_text(text)
    without_dates = _ANY_DATE_RE.sub(" ", normalized)
    numbers = []
    for match in _NUMBER_RE.finditer(without_dates):
        value = normalize_number(match.group(0))
        if value:
            numbers.append(value)
    return _unique(numbers)


def extract_quoted_strings(text: str) -> list:
    """Normalized quoted strings from double/guillemet/typographic quotes."""
    normalized = normalize_text(text)
    result = []
    for match in _QUOTED_RE.finditer(normalized):
        raw = next((group for group in match.groups() if group is not None), "")
        value = normalize_text(raw).strip()
        if value:
            result.append(value)
    return _unique(result)


def extract_two_token_content_phrases(text: str) -> list:
    """Consecutive two-token content phrases of the normalized question."""
    tokens = content_tokens(text)
    if len(tokens) < 2:
        return []
    return _unique(" ".join(tokens[index:index + 2])
                   for index in range(len(tokens) - 1))


# Convenience aliases matching plan wording.
extract_two_token_phrases = extract_two_token_content_phrases
normalize_numbers = extract_numbers
normalize_dates = extract_dates


def build_fts_and_query(tokens_or_question) -> str:
    """FTS5 AND query built only from quoted content tokens."""
    if isinstance(tokens_or_question, str):
        tokens = content_tokens(tokens_or_question)
    else:
        tokens = []
        for item in tokens_or_question or ():
            token = normalize_text(item).strip()
            if (len(token) >= MIN_CONTENT_TOKEN_CHARS
                    and token not in STOPWORDS
                    and not re.search(r"[^\w]", token, flags=re.UNICODE)):
                tokens.append(token)
    quoted = []
    for token in _unique(tokens):
        quoted.append('"' + token.replace('"', '""') + '"')
    return " AND ".join(quoted)


def extract_absence_features(question: str) -> dict:
    """All normalized features used to prove an unanswerable question absent."""
    terms = _unique(content_tokens(question))
    return {
        "normalized_terms": terms,
        "normalized_numbers": extract_numbers(question),
        "normalized_dates": extract_dates(question),
        "quoted_strings": extract_quoted_strings(question),
        "two_token_phrases": extract_two_token_content_phrases(question),
        "fts_query": build_fts_and_query(terms),
    }


# ── manifest hash helpers ───────────────────────────────────────────────────

def dataset_hash(dataset: dict) -> str:
    return sha256_json(dataset)


def manifest_hash(manifest: dict) -> str:
    """Hash of a manifest excluding its own ``manifest_hash`` field."""
    body = {key: value for key, value in dict(manifest or {}).items()
            if key != "manifest_hash"}
    return sha256_json(body)


def seal_manifest(manifest: dict) -> dict:
    sealed = dict(manifest or {})
    sealed["manifest_hash"] = manifest_hash(sealed)
    return sealed


def verify_manifest_hash(manifest: dict) -> bool:
    expected = str((manifest or {}).get("manifest_hash") or "")
    return bool(expected) and expected == manifest_hash(manifest)


# ── fixed generator prompt ──────────────────────────────────────────────────

GENERATION_PROMPT = (
    "You create questions for an offline retrieval evaluation benchmark over "
    "one owner's Telegram archive. Return ONLY one JSON object with keys "
    '"question" (a non-empty string) and "lang" ("ru" or "en"). '
    "Use temperature 0 and do not explain your answer. "
    "For stratum=direct: write a natural question fully answerable from the "
    "evidence segment. "
    "For stratum=paraphrase: write a natural question answerable from the "
    "evidence segment WITHOUT copying its wording: use at most one content "
    "word (non-stopword) from the evidence and no copied four-word phrase. "
    "For stratum=unanswerable: invent a question about an invented, future or "
    "public fact that is NOT in the archive; do not quote archive text and "
    "avoid numbers, dates and distinctive two-word phrases that could occur "
    "in the archive. "
    "Never reveal or reproduce unrelated personal data."
)
GENERATION_PROMPT_HASH = sha256_text(GENERATION_PROMPT)


def prompt_hash() -> str:
    return GENERATION_PROMPT_HASH


def build_generation_messages(stratum: str, *, segment_text: str = "",
                              seed: int = DEFAULT_SEED,
                              lang_hint: str = "") -> list:
    """Fixed prompt + per-stratum user message; prompt hash covers system."""
    lines = [f"stratum: {stratum}", f"seed: {int(seed)}"]
    if lang_hint:
        lines.append(f"preferred_lang: {lang_hint}")
    if stratum in ANSWERABLE_STRATA:
        lines.append("evidence_segment:")
        lines.append(str(segment_text or ""))
    else:
        lines.append("evidence_segment: <none>")
    lines.append('Return JSON: {"question": "...", "lang": "ru|en"}')
    return [
        {"role": "system", "content": GENERATION_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


# ── dataset structure validation ────────────────────────────────────────────

def validate_dataset_schema(dataset: Any) -> list:
    """Pure schema checks from docs/plan.md; returns a list of error strings."""
    errors = []
    if not isinstance(dataset, dict):
        return ["dataset must be a JSON object"]
    if dataset.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version must be 1")
    items = dataset.get("items")
    if not isinstance(items, list):
        errors.append("items must be a list")
        return errors
    required = {
        "id", "split", "stratum", "answerable", "question",
        "gold_message_ids", "gold_text", "chat_ids", "lang",
        "date_from", "date_to",
    }
    seen_ids = set()
    seen_questions = set()
    for index, item in enumerate(items):
        where = f"items[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        missing = sorted(required - set(item))
        if missing:
            errors.append(f"{where} missing fields: {', '.join(missing)}")
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            errors.append(f"{where}.id must be a non-empty string")
        elif item_id in seen_ids:
            errors.append(f"{where}.id duplicate: {item_id}")
        else:
            seen_ids.add(item_id)
        split = item.get("split")
        if split not in SPLITS:
            errors.append(f"{where}.split invalid: {split!r}")
        stratum = item.get("stratum")
        if stratum not in STRATA:
            errors.append(f"{where}.stratum invalid: {stratum!r}")
        answerable = item.get("answerable")
        if not isinstance(answerable, bool):
            errors.append(f"{where}.answerable must be boolean")
        elif stratum in STRATA and answerable != (stratum != "unanswerable"):
            errors.append(f"{where}.answerable does not match stratum")
        question = item.get("question")
        if not isinstance(question, str) or not question.strip():
            errors.append(f"{where}.question must be non-empty")
        else:
            key = " ".join(normalize_text(question).split())
            if key in seen_questions:
                errors.append(f"{where}.question duplicate normalized question")
            seen_questions.add(key)
        lang = item.get("lang")
        if lang not in SUPPORTED_LANGS:
            errors.append(f"{where}.lang must be ru or en")
        elif not str(i18n.text(lang, "rag.refusal") or "").strip():
            errors.append(f"{where}.lang has no localized refusal text")
        chat_ids = item.get("chat_ids")
        if (not isinstance(chat_ids, list) or not chat_ids
                or any(not isinstance(cid, int) or isinstance(cid, bool)
                       for cid in chat_ids)):
            errors.append(f"{where}.chat_ids must be a non-empty int list")
        gold_ids = item.get("gold_message_ids")
        if (not isinstance(gold_ids, list)
                or any(not isinstance(mid, int) or isinstance(mid, bool)
                       for mid in gold_ids)):
            errors.append(f"{where}.gold_message_ids must be an int list")
        gold_text = item.get("gold_text")
        if not isinstance(gold_text, str):
            errors.append(f"{where}.gold_text must be a string")
        if stratum == "unanswerable":
            if gold_ids:
                errors.append(f"{where} unanswerable must have empty gold ids")
            if gold_text:
                errors.append(f"{where} unanswerable must have empty gold text")
        elif stratum in ANSWERABLE_STRATA:
            if not gold_ids:
                errors.append(f"{where} answerable needs gold_message_ids")
            if not str(gold_text or "").strip():
                errors.append(f"{where} answerable needs gold_text")
        date_from = item.get("date_from")
        date_to = item.get("date_to")
        parsed_from = parsed_to = None
        for label, value in (("date_from", date_from), ("date_to", date_to)):
            if value is None:
                continue
            if not isinstance(value, str) or not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}", value):
                errors.append(f"{where}.{label} must be null or YYYY-MM-DD")
            else:
                parsed = normalize_date(value)
                if parsed is None:
                    errors.append(f"{where}.{label} is not a valid date")
                elif label == "date_from":
                    parsed_from = parsed
                else:
                    parsed_to = parsed
        if parsed_from and parsed_to and parsed_from > parsed_to:
            errors.append(f"{where} date_from > date_to")
    return errors


def validate_dataset(dataset: Any) -> list:
    return validate_dataset_schema(dataset)


# ── split assignment ────────────────────────────────────────────────────────

def assign_splits(items: list, seed: int = DEFAULT_SEED) -> dict:
    """Deterministically assign 20/80 dev/test per stratum, balanced by chat.

    Mutates each item's ``split``.  Returns per-stratum and per-chat counts.
    """
    by_stratum = {}
    for item in items:
        by_stratum.setdefault(item.get("stratum"), []).append(item)
    for stratum, group in sorted(by_stratum.items()):
        total = len(group)
        if not total:
            continue
        dev_total = int(math.floor(total * DEV_FRACTION + 0.5))
        dev_total = max(0, min(total, dev_total))
        by_chat = {}
        for item in group:
            chat_key = (int(item["chat_ids"][0])
                        if item.get("chat_ids") else 0)
            by_chat.setdefault(chat_key, []).append(item)
        quotas = {}
        remainders = []
        for chat_key, chat_items in sorted(by_chat.items()):
            exact = (len(chat_items) * dev_total / total) if total else 0.0
            base = int(math.floor(exact))
            quotas[chat_key] = base
            remainders.append((exact - base, chat_key))
        remaining = dev_total - sum(quotas.values())
        remainders.sort(key=lambda pair: (-pair[0], pair[1]))
        for _fraction, chat_key in remainders[:max(0, remaining)]:
            quotas[chat_key] = quotas.get(chat_key, 0) + 1
        for chat_key, chat_items in sorted(by_chat.items()):
            ordered = sorted(chat_items, key=lambda item: str(item.get("id")))
            indices = list(range(len(ordered)))
            rng = random.Random(f"{int(seed)}:{stratum}:{chat_key}")
            rng.shuffle(indices)
            dev_indices = set(indices[:quotas.get(chat_key, 0)])
            for index, item in enumerate(ordered):
                item["split"] = "dev" if index in dev_indices else "test"
    return split_counts(items)


def split_counts(items: list) -> dict:
    counts = {
        "total": len(items),
        "split_counts": {split: 0 for split in SPLITS},
        "per_stratum_counts": {
            split: {stratum: 0 for stratum in STRATA} for split in SPLITS},
        "stratum_counts": {stratum: 0 for stratum in STRATA},
        "per_chat_split_counts": {},
    }
    for item in items:
        split = item.get("split")
        stratum = item.get("stratum")
        if split in counts["split_counts"]:
            counts["split_counts"][split] += 1
            if stratum in STRATA:
                counts["per_stratum_counts"][split][stratum] += 1
        if stratum in STRATA:
            counts["stratum_counts"][stratum] += 1
        chat_key = str(int(item["chat_ids"][0])) if item.get("chat_ids") else "0"
        entry = counts["per_chat_split_counts"].setdefault(
            chat_key, {split: 0 for split in SPLITS})
        if split in SPLITS:
            entry[split] += 1
    return counts


# ── git / versions ──────────────────────────────────────────────────────────

def git_info() -> dict:
    try:
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True,
            stderr=subprocess.DEVNULL, timeout=10).strip()
        dirty = bool(subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=str(REPO_ROOT), text=True,
            stderr=subprocess.DEVNULL, timeout=10).strip())
        return {"revision": revision, "dirty": dirty}
    except Exception:
        return {"revision": "", "dirty": None}


def tool_versions() -> dict:
    return {
        "python": platform.python_version(),
        "sqlite3": sqlite3.sqlite_version,
        "rag_eval_build_schema": SCHEMA_VERSION,
        "manifest_schema": MANIFEST_SCHEMA_VERSION,
        "normalization": NORMALIZATION_VERSION,
    }


# ── provider call adaptation ────────────────────────────────────────────────

def _call_style(provider_call) -> str:
    try:
        signature = inspect.signature(provider_call)
    except (TypeError, ValueError):
        return "full"
    params = list(signature.parameters.values())
    names = {param.name for param in params}
    positional = [param for param in params
                  if param.kind in (param.POSITIONAL_ONLY,
                                    param.POSITIONAL_OR_KEYWORD)]
    if "prompt" in names and not ({"core", "provider", "model", "messages"} & names):
        return "prompt"
    if (len(positional) == 1
            and not ({"core", "provider", "model", "messages"} & names)
            and not any(param.kind == param.VAR_POSITIONAL for param in params)):
        return "prompt"
    return "full"


async def _invoke_provider_call(provider_call, core, provider: str,
                                model: str, messages: list,
                                reasoning_effort: Optional[str] = None) -> dict:
    """Call an injected provider seam in full or generic-prompt style."""
    if provider_call is None:
        raise ValueError("provider call is missing")
    style = _call_style(provider_call)
    if style == "prompt":
        prompt = "\n\n".join(str(message.get("content") or "")
                             for message in messages)
        result = provider_call(prompt)
    else:
        kwargs = {}
        try:
            signature = inspect.signature(provider_call)
            params = signature.parameters
            accepts_effort = (
                "reasoning_effort" in params
                or any(param.kind == param.VAR_KEYWORD
                       for param in params.values()))
        except (TypeError, ValueError):
            accepts_effort = True
        if accepts_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        result = provider_call(core, provider, model, messages, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, str):
        return {"text": result, "usage": {}, "provider": provider,
                "model": model}
    if isinstance(result, dict):
        if any(key in result for key in ("text", "answer", "content")):
            text = (result.get("text") if result.get("text") is not None
                    else result.get("answer")
                    if result.get("answer") is not None
                    else result.get("content"))
            return {
                "text": str(text or ""),
                "usage": result.get("usage") or {},
                "provider": str(result.get("provider") or provider),
                "model": str(result.get("model") or model),
                "reasoning_effort": result.get("reasoning_effort"),
            }
        if "question" in result:
            return {"text": json.dumps(result, ensure_ascii=False),
                    "usage": result.get("usage") or {},
                    "provider": provider, "model": model}
    text = getattr(result, "text", None)
    if text is not None:
        return {"text": str(text), "usage": getattr(result, "usage", {}) or {},
                "provider": provider, "model": model}
    raise ValueError("provider returned an unsupported response")


def resolve_generator_model(generator_provider: Optional[str] = None,
                            generator_model: Optional[str] = None,
                            reasoning_effort: Optional[str] = None,
                            core=None, provider_call=None,
                            provider_call_injected: bool = False) -> tuple:
    """Resolve (provider, model, effort) from explicit args, spec or config."""
    provider = str(generator_provider or "").strip().lower()
    model = str(generator_model or "").strip()
    effort = reasoning_effort
    if not provider and model:
        raw = model
        if "@" in raw:
            raw, suffix = raw.rsplit("@", 1)
            if effort is None:
                effort = suffix.strip().lower() or None
        if "/" in raw:
            provider, model = raw.split("/", 1)
            provider = provider.strip().lower()
            model = model.strip()
        else:
            raise ValueError("generator model must be provider/model")
    elif provider and not model:
        raise ValueError("generator model is empty")
    if effort is not None:
        effort = str(effort).strip().lower() or None
    if not provider or not model:
        candidates = candidate_models(core) if core is not None else []
        if candidates:
            chosen = candidates[0]
            provider = str(chosen.get("provider") or "").strip().lower()
            model = str(chosen.get("model") or "").strip()
            if effort is None:
                effort = chosen.get("reasoning_effort")
        elif provider_call_injected:
            provider, model = "injected", "injected"
        else:
            raise RuntimeError("generator_model_missing")
    if not provider or not model:
        raise ValueError("invalid generator model")
    return provider, model, effort


# ── DB helpers ──────────────────────────────────────────────────────────────

class BuildBlocked(RuntimeError):
    """A precondition for building the benchmark is missing/unusable."""


def _state_is_stale(state, profile) -> bool:
    """Staleness check; legacy/minimal rows with no profile fields are kept."""
    if state is None or state["active_generation"] is None:
        return True
    if profile is None:
        return False
    has_profile_fields = bool(
        str(state["embedding_model"] or "").strip()
        or str(state["embedding_fingerprint"] or "").strip()
        or str(state["chunker_version"] or "").strip())
    if not has_profile_fields:
        return False
    return rag_state_needs_reindex(state, profile)


async def _load_segments(db, owner_id: int, profile) -> list:
    states = await db.list_rag_states(owner_id)
    segments = []
    for state in states or ():
        if not state["enabled"] or state["active_generation"] is None:
            continue
        if _state_is_stale(state, profile):
            continue
        chat_id = int(state["chat_id"])
        generation = int(state["active_generation"])
        cur = await db._db.execute(
            "SELECT id, chat_id, generation, message_ids, text, sent_from, "
            "sent_to FROM rag_chunks WHERE owner_id = ? AND chat_id = ? "
            "AND generation = ? ORDER BY id",
            (int(owner_id), chat_id, generation))
        chunks = list(await cur.fetchall())
        for chunk in chunks:
            try:
                raw_ids = json.loads(chunk["message_ids"] or "[]")
                message_ids = [int(value) for value in raw_ids]
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not message_ids:
                continue
            rows = await db.rag_messages_for_chunk(
                owner_id, chat_id, message_ids)
            by_id = {int(row["message_id"]): row for row in rows or ()}
            ordered_ids = [mid for mid in message_ids if mid in by_id]
            if not ordered_ids:
                continue
            gold_text = "\n".join(
                str(by_id[mid]["text"] or "")
                for mid in sorted(ordered_ids))
            if not gold_text.strip():
                continue
            segments.append({
                "chunk_id": int(chunk["id"]),
                "chat_id": chat_id,
                "message_ids": sorted(ordered_ids),
                "gold_text": gold_text,
                "sent_from": chunk["sent_from"],
                "sent_to": chunk["sent_to"],
            })
    segments.sort(key=lambda seg: (seg["chat_id"], seg["chunk_id"]))
    return segments


def _ordered_segments(segments: list, stratum: str, seed: int) -> list:
    """Shuffle within each chat, then interleave chats round-robin."""
    by_chat = {}
    for segment in segments:
        by_chat.setdefault(int(segment["chat_id"]), []).append(segment)
    queues = {}
    for chat_id, chat_segments in sorted(by_chat.items()):
        ordered = sorted(chat_segments,
                         key=lambda seg: (seg["chat_id"], seg["chunk_id"]))
        random.Random(f"{int(seed)}:{stratum}:{chat_id}").shuffle(ordered)
        queues[chat_id] = ordered
    result = []
    while any(queues.values()):
        for chat_id in sorted(queues):
            if queues[chat_id]:
                result.append(queues[chat_id].pop(0))
    return result


async def _load_owner_messages(db, owner_id: int) -> list:
    cur = await db._db.execute(
        "SELECT message_id, chat_id, text FROM rag_messages "
        "WHERE owner_id = ? ORDER BY chat_id, message_id", (int(owner_id),))
    rows = list(await cur.fetchall())
    entries = []
    for row in rows:
        raw_text = str(row["text"] or "")
        normalized = normalize_text(raw_text)
        entries.append({
            "message_id": int(row["message_id"]),
            "chat_id": int(row["chat_id"]),
            "text": normalized,
            "tokens_text": " ".join(tokenize(raw_text)),
            "numbers": set(extract_numbers(raw_text)),
            "dates": set(extract_dates(raw_text)),
        })
    return entries


def check_absence_against_messages(features: dict,
                                   message_entries: list) -> dict:
    """Pure match counts of question features against normalized messages."""
    numbers = set(features.get("normalized_numbers") or ())
    dates = set(features.get("normalized_dates") or ())
    quoted = list(features.get("quoted_strings") or ())
    phrases = list(features.get("two_token_phrases") or ())
    counts = {
        "numbers_messages": 0,
        "dates_messages": 0,
        "quoted_messages": 0,
        "two_token_phrase_messages": 0,
    }
    for entry in message_entries or ():
        if numbers and numbers & entry["numbers"]:
            counts["numbers_messages"] += 1
        if dates and dates & entry["dates"]:
            counts["dates_messages"] += 1
        if quoted and any(
                needle in entry["text"] or needle in entry["tokens_text"]
                for needle in quoted):
            counts["quoted_messages"] += 1
        if phrases and any(
                needle in entry["text"] or needle in entry["tokens_text"]
                for needle in phrases):
            counts["two_token_phrase_messages"] += 1
    return counts


async def _fts_match_count(db, owner_id: int, query: str) -> int:
    if not query:
        return 0
    if not await db.rag_fts_available():
        raise BuildBlocked("fts5_unavailable")
    sql = (
        "SELECT COUNT(*) FROM rag_chunks_fts "
        "JOIN rag_chunks c ON c.id = rag_chunks_fts.rowid "
        "JOIN rag_chat_state s ON s.owner_id = c.owner_id "
        "  AND s.chat_id = c.chat_id "
        "  AND s.active_generation = c.generation "
        "WHERE c.owner_id = ? AND rag_chunks_fts MATCH ?")
    cur = await db._db.execute(sql, (int(owner_id), str(query)))
    row = await cur.fetchone()
    return int(row[0] or 0) if row else 0


async def check_unanswerable_absence(db, owner_id: int, question: str, *,
                                     message_entries: Optional[list] = None,
                                     owner_id_for_messages: Optional[int] = None) -> dict:
    """Run all plan absence checks for one candidate unanswerable question."""
    features = extract_absence_features(question)
    entries = message_entries
    if entries is None:
        entries = await _load_owner_messages(db, owner_id_for_messages or owner_id)
    message_counts = check_absence_against_messages(features, entries)
    fts_query = features.get("fts_query") or ""
    if not fts_query:
        fts_count = 0
        fts_error = "no_content_tokens"
    else:
        fts_error = ""
        fts_count = await _fts_match_count(db, owner_id, fts_query)
    match_counts = dict(message_counts)
    match_counts["fts_chunks"] = int(fts_count)
    if fts_error:
        match_counts["error"] = fts_error
    total = sum(int(match_counts.get(key) or 0) for key in (
        "numbers_messages", "dates_messages", "quoted_messages",
        "two_token_phrase_messages", "fts_chunks"))
    return {
        **features,
        "match_counts": match_counts,
        "matches_total": total,
        "absent": bool(not fts_error and total == 0),
    }


# ── dataset builder ─────────────────────────────────────────────────────────

def _default_manifest_path(out_path: str) -> str:
    return str(out_path) + ".manifest.json"


def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(str(path)))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)


def _write_private_json(path: str, value) -> None:
    _ensure_parent(path)
    write_private_json(str(path), value)


def _profile_dict(profile) -> dict:
    if profile is None:
        return {}
    return {
        "model_id": str(getattr(profile, "model_id", "") or ""),
        "revision": str(getattr(profile, "revision", "") or ""),
        "onnx_variant": str(getattr(profile, "onnx_variant", "") or ""),
        "dimension": int(getattr(profile, "dimension", 0) or 0),
        "max_tokens": int(getattr(profile, "max_tokens", 0) or 0),
        "query_prefix": str(getattr(profile, "query_prefix", "") or ""),
        "passage_prefix": str(getattr(profile, "passage_prefix", "") or ""),
        "pooling": str(getattr(profile, "pooling", "") or ""),
        "normalize": bool(getattr(profile, "normalize", True)),
        "chunker_version": str(getattr(profile, "chunker_version", "") or ""),
        "fingerprint": str(getattr(profile, "fingerprint", "") or ""),
    }


def _next_item_number(items: list) -> int:
    highest = 0
    for item in items:
        match = re.fullmatch(r"q-(\d+)", str(item.get("id") or ""))
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _extract_question_and_lang(response: dict) -> tuple:
    text = str((response or {}).get("text") or "")
    obj = parse_json_object(text)
    question = obj.get("question")
    if question is None:
        question = obj.get("query") or obj.get("text")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("missing question")
    question = " ".join(question.strip().split())
    lang = obj.get("lang")
    if lang is None:
        lang = obj.get("language")
    if lang is None or str(lang).strip() == "":
        lang = ("ru" if re.search(r"[А-Яа-яЁё]", question) else "en")
    lang = str(lang).strip().lower()
    if lang not in SUPPORTED_LANGS:
        raise ValueError("invalid lang")
    return question, lang


def _aggregate_usage(total: dict, usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        try:
            value = int(usage.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value:
            total[key] = int(total.get(key) or 0) + value


async def build_dataset(
    db_path: Optional[str] = None,
    out_path: Optional[str] = None,
    owner_id: Optional[int] = None,
    *,
    owner: Optional[int] = None,
    out: Optional[str] = None,
    seed: int = DEFAULT_SEED,
    target_answerable: int = DEFAULT_TARGET_ANSWERABLE,
    target_unanswerable: int = DEFAULT_TARGET_UNANSWERABLE,
    generator_provider: Optional[str] = None,
    generator_model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    model_dir: Optional[str] = None,
    dataset_path: Optional[str] = None,
    manifest_path: Optional[str] = None,
    provider_call: Optional[Callable] = None,
    core=None,
    cfg=None,
    config=None,
    embedder=None,
    profile=None,
    db: Optional[Database] = None,
    max_attempts: int = MAX_ATTEMPTS_PER_SEGMENT,
    near_duplicate_threshold: float = NEAR_DUPLICATE_THRESHOLD,
    allow_production_db: bool = True,
) -> tuple:
    """Build (or resume) a frozen benchmark dataset and its manifest.

    Returns ``(dataset, manifest)``.  Provider calls are injectable through
    ``provider_call``; the default is ``tools.rag_eval_common.call_provider``.
    The dataset JSON is checkpointed after every accepted item.
    """
    owner = int(owner if owner is not None else owner_id)
    if owner is None:
        raise ValueError("owner is required")
    out_path = str(out if out is not None else out_path or "")
    if not out_path:
        raise ValueError("out_path is required")
    cfg = cfg if cfg is not None else config
    max_attempts = max(1, int(max_attempts or MAX_ATTEMPTS_PER_SEGMENT))
    target_answerable = max(0, int(target_answerable))
    target_unanswerable = max(0, int(target_unanswerable))
    direct_target = (target_answerable + 1) // 2
    paraphrase_target = target_answerable // 2
    manifest_path = str(manifest_path or _default_manifest_path(out_path))
    provider_call_injected = (
        provider_call is not None and provider_call is not call_provider)
    if provider_call is None:
        provider_call = call_provider
    if core is None and not provider_call_injected:
        core = main.new_core()
    if profile is None:
        embedder_profile = getattr(embedder, "profile", None) if embedder is not None else None
        if embedder_profile is not None:
            profile = embedder_profile
        elif core is not None:
            profile = profile_from_core(core)

    started_at = _dt.datetime.now(_dt.timezone.utc).replace(
        microsecond=0).isoformat()
    items = []
    overlap_meta = {}
    absence_checks = []
    accepted_norm = set()
    accepted_vectors = []
    generation_stats = {
        "attempts": 0,
        "accepted": 0,
        "rejected": {},
        "per_stratum": {stratum: {
            "segments": 0, "attempts": 0, "accepted": 0, "exhausted": 0,
        } for stratum in STRATA},
        "usage": {},
        "response_models": [],
    }
    messages_scanned = 0
    status_state = "in_progress"
    blocked_reason = ""
    gen_provider = str(generator_provider or "").strip().lower()
    gen_model = str(generator_model or "").strip()
    gen_effort = reasoning_effort
    owned_db = None
    owned_embedder = None
    db_obj = db
    commit_message = None

    def _safe_error_type(exc: BaseException) -> str:
        return type(exc).__name__

    def _build_manifest() -> dict:
        counts = split_counts(items)
        overlap_by_item = {}
        for item in items:
            if item.get("answerable"):
                overlap_by_item[item["id"]] = content_overlap_stats(
                    item["question"], item["gold_text"])
            else:
                overlap_by_item[item["id"]] = {
                    "shared_content_unigrams": [],
                    "shared_content_unigrams_count": 0,
                    "shared_content_fourgrams": [],
                    "shared_content_fourgrams_count": 0,
                }
        overlap_by_stratum = {}
        for stratum in STRATA:
            group = [item for item in items if item.get("stratum") == stratum]
            stats_list = [overlap_by_item[item["id"]] for item in group]
            uni_counts = [s["shared_content_unigrams_count"] for s in stats_list]
            four_counts = [s["shared_content_fourgrams_count"] for s in stats_list]
            overlap_by_stratum[stratum] = {
                "count": len(group),
                "mean_shared_content_unigrams": (
                    sum(uni_counts) / len(uni_counts) if uni_counts else 0.0),
                "max_shared_content_unigrams": (
                    max(uni_counts) if uni_counts else 0),
                "mean_shared_content_fourgrams": (
                    sum(four_counts) / len(four_counts) if four_counts else 0.0),
                "max_shared_content_fourgrams": (
                    max(four_counts) if four_counts else 0),
            }
        absence_summary = {
            "checks": len(absence_checks),
            "accepted": sum(1 for check in absence_checks
                            if check.get("accepted")),
            "rejected": sum(1 for check in absence_checks
                            if not check.get("accepted")),
            "fts_matches": sum(int((check.get("match_counts") or {}).get(
                "fts_chunks") or 0) for check in absence_checks),
            "message_matches": sum(int(check.get("matches_total") or 0)
                                   - int((check.get("match_counts") or {}).get(
                                       "fts_chunks") or 0)
                                   for check in absence_checks),
        }
        emb = _profile_dict(profile)
        git = git_info()
        answerable_count = sum(1 for item in items if item.get("answerable"))
        shortfall = {
            "direct": max(0, direct_target - counts["stratum_counts"]["direct"]),
            "paraphrase": max(0, paraphrase_target
                              - counts["stratum_counts"]["paraphrase"]),
            "unanswerable": max(0, target_unanswerable
                                - counts["stratum_counts"]["unanswerable"]),
        }
        manifest = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
            "dataset_schema_version": SCHEMA_VERSION,
            "created_at": started_at,
            "updated_at": _dt.datetime.now(_dt.timezone.utc).replace(
                microsecond=0).isoformat(),
            "status": status_state,
            "blocked_reason": blocked_reason,
            "owner": owner,
            "seed": int(seed),
            "dataset_hash": dataset_hash({"schema_version": SCHEMA_VERSION,
                                          "items": items}),
            "targets": {
                "answerable": target_answerable,
                "direct": direct_target,
                "paraphrase": paraphrase_target,
                "unanswerable": target_unanswerable,
            },
            "counts": {
                "total": len(items),
                "answerable": answerable_count,
                "unanswerable": len(items) - answerable_count,
                "shortfall": shortfall,
            },
            "split_counts": counts["split_counts"],
            "per_stratum_counts": counts["per_stratum_counts"],
            "stratum_counts": counts["stratum_counts"],
            "per_chat_split_counts": counts["per_chat_split_counts"],
            "chat_split_counts": counts["per_chat_split_counts"],
            "normalization": {
                "version": NORMALIZATION_VERSION,
                "stopword_hash": STOPWORDS_HASH,
                "normalization_hash": NORMALIZATION_HASH,
                "stopword_count": len(STOPWORDS),
                "min_content_token_chars": MIN_CONTENT_TOKEN_CHARS,
            },
            "stopword_hash": STOPWORDS_HASH,
            "normalization_hash": NORMALIZATION_HASH,
            "generator": {
                "provider": gen_provider,
                "model": gen_model,
                "reasoning_effort": gen_effort,
                "model_spec": (
                    f"{gen_provider}/{gen_model}" if gen_provider and gen_model
                    else ""),
                "prompt_hash": GENERATION_PROMPT_HASH,
                "temperature": 0.0,
                "seed": int(seed),
                "response_models": sorted(set(
                    str(value) for value in generation_stats["response_models"])),
            },
            "generator_provider": gen_provider,
            "generator_model": gen_model,
            "generator_reasoning_effort": gen_effort,
            "prompt_hash": GENERATION_PROMPT_HASH,
            "generator_prompt_hash": GENERATION_PROMPT_HASH,
            "embedding": {
                **emb,
                "model": emb.get("model_id", ""),
                "model_id": emb.get("model_id", ""),
                "revision": emb.get("revision", ""),
                "fingerprint": emb.get("fingerprint", ""),
            },
            "embedding_model": emb.get("model_id", ""),
            "embedding_revision": emb.get("revision", ""),
            "embedding_fingerprint": emb.get("fingerprint", ""),
            "embedding_dimension": emb.get("dimension", 0),
            "near_duplicate_threshold": float(near_duplicate_threshold),
            "overlap": overlap_by_item,
            "overlap_stats": overlap_by_stratum,
            "ambiguity": {
                "rejected_reasons": dict(generation_stats["rejected"]),
                "paraphrase_rejections": int(generation_stats["rejected"].get(
                    "paraphrase_overlap", 0)),
            },
            "absence_checks": absence_checks,
            "absence_stats": absence_summary,
            "messages_scanned": int(messages_scanned),
            "generation_stats": {
                **generation_stats,
                "usage": dict(generation_stats["usage"]),
                "max_attempts_per_segment": max_attempts,
            },
            "attempts": int(generation_stats["attempts"]),
            "rejected": dict(generation_stats["rejected"]),
            "code": {
                "git_revision": git["revision"],
                "git_dirty": git["dirty"],
            },
            "git_revision": git["revision"],
            "git_dirty": git["dirty"],
            "tool_versions": tool_versions(),
        }
        return seal_manifest(manifest)

    def _write_checkpoint() -> tuple:
        assign_splits(items, seed=seed)
        dataset = {"schema_version": SCHEMA_VERSION, "items": items}
        manifest = _build_manifest()
        _write_private_json(out_path, dataset)
        _write_private_json(manifest_path, manifest)
        return dataset, manifest

    def _record_rejection(reason: str) -> None:
        rejected = generation_stats["rejected"]
        rejected[reason] = int(rejected.get(reason, 0)) + 1

    try:
        if db_obj is None:
            if not db_path or not os.path.isfile(str(db_path)):
                raise BuildBlocked("database_copy_not_found")
            owned_db = Database(str(db_path))
            db_obj = await owned_db.connect()
        if not await db_obj.rag_fts_available():
            raise BuildBlocked("fts5_unavailable")
        # Existing dataset resume.
        if dataset_path and os.path.isfile(str(dataset_path)):
            try:
                with open(str(dataset_path), encoding="utf-8") as handle:
                    existing = json.load(handle)
            except (OSError, ValueError) as exc:
                raise BuildBlocked(
                    f"existing_dataset_unreadable:{_safe_error_type(exc)}") from exc
            errors = validate_dataset_schema(existing)
            if errors:
                raise BuildBlocked(
                    "existing_dataset_invalid:" + "; ".join(errors[:3]))
            items = [dict(item) for item in existing.get("items") or ()]
            for item in items:
                accepted_norm.add(" ".join(
                    normalize_text(item["question"]).split()))
                if item.get("answerable"):
                    overlap_meta[item["id"]] = content_overlap_stats(
                        item["question"], item["gold_text"])
            # Preserve prior absence metadata if the sidecar manifest exists.
            sidecar = str(dataset_path) + ".manifest.json"
            if not os.path.isfile(sidecar):
                candidate_sidecar = str(
                    Path(dataset_path).with_name(
                        Path(dataset_path).stem + ".manifest.json"))
                if os.path.isfile(candidate_sidecar):
                    sidecar = candidate_sidecar
            if os.path.isfile(sidecar):
                try:
                    with open(sidecar, encoding="utf-8") as handle:
                        old_manifest = json.load(handle)
                    absence_checks = list(
                        old_manifest.get("absence_checks") or ())
                except (OSError, ValueError):
                    absence_checks = []
        # Resolve generator spec (needed in the manifest even for an empty run).
        try:
            gen_provider, gen_model, gen_effort = resolve_generator_model(
                gen_provider, gen_model, gen_effort, core=core,
                provider_call=provider_call,
                provider_call_injected=provider_call_injected)
        except RuntimeError as exc:
            if str(exc) == "generator_model_missing":
                raise BuildBlocked("generator_model_missing") from exc
            raise
        except ValueError as exc:
            raise BuildBlocked(f"generator_model_invalid:{exc}") from exc
        # Embedder and warmup validation (missing/unusable is BLOCKED).
        if embedder is None:
            if profile is None:
                raise BuildBlocked("embedding_profile_missing")
            resolved_model_dir = model_dir
            if not resolved_model_dir:
                resolved_model_dir = getattr(
                    cfg, "rag_model_dir", "models/multilingual-e5-small")
            threads = int(getattr(cfg, "rag_threads", 1) or 1)
            batch_size = int(getattr(cfg, "rag_batch_size", 16) or 16)
            owned_embedder = LocalEmbedder(
                profile, str(resolved_model_dir), threads=threads,
                batch_size=batch_size)
            embedder = owned_embedder
        if owned_embedder is not None:
            try:
                await embed_text_vector(embedder, "warmup")
            except Exception as exc:
                raise BuildBlocked(
                    f"embedder_unavailable:{_safe_error_type(exc)}") from exc
        if profile is None:
            profile = getattr(embedder, "profile", None)
        # Load existing accepted vectors for near-duplicate checks.
        for item in items:
            try:
                vector = await embed_text_vector(embedder, item["question"])
            except Exception as exc:
                raise BuildBlocked(
                    f"embedder_unusable:{_safe_error_type(exc)}") from exc
            accepted_vectors.append(vector)
        states = await db_obj.list_rag_states(owner)
        enabled_chat_ids = []
        for state in states or ():
            if not state["enabled"] or state["active_generation"] is None:
                continue
            if _state_is_stale(state, profile):
                continue
            enabled_chat_ids.append(int(state["chat_id"]))
        if not enabled_chat_ids:
            raise BuildBlocked("no_enabled_indexed_chats")
        enabled_chat_ids = sorted(set(enabled_chat_ids))
        segments = await _load_segments(db_obj, owner, profile)
        # Prepare owner message index once (only selected owner).
        message_entries = []
        if target_unanswerable > 0 or any(
                not item.get("answerable") for item in items):
            message_entries = await _load_owner_messages(db_obj, owner)
            messages_scanned = len(message_entries)

        max_question_chars = int(
            getattr(cfg, "rag_max_query_chars", DEFAULT_MAX_QUESTION_CHARS)
            or DEFAULT_MAX_QUESTION_CHARS)

        async def _generate_once(stratum: str, segment_text: str) -> dict:
            messages = build_generation_messages(
                stratum, segment_text=segment_text, seed=seed)
            generation_stats["attempts"] += 1
            generation_stats["per_stratum"][stratum]["attempts"] += 1
            response = await _invoke_provider_call(
                provider_call, core, gen_provider, gen_model, messages,
                reasoning_effort=gen_effort)
            _aggregate_usage(generation_stats["usage"],
                             response.get("usage") or {})
            response_model = str(response.get("model") or "")
            if response_model:
                generation_stats["response_models"].append(response_model)
            return response

        async def _validate_candidate(stratum: str, question: str,
                                      lang: str, segment: Optional[dict],
                                      chat_ids: list) -> tuple:
            if not question.strip():
                return None, "empty_question"
            if len(question) > max_question_chars:
                return None, "question_too_long"
            if lang not in SUPPORTED_LANGS:
                return None, "invalid_lang"
            norm_key = " ".join(normalize_text(question).split())
            if norm_key in accepted_norm:
                return None, "duplicate_question"
            if stratum == "paraphrase" and segment is not None:
                if not paraphrase_accepted(question, segment["gold_text"]):
                    return None, "paraphrase_overlap"
            if stratum == "unanswerable":
                absence = await check_unanswerable_absence(
                    db_obj, owner, question,
                    message_entries=message_entries)
                check_record = {
                    "item_id": None,
                    "accepted": False,
                    **{key: absence.get(key) for key in (
                        "normalized_terms", "normalized_numbers",
                        "normalized_dates", "quoted_strings",
                        "two_token_phrases", "fts_query", "match_counts",
                        "matches_total")},
                }
                if not absence.get("absent"):
                    check_record["accepted"] = False
                    absence_checks.append(check_record)
                    reason = ("no_content_tokens"
                              if (absence.get("match_counts") or {}).get(
                                  "error") == "no_content_tokens"
                              else "absence_failed")
                    return None, reason
            else:
                check_record = None
            try:
                is_dup, similarity, vector = await check_near_duplicate(
                    embedder, question, accepted_vectors,
                    threshold=near_duplicate_threshold)
            except Exception as exc:
                raise BuildBlocked(
                    f"embedder_unusable:{_safe_error_type(exc)}") from exc
            if is_dup:
                return None, "near_duplicate"
            return {
                "question": question,
                "lang": lang,
                "vector": vector,
                "similarity": similarity,
                "absence_check": check_record,
            }, ""

        async def _accept_candidate(stratum: str, validated: dict,
                                    segment: Optional[dict],
                                    chat_ids: list) -> dict:
            item_id = f"q-{_next_item_number(items):04d}"
            if stratum == "unanswerable":
                item = {
                    "id": item_id,
                    "split": "test",
                    "stratum": "unanswerable",
                    "answerable": False,
                    "question": validated["question"],
                    "gold_message_ids": [],
                    "gold_text": "",
                    "chat_ids": [int(cid) for cid in chat_ids],
                    "lang": validated["lang"],
                    "date_from": None,
                    "date_to": None,
                }
                check_record = validated.get("absence_check")
                if check_record is not None:
                    check_record["item_id"] = item_id
                    check_record["accepted"] = True
                    absence_checks.append(check_record)
            else:
                item = {
                    "id": item_id,
                    "split": "test",
                    "stratum": stratum,
                    "answerable": True,
                    "question": validated["question"],
                    "gold_message_ids": [int(mid) for mid in
                                         segment["message_ids"]],
                    "gold_text": str(segment["gold_text"]),
                    "chat_ids": [int(cid) for cid in chat_ids],
                    "lang": validated["lang"],
                    "date_from": None,
                    "date_to": None,
                }
            items.append(item)
            accepted_norm.add(" ".join(
                normalize_text(item["question"]).split()))
            accepted_vectors.append(validated["vector"])
            overlap_meta[item_id] = content_overlap_stats(
                item["question"], item["gold_text"])
            generation_stats["accepted"] += 1
            generation_stats["per_stratum"][stratum]["accepted"] += 1
            return item

        async def _generate_answerable(stratum: str, target: int) -> None:
            existing_count = sum(
                1 for item in items if item.get("stratum") == stratum)
            remaining = max(0, int(target) - existing_count)
            if remaining <= 0:
                return
            ordered = _ordered_segments(segments, stratum, seed)
            generation_stats["per_stratum"][stratum]["segments"] = len(ordered)
            for segment in ordered:
                if remaining <= 0:
                    break
                accepted = False
                for _attempt in range(max_attempts):
                    if remaining <= 0:
                        break
                    try:
                        response = await _generate_once(
                            stratum, segment["gold_text"])
                    except Exception:
                        generation_stats.setdefault("provider_errors", 0)
                        generation_stats["provider_errors"] += 1
                        raise
                    try:
                        question, lang = _extract_question_and_lang(response)
                    except (ValueError, json.JSONDecodeError) as exc:
                        _record_rejection(
                            f"invalid_output:{_safe_error_type(exc)}")
                        continue
                    validated, reason = await _validate_candidate(
                        stratum, question, lang, segment,
                        [segment["chat_id"]])
                    if validated is None:
                        _record_rejection(reason)
                        continue
                    await _accept_candidate(
                        stratum, validated, segment, [segment["chat_id"]])
                    remaining -= 1
                    accepted = True
                    _write_checkpoint()
                    break
                if not accepted:
                    generation_stats["per_stratum"][stratum]["exhausted"] += 1

        async def _generate_unanswerable(target: int) -> None:
            existing_count = sum(
                1 for item in items if item.get("stratum") == "unanswerable")
            remaining = max(0, int(target) - existing_count)
            if remaining <= 0:
                return
            generation_stats["per_stratum"]["unanswerable"]["segments"] = remaining
            for slot in range(remaining):
                if remaining <= 0:
                    break
                chat_id = enabled_chat_ids[slot % len(enabled_chat_ids)]
                accepted = False
                for _attempt in range(max_attempts):
                    if remaining <= 0:
                        break
                    try:
                        response = await _generate_once("unanswerable", "")
                    except Exception:
                        generation_stats.setdefault("provider_errors", 0)
                        generation_stats["provider_errors"] += 1
                        raise
                    try:
                        question, lang = _extract_question_and_lang(response)
                    except (ValueError, json.JSONDecodeError) as exc:
                        _record_rejection(
                            f"invalid_output:{_safe_error_type(exc)}")
                        continue
                    validated, reason = await _validate_candidate(
                        "unanswerable", question, lang, None, [chat_id])
                    if validated is None:
                        _record_rejection(reason)
                        continue
                    await _accept_candidate(
                        "unanswerable", validated, None, [chat_id])
                    remaining -= 1
                    accepted = True
                    _write_checkpoint()
                    break
                if not accepted:
                    generation_stats["per_stratum"]["unanswerable"][
                        "exhausted"] += 1

        await _generate_answerable("direct", direct_target)
        await _generate_answerable("paraphrase", paraphrase_target)
        await _generate_unanswerable(target_unanswerable)

        if len(items) == 0:
            status_state = "blocked"
            blocked_reason = "no_usable_items"
        else:
            counts = split_counts(items)
            if (counts["stratum_counts"]["direct"] < direct_target
                    or counts["stratum_counts"]["paraphrase"] < paraphrase_target
                    or counts["stratum_counts"]["unanswerable"] < target_unanswerable):
                status_state = "incomplete"
            else:
                status_state = "ok"
        dataset, manifest = _write_checkpoint()
        return dataset, manifest
    except BuildBlocked as exc:
        status_state = "blocked"
        blocked_reason = str(exc) or _safe_error_type(exc)
        try:
            _write_checkpoint()
        except Exception:
            pass
        raise
    except Exception as exc:
        status_state = "blocked" if not items else "interrupted"
        blocked_reason = f"error:{_safe_error_type(exc)}"
        try:
            _write_checkpoint()
        except Exception:
            pass
        raise
    finally:
        if owned_embedder is not None:
            try:
                owned_embedder.close()
            except Exception:
                pass
        if owned_db is not None:
            try:
                await owned_db.close()
            except Exception:
                pass


# ── CLI ─────────────────────────────────────────────────────────────────────

def _is_production_db_path(path: str) -> bool:
    try:
        configured = Config.from_env().db_path
        prod = Path(configured)
        if not prod.is_absolute():
            prod = REPO_ROOT / prod
        return os.path.samefile(str(path), str(prod))
    except Exception:
        return False


def main_entry(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="copy of bot_service.db")
    parser.add_argument("--out", required=True, help="dataset JSON path")
    parser.add_argument("--owner", type=int, required=True)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--target-answerable", type=int,
                        default=DEFAULT_TARGET_ANSWERABLE)
    parser.add_argument("--target-unanswerable", type=int,
                        default=DEFAULT_TARGET_UNANSWERABLE)
    parser.add_argument("--generator-model", default="",
                        help="provider/model[@effort]")
    parser.add_argument("--model-dir", default=None)
    parser.add_argument("--dataset", default=None,
                        help="existing dataset JSON to resume")
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--max-attempts", type=int,
                        default=MAX_ATTEMPTS_PER_SEGMENT)
    args = parser.parse_args(argv)
    try:
        if _is_production_db_path(args.db):
            raise BuildBlocked(
                "refusing configured production database path; pass a copy")
        cfg = Config.from_env()
        core = main.new_core()
        profile = profile_from_core(core)
        model_dir = args.model_dir or cfg.rag_model_dir
        dataset, manifest = asyncio.run(build_dataset(
            db_path=args.db,
            out_path=args.out,
            owner=args.owner,
            seed=args.seed,
            target_answerable=args.target_answerable,
            target_unanswerable=args.target_unanswerable,
            generator_model=args.generator_model,
            model_dir=model_dir,
            dataset_path=args.dataset,
            manifest_path=args.manifest,
            provider_call=call_provider,
            core=core,
            cfg=cfg,
            profile=profile,
            max_attempts=args.max_attempts,
        ))
        status = manifest.get("status")
        print(
            f"status={status} items={len(dataset['items'])} "
            f"dev={manifest['split_counts'].get('dev', 0)} "
            f"test={manifest['split_counts'].get('test', 0)} "
            f"dataset={args.out} manifest={manifest.get('manifest_hash', '')}")
        if status == "ok":
            return 0
        if status == "incomplete":
            return 3
        return 4
    except BuildBlocked as exc:
        print(f"blocked: {exc}", file=sys.stderr)
        return 4
    except Exception as exc:                  # noqa: BLE001
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main_entry())
