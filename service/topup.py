"""The plan top-up: the campaign refills its own join queue as it is spent.

Why it exists: a plan is a finite list, and when its untried rows run out the
campaign has nothing to join while the pool of found chats still holds
thousands. Since the owner handed the choice of names over (29.11.2026) nobody
extends the file by hand: the tool appends, and the content probe — mandatory
for every chat since the same day — is what refuses a board.

**When it runs: by consumption, not by the calendar (owner's rule,
2.12.2026).** A once-a-day refill of ~30 chats was spent by two accounts within
a few hours, and they sat idle until the next midnight while the pool held
twenty thousand chats (see the report of 2.12.2026). Now the pass looks at the
QUEUE: below `outreach_topup_min` untried rows it refills, whatever the day.
`BOT_OUTREACH_TOPUP_GAP_MIN` keeps two refills from following each other (one
CSV scan is cheap, one per minute is not), and a pool that had nothing for us
is re-scanned on the old calendar beat (`BOT_OUTREACH_TOPUP_DAYS`).

What it deliberately does NOT do:

* **never creates a plan.** It extends the file the campaign is running on,
  because a rebuild is a different decision (`replace` may drop chats that are
  joined and posting). No plan file, no top-up;
* **never changes behaviour fields** of existing rows: `make_plan.py --merge`
  keeps every entry byte for byte, so no hashed row is invalidated;
* **stays quiet while there is material**: with `outreach_topup_min` untried
  rows or more it does nothing at all — no scan, no stamp;
* **costs no tokens and no Telegram requests**: the tool reads the CSV, the
  service only applies the file on its next pass.

Why a subprocess and not an import: the selection, the hashing and the
validation already live in `tools/make_plan.py` and are tested there. A second
implementation inside the service would drift from the file it writes.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from service import ops
from service.log import ev

# The `settings` key holding the DAY the pool last came up empty (MSK): the one
# case where waiting beats re-running, because the scan finds nothing again.
DAY_KEY = "outreach.topup_day"
# When the last refill attempt happened (UTC ISO). The queue is what decides to
# run; this is only the gap between two runs.
AT_KEY = "outreach.topup_at"
# How long one run may take. A CSV scan of twenty thousand rows plus the write
# is a couple of seconds; a hang must not hold the loop.
TIMEOUT_SEC = 120.0


def parse_day(raw: Optional[str]) -> Optional[date]:
    """`YYYY-MM-DD` -> date, anything else -> None (never a guess)."""
    try:
        return date.fromisoformat(str(raw or "").strip())
    except ValueError:
        return None


def parse_stamp(raw: Optional[str]) -> Optional[datetime]:
    """An ISO timestamp -> aware UTC datetime (naive reads as UTC, bad = None)."""
    try:
        moment = datetime.fromisoformat(str(raw or "").strip())
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def due(last: Optional[date], today: date, days: int) -> bool:
    """Is the top-up due? `days <= 0` means the feature is off."""
    if int(days) <= 0:
        return False
    if last is None:
        return True
    return (today - last).days >= int(days)


def plan_campaign(path: str) -> str:
    """The campaign name of the running plan, or '' when there is no plan.

    The name is not decoration: it is the import key the loop applies the file
    under, and a top-up that invented one would land the chats in another
    campaign.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError):
        return ""
    return str(plan.get("campaign") or "").strip()


def plan_size(path: str) -> int:
    """How many chats the plan file holds (0 when it cannot be read)."""
    try:
        with open(path, encoding="utf-8") as handle:
            return len(json.load(handle).get("chats") or [])
    except (OSError, ValueError):
        return 0


def pool_file(cfg) -> str:
    """The first existing file of `outreach_pool`, or ''.

    `make_plan.py` takes ONE `--input`, and the harvest (`chats_found.csv`) is
    the superset of every shortlist derived from it — so one file is enough.
    """
    for part in str(getattr(cfg, "outreach_pool", "") or "").split(","):
        name = part.strip()
        if name and os.path.isfile(name):
            return name
    return ""


def command(cfg, python: str, pool: str, campaign: str,
            exclude_path: str = "") -> list:
    """The tool call the campaign's own defaults ask for.

    The filters are the tool's defaults on purpose: they are the same ones the
    daily report counts the pool with (`service/pool.py`), so the number the
    owner reads and the number the campaign takes cannot disagree. That parity
    includes the EXCLUSION: the report subtracts every chat the service already
    has (`db.list_outreach_refs`, all campaigns), and `exclude_path` carries the
    same set into the merge. Without it the merge only skipped the chats
    already in THIS plan and refilled the campaign with chats of the previous
    one — on 2.12.2026 that put 68 chats of `pilot-ru` into `wave-2`, including
    «Технические писатели», where an admin had refused us.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    argv = [python, os.path.join(root, "tools", "make_plan.py"),
            "--input", pool,
            "--out", str(cfg.outreach_plan),
            "--campaign", campaign,
            "--merge",
            "--limit", str(int(getattr(cfg, "outreach_topup_limit", 30) or 30))]
    if exclude_path:
        argv += ["--exclude-file", exclude_path]
    return argv


def exclusion_file(rows) -> str:
    """Writes the chats the service already has to a file for `--exclude-file`.

    Returns '' when there is nothing to exclude (the tool then runs exactly as
    before). A file, not an argument: the list grows with every campaign and a
    single argv string has a hard limit (`MAX_ARG_STRLEN`, 128 KB) that a year
    of joins would reach; a file has no such ceiling.
    """
    names = set()
    for row in rows or ():
        for value in (row["ref"], row["username"]):
            name = str(value or "").strip().lstrip("@").lower()
            if name:
                names.add(name)
    if not names:
        return ""
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="chatsum-topup-exclude-",
        suffix=".txt", delete=False)
    with handle:
        handle.write("\n".join(sorted(names)) + "\n")
    return handle.name


async def _execute(argv: list, launch: Optional[Callable] = None) -> tuple:
    """`(stdout, stderr, code)`; a timeout is a failure, not a hang."""
    if launch is not None:
        return await launch(argv)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=root,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT_SEC)
    except asyncio.TimeoutError:
        proc.kill()
        return "", "timeout", 124
    return (out or b"").decode("utf-8", "replace"), \
        (err or b"").decode("utf-8", "replace"), int(proc.returncode or 0)


async def run(ops_channel, cfg, db, now: Optional[datetime] = None,
              launch: Optional[Callable] = None) -> dict:
    """One pass of the top-up; refills when the plan's material runs low.

    Called from the campaign loop once a minute. The ORDER is the point: the
    queue is asked first and the calendar only second, so a plan that is being
    spent is refilled the same day. The early returns are a settings read, a
    plan read and one query.

    `reason` names the case for the log: `enough` (material above the minimum),
    `recent` (a refill ran less than `outreach_topup_gap_min` ago), `pool_dry`
    (the pool had nothing, retried on the `outreach_topup_days` beat),
    `no_plan` / `no_pool` / `tool_failed` / `no_material`.
    """
    from main import MSK

    days = int(getattr(cfg, "outreach_topup_days", 0) or 0)
    gap_min = int(getattr(cfg, "outreach_topup_gap_min", 15) or 0)
    if days <= 0:
        # 0 keeps its old meaning: the top-up is off, the plan is extended by
        # hand only.
        return {"ran": False, "reason": "off"}
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    today = moment.astimezone(MSK).date()
    plan_path = str(cfg.outreach_plan)
    campaign = plan_campaign(plan_path)
    if not campaign:
        return {"ran": False, "reason": "no_plan"}
    pool = pool_file(cfg)
    if not pool:
        return {"ran": False, "reason": "no_pool"}
    untried = len(await db.list_outreach_targets(
        campaign=campaign, states=["new", "failed"]))
    if untried >= int(getattr(cfg, "outreach_topup_min", 10) or 0):
        # Material is the question, not the date: a plan with a queue is left
        # alone and the refill is not «consumed».
        return {"ran": False, "reason": "enough", "untried": untried}
    dry = parse_day(await db.get_setting(DAY_KEY))
    if dry is not None and not due(dry, today, days):
        return {"ran": False, "reason": "pool_dry", "untried": untried}
    last_at = parse_stamp(await db.get_setting(AT_KEY))
    if gap_min > 0 and last_at is not None:
        waited = (moment - last_at).total_seconds()
        if waited < gap_min * 60:
            return {"ran": False, "reason": "recent", "untried": untried,
                    "wait": round(gap_min * 60 - waited, 1)}
    before = plan_size(plan_path)
    # Everything the service already has, all campaigns — plus the chats the
    # owner serves himself (a schedule, a chat claimed by hand): a chat is not
    # «new material» for the campaign, and a duplicate row bypasses both the
    # admin's refusal and the «one account per chat» rule (see `command`).
    exclude_path = exclusion_file(
        await db.list_outreach_refs() + await db.personal_chat_refs())
    try:
        argv = command(cfg, sys.executable, pool, campaign, exclude_path)
        out, err, code = await _execute(argv, launch)
    finally:
        if exclude_path:
            try:
                os.remove(exclude_path)
            except OSError:
                pass
    await db.set_setting(AT_KEY, moment.isoformat())
    if code != 0:
        # «добавлять нечего» is the tool's answer for an exhausted pool, not a
        # failure: the DAY is stamped, so the twenty-thousand-row scan waits
        # for the next calendar beat instead of repeating on every minute tick.
        if "добавлять нечего" in f"{out} {err}":
            await db.set_setting(DAY_KEY, today.isoformat())
            ev(f"outreach topup: pool exhausted file={os.path.basename(pool)}")
            return {"ran": False, "reason": "no_material"}
        ev(f"outreach topup failed code={code} err={err.strip()[-200:]}")
        return {"ran": False, "reason": "tool_failed"}
    after = plan_size(plan_path)
    added = max(0, after - before)
    if not added:
        # The tool merged nothing (every candidate was excluded): remember the
        # day, or the next minute would scan the same pool again.
        await db.set_setting(DAY_KEY, today.isoformat())
        ev(f"outreach topup: nothing to add file={os.path.basename(pool)}")
        return {"ran": False, "reason": "no_material"}
    # A refill that DID work clears the «pool came up empty» mark: the pool has
    # material again, and the next time the queue runs low the scan is due.
    try:
        await db.delete_setting(DAY_KEY)
    except Exception as exc:                    # noqa: BLE001
        ev(f"outreach topup: day mark not cleared ({type(exc).__name__})")
    ev(f"outreach topup added={added} total={after} untried_before={untried} "
       f"file={os.path.basename(pool)}")
    lines = [
        "🧩 <b>План пополнен</b>",
        f"Добавлено {added} чатов, всего в плане {after}. Непробованных "
        f"было {untried} — это ниже запаса, поэтому и добрал.",
        "Имена не смотрел никто: доски отсекает проверка содержимого после "
        "вступления, отбракованные чаты выводятся автоматически.",
    ]
    try:
        await ops_channel.send("campaign", "\n".join(lines), parse_mode="HTML")
    except Exception as exc:                    # noqa: BLE001
        ev(f"outreach topup: message failed ({type(exc).__name__})")
    return {"ran": True, "added": added, "total": after}
