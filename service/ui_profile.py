"""Bot profile, command menu and onboarding policy (from `service.ui`, step 5).

The client-side bot-menu button and the command list, the BotFather profile
written at startup (with its flood-pause guard) and the two onboarding flags
that shape the menu. Re-exported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Optional

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import (BotCommand, FSInputFile, InputProfilePhotoStatic,
                           MenuButtonCommands)

from service import i18n
from service import ui_const
from service.log import ev
from service.uiformat import _row_field


# The command list behind that client button (setup_menu registers it); the
# descriptions are catalog keys, resolved when the list is registered.
MENU_COMMANDS = [
    ("menu", "cmd.menu"),
    ("start", "cmd.start"),
    ("help", "cmd.help"),
    ("language", "cmd.language"),
    # Required by the Telegram Bot Platform Developer Terms for a bot that
    # sells digital goods: easy access to the terms and to payment support.
    ("terms", "cmd.terms"),
    ("paysupport", "cmd.paysupport"),
]


def _has_finished_summary(row) -> bool:
    """Explicit «has seen a finished summary» signal.

    Real DB rows carry `users.has_summary`, the single onboarding signal
    maintained by `add_summary`, `delete_chat` and backup restore; the runner
    reads the same column through `Database.has_finished_summary()`. `msg_used`
    is not used because archive questions now spend the same message balance.
    The legacy `msg_used > 0` fallback stays only for old plain-dict
    callers/tests that do not carry the field.
    """
    if row is None:
        return False
    keys = row.keys() if hasattr(row, "keys") else ()
    if "has_summary" in keys or (isinstance(row, dict)
                                 and "has_summary" in row):
        return bool(int(_row_field(row, "has_summary") or 0))
    return int(_row_field(row, "msg_used") or 0) > 0


def is_novice(row, is_admin: bool) -> bool:
    """True while the person has not had a finished summary of his own.

    Uses the explicit `users.has_summary` signal (set when a summary is
    recorded), not `msg_used`: archive questions also spend messages now.
    Admins are never novices: they have the panel and no limits.
    """
    return not is_admin and not _has_finished_summary(row)


def menu_minimal(row, is_admin: bool) -> bool:
    """True while the main menu still hides the secondary screens.

    A new guest gets the connect path and the sample: «Лимиты», «Расписание»
    and «Последние саммари» are dead screens before the first chat/result.
    Opening the sample is the second door into the full menu — the value has
    been shown, so the rest of the service is no longer a blind choice. The
    flag is separate from `is_novice` on purpose: a guest who has seen the
    sample still has no chat history, so the add screen and the chat card keep
    the novice shape.
    """
    if is_admin:
        return False
    if int(_row_field(row or {}, "sample_seen") or 0):
        return False
    return not _has_finished_summary(row)


async def setup_menu(bot) -> None:
    """Registers the client's bot-menu button: the command list + /menu.

    Called once at startup: the default menu button opens this list, so the
    menu is one (client-placed) tap away with a clean input field. The list is
    registered per language (`setMyCommands(language_code=...)`), so the client
    shows the descriptions in the language of the user.

    A list without `language_code` is registered as well: Telegram shows it to
    every user whose language is not in `i18n.LANGS` (the client picks by its
    own language), so without it such a user would see no commands at all.
    """
    for lang in i18n.LANGS:
        await bot.set_my_commands(_commands(lang), language_code=lang)
    await bot.set_my_commands(_commands(i18n.DEFAULT_LANG))
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


def _commands(lang: str) -> list:
    """The command list as Telegram wants it, in one language."""
    return [BotCommand(command=name, description=i18n.text(lang, key))
            for name, key in MENU_COMMANDS]


def profile_signature(photo: Optional[str] = None) -> str:
    """Fingerprint of the profile this code wants Telegram to show.

    The startup writes the profile on every launch, and Telegram counts those
    writes against a flood limit: several restarts in one day earned a 20-hour
    pause. The fingerprint (every text in every language plus the avatar bytes)
    is stored after a successful write, so an unchanged profile costs no
    requests at all.
    """
    digest = hashlib.sha256()
    for key in ("profile.name", "profile.about", "profile.description"):
        for lang in (None,) + i18n.LANGS:
            text = i18n.text(lang or i18n.DEFAULT_LANG, key)
            digest.update(f"{lang or ''}\0{text}\0".encode())
    if photo and os.path.exists(photo):
        digest.update(b"photo\0")
        with open(photo, "rb") as handle:
            digest.update(handle.read())
    return digest.hexdigest()


async def setup_profile(bot, photo: Optional[str] = None) -> None:
    """Fills the bot's public profile from the catalogs (the BotFather fields).

    The texts live in `i18n` next to every other string, so they travel with
    the code: pointing `BOT_API_TOKEN` at another bot and restarting is enough
    to give that bot the same name, the same «What can this bot do?»
    description and the same profile bio. Telegram's own limits apply — name
    64, about 120, description 512 characters.

    Everything is set in `i18n.LANGS` and once more without `language_code`:
    that last one is the fallback Telegram shows to any other language, so the
    profile is never empty. The same shape `setup_menu` uses for commands.

    `photo` — optional path to the avatar; a missing file is only logged. Two
    profile fields stay manual whatever we do here: the description *picture*
    and the privacy policy link have no Bot API methods, only @BotFather.
    """
    async def _retry(call):
        """One retry after Telegram's own pause.

        A startup only sets the profile once; a `TelegramRetryAfter` used to
        leave the old wording until the next restart, and the log said only
        «profile setup failed».
        """
        try:
            return await call()
        except TelegramRetryAfter as exc:
            wait = float(getattr(exc, "retry_after", 5) or 5) + 1
            if wait > ui_const.PROFILE_MAX_WAIT:
                ev(f"bot profile: Telegram flood wait {wait:.0f}s, "
                   f"update left for the next start")
                raise
            ev(f"bot profile retry after {wait:.0f}s")
            await asyncio.sleep(wait)
            return await call()

    for lang in (None,) + i18n.LANGS:
        source = lang or i18n.DEFAULT_LANG
        await _retry(lambda: bot.set_my_name(
            name=i18n.text(source, "profile.name"), language_code=lang))
        await _retry(lambda: bot.set_my_short_description(
            short_description=i18n.text(source, "profile.about"),
            language_code=lang))
        await _retry(lambda: bot.set_my_description(
            description=i18n.text(source, "profile.description"),
            language_code=lang))
    # Read the default values back: the journal then shows what the bot
    # actually answers, not only that the calls were made. A failed read-back
    # is reported on its own line — the profile itself is already set.
    try:
        name = await bot.get_my_name()
        about = await bot.get_my_short_description()
        ev(f"bot profile verified: name={getattr(name, 'name', '')!r} "
           f"about={getattr(about, 'short_description', '')!r}")
    except Exception as exc:
        ev(f"bot profile read-back failed: {type(exc).__name__}")
    if not photo:
        return
    if not os.path.exists(photo):
        ev(f"bot profile photo skipped: {photo} not found")
        return
    await bot.set_my_profile_photo(
        photo=InputProfilePhotoStatic(photo=FSInputFile(photo)))
    ev(f"bot profile photo set: {photo}")
