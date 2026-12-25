"""SQLite schema for the bot service.

Kept apart from `service/db.py` on purpose: the DDL is data, and it is read on
connect and by backup restore; the queries live in the Database facade. The
schema is re-exported by `service.db` so existing importers do not change.
"""

SCHEMA = """
PRAGMA journal_mode=WAL;
-- Explicit busy-timeout policy for every connection sharing this file
-- (background RAG queue + UI writers): SQLITE_BUSY_TIMEOUT_MS = 10000 in
-- `service/db_common.py`; applied right after connect, before this schema.
-- This VPS runs on an HDD, where a WAL commit with the default
-- `synchronous=FULL` pays an fsync each (measured on the production disk:
-- 4.4 ms -> 0.1 ms with NORMAL). Durability trade-off accepted by the owner:
-- a power loss or kernel panic can drop the last seconds of committed writes,
-- but the DB stays consistent. Fine for quotas / usage / seen flags.
PRAGMA synchronous=NORMAL;
-- SQLite temp tables and sorts stay in RAM instead of temp files on the HDD.
PRAGMA temp_store=MEMORY;

CREATE TABLE IF NOT EXISTS users (
  tg_user_id  INTEGER PRIMARY KEY,
  username    TEXT,
  -- The human name Telegram gives ("Иван Петров"). Many guests have no
  -- @username at all, so the id alone named them in «Гости», «Переписка» and
  -- the alerts — the owner asked for a name instead (07.12.2026). Refreshed on
  -- every `upsert_user`; NULL only while it was never seen.
  display_name TEXT,
  plan        TEXT NOT NULL DEFAULT 'quota',  -- 'quota' | 'active' | 'blocked'
  msg_limit   INTEGER NOT NULL DEFAULT 0,     -- messages granted (budget)
  msg_used    INTEGER NOT NULL DEFAULT 0,     -- messages analysed, on success
  pub_used    INTEGER NOT NULL DEFAULT 0,     -- legacy: no longer written
  is_admin    INTEGER NOT NULL DEFAULT 0,
  sample_seen INTEGER NOT NULL DEFAULT 0,     -- the sample summary was opened
  -- Explicit «has a finished summary» signal for onboarding: msg_used also
  -- grows on archive questions, so it no longer means «has seen a summary».
  has_summary INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
  code       TEXT PRIMARY KEY,
  created_by INTEGER NOT NULL,
  max_uses   INTEGER NOT NULL DEFAULT 1,
  uses       INTEGER NOT NULL DEFAULT 0,
  expires_at TEXT,
  created_at TEXT NOT NULL
);

-- Chats the user wants summaries about, addressed by Telegram chat_id so
-- public and private chats work alike; `username` is a convenience and is
-- NULL for private chats. No membership state here: it belongs to a reader
-- account (stage-2). `publish_source` is the per-chat
-- «Публиковать в исходном чате» switch (UI: the schedule's edit menu): a
-- SCHEDULED summary of this chat is posted into it as well. One-off summaries
-- use the one-shot button on the period screen instead — nothing is stored.
-- `campaign` marks a row that belongs to an outreach campaign (docs/chat_select.md):
-- the run path and the publication treat it like any other chat, while the
-- personal screens hide it (`list_chats`), so a thousand targets never become
-- a thousand buttons in one message.
CREATE TABLE IF NOT EXISTS chats (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id       INTEGER NOT NULL,
  chat_id        INTEGER NOT NULL,
  username       TEXT,
  campaign       TEXT,
  publish_source INTEGER NOT NULL DEFAULT 0,
  -- The reader ACCOUNT that serves this chat (a key from READERS.txt). Guests'
  -- chats are read by the guest-reader slot, campaign mirrors by the campaign
  -- account that joined them; an empty value means «not pinned» and falls back
  -- to the owner's own reader (`engine.reader_key`), which is what every row
  -- written before the pool means.
  reader         TEXT NOT NULL DEFAULT '',
  -- Id of the newest summary the owner has opened for this chat («История
  -- саммари» / карточка). A newer summary makes the chat's list badge (🔥)
  -- appear: the bot cannot know whether a delivered message was read, so
  -- "new" means "created since the chat was last opened".
  seen_summary_id INTEGER NOT NULL DEFAULT 0,
  -- The forum topic this chat is read from and posted into: the id of the
  -- topic's ROOT message (what Telethon takes as `reply_to`), never
  -- `ForumTopic.top_message`. NULL means the whole chat — the mixed feed of a
  -- forum, which is what every row written before the topic existed means.
  topic_id       INTEGER,
  topic_title    TEXT,
  -- When the account was found OUTSIDE this chat by the presence sweep, and
  -- the exit was ours (`has_left`, not a kick): the owner left by hand, usually
  -- because the chat's admins asked him to. The run path refuses such a chat and
  -- the publication switch is turned off with it — a promise to the admins is
  -- worth more than one more digest (26.11.2026). NULL = «we are inside».
  left_at        TEXT,
  added_at       TEXT NOT NULL,
  UNIQUE(owner_id, chat_id)
);

-- Membership is per reader account ('admin' | 'guest' | 'u<tg_user_id>' for a
-- personal reader from USER_READERS), shared by all owners of that reader.
-- Keyed by Telegram chat_id (private chats have no username);
-- joins are counted per reader.
CREATE TABLE IF NOT EXISTS memberships (
  reader      TEXT NOT NULL,
  chat_id     INTEGER NOT NULL,
  username    TEXT,
  title       TEXT,
  join_state  TEXT NOT NULL DEFAULT 'unknown',
  joined_at   TEXT,
  -- Waiting for the chat's admins: `pending_since` starts the give-up clock
  -- (`membership.GIVE_UP_HOURS`), `attempts` drives the growing delay between
  -- re-checks (1, 2, 4, 8, 16, 32, 64 min, then 64 forever) and
  -- `next_check_at` is when the next one is due (NULL = right away).
  attempts      INTEGER NOT NULL DEFAULT 0,
  next_check_at TEXT,
  pending_since TEXT,
  PRIMARY KEY (reader, chat_id)
);

-- Invite links whose join turned into a request: the chat's id is unknown until
-- the account is let in, so there is nothing to key a membership by. The
-- watcher (service/membership.py) retries the link with the same growing delay
-- and deletes the row as soon as the chat becomes known.
-- IN the CSV backup (`backup.TABLE_COLUMNS`, full fidelity since 1.12.2026):
-- the hash is a live key to a private chat, so the backup and its git history
-- must stay in the private repository (`docs/backup.md`).
CREATE TABLE IF NOT EXISTS pending_invites (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id      INTEGER NOT NULL,
  reader        TEXT NOT NULL,
  invite_hash   TEXT NOT NULL,
  -- The chat's name as the link told it. The id stays hidden until the account
  -- is let in, but the name arrives with the very first `checkChatInvite`;
  -- without it a dead link can only be named by its hash, and nobody can say
  -- which chat the request was for (28.11.2026).
  title         TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  next_check_at TEXT,
  created_at    TEXT NOT NULL,
  -- 'panel' when the link was entered in the admin panel's «чат для гостей»:
  -- the chat is connected for the shared reader and must NOT land in the
  -- presser's own list when the request is approved (22.11.2026).
  via           TEXT,
  UNIQUE(owner_id, reader, invite_hash)
);

-- Per-chat sender filters ('excluded' | 'priority'); values are sender names
-- exactly as the old files held them (case-folded comparison in core). A chat
-- is addressed by its Telegram chat_id; removing the chat from the owner's
-- list deletes its filters too (see Database.delete_chat).
CREATE TABLE IF NOT EXISTS filters (
  owner_id INTEGER NOT NULL,
  chat_id  INTEGER NOT NULL,
  kind     TEXT NOT NULL,
  value    TEXT NOT NULL,
  PRIMARY KEY (owner_id, chat_id, kind, value)
);

-- Per-user per-chat schedule (MSK), SCHEDULE.txt limit syntax. Keyed by
-- chat_id; username/title are display snapshots (NULL for private chats).
CREATE TABLE IF NOT EXISTS schedules (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id INTEGER NOT NULL,
  chat_id  INTEGER NOT NULL,
  username TEXT,
  title    TEXT,
  hhmm     TEXT NOT NULL,
  -- 'limit' is a reserved SQL word; the column carries the same SCHEDULE.txt
  -- limit syntax ('10' | '1d' | '1d+').
  period   TEXT NOT NULL,
  -- ISO weekdays the row is due on ('1' = Monday … '7' = Sunday),
  -- comma-separated. NULL or '' means EVERY day: a daily digest is the normal
  -- case, so the empty value must not mean «never» (an empty selection cannot
  -- be stored — the screen refuses «ОК» with no day marked).
  days     TEXT,
  -- «Не делать саммари, если с прошлой публикации меньше N сообщений».
  -- NULL or 0 = no such condition; measured since the chat's last
  -- PUBLICATION (`db.last_publication_ts`), see service/scheduler.py.
  min_messages INTEGER,
  -- When the threshold was last counted by `scheduler.count_check`: rows
  -- without a time are fired by that count, and the pass takes the least
  -- recently checked first so a queue longer than the pass cannot starve.
  last_count_at TEXT,
  enabled  INTEGER NOT NULL DEFAULT 1,
  UNIQUE(owner_id, chat_id, hhmm, period)
);

CREATE TABLE IF NOT EXISTS usage (
  tg_user_id INTEGER NOT NULL,
  day        TEXT NOT NULL,
  summaries  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (tg_user_id, day)
);

-- A campaign's own row: which plan file was applied, when, and the pause
-- switch (the one knob the owner flips besides editing the file).
CREATE TABLE IF NOT EXISTS outreach_campaigns (
  campaign   TEXT PRIMARY KEY,
  owner_id   INTEGER NOT NULL,
  plan_hash  TEXT,
  source     TEXT,
  enabled    INTEGER NOT NULL DEFAULT 1,
  applied_at TEXT,
  updated_at TEXT NOT NULL
);

-- Outreach campaign targets: the input of one campaign (docs/chat_select.md) plus the
-- state the dispatcher owns (docs/chat_select.md). Deliberately NOT `schedules`:
-- a campaign runs from its own loop (service/outreach.py), so a thousand
-- targets never become a thousand APScheduler jobs or a thousand buttons in
-- the schedules screen. The matching `chats` row still exists (the run path
-- needs it for `publish_source` and the «Назад» button) and carries the same
-- campaign mark, which keeps it out of the personal chat list.
--
-- Keyed by the plan's chat identity (`ref`: '@name' or '+hash'), because a
-- username is usually all a plan file carries; `chat_id` is filled in by the
-- resolve/join step and stays NULL until then.
CREATE TABLE IF NOT EXISTS outreach_targets (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign        TEXT NOT NULL,
  owner_id        INTEGER NOT NULL,
  -- The reader account that serves this target (READERS.txt). Empty means the
  -- campaign owner's account — the meaning of every row written before the
  -- campaign got more than one account.
  reader          TEXT NOT NULL DEFAULT '',
  ref             TEXT NOT NULL,
  chat_id         INTEGER,
  username        TEXT,
  title           TEXT,
  language        TEXT,
  cluster         TEXT,
  interval_hours  REAL NOT NULL,
  period          TEXT NOT NULL,
  first_period    TEXT NOT NULL,
  max_messages    INTEGER,
  publish         INTEGER NOT NULL DEFAULT 1,
  publish_format  TEXT NOT NULL DEFAULT 'rich',
  join_mode       TEXT NOT NULL DEFAULT 'auto',
  priority        TEXT,
  spec_hash       TEXT,
  -- Forums (docs/chat_select.md): 1 = serve the liveliest topic, 0 = skip the
  -- chat. A forum cannot be recognised before the join, so every target
  -- carries the setting and only a chat whose entity has `forum` uses it.
  topics          INTEGER NOT NULL DEFAULT 1,
  -- The topic this target posts into, once known: its id is the id of the
  -- topic's root service message (the value `messages.sendMessage` takes as
  -- `reply_to`), NOT `ForumTopic.top_message`. `topic_state` records what the
  -- last look said ('ok' | 'none' | 'chat' | 'failed').
  topic_id        INTEGER,
  topic_title     TEXT,
  topic_state     TEXT,
  -- When the forum was first found to have no suitable topic (MSK stamp). A
  -- forum is not refused at once: topics appear and die, and the choice is a
  -- snapshot. After `outreach.TOPIC_NONE_GIVE_UP_HOURS` of the same answer the
  -- chat is refused and left (owner's rule, 1.12.2026). NULL = not waiting.
  topic_none_since TEXT,
  -- What the content probe made of a sample of the chat (service/probe.py):
  -- 'conversation' | 'board' | 'unclear', with a short note to read.
  probe_verdict   TEXT,
  probe_note      TEXT,
  -- 'new' (not resolved yet) | 'checking' (joined, the checks are pending) |
  -- 'verify' (the chat mutes us until a human passes its anti-spam check) |
  -- 'joined' | 'pending' (awaiting an admin) | 'rejected' (the content probe
  -- says a digest does not belong here: a listing board) | 'blocked' (dead:
  -- private, banned, or out of attempts) | 'failed' (retryable) |
  -- 'dropped' (gone from the plan, kept for the manual list).
  join_state      TEXT NOT NULL DEFAULT 'new',
  join_attempts   INTEGER NOT NULL DEFAULT 0,
  last_join_error TEXT,
  joined_at       TEXT,
  -- When the account LEFT a chat the campaign refused (language, board): the
  -- slot under the 500-per-account ceiling is given back, and the leaving is a
  -- step of its own that can fail and be retried. NULL means «still a member»
  -- — a refused chat that has not been left yet is picked up by `leave_tick`.
  left_at         TEXT,
  first_post      INTEGER NOT NULL DEFAULT 1,  -- the showcase window is unused
  posts_ok        INTEGER NOT NULL DEFAULT 0,
  posts_failed    INTEGER NOT NULL DEFAULT 0,
  -- A check that found too little new material to be worth a post (the
  -- campaign's minimum, `outreach.MIN_NEW_DIVISOR`): neither a publication nor
  -- a failure, but the operator has to see the difference between "waiting for
  -- material" and "broken".
  posts_skipped   INTEGER NOT NULL DEFAULT 0,
  -- The last round that did not post: when and why (too little new material,
  -- a copy Telegram refused). The panel's schedule screen reads it, so
  -- «почему не публикуется» has an answer without the log.
  last_skip_at    TEXT,
  last_skip_note  TEXT,
  -- Consecutive verification looks that could not even FIND the chat: a lookup
  -- failure, not a refusal. They decide when «cannot resolve» stops being a
  -- hiccup and becomes a verdict (`outreach.ENTITY_GIVE_UP_ATTEMPTS`).
  verify_attempts INTEGER NOT NULL DEFAULT 0,
  last_post_at    TEXT,
  -- Who to ask before publishing, and whether he said yes (docs/chat_select.md):
  -- '' not asked yet | 'asked' | 'granted' | 'refused'. A refusal is final for
  -- the campaign: the account stops posting there without touching the join.
  consent         TEXT,
  consent_at      TEXT,
  -- The admin (or press contact) of the chat, as '@name' — the address the
  -- owner writes to. It is learned after the join, because Telegram shows no
  -- participant list to a stranger.
  admin_contact   TEXT,
  -- When the admin list was last read: NULL means «never looked», so a pass can
  -- pick it up without retrying a chat that simply has no admin with a username.
  contacts_at     TEXT,
  -- The digest-fit score (`probe.parse_score`): 0-10 for how well a daily digest
  -- suits the chat, with the reason and the risks next to it. It is what ranks
  -- the letters to admins; NULL means «not scored yet».
  fit_score       INTEGER,
  fit_note        TEXT,
  fit_at          TEXT,
  -- The anti-spam bot seen among the admins ('example_lolsbot', 'combot', …). It
  -- decides how a chat treats a new member: a gated chat kicks or mutes a
  -- reader the bot's network has listed, and no admin consent changes that.
  gate_bot        TEXT,
  -- An invite link an admin issued. It is the one way into a gated chat that
  -- skips the gate altogether, and the proof that the entry was allowed.
  invite_link     TEXT,
  -- How many times a chat's own anti-spam bot reported OUR account as spam
  -- (`service/restriction.py`). One mute is a pause until its date; the SECOND
  -- is a verdict — such a chat gets no third digest (owner's rule, 3.12.2026).
  -- The counter outlives the reason, which `verify:ok` clears when the chat
  -- comes back.
  mutes           INTEGER NOT NULL DEFAULT 0,
  last_error_class TEXT,
  next_run_at     TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE(campaign, ref)
);
CREATE INDEX IF NOT EXISTS idx_outreach_due
  ON outreach_targets(next_run_at);
CREATE INDEX IF NOT EXISTS idx_outreach_state
  ON outreach_targets(join_state);

-- Personal joins made through the bot's own «Добавить чат» flow — a guest's or
-- the admin's own add, as opposed to a campaign target. `outreach_targets`
-- cannot answer the question the admin panel asks («куда не удалось вступить
-- ГОСТЯМ»): its rows belong to a campaign, and a personal failure lived only in
-- `memberships`, which is keyed by ACCOUNT (`reader, chat_id`) and therefore
-- cannot say WHICH user asked — the shared guest reader is used by everyone.
-- The record is settled by the same membership watcher that discovers an
-- approval or gives up after 48 h (`service/membership.py`), so a chat the
-- guest did get into leaves the panel's list by itself.
CREATE TABLE IF NOT EXISTS guest_joins (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id    INTEGER NOT NULL,   -- who added the chat
  reader      TEXT NOT NULL,      -- which account did the join
  ref         TEXT NOT NULL,      -- '@name' | '+invite' | '<chat_id>' as added
  chat_id     INTEGER,            -- once known
  username    TEXT,
  title       TEXT,
  -- joined | pending (the chat's admins decide) | failed (could not join) |
  -- gave_up (nobody approved within 48 h: `membership.GIVE_UP_HOURS`)
  state       TEXT NOT NULL,
  reason      TEXT,
  -- 'guest' (added through «Добавить чат», the default) | 'panel' (the admin
  -- panel's «чат для гостей»: the owner connected the chat for the shared
  -- reader; the row is his to-do all the same, 22.11.2026).
  via         TEXT,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  UNIQUE(owner_id, ref)
);
CREATE INDEX IF NOT EXISTS idx_guest_joins_state
  ON guest_joins(state);

-- The people the owner negotiates with, one row per PERSON and chat, because
-- the two are not the same thing: one admin can sit in three chats, one chat
-- can have an admin, an ad contact and a referral. `admin_contact` on
-- `outreach_targets` says only «the first admin username we saw»; it cannot
-- remember that he answered, sent us to the owner, or blocked us.
--
-- The owner's own account is NOT the place to keep this: he cannot read the
-- campaign account's private messages at all (one live session per account,
-- and it lives in the service), so the ledger has to live here.
CREATE TABLE IF NOT EXISTS outreach_contacts (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id    INTEGER NOT NULL,
  -- The target this conversation is about (`outreach_targets.ref`), '' when the
  -- person was met outside the plan (a referral, a wrong address).
  chat_ref    TEXT NOT NULL DEFAULT '',
  -- '@name' in lower case: usernames are case-insensitive in Telegram, so one
  -- person must not become two rows because of a capital letter.
  username    TEXT NOT NULL,
  title       TEXT,             -- the human name, free text: «Игорь, владелец»
  -- admin | owner | ads | gate | other. `gate` is an anti-spam bot: it is kept
  -- next to the people so the owner stops writing to robots by mistake.
  role        TEXT NOT NULL DEFAULT 'admin',
  -- new | sent | replied | referred | refused | silent | blocked | wrong.
  -- `wrong` is «not the one I needed» (a mistaken address, the wrong person),
  -- `blocked` is «he blocked us or his privacy refuses strangers».
  status      TEXT NOT NULL DEFAULT 'new',
  account     TEXT NOT NULL DEFAULT 'guest',   -- which reader writes to him
  note        TEXT,
  referred_to TEXT,             -- '@name' this contact sent us to
  attempts    INTEGER NOT NULL DEFAULT 0,
  last_out_at TEXT,             -- our last letter
  last_out_id INTEGER,          -- Telegram id of our last letter: where to look for an answer
  last_in_at  TEXT,             -- his last answer
  last_in_id  INTEGER,          -- Telegram id of the last answer we forwarded
  next_at     TEXT,             -- when a follow-up may be considered
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  UNIQUE(owner_id, username, chat_ref)
);
CREATE INDEX IF NOT EXISTS idx_contacts_status
  ON outreach_contacts(status);

-- The letters themselves: the queue the service works through and the log of
-- what went out, from which account and with what result. The TEXT is kept, so
-- a letter that failed can be retried or edited instead of composed again.
CREATE TABLE IF NOT EXISTS outreach_letters (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  contact_id INTEGER NOT NULL,
  owner_id   INTEGER NOT NULL,
  account    TEXT NOT NULL DEFAULT 'guest',
  body       TEXT NOT NULL,
  -- queued | sent | failed | cancelled. A send that Telegram refused for a
  -- temporary reason stays `queued` (the pass retries it); `failed` is a
  -- verdict, `cancelled` is «we no longer want to send it» (the chat stopped
  -- accepting posts, the owner changed his mind).
  status     TEXT NOT NULL DEFAULT 'queued',
  attempts   INTEGER NOT NULL DEFAULT 0,
  -- When the draft was shown to the owner for review. A letter written by an
  -- agent is a DRAFT first: the owner reads the words that go out from his
  -- account, and only his «Отправить» puts it into the queue.
  notified_at TEXT,
  -- Why the letter is written. `return` — a chat stopped accepting our posts
  -- and the letter asks whether we may come back (nothing to lose there);
  -- `deal` — a placement or partnership offer, a different genre that may go
  -- to a chat which publishes fine. Cold first-touch letters are frozen for
  -- working chats (owner's rule, 21.11.2026): asking forces a decision the
  -- admin would otherwise never make, and the ask is the riskier message.
  purpose    TEXT NOT NULL DEFAULT 'return',
  due_at     TEXT,
  sent_at    TEXT,
  message_id INTEGER,
  error      TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_letters_status
  ON outreach_letters(status, due_at);

-- Journal of semantic events (admin panel: "лог входов" + audit trail).
CREATE TABLE IF NOT EXISTS events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         TEXT NOT NULL,
  tg_user_id INTEGER,
  kind       TEXT NOT NULL,
  detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_user ON events(tg_user_id, ts);

-- Screen trail behind the admin user card («🧭 Экраны»): ONE row per user and
-- screen with counters, not a press log — the table does not grow with usage
-- and the journal / CSV archive stay readable. `screen` is a UI code from
-- `service/ui.py::nav_screen` (a screen, never a row id). Diagnostic only: it
-- follows the journal retention (`db.prune_nav`) and is deliberately NOT part
-- of the CSV backup (`service/backup.py::TABLE_COLUMNS`).
CREATE TABLE IF NOT EXISTS ui_nav (
  tg_user_id INTEGER NOT NULL,
  screen     TEXT NOT NULL,
  hits       INTEGER NOT NULL DEFAULT 0,
  first_ts   TEXT NOT NULL,
  last_ts    TEXT NOT NULL,
  PRIMARY KEY (tg_user_id, screen)
);

-- Token spend per user per MSK day (from main.run_analysis via usage_sink).
CREATE TABLE IF NOT EXISTS token_usage (
  tg_user_id        INTEGER NOT NULL,
  day               TEXT NOT NULL,
  runs              INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens      INTEGER NOT NULL DEFAULT 0,
  errors            INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (tg_user_id, day)
);

-- Finished summaries of a chat, as seen by their owner (UI «История саммари»).
-- `period` is the canonical core code ('12h' | '2-5d' | '50' | '600-800');
-- `links` is a newline-separated list of the delivered telegra.ph pages;
-- `file_path` is a saved HTML report (the file may be gone by the time the
-- history is opened — the UI checks existence before sending it).
-- `pub_payload` — JSON of what «Опубликовать» posts into the source chat (the
-- delivered rich messages, links, files and the chat's display name/language);
-- NULL for rows written before the button existed or without any artifact.
CREATE TABLE IF NOT EXISTS summaries (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id    INTEGER NOT NULL,
  chat_id     INTEGER NOT NULL,
  created_at  TEXT NOT NULL,
  period      TEXT,
  links       TEXT,
  file_path   TEXT,
  pub_payload TEXT,
  -- How many analysed messages this run cost the owner (the message quota).
  -- The share refund returns half of THIS number, so the charge has to survive
  -- with the row, not only in the per-day counters.
  messages    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_summaries_owner_chat
  ON summaries(owner_id, chat_id, id);

-- One row per publication attempt into a source chat: the input of the
-- «📣 Публикации» screen and of the health rules (`service/publish.py`).
-- `route` is how the summary went out (rich | file | link | files); `msg_ids`
-- are the ids Telegram returned (comma-separated), so the NEXT publication can
-- read them back and notice a silent deletion by the chat's anti-spam filter;
-- `removed_at` is stamped when that check found the post gone.
CREATE TABLE IF NOT EXISTS publications (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ts          TEXT NOT NULL,
  owner_id    INTEGER NOT NULL,
  chat_id     INTEGER NOT NULL,
  reader      TEXT NOT NULL,
  route       TEXT,
  ok          INTEGER NOT NULL,
  error_class TEXT,
  detail      TEXT,
  msg_ids     TEXT,
  removed_at  TEXT,
  -- When the replies to this publication were last looked at
  -- (`outreach.replies_tick`). NULL means «never looked».
  replies_checked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_publications_chat
  ON publications(owner_id, chat_id, id);
CREATE INDEX IF NOT EXISTS idx_publications_ts ON publications(ts);

-- A reply to a published digest, reported once into the ops «Письма» topic.
-- One row per (publication, message): a reply is news exactly once, and a
-- restart must not repeat it. Deleted with the publication.
CREATE TABLE IF NOT EXISTS publication_replies (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  publication_id INTEGER NOT NULL,
  chat_id        INTEGER NOT NULL,
  message_id     INTEGER NOT NULL,
  ts             TEXT NOT NULL,
  UNIQUE(publication_id, message_id)
);

-- Current publication health of one chat: 'ok' | 'blocked' (this chat refuses
-- our account) | 'removing' (it accepts the post and deletes it). A blocking
-- state makes the scheduler skip the whole run BEFORE spending tokens.
-- Deleted with the chat: without the list entry the flag means nothing.
CREATE TABLE IF NOT EXISTS publish_state (
  owner_id        INTEGER NOT NULL,
  chat_id         INTEGER NOT NULL,
  state           TEXT NOT NULL DEFAULT 'ok',
  fail_streak     INTEGER NOT NULL DEFAULT 0,
  last_class      TEXT,
  last_ok_at      TEXT,
  last_attempt_at TEXT,
  updated_at      TEXT NOT NULL,
  PRIMARY KEY (owner_id, chat_id)
);

-- A reader account Telegram itself restricted (peer flood, dead session):
-- every publication from it stops until `until`, all chats at once.
CREATE TABLE IF NOT EXISTS account_state (
  reader     TEXT PRIMARY KEY,
  state      TEXT NOT NULL,
  reason     TEXT,
  until      TEXT,
  updated_at TEXT NOT NULL
);

-- One row per CREDITED share of a digest into a chat (the advertising path:
-- the user posts it from his own account, see ui «📤 Отправить саммари в чат»).
-- `source` is how the share was proven: `inline` (Telegram's
-- `chosen_inline_result`) or `forward` (the reader account found the forwarded
-- copy in the chat). The UNIQUE index is the anti-farm rule: one credit per
-- summary, ever; the daily cap lives in the config.
CREATE TABLE IF NOT EXISTS share_bonus (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         TEXT NOT NULL,
  tg_user_id INTEGER NOT NULL,
  summary_id INTEGER NOT NULL,
  chat_id    INTEGER,
  source     TEXT NOT NULL,
  amount     INTEGER NOT NULL,
  detail     TEXT,
  -- The message that proved the share (`chat_id` + `msg_id`) and what was
  -- really returned (`refunded` <= `amount`: refund_messages never returns
  -- more than the user had spent). The delayed re-check looks at that very
  -- message — see `service/ui.py::recheck_shares`.
  msg_id     INTEGER,
  refunded   INTEGER,
  -- 'pending' — the copy must still be there when `recheck_at` comes;
  -- 'kept' — it is (or the check could not decide: money is never taken back
  -- on a guess); 'revoked' — the copy was gone and the refund was taken back.
  -- Old rows default to 'kept': no re-check was promised when they were paid.
  state      TEXT NOT NULL DEFAULT 'kept',
  recheck_at TEXT,
  checked_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_share_bonus_once
  ON share_bonus(tg_user_id, summary_id);
CREATE INDEX IF NOT EXISTS idx_share_bonus_day
  ON share_bonus(tg_user_id, ts);

-- One place for a switch that must survive a restart and must NOT require
-- editing a tracked file and restarting the service: the outreach pause
-- («⏸ Рассылка» in the admin panel) lives here. A switch is state, so it is
-- exported with the rest (`service/backup.py::TABLE_COLUMNS`).
CREATE TABLE IF NOT EXISTS settings (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  updated_at TEXT NOT NULL
);

-- Per-user UI preferences: the last custom period built in «Задать» and the
-- delivery format of a finished summary (DELIVERY_FORMATS). Publishing into
-- the source chat is per CHAT (`chats.publish_source`), not per user.
CREATE TABLE IF NOT EXISTS prefs (
  tg_user_id  INTEGER PRIMARY KEY,
  last_period TEXT,
  delivery    TEXT,
  language    TEXT,
  -- LEGACY: the message id of the removed «pinned latest summaries» feed.
  -- Only the one-time startup cleanup reads it (`pinned_feeds`), deleting the
  -- cards the short-lived feature left in users' DMs; nothing writes it now.
  pinned_msg_id INTEGER,
  updated_at  TEXT
);

-- Telegram Stars top-ups (digital goods). One row per successful payment;
-- `telegram_payment_charge_id` is both the Telegram receipt id needed for a
-- refund (refundStarPayment) and the idempotency key: a redelivered
-- `successful_payment` update (or a replay after a restart) must not credit
-- the same purchase twice, so the column is UNIQUE and the insert is IGNORED.
-- `status` is 'paid' | 'refunded'; messages are granted on insert and revoked
-- on refund (see service/ui.py).
CREATE TABLE IF NOT EXISTS payments (
  id                          INTEGER PRIMARY KEY AUTOINCREMENT,
  tg_user_id                  INTEGER NOT NULL,
  messages                    INTEGER NOT NULL,
  stars                       INTEGER NOT NULL,
  payload                     TEXT,
  telegram_payment_charge_id  TEXT NOT NULL UNIQUE,
  provider_payment_charge_id  TEXT,
  status                      TEXT NOT NULL DEFAULT 'paid',
  created_at                  TEXT NOT NULL,
  refunded_at                 TEXT
);
CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(tg_user_id, id);

-- ── RAG archive (local ONNX embeddings) ────────────────────────────────────
-- Index data is rebuildable and deliberately NOT part of the CSV backup
-- (`service/backup.py::TABLE_COLUMNS`); `restore --force` clears it explicitly.
-- Every row is isolated by owner_id and every retrieval query carries the
-- authenticated owner id.
CREATE TABLE IF NOT EXISTS rag_chat_state (
  owner_id              INTEGER NOT NULL,
  chat_id               INTEGER NOT NULL,
  topic_id              INTEGER,
  enabled               INTEGER NOT NULL DEFAULT 0,
  status                TEXT NOT NULL DEFAULT 'idle', -- idle | indexing | failed
  embedding_model       TEXT,
  embedding_fingerprint TEXT,
  chunker_version       TEXT,
  active_generation     INTEGER,
  last_message_id       INTEGER,
  last_indexed_at       TEXT,
  last_error            TEXT,
  last_sync_at          TEXT,
  sync_failures         INTEGER NOT NULL DEFAULT 0,
  last_sync_error       TEXT,
  archive_uid           TEXT,
  PRIMARY KEY (owner_id, chat_id)
);

CREATE TABLE IF NOT EXISTS rag_messages (
  owner_id    INTEGER NOT NULL,
  chat_id     INTEGER NOT NULL,
  message_id  INTEGER NOT NULL,
  topic_id    INTEGER,
  sent_at     TEXT,
  sender_id   INTEGER,
  sender_name TEXT,
  text        TEXT NOT NULL,
  reply_to    INTEGER,
  permalink   TEXT,
  content_hash TEXT NOT NULL,
  indexed_at  TEXT,
  PRIMARY KEY (owner_id, chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_rag_messages_chat
  ON rag_messages(owner_id, chat_id, message_id);

-- Generation-scoped staging for a full rebuild: pages are appended as they
-- arrive so the whole snapshot is never held in memory; swap moves these rows
-- into rag_messages atomically. Never in the CSV backup.
CREATE TABLE IF NOT EXISTS rag_rebuild_messages (
  owner_id    INTEGER NOT NULL,
  chat_id     INTEGER NOT NULL,
  generation  INTEGER NOT NULL,
  message_id  INTEGER NOT NULL,
  topic_id    INTEGER,
  sent_at     TEXT,
  sender_id   INTEGER,
  sender_name TEXT,
  text        TEXT NOT NULL,
  reply_to    INTEGER,
  permalink   TEXT,
  content_hash TEXT NOT NULL,
  indexed_at  TEXT,
  PRIMARY KEY (owner_id, chat_id, generation, message_id)
);
CREATE INDEX IF NOT EXISTS idx_rag_rebuild_messages_gen
  ON rag_rebuild_messages(owner_id, chat_id, generation, message_id);

CREATE TABLE IF NOT EXISTS rag_chunks (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  generation            INTEGER NOT NULL,
  owner_id              INTEGER NOT NULL,
  chat_id               INTEGER NOT NULL,
  topic_id              INTEGER,
  chunker_version       TEXT NOT NULL,
  embedding_model       TEXT NOT NULL,
  embedding_fingerprint TEXT NOT NULL,
  embedding_dim         INTEGER NOT NULL,
  first_message_id      INTEGER NOT NULL,
  last_message_id       INTEGER NOT NULL,
  message_ids           TEXT NOT NULL,
  sent_from             TEXT,
  sent_to               TEXT,
  text                  TEXT NOT NULL,
  content_hash          TEXT NOT NULL,
  created_at            TEXT NOT NULL,
  embedding             BLOB NOT NULL,
  UNIQUE(owner_id, chat_id, generation, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_scope
  ON rag_chunks(owner_id, chat_id, generation);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_generation
  ON rag_chunks(owner_id, chat_id, generation, embedding_model,
                embedding_fingerprint, chunker_version);
"""


# FTS5 is optional at the SQLite build level. `SCHEMA` never contains a virtual
# table, so a build without FTS5 still starts; `Database.connect` (and backup
# restore) executes this block only after probing support. The RAG archive
# works without FTS in lexical-disabled diagnostics mode.
RAG_FTS_TABLE_SQL = """CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks_fts USING fts5(
  text,
  prefix = '2 3 4 5 6 7 8',
  tokenize = 'unicode61'
)"""

RAG_FTS_TRIGGERS_SCHEMA = """
CREATE TRIGGER IF NOT EXISTS rag_chats_delete AFTER DELETE ON chats
BEGIN
  DELETE FROM rag_chunks_fts
   WHERE rowid IN (SELECT id FROM rag_chunks
                    WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id);
  DELETE FROM rag_chunks
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_rebuild_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_chat_state
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
END;

CREATE TRIGGER IF NOT EXISTS rag_chats_topic_update
AFTER UPDATE OF topic_id ON chats
WHEN OLD.topic_id IS NOT NEW.topic_id
BEGIN
  DELETE FROM rag_chunks_fts
   WHERE rowid IN (SELECT id FROM rag_chunks
                    WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id);
  DELETE FROM rag_chunks
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_rebuild_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_chat_state
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
END;
"""

# Combined schema for callers that need both the table and its cleanup
# triggers (fresh restore / compatibility import).
RAG_FTS_SCHEMA = RAG_FTS_TABLE_SQL + ";\n" + RAG_FTS_TRIGGERS_SCHEMA

# Cleanup triggers without an FTS table (SQLite built without FTS5).
RAG_CLEANUP_SCHEMA = """
CREATE TRIGGER IF NOT EXISTS rag_chats_delete AFTER DELETE ON chats
BEGIN
  DELETE FROM rag_chunks
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_rebuild_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_chat_state
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
END;

CREATE TRIGGER IF NOT EXISTS rag_chats_topic_update
AFTER UPDATE OF topic_id ON chats
WHEN OLD.topic_id IS NOT NEW.topic_id
BEGIN
  DELETE FROM rag_chunks
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_rebuild_messages
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
  DELETE FROM rag_chat_state
   WHERE owner_id = OLD.owner_id AND chat_id = OLD.chat_id;
END;
"""


def fts5_available(con) -> bool:
    """Whether this SQLite connection supports FTS5 (sync sqlite3 helper)."""
    try:
        row = con.execute(
            "SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()
        if row and int(row[0] or 0):
            return True
    except Exception:
        pass
    try:
        con.execute("CREATE VIRTUAL TABLE temp.__rag_fts5_probe USING fts5(x)")
        con.execute("DROP TABLE temp.__rag_fts5_probe")
        return True
    except Exception:
        return False


import re as _re

_FTS_PREFIX_RE = _re.compile(r"prefix\s*=\s*'2 3 4 5 6 7 8'")


def fts_ddl_needs_prefix_migration(sql) -> bool:
    """Whether a saved `rag_chunks_fts` DDL lacks the desired prefix index.

    SQLite stores the original CREATE text (including spaces around `=`), so
    a plain `"prefix=" in sql` check was false even for a freshly created
    table. Empty/None SQL (no table) is not a migration target.
    """
    if not sql:
        return False
    return _FTS_PREFIX_RE.search(str(sql)) is None


RAG_TABLES = ("rag_chat_state", "rag_messages", "rag_rebuild_messages",
              "rag_chunks", "rag_chunks_fts")
