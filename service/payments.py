"""Telegram Stars top-up: package catalog, invoice payloads and the terms seam.

Telegram requires that digital goods and services sold to users of its apps be
paid for exclusively in Telegram Stars: `currency="XTR"`, an empty
`provider_token` and exactly one entry in `prices`
(https://core.telegram.org/bots/payments-stars; Bot Platform Developer Terms
§6.2). This module is the network-free half of that flow — the package catalog
(messages bought for whole Stars), the invoice payload codec and the terms
text. The Bot API calls (`sendInvoice`, `answerPreCheckoutQuery`,
`refundStarPayment`) and the DB writes stay in `service.ui` / `service.db`.

The rate is `messages_per_star` (default 100); a package is valid only when its
message count is a positive multiple of the rate and its price equals
`messages // rate`. Messages are the only currency: a summary charges what it
analysed, and sending it into its own chat refunds a share of that charge, so no
fractional Stars are ever needed.
"""

from __future__ import annotations

import os
from typing import NamedTuple, Optional

from service.htmlsafe import escape_html
from service.i18n import current_lang, t

_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Rate and default catalog. The catalog lives in the tracked BOT_CONFIG.txt
# (BOT_STARS_PACKAGES), so the owner edits prices without touching code.
DEFAULT_MESSAGES_PER_STAR = 100
DEFAULT_PACKAGES = "100:1,500:5,1000:10"

# Invoice payload namespace. Telegram hands the payload back verbatim in
# `pre_checkout_query` and `successful_payment`; the charge is never credited
# from the payload alone, it is re-checked against the catalog (see ui).
PAYLOAD_PREFIX = "topup"

# Where Stars themselves are bought. Telegram's own terms name the routes
# (https://telegram.org/tos/stars, §2): in-app purchase in the iOS/Android apps,
# or @PremiumBot on the direct Android build, Web and Desktop. The bot here is
# only the SELLER of messages — it takes a Stars invoice and never a payment
# method, so the buyer needs a door to the place the balance comes from.
# `@PremiumBot` is the official account Telegram links to in those terms
# (https://t.me/premiumbot); the link is a plain username URL, so it opens the
# real bot and cannot be spoofed by a lookalike name.
STARS_SHOP_URL = "https://t.me/PremiumBot"

# Terms & Conditions shown by /terms and before a purchase (Bot Platform
# Developer Terms §6.2: the buyer must be able to read the terms easily and
# confirm agreement before paying). Tracked next to the other text files.
TERMS_FILE = os.path.join(_REPO_DIR, "TERMS.txt")


def terms_file_path() -> str:
    """Live TERMS.txt, its tracked example, or a `CHATSUM_TERMS_FILE` override."""
    override = os.environ.get("CHATSUM_TERMS_FILE")
    if override:
        return override
    if os.path.isfile(TERMS_FILE):
        return TERMS_FILE
    example = TERMS_FILE + ".example"
    if os.path.isfile(example):
        return example
    return TERMS_FILE


class Package(NamedTuple):
    """One purchasable top-up: `messages` granted for `stars` Telegram Stars."""
    messages: int
    stars: int


def parse_packages(raw: str,
                   messages_per_star: int = DEFAULT_MESSAGES_PER_STAR) -> tuple:
    """`100:1,500:5` -> (Package(100, 1), Package(500, 5)).

    A malformed or inconsistent entry is a configuration error and raises: a
    typo in a tracked price list must fail loudly, not silently drop a package.
    The list is deduplicated by message count, order preserved.
    """
    rate = max(1, int(messages_per_star or 1))
    packages, seen = [], set()
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            messages_text, stars_text = chunk.split(":", 1)
            messages, stars = int(messages_text), int(stars_text)
        except ValueError as exc:
            raise ValueError(
                f"BOT_STARS_PACKAGES: ожидалось «сообщения:звёзды», "
                f"получено {chunk!r}") from exc
        if messages <= 0 or stars <= 0:
            raise ValueError(
                f"BOT_STARS_PACKAGES: значения должны быть больше нуля, "
                f"получено {chunk!r}")
        if messages % rate != 0 or stars != messages // rate:
            raise ValueError(
                f"BOT_STARS_PACKAGES: {chunk!r} не сходится с курсом "
                f"{rate} сообщений за 1 звезду")
        if messages in seen:
            continue
        seen.add(messages)
        packages.append(Package(messages, stars))
    if not packages:
        raise ValueError("BOT_STARS_PACKAGES: список пакетов пуст")
    return tuple(packages)


def find_package(packages, messages) -> Optional[Package]:
    """The catalog package with this message count, or None."""
    try:
        wanted = int(messages)
    except (TypeError, ValueError):
        return None
    return next((p for p in packages if p.messages == wanted), None)


def payload_encode(user_id: int, messages: int, stars: int) -> str:
    """Bot-side invoice payload (<=128 bytes, never shown to the user)."""
    return f"{PAYLOAD_PREFIX}:{int(user_id)}:{int(messages)}:{int(stars)}"


def payload_decode(raw: str) -> Optional[dict]:
    """Parses a payload back, or None when it is foreign or malformed."""
    parts = (raw or "").split(":")
    if len(parts) != 4 or parts[0] != PAYLOAD_PREFIX:
        return None
    try:
        user_id, messages, stars = int(parts[1]), int(parts[2]), int(parts[3])
    except ValueError:
        return None
    if user_id <= 0 or messages <= 0 or stars <= 0:
        return None
    return {"user_id": user_id, "messages": messages, "stars": stars}


def price_label(messages: int) -> str:
    """LabeledPrice label: a name for the single Stars price item (<=32)."""
    return t("pay.price_label", messages=int(messages))


def invoice_title(messages: int) -> str:
    """Invoice product name (Telegram limit: 1-32 characters)."""
    return t("pay.invoice_title", messages=int(messages))


def invoice_description(messages: int, stars: int) -> str:
    """Invoice description (Telegram limit: 1-255 characters).

    It names only what the buyer gets: messages. Publications are not charged
    (sending a summary into its own chat is refunded instead), so there is no
    publication count to promise.
    """
    return t("pay.invoice_description", messages=int(messages),
             stars=int(stars))


def _plural(n: int, one: str, few: str, many: str) -> str:
    value = abs(int(n)) % 100
    if 11 <= value <= 14:
        return many
    value %= 10
    if value == 1:
        return one
    if 2 <= value <= 4:
        return few
    return many


def _plural_en(n: int, one: str, other: str) -> str:
    """English plural rule: the singular form only for exactly one."""
    return one if abs(int(n)) == 1 else other


def _count_word(n: int, base: str) -> str:
    """The right word form for `n`; wordings live under `base_*` in the catalog."""
    if current_lang() == "ru":
        return _plural(n, t(base + "_one"), t(base + "_few"), t(base + "_many"))
    return _plural_en(n, t(base + "_one"), t(base + "_many"))


def terms_text(share_percent: int = None, share_per_day: int = None) -> str:
    """The Terms & Conditions text (tracked TERMS.txt), or a safe fallback.

    The refund terms are a setting (`BOT_SHARE_BONUS_PERCENT` /
    `..._PER_DAY`), so the file carries placeholders and the values are
    substituted here: the conditions must state the numbers a buyer is charged
    by, and a hard-coded copy would drift the moment the setting changes.
    `str.replace` and not `format`: the owner's wording may contain braces.
    """
    try:
        with open(terms_file_path(), encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return t("pay.terms_fallback")
    if not text:
        return t("pay.terms_fallback")
    if share_percent is not None:
        text = text.replace("{share_percent}", str(int(share_percent)))
    if share_per_day is not None:
        text = text.replace("{share_per_day}", str(int(share_per_day)))
    return text


def support_text(contact: str = "") -> str:
    """`/paysupport` body: how to get help with a purchase.

    Bot Platform Developer Terms §6.2.1 require every bot to answer
    `/paysupport` and to state that Telegram support does not handle purchases
    made in the bot.
    """
    lines = [
        t("pay.support_title"),
        "",
        t("pay.support_body"),
    ]
    if contact:
        lines.append(t("pay.support_contact", contact=escape_html(contact)))
    lines += [
        "",
        t("pay.support_note"),
        t("pay.support_footer"),
    ]
    return "\n".join(lines)
