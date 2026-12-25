"""Bounded in-memory dialog memory for archive questions (Task 6B).

No disk persistence: history lives in the process like the UI FSM storage and
is keyed by `(owner_id, chat_id, archive_uid)`. The archive UID changes on full
rebuild/topic change/archive recreation, so stale history is ignored even if
its in-memory entry has not expired.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass


@dataclass(frozen=True)
class DialogTurn:
    question: str
    answer: str
    created_at: float


class RagDialogStore:
    def __init__(self, *, max_turns: int = 5, ttl_min: int = 30,
                 max_keys: int = 1000, clock=None):
        self.max_turns = max(0, int(max_turns or 0))
        self.ttl_sec = max(0, int(ttl_min or 0)) * 60.0
        self.max_keys = max(1, int(max_keys or 1))
        self.clock = clock or time.monotonic
        self._items: "OrderedDict[tuple, deque]" = OrderedDict()

    def _now(self, now=None) -> float:
        return float(self.clock() if now is None else now)

    def _prune_key(self, key, now: float) -> None:
        turns = self._items.get(key)
        if turns is None:
            return
        if self.ttl_sec > 0:
            cutoff = now - self.ttl_sec
            while turns and turns[0].created_at < cutoff:
                turns.popleft()
        if not turns:
            self._items.pop(key, None)

    def _prune_all(self, now: float) -> None:
        for key in list(self._items):
            self._prune_key(key, now)

    def get(self, key, now=None) -> list:
        if self.max_turns <= 0:
            return []
        now = self._now(now)
        self._prune_key(key, now)
        turns = self._items.get(key)
        if not turns:
            return []
        self._items.move_to_end(key)
        return list(turns)

    def append(self, key, question: str, answer: str, now=None) -> None:
        if self.max_turns <= 0:
            return
        now = self._now(now)
        self._prune_all(now)
        turns = self._items.get(key)
        if turns is None:
            turns = deque()
            self._items[key] = turns
        else:
            self._items.move_to_end(key)
        turns.append(DialogTurn(str(question or ""), str(answer or ""), now))
        while len(turns) > self.max_turns:
            turns.popleft()
        while len(self._items) > self.max_keys:
            self._items.popitem(last=False)

    def clear(self, key) -> None:
        self._items.pop(key, None)

    def clear_owner(self, owner_id: int) -> None:
        owner = int(owner_id)
        for key in list(self._items):
            if key and int(key[0]) == owner:
                self._items.pop(key, None)

    def clear_chat(self, owner_id: int, chat_id: int) -> None:
        owner, chat = int(owner_id), int(chat_id)
        for key in list(self._items):
            if len(key) >= 2 and int(key[0]) == owner and int(key[1]) == chat:
                self._items.pop(key, None)


def dialog_key(owner_id: int, chat_id: int, archive_uid) -> tuple:
    return (int(owner_id), int(chat_id), str(archive_uid or ""))


async def history_for_chat(db, store: RagDialogStore, owner_id: int,
                           chat_id: int, *, now=None) -> list:
    """Current history validated against the DB archive UID (never stale)."""
    if store is None or int(store.max_turns or 0) <= 0:
        return []
    state = await db.get_rag_state(int(owner_id), int(chat_id))
    if state is None:
        return []
    try:
        uid = state["archive_uid"]
    except Exception:
        uid = getattr(state, "archive_uid", None)
    if not uid:
        return []
    return store.get(dialog_key(owner_id, chat_id, uid), now=now)


def build_search_query(question: str, conversation, *, max_chars: int = 500) -> str:
    """Retrieval query: current question plus recent user questions, capped."""
    current = str(question or "").strip()
    parts = [current] if current else []
    for turn in reversed(list(conversation or ())):
        if isinstance(turn, dict):
            q = str(turn.get("question") or "").strip()
        else:
            q = str(getattr(turn, "question", "") or "").strip()
        if q and q not in parts:
            parts.append(q)
    merged = " ".join(parts).strip()
    limit = max(1, int(max_chars or 500))
    return merged[:limit]
