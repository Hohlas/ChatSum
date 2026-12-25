"""Question answering over the owner's indexed RAG archive.

Hybrid retrieval (FTS5 BM25 + exact local ONNX vector cosine, fused by RRF with
overlap dedupe and chat diversification), context expansion from stored
messages, grounded answer generation through the existing role-model/provider
path, deterministic citation validation and HTML rendering with links built in
code from stored ids. Every read carries the authenticated owner id.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field

import main
from core.embeddings import profile_from_core
from core.rag.answer import (CITATION_RE, build_request_messages, build_sources,
                             source_url, validate_answer)
from core.rag.retrieval import (build_fts_query, cap_context_messages,
                                dedupe_overlapping, diversify_by_chat,
                                rank_vector_ids, reciprocal_rank_fusion)
from service import engine, i18n, quota, rag_billing
from service.htmlsafe import escape_html
from service.log import ev
from service.rag_index import rag_state_needs_reindex

# When the chat provider omits usage counters, estimate from characters. Three
# characters per token is deliberately conservative for mixed Russian/English
# text; the log line says the numbers were estimated (fast-and-cheap fallback).
CHARS_PER_TOKEN_ESTIMATE = 3.0


@dataclass
class AskOutcome:
    ok: bool
    status: str                     # answered | refused | refused_uncited |
                                    # no_evidence | no_quota | blocked | error
    answer: str = ""
    sources: list = field(default_factory=list)
    diagnostics: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    model: str = ""
    provider: str = ""
    coverage: dict = field(default_factory=dict)
    error: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "status": self.status, "answer": self.answer,
            "sources": self.sources, "diagnostics": self.diagnostics,
            "usage": self.usage, "model": self.model,
            "provider": self.provider, "coverage": self.coverage,
            "error": self.error,
        }


def usage_from_response(response, prompt_chars: int,
                        completion_chars: int) -> dict:
    """Provider token usage, or a documented character estimate if omitted."""
    numbers = getattr(response, "usage", None)
    prompt = completion = total = 0
    if numbers is not None:
        for name, setter in (("prompt_tokens", "p"), ("completion_tokens", "c"),
                             ("total_tokens", "t")):
            try:
                value = int(getattr(numbers, name, 0) or 0)
            except (TypeError, ValueError):
                value = 0
            if setter == "p":
                prompt = value
            elif setter == "c":
                completion = value
            else:
                total = value
    if prompt == 0 and completion == 0 and total == 0:
        prompt = max(1, int(math.ceil(max(0, prompt_chars)
                                     / CHARS_PER_TOKEN_ESTIMATE)))
        completion = max(1, int(math.ceil(max(0, completion_chars)
                                         / CHARS_PER_TOKEN_ESTIMATE)))
        total = prompt + completion
        return {"prompt_tokens": prompt, "completion_tokens": completion,
                "total_tokens": total, "estimated": True}
    if total <= 0:
        total = prompt + completion
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": total, "estimated": False}


async def generate_grounded_answer(core, cfg, db, owner_id: int, role: str,
                                   messages: list, max_tokens: int):
    """Call the existing role model/provider path; record runs=0 usage."""
    provider, model, effort, _chunk, _switched = (
        main.resolve_model_with_reserve(core, role))
    main.select_api_key_for_new_summary(core, provider)
    model_cfg = main.get_model_generation_config(core, model, provider)
    request_params = {
        "model": model,
        "messages": messages,
        "temperature": main.provider_temperature(core, provider),
        "max_completion_tokens": min(
            int(max_tokens or cfg.rag_max_answer_tokens),
            int(model_cfg.get("output_max_tokens")
                or cfg.rag_max_answer_tokens)),
    }
    if effort:
        request_params["reasoning_effort"] = effort
    response = await main.execute_gemini_request(
        core, request_params, provider=provider)
    text = main._first_choice_text(response) or ""
    prompt_chars = sum(len(str(item.get("content") or ""))
                       for item in messages)
    usage = usage_from_response(response, prompt_chars, len(str(text)))
    if usage["estimated"]:
        ev(f"rag answer usage estimated owner={owner_id} "
           f"prompt_tokens={usage['prompt_tokens']} "
           f"completion_tokens={usage['completion_tokens']}")
    try:
        await db.add_token_usage(
            owner_id, quota.day_key(),
            int(usage["prompt_tokens"]), int(usage["completion_tokens"]),
            int(usage["total_tokens"]), runs=0)
    except Exception as exc:                  # noqa: BLE001
        ev(f"rag answer accounting failed owner={owner_id}: "
           f"{type(exc).__name__}")
    ev(f"rag answer model={model} provider={provider} "
       f"prompt_tokens={usage['prompt_tokens']} "
       f"completion_tokens={usage['completion_tokens']}")
    return str(text), usage, model, provider


async def _default_answer_call(core, cfg, db, owner_id, role, messages,
                               max_tokens, lang):
    return await generate_grounded_answer(
        core, cfg, db, owner_id, role, messages, max_tokens)


async def ask_archive(core, cfg, db, embedder, owner_id: int, question: str,
                      *, chat_ids=None, date_from=None, date_to=None,
                      lang: str = "en", role: str = None,
                      answer_call=None, retrieval_mode: str = "hybrid",
                      answer: bool = True, profile=None,
                      quota_check=None, charge_call=None,
                      conversation=None, search_query=None) -> AskOutcome:
    """Retrieve evidence and answer one question.

    Billing callbacks are optional: retrieval-only/tool callers leave them
    ``None`` and keep the old behavior. ``conversation``/``search_query`` are
    optional bounded dialog-memory inputs (see Task 6B)."""
    start = time.monotonic()
    owner = int(owner_id)
    text_question = str(question or "").strip()
    refusal = i18n.text(lang, "rag.refusal")
    diagnostics = {"mode": retrieval_mode}

    def _timings(retrieval_done: bool = False):
        now = round(time.monotonic() - start, 3)
        if retrieval_done or "retrieval_elapsed_sec" not in diagnostics:
            diagnostics["retrieval_elapsed_sec"] = now
        diagnostics["elapsed_sec"] = now
        return diagnostics

    if not text_question:
        return AskOutcome(False, "error", answer=refusal,
                          diagnostics=_timings(), error="empty_question")
    if len(text_question) > int(cfg.rag_max_query_chars):
        return AskOutcome(False, "error", answer=refusal,
                          diagnostics=_timings(), error="question_too_long")
    if role is None:
        role = engine.model_role(cfg, owner)
    profile = profile or profile_from_core(core)

    states = await db.rag_state_rows(owner)
    selected_filter = ([int(item) for item in chat_ids]
                       if chat_ids is not None else None)
    scope_states = []
    for state in states or ():
        chat = int(state["chat_id"])
        if not state["enabled"] or state["active_generation"] is None:
            continue
        if selected_filter is not None and chat not in selected_filter:
            continue
        scope_states.append(state)
    if not scope_states:
        diagnostics["reason"] = "no_indexed_chats"
        return AskOutcome(True, "no_evidence", answer=refusal,
                          diagnostics=_timings(), coverage={})
    scope_chat_ids = [int(state["chat_id"]) for state in scope_states]

    # ── lexical branch ─────────────────────────────────────────────────────
    retrieval_question = str(search_query or text_question).strip()
    if not retrieval_question:
        retrieval_question = text_question
    lexical_rows = []
    fts_expr = build_fts_query(retrieval_question)
    if retrieval_mode == "vector":
        fts_expr = ""
    if fts_expr:
        if await db.rag_fts_available():
            lexical_rows = await db.rag_lexical_candidates(
                owner, fts_expr, chat_ids=scope_chat_ids,
                date_from=date_from, date_to=date_to,
                limit=cfg.rag_lexical_top)
        else:
            diagnostics["lexical_unavailable"] = True
    elif retrieval_mode != "vector":
        diagnostics["empty_query_terms"] = True

    # ── vector branch (only where model/fingerprint/chunker match) ─────────
    vector_ids_ranked = []
    vector_ids = [int(state["chat_id"]) for state in scope_states
                  if not rag_state_needs_reindex(state, profile)]
    stale_ids = [int(state["chat_id"]) for state in scope_states
                 if rag_state_needs_reindex(state, profile)]
    if stale_ids:
        diagnostics["vector_skipped_stale_chats"] = stale_ids
    if retrieval_mode == "lexical":
        diagnostics["vector_skipped_mode"] = True
    elif embedder is None:
        diagnostics["embeddings_unavailable"] = True
    elif vector_ids:
        try:
            batch = await embedder.embed_query(retrieval_question)
            query_vector = batch.vectors[0]
            candidates = await db.rag_vector_scoring_rows(
                owner, chat_ids=vector_ids, date_from=date_from,
                date_to=date_to, embedding_model=profile.model_id,
                embedding_fingerprint=profile.fingerprint,
                chunker_version=profile.chunker_version)
            vector_ranked = rank_vector_ids(
                candidates, query_vector, cfg.rag_vector_top)
            vector_ids_ranked = [chunk_id for chunk_id, _score in vector_ranked]
            diagnostics["vector_candidates"] = len(candidates)
        except Exception as exc:              # noqa: BLE001
            diagnostics["embeddings_error"] = type(exc).__name__
    else:
        diagnostics["vector_no_matching_generation"] = True

    lexical_ids = [int(row["id"]) for row in lexical_rows]
    rows_by_id = {}
    for row in lexical_rows:
        rows_by_id[int(row["id"])] = row
    # Full rows for every top vector candidate are needed before dedupe
    # (message_ids) and context expansion (first/last_message_id/chat_id).
    if vector_ids_ranked:
        missing = [chunk_id for chunk_id in vector_ids_ranked
                   if chunk_id not in rows_by_id]
        if missing:
            rows_by_id.update(await db.rag_chunks_by_ids(owner, missing))
    diagnostics["lexical_candidates"] = len(lexical_ids)
    diagnostics["vector_candidates_kept"] = len(vector_ids_ranked)

    # ── fusion, dedupe, diversity ──────────────────────────────────────────
    fused = reciprocal_rank_fusion([lexical_ids, vector_ids_ranked])
    fused_ids = [chunk_id for chunk_id, _score in fused
                 if chunk_id in rows_by_id]
    fused_ids = dedupe_overlapping(fused_ids, rows_by_id)
    selected_ids = diversify_by_chat(
        fused_ids, rows_by_id, cfg.rag_final_chunks)
    diagnostics["selected_chunks"] = len(selected_ids)
    diagnostics["selected_chunk_ids"] = [int(chunk_id)
                                         for chunk_id in selected_ids]
    if not selected_ids:
        diagnostics["reason"] = "no_candidates"
        return AskOutcome(True, "no_evidence", answer=refusal,
                          diagnostics=_timings(), coverage={})

    # ── context expansion ──────────────────────────────────────────────────
    context_rows = []
    for chunk_id in selected_ids:
        chunk = rows_by_id[chunk_id]
        rows = await db.rag_context_messages(
            owner, int(chunk["chat_id"]),
            int(chunk["first_message_id"]), int(chunk["last_message_id"]),
            cfg.rag_context_window)
        context_rows.extend(rows)
    seen = set()
    deduped = []
    for row in context_rows:
        key = (int(row["chat_id"]), int(row["message_id"]))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    capped = cap_context_messages(deduped, cfg.rag_max_context_chars)
    chat_ids_used = sorted({int(row["chat_id"]) for row in capped})
    labels = await db.rag_chat_labels(owner, chat_ids_used)
    sources = build_sources(capped, labels)
    coverage = _coverage_for_states(scope_states)
    if not sources:
        diagnostics["reason"] = "no_context_messages"
        return AskOutcome(True, "no_evidence", answer=refusal,
                          diagnostics=_timings(), coverage=coverage)
    diagnostics["sources"] = len(sources)
    if not answer:
        return AskOutcome(True, "evidence", answer="", sources=sources,
                          diagnostics=_timings(retrieval_done=True),
                          coverage=coverage)

    # One billing count for the pre-check, the charge, diagnostics and footer.
    billed_messages = rag_billing.billable_messages(sources)
    # ── pre-answer quota check ─────────────────────────────────────────────
    if quota_check is not None:
        decision = await quota_check(owner, billed_messages)
        if not getattr(decision, "allowed", False):
            reason = getattr(decision, "reason", "") or "no_quota"
            diagnostics.update({
                "reason": reason,
                "required_messages": int(getattr(decision, "required", 0) or 0),
                "remaining_messages": getattr(decision, "remaining", None),
            })
            return AskOutcome(True, reason, answer="", sources=[],
                              diagnostics=_timings(retrieval_done=True),
                              coverage=coverage)

    # ── grounded answer ────────────────────────────────────────────────────
    request_messages = build_request_messages(
        text_question, sources, lang=lang, refusal_text=refusal,
        conversation=conversation)
    diagnostics["retrieval_elapsed_sec"] = round(time.monotonic() - start, 3)
    call = answer_call
    if call is None:
        async def call(msgs, max_tokens):
            return await _default_answer_call(
                core, cfg, db, owner, role, msgs, max_tokens, lang)
    try:
        result = await call(request_messages, cfg.rag_max_answer_tokens)
    except Exception as exc:                  # noqa: BLE001
        diagnostics["answer_error"] = type(exc).__name__
        ev(f"rag answer failed owner={owner}: {type(exc).__name__}")
        return AskOutcome(False, "error", answer=refusal,
                          sources=sources, diagnostics=_timings(),
                          coverage=coverage, error=type(exc).__name__)
    if isinstance(result, dict):
        raw_answer = str(result.get("text") or result.get("answer") or "")
        usage = result.get("usage") or {}
        model = str(result.get("model") or "")
        provider = str(result.get("provider") or "")
    else:
        raw_answer, usage, model, provider = result
    check = validate_answer(raw_answer, len(sources), refusal)
    if check.rejected:
        status = "refused_uncited"
        answer = refusal
        diagnostics["citation_rejected"] = True
        diagnostics["removed_markers"] = check.removed_markers
    elif check.refused:
        status = "refused"
        answer = check.text
    else:
        status = "answered"
        answer = check.text
    diagnostics["valid_citations"] = check.valid_citations
    diagnostics["removed_markers"] = check.removed_markers
    diagnostics = _timings()
    outcome = AskOutcome(True, status, answer=answer, sources=sources,
                         diagnostics=diagnostics, usage=usage, model=model,
                         provider=provider, coverage=coverage)
    if status == "answered" and charge_call is not None:
        try:
            charged = bool(await charge_call(owner, outcome))
        except Exception as exc:              # noqa: BLE001
            ev(f"rag billing callback failed owner={owner}: "
               f"{type(exc).__name__}")
            charged = False
        if charged:
            diagnostics["billed_messages"] = billed_messages
        else:
            diagnostics["billing_failed"] = True
    ev(f"rag ask owner={owner} status={status} chunks={len(selected_ids)} "
       f"sources={len(sources)} model={model} provider={provider} "
       f"elapsed_s={diagnostics['elapsed_sec']:.2f}")
    return outcome


def _coverage_for_states(states: list) -> dict:
    starts = [str(s["coverage_from"]) for s in states
              if s["coverage_from"]]
    ends = [str(s["coverage_to"]) for s in states if s["coverage_to"]]
    count = sum(int(s["message_count"] or 0) for s in states)
    return {
        "sent_from": min(starts) if starts else "",
        "sent_to": max(ends) if ends else "",
        "messages": count,
    }


def coverage_text(outcome: AskOutcome, lang: str) -> str:
    coverage = outcome.coverage or {}
    if not coverage.get("sent_from") or not coverage.get("sent_to"):
        return i18n.text(lang, "rag.coverage_empty")
    return i18n.text(
        lang, "rag.coverage",
        sent_from=str(coverage["sent_from"])[:10],
        sent_to=str(coverage["sent_to"])[:10],
        count=int(coverage.get("messages") or 0))


def _attr_escape(value) -> str:
    return escape_html(value).replace('"', "&quot;")


def render_answer_html(outcome: AskOutcome, lang: str) -> str:
    """Escaped answer + cited source links built from stored ids + coverage."""
    escaped = escape_html(outcome.answer)
    by_number = {source.number: source for source in outcome.sources or ()}

    def _link(match):
        number = int(match.group(1))
        source = by_number.get(number)
        if source is None:
            return match.group(0)
        url = source_url(source.row, source.chat_id, source.message_id,
                         source.permalink)
        return (f'<a href="{_attr_escape(url)}">[S{number}]</a>')

    body = CITATION_RE.sub(_link, escaped)
    # The answer is collapsed under a spoiler; every quote below it is tied to
    # the source message by a code-built link (never model-supplied HTML).
    lines = [f"<tg-spoiler>{body}</tg-spoiler>"] if body else []
    cited_numbers = (
        {int(match.group(1)) for match in CITATION_RE.finditer(
            str(outcome.answer or ""))}
        if outcome.status == "answered" else set())
    cited_sources = [source for source in outcome.sources or ()
                     if source.number in cited_numbers]
    if cited_sources:
        lines.append("")
        lines.append(f"<b>{escape_html(i18n.text(lang, 'rag.sources'))}</b>")
        for source in cited_sources:
            url = source_url(source.row, source.chat_id, source.message_id,
                             source.permalink)
            quote = " ".join(str(source.text or "").split())
            if len(quote) > 280:
                quote = quote[:279].rstrip() + "…"
            label = (f"S{source.number} · {source.chat_label} · "
                     f"{source.sent_at} · {source.sender_name}")
            lines.append(
                f'<blockquote>{escape_html(quote)} — '
                f'<a href="{_attr_escape(url)}">{escape_html(label)}</a>'
                f"</blockquote>")
    coverage = coverage_text(outcome, lang)
    if coverage:
        lines.append("")
        lines.append(escape_html(coverage))
    return "\n".join(lines)
