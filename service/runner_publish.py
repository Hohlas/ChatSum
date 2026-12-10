"""Publication of a finished summary into the source chat (from `runner.py`).

The greeting/signature of a post, the actual send through the publisher seam,
message-id plumbing and the «chat is unavailable» probe. Re-exported by
`service.runner`, so callers are unchanged.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

import main
from service import engine, publish
from service.htmlsafe import escape_html
from service.log import ev
from service.payload import _delivered_artifacts
from service.runner_ui import NOTE_MAX_CHARS


@dataclass
class PublishAttempt:
    """What one delivery attempt did — the journal, the stats and the rules.

    `route` is how the summary went out (rich | file | link | files);
    `msg_ids` are the ids Telegram returned, kept so the next publication can
    read them back and notice that the chat deleted the post.
    """

    delivered: bool = False
    reason: str = ""
    route: Optional[str] = None
    error_class: Optional[str] = None
    msg_ids: tuple = ()
def _source_greeting(lang: str) -> str:
    """The opening line of the copy into the chat: the time-of-day greeting.

    «Доброе утро» / «Добрый день» / «Добрый вечер» by the chat's own clock.
    The introduction of the first post (23.11.2026) was removed by the owner on
    24.11: a digest is clear from itself, and a standing text in someone else's
    chat reads as advertising sooner than a short greeting does.
    """
    return main.source_chat_greeting(lang)


async def _publish_to_source(reader, chat_id: int, publisher, chat_name: str,
                             owner_id: int, lang: str = 'ru',
                             forum_topic_id: int = None,
                             note: str = "",
                             greet: bool = True,
                             inline_user_id: int = 0,
                             bot_username: str = "",
                             skip_rich: bool = False, *,
                             inline_cache) -> PublishAttempt:
    """Публикует готовое саммари в исходный чат («📣 Публиковать в исходном чате»).

    Постит читательский аккаунт (у админа — его личный, у гостя — общий
    гостевой): он уже состоит в чате, а бот в публичных чатах не состоит вовсе.
    В чат уходит тот же формат, что выбран в настройках: ссылка у telegra.ph,
    файл отчёта у md/html, а у rich — ОДНО rich-сообщение: первая часть саммари
    с подписью бота в конце и без номера части (решение владельца 21.11.2026:
    несколько одинаковых заголовков в чате читались админами чата как поток;
    в личке у владельца остаются все части, `publisher.source_message`).
    Rich-сообщение от пользовательского
    аккаунта Telegram принимает только с Premium: если аккаунт не Premium или
    сервер отказал и НИ ОДНА часть не ушла, публикуется .md-отчёт файлом —
    прежний путь, чтобы публикация всё-таки состоялась. Упавшая посреди
    публикации часть файлом НЕ дублируется (в чате уже есть начало).
    Никогда не роняет прогон: ошибка отправки (нет прав писать в канал и т.п.)
    только логируется — сообщение владельцу шлёт вызывающий (см.
    `publish_to_source`).

    Returns a `PublishAttempt`: whether it went out, how (`route`), the ids
    Telegram returned (`msg_ids`: the next publication reads them back to notice
    a silent deletion) and, on failure, the machine-readable `error_class`
    (`service/publish.py`) plus a short reason for the admin.

    `forum_topic_id` sends the copy into that forum topic (the same id the run
    read). Every route carries it — a fallback to the .md file must not drop
    the post into «General».

    `greet=False` drops the time-of-day greeting. The owner pressed for one
    look everywhere (23.11.2026): the manual publication and the inline share
    (which never had a greeting) must open the same way, so the button passes
    False while the campaign's own posts keep theirs — a digest that arrives
    once a day in a chat is a different thing from a post the owner sends by
    hand, and it should introduce itself.

    `inline_user_id` + `bot_username` switch the RESERVE route on for this call
    (`BOT_PUBLISH_INLINE`, see `publish_to_source`): the post goes as the bot's
    inline result, sent by the account itself — no Premium, and no «Forwarded
    from» header. Both empty means the normal path, and a failure of the
    reserve route falls back to it, then to the .md report: a reserve must never
    turn a publication that would have worked into nothing.
    """
    links, files = _delivered_artifacts(publisher)
    source_file = getattr(publisher, "source_file", None)
    rich_parts = list(getattr(publisher, "rich_parts", None) or [])
    rich_source = getattr(publisher, "rich_source", None)
    # «General» (id 1) is the topic-less send: passing 1 is the same as passing
    # nothing, but leaving it out keeps the ordinary chats byte-for-byte.
    reply_to = (int(forum_topic_id)
                if forum_topic_id and int(forum_topic_id) > 1 else None)
    greeting = _source_greeting(lang) if greet else ""
    header = f"📄 {main.report_title(lang, chat_name)}"
    # The owner's own text for the header (owner's rule, 23.11.2026: typed for
    # ONE post, never a standing signature — a fixed line gets stale and reads
    # as advertising in someone else's chat). It stands between the greeting and
    # the «📄 …» line, as one paragraph; whitespace is collapsed so a pasted
    # multi-line text cannot break the layout.
    note = " ".join(str(note or "").split())[:NOTE_MAX_CHARS]
    opening_html_parts = [f"<p>{greeting}</p>"] if greeting else []
    opening_plain_parts = [greeting] if greeting else []
    if note:
        opening_html_parts.append(f"<p>{escape_html(note)}</p>")
        opening_plain_parts.append(note)
    opening_html = "\n".join(opening_html_parts)
    opening_plain = "\n".join(opening_plain_parts)

    def opening_then(opening: str, body: str) -> str:
        """`opening` above `body`, and no stray blank line when there is none."""
        return f"{opening}\n{body}" if opening else body

    route = None
    rich_sent = 0
    sent_ids = []
    rich_error = None
    # The RESERVE route first, when the caller allowed it: one message holding
    # the very text the account would have composed (greeting, the owner's line,
    # the single chat copy) leaves as the bot's inline result — the account sends
    # it as itself, with a «via @bot» mark and no «Forwarded from» header. The
    # token is dropped in any case: a text that was never served must not linger.
    #
    # Before switching this on, the share check must learn to ignore OUR OWN
    # posts: the copy carries `via_bot_id` = our bot and is sent by the account
    # that published it, which is exactly the shape `ui._verify_forward` takes
    # for the owner's inline share — the 50% refund would fire for a post he did
    # not make.
    if rich_parts and inline_user_id and bot_username:
        body = rich_source or rich_parts[0]
        if not rich_source and len(rich_parts) > 1:
            # A snapshot stored before the single-message copy existed: an
            # inline message is ONE message, so the first part goes (as in the
            # inline share), and the log says the digest was split.
            ev(f"source publish inline: old snapshot, the first of "
               f"{len(rich_parts)} parts goes user_id={owner_id} "
               f"chat_id={chat_id}")
        token = ""
        try:
            token = inline_cache.prepare(
                inline_user_id, opening_then(opening_html, body), chat_name)
            message_id = await engine.send_inline(
                reader, bot_username, chat_id, token,
                forum_topic_id=reply_to)
            rich_sent = 1
            route = "inline"
            if message_id:
                sent_ids.append(message_id)
        except Exception as exc:
            # Not Premium, no inline mode, the bot did not answer: the ordinary
            # path below still has a chance, so this is a log line, not an error.
            ev(f"source publish inline failed user_id={owner_id} "
               f"chat_id={chat_id} reason={type(exc).__name__} — "
               f"sending the rich message from the account itself")
        finally:
            inline_cache.drop(token)
    try:
        if rich_parts and not rich_sent and not skip_rich:
            try:
                if rich_source:
                    # ONE message for the chat. A digest split into parts reads
                    # as a stack of identical-looking headlines to the chat's
                    # admins, so only the first part is published; the bot
                    # signature was moved onto it and the part numbering dropped
                    # (`publisher.source_message`). The bot DM keeps every part —
                    # that is where the digest is read.
                    message_id = await engine.send_rich(
                        reader, chat_id,
                        opening_then(opening_html, rich_source),
                        forum_topic_id=reply_to)
                    rich_sent = 1
                    if message_id:
                        sent_ids.append(message_id)
                else:
                    if len(rich_parts) > 1:
                        # A snapshot stored before the single-message copy
                        # existed: it has no `rich_source`, and its parts are
                        # what there is.
                        ev(f"source publish: old snapshot, posting "
                           f"{len(rich_parts)} rich parts user_id={owner_id} "
                           f"chat_id={chat_id}")
                    for index, part in enumerate(rich_parts):
                        # As in the file/link routes, the source-chat copy opens
                        # with the time-of-day greeting; it rides the first part
                        # so the summary stays one message per part.
                        text = (opening_then(opening_html, part)
                                if index == 0 else part)
                        message_id = await engine.send_rich(
                            reader, chat_id, text, forum_topic_id=reply_to)
                        rich_sent += 1
                        if message_id:
                            sent_ids.append(message_id)
            except Exception as exc:
                if rich_sent:
                    # Часть публикации уже в чате: файлом её не повторяем.
                    ev(f"source publish partial user_id={owner_id} "
                       f"chat_id={chat_id} parts={rich_sent}/{len(rich_parts)}: "
                       f"{type(exc).__name__}")
                    raise
                # Ни одна часть не ушла (нет Premium, отказ сервера, нет прав):
                # публикуем .md-отчёт, если ядро его подготовило. Отказ
                # запоминается: если запасного пути нет, публикация провалилась
                # ИМЕННО им, и класс ошибки должен дойти до правил.
                rich_error = exc
                ev(f"source rich refused user_id={owner_id} chat_id={chat_id} "
                   f"reason={type(exc).__name__} — publishing the report file")
        if rich_sent:
            route = route or "rich"
        elif source_file and os.path.exists(source_file):
            # Нет Premium/отказ сервера: отдельный .md-отчёт для исходного чата.
            # `parse_mode=None`: шапка и текст владельца — обычный текст, и
            # звёздочки/подчёркивания в названии чата не должны стать разметкой.
            message = await reader.send_file(chat_id, source_file,
                                             caption=opening_then(
                                                 opening_plain, header),
                                             reply_to=reply_to,
                                             parse_mode=None)
            route = "file"
            sent_ids += _message_ids(message)
        elif links:
            body = "\n".join(f"• {link}" for link in links)
            message = await reader.send_message(
                chat_id, opening_then(opening_plain,
                                      f"{header}\n\n{body}"),
                reply_to=reply_to, parse_mode=None)
            route = "link"
            sent_ids += _message_ids(message)
        elif files:
            for path in files:
                message = await reader.send_file(
                    chat_id, path,
                    caption=opening_then(opening_plain, header),
                    reply_to=reply_to, parse_mode=None)
                sent_ids += _message_ids(message)
            route = "files"
        else:
            # Нечего публиковать (например, отчёт не сохранился) — молча выходим.
            if rich_error is not None:
                # Rich не ушёл, и запасного пути нет: это провал публикации по
                # причине rich-отправки, а не «нечего публиковать».
                raise rich_error
            ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
               f"reason=no_artifacts")
            return PublishAttempt(False, "no_artifacts")
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        if rich_sent:
            reason = f"rich {rich_sent}/{len(rich_parts)} then {reason}"
        ev(f"source publish failed user_id={owner_id} chat_id={chat_id}: "
           f"{type(exc).__name__}")
        return PublishAttempt(False, reason, route=route,
                              error_class=publish.classify(exc),
                              msg_ids=tuple(sent_ids))
    ev(f"source published user_id={owner_id} chat_id={chat_id} route={route} "
       f"rich_parts={rich_sent} links={len(links)} files={len(files)} "
       f"report={bool(source_file)} ids={len(sent_ids)}")
    return PublishAttempt(True, "", route=route, msg_ids=tuple(sent_ids))


def _message_ids(message) -> list:
    """Ids of what a Telethon send returned (a Message, a list, or nothing).

    A stub or an older client may return None — the publication still counts as
    delivered, only the read-back loses its handle.
    """
    if message is None:
        return []
    items = message if isinstance(message, (list, tuple)) else [message]
    ids = []
    for item in items:
        value = getattr(item, "id", 0)
        if value:
            ids.append(int(value))
    return ids


# Anti-flood gate for source-chat publications: one slot per publishing reader
# account, at least `publish_min_interval` seconds apart (Telegram publishes no
# exact rate for user accounts; the concrete signal is FLOOD_WAIT). The gate is
# async and holds only its own per-account lock, so a burst from many users is
# serialized without blocking summaries or other accounts.


async def _chat_unavailable(reader, chat_id: int) -> Optional[str]:
    """Why the reader cannot reach the chat right now; None when it can.

    The membership record says «joined» and that record can be stale: the
    account was kicked or banned, or the chat was deleted, and nothing told the
    service. Telegram then refuses to build the peer at all — a channel is
    addressed by its id PLUS an access hash the account only gets from its own
    dialog list or from a join — and the core's failed run reports that in
    Telethon's own words with a link to the documentation. That is a machine
    report, not an answer to give a user.

    Measured on «RU_CHP Обсуждение» (17.11.2026): the digest was published at
    18:15, the access was gone by 19:14, and every later run died the same way
    in 0 s while the base kept showing the chat as «в чате».

    A NETWORK failure is not a lost chat: it returns None so the run proceeds
    and reports the hiccup in its own words (the failure classes live in
    `service/publish.py`).

    A reader that cannot be asked at all (a stand-in without `get_entity`, as
    the tests use) is not evidence either: the run then speaks for itself, as
    it did before this check existed.
    """
    if not hasattr(reader, "get_entity"):
        return None
    try:
        await engine.resolve_by_id(chat_id, reader)
        return None
    except engine.ChatResolveError as exc:
        if publish.classify(exc.__cause__) == publish.NETWORK:
            return None
        return f"{exc.code}: {exc.detail}"[:200] or "entity"
