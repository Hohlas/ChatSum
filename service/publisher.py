"""BotApiPublisher — the delivery seam target for the analysis core.

Sends finished summaries to a user's private chat through the Bot API.
Never logs message text and never touches Telegram user ids other than the
target chat_id.
"""

from __future__ import annotations

import html as _html
import re
from typing import Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InputRichMessage

import main
from service.i18n import t
from service.log import ev

TELEGRAM_TEXT_LIMIT = 4096

# Rich messages (Bot API 10.2+, `sendRichMessage`): up to 32768 UTF-8 characters
# and 500 blocks per message (a block is a paragraph, list item, details block,
# …), so a long summary is sent as several messages. Both limits are watched
# with a margin: one oversized chunk fails the whole send and the caller falls
# back to plain text, which is far worse.
#
# The text limit is measured in BYTES here. Probes on 13.11.2026 showed why
# bytes are the right unit:
#   * text over 32768 CHARACTERS is refused (RICH_MESSAGE_TEXT_TOO_LONG):
#     a Latin message of 32807 failed, of 32707 passed;
#   * content over ~35000 BYTES is silently cut, with no error at all:
#     17497 Cyrillic letters (34994 bytes), 8749 emoji (34996) and 35 summary
#     topics all came back truncated at ~35000 bytes of the submitted HTML.
# Bytes are the wider unit for any text, so one byte limit keeps a part inside
# both thresholds — and a summary never loses its tail unnoticed.
RICH_BYTES_LIMIT = 32000   # 32768 minus a reserve: the label spoiler, the greeting
RICH_BLOCKS_LIMIT = 400    # the documented 500 minus a margin
RICH_FENCE = "```"
# Block-level tags of rich HTML: each one is counted as a block by Telegram.
RICH_BLOCK_TAGS = re.compile(
    r"<(?:details|p|li|ul|ol|h[1-6]|hr|pre|blockquote|footer|table|tr|aside"
    r"|figure)\b")
# Blocks that span lines: a part may only end where all of these are closed.
RICH_OPEN_BLOCK_RE = re.compile(
    r"<(?:details|ul|ol|table|pre|blockquote|figure)\b")
RICH_CLOSE_BLOCK_RE = re.compile(
    r"</(?:details|ul|ol|table|pre|blockquote|figure)\s*>")
# Where a summary divides naturally: a heading or a topic's <details> block.
RICH_SECTION_RE = re.compile(r"^\s*(<h[1-6][\s>]|<details[\s>])")

# Delivered summaries show up as telegra.ph pages; the history pane keeps them.
TELEGRAPH_URL_RE = re.compile(r"https://telegra\.ph/[^\s\"'<>)]+")


def _line_bytes(line: str) -> int:
    """Cost of one line for the server, the line separator included."""
    return len(line.encode("utf-8")) + 1


def _block_depth(line: str) -> int:
    """Blocks this line leaves open (<details>, a list and the like span lines)."""
    return (len(RICH_OPEN_BLOCK_RE.findall(line))
            - len(RICH_CLOSE_BLOCK_RE.findall(line)))


def _section_cut(lines: list, cum_bytes: list, cum_blocks: list, start: int,
                 index: int, budget: int) -> int:
    """Cut point of a part that already holds its fair share (see rich_chunks).

    A part reads better when it ends before a heading or a whole topic, so the
    cut is pushed to the next such boundary — but only while the part stays
    within `budget` (the fair share plus a small grace) and within the block
    limit. Pushing it as far as the hard limit would leave the next part
    half-empty, which is what the fair share is there to prevent. Only a
    balanced boundary counts: `index`, which the caller passes already balanced,
    when no such boundary is near.
    """
    depth = 0
    for later in range(index, len(lines)):
        if (cum_bytes[later] - cum_bytes[start] > budget
                or cum_blocks[later] - cum_blocks[start] > RICH_BLOCKS_LIMIT):
            break
        if depth == 0 and RICH_SECTION_RE.match(lines[later]):
            return later
        depth += _block_depth(lines[later])
    return index


def rich_chunks(text: str, limit: int = RICH_BYTES_LIMIT) -> list:
    """Splits rich-message HTML into parts: the first is full, the rest are even.

    `limit` is a size in bytes (see RICH_BYTES_LIMIT). The core puts one block
    per line (<details>…</details>, <p>…</p>), so a line break is always a safe
    place to split.

    The FIRST part is filled as far as the limit allows, because it is the one
    message the source chat receives and the one a user forwards for the 50%
    share (`source_message`): everything that does not fit into it never reaches
    the chat at all (owner's decision, 21.11.2026). Every LATER part is closed
    once it holds its fair share of what is left — the rest divided by the
    number of messages that rest still needs — so the DM, where the whole digest
    is read, stays even; filling those to the limit too is what used to leave
    the tail with a single topic.

    The cut prefers a section boundary (`_section_cut`) where a fair share is
    being met, and never falls inside a block that spans lines (a topic, a
    list), so every part is well-formed markup on its own — a block bigger than
    the limit is the one exception, and only when no closed boundary is left to
    fall back on. A code fence is never cut, whatever its size.
    """
    lines = (text or "").split("\n")
    cum_bytes, cum_blocks = [0], [0]
    for line in lines:
        cum_bytes.append(cum_bytes[-1] + _line_bytes(line))
        cum_blocks.append(cum_blocks[-1] + len(RICH_BLOCK_TAGS.findall(line)))
    total_bytes, total_blocks = cum_bytes[-1], cum_blocks[-1]

    chunks, start = [], 0
    while start < len(lines):
        rest_bytes = total_bytes - cum_bytes[start]
        rest_blocks = total_blocks - cum_blocks[start]
        greedy = start == 0
        if greedy:
            # Only the hard limit decides where this part ends.
            fair_bytes = fair_blocks = None
            budget = limit
        else:
            # Messages the rest needs at best: by bytes and by blocks.
            parts_left = max(1, -(-rest_bytes // limit),
                             -(-rest_blocks // RICH_BLOCKS_LIMIT))
            fair_bytes = rest_bytes / parts_left
            fair_blocks = rest_blocks / parts_left
            budget = min(limit, int(fair_bytes * 5 // 4))
        in_fence, depth, cut = False, 0, len(lines)
        # The last line index the part could end at without splitting a block.
        balanced = start
        for index in range(start, len(lines)):
            line = lines[index]
            is_fence = line.lstrip().startswith(RICH_FENCE)
            closes_fence = is_fence and in_fence
            part_bytes = cum_bytes[index + 1] - cum_bytes[start]
            part_blocks = cum_blocks[index + 1] - cum_blocks[start]
            if index > start and not in_fence and not closes_fence:
                if part_bytes > limit or part_blocks > RICH_BLOCKS_LIMIT:
                    # The hard limit: a block too big to be held whole ends up
                    # split only when there is no closed boundary to fall back on
                    # — anything is better than a message Telegram refuses.
                    cut = balanced if balanced > start else index
                    break
                if depth == 0 and not greedy and (
                        part_bytes > fair_bytes or part_blocks > fair_blocks):
                    cut = _section_cut(lines, cum_bytes, cum_blocks, start,
                                       index, budget)
                    break
            if depth == 0 and not in_fence and not closes_fence:
                balanced = index          # the part may end before this line
            depth += _block_depth(line)
            if is_fence:
                in_fence = not in_fence
        chunks.append("\n".join(lines[start:cut]))
        start = cut
    return chunks or [""]


def _part_label(part_label: Optional[str], number: int, total: int) -> str:
    """«часть 1 из 3» for a numbered part, from the caller's own language string.

    Falls back to the neutral «1/3»: a long summary is cut into parts in every
    language, and a missing or broken label template must not cost the reader
    the part number (or the summary itself).
    """
    template = part_label or "{number}/{total}"
    try:
        return template.format(number=number, total=total)
    except (KeyError, IndexError, ValueError):
        return f"{number}/{total}"


def _footer_block(text: str) -> str:
    """The bot signature block that closes the text ('' when it is absent).

    The core appends the signature as the LAST block of the report, so the tail
    of the whole HTML is where it is found. Every part of a split digest gets it
    (`send_rich`): the source chat receives ONE part (owner's decision,
    21.11.2026), so exactly one signature is ever published, while a user may
    forward any part for the 50% share — and that forward is the bot's ad.
    """
    lines = [line for line in (text or "").split("\n") if line.strip()]
    if not lines:
        return ""
    last = lines[-1].strip()
    return last if main.is_bot_signature(_html_to_plain(last)) else ""


def _is_only_signature(chunk: str, footer: str) -> bool:
    """True when a part holds nothing but the bot signature itself."""
    if not footer:
        return False

    def squeeze(text):
        return "".join(_html_to_plain(text or "").split())

    return squeeze(chunk) == squeeze(footer)


def close_every_part(chunks: list, footer: str) -> list:
    """Closes EVERY part with the signature block (`footer`; '' leaves them be).

    The core appends the signature as the LAST block of the report, so on its
    own only the tail part carries it. The signature must ride every delivered
    part (owner's decision, 21.11.2026): the source chat receives ONE part, and
    the part a user forwards for the 50% share is the bot's ad — whichever part
    he picked. A part holding nothing but the signature is not a message, so it
    is dropped and its line rides the part before it.

    Both the delivered parts and the source-chat copy go through this call: the
    copy is split from a DIFFERENT body (the stats block lives in the DM alone),
    so its first part must be closed here too, or the chat receives a digest
    with no mark at all — the very thing the share exists for.
    """
    if not footer:
        return chunks
    kept = [chunk for chunk in chunks if not _is_only_signature(chunk, footer)]
    return [chunk if _footer_block(chunk) else f"{chunk}\n{footer}"
            for chunk in kept]


def source_message(chunks: list, label: Optional[str] = None) -> Optional[str]:
    """The ONE message the source chat gets, built from the delivered parts.

    Why: a digest long enough for several rich messages lands in a chat as a
    stack of identical-looking headlines, and the chat's admins read it as a
    flood (owner's decision, 21.11.2026). The bot DM keeps every part — that is
    where the summary is read — while the CHAT gets the first part only.

    The copy is not a raw first part: the caller closes every part with the bot
    signature first (`close_every_part`), so the first part already ends with it,
    and the part numbering is dropped — «часть 1 из
    3» over the only message in the chat would point at parts that are not
    there. A copy without the signature would break the «the signature closes
    the report» invariant, and the caller then posts the parts as before.
    """
    if not chunks:
        return None
    body = chunks[0]
    if not label:
        return body
    summary = _html.escape(label, quote=False)
    return (f"<details><summary><b>{summary}</b></summary>\n"
            f"{body}\n</details>")


def _html_to_plain(text: str) -> str:
    """Best-effort HTML -> plain text for the no-parse-mode fallback."""
    if not text:
        return ""
    value = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    value = re.sub(r"</(p|div|li)>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]+>", "", value)
    return _html.unescape(value)


def _visible_chars(text: str) -> int:
    """Characters of visible text, whitespace left out.

    Whitespace is skipped because the server rebuilds a rich message block by
    block: the line breaks that separate our blocks belong to no block, so a
    plain comparison of lengths would drift with the number of blocks.
    """
    return sum(1 for char in (text or "") if not char.isspace())


# Keys of the parsed rich message that never carry visible text: block and run
# type names, link addresses, media and user ids.
RICH_META_KEYS = frozenset({
    "type", "url", "href", "id", "name", "size", "language", "is_open",
    "emoji_id", "user", "date", "unix", "format", "first_name", "last_name"})


def _returned_text(value) -> str:
    """Text of the rich message the server sent back ('' when there is none).

    The API rebuilds the message as blocks, and a run list mixes objects with
    plain strings: `<a href>Имя</a>: «цитата»` comes back as
    `[{"type": "url", "text": "Имя", "url": …}, ": «цитата»"]`, so a bare string
    inside a list is text too. Metadata keys are skipped — counting a `url`
    would add one link address per run and hide any real loss.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "".join(_returned_text(item) for key, item in value.items()
                       if key not in RICH_META_KEYS)
    if isinstance(value, list):
        return "".join(_returned_text(item) for item in value)
    return ""


def _returned_weight(message) -> int:
    """Visible characters of the message the server returned (0 = unknown).

    The bot API client hands back a parsed message; a stub or an older client
    may pass None, and 0 ("we heard nothing") then means "do not check" rather
    than "everything was lost".
    """
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return 0
    try:
        payload = rich.model_dump()
    except AttributeError:          # already plain data (a stub in the tests)
        payload = rich
    return _visible_chars(_returned_text(payload))


class BotApiPublisher:
    """Duck-typed publisher matching the run_analysis seam contract."""

    def __init__(self, bot, chat_id: int, thread_id: Optional[int] = None):
        self._bot = bot
        self._chat_id = int(chat_id)
        # A forum topic to deliver into (the campaign's ops topic). None keeps
        # the ordinary DM: the topic is an operator's convenience, never a
        # requirement for delivery.
        self._thread = int(thread_id) if thread_id else None
        # What this run delivered: ('link', url) for a telegra.ph page,
        # ('file', path) for a report document. The caller (runner) reads it
        # to fill the summary history and to repost into the source chat;
        # nothing here changes delivery.
        self.artifacts: list = []
        # Reports kept only for the history: the rich format goes as a message,
        # so its on-disk copy is not something «publish to source» may repost.
        self.history_files: list = []
        # The exact rich messages delivered for this run (with the label
        # spoiler and the part numbering). They are what the owner read in the
        # bot and what the summary history keeps; the source chat gets ONE of
        # them instead (`rich_source`), see `source_message`.
        self.rich_parts: list = []
        # The single message the source chat gets from this run (the first
        # part, its signature inside, no part numbering): `source_message`.
        # None means «no such copy»: a one-part summary already IS that message,
        # and a multi-part digest that carries no signature anywhere falls back
        # to posting its parts.
        self.rich_source: Optional[str] = None
        # Fallback for «publish to source» when the rich messages could not be
        # posted from a user account (not Premium, server refusal): the .md
        # report, so a publication still happens. It is only used when NOTHING
        # of the rich post reached the chat (see runner._publish_to_source).
        self.source_file: Optional[str] = None
        # Telegram's `file_id` for every document delivered. A FILE-format
        # summary (html/md) has no text to send inline, so «📤 Отправить саммари в чат»
        # offers the very same document as `InlineQueryResultCachedDocument` —
        # that needs this id, and the API returns it with the sent message.
        self.document_file_ids: list = []

    # ── seam API ───────────────────────────────────────────────────────────
    def _thread_extra(self) -> dict:
        """The `message_thread_id` kwarg when this publisher targets a topic."""
        return {"message_thread_id": self._thread} if self._thread else {}

    async def send_text(self, text: str, *, parse_mode: str = "html",
                        reply_markup=None) -> None:
        for url in TELEGRAPH_URL_RE.findall(text or ""):
            if ("link", url) not in self.artifacts:
                self.artifacts.append(("link", url))
        chunks = self._split(text or "")
        for index, chunk in enumerate(chunks):
            # The keyboard rides the very last message: it belongs under the
            # finished summary, not between its parts.
            await self._send_chunk(
                chunk, parse_mode,
                reply_markup if index == len(chunks) - 1 else None)

    async def send_document(self, path: str, *, caption: Optional[str] = None,
                            reply_markup=None) -> None:
        if path and ("file", path) not in self.artifacts:
            self.artifacts.append(("file", path))
        extra = {"reply_markup": reply_markup} if reply_markup is not None else {}
        sent = await self._bot.send_document(
            self._chat_id, FSInputFile(path), caption=caption,
            **self._thread_extra(), **extra)
        # The inline share sends this document back into a chat (see
        # `ui._inline_result`): without its `file_id` a file-format summary has
        # nothing to offer in the picker at all.
        file_id = getattr(getattr(sent, "document", None), "file_id", None)
        if file_id:
            self.document_file_ids.append(str(file_id))

    def note_file(self, path: str) -> None:
        """Registers a report saved for the history but delivered nowhere.

        It is not a delivery artifact: «publish to source» must not repost the
        on-disk copy of a summary that was delivered as a message.
        """
        if path and path not in self.history_files:
            self.history_files.append(path)

    def note_source_file(self, path: str) -> None:
        """Registers the .md report used if the rich post cannot go through.

        A rich summary has no telegra.ph page and no document to repost, so
        «publish to source» normally posts the rich messages themselves. This
        file is the fallback for an account Telegram refuses to take rich
        messages from (a user account needs Premium) — the chat then gets the
        report document instead of nothing.
        """
        self.source_file = path or None

    async def send_rich(self, html: str, *, label: Optional[str] = None,
                        part_label: Optional[str] = None,
                        reply_markup=None,
                        source_html: Optional[str] = None) -> None:
        """Sends the summary as rich messages (Bot API 10.2+, `sendRichMessage`).

        `html` is rich-message HTML built by the core (block tags only, one
        block per line: <details>/<summary> per topic, <p>, <ul>, <b>…). Rich
        messages live in the chat itself, topics stay collapsed inside
        <details>. A summary longer than the limit (see RICH_BYTES_LIMIT) goes as
        several messages of roughly equal size; splitting happens between lines,
        so every part is well-formed markup. Raises when the method is
        unavailable, so the caller can fall back to plain text.

        `label` — the summary's own title: with it the summary is hidden under
        one top-level <details>, so even dozens of topics show up as a single
        collapsed line. The bot signature is the last block of the body and
        stays INSIDE that spoiler: it is a footnote to the summary, and the
        collapsed message is one line either way. One spoiler cannot span
        messages, so a multi-part summary gets one spoiler per part, numbered
        in its title; the signature closes EVERY part. Only one part is ever
        published into a chat and only one is forwarded for the 50% share — so
        anti-spam meets exactly one signature, while whichever part the user
        forwards carries the bot's ad (owner's decision, 21.11.2026).

        `part_label` — that numbering, as a format string with `{number}` and
        `{total}` («часть {number} из {total}»), built by the caller from the
        REPORT's language: the report lives in the chat and follows the chat,
        while this module knows nothing about languages. Without it the neutral
        «1/2» is used, so no delivery ever shows a foreign-language word.

        The numbering lives in the DM only: the source chat gets ONE message
        (`rich_source`, see `source_message`), so a part number there would
        point at parts that were never published.

        `source_html` — the same body without the blocks that belong to the bot
        DM alone (the stats spoiler). When given, the chat copy is built from
        it, so neither «publish to source» nor the inline share carries the
        stats block (owner's decision, 26.11.2026). It is split separately: the
        added bytes may move a cut, and the chat must get a whole first part —
        closed with the signature like the delivered ones (`close_every_part`).

        Every part sent is recorded in `rich_parts` (the DM's own copy, with the
        numbering), and the single chat copy in `rich_source`. What the server
        sent back is compared with what went out (see `_returned_weight`): the
        server cuts over-long rich text silently, so this comparison is the only
        way to notice that a summary lost its tail.
        """
        if not hasattr(self._bot, "send_rich_message"):
            raise RuntimeError("send_rich_message is not supported")
        chunks = rich_chunks(html)
        footer = _footer_block(html) if len(chunks) > 1 else ""
        if footer:
            chunks = close_every_part(chunks, footer)
        total = len(chunks)
        # What the source chat will get: one message, whatever the part count.
        # A one-part summary IS that message already (no numbering to drop), so
        # nothing extra is stored for it — the snapshot would only duplicate it.
        # A split digest with no signature anywhere keeps no copy either: the
        # parts are then published as they are.
        if source_html:
            # The chat copy is split from its OWN body (no stats block), and
            # that body must be closed with the signature exactly like the
            # delivered parts: its first part is the only message the chat gets
            # (owner's decision, 21.11.2026), so a missing mark here means the
            # chat receives a summary with no bot ad at all.
            source_chunks = rich_chunks(source_html)
            source_footer = (_footer_block(source_html)
                             if len(source_chunks) > 1 else "")
            self.rich_source = source_message(
                close_every_part(source_chunks, source_footer), label)
        else:
            self.rich_source = (source_message(chunks, label)
                                if total > 1 and footer else None)
        sizes, checks = [], []
        for number, chunk in enumerate(chunks, 1):
            if label:
                summary = _html.escape(label, quote=False)
                if total > 1:
                    summary += f" ({_part_label(part_label, number, total)})"
                message = (f"<details><summary><b>{summary}</b></summary>\n"
                           f"{chunk}\n</details>")
            else:
                header = ("" if total == 1 else
                          f"<b>{_part_label(part_label, number, total)}</b>")
                message = header + chunk
            # As in send_text: the keyboard goes under the last part.
            extra = ({"reply_markup": reply_markup}
                     if reply_markup is not None and number == total else {})
            try:
                sent = await self._bot.send_rich_message(
                    self._chat_id, InputRichMessage(html=message),
                    **self._thread_extra(), **extra)
            except Exception as exc:
                # The core falls back to plain text (main._emit_rich): the owner
                # should know why the summary looks different this time.
                ev(f"rich failed chat_id={self._chat_id} part={number}: "
                   f"{type(exc).__name__}")
                await self._notify(t("rich.failed"))
                raise
            # Recorded only after the part really went out: «publish to source»
            # reposts exactly what the owner saw.
            self.rich_parts.append(message)
            sizes.append(len(message.encode("utf-8")))
            checks.append((_visible_chars(_html_to_plain(message)),
                           _returned_weight(sent)))
        # Sizes only, never text: they show how the summary was split, whether it
        # stayed under the limit and how much of it the server kept (0 = the
        # client told us nothing, see `_returned_weight`).
        ev(f"rich sent chat_id={self._chat_id} parts={total} "
           f"bytes={','.join(map(str, sizes))} "
           f"returned={','.join(str(back) for _, back in checks)}")
        for number, (sent_chars, back_chars) in enumerate(checks, 1):
            # A two-percent slack: entity re-parsing may move a character or two,
            # a cut tail costs hundreds.
            if back_chars and back_chars < sent_chars * 98 // 100:
                ev(f"rich truncated chat_id={self._chat_id} part={number} "
                   f"sent={sent_chars} returned={back_chars}")
                await self._notify(t("rich.truncated", part=number, total=total,
                                     sent=sent_chars, returned=back_chars))

    async def _notify(self, text: str) -> None:
        """Tells the owner, in their own chat, that a summary came out wrong.

        The summary itself lands in that chat, so the notice is read right next
        to it — a log line nobody opens would not do. Best effort: a notice that
        fails must not take the summary with it, so only a log line remains.
        """
        try:
            await self._bot.send_message(self._chat_id, text,
                                         **self._thread_extra())
        except Exception as exc:
            ev(f"rich notice failed chat_id={self._chat_id}: {type(exc).__name__}")

    # ── internals ──────────────────────────────────────────────────────────
    def _split(self, text: str) -> list:
        if len(text) <= TELEGRAM_TEXT_LIMIT:
            return [text]
        chunks = main._split_telegram_html(text, 0, limit=TELEGRAM_TEXT_LIMIT)
        result = []
        for chunk in chunks:
            if len(chunk) <= TELEGRAM_TEXT_LIMIT:
                result.append(chunk)
            else:
                # A single line longer than the limit: hard-split instead of
                # dropping it (HTML may break; the fallback path then repairs).
                for start in range(0, len(chunk), TELEGRAM_TEXT_LIMIT):
                    result.append(chunk[start:start + TELEGRAM_TEXT_LIMIT])
        return result or [""]

    async def _send_chunk(self, chunk: str, parse_mode: Optional[str],
                          reply_markup=None) -> None:
        extra = {"reply_markup": reply_markup} if reply_markup is not None else {}
        try:
            await self._bot.send_message(
                self._chat_id, chunk, parse_mode=parse_mode,
                **self._thread_extra(), **extra)
        except TelegramBadRequest:
            # Telegram rejected the markup: send without parse_mode rather
            # than dropping the message.
            await self._bot.send_message(self._chat_id, _html_to_plain(chunk),
                                         **self._thread_extra(), **extra)
