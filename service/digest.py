"""Digest identity: how a forwarded or inline-copied digest is recognised.

Extracted from `service.ui` (step 5): the markers a share check compares (a
telegra.ph link, the digest title, the report file name) and the small text
helpers they need. Re-imported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Optional

SHARE_PREFIX_CHARS = 60


def _iso_utc(moment: Optional[datetime] = None) -> str:
    """ISO-8601 UTC to the second — the format `share_bonus` timestamps use.

    The DB compares `recheck_at` as a string, so every value written there must
    have the same shape (same offset, same precision) or the order breaks.
    """
    return (moment or datetime.now(timezone.utc)).replace(
        microsecond=0).isoformat()


def _summary_id_of_result(result_id) -> Optional[int]:
    """The summary id behind an inline result id (`ui._inline_result` uses it)."""
    value = str(result_id or "").strip()
    return int(value) if value.isdigit() else None


def _squeeze(text) -> str:
    """The text with all whitespace removed.

    A digest is rebuilt in the chat block by block: `<details><summary>…</summary>
    <p>…` comes back as two blocks, and where our plain text had no separator
    (`…беседыВИКА…`) the reconstruction has one (`…беседы ВИКА…`). Whitespace is
    therefore not part of the comparison — the characters themselves identify
    the opening.
    """
    return "".join(str(text or "").split())


def _header_html(html: str) -> str:
    """The digest's header inside its HTML, cut by the TEMPLATE itself.

    A digest goes out as `<details><summary>Саммари чата «…»</summary>…
    <details><summary>тема</summary>…`: the outer `<details>` is the digest, and
    every topic below it is another one. So the header is what sits above the
    first NESTED spoiler — a chat name of any length cannot drag body text into
    the marker, and nothing here needs maintaining when the wording changes.
    """
    html = (html or "").lstrip()
    lowered = html.lower()
    first = lowered.find("<details")
    if first < 0:
        return html                     # no spoilers at all
    if first > 0:
        return html[:first]              # no wrapper: the header is above them
    nested = lowered.find("<details", 1)
    return html if nested < 0 else html[:nested]


_SUMMARY_TAG_RE = re.compile(r"<summary[^>]*>(.*?)</summary>",
                             re.IGNORECASE | re.S)


def _digest_title(html: str) -> str:
    """The digest's own title: the text of the outer `<summary>` ('' if none).

    A split digest repeats this line in every part, while the «Темы по
    популярности» header under it belongs to the FIRST part only. The share
    marker is taken from here whenever the snapshot carries the single chat
    copy (`rich_source`): a user's forward of ANY part must be recognised as
    this digest (the 50% share).
    """
    match = _SUMMARY_TAG_RE.search(html or "")
    if not match:
        return ""
    from service.publisher import _html_to_plain
    return " ".join(_html_to_plain(match.group(1)).split())


def _report_names(payload: dict) -> list:
    """File names of the report documents this run delivered (html/md formats).

    Those formats send the digest as a FILE, so there is neither text nor a
    telegra.ph link to compare — the file name is all the copy carries. A
    forward preserves it, which makes it an exact marker of that very report.
    """
    names = []
    for path in list((payload or {}).get("files") or []) + \
            [(payload or {}).get("source_file")]:
        name = os.path.basename(str(path or "").strip())
        if name:
            if name not in names:
                names.append(name)
    return names


def _summary_markers(payload: dict) -> tuple:
    """`(links, opening, file_names)` that identify this digest in a copy.

    Three kinds of delivery, three kinds of marker, and a run may carry several:

    * `telegraph` — the link is exact, no text is needed;
    * `rich` — the header (see `_header_html`), taken from the payload, so the
      template stays the only thing that defines it; `SHARE_PREFIX_CHARS` caps
      it only as a safety net;
    * `html` / `md` — the report FILE name: those formats send a document, so
      there is no text to compare at all.
    """
    payload = payload or {}
    links = [link for link in payload.get("links") or [] if link]
    parts = [part for part in payload.get("rich_parts") or [] if part]
    # The header is read from the single chat copy when the snapshot has one.
    # Its TITLE (the outer spoiler's line) is the same in every part of a split
    # digest, while the «Темы по популярности» header below it belongs to the
    # first part only — so a forward of ANY part matches, and the 50% share does
    # not depend on which part the user picked (21.11.2026). Old snapshots have
    # no such copy and keep the old marker: a part other than the first is then
    # still unrecognised.
    opening = ""
    copy = payload.get("rich_source")
    if copy:
        from service.publisher import _html_to_plain
        opening = (_digest_title(copy)
                   or " ".join(_html_to_plain(_header_html(copy)).split()))
    elif parts:
        from service.publisher import _html_to_plain
        opening = " ".join(_html_to_plain(_header_html(parts[0])).split())
    if len(opening) > SHARE_PREFIX_CHARS:
        opening = opening[:SHARE_PREFIX_CHARS]
        # Cut at a word boundary when there is one: a marker ending in the
        # middle of a handle reads like a bug in the log.
        opening = opening.rsplit(" ", 1)[0] or opening
    return links, opening, _report_names(payload)


def _document_name(message) -> str:
    """The file name of a document in this message ('' when there is none)."""
    try:
        name = getattr(getattr(message, "file", None), "name", None)
    except Exception:            # a client that cannot describe the file
        name = None
    if name:
        return str(name)
    document = getattr(message, "document", None)
    if document is None:
        document = getattr(getattr(message, "media", None), "document", None)
    for attr in getattr(document, "attributes", None) or ():
        name = getattr(attr, "file_name", None)
        if name:
            return str(name)
    return ""


def _matches_summary(text, links, opening: str) -> bool:
    """Does this body carry the digest's opening (or one of its links)?"""
    squeezed = _squeeze(text)
    if not squeezed:
        return False
    if any(_squeeze(link) in squeezed for link in links or () if link):
        return True
    return bool(opening) and _squeeze(opening) in squeezed


# Text-bearing fields of the page-block tree a rich message is made of
# (`types.RichMessage`, Bot API 10.2). Everything else there — urls, ids,
# languages, style flags — carries no words to compare.
_RICH_TEXT_FIELDS = ("text", "caption", "title")
# Blocks that hold other blocks (lists, tables, quotes).
_RICH_CHILD_FIELDS = ("blocks", "items", "rows", "cells")


def _collect_rich_text(node, out, depth: int = 0) -> None:
    """Appends the visible text runs of a rich-message block tree to `out`."""
    if node is None or depth > 12:
        return
    if isinstance(node, str):
        out.append(node)
        return
    if isinstance(node, (list, tuple)):
        for item in node:
            _collect_rich_text(item, out, depth + 1)
        return
    for name in _RICH_TEXT_FIELDS:
        _collect_rich_text(getattr(node, name, None), out, depth + 1)
    for name in _RICH_CHILD_FIELDS:
        _collect_rich_text(getattr(node, name, None), out, depth + 1)


def _rich_plain(message) -> str:
    """The words a rich message shows in the chat (empty for plain messages)."""
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return ""
    chunks: list = []
    _collect_rich_text(rich, chunks)
    return " ".join(part for part in chunks if part)


def _copy_of(message, links, opening, names=()) -> bool:
    """Does this message carry the digest (by link, header or file name)?

    Two bodies are tried for the text markers: the plain text and, for a rich
    (block) message, the words pulled out of its block tree — a digest delivered
    as rich content has no plain text at all. A document carries no text at all,
    so its file name is compared instead.
    """
    body = (getattr(message, "message", None)
            or getattr(message, "text", None) or "")
    if _matches_summary(body, links, opening):
        return True
    rich = _rich_plain(message)
    if rich and _matches_summary(rich, links, opening):
        return True
    name = _document_name(message)
    return bool(name) and name in (names or ())


# The optional word in front of the period («саммари @bot 20» — the older hint
# shape); the short hint («20 @bot») has no word at all.
_COMMAND_WORDS = ("саммари", "summary", "sum")
_HINT_CODE_RE = re.compile(r"\d{1,4}[dh]?")


def _is_command_hint(text) -> bool:
    """Is this text one of the bot's inline command hints? (`_inline_command_*`)

    The inline panel offers two kinds of result: the owner's own digests (a real
    share) and ready commands. Both are sent «via» the bot, and the share check
    below trusts that mark alone — so a command example would otherwise count as
    a share and pay a refund for a copy that never went out (found 27.11.2026,
    while the panel answered the mention with a hint). A hint is exactly one
    period code and a mention, in any order, with the optional word «саммари» /
    «sum» / «summary»; a digest is a whole report and never looks like that.
    """
    words = [tok for tok in str(text or "").split() if not tok.startswith("@")]
    if words and words[0].casefold() in _COMMAND_WORDS:
        words = words[1:]
    return (len(words) == 1
            and bool(_HINT_CODE_RE.fullmatch(words[0].casefold())))
