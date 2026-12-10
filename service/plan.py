"""Campaign plan files: parse and validate (pure, no IO).

A plan file is the input of one outreach campaign — see `docs/chat_select.md`. It is
JSON, version 1: a small `meta` block plus one entry per chat, each carrying the
settings the bot needs (cadence, window, publish switch). The file is generated
by a tool, never typed by hand, and the bot never reads it at run time: an
import materialises it into the DB (docs/chat_select.md, "Three roles").

Two rules make it safe:

* the file describes BEHAVIOUR through a small, closed set of keys, and an
  unknown key is refused — a typo must fail loudly, not silently drop a
  thousand chats (the same stance as `payments.parse_packages`);
* every problem is collected before raising, so one import tells the operator
  everything wrong with the file instead of only the first line.

Nothing here touches the database, the network or the configuration.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from service import refs
from service.scheduler import parse_limit

PLAN_VERSION = 1

PUBLISH_FORMATS = ("rich", "md", "html", "telegraph")
JOIN_MODES = ("auto", "skip")

# An invite hash is what follows `+` or `joinchat/`, and it uses the same
# character set `service.refs` uses to spot an invite inside free text.
# `parse_chat_ref` is deliberately lenient; a plan file is not: a malformed hash
# would enter the base as a chat that can never be joined.
INVITE_HASH_RE = re.compile(r"[A-Za-z0-9_-]{4,}")

# Fields that define a chat's behaviour. `spec_hash` is computed over exactly
# these, so a re-import updates a chat only when its behaviour changed: a new
# title or a refreshed member count is display data and must not count as one.
#
# `topics` was added when forums stopped being skipped. Plans written before
# that carry a `spec_hash` computed without it, and refusing a thousand rows
# because of one new default would stop a running campaign: a declared hash is
# therefore accepted when it matches EITHER the current field set or the one
# from before `topics` (see `_parse_chat`). The bridge only reads old files.
SPEC_FIELDS = ("ref", "chat_id", "interval_hours", "period", "first_period",
               "max_messages", "publish", "publish_format", "join", "topics")
LEGACY_SPEC_FIELDS = tuple(name for name in SPEC_FIELDS if name != "topics")
DEFAULT_FIELDS = SPEC_FIELDS
META_FIELDS = ("version", "campaign", "created_at", "tool", "account",
               "replace", "defaults", "chats")
# Everything a chat entry may carry: the settings above plus display data the
# bot stores but never acts on (docs/chat_select.md).
CHAT_FIELDS = SPEC_FIELDS + ("username", "title", "language", "cluster",
                             "participants", "online_ratio", "priority",
                             "notes", "spec_hash")

# Applied to every chat that overrides nothing. `first_period` empty means
# "same as `period`": a file that names neither a showcase window nor a
# steady-state one gets the steady-state window for its first post too.
FALLBACK = {
    "period": "24h",
    "first_period": None,
    "interval_hours": 24,
    "max_messages": None,
    "publish": True,
    "publish_format": "rich",
    "join": "auto",
    # A forum is a supergroup with topics: its messages belong to threads, so
    # one digest for the whole feed would mix unrelated discussions and a post
    # without a topic would land in «General». 1 means "serve its liveliest
    # topic"; 0 means "skip forums" (the pre-forum behaviour). See
    # docs/chat_select.md.
    "topics": 1,
}

# What `topics` may say today. One topic at a time is the decided scope: each
# topic is a separate digest and a separate post, so N topics would multiply
# both the cost and the chat's exposure. A value outside this set is refused
# loudly instead of being silently clamped.
TOPIC_CHOICES = (0, 1)


class PlanError(ValueError):
    """A plan file with one or more problems; `.problems` lists them all."""

    def __init__(self, problems: List[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class ChatTarget:
    """One chat of a plan, with every setting already resolved."""

    ref: str                 # as written in the file (trimmed)
    kind: str                # 'username' | 'invite'
    username: str            # bare lower-case name; '' for an invite
    chat_id: Optional[int]   # marked id (-100... / -id), when the file knows it
    interval_hours: float
    period: str
    first_period: str
    max_messages: Optional[int]
    publish: bool
    publish_format: str
    join: str
    spec_hash: str
    # Forums only: 1 = serve the liveliest topic, 0 = skip the chat.
    topics: int = 1
    # Display data: stored, never acted on.
    title: str = ""
    language: str = ""
    cluster: str = ""
    participants: Optional[int] = None
    online_ratio: Optional[float] = None
    priority: str = ""
    notes: str = ""
    # The chat's identity inside a campaign ('@name' or '+hash'): the DB key of
    # a target, since a plan file usually carries a username and no id yet.
    identity: str = ""


@dataclass(frozen=True)
class Plan:
    """A validated plan file."""

    campaign: str
    created_at: str
    account: str
    replace: bool
    tool: Dict[str, Any]
    chats: List[ChatTarget] = field(default_factory=list)
    collapsed: int = 0       # duplicate entries merged into an earlier one


def chat_spec_hash(fields: Dict[str, Any],
                   names=SPEC_FIELDS) -> str:
    """Stable hash of a chat's plan fields (nothing else).

    Key order never matters, display-only data is excluded, and the ref is
    normalised (`@Name` and `t.me/name` hash alike), so re-importing the same
    plan yields the same hash — that is what makes an import idempotent.
    `names` lets the parser recognise a hash written before `topics` existed;
    the tool always hashes the current set.
    """
    payload = {name: fields.get(name) for name in names}
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def parse_plan(raw: Any) -> Plan:
    """Parses a plan file (a dict, a JSON string or JSON bytes).

    Raises `PlanError` listing every problem found. Returns a `Plan` otherwise.
    """
    problems: List[str] = []
    data = _as_mapping(raw, problems)
    if data is None:
        raise PlanError(problems)

    _unknown_keys("plan", data, META_FIELDS, problems)

    version = data.get("version")
    if version != PLAN_VERSION:
        problems.append(f"plan.version: expected {PLAN_VERSION}, got {version!r}")

    campaign = _text("plan.campaign", data.get("campaign"), problems,
                     required=True)
    created_at = _text("plan.created_at", data.get("created_at"), problems)
    account = _text("plan.account", data.get("account"), problems)

    replace = data.get("replace", False)
    if not isinstance(replace, bool):
        problems.append("plan.replace: expected true or false, "
                        f"got {replace!r}")
        replace = False

    tool = data.get("tool") or {}
    if not isinstance(tool, dict):
        problems.append("plan.tool: expected an object, "
                        f"got {type(tool).__name__}")
        tool = {}

    defaults = _parse_defaults(data.get("defaults"), problems)

    chats_raw = data.get("chats")
    if not isinstance(chats_raw, list) or not chats_raw:
        problems.append("plan.chats: expected a non-empty list")
        chats_raw = []

    chats: List[ChatTarget] = []
    index_of: Dict[Any, int] = {}
    collapsed = 0
    for position, entry in enumerate(chats_raw):
        target = _parse_chat(entry, f"plan.chats[{position}]", defaults,
                             problems)
        if target is None:
            continue
        key = target.chat_id if target.chat_id is not None else target.username
        if key in index_of:
            # Last one wins: the file is generated, so a repeat is a merge, not
            # an intention to post twice.
            collapsed += 1
            chats[index_of[key]] = target
            continue
        index_of[key] = len(chats)
        chats.append(target)

    if problems:
        raise PlanError(problems)
    return Plan(campaign=campaign, created_at=created_at, account=account,
                replace=replace, tool=tool, chats=chats, collapsed=collapsed)


# ── internals ────────────────────────────────────────────────────────────────

def _as_mapping(raw: Any, problems: List[str]) -> Optional[Dict[str, Any]]:
    """The plan as a mapping: from a dict, a JSON string or JSON bytes."""
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            raw = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            problems.append(f"plan: not valid JSON ({exc})")
            return None
    if not isinstance(raw, dict):
        problems.append("plan: expected a JSON object at the top level, "
                        f"got {type(raw).__name__}")
        return None
    return raw


def _unknown_keys(label: str, data: Dict[str, Any], allowed, problems) -> None:
    for key in data:
        if key not in allowed:
            problems.append(f"{label}.{key}: unknown key (allowed: "
                            f"{', '.join(sorted(allowed))})")


def _text(label: str, value: Any, problems: List[str],
          required: bool = False) -> str:
    if value is None or value == "":
        if required:
            problems.append(f"{label}: required, got {value!r}")
        return ""
    if not isinstance(value, str):
        problems.append(f"{label}: expected text, got {value!r}")
        return ""
    value = value.strip()
    if required and not value:
        problems.append(f"{label}: required, got an empty string")
    return value


def _free_text(value: Any) -> str:
    """Display-only text: never a reason to refuse a whole file."""
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _parse_defaults(raw: Any, problems: List[str]) -> Dict[str, Any]:
    defaults = dict(FALLBACK)
    if raw is None:
        return defaults
    if not isinstance(raw, dict):
        problems.append("plan.defaults: expected an object, "
                        f"got {type(raw).__name__}")
        return defaults
    _unknown_keys("plan.defaults", raw, DEFAULT_FIELDS, problems)
    checked = _validate_settings("plan.defaults", {**defaults, **raw}, problems)
    return checked if checked is not None else defaults


def _parse_chat(entry: Any, label: str, defaults: Dict[str, Any],
                problems: List[str]) -> Optional[ChatTarget]:
    if not isinstance(entry, dict):
        problems.append(f"{label}: expected an object, "
                        f"got {type(entry).__name__}")
        return None
    _unknown_keys(label, entry, CHAT_FIELDS, problems)

    ref_text = entry.get("ref")
    parsed = refs.parse_chat_ref(ref_text) if isinstance(ref_text, str) else None
    if parsed is None:
        problems.append(f"{label}.ref: not a public @name, a t.me/name or an "
                        f"invite link, got {ref_text!r}")
    elif parsed.kind == "invite" and not INVITE_HASH_RE.fullmatch(parsed.value):
        problems.append(f"{label}.ref: not a usable invite hash, "
                        f"got {ref_text!r}")
        parsed = None
    kind = parsed.kind if parsed else ""
    username = parsed.value if (parsed and parsed.kind == "username") else ""

    chat_id = entry.get("chat_id")
    if chat_id is not None and (isinstance(chat_id, bool)
                                or not isinstance(chat_id, int)
                                or chat_id >= 0):
        # A marked id is always negative (engine.peer_id); a positive number is
        # the classic PeerUser bug and must never reach the DB.
        problems.append(f"{label}.chat_id: expected a marked (negative) id, "
                        f"got {chat_id!r}")
        chat_id = None

    settings = _validate_settings(label, {**defaults, **entry}, problems)
    if settings is None:
        return None

    identity = (f"@{username}" if username
                else f"+{parsed.value}" if parsed else "")
    digest = chat_spec_hash({**settings, "ref": identity, "chat_id": chat_id})
    # A file written before `topics` (or one edited by hand with the old
    # hash) still describes the same behaviour: accept its legacy digest
    # instead of refusing the whole campaign over a new default.
    legacy_digest = chat_spec_hash({**settings, "ref": identity,
                                    "chat_id": chat_id},
                                   names=LEGACY_SPEC_FIELDS)

    declared = entry.get("spec_hash")
    if declared is not None:
        if (not isinstance(declared, str)
                or declared not in (digest, legacy_digest)):
            # The tool and this module disagree about what defines a chat's
            # plan: silently accepting it would make re-imports unpredictable.
            problems.append(f"{label}.spec_hash: {declared!r} does not match "
                            f"the plan fields ({digest})")

    return ChatTarget(
        ref=ref_text.strip() if isinstance(ref_text, str) else "",
        kind=kind, username=username, chat_id=chat_id,
        interval_hours=settings["interval_hours"],
        period=settings["period"], first_period=settings["first_period"],
        max_messages=settings["max_messages"], publish=settings["publish"],
        publish_format=settings["publish_format"], join=settings["join"],
        spec_hash=digest, topics=settings["topics"], identity=identity,
        title=_free_text(entry.get("title")),
        language=_free_text(entry.get("language")),
        cluster=_free_text(entry.get("cluster")),
        participants=_optional_int(entry.get("participants")),
        online_ratio=_optional_float(entry.get("online_ratio")),
        priority=_free_text(entry.get("priority")),
        notes=_free_text(entry.get("notes")),
    )


def _validate_settings(label: str, merged: Dict[str, Any],
                       problems: List[str]) -> Optional[Dict[str, Any]]:
    """Validates the settings of one chat (or of the defaults block)."""
    ok = True

    interval = _number(merged.get("interval_hours"))
    if interval is None or interval <= 0:
        problems.append(f"{label}.interval_hours: expected a number greater "
                        f"than 0, got {merged.get('interval_hours')!r}")
        ok = False

    period = merged.get("period")
    if not isinstance(period, str) or parse_limit(period) is None:
        problems.append(f"{label}.period: not a period this service knows "
                        f"(24h, 1d, 3h, 600-800, 200), got {period!r}")
        ok = False
        period = str(period or "")

    first_period = merged.get("first_period")
    if first_period in (None, ""):
        first_period = period
    elif not isinstance(first_period, str) or parse_limit(first_period) is None:
        problems.append(f"{label}.first_period: not a period this service "
                        f"knows, got {first_period!r}")
        ok = False
        first_period = period

    cap = merged.get("max_messages")
    if cap in (None, "", 0):
        # 0 (or nothing) means "no cap": a stated ceiling of zero messages
        # would make every summary empty.
        cap = None
    elif (isinstance(cap, bool) or not isinstance(cap, int) or cap < 0):
        problems.append(f"{label}.max_messages: expected a whole number "
                        f"greater than 0, got {cap!r}")
        ok = False
        cap = None

    publish = merged.get("publish")
    if not isinstance(publish, bool):
        problems.append(f"{label}.publish: expected true or false, "
                        f"got {publish!r}")
        ok = False
        publish = bool(publish)

    publish_format = merged.get("publish_format")
    if publish_format not in PUBLISH_FORMATS:
        problems.append(f"{label}.publish_format: expected one of "
                        f"{', '.join(PUBLISH_FORMATS)}, got {publish_format!r}")
        ok = False
        publish_format = PUBLISH_FORMATS[0]

    join = merged.get("join")
    if join not in JOIN_MODES:
        problems.append(f"{label}.join: expected one of "
                        f"{', '.join(JOIN_MODES)}, got {join!r}")
        ok = False
        join = JOIN_MODES[0]

    topics = merged.get("topics", FALLBACK["topics"])
    if (isinstance(topics, bool) or not isinstance(topics, int)
            or topics not in TOPIC_CHOICES):
        problems.append(f"{label}.topics: expected "
                        f"{' or '.join(str(v) for v in TOPIC_CHOICES)} "
                        f"(0 = skip forums, 1 = serve the liveliest topic), "
                        f"got {topics!r}")
        ok = False
        topics = FALLBACK["topics"]

    if not ok:
        return None
    return {"interval_hours": float(interval), "period": period.strip(),
            "first_period": first_period.strip(), "max_messages": cap,
            "publish": publish, "publish_format": publish_format, "join": join,
            "topics": int(topics)}


def _optional_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def _optional_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
