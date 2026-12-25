"""Outreach campaigns: public facade for the split campaign modules.

The implementation lives in `outreach_plan` (plan sync, manual list/CSV),
`outreach_probe` (probes, rescans, notices), `outreach_joins` (join, leave,
presence, pacing), `outreach_dispatch` (campaign tick, dispatch, report) and
`outreach_common` (clock, runtime settings, per-process state). This module
re-exports every name so existing callers and tests keep importing
`service.outreach`.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import random
import re
import time
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import main
from telethon import functions
from telethon.tl import types as tl_types
from service import (alerts, engine, ops, plan as plan_mod, probe, publish,
                     quota, refs, restriction)
from service import runner
from service.scheduler import parse_limit
from service.htmlsafe import escape_html
from service.outreach_report import (message_link, reply_line,  # noqa: F401
                                    _report_note_parts, joined_block, _row_value,
                                    _chat_name, _probe_snapshot, report_plan,
                                    _gone_line, joined_report_messages)
from service.log import ev

from service.outreach_common import (
    now_stamp, due_stamp, hours_since, DEFAULT_WINDOW, _FLOOD_RE,
    flood_seconds, first_post_pause, PAUSE_KEY, paused, set_paused,
    RuntimeSetting, JOIN_MIN_KEY, JOIN_MAX_KEY, FIRST_POST_MIN_KEY,
    FIRST_POST_MAX_KEY, PLAN_CAP_KEY, _DAY_SEC, SETTINGS, SETTINGS_BY_KEY,
    SETTING_PAIRS, CampaignState, _INPUT_UNITS, _INPUT_RE, parse_setting,
    parse_setting_input, load_runtime, runtime_setting, _seconds,
    plan_cap_default, window_size, check_hours,
)

from service.outreach_probe import (
    VERIFY_FIRST_DELAY_SEC, VERIFY_RETRY_SEC, VERIFY_GIVE_UP_HOURS,
    VERIFY_NOTICE_SEC, VERIFY_NOTICE_LIST_MAX, verify_window_hours,
    VERIFY_LOOK_HOURS, GATE, LEFT, GATE_RECHECK_HOURS, GATE_LOOK_HOURS,
    GATE_UNKNOWN_HOURS, gate_window_hours, ENTITY_GIVE_UP_ATTEMPTS,
    ENTITY_TERMINAL_CLASSES, BLOCKED_RECHECK_HOURS, RECOVERABLE_BLOCK_ERRORS,
    ANTISPAM_STOP, recoverable_block, UNSUITABLE_VERDICTS, PROBE_SAMPLE,
    PROBE_MAX_TOKENS, PROBE_TIMEOUT_SEC, SCORE_MAX_TOKENS, FORUM_TOPICS_PAGE,
    TOPIC_SCAN, TOPIC_PICK, TOPIC_PICK_SAMPLE, TOPIC_MIN_VOLUME,
    TOPIC_NONE_GIVE_UP_HOURS, TOPIC_NAME_BLOCK, TOPICS_RESCAN_KEY,
    TOPICS_RESCAN_FILE, TOPICS_RESCAN_COLUMNS, PROBE_RESCAN_KEY,
    PROBE_RESCAN_FILE, PROBE_RESCAN_COLUMNS, PROBE_NO_ANSWER,
    PROBE_REASK_KEY, PROBE_REASK_MAX, PROBE_REASK_PAUSE_HOURS, TOPIC_OK,
    TOPIC_NONE, TOPIC_CHAT, TOPIC_FAILED, PERMANENT_RESOLVE_CODES, ask_model,
    probe_asker, probe_chat, forum_topic_list, liveliest_topic, topic_volume,
    topic_name_blocked, choose_forum_topic, pick_topic, _rescan_done,
    _rescan_append, RESCAN_LOOKUP_TRIES, rescan_message, topics_rescan_tick,
    reprobe_message, probe_rescan_tick, _reask_book, probe_reask_tick,
    GATE_BOT_MARKERS, read_chat_contacts, verify_target, daily_look,
    gate_look, target_reader, score_tick, contacts_tick, verify_tick,
    REPLIES_INTERVAL_SEC, REPLIES_FRESH_SEC, REPLIES_FRESH_HOURS,
    REPLIES_PER_PASS, REPLIES_MAX_AGE_DAYS, REPLIES_SAMPLE,
    REPLIES_TOPIC_SAMPLE, REPLIES_GROUP_SAMPLE, REPLIES_TEXT_MAX,
    _forum_replies, _note_mute, replies_tick, _verify_rich, verify_notice,
    GATE_NOTICE_KEY, GATE_NOTICE_SET_KEY, GATE_NOTICE_PAGE,
    GATE_NOTICE_PAGES, GATE_NOTICE_REMIND_DAYS, gate_notice, _gate_rich,
    _gate_pages, JOINED_REPORT_KEY, JOINED_REPORT_WEEK_KEY,
    JOINED_REPORT_SEEN_KEY, joined_report_tick,
)

from service.outreach_plan import (
    PLAN_FILE_MAX_BYTES, MANUAL_STATES, HUMAN_STATES, MANUAL_COLUMNS,
    file_digest, read_plan_file, target_row, sync_plan, apply_plan_file,
    LEGACY_FORUM_NOTE, revive_legacy_forums, summarize, manual_link,
    manual_action, manual_rows, _write_csv, write_manual, _rows_signature,
)

from service.outreach_joins import (
    JOIN_RETRY_HOURS, LEAVE_PAUSE_MIN_SEC, LEAVE_PAUSE_MAX_SEC, leave_pause,
    _LEAVE_DONE, leave_chat, leave_tick, PRESENCE_CHECK_HOURS,
    PRESENCE_PER_PASS, presence_tick, chats_presence_tick, _notify_chat_left,
    promote_pending, join_target, pick_join_account, join_account_for,
    join_tick, JOIN_PAUSE_HOURS, JOIN_PAUSE_KEY, _still_ahead, _msk_short,
    first_join_wait, joins_paused, pause_joins, join_pause, arm_join_pace,
    seed_join_pace,
)

from service.outreach_dispatch import (
    RUN_RETRY_HOURS, campaign_tick, count_new, dispatch_target,
    dispatch_tick, REPORT_COLUMNS, topic_cell, report_rows, report_summary,
    write_report,
)
