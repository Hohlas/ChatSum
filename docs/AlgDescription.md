# ChatSum — design & invariants (agent onboarding)

Stage-2 service: one Bot API DM bot + a pool of **Telethon reader accounts in
one process** (`admin`, the guest reader, the campaign slots, and optional
per-user readers). Entry point `bot_service.py`; the analysis core lives in
`core/`, with `main.py` as the façade and run layer (free to refactor).
Live state: `docs/CONTEXT_HANDOFF.md`; journal/backup format: `docs/backup.md`.
Locations are symbol names, never line numbers.

## Deployment (as installed on the VPS)

| Thing | Value |
|---|---|
| Code | `/home/chatsum/git/ChatSum` (public code repo, remote `Ownerreader/ChatSum`) |
| Private state | `/home/chatsum/git/ChatPrivate` (private repo: backup snapshots and private deployment files) |
| Service user | `chatsum` (system, nologin); owns the code; repo group = `chatsum` |
| Repo perms | owner `chatsum`, group `chatsum`, setgid dirs, `g+rwX`; unit has `UMask=0002` |
| Home traverse | `setfacl -m u:chatsum:--x /home/chatsum` + `chmod o-x /home/chatsum` |
| Unit | `/etc/systemd/system/chatsum-bot-service.service` (generic starting point: `scripts/telegram-bot-service.service.example`; `WorkingDirectory` and `ExecStart` point to the public `ChatSum` checkout) |
| Unit hardening | as installed: `ProtectSystem=strict`, `ReadWritePaths=/home/chatsum/git/ChatSum /home/chatsum/git/ChatPrivate`; `ProtectHome` intentionally unset |
| Stop timeout | `TimeoutStopSec=960` (drop-in) — must exceed `BOT_SHUTDOWN_GRACE_SEC=900` (tracked config; code default 300), or systemd kills the process mid-drain |
| Secrets | `/etc/chatsum/chatsum.env` (`chatsum:chatsum 600`); `EnvironmentFile=` + `python-dotenv` fallback |
| Settings | `BOT_CONFIG.txt` (symlink into `ChatPrivate`; public example `BOT_CONFIG.txt.example`); non-secret knobs, wins over the environment (`service/config.py::load_settings`) |
| Model profile | `MODEL_CONFIG.txt` (tracked): LLM providers/slots/reserve plus the RAG embedding profile (`RAG_EMBEDDING_*`, `RAG_CHUNKER_VERSION`); `/model` rewrites preserve those keys |
| RAG model | `models/<profile>/` (gitignored, symlinked from `ChatPrivate`): ONNX files downloaded once by `tools/rag_model.py` with `model_manifest.json` (sizes/sha256); never committed and never in `backup/`; directory from `BOT_RAG_MODEL_DIR` |
| DB | `bot_service.db` (repo cwd, symlinked to `ChatPrivate`), SQLite WAL |
| Backup | `backup/` (symlinked to `ChatPrivate`, tracked there): full state CSV every `BOT_BACKUP_INTERVAL_MIN`; committed and pushed by the service when `BOT_BACKUP_GIT_PUSH=1` (on in the tracked config); disabled when `BOT_BACKUP_DIR` is empty |

Control: `sudo systemctl restart|status chatsum-bot-service`.

**Restart drains, it does not kill.** SIGTERM makes aiogram stop polling at
once (and it does NOT await the handler tasks it started), so `bot_service.py`
stops the scheduler first, then waits for the run slots to empty
(`runner_state.in_flight`, `runner_state.publish_in_flight` and
`runner_state.index_in_flight`; `runner.wait_for_running(runner_state, …)`,
bounded by `BOT_SHUTDOWN_GRACE_SEC`, 900 s in the tracked config), and only then
closes the bot session and the readers. `runner_state` is the one `RunnerState`
the entry point builds and passes down — the UI, the scheduler, the campaign
and RAG indexing share it, so the drain and the run guards read the same slots.
`in_flight` is the whole summary call, from the first request to the last
journal line; `index_in_flight` is the set of `(owner_id, chat_id)` RAG
indexing jobs and has its own per-reader locks — it never touches
`in_flight` or `active_summaries`. `active_summaries` (the «one run per user»
guard) is released only after the charge is written, so a queued press cannot
re-read the budget before this run has paid. `publish_in_flight` is
a publication the owner asked for with a button — its
parts go out one by one, and a session closed mid-way leaves half a summary in
the source chat. A second process cannot overlap the old one — the reader
accounts allow exactly one live session — so the only safe restart is «finish
the work, then die». The unit needs `TimeoutStopSec` above the grace value
(template: 960 vs 900); work that outlives the grace is interrupted, as are
`kill -9`, crashes and OOM. The skip of aiogram's own session close
(`close_bot_session=False`) matters: it would drop the session before the last
report is delivered.


## Two repositories: public code and private state

- **`ChatSum` (public)** is the source of truth for code, tests, CI and public
  docs. Development and the live service run from this checkout.
- **`ChatPrivate` (private)** holds state and private deployment data: CSV
  `backup/` snapshots, `outreach/plan.json` and reports, `READERS.txt`,
  `EXCLUDED_USERS.txt`, `PRIORITY_USERS.txt`, `BOT_CONFIG.txt`, `TERMS.txt`,
  local models, venv and database. The service's automatic backup commits and
  pushes still go to this repository.
- **Symlinks in the public checkout** (ignored by `.gitignore`) point to the
  sibling private repo: `BOT_CONFIG.txt`, `TERMS.txt`, `backup`, `outreach`,
  `READERS.txt`, `EXCLUDED_USERS.txt`, `PRIORITY_USERS.txt`,
  `ops/outbox/sent`, `ops/outbox/dead`, `models`, `venv`, `bot_service.db`,
  `html_reports`, `state.json`, `chats_found.csv` and `chats_shortlist*.csv`.
  A clean public checkout falls back to the tracked examples
  `BOT_CONFIG.txt.example` and `TERMS.txt.example`; private runtime files never
  enter the public Git history.
- **Backup push target:** `BOT_BACKUP_GIT_REPO` (environment/private config)
  points to the `ChatPrivate` checkout, so `service/backup.py::git_commit_push`
  and `tools/backup_push.py` commit and push `backup/` in the private repo
  (`BOT_BACKUP_GIT_TOKEN` stays only in `/etc/chatsum/chatsum.env`). The public
  repo never receives `backup/` or `outreach/plan.json`.
- **systemd:** `WorkingDirectory` and `ExecStart` use the public `ChatSum`
  checkout; `ReadWritePaths` includes both checkouts because symlink targets
  (DB, backups, outreach, reports) live in `ChatPrivate`. `scripts/deploy.sh`
  runs offline smoke, restarts the unit and runs live smoke.
- CI in the public repo runs lint, offline smoke, pytest, coverage, dependency
  and secret checks, and documentation checks; a red check blocks a change.

## Non-negotiables

- **One live Telegram session per account.** Every reader (the owner's personal
  account, each guest slot `guest` / `g<id>`, `USER_READERS` = a guest's own
  account) is built from a StringSession; each logs in exactly once, only by
  the service. Never open a second client on any of those accounts (a running
  old userbot on a personal-reader account must be stopped first). The
  leftover `session_name.session` is never opened.
- Secrets are never committed, printed or logged; `Config.__repr__` redacts them.
- `git commit` / `git push` only on the owner's explicit request.

## Roles & routing

`engine.reader_key(cfg, tg_user_id)` picks the reader account: `admin` for
`BOT_ADMIN_IDS`, `u<tg_user_id>` for a user with his own account
(`USER_READERS`), the key of a guest account for its owner, otherwise the slot
named by `BOT_GUEST_READER_SLOT`. Guest slots are `GUEST_TELEGRAM_SESSION`
(slot 1) plus `...2..10`; the database keys are `guest` for slot 1 and
`g<telegram id>` for the rest, and `READERS.txt` maps keys to names. **The owner
of a guest account is the exception** to `BOT_ADMIN_IDS`: `reader_key` returns
that account's key for him before the admin check. Two questions are kept apart:
the ROLE (`is_admin`) decides what a person may do (panel, no limits) and the
ACCOUNT decides who reads. Without this rule an admin logged in as a guest
account would read with the admin's personal session — silently, on the wrong
account. The model slot follows the role, so that person's runs still use the
admin slot. `engine.model_role(cfg, tg_user_id)` picks the model slot (`admin` |
`guest` only) — a personal reader uses the guest slot. Membership is stored **per
reader account** and shared by all owners of that reader.

The account is pinned **per chat**, not per user (`chats.reader`): one user's
chats may be served by different accounts, and an account already inside a chat
is reused when the chat is added (`engine.pick_chat_reader`), because a second
membership of one chat is a second footprint and buys nothing. Rows written
before the pool carry no pin and are pinned once at startup to their historical
account (`engine.legacy_reader_key`). Which slot reads for guests and which
slots post in the campaign is in `docs/chat_select.md`, «Accounts and roles».

## One forum topic instead of the whole chat (`chats.topic_id`)

A forum supergroup is a set of separate conversations, and a digest of the mixed
feed joins threads that never met. The topic lives on the OWNER's chat row:
`chats.topic_id` (the id of the topic's ROOT message — the value Telethon takes
as `reply_to` and Bot API as `message_thread_id`; **never**
`ForumTopic.top_message`, which is the topic's LAST message) and
`chats.topic_title` (a label only). Both NULL means the whole chat — the mixed
feed, which is what every row written before 22.11.2026 means.

- **The list comes from the reader account**: `outreach.forum_topic_list`
  (Telethon `messages.GetForumTopicsRequest`). **Bot API cannot list forum
  topics at all** — there is no method for it, so the picker needs an account
  that is inside the chat. «General» (id `1`), closed, hidden and deleted
  topics are not offered (`ui._chat_topics`); a topic closed after the pin
  fails the post with `topic_gone` (`service/publish.py`) and does not damage
  the chat's health.
- **Every path reads the pin**: the pressed button (`ui._run_summary`), the
  schedule (`scheduler.ScheduleRunner._fire` → `db.get_chat_topic`), and the
  «не делать, если мало новых» bar (`outreach.count_new(topic_id=...)`). The
  finished digest is posted back into the SAME topic — the snapshot carries the
  id (`runner.publication_payload`) — and the report is titled «чат — тема».
- **A topic read is capped**: `main.TOPIC_READ_LIMIT` (500) newest messages via
  `messages.getReplies`. A long time period in a busy thread therefore covers
  the newest 500 only; the digest does not pretend otherwise.
- **The pin follows the chat, not the screen that set it**: one setting answers
  «what is a summary of this chat about», and a renamed topic does not break a
  run — the id is the handle, the title is only what the screens show.

## Guest Mode: a summary asked by a mention (`service/mention.py`)

Telegram's Guest Mode (Bot API 10.0, May 2026) delivers a **`guest_message`**
update when the bot is mentioned in a chat it is **not a member of**; it carries
the chat, the forum topic and the caller, and lets the bot answer there ONCE
(`answerGuestQuery`). This is the only way to ask for a summary from inside
someone else's chat: a slash command needs membership, and the bot is
deliberately not added to the chats it summarizes.

- **The mention must not start the message.** A message that STARTS with a bot's
  @username is taken by the client as an INLINE query — our own «отправить
  саммари в чат» — and an inline query carries no chat id at all, so it can only
  offer ready digests. Working forms: `саммари @ChatSummariBot 20`,
  `20 @ChatSummariBot`, `2d @ChatSummariBot`, `200+`. `mention.parse_query`
  reads the period after the mention and, failing that, before it; `sum` is
  optional and ignored.
- **The wrong gesture explains itself**: an inline query that looks like a
  period gets one hint result instead of the digest catalog
  (`ui._inline_period_hint`), because the panel is where the user is looking
  when he makes that mistake.
- **A mention never joins anything.** The serving account is one the pool
  already has inside: one `db.joined_readers` query picks it (the caller's own
  reader first, then the guest reader, the campaign accounts, and last the
  owner's personal account `admin`), and ONE `publish.can_write` request
  verifies the chosen record — never one check per account. A stale record (the
  account has left) is corrected and the mention answers «не подключён»; the
  next try picks another. Only when the base has no record at all does one live
  `engine.check_membership` run on the caller's own reader (23.11.2026: «чат не
  был подключён, но я в нём состоял»). The row is then written with the CHOSEN
  account as its pin (`db.ensure_chat_row` — deliberately NOT `add_chat`: a
  manual add detaches the campaign target, and a mention in a campaign chat
  must not silently stop its digest) and the membership is written for that
  account, so the next run asks the same one. A chat that is in the list but
  has no membership record is corrected the same way: a stale base (a join
  approved after the campaign gave up) must not cost the owner a manual
  reconnect.
- **The chat gets a short line that disappears, not a lasting status.** A
  guest reply is a real message in that chat, and a status line would hang
  there for ever, so the reader account sends `mention.ping`
  («⏳ Саммари придёт в личку бота.») silently and deletes it after
  `ui.MENTION_PING_SEC` (3 s) — the chat sees a reaction and keeps no litter
  (owner's decision, 23.11.2026). Only a request the caller must act on is
  answered with a lasting message: the grammar, «open the bot and press
  Start», «the chat is not connected», an empty budget, or a reader outside the
  chat. The `📊 Начинаю анализ…` line and the digest arrive in the DM; with `+`
  the digest itself lands in the chat/topic.
- **Who pays, who reads, who publishes.** Any registered user, charged to his
  own message budget (`origin="mention"`); the reader is the chat's pinned
  account (`engine.reader_for_chat`), never a new join. `+` publishes the digest
  back into the chat/topic, and **only `cfg.is_admin`** may do it: a stranger's
  press must never post from a reader account. A mention run marks the chat's
  summary as seen, exactly like a pressed one (`runner._run_for_owner`).
- **Anti-noise:** one run per chat per `ui.MENTION_COOLDOWN_SEC` (60), silent.
  A cooldown reply would be one more message in the chat the mute exists to
  protect.
- **Guest Mode is a bot-wide switch** in @BotFather (`supports_guest_queries`);
  the service logs it at startup as `guest mode: on|off` and registers the
  `guest_message` observer either way — without the switch Telegram simply
  never sends that update.

## Access: message quota (no day-based trial)

Per-user access is a **budget of analysed messages**, not days. There is no
per-day summary limit: granted messages may be spent at any time.

- `users.plan` ∈ `quota` | `active` | `blocked`; columns `msg_limit` (granted)
  and `msg_used` (charged). `pub_used` is a legacy column and is no longer
  written.
- A new registration is granted `BOT_SIGNUP_MESSAGES` (400 in the tracked
  config) **once, on INSERT only** — a later `/start` never re-grants.
  `BOT_GRANT_MESSAGES` is the admin/invite top-up; `db.grant_messages` is
  additive (a top-up never resets `msg_used` and never unblocks). These knobs
  (and the publish interval, limits, db path, journal retention, backup path
  and interval, Stars rate/packages) live in the tracked `BOT_CONFIG.txt`,
  which wins over the environment.
- `quota.access_verdict(row, is_admin)` decides: admins and `active` are
  unlimited, `blocked` is refused, `quota` is allowed while
  `msg_used < msg_limit`. The verdict gates the **work, not the door**: the run
  path (`runner.run_for_owner`) refuses an exhausted user even when the button
  was pressed on an old message, and `ui.may_spend` refuses joining a chat
  (that spends the reader account, whose joins are capped per day).
  `ui.register_and_check` / `ui.check_access` open the screens to everybody but
  a blocked plan — an exhausted guest must be able to reach «Лимит» →
  «Пополнить», otherwise he has no way to pay.
- Consumption, on a **clean run only** (`ok`): `msg_used += charged`, where
  `charged = min(usage['messages'], usage['covered_messages'])`
  (`runner.charged_messages`) — only the part that reached the report is
  billed. `usage_sink['messages']` is what the model was sent; a part the
  provider refused is not charged. `summary_done` records both numbers when
  they differ (`messages=… charged=…`).
- **Truncation:** when the request is larger than what is left (e.g. 100 asked,
  20 remaining), the run is capped to the remaining messages. The cap is a core
  seam (`run_analysis(..., max_messages=N)` keeps the newest N after collect,
  since `messages_data` is oldest→newest, and notes it). A count period is asked
  about upfront in the UI («урезано, Продолжить?», `ui._run_summary` +
  `sumok:/sumno:`); a time period is capped silently (its N is unknown until
  collection). Scheduled runs always just get the cap. A guest's FIRST summary
  is capped at `BOT_FIRST_SUMMARY_MESSAGES` (200), so the signup budget covers
  two runs; the cap is by design and raises no truncation alert.
- Publications: there is **no per-user publication limit** — a copy into the
  source chat costs no messages, and `pub_used` is not written. A guest's copy
  goes out from his own account; a reader-account copy exists only for an admin
  (the campaign and the «📣 Опубликовать» button).
- **Publish anti-flood:** `runner._publish_slot(reader_key, ...)` spaces posts
  of one publishing account, and the gap comes from `runner.publish_interval`:
  the owner's account, the guest reader and personal readers get
  `BOT_PUBLISH_MIN_INTERVAL` (3 s); campaign accounts get
  `BOT_PUBLISH_CAMPAIGN_MIN_SEC..MAX_SEC` (600-1800 s), and a scheduled post by
  a campaign account gets `BOT_PUBLISH_SCHEDULE_MIN_SEC..MAX_SEC` (60-180 s).
  A timed post also waits a random `BOT_PUBLISH_JITTER_SEC` (up to 300 s) first.
  The slot runs after `runner_state.active_summaries` and `runner_state.semaphore`
  are released, holds only its own per-account lock, and waits with
  `asyncio.sleep` — so a burst from many users is serialized without blocking
  any summary. Telegram gives no exact rate for user accounts; the real signal
  is `FLOOD_WAIT`.

### Publication health (`service/publish.py`)

A summary prepared for a chat that no longer accepts our account costs tokens
and produces nothing, and a chat's anti-spam filter can delete the post a second
after it went out — the API reports success either way. So the delivery path
keeps a state, and the scheduled path acts on it.

- **Classes:** every send failure is classified (by Telethon error name, then by
  `code`) into `chat_forbidden` (muted / restricted to write), `chat_banned`
  (kicked, anti-spam channel ban, no admin rights), `chat_gone`, `topic_gone`
  (one forum topic closed/deleted — the chat is fine, `TOPIC_CLOSED` /
  `TOPIC_DELETED` arrive as code 406), `peer_flood` / `auth` (the ACCOUNT is
  restricted), `flood_wait` / `slowmode` (Telegram named the pause), `network`,
  `other`.
- **Per-chat state** (`publish_state`): `ok` | `blocked` (the chat refuses us) |
  `removing` (it accepts and deletes). A chat refusal blocks at once; an unknown
  or network failure only after `publish.FAIL_STREAK_LIMIT` (3) in a row; a
  success resets the streak. ONE deleted post sets `removing`
  (`publish.REMOVAL_LIMIT = 1`). A `topic_gone` failure (one forum topic
  closed/deleted) changes nothing here: the campaign re-picks a topic, the
  chat's health is untouched.
- **Per-account state** (`account_state`): `peer_flood` / `auth` pauses the whole
  reader account for `BOT_PUBLISH_ACCOUNT_PAUSE_HOURS` (24) — every chat, and the
  scheduler cannot bypass it. The chat's own flag is left alone: the chat is not
  at fault.
- **Pre-flight (scheduled runs only):** before a run whose chat has publication
  on, `runner._publish_preflight` checks, cheapest first: the account pause, the
  chat's flag, the read-back of the previous post, and finally ONE
  `get_permissions(entity, me)` request (cached `publish.PERMISSION_TTL`, 6 h).
  A refusal skips the WHOLE run (journaled as `summary_skipped` with
  `detail="<chat> publish <причина> (<origin>)"`) — the
  owner's decision: a scheduled broadcast exists for the chat, so its tokens
  must not be spent when the post cannot go out. `unknown` never blocks.
- **Read-back:** a successful send stores the returned ids (`publications.
  msg_ids`); the NEXT publication (or the pre-flight) reads them back with
  `get_messages(ids=...)` — `None` means the chat deleted the post
  (`removed_at`). No extra timers: with a daily broadcast the check runs daily.
- **Alerts** (group `publish` in `BOT_ALERT_KINDS`): `publish_forbidden`
  (per chat), `publish_removed` (per chat), `publish_account_restricted` (per
  reader), plus the generic `publish_failed` for the rest; `FLOOD_WAIT` alerts
  nobody. Dedup keys are per chat / per account, so one broken chat no longer
  hides the others.
- **Panel:** «📣 Публикации» — today's attempts (sent / failed by class /
  deleted), the account's pause, and the requester's chats with their state, the
  failure streak and the last result; a blocking chat has a reset button
  (`adm:pubreset:*`, also clears the cached permission verdict).
- `BOT_PUBLISH_PREFLIGHT=0` switches the pre-flight off (the refusal is then
  discovered on the send itself).

### Отчёт: раскладка и подпись бота

The digest text is built in `main.py`, and its chrome follows the REPORT's
language, not the interface's (`detect_chat_lang`): the reader of the report is
the chat, not the customer. The bot signature (`main.bot_footer_markdown` /
`bot_footer_mention` — the single place where `@ChatSummariBot` is written)
CLOSES the text in every format: files and telegra.ph, and the rich message,
where it is the last block INSIDE the label spoiler — a footnote, not a
headline. A rich digest split into several messages closes EVERY part with it:
only one part is ever published into a chat and only one is forwarded for the
50% share, so anti-spam meets one signature, while whichever part the user
forwards carries the bot's ad (21.11.2026). The note is italic and lowercase and
carries no robot emoji; the @username stays in normal weight. `signature_first`
and
`publisher._peel_footer` (the old «signature above the body, outside the
spoiler») are gone with their invariant. In Telegram the server turns the bare
`@username` into a mention, so no `t.me` link appears in the message.

### «Отправить в чат» и возврат за рекламу

A digest goes into a chat **from the user's own account**, and the service holds
no session of his for it. Publishing from a reader account happens only for an
admin owner, and in two shapes: the campaign (`BOT_OUTREACH`,
`docs/chat_select.md`; in `runner._run_for_owner` the per-chat publish switch is
honoured only for `cfg.is_admin(owner_id)`), and the button «📣 Опубликовать»
under a finished summary (`pubask:` → `pubgo:` / `pubnote:` / `pubskip:`). The
button ASKS first, in a NEW message (the summary itself lies under it and must
not be edited), then posts the stored snapshot of the chat's NEWEST digest
through `runner.publish_to_source` — the same path as the scheduled switch
(greeting, anti-flood slot, chat health, duplicate guard), and every status is
worded for the owner. `pubnote:` adds the owner's own line above the digest.

A `rich` digest lands in the chat as ONE message: the first part
with the bot signature and without the part numbering
(`publisher.source_message`, `rich_source` in the snapshot) — a split digest
must not arrive as a stack of identical-looking headlines (21.11.2026). A guest
gets the inline button «📤 Отправить саммари в чат» instead, and a stale press of
`pubask:` from a non-admin is refused. The old `pubsend:/pubok:/pubno:` answer
«published from the service account is gone» and stay dead deliberately: an old
«Да» in the chat history must not fire a post months later. `BOT_PUBLISH_INLINE`
(off by default) publishes a rich digest as the bot's inline result — no
Premium, no «Forwarded from» header, only a «via @bot» mark — and
`db.publication_msg_ids` keeps those posts out of the 50% share check.

The account that publishes is the CHAT's, not the owner's: `chats.reader` via
`engine.reader_for_chat` (a row without a pin keeps the owner's own account).
The campaign writes the TARGET's account into that pin right before a run
(`outreach_targets.reader` → `service/outreach.py::dispatch_target`), so a
campaign account posts — and campaign accounts are NOT admins and must not be:
the admin-role check belongs to the campaign OWNER, while the account that
writes is the one that joined the chat.

One way for a GUEST to post, one reward (the admin has the button above):

- **Button («📤 Отправить саммари в чат»)** — `switch_inline_query_chosen_chat`: the
  press opens ONE short screen — the reward and a single «Выбрать чат» button
  (`ui.cb_share_ask`, no «добавить текст» fork; owner's decision, 02.12.2026) —
  then the client asks which chat, and the inline query follows; Telegram
  delivers the chosen result as the user's own message (with a «via @bot» mark).
  Prerequisite: the owner enables inline mode in @BotFather (`/setinline`); the
  service reads `User.supports_inline_queries` from `getMe()` at startup
  (`cfg.inline_enabled`) and hides the button until it is on.
  Telegram reports the send with `chosen_inline_result` (**needs inline feedback:
  `/setinlinefeedback`** — otherwise nothing arrives). The update carries the
  user and the result id, never the chat. A split digest cannot ride inline as
  several messages, so the catalog offers the single chat copy (first part,
  signature inside, no part number) and the picker description says «часть 1 из
  N»: nothing is lost silently.
- **The manual forward is OUT of the flow** (owner's decision, 02.12.2026): the
  «Вернуть N % сообщений» button is gone from every screen, so a hand-forwarded
  copy is no longer claimed on demand. It never produced a claim in the live
  base — the refunds that did happen were all `inline`. The handlers
  (`sharego:`, `sharenote:`, `sharecheck:`) and the reader-side verification stay
  in place for keyboards already lying in chat history; the inline path needs no
  second press, because `chosen_inline_result` settles the refund by itself.

**The reward is a refund, not a grant.** The run charged its analysed messages
(`users.msg_used += charged`, `summaries.messages` keeps `usage['messages']` —
the raw count; the refund is computed from it, while the charge is the capped
`charged`), and once
the copy is confirmed, `BOT_SHARE_BONUS_PERCENT` (50) of that charge comes back
(`db.refund_messages` lowers `msg_used`). Nothing is payable without a real
analysis first, so the scheme is self-limiting; one refund per summary
(`share_bonus` UNIQUE (user, summary)).

**The confirmation is reader-side, only for the summary's own chat, and only
for the owner's own share.** Both shapes below share `ui._verify_forward` (the
forward shape is reachable only from keyboards already in the chat history,
since its button is gone): the reader account is a member of that chat (it made
the summary there), so it reads
the newest messages and accepts the first one that is BOTH the owner's own
message (`from_id` is his id — a share by anyone else pays nobody) AND marked by
Telegram as ours, in one of two shapes:

- **inline** (`via_bot_id` = this bot) — the message went out through the bot's
  inline mode. The catalog holds the user's own digests
  (`db.list_inline_summaries`) plus the ready commands the empty panel shows
  (`ui._inline_command_hints`); only a digest can pay, so a command hint is
  excluded by `ui._is_command_hint` and everything else is trusted without a
  text comparison. This is the «📤 Отправить саммари в чат» path; for a FILE-format
  summary (`html`/`md`) the catalog offers the report document itself
  (`InlineQueryResultCachedDocument` over the `file_id` stored in the payload
  when the bot delivered it), so the same mark appears for every format;
- **forward** (`fwd_from` points at the bot) — the owner forwarded a message
  from the DM with the bot. A forward may carry anything the bot ever sent (a
  menu, a notice), so the digest itself must be recognisable in it, and what
  identifies a digest depends on the delivery format (`ui._summary_markers`):
  a telegra.ph link for `telegraph` (exact, no text needed), the digest TITLE for
  `rich` — the outer spoiler's line (`ui._digest_title`), taken from the single
  chat copy (`publisher.source_message`) whenever the snapshot has one: that line
  is the same in every part of a split digest, while the «Темы по популярности»
  header under it belongs to the first part only, so a forward of ANY part counts
  (old snapshots keep the old header marker, `ui._header_html`, and a part other
  than the first is then unrecognised). The template draws that line, so a chat
  name of any length cannot drag body text into it; capped at
  `ui.SHARE_PREFIX_CHARS` = 60 as a safety net; the bot signature is no longer
  part of it, it closes the body;
  or the report FILE NAME for `html`/`md`, where the digest goes as a document
  and there is no text to compare at all (`ui._document_name` — a forward
  preserves the name). Markers are taken from the payload, never hardcoded, so a
  change of wording or of the report name cannot silently break the check; text
  comparison
  ignores whitespace, because the message is rebuilt block by block and the
  separators are the server's (`<details><summary>…</summary><p>…` becomes two
  blocks, and 18.11 two real shares were refused as «копии нет» because of
  exactly that). Known gap: a `html`/`md` summary delivered before the bot
  stored the report's `file_id` has nothing to offer, so «📤 Отправить саммари в чат»
  shows an empty picker for it. With the manual path out of the flow
  (02.12.2026) such a summary has no second way to be shared.

The window GROWS: the newest 10 messages, then 20, then 40
(`share.SHARE_VERIFY_BATCHES`), and each step reads only what the previous one did
not (`max_id`), so a copy near the end costs one request. The horizon is short
on purpose: the copy is a fresh message, and every wider window spends history
requests of the shared reader account. `chosen_inline_result` gives no chat id,
so the chat comes from the summary row, never from the caller: a share into any
other chat is not found and is not paid — the owner's rule «цитирование строго в
исходный чат». A scan is rate-limited per (user, chat) for a minute; an inline
send waits 1.5 s before the first look (the message reaches the chat a moment
after the pick). An unreadable chat is `unavailable`, never «вы не отправляли».

Limits: one refund per summary (`share_bonus` UNIQUE), at most
`BOT_SHARE_BONUS_PER_DAY` a day, `BOT_SHARE_BONUS_PERCENT` of what the analysis
really charged. The mark is per CHAT, not per digest, and it only counts while
it is inside the scanned window: one confirmed share can cover several summaries
of that chat as long as the mark stays among the last 40 messages (owner's
decision, 19.11 — a false refusal costs a conflict with the user, a false refund
costs at most half of a spend that really happened). A share into a channel «as
the channel» has no user sender and is therefore not counted.

**The refund waits for the copy to survive a day.** The inline pick (or a press
on a keyboard already in the history — the forward shape) only CLAIMS the
refund: `share_bonus` stores the proof (`chat_id` +
`msg_id`), the amount, `state='pending'` and `recheck_at` =
`BOT_SHARE_HOLD_MINUTES` (1440) ahead, and the user is told at that moment that
the messages come back in a day (`share.refund_pending`). `ui.recheck_shares`
(a pass in `bot_service.py` every 5 minutes) then makes one
`get_messages(ids=...)` request per due claim and pays it with
`db.refund_messages`; only a MISSING id triggers the full search (the copy may
have been deleted and re-posted). A copy gone for good closes the row as
`revoked` and pays nothing — nothing has to be taken back, so the user is never
in debt over a share (`share.recheck_revoked`, wording neutral: Telegram does
not say who deleted the message). The inline path needs nothing extra: the chat
and the message came from the reader, not from the update, so
`chosen_inline_result` is settled exactly like a forward. An unreadable chat is
not a verdict: looked at once more an hour after the due moment, which is also
the deadline — then paid without proof. Money is never refused on a guess, and
a shorter interval would only spend requests on a chat that a second look cannot
save. Pending and revoked rows are
left out of `db.share_bonus_of` and only `kept` rows count in the admin totals;
«one refund per summary» stands, so a revoked one cannot be claimed again.

### Расписание (`service/scheduler.py`)

One `CronTrigger` per `schedules` row (MSK). `schedules.days` — ISO weekdays
('1' = Monday … '7' = Sunday), comma-separated; NULL/'' means EVERY day, and a
full week is stored as empty, so old and new rows behave alike. The trigger gets
NAMES (`days_cron` → `mon,wed`): APScheduler and Vixie cron number weekdays
differently, and that difference silently moves a digest to another day.

`schedules.min_messages` is the message threshold. It is measured from the last
PUBLICATION into the chat (`db.last_publication_ts`, any origin: this schedule,
the campaign, an inline share), falling back to the last digest when nothing was
ever published — not from the newest summary, because a summary the owner read
alone never reached the chat. One read of the newest N (`outreach.count_new`,
no tokens); no anchor, no reader, a failed read or a nonsense value all let the
run go — a bar that cannot be measured must not silence a schedule. The skip is
silent for the user: log line + journal `schedule_skipped` with `new`/`need`.

**Three modes, one row.** Time only — fires by the clock. Time and threshold —
fires by the clock, and only if the bar is reached (this is what «Example
Сообщество» used). Threshold only (`hhmm` is empty) — fires as soon as the bar
is reached, at any hour: `ScheduleRunner.count_check`, a pass every minute from
`bot_service.py`, takes `BOT_SCHEDULE_COUNT_PER_PASS` rows (the least recently
checked first, `schedules.last_count_at`) and starts the run when the count
covers the bar. The cap is what keeps a hundred users with ten schedules each
from becoming a burst of history reads: a row waits its turn instead of every
row checking every minute. A row with neither a time nor a threshold cannot be
saved.

`schedules.period = 'since'` is the «since the last publication» window: the
period is resolved at fire time (`_since_window`) from the last publication and
is NOT capped by days — a long silence is covered whole, otherwise its oldest
days would be silently dropped. The digest is bounded only by
`BOT_SCHEDULE_SINCE_MAX_MESSAGES` (250), because the size of that window is
chosen by the chat, not by the owner; 0 lifts the cap. A period the owner set
explicitly (a message count, a range, a time window) is never cut by this
ceiling — that is his own choice. With no anchor at all
(nothing ever published or summarized) the period is a plain count of the
newest 250 messages — the same ceiling, so the first digest is never bigger
than a regular one.

The wizard is chat → volume → threshold → period (days and time together); the
row is written only at the end, days start with the whole week marked («ОК» =
daily), an empty selection is refused, and «ОК» without either a time or a
threshold asks for the time instead of saving a row that could never fire.
Both the end of the wizard and any single-field edit land on the ROW'S OWN CARD
(the description of what was set, plus the edit buttons; «ОК» returns to the
list), so the result is visible at once and the next field is one press away.
A time input accepts any separator people type (`07:15`, `7.15`, `07-15`,
`7 15`, `07ч15`) and the compact `715`/`0715`.
`UNIQUE(owner, chat, hhmm, period)` still ignores the days.

## Core seams (`main.py`)

`run_analysis(chat_id, chat_name, …, client=, publisher=, usage_sink=,
excluded_users=, priority_users=, role=, provider=, model=, forum_topic_id=)`;
`collect_messages(…, client=, forum_topic_id=)`; `optimize_messages(…, excluded_users=,
priority_users=)`; `create_summary(…, provider=, priority_users=)`;
`resolve_role_model(core, role, provider, model)`;
`estimate_total_ai_processing_seconds(core, chunks)`.
Model slots: `ADMIN_LLM_PROVIDER/ADMIN_MODEL`, `GUEST_LLM_PROVIDER/GUEST_MODEL`,
plus the shared fallback `LLM_RESERVE_PROVIDER/LLM_RESERVE_MODEL`
(`main.reserve_model`, used when a slot's provider has no live key; the alert
class `llm_reserve` names such a switch).

UI answers callbacks tolerantly (`ui._ack`, `runner._notify`): a stale or
duplicate callback query must not abort a handler (Telegram rejects
answerCallbackQuery for an old query).

## RAG over the chat archive (`core/rag/`, `service/rag_*.py`)

A question over previously indexed chat messages returns a short answer with
links to the exact source messages. It is a deterministic retrieval pipeline
(FTS5 + local ONNX vectors + RRF), not a framework, and it is isolated per
owner. Defaults in code: `BOT_RAG_ENABLED=0`, `BOT_RAG_ADMIN_ONLY=1`; the
tracked `BOT_CONFIG.txt` currently enables RAG for all users
(`BOT_RAG_ENABLED=1`, `BOT_RAG_ADMIN_ONLY=0`). Access follows those settings.
A successful archive answer spends the shared message balance
(`users.msg_used`) for the unique evidence messages passed to the model;
refusals/errors/no-evidence are not charged. Archive questions are not
deducted from `usage`; an LLM answer does record provider tokens in
`token_usage` with `runs=0` on the MSK day.

- **Configuration layers.** `service/bootstrap.py::build_runtime` loads the
  secrets file once, builds `Config` (`Config.from_env`) and `CoreConfig`
  (`main.new_core(model_config_file=...)`), and reports both validations
  through one path. The two views stay separate: `CoreConfig` (core tools/tests
  need it without the service) owns `core.config.CORE_ENV_KEYS` and
  `core.generation.MODEL_CONFIG_KEYS` (the single owner registry for
  `MODEL_CONFIG.txt`), while `Config` owns `service.config.SERVICE_ENV_KEYS`
  (secrets + env fallback) and `SERVICE_SETTING_KEYS` (`BOT_CONFIG.txt`, which
  wins over env). Shared pure parsers live in `core/config_parse.py` with
  strict helpers (raise `ValueError`, service layer) and lenient helpers
  (return `None`, core/validation path); no defaults or precedence changed.
- **SQLite concurrency.** All connections to `bot_service.db` (the async
  `Database`, backup export/restore, and the CLI ops writers) use one explicit
  `busy_timeout` policy: `SQLITE_BUSY_TIMEOUT_MS = 10000` in
  `service/db_common.py`, set right after connect because the background RAG
  queue and UI writers share the same SQLite file. WAL and
  `synchronous=NORMAL` stay as before.
- **Config and model.** `MODEL_CONFIG.txt` carries the model profile
  (`RAG_EMBEDDING_MODEL`, revision, ONNX variant, dimension, max tokens,
  query/passage prefixes, pooling/normalization, `RAG_CHUNKER_VERSION`);
  `BOT_CONFIG.txt` carries `BOT_RAG_*` flags, model directory, thread/batch
  limits, retrieval knobs and caps (`SERVICE_SETTING_KEYS` + `Config`). The
  model files are downloaded once by `tools/rag_model.py` into
  `BOT_RAG_MODEL_DIR`; `core/embeddings.py::validate_model_dir` refuses a
  missing/partial model, a wrong manifest dimension/variant/revision or a file
  checksum mismatch. A configured profile fingerprint covers model id,
  revision/variant and dimension. Model files are never committed or backed up.
- **Encoder.** `core/embeddings.py::LocalEmbedder` uses ONNX Runtime on CPU,
  `tokenizers` and `numpy` (no `torch`/`transformers`, no network at
  inference). One session is loaded lazily per process, on a dedicated
  single-worker executor guarded by a semaphore; `threads` is capped at 2.
  E5 applies `query:`/`passage:` prefixes from the profile; mean-pool with the
  attention mask, L2-normalize, validate output shape/dimension/finiteness.
  Indexing logs batch count, token count and duration only — never message text
  or vectors. `bot_service.py` warms it up at startup when RAG is enabled; if
  the model is missing or invalid it logs an error and keeps lexical-only mode
  instead of crashing.
- **Archive data and lifecycle.** Tables in `service/db_schema.py`:
  `rag_chat_state` (one row per owner/chat; created/updated automatically
  after a successful summary when RAG is enabled, with topic, active
  generation, embedding profile, cursor, status/error), `rag_messages`
  (normalized source messages with sender/date/reply/permalink),
  `rag_rebuild_messages` (staging for paged full rebuilds), `rag_chunks`
  (tokenizer-aware chunks, message ids, hashes, packed float32 vectors,
  generation), and FTS5 `rag_chunks_fts`. Explicit admin actions remain the
  archive screen's index/rebuild/delete controls; there is no separate opt-in
  step before the first automatic archive. FTS DDL, cleanup triggers and all RAG queries live in
  `service/db_rag.py::RagQueries`. FTS5 is probed on `Database.connect` and
  backup restore; a build without FTS5 still starts and lexical retrieval
  degrades to empty. Every SQL read/write carries the authenticated owner id.
- **Freshness reconciliation (edits/deletes).** `service/rag_sync.py` runs as a
  low-priority pass from the RAG queue worker after pending incremental work
  and while summaries are idle. It checks due enabled/non-campaign archives
  (interval `BOT_RAG_SYNC_INTERVAL_HOURS`, 0 disables; bounded
  `BOT_RAG_SYNC_CHATS_PER_PASS`; stale embedding profiles and `indexing` rows
  skipped), fetches the stored message ids in `BOT_RAG_SYNC_BATCH_MESSAGES`
  batches via `get_messages(ids=...)`, and compares hashes using the same
  `archive_message_text` + `message_content_hash` path as indexing. Membership
  is checked with the indexer rules before hash fetching; a forum topic compares
  only its stored topic snapshot. A missing or changed message triggers one full
  paged rebuild followed by the same chat/DB limit helpers as the queue/UI;
  failure applies bounded backoff (`sync_failures`, `last_sync_error`,
  `last_sync_at`) and `RagIndexBusy` is not counted against `checked` or
  `chats_per_pass`, so a busy chat cannot block other due chats. Message text is
  never logged or stored in sync state; before the next check the snapshot can
  be stale and the admin rebuild button gives an immediate fresh snapshot.
- **Collection and filtering.** `core.collect.collect_archive_messages` is a
  separate collector (not `collect_messages`): structured sender id/name,
  permalink, `reply_to`, topic id, `min_id` cursor, `max_id` upper bound and
  period/limit, reusing the reader/`_iter_source` seam and the 500-message
  forum-topic cap; it never auto-loads reply parents.
  `core.collect.archive_message_text` is the single public text-extraction
  helper reused by indexing and sync. `service/rag_index.py` applies the per-chat
  `filters` excluded list (with global fallback), stores only usable text,
  drops excluded senders (their reply id alone remains), and deliberately does
  **not** apply the summary `is_noise_message` filter — short raw facts matter.
- **Chunking and indexing.** `core/rag/chunking.py::chunk_messages` measures
  tokens with the model tokenizer, targets ~350–400 tokens, caps at 20 messages
  and overlaps by 2 messages, splits long messages into same-id continuation
  pieces, and hashes chunker version + message ids + message content hashes +
  rendered text. `service/rag_index.py::run_index_job` resolves chat/pinned
  reader/membership through `service/engine.py`, reads the topic with
  `db.get_chat_topic`, embeds outside the DB transaction, then commits messages,
  chunks, FTS and cursor atomically per batch. Incremental runs advance
  `last_message_id` only on committed batches; a failed batch keeps the old
  index and `status='failed'`, retry resumes from the committed cursor. A full
  reindex pages newest-first through the available history within
  `BOT_RAG_RETENTION_DAYS` and `BOT_RAG_REBUILD_MAX_MESSAGES` (0 = no total
  cap; `BOT_RAG_MAX_INDEX_MESSAGES` is the page/batch ceiling), stages each
  page in `rag_rebuild_messages` so the whole snapshot is never in memory, and
  chunks/embeds staged rows in batches into a new generation while the old one
  stays readable. It swaps `active_generation`/profile/cursor atomically at the
  end, moves staged messages into `rag_messages`, prunes old generations, and
  on failure discards the incomplete generation (chunks, FTS and staging).
  Forum topics remain a single bounded newest-500 read. One job per
  `(owner_id, chat_id)` and per reader account; progress callbacks are
  throttled; shutdown drains `index_in_flight` without blocking/releasing
  summary slots. The queue coalesces waiting duplicates and remembers a key
  enqueued while its job is `_current` in `_rerun` for exactly one follow-up
  run; `stop()` logs pending/current/rerun keys (ids/counts only) and honestly
  drops in-memory work (Task 2 recovers only `indexing` rows).
- **Retrieval and answer.** `core/rag/retrieval.py` builds FTS queries only from
  quoted user terms (raw operators never pass through), applies a documented
  bounded Russian prefix heuristic for long Cyrillic terms and emits FTS5
  prefix queries (`"prefix"*`; DDL has `prefix='2 3 4 5 6 7 8'`, old tables are
  migrated idempotently; `tools/rag_eval_build.py` keeps its deliberately
  different AND/stopword query untouched). Vector scoring selects only
  `id/chat_id/embedding` rows and uses a vectorized exact cosine ranker with the
  old malformed-row skip semantics; full chunk rows for top vector candidates
  are loaded owner-scoped before dedupe/diversify/context expansion. It fuses
  lexical+vector lists with RRF (k=60), dedupes overlapping
  chunks, diversifies by chat, caps context expansion from neighbouring
  `rag_messages`, and caps total context characters. A stale model/chunker
  skips only the vector branch; lexical search still works. No candidates means
  no chat-model call. `core/rag/answer.py` builds the numbered evidence prompt
  from `RAG_PROMPT.txt` (restart-loaded like `PROMPT.txt`), treats message text
  as untrusted data, and validates deterministically: the exact localized
  refusal is accepted without a citation, every other non-empty answer needs a
  valid `[S#]` marker, unknown markers are removed, and an uncited answer falls
  back to refusal plus offered sources. `service/rag_dialog.py::RagDialogStore`
  keeps a bounded in-memory conversation history (turns/TTL config
  `BOT_RAG_DIALOG_TURNS`/`BOT_RAG_DIALOG_TTL_MIN`, no disk table), keyed by
  `(owner_id, chat_id, rag_chat_state.archive_uid)`; `archive_uid` changes on
  full rebuild/topic change/recreation, so stale history is ignored even if
  not expired. Prior turns are context only: citation markers are stripped
  from old answers before prompting, only current sources are numbered S1..Sn,
  and the merged `search_query` (current + recent user questions, capped) is
  used for retrieval while the displayed question stays unchanged. Incremental
  refresh keeps the same UID/history; restart clears the in-memory store.
  Answers call the existing role model/
  provider path (`main.resolve_model_with_reserve`, key rotation, deadline,
  retries); if the provider omits usage, `service/rag_query.py` records a
  documented character-based estimate and logs that it was estimated. Model
  text and chat text are escaped through `service/htmlsafe.py`; citation links
  are built in code from stored permalink/message id, never from model output;
  `core.render.split_telegram_html` is the public Telegram-safe splitter.
- **Cleanup and backup.** Disabling/deleting an archive deletes state,
  messages, chunks, staging and FTS rows in one transaction. DB triggers
  `rag_chats_delete` and `rag_chats_topic_update` clear a chat's RAG rows on
  every chat-removal path and on topic set/change/clear. RAG tables are not in
  `service/backup.py::TABLE_COLUMNS`; `backup.restore(force=True)` explicitly
  clears all of them (including FTS and staging) before importing a snapshot
  (`docs/backup.md`). Startup recovery resets interrupted `status='indexing'`
  rows to `failed` and discards staged generations, preserving the active
  generation. `BOT_RAG_DB_MAX_MB` pruning is owner-scoped (one owner's indexing
  never deletes another owner's archive); the retention sweep stays date-based
  and global by policy. `VACUUM` rewrites the SQLite file, so tests assert
  logical rows/content, not file bytes.
- **UI.** `service/ui_rag.py::register_rag_handlers` is called from
  `service/ui.py::build_router` (no separate router wire in `bot_service.py`).
  It adds the per-chat menu and ready-summary button «🔎 Спросить по чату» when enabled (no
  global menu button and no separate chat/period filter screen), the
  question → searching → answer flow with source links and coverage (plus
  bounded per-chat dialog memory from `UiState.rag_dialog`), and the
  chat-settings action «♻️ Индексировать» (and «♻️ Пересобрать» when an
  archive already exists) with status/messages/chunks/date coverage/last
  error, and «Удалить индекс» with confirmation. UI composition boundary:
  `service/ui.py` keeps router composition, onboarding/menu/help and the
  chat-add entry points thin; Guest Mode lives in `service/ui_guest.py`,
  inline queries in `service/ui_inline.py`, and plain-link/invite handling in
  `service/ui_links.py`, each registered through `register_*_handlers`. The screen shows «нужна переиндексация»
  whenever the model/fingerprint/chunker differs from the configured profile,
  and discloses before indexing that embeddings are local while raw texts are
  stored locally and questions, retrieved fragments and a bounded number of
  recent dialog turns go to the chat model provider. One
  archive question in flight per user is enforced (`UiState.rag_in_flight`);
  `/ask` is deliberately not added to the global `MENU_COMMANDS`. Help has an
  «🔎 Поиск по архиву» / «🔎 Archive search» section (`help.section.rag`,
  `help.rag.text`).
- **Evaluation.** `tools/rag_eval.py` reads an evaluation set stored outside
  the repo (questions with gold message ids), runs lexical/vector/hybrid
  retrieval modes and reports recall@10, MRR, citation/refusal rates and
  latency. The real 30–50-question Russian set, E5-vs-MiniLM comparison and
  scale benchmark gate remain open decisions before enabling for guests.

## Outgoing messages: HTML safety

The UI bot sends with `parse_mode=HTML` (`DefaultBotProperties` in
`bot_service.py`), so one raw `<` inside a template is enough for Telegram to
reject the WHOLE message: the user sees nothing at all, and the only trace is
one log line («can't parse entities: Unsupported start tag»). This is not a
cosmetic defect — it once left a quota-exhausted guest with no reply to
`/start` at all.

Two guards, both in `service/htmlsafe.py`:

- `escape_html(value)` — foreign data (a chat title, a user display name, a
  filter value typed by hand, an exception text) is escaped where it enters a
  message body. `ui._chat_title_html` is the title variant; button labels keep
  the plain `_chat_title`, because keyboards are not parsed by Telegram and
  escaping there would show `&lt;` literally. `tests/test_bot_service.py::
  test_i18n` also rejects any catalog wording with a raw `<` outside a
  supported tag.
- `SafeBot` — a `Bot` that, on a markup refusal only, re-sends the same call
  with `parse_mode=None`. Delivery beats formatting; the fallback is journaled
  (`html fallback: SendMessage re-sent without markup`) without the text, and
  every other refusal is passed through unchanged.

Alerts are unaffected: `service/alerts.py` sends plain text on purpose.

## Logs

Two layers with different purposes: the **file log** is for diagnosis (stack
traces), the **DB journal** is the audit trail (who did what).

**File log** — agent-readable, no privileges:

```bash
tail -f /var/log/chatsum-bot-service.log        # live
tail -n 200 /var/log/chatsum-bot-service.log    # last lines
```

The unit writes stdout+stderr there (`StandardOutput=append:`,
`StandardError=append:`); the file is `0644`, rotation via
`/etc/logrotate.d/chatsum-bot-service`. Our own lines are one event each
(`service/log.py::ev`); secrets and message text are never logged. An unhandled
update error keeps its full traceback here — `service/errors.py` logs it with
`exc_info` before journaling the short line.

**Journal (DB `events`)** — one row per user action, written by
`db.log_event` through the never-raising wrappers `ui._rec` / `runner._record`
(a journal failure must not break the user flow). Vocabulary (full table in
`docs/backup.md`): `register`, `start`, `access_denied`, `invite_*`, `add_chat`,
`guest_chat`, `chat_joined`, `chat_timeout`, `chat_removed`, `filter_changed`,
`prefs_changed`, `schedule_added|updated|removed|skipped|notice`,
`publish_source_changed`, `summary_start|queued|done|error|denied|busy|timeout`,
`summary_skipped` (a scheduled run skipped before tokens: the publication
pre-flight refused, `detail` = `<chat> publish <why> (<origin>)`, or the model
has no live key, `detail` = `<chat> model <why> (<origin>)`),
`share_claim` and `share_refund` (a claimed / paid share of a digest into its
own chat: `summary=… chat=… +N/M (inline|forward)`), `share_revoked` (the copy
did not survive the hold), `publish_done|failed|denied|unavailable|skipped`
(`publish_done` carries the `route`, `publish_failed` the error `class`),
`topup_paid|granted|refunded`, `grant_notice|grant_notice_skipped|grant_notice_failed`,
`refund_notice|refund_notice_failed`, `payment_notice|payment_notice_failed`,
`payment_invoice|rejected|support_request`, `plan_notice|plan_notice_failed`,
`outreach_verdict`, `outreach_notice`, `outreach_handover`, `outreach_daily`,
`outreach_restore`, `llm_key_response`, `admin_action`, `alert`, `error`.
`summary_done` carries both `messages=` (sent to the model) and `charged=`
(only when they differ) plus the budget left; `summary_error` keeps the model's
full error texts (bounded by `db.EVENT_DETAIL_MAX`);
`summary_error` is also written when the core raises (the run path catches it,
notifies the user and lets the traceback go to the file log). The admin panel
«Панель → 📜 Журнал» shows the rows (all users / one user). Retention:
`BOT_EVENTS_RETENTION_DAYS` (90) — older rows are pruned at startup and when
the panel opens (`db.prune_events`); the CSV archive keeps them (see «Backup»).

**Screen trail (`ui_nav`)** — answers a question the journal cannot: which
screens a user opened and where he stopped. The journal logs only actions with
a consequence, so help, the limit screen, settings, the chat card and the
period picker left no trace at all. `ui.NavMiddleware` (registered on messages
and on callback presses, before the handlers, so a refused press is recorded
too) folds a press into a stable screen code, and `db.log_nav` counts it into
one row per `(user, screen)`. Two kinds of press reach it:

- a callback button — `ui.nav_screen` takes the longest literal prefix from
  `NAV_CODES`, so ids never reach the table (`chat:12345` → `chat.card`);
- a reply-keyboard key — the client sends it as plain text, so the label is
  looked up in `ui_state.reply_screens` (cancel, sample, menu); the label is our own
  wording, never user text. Without that the first screen of a newcomer left no
  trace at all, and a pushed key read in the file log as typed text
  (`button <screen>` now, `text_input` before).

Screens behind no button are written explicitly by `ui._nav`: `chat.add` when
the add form opens (via `/start` for a novice — his first screen),
`onboarding.chat_shared` for the platform picker and `text.idle` for a stray
text. The user card shows the block «🧭 Экраны» in the order of the first
visit, the last press, and the journal totals (`events_total` + last kind); the
panel shows `db.count_start_only_users()` — «вошли и нажали только /start»
(заблокированные и админы не считаются). Retention as for the journal
(`db.prune_nav`); the CSV backup deliberately does not carry it.

**Alerts to the admins** — `service/alerts.py` turns a user's problem into a
message: a DM to every id in `Config.admin_ids`, or a single channel/group when
`BOT_ALERT_CHAT_ID` is set (the bot must be an admin with post rights there), and
optionally through a dedicated bot (`BOT_ALERT_BOT_TOKEN`, a secret; send-only,
never `getUpdates`, so it cannot clash with a running bot). The message carries
the diagnostics inline (a `.txt` attachment only when it does not fit):
`truncation` (a cap the user was never asked about — a scheduled run or a time
period), `publish_failed` / `publish_unavailable`, `publish_forbidden` /
`publish_removed` / `publish_account_restricted` (see «Publication health»;
with an ops group configured these `publish_*` kinds go there instead, see
«Service messages for the owner»),
the model error classes
(`llm_auth` / `llm_quota` / `llm_transient` / `llm_other` / `llm_reserve`,
classified by `main.classify_llm_error` over `usage_sink['errors']`), `crash`
(the core raised — the traceback rides along) and `startup` (a model slot has no
key; an offline check at boot via `main.llm_key_status`, so it costs no request
and no delay). `backup` (`backup_push_failed`: the CSV copy did not reach
GitHub), `join` (`join_failed` / `join_account`: the shared guest reader could
not be brought into a chat, or Telegram restricted the account),
`signup` (a new user registered, with the signup budget), `payment` (Stars were
received and the message budget credited; `payment_issue` covers a failed
ledger reconciliation) are not all problems, but events the owner asked to see;
their dedup key is the user id / the charge id, so the cooldown never merges two
different users or two purchases of one user.
`main.run_analysis` reports a cap through the additive seam
`usage_sink['truncated']` (kept/requested) and the provider through
`usage_sink['provider']`. Anti-noise: one cooldown per subject
(`BOT_ALERT_MIN_INTERVAL`), with the suppressed count reported in the next
message, so one dead key cannot flood the admin. `BOT_ALERT_KINDS` switches the
classes off. Every sent alert is journaled as `alert`, and a failed send is
logged and swallowed — it must never break the user's run.

If the unit is switched back to `StandardOutput=journal`, reading needs root or
the `systemd-journal` / `adm` group:

```bash
sudo journalctl -u chatsum-bot-service -n 200 --no-pager -o cat
```

Extra groups apply only to **new login sessions** — the agent's tmux session
predates any `usermod -aG`, so prefer the log file.

## Service messages for the owner (ops channel)

Not every message for the owner is an alert. `service/ops.py` delivers the
rest into one Telegram group, split into forum topics — one topic per message
class, so a class is read in one place and a failed class is silenced
separately from a working one.

**Setting:** `BOT_OPS_CHAT_ID` in `BOT_CONFIG.txt` (`@name`, `t.me/name` or a
`-100...` id). It is deliberately non-secret and tracked: the id is what an
agent or a tool needs to know where to write. Empty — those messages keep
going to the owner's DM. The bot must be an admin of the group with the
**«Manage topics»** right (`createForumTopic` refuses otherwise).

**Catalogue** (`OPS_TOPICS` in `service/ops.py`, titles are Russian on
purpose — a topic name is created once and outlives any UI language change;
they carry **no emoji**: the icon is the topic's own colour, which
`createForumTopic` sets, so a name is a label and never has to be matched):

| slug | topic | what lands there |
|---|---|---|
| `verify` | Проверка чатов | the captcha list (`outreach.verify_notice`), and a CAMPAIGN chat whose join request was never approved (its routine: the same list already stands in the report) |
| `failures` | Сбои запусков | `publish_*` alerts (instead of the alert channel), and the service's startup notice |
| `letters` | Письма | admin letters (written by the owner or an agent, see «Writing into a topic» below), replies under our published digests (`outreach.replies_tick`), and the morning «Переговоры» digest — which is skipped on a day when it has nothing to say: no draft waits for the owner and the picture did not change (a week of silence still gets one line). Every message of this topic is headed by the account it belongs to (`ops.account_text`): the topic mixes letters sent from one account, answers read on another and replies under a digest published by a third, and a first line without a name made the owner guess (his rule, 02.12.2026). The name is the live `@username` learned at startup, without the «@» |
| `guests` | Гости | a GUEST's chat that did not connect: the add failed, the invite died, the approval never came — the owner may have to write to the person |
| `dialog` | Переписка с гостями | what the bot told a guest and what the guest answered (`service/guest_talk.py`), kept apart from the `guests` work list |
| `campaign` | Рассылка | a background run's progress and the digest it produced (`origin=campaign`), kept out of the owner's DM; the daily report (below); the daily plan top-up and the daily joined report |

A line that needs a hand names the ACCOUNT that must act
(`engine.reader_label`, names learned at startup): a captcha is passed inside
that account's own Telegram, and another account's check does nothing. Every
message of the `letters` topic carries that name as its FIRST line
(`ops.account_text`, no «@» — a label, not a link); a note an agent writes into
that topic by hand is expected to open the same way.

**The daily report** (`service/daily.py`) goes into `campaign` at
`BOT_OUTREACH_DAILY_HOUR` (10, MSK): joins made and refused with the reasons,
the queue by who has to act, publications and deletions, live chats — and the
supply of untried chats. It is sent from the campaign loop, so the hour is a
gate and not a separate timer, and the `settings` key
`outreach.daily_report_day` makes it exactly one message a day across
restarts.

Every «за день» number comes from a TIMESTAMP (`joined_at`, `publications.ts`,
`removed_at`, `events` rows of kind `outreach_verdict`), never from a counter
like `posts_ok` — a lifetime total would print the same figure every morning.
The report covers the days since the previous one, so downtime loses nothing.

**Supply** is the answer to «пора искать новые каталоги»: `service/pool.py`
reads `BOT_OUTREACH_POOL` (the finder's CSV files), subtracts every chat the
campaign has ever touched, and applies the PLANNER's own rules
(`tools/make_plan.py::pick`) instead of a second opinion. Under 200 untried
chats the report says so out loud; a missing file reads «не удалось посчитать»,
not zero.

**Topic ids** live in the DB (`settings`, keys `ops.topic.<slug>`): Bot API
cannot list forum topics, so the id is the only handle. A missing topic is
created on first use; a topic deleted by hand answers «message thread not
found» — the id is forgotten, the topic recreated and the message retried
once. `tools/create_ops_topics.py` creates every class up front (idempotent,
skips a class that already has an id).

**Writing into a topic without the token.** The bot token is a 0600 file owned
by the service user, so a script run by anyone else cannot post to the channel —
and must not read the secret either. Two ways in, only one of them sudo-free:

- **The outbox** (`ops/outbox/`, `service/ops.py::spool_tick`) — no sudo. A file
  named `<topic>--<anything>.md` is picked up by the running service every 20
  seconds, sent to that topic as HTML, and moved to `sent/`. An unknown topic or
  an empty file goes to `dead/` with a log line; a failed send stays in place for
  the next pass. This is the path for agents: write a file, nothing else.
- **`tools/ops_send.py`** — one message straight from the command line, for the
  owner (`sudo ./venv/bin/python tools/ops_send.py --topic letters --file note.txt`).
  It needs the token, hence sudo; it reads the topic id from the DB like the
  runtime and creates the topic if it is missing.

**Routing.** `outreach.verify_notice` → `verify`; a membership watch that stops
waiting for approval → `verify` when the chat is a CAMPAIGN target and `guests`
when it is a guest's own chat (`db.find_outreach_target` decides);
`outreach.replies_tick` → `letters`; a campaign run's output →
`campaign` (`runner._run_publisher`); `alert_service.notify` sends the `publish_*`
kinds (`alerts.OPS_KINDS`) to `failures` instead of the alert chat: one copy of
a failed post, not two — the DM line that used to repeat it is gone. Everything
else stays in the alert channel.

**What stays in the DM on purpose:** screens and notices carrying inline
buttons (menu, chat card, schedules, the summary's own share and back row, the
top-up and connect buttons). Their callbacks edit the message they sit on; in a group
the navigation would break.

**Fallbacks:** a group that refuses the message falls back to the owner's DM
(`ops send failed` in the log), and a `publish_*` alert that cannot reach the
topic falls back to the alert channel. One copy normally, never zero.

**Posting as an agent** — no bot token involved (the token stays in
`/etc/chatsum/chatsum.env`, root-only); sudoers allows exactly this command:

```bash
sudo -n /home/chatsum/git/ChatSum/venv/bin/python /home/chatsum/git/ChatSum/tools/post_ops.py --topic letters "text"
```

## Backup (CSV in git)

The DB is **never** committed (binary state, personal data); its text export is.
`service/backup.py` runs from `bot_service.py::backup_loop` every
`BOT_BACKUP_INTERVAL_MIN` (10) into `BOT_BACKUP_DIR` (`backup/`); an empty dir
value disables it. A failure is logged and never stops the service.

- `backup/state/<table>.csv` — a snapshot of the whole **state** (see the table
  list in `docs/backup.md`), rewritten only when its content changed, so an idle
  run leaves git untouched. It carries the chat pins (`chats.reader`,
  `chats.topic_id`, `chats.topic_title`, `chats.left_at`), the campaign tables
  (`outreach_*`), the publication health and the guest add records, so a move to
  a new server keeps every decision the service has made;
- `backup/events/YYYY-MM.csv` — the journal archive: rows are only added, and
  the DB retention does not apply to it. Logs are not part of the state
  snapshot and are not needed for a move.

`share_bonus` (paid refunds with their proof message and pending re-check), the
weekday/condition columns of `schedules`, `summaries.messages` (the charge a
refund is computed from) and the join-request watcher columns of `memberships`
are part of the export: without them a restore would forget that a summary was
already refunded, turn weekly digests into daily ones, reset a pending join
request to zero, or read every chat with the owner's account.

Live invite links (`pending_invites`, `guest_joins.ref`,
`outreach_targets.invite_link`) are exported too — the owner's decision of
2026-12-01: the copy must lose nothing. That makes `backup/` (and its git
history) as sensitive as the private chats it opens; it must stay in the
private repository.

The export reads one transaction (consistent snapshot, WAL) and writes through a
temp file + `os.replace` (atomic, owner-agnostic). Empty field = NULL in both
directions; `summaries.pub_payload` goes to its own file to keep the summary
rows readable. Format and event vocabulary: `docs/backup.md`.

The rebuildable RAG archive (`rag_chat_state`, `rag_messages`, `rag_chunks`,
`rag_chunks_fts`) is NOT part of the CSV state snapshot. On a fresh database
`db.SCHEMA` creates empty RAG tables; on an existing database
`backup.restore(force=True)` explicitly clears all RAG tables (including FTS)
before importing the snapshot, so old private indexed text cannot survive a
restore. Details: `docs/backup.md`. Not restored: Telegram
sessions (`ADMIN_TELEGRAM_SESSION`, `GUEST_TELEGRAM_SESSION…2..10`,
`USER_READERS`, only `/etc/chatsum/chatsum.env`) and report files on disk
(`summaries.file_path`); telegra.ph links keep working. The service commits and
pushes `backup/` itself when `BOT_BACKUP_GIT_PUSH=1` (the tracked config has it
on); with the flag off the owner commits it by hand — a local commit dies with
the server.

## Chat discovery and outreach campaigns

Choosing and adding chats — the pool finder (`tools/find_chats.py`), the campaign
plan file, the campaign loop, join pacing, the content probe and the report —
lives in **`docs/chat_select.md`**. It is a separate path from the service: its
own files, its own tables, and nothing there changes the invariants above.

## Tests

`./venv/bin/python tests/test_bot_service.py` — plain assert, **no network**.
Importing `main.py` is side-effect free: it reads no secrets and validates
nothing (`validate_config` runs from `load_env_config`, which the entry point and
the tools call). The suite therefore sets its own placeholder environment values
in-process and never touches a real secrets file. RAG test groups cover config/
profile rewrite, chunking, local encoder mocks, FTS/owner isolation/cleanup/
backup restore, retrieval fusion, indexing generations/resume/drain/accounting,
citation validation and UI gates; the real ONNX smoke test is opt-in
(`BOT_RAG_LOCAL_SMOKE=1`).
