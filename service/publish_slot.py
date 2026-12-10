"""Publish pacing: per-account slot and the random jitter (from `service.runner`).

The anti-flood rules live here: how long one publishing account must stay
silent, and the random delay before a timed post. Re-imported by `service.runner`.
"""

from __future__ import annotations

import asyncio
import random
import time


def publish_interval(cfg, reader_key: str, scheduled: bool = False) -> float:
    """How long this account must stay silent before its next publication.

    Campaign accounts post into strangers' chats, and a burst of digests from
    one account is exactly what an anti-spam bot reads as spam: they get a
    human-sized RANDOM pause (`BOT_PUBLISH_CAMPAIGN_MIN/MAX_SEC`, 10-30 min by
    default). The owner's own account and the guest reader keep the short pause
    (`BOT_PUBLISH_MIN_INTERVAL`): the owner presses a button and expects the
    post now, and the guest reader never posts at all.

    A SCHEDULED post is the exception on purpose (owner's question,
    26.11.2026): it goes into a chat that already receives our digest, at a
    minute the owner chose, and waiting half an hour for it made a morning
    digest arrive in the afternoon. Such a post takes the short campaign pause
    (`BOT_PUBLISH_SCHEDULE_MIN/MAX_SEC`, 1-3 min) — long enough that several
    schedules due in the same minute still do not land together, short enough
    that the post is not a surprise.
    """
    keys = getattr(cfg, "campaign_keys", ()) or ()
    in_campaign = reader_key in keys
    if scheduled and in_campaign:
        # Only a CAMPAIGN account is slowed down by the long pause in the first
        # place; the owner's own account keeps its three seconds either way.
        low = float(getattr(cfg, "publish_schedule_min_sec", 0) or 0)
        high = float(getattr(cfg, "publish_schedule_max_sec", 0) or 0)
        if high >= low > 0:
            return random.uniform(low, high)
        if max(low, high) > 0:
            return max(low, high)
    if not in_campaign:
        return float(getattr(cfg, "publish_min_interval", 0.0) or 0.0)
    low = float(getattr(cfg, "publish_campaign_min_sec", 0) or 0)
    high = float(getattr(cfg, "publish_campaign_max_sec", 0) or 0)
    if high > low > 0:
        return random.uniform(low, high)
    return max(low, high)


def publish_jitter(cfg) -> float:
    """A random pause before a TIMED publication, in seconds.

    Why: a digest that lands at 07:00:03 every day is what an anti-spam bot
    reads as a machine. The scheduled minute stays the moment the run starts;
    the copy into the chat goes out up to `BOT_PUBLISH_JITTER_SEC` later (5
    minutes by default), and the delay is drawn anew for every post — two days
    never repeat the same second. 0 switches the pause off.
    """
    span = float(getattr(cfg, "publish_jitter_sec", 0.0) or 0.0)
    if span <= 0:
        return 0.0
    return random.uniform(0.0, span)


async def _publish_slot(reader_key: str, min_interval: float,
                        state) -> None:
    """Waits until this publishing account may post again (non-blocking wait).

    By the time it runs the summary slot (`ACTIVE_SUMMARIES`) and the global
    semaphore are already released, so `asyncio.sleep` frees the loop for
    everyone else — other users and this user's next summary are unaffected.
    `state` is the runner's `RunnerState` (the per-account locks live there),
    handed in by the caller so the one process-wide object is used.
    """
    interval = float(min_interval or 0)
    if interval <= 0:
        return
    lock = state.publish_locks.get(reader_key)
    if lock is None:
        lock = state.publish_locks[reader_key] = asyncio.Lock()
    async with lock:
        wait = interval - (time.monotonic() - state.publish_last.get(reader_key, 0.0))
        if wait > 0:
            await asyncio.sleep(wait)
        state.publish_last[reader_key] = time.monotonic()
