# Choosing and adding chats (their own account)

How public group chats are found, chosen, entered, and served by a digest — and
what each side owns. This is the single place for the topic: it absorbed the
"Chat discovery" section of `docs/AlgDescription.md` and the former
`docs/plan.md` / `docs/report.md` (the report lives in the campaign's CSV files
now, not in a document). `docs/plan.md` holds the current implementation plan
and `docs/report.md` the implementation report.

Next door: `docs/AlgDescription.md` holds the service's own invariants
(deployment, roles, DB, quota, publication health); `docs/CONTEXT_HANDOFF.md`
holds what is true RIGHT NOW. Neither repeats this file, and this file repeats
neither. Locations are symbol names, never line numbers.

## The two halves

| Half | Where | Needs a Telegram account? |
|---|---|---|
| **Finding and choosing** — build the pool, screen it, write the campaign file | `tools/find_chats.py`, `tools/make_plan.py` | no (a `t.me` page is plain HTTP) |
| **Adding and serving** — join, inspect, post, report | `service/outreach.py`, `service/plan.py`, `service/probe.py`, the outreach tables in `service/db.py`, the loop in `bot_service.py` | yes — the sending account does the work |

The pipeline, and why it is a funnel rather than one filter: the pool holds tens
of thousands of chats, an account can hold ~500 subscriptions (1000 with
Premium) and joins at most
`BOT_MAX_JOINS_PER_DAY` a day, so the cheap screen has to cut thousands to
hundreds **before** anything is joined. Content can only be judged from inside,
and being inside costs a join — which is why the order is: metadata → join →
content probe → post or refuse.

## Finding the pool (`tools/find_chats.py`)

Finds public **group chats** at scale. It never touches the service DB, and its
default methods need **no Telegram account at all**. All flags and the CSV
contract live in the module docstring; the short version:

- **`t.me/<username>`** is the primary free source: the public page carries
  `N members, M online`, the title, the description and a verified mark.
  `members` vs `subscribers` is the chat/channel discriminator.
- **Combot top lists** (`combot.org/top/telegram/groups[/<lang>]?page=N`,
  explicitly allowed by its robots.txt) return 100 groups per page with title,
  member count, language and an activity rank: ~48 000 rows over 480 pages and
  64 language slices. This is what makes "thousands of chats" reachable.
- **A hand-curated catalogue, `telegid.me`** (`-m telegid`): city/country pages
  and topic lists, walked through the catalogue's own published `sitemap.xml`.
  Its value is the split — every page keeps «Чаты» and «Каналы» in separate
  sections (`id="supergroup"` / `id="channel"`), so a channel never becomes a
  candidate, which no other free list does. No size on the page, so each chat
  still costs one public `t.me` read. Measured 2026-11-17: 708 pages (696 city,
  12 topic) gave **7 055** unique chats (3 108 «chat», 1 832 «city»).
- **GitHub `awesome-*` lists** via the public API (no token) harvest `t.me`
  links. **Search engines are useless from a datacenter IP** (DuckDuckGo answers
  with its anomaly page, Bing with nonsense), so do not build on them.
- **`--expand`** grows the pool through the descriptions of chats already found
  ("Чаты: @a @b"): one hop usually multiplies the list.

Free vs paid: size, online share, title, description and the directory rank are
free; **messages/day exists only in the paid TGStat API** (its FREE plan covers
two channels the owner has) or after joining (`-m join-sample`).

Rows are scored on seven criteria (size, traffic, density, online share, rank,
rules, topic — `*_max` normalises rows with different known criteria) and get an
audience label via `cluster` (`city`, `jobs`, `auto`, `logistics`, `parents`,
`business`, `crypto`, `hobby`, `games`, `health`, `study`, `tech`, `chat`,
`other`). `tech` is the competitor pool — developers write such a bot
themselves, so it is a label to filter out, not to pitch. The online share is
the cheap liveness filter: in the collected run roughly 5% of members online
separated live communities from big silent ones.

The online share is a **snapshot** and the cluster label is **heuristic** (see
"Choosing which chats" — both are known to mislead, and the tool says so in
`score_notes`).

Working files, all gitignored: `chats_found.csv` (every candidate; `ref` is what
`service.refs.parse_chat_ref` accepts, `status` is the workflow field) and
`chats_shortlist*.csv` (alive, right size, buyer audiences). Limits: a `t.me`
scan joins nothing, but `-m join-sample` burns the joins of one account, and
every MTProto method needs a **separate** account (`SCAN_TELEGRAM_SESSION`, see
`tools/gen_reserve_session.py`) — never a reader the live service holds.

    ./venv/bin/python tools/find_chats.py -m combot --combot-lang ru
    ./venv/bin/python tools/find_chats.py -m report --out chats_found.csv \
        --min-online 5 --min-participants 1000 --max-participants 50000 \
        --export chats_shortlist.csv

## Where the lists come from

Four ways to find chats, ranked by how much of the work a human already did —
and all four are free, needing no Telegram account:

| | Where | What it gives |
|---|---|---|
| **а** | **A hub chat's own description.** Diaspora and city chats keep their catalogue in `about`: `@fz_belgrad` → «Детские мероприятия @events4child», `@belgrad_chat` → «Чаты по 140 странам МИРА: @example_360chat». Compiled by a human for people like our audience, so the material is pre-screened: **6 of 11 groups** in one such list were suitable. |
| **б** | **Directory channels.** The same trick one level up: a channel that announces groups is a list of links, and `t.me/s/<name>` is its public feed — no account, page by page (`?before=<id>`). Measured on 2026-11-16, one page each: **189** unique links from `@example_360chat`, **524** from `@example_forum_slav`. Read by `-m directory` (seed channels: `example_360chat`, `example_forum_slav`). |
| **в** | **The descriptions of chats already collected.** One hop outward — `--expand` does exactly this, and it is how the two channels above were found in the first place. |
| **г** | **A curated catalogue.** `telegid.me` keeps city/country pages and topic lists, and every page separates its cards into «Чаты» and «Каналы» by section — the one free list that will not hand over a channel. Read by `-m telegid` from the catalogue's own `sitemap.xml`; measured 2026-11-17: 708 pages → **7 055** unique chats, 3 108 of them in the «chat» audience and 1 832 in «city». No size on the page, so each name costs one public `t.me` read. |

Two commercial Telegram databases were checked on 2026-11-17 and are **not**
sources for this job, for reasons a re-check would repeat:

- **telemetr.io** catalogues channels and bots, not chats: a country page offers
  «Каналы» and «Боты» tabs only, its first line calls itself a database of
  channels, and a public channel's username is printed as «Username for Pro».
  A scripted request is answered with a Cloudflare challenge unless it carries a
  full browser header set. The paid API sells channel analytics, not chat lists.
- **tgdb.org** is the opposite case: it does index groups (478M+ chats claimed)
  and its keyword search is free — but on the **web** it needs an account
  (Google or e-mail plus an ALTCHA captcha), its `robots.txt` closes `/bot`
  (https://www.tgdb.org/bot) and `/api/` to crawlers, and the free «Lite»
  product is a **Telegram bot** (`@TgDBOrgBot`), which means a live MTProto
  session — a third account, never a reader the service holds. Usable only by
  hand (the owner in his own client) or with a third account, and it is a
  search tool, not a downloadable list.

The volume of (б) is far bigger than (а), but the yield per row is smaller: the
360° network is a classifieds business, so of 47 groups confirmed alive from one
page, most were «объявления / барахолка / маркет» boards and only 3 passed the
screen. (а) is the opposite: a few chats, most of them usable.

How a list is used: `find_chats.py -m preview --input links.txt` reads the public
pages of a hand-collected list (or `-m directory --channel <name>` reads a
feed), and `make_plan.py --merge` appends the result to a RUNNING plan — a
rebuild with `replace` could drop chats that are already joined and posting, so
the file is extended instead, existing entries kept byte for byte. Two limits:
an invite link (`t.me/+hash`) has no public page at all, so it cannot be judged
without joining; and a directory run by a commercial network lists its own paid
placements. A hand-written plan is still reviewed by name; the plan top-up (see
"The plan top-up") is not, and the mandatory content probe is what stands in for
the eye there.

## Choosing which chats to pitch (`tools/make_plan.py`)

The counterpart of the finder: a shortlist CSV in, a campaign plan file out.

    ./venv/bin/python tools/make_plan.py --input chats_shortlist_buyers.csv \
        --campaign pilot-ru --limit 30 --per-cluster 4 --interval 20 --jitter 2 \
        --period 20h --first-period 7d --max-messages 200 --out outreach/plan.json

The lesson that cost a live campaign, and why a plan written BY HAND is still
reviewed by the owner by name before it is written:

- **A digest suits a conversation, not a board.** Where many threads interleave
  and things get lost, a digest helps. A LISTING loses its meaning when
  compressed: its contacts, price and terms ARE the message. Job ads
  («РОБОТА ЛЬВІВ | ВАКАНСІЇ»), classifieds («Народна Барахолка»), spare-part
  boards and ticket resale are therefore not targets, however busy they are.
- **Titles and usernames lie in both directions.** «STAFF HUNTER | Бариста СПБ»
  gives away its job board only through its username; a car club mentions spare
  parts in its description without being a shop; «Dart & Flutter» and
  «WordPress DEV&SEO» were labelled `jobs` by the clusterer although they are the
  competitor audience. Name-based screening leaks, and each fix reveals another
  class — English gambling terms walked past a Russian-only blacklist. Names
  pre-filter; only the content decides (see "The content probe").
- **Liveness is not audience.** Commercial groups (the «Pro®» families) post a
  lot, so a message-volume ranking surfaces them first — that is pollution, not
  a signal of fit.
- **The language label lies too.** The directory mark is not the language people
  write in: Combot labels the Ukrainian «VAG Family Ukraine» as `RU` while its
  own description is Ukrainian, so a `--language RU` filter let such chats in and
  they had to be left afterwards. Since 21.11.2026 the label is not a whitelist
  at all: every language is served except Ukrainian (the digest is written in the
  chat's own language, `PROMPT.txt`; the owner ruled the Ukrainian audience out).
  A row marked `UK` is dropped, the title and the description are read by the
  same word list the content probe uses, and the probe settles it on the messages
  themselves (below). `--keep-ua` turns both screens off.

What the tool enforces by default, each overridable and tested:

| Control | Effect |
|---|---|
| `DEFAULT_TITLE_BLOCK` | ad/earning markers ("заработ", "инфобизнес"), plus the service's blacklist in English ("gambling", "casino", "betting", "escort", "18+") — matched against title AND username as plain substrings; the ASCII word-boundary check (so «ai» does not fire inside «maia») applies to the board and dev marker lists below |
| `DEFAULT_BOARD_MARKERS` | boards by title and username: барахолк, ваканс/вакансі, объявлен, розборк, запчаст, куплю/продам/продаж, оренда/аренда, недвижим, билет, tickets, торгов, маркет, доска |
| `DEFAULT_DEV_MARKERS` | the competitor audience: python, javascript, wordpress, devops, docker, dart, flutter, php, разработ, нейросет, айти … |
| `--language` (empty = any, the default) | the directory's own mark (Combot's `RU`/`UK`) — kept because it is free, not because it is true. Any language is taken: the digest is written in the chat's own language. Ukrainian is the single exception, dropped by the rows below |
| the language screen | two checks for Ukrainian: the directory mark (`UK`/`UA`), then the TITLE and the DESCRIPTION read with the probe's word list — more than 60 % Ukrainian is skipped before any join, so the slot is never spent (`probe.LANG_SHARE`); too short a description proves nothing, and a row without one is kept |
| `--keep-ua` | keeps Ukrainian chats deliberately (both checks off) |
| `--exclude-ref` | a named chat is never picked again (the owner's blacklist) |
| `--per-cluster` | caps one audience, so a pilot tests several instead of one |
| `--min-members 1000` (default) | a small town's chat is often smaller than 2000 members, and its scattered chatter is exactly what a digest is for (the owner's decision, 17.11.2026). A row of 1000-2000 members scores 1 of 2 on size, so within one audience it still comes after a bigger chat |
| `--min-online-abs 100` (default) | people online, as a COUNT: a share measures the size of the chat, not its life — 5 % of 50 000 is 2 500 people, so a large chat with 400 online looked dead while it was busier than any small one (owner's observation, 24.11.2026). A row passes on EITHER the count or the share (`--min-online 5`), so a lively small chat is not lost either |
| `--keep-boards`, `--keep-dev` | turn a control off deliberately |

The selection is deliberately dumb and reproducible (filters, then the liveliest
per audience) because the interesting judgement — which audiences are worth
pitching — is a decision, not a metric.

### What the first campaigns corrected

Each of these came from a live mistake, and each is a rule now:

- **A name screen is a screen, never the decision.** It over-fires (`@autoserbia`
  describes its topics as «аренда и продажа авто» and was dropped although it is
  a discussion) and under-fires (`@staffhunter_vakansii` gives its job board away
  only through its username). Hence the owner reviews the picked names, and
  `--exclude-ref` is the blacklist for what got through anyway.
- **An unknown language is not Ukrainian.** The language mark comes from the
  directory; a chat found through `t.me`, and every hand-made list, carries none.
  Such a row is kept: only Ukrainian is refused, so silence proves nothing and
  the content probe decides after the join.
- **The general `chat` audience belongs in the defaults.** It means «общий чат»,
  which is literally what a digest is for; leaving it out quietly discarded the
  most on-target chats of a curated list (`@novisad_ru`, `@belgrad_chat`).
- **The topic blacklist must exist in both alphabets.** «Gambling Affiliates SEO
  Chat» walked past a Russian-only list.
- **Boards are the largest false-positive class**, so they are filtered twice:
  by name (title and username) and by the content probe after the join.
- **Liveness is not fit**: a handmade list of 11 chats produced a better plan
  than the top of a ranking of thousands.

## The plan file (the campaign spec)

A plan is the input of one campaign: a filtered list of chats plus, per chat,
the settings the bot needs (cadence, window, publish switch). The file is the
interface — nobody clicks per chat.

### Three roles: spec, state, report

| Role | Carrier | Mutability |
|---|---|---|
| **Spec** — what to do | the plan file | immutable; a re-import replaces it |
| **State** — what happened | the service DB (`outreach_targets`, `memberships`, `publications`, `publish_state`, `account_state`) | written at run time |
| **Report** — what to send back | the report and manual files | generated from the DB |

The service **never** reads a plan at run time and never writes state into it:
the loop applies the file to DB rows, and everything after that works from the
DB. That is what keeps a restart, a re-import and a half-finished pass from
corrupting anything.

### Accounts and roles

There is more than one non-admin account, and their jobs differ. Slots live in
the secrets file: `GUEST_TELEGRAM_SESSION` (slot 1, the historical name) and
`GUEST_TELEGRAM_SESSION2..10`. A slot number is only an ordering, never an
account name: the keys in the database are `guest` for slot 1 and `g<telegram
id>` for the rest, so a line may be added, removed or moved without touching
another account's records. `BOT_GUEST_READER_SLOT` names the slot that reads for
guests, every other slot is a campaign account; `READERS.txt` maps keys to names
and jobs.

| Account | Reader key | Job |
|---|---|---|
| `@Ownerreader` (`ADMIN_TELEGRAM_SESSION`) | `admin` | the owner's personal account: statistics, settings, CSV, and its own small list of chats it reads itself. Since 26.11.2026 it is also the LAST reuse candidate for a guest's chat: if it is already inside, it reads for the guest; it never joins for one |
| the guest reader (`BOT_GUEST_READER_SLOT`) | `guest` / `g<id>` | reads the chats guests pick. **Never posts and never joins campaign chats** — its cleanliness is the protection |
| campaign accounts (the other slots) | `guest` / `g<id>` | join new plan chats and post digests there, with the long pause (below) |

Rules that follow:

- **One live session per account**, as everywhere: the slots are connected by
  the service only, and a session that comes up twice refuses to start.
- **Membership is per (account, chat)** — `memberships(reader, chat_id)`, for
  `admin` as well, so «who is in what» is known for every account.
- **The account is pinned to the CHAT, not to the user** (`chats.reader`): one
  guest's chats may be served by different accounts, and a chat that refused one
  account can be moved to another without touching the rest. The campaign writes
  the TARGET's account (`outreach_targets.reader`) into the pin before each run,
  so the publisher is the target's account while the admin-role check belongs to
  the campaign owner. Rows written before the pool carry no pin; they are pinned
  once at startup to their historical account (`engine.legacy_reader_key` — the
  slot-1 account, not «whoever reads for guests now»).
- **Reuse beats a second membership**: when a guest adds a chat, an account
  already inside it reads for him (`engine.pick_chat_reader`); only a chat where
  we are in nowhere is joined — by the guest reader. A second membership of one
  chat is a second footprint in a stranger's chat and buys nothing. The reuse is
  VERIFIED once (`ui.verify_reused_reader`): the record can say «joined» about an
  account the owner walked out with, and a re-add must not put it back into the
  chat (26.11.2026). A «left» answer corrects the record and the chat goes to the
  guest reader.
- **The pin follows the account that really joined** (`ui.follow_joined_reader`)
  when the previous one is no longer inside: a pin that never moves would keep
  every run reading with an account that is out, and the guest would see «нет
  доступа» on a chat that was just reconnected.
- **The campaign owner's account stays a campaign account** after the guest
  reader moves to another slot: it keeps the chats it joined and its place in the
  pause (`engine.campaign_keys`).
- **New accounts are readers, not admins**: they do not go into `BOT_ADMIN_IDS`.
  Admin status is about a person (panel, no quota, invites); an account that only
  reads needs membership in the chat, not admin rights.

`engine.reader_key` returns the guest-slot key of a guest account's owner **before**
the admin check, so one account can be an admin (panel, no limits) and still
read with its own session: the ROLE decides what a person may do, the ACCOUNT
decides who reads. The model slot follows the role, so a campaign run uses the
`admin` model slot and lands in that owner's `token_usage`, whichever account
does the reading.

**Adding a slot.** `sudo ./venv/bin/python tools/add_reader.py` (default login
is a QR — the code does not always arrive; `--phone` asks for a code instead,
`--check` only looks): it refuses an account that is already a reader, takes the
first free slot `GUEST_TELEGRAM_SESSION2..10`, writes the line into
`/etc/chatsum/chatsum.env` keeping its mode and owner, and prints the `g<id>`
key plus a ready `READERS.txt` row. Restart the service to pick the slot up;
chats are then handed to it with `tools/handover.py`. The service itself never
logs in by phone on purpose (a 2FA password typed into a bot chat would stay in
Telegram's cloud history).

**Pause between publications.** A campaign account posts into strangers' chats,
where a burst is what anti-spam bots read as spam: two of its posts are at least
`BOT_PUBLISH_CAMPAIGN_MIN_SEC`..`BOT_PUBLISH_CAMPAIGN_MAX_SEC` apart (600-1800 s,
random). A SCHEDULED post — the run by the clock, into a chat that already gets
our digest — takes the short pause instead
(`BOT_PUBLISH_SCHEDULE_MIN_SEC`..`_MAX_SEC`, 60-180 s), because the owner chose
the minute: half an hour of waiting turned a morning digest into an afternoon
one (26.11.2026). The owner's account and the guest reader keep the shortest
`BOT_PUBLISH_MIN_INTERVAL` (3 s) — the owner presses a button and expects the
post now, and the guest reader never posts at all.

**A refused chat is moved by a HUMAN, never by the campaign (21.11.2026).**
There is no «this account refused — try the next» loop: handing a hostile chat to
a fresh account is how a second account gets burned, so the decision is made
after the runs, from the evidence. `tools/handover.py --ref @chat --to g<id>
--why "…"` finds the target in the base, refuses a key that is not a campaign
account (the guest reader must stay clean), prints the evidence — how the current
account ended, how many of our accounts this chat already refused, whether
another of our accounts is alive in it (alive means the block is account-specific;
every account refused means the chat is hostile) — and then pins the account
(`outreach_targets.reader` plus `chats.reader`) and returns the target to the
JOIN queue, because the new account is not inside yet. The reason lands in the
journal as `outreach_handover`. Every campaign pass — join, verify, contacts, fit
score, publish, leave — reads and acts with the TARGET's account, so a handover
takes effect without a restart, and the report carries an `account` column so
«which chat is on which account» is answered by the file the owner already
reads.

### Transport

The plan is a file on disk at `BOT_OUTREACH_PLAN` (default
`outreach/plan.json`), written by the tool and read by the loop every pass; it is
applied only when its content hash changed. There is **no Telegram upload and no
preview screen** — an early design routed the file through the bot, and the
owner chose files instead: the operator edits them directly, the service reads
them, and the bot's own interface gains no campaign screens. The owner gets
alerts, not a console.

### Format (version 1)

JSON, UTF-8, one file per campaign. JSON and not CSV: a few typed settings next
to a thousand rows, plus a per-row hash for an idempotent re-import. It is
machine-generated, so nobody edits it by hand.

```json
{
  "version": 1,
  "campaign": "pilot-ru",
  "created_at": "2026-11-16T10:00:00+03:00",
  "tool": {"name": "make_plan.py", "source": "chats_shortlist_buyers.csv"},
  "account": "guest",
  "replace": false,
  "defaults": {"period": "20h", "first_period": "7d", "interval_hours": 20,
               "max_messages": 200, "publish": true,
               "publish_format": "rich", "join": "auto", "topics": 1},
  "chats": [
    {"ref": "@example_city_chat", "title": "Пример города", "language": "RU",
     "cluster": "city", "interval_hours": 18.84, "period": "20h",
     "first_period": "7d", "max_messages": 200, "publish": true,
     "publish_format": "rich", "join": "auto", "topics": 1,
     "spec_hash": "3919e5cb7d350da0"}
  ]
}
```

`meta`: `version` (must equal the bot's — a mismatch is a hard rejection, not a
guess), `campaign` (the import key), `created_at`, `tool` (provenance),
`account` (a reader-key hint), `replace`, `defaults`.

A chat entry — honoured by the bot: `ref` (`@name` / `t.me/name` / `t.me/+hash`,
must satisfy `service.refs.parse_chat_ref`), `chat_id` (marked id, preferred
because it survives a rename), `spec_hash`, `interval_hours`, `period`,
`first_period`, `max_messages`, `publish`, `publish_format` (`rich` needs a
Premium publishing account), `join` (`auto` / `skip`), `topics` (forums: `1` =
serve the liveliest topic, `0` = skip the chat; see "Forums" below). Display
only, stored and never acted on: `title`, `username`, `language`, `cluster`,
`participants`, `online_ratio`, `priority`, `notes`.

`spec_hash` covers behaviour, so `topics` is part of it. A plan written before
forums were served carries a hash computed without the field; the parser
accepts either the current or that legacy digest (`LEGACY_SPEC_FIELDS`), or a
running campaign would stop applying its plan over one new default.

**A hand edit of a behaviour field leaves the file unusable as a whole.** The
hash is computed over exactly `SPEC_FIELDS` (`ref`, `chat_id`, `interval_hours`,
`period`, `first_period`, `max_messages`, `publish`, `publish_format`, `join`,
`topics`) with the `defaults` block filled in; the parser recomputes every row
and refuses the WHOLE file on one mismatch, naming a problem per row. A refused
file is only logged — the campaign keeps running the previously applied rows, so
the edit takes no effect at all. Measured 21.11.2026: changing `max_messages`
250→200 in the file gave 164 mismatches and 474 `outreach plan refused` lines
(one a minute), while the campaign quietly posted with the old window. `--merge`
does not repair this either: it appends new rows (hashed on the way out) but
keeps the existing entries byte for byte. So behaviour is changed through `tools/make_plan.py` — a
rebuild, or `--merge` for adding chats to a valid file — never by editing a
hashed field by hand. Display-only data (`title`, `username`, `language`,
`cluster`, `participants`, `online_ratio`, `priority`, `notes`) is not hashed
and may be edited freely.

`publish: false` is the campaign's own switch: the digest still reaches the
owner's DM, but no copy goes into the chat. The loop passes it to the run as a
one-off switch, so it also skips the publication pre-flight — there is no post
to protect. (Before, the value acted only when a chat was first linked, so
editing it in the file changed nothing.)

**Unknown keys are rejected and the whole file is refused**, like
`payments.parse_packages` refuses a mispriced catalog: a typo must fail loudly,
not silently drop a thousand chats. Every problem is collected before raising,
so one import tells the operator everything that is wrong. A refused file is
logged and **the previously applied plan keeps running**.

### Scheduling semantics

- **ONE number is the whole rule** (owner's rule, 21.11.2026 —
  `outreach.window_size`): a post covers the newest `W` messages, and a later
  post goes out only when `W` have accumulated since the previous one. `W` is
  the panel's «Интервал публикаций» for the whole campaign, else the chat's
  `max_messages`, else 200. There is no «half» rule and no derived bar: with a
  fixed window a smaller bar would make every digest repeat half of the previous
  one.
- **The check is separate from the cadence.** `BOT_OUTREACH_CHECK_SEC` (2 h)
  decides how often a due target is looked at — one `get_messages` per chat, no
  tokens — and `interval_hours` stays the MINIMUM gap between two posts. A thin
  round is **skipped**: no tokens, no post, `posts_skipped + 1`, the slot moves
  on by the check interval, and the note says `мало новых: X из W`. The panel
  field is `outreach_plan_max_messages`; its label is «Интервал публикаций».
  Because the count is «since `last_post_at`», a quiet chat is postponed, not
  silenced.
  `last_post_at` moves only on a published post, so a failed run does not declare
  its messages «already summarized».
- **The first post has no bar**: the window itself is its size — a 7-day
  showcase was wrong in both directions (30 messages for a quiet chat, thousands
  for a loud one), so `first_period` no longer decides anything.
- **The same `W` bounds the cost** (`runner.message_cap` keeps the tighter of it
  and the owner's quota). Without a ceiling one run on 17.11.2026 fed 2629
  messages to the model (795k tokens) and spent the provider's day.

### The plan top-up: by consumption (since 29.11.2026, on demand since 2.12.2026)

The plan is finite, and the owner handed the choice of names over: no more
reviewing a list by name before it is written. `service/topup.py` refills the
running plan from the pool:

- **when — the queue, not the calendar (2.12.2026)**: below
  `BOT_OUTREACH_TOPUP_MIN` untried rows (`new` + `failed`) it refills, whatever
  the day. A once-a-day portion of 30 was spent by two accounts in a couple of
  hours, and they sat idle until midnight while the pool held twenty thousand
  chats. `BOT_OUTREACH_TOPUP_GAP_MIN` (15) is the least pause between two
  refills — one CSV scan is cheap, one per minute is not. A plan with material
  is left alone and nothing is stamped;
- **how** — `tools/make_plan.py --merge --limit BOT_OUTREACH_TOPUP_LIMIT` (30)
  as a subprocess, with the planner's defaults: the same filters the daily
  report counts the pool with, so the number the owner reads and the number the
  campaign takes cannot disagree — including the exclusion. `--exclude-file`
  gets EVERY chat the service already has (`db.list_outreach_refs`, all
  campaigns: every campaign is served by the same passes, so a chat of the old
  plan is not a discovery). Without it the merge skipped only the chats already
  in THIS file and refilled the plan with the previous campaign's chats — on
  2.12.2026 68 chats of `pilot-ru` reappeared in `wave-2`;
- **never a rebuild**: `--merge` keeps every existing entry byte for byte, so
  no hashed row is invalidated and no joined chat is dropped. No plan file — no
  top-up: the campaign name comes from the file, never from a guess;
- **no human filter, by decision**: a board that gets in is refused after the
  join by the mandatory ask and leaves by itself. What the owner loses is the
  `--exclude-ref` eye; what he keeps is the captcha notice and the work list of
  chats that need his hand;
- an exhausted pool («добавлять нечего») stamps the DAY too: the twenty-
  thousand-row scan is done once, not on every minute tick; a refreshed pool
  file is picked up when `BOT_OUTREACH_TOPUP_DAYS` has passed. Each run that
  added chats reports one line into «Рассылка».

### One chat — one account

A chat belongs to ONE account. Every campaign is served by the same passes, so
a chat that also sits in a second plan is served twice: a second footprint in a
stranger's chat and, sooner or later, a ban for the newcomer. 2.12.2026 is the
measurement — the top-up refilled `wave-2` with 68 chats of `pilot-ru`, two
accounts ended up inside one chat, one of them got `chat_banned` there, and
another chat stood one tick away from two digests.

The top-up no longer re-adds a chat the service already has (above). When a chat
STILL has two rows, the owner's rule (2.12.2026) decides: **the account that has
never published in that chat yields and leaves** — the established account keeps
the chat. `tools/dedup_targets.py` finds such chats (dry run by default;
`--apply` writes): the yielding row is marked `blocked` with
`duplicate_posted_elsewhere`, and the leave step cancels its join request or
takes the account out. Chats where nobody has posted yet, and chats where BOTH
accounts have posted, are printed for the owner — there is no evidence to prefer
an account, and the leader decides.

### Validation and idempotent re-import

Refused when: `version` is unsupported; `campaign` is empty; `chats` is empty;
`ref` does not parse; `interval_hours` <= 0; `period`/`first_period` do not parse
via `scheduler.parse_limit`; `max_messages` is negative; an unknown key appears
anywhere.

`period` and `first_period` are still accepted and validated — an old plan must
keep importing — but since 21.11.2026 they no longer decide anything: the post
window, the bar and the size of the first digest are one number
(`outreach.window_size`, see «Scheduling semantics»). Duplicates (by `chat_id`, else by lower-cased username) collapse, last
wins.

Re-sending a plan for the same `campaign` updates the spec of existing targets
(per-chat `spec_hash`) and adds new ones; it **never** touches runtime state.
With `replace: true`, absent targets leave the campaign — but a target that was
ever TRIED is only marked `dropped` and stays on the manual work list; only a
never-tried `new` target is deleted, because there is nothing to hand over. A
joined membership is never released: the account stays in the chat.

## The loop

One pass per `BOT_OUTREACH_TICK_SEC` (60 s), started only when
`BOT_OUTREACH_ENABLED=1` and `BOT_OUTREACH_OWNER_ID` is set:

| Step | What it does |
|---|---|
| apply the plan | reads the file, applies it when its hash changed; a refused file is logged and the previous plan keeps running |
| join | `join_tick`: one join per call, paced by the campaign's own random pause, under the account's daily budget |
| verify | `verify_tick`: looks again at the chats that mute new members and at the chats set aside for a reason that can change, runs the content probe (including the mandatory ask), and retries a chat it cannot FIND a counted number of times (below) |
| presence | `presence_tick`: campaign chats that are `joined` — one «are we still inside?» request per chat per day, a few per pass. The owner's OWN chats are swept by a separate `chats_presence_tick` loop every `BOT_CHATS_PRESENCE_SEC` (below) |
| contacts + fit | `contacts_tick` reads the talks ledger, `score_tick` asks the model for the fit score (once per chat) |
| replies | `replies_tick`: reports answers under our published digests and hands them to the letters machinery |
| re-probe | `probe_rescan_tick`: ONE already-joined chat per pass while `tools/reprobe.py --start` asked for the walk — verdict and note are rewritten, a board becomes `rejected` and leaves through `leave_tick`. Nothing is posted, but the ask costs tokens |
| re-ask | `probe_reask_tick`: one chat whose probe the model could not answer is asked again, bounded attempts |
| topics | `topics_rescan_tick`: the one-off re-pick of a forum topic requested by `tools/rescan_topics.py --start` |
| top-up | `topup.run` (`service/topup.py`): refills the plan from the pool as it is spent — silent unless untried rows run below `BOT_OUTREACH_TOPUP_MIN`, never faster than `BOT_OUTREACH_TOPUP_GAP_MIN`, and it extends the file, never rebuilds it |
| leave | `leave_tick`: gives the subscription slot back for a chat the campaign refused itself (see below) |
| dispatch | `dispatch_tick`: ONE summary for the oldest due target, through `runner.run_for_owner` (`origin="campaign"`, so the owner is not told); a forum target is read from and posted into its chosen topic; a round with too little new material is skipped (see "Scheduling semantics") |
| report | `write_report` + `write_manual`: the two files the operator reads, written even on pause |
| notice | `verify_notice` (captcha list), `gate_notice` (daily work list) and `joined_report_tick` (the daily joined report); all go to the ops group's topics |
| daily | `daily.report`: the campaign's daily summary at `BOT_OUTREACH_DAILY_HOUR` |

Every step is idempotent, so a restart mid-pass costs one pass. The dispatcher
never drops a due target: a run already in progress means "not now", and the
target keeps its due date.

### States of a target (`outreach_targets.join_state`)

| State | Meaning |
|---|---|
| `new` | not resolved/joined yet |
| `checking` | joined; the write-permission check is pending (nothing is wrong yet) |
| `verify` | the chat mutes us until a human passes its anti-spam check |
| `gate` | Telegram says «not inside» about an account that has never published there: the usual gate of a large chat against a newcomer, not a verdict on us — looked at once a day, for `BOT_GATE_RECHECK_HOURS` (48 h from the join), then set aside with `gate_timeout:` |
| `joined` | writable and probed; due for posts |
| `pending` | the chat's admins must approve the join request |
| `rejected` | the content probe says a digest does not belong here (a listing board, a Ukrainian chat), the plan switched forums off (`topics: 0`), or a forum has no live topic: a public one is refused before the join, a joined one after two days of the same answer (`no_topic`), and then left |
| `blocked` | set aside: private, banned, kicked **after** a published digest, a bad reference, a chat our lookup could not find after the counted retries, a mute a chat's own anti-spam bot reported (`muted_until:`), or out of attempts. A reason that CAN change (`verify_timeout:`, `gate_timeout:`, `publish_blocked`, `entity_unresolved`, `not_member`, `pending_gave_up`, `left:by_owner`, `muted_until:` — `outreach.recoverable_block`) gets ONE cheap look a day (`daily_look`), so a chat the owner fixed by hand returns to the rotation and leaves his work list; a dead reference (`username_not_found`, `bad_ref`), a chat that deletes our posts (`publish_removing`) and a chat that muted us TWICE (`antispam_stop`, 3.12.2026) are not looked at again |
| `left` | the owner walked out of this chat himself (usually the admins asked him to): no digests there, asked about once a day, comes back by itself if he returns |
| `failed` | retryable (a transient failure, or attempts not yet spent) |
| `dropped` | gone from the plan, kept for the manual list |

**How long a chat is given to pass its check (26.11.2026, a week since
1.12.2026).** A write ban for a newcomer lasts from an hour to several days
depending on the chat, and the owner does not pass every captcha the same day,
so `verify` waits `BOT_VERIFY_GIVE_UP_HOURS` (168 h) instead of the old six
hours, and the looks are one every `VERIFY_LOOK_HOURS` (6 h): fifteen-minute
looks changed nothing for a human who passes a check once a day and spent two
hundred permission requests per chat.
A chat that is still muted after the window becomes `blocked` with
`verify_timeout:` and keeps the daily look.

**A mute the chat's OWN anti-spam bot reports (2.12.2026).** Such a bot answers
a digest with «… отправляет спам-сообщение. Действие: Ограничен(а) 🔇 до
<дата>». The replies watcher (`outreach.replies_tick`) reads those comments, so
the notice stops the publication into that chat AT ONCE instead of being
discovered by a refused post (which costs a summary and is another signal for
Telegram): the target goes `blocked` with `muted_until:<ISO>`, the reason the
manual list and both CSV reports read («анти-спам-бот чата заглушил наш аккаунт
до 05.12 19:58 МСК»), and the daily look asks about the rights again — the mute
ends by itself, so the chat must not be lost for ever. The parser needs BOTH a
restriction word and a date: chatter that merely mentions «ограничение» must not
stop a working chat (`service/restriction.py`).

**The SECOND mute in the same chat is a verdict (3.12.2026).** A chat whose own
anti-spam bot has called us spam twice gets no third digest: the row becomes
`blocked` with `antispam_stop`, the daily look does NOT re-check it, and the
leave step gives the subscription slot back. The count lives in
`outreach_targets.mutes` — the reason itself is cleared when a revived chat is
verified and joins again — and the report carries it as the `mutes` column, next
to the account and the reason. «Тотал Футбол» was the first chat stopped this
way, by hand: Combot (its recorded `gate_bot`) silenced the account for three
days after four digests, and one flagged chat is not worth the whole account's
reputation.

**«Threw us out» is not the same as «does not want us».** The pre-flight answers
`left` for a real kick AND for a mute it failed to read (26.11.2026: a chat
showed its admins' restriction until 4 December while the base said «kicked
out»), and 66 of 67 such verdicts arrived before the first post. So a `left`
before any digest is `gate`, not `blocked`: the chat is asked again tomorrow,
and after the window the reason becomes `gate_timeout:` — still re-checked once
a day, because a newbie restriction can last a week. A `left` after a published
digest stays terminal (`blocked`, `left:chat_banned`).

A gate look that cannot even resolve the chat (`unknown` — the account is not a
member, so Telegram gives no handle on the id) is repeated in
`GATE_UNKNOWN_HOURS` (12 h): there is no rush with these chats, and the window
still ends on time. After the window the chat is set aside with `gate_timeout:`
and keeps ONE look a day — that is the «the admins unblocked us a week later»
case: the campaign never joins again, it only asks whether this account may
write now.

`outreach.gate_notice` puts the whole list into the «Проверка чатов» topic:
one subheader per ACCOUNT («Аккаунт @campaignreader»), then the rows «@ссылка —
название» inside a collapsible `<blockquote>` (one tap, not half a screen),
split into message-sized pages. The account is a group and not a suffix on
every line — with a pool of accounts each gets its own subheader, which is
exactly what a handover needs. It is sent after `BOT_OUTREACH_DAILY_HOUR` when
the list CHANGED, or once a week as a reminder (`GATE_NOTICE_REMIND_DAYS`),
because the owner works these chats when he has time.

**The owner's own chats.** One sweep and no per-run request (owner's decision,
26.11.2026 — a check before every publication would multiply by every guest's
schedule):

* **once a day** — `outreach.chats_presence_tick` asks «are we still inside?»
  about every chat he publishes into. Each chat is asked once a day;
  `BOT_CHATS_PRESENCE_SEC` is only how often the loop wakes to take the next
  five, so a hundred requests never leave the account in one burst;
* **the run itself costs nothing when we are out** — the core reads the chat
  FIRST, so a chat the account is no longer in returns no history, no model is
  called and no token is spent. Such a run is refused in the owner's words
  («нет доступа к чату»), the chat is marked (`chats.left_at`) and its
  publication is switched off. The chats list and the schedule rows then carry
  ❌, so a schedule that can never produce a summary says so before its hour
  instead of failing quietly at it.

His own exit (`has_left`) is reported once in the «Рассылка» topic; coming back
clears the mark — the publication switch stays off, because that is his decision
to make.

A run that stops because the reader cannot resolve the chat is recorded as
`entity_unresolved`, not `not_member`: both are recoverable and both are looked
at daily, but the first names the real cause (kicked, banned, deleted) while the
second is a genuine disagreement between the target and the membership record.
The dispatcher learns the difference from the run itself (`runner.run_for_owner`
fills an `outcome` dict), because the boolean return only says «the summary was
made» — and a refused copy also ends that way.

### Leaving a refused chat (`left_at`)

A chat the campaign refused on **its own** criteria — a Ukrainian chat, a
listing board — is left (`outreach.leave_tick`). One account holds at most 500
subscriptions (1000 with Premium), so a chat it will never post in must give its
slot back; that is also what a person does: joined, looked, left.

Leaving is a step of its own, not part of the refusal, because it can fail:

- the queue is `left_at IS NULL` and one of: a chat the probe refused
  (`join_state = 'rejected'` with `probe_verdict IN ('foreign', 'board')` —
  `foreign` means a Ukrainian chat), or a forum we had already joined stayed
  without a live topic for `TOPIC_NONE_GIVE_UP_HOURS` (48 h; `topic_none_since`
  is set, `joined_at IS NOT NULL`), or a chat that deleted our digest
  (`join_state = 'blocked'` with `publish_removing`). A forum refused BEFORE the
  join has no membership and is not queued. The refusal-by-Telegram retry rule
  is the same: a failed leave stays in the queue for a later pass;
- one leaving per pass, with a random pause of
  `LEAVE_PAUSE_MIN_SEC`..`LEAVE_PAUSE_MAX_SEC` (60-180 s): a burst of
  join-leave cycles is what a script looks like, and this is the account that
  sends everything;
- the membership row turns `left`, so the base stops claiming we are inside.

Two refusals deliberately **keep** the membership: a chat that mutes new members
(`verify`) waits for the owner to pass its anti-spam check by hand, and a forum
whose plan switched topics off (`topics: 0`) is a limit of our own settings, not
of the chat — a later plan can serve it again. A forum with no live topic is
different since 1.12.2026: it is left after two days of the same answer (owner's
rule), because a chat we cannot serve only holds a subscription slot. Leaving
costs: a public chat can be joined again, a private one needs the admins'
approval anew.

### Joining: pace, budget, and what must not be lost

- **One join per call**, with a random pause drawn from
  `BOT_OUTREACH_JOIN_MIN_SEC`..`BOT_OUTREACH_JOIN_MAX_SEC` (120-900 s in
  `BOT_CONFIG.txt`, i.e. at most ~30 joins an hour at the floor, ~7 on
  average). Uneven pauses are the point: a metronome is a machine signature,
  and this is the account that sends everything. The daily ceiling
  (`BOT_MAX_JOINS_PER_DAY`, 15 in `BOT_CONFIG.txt`, which overrides the code's
  built-in fallback) is what stops a day, not the pause.
- That pace belongs to the **campaign**, not to `BOT_JOIN_MIN_INTERVAL` — the
  latter is the shared anti-burst gate of the reader account, and a guest adding
  a chat by hand must not wait minutes for it.
- **The pace survives a restart** (`seed_join_pace` rebuilds it from the newest
  `memberships.joined_at`): a restart used to grant one free join, and a restart
  moments after a join produced two joins a minute apart — exactly the burst the
  pace exists to prevent.
- **The queue rotates**: `pending_outreach_joins` orders by `join_attempts`
  before `id`, because ordered by id alone one failing chat sat at the head and
  was retried every tick while the rest of the campaign waited behind it.
- **A transient failure costs nothing**: a network hiccup or a Telegram
  throttling of username lookups (`resolve_username` → `ChatResolveError`
  "failed") is retried without spending an attempt, and a named `FLOOD_WAIT`
  backs the whole account off for as long as Telegram asked. A permanent cause
  (`username_not_found`, `username_invalid`, `invite_expired`,
  `invite_invalid`) does spend attempts, and after `BOT_OUTREACH_JOIN_ATTEMPTS`
  the target is `blocked` — which also guarantees the queue advances.
- The daily budget (`BOT_MAX_JOINS_PER_DAY`, 15) is checked **before** every
  attempt, so a spent budget ends the pass without being counted as a failure.
  It counts ENTRIES, not attempts (owner's rule, 24.11.2026): a successful join,
  a chat that muted the account until a captcha, a request waiting for the
  admins' approval, and a chat the account later left all consume it — the
  action happened, and hiding twenty requests behind a budget meant for twenty
  joins is exactly what it must not do. A failed attempt (private, banned, out
  of subscription slots) counts nothing.
  It is the budget of ONE ACCOUNT, so the pool multiplies it: with several
  campaign accounts the campaign gets 15 entries a day per account. The value was
  cut from 140 on 21.11.2026, when the pool appeared: an account should look
  like a person who enters a few new chats a day, not like a subscriber to a
  hundred channels a night — joining a stranger's chat is exactly the action
  anti-spam bots ban for. The guest reader spends the same budget on the chats
  guests add, because it is the same kind of action. A HUMAN add (the
  «Добавить чат» button, the panel's guest chat) may go `BOT_MANUAL_JOIN_BONUS`
  (5) beyond that cap: the campaign stops at 15, the person's own connect keeps
  the last 5 (owner's rule, 27.11.2026 — the campaign spent all 20 by 03:06 and
  the owner's add at 10:07 was refused). The counter is shared: the account
  still performs at most `max + bonus` join actions a day.
- Telegram hard-limits subscriptions at ~500 per account (1000 with Premium):
  one account cannot hold more than 1000 chats, and a non-member is kicked out
  of the count (a chat that throws us out frees its slot).

### Anti-spam checks a human passes

Many large public chats mute a new member until an anti-spam captcha is passed,
and kick him if he does not. The account **cannot** post until then and must not
try: a failed send there is exactly the pattern the bot watches for.

- The permission check runs **120 s after the join** (an anti-bot needs a moment
  to mute), then every `VERIFY_LOOK_HOURS` (6 h) while muted, and gives up
  after `BOT_VERIFY_GIVE_UP_HOURS` (168 h = a week). The constants live in
  `service/outreach.py` (`VERIFY_FIRST_DELAY_SEC`, `VERIFY_RETRY_SEC`,
  `VERIFY_LOOK_HOURS`, `VERIFY_GIVE_UP_HOURS`), not in `service/probe.py`.
- **Passing it is a human job** and stays one: the owner opens the account's own
  Telegram client and presses the button. Automating it was rejected — that is
  precisely what the captcha defends against, and a mini-app captcha is not
  automatable at all.
- **The captcha needs no delivery**: the anti-bot sent it to the account. What
  the owner cannot see is WHICH chats are waiting, so `verify_notice` sends one
  batched reminder every `VERIFY_NOTICE_SEC` (6 h) into the ops topic
  «Проверка чатов»; the owner's DM is only the fallback when the ops group is
  unreachable. It is journaled as `outreach_notice`.
- A muted chat is not a lost chat: it is looked at again, and a chat that kicked
  us is terminal (and its `memberships` row is corrected, so the base stops
  claiming we are in).

### A chat the account cannot find (`verify_attempts`)

«Cannot resolve» is **not** a verdict about the chat. The account is recorded as
its member, so the first honest reading is that our OWN lookup failed — a cold
peer cache right after a restart, a hiccup in the dialog pass. Only what
Telegram NAMES is terminal (`publish.classify` → `CHAT_GONE` / `CHAT_BANNED` —
`outreach.ENTITY_TERMINAL_CLASSES`); everything else is looked at again every 15
minutes with the tries counted, and after
`outreach.ENTITY_GIVE_UP_ATTEMPTS` of them (24 × 15 min = six hours for lookup
retries; a muted chat gets the longer 168 h window) the verdict stands: the
target is `blocked`, its `memberships` row is corrected and the chat lands on
the manual work list where a human sees it.

Two things used to go wrong here, both found live on 17.11.2026: one lookup
failure blocked a chat **for good** — five chats that had already posted left the
rotation, and the operator's work list filled with chats we were in — and the
dispatcher parked a chat for a whole interval over the same failure. The
dispatcher now hands a failed look to the same counted retries
(`why=dispatch:lookup`), and a successful check puts the `memberships` record
back to `joined`, so a chat the daily look revives is really usable again.

**Every change of a target's state is written to the file log** as

```
outreach state id=29 joined->checking why=dispatch:lookup
```

and each writer names itself (`join`, `approval`, `plan:revive`, `verify:*`,
`dispatch:lookup`, `blocked:daily-look`). Without that line «which step put this
chat here?» cannot be answered from the log at all: the state is written from a
dozen places, and only some of them announce themselves.

## The content probe: conversation or listing board

`service/probe.py`. The question is decided from a **sample of the chat's own
messages** (200, one `get_messages`), because titles do not answer it.

Metrics (pure arithmetic, offline-tested): share of distinct authors, share of
replies (`reply_to_msg_id`), share of messages carrying a price or a contact,
median length, longest run of consecutive messages by one author. Rules, with a
deliberate gap between them:

| rule | verdict | condition |
|---|---|---|
| dense board | board | distinct authors ≥ 75 % AND replies ≤ 5 % AND contacts/prices ≥ 20 % |
| quiet contact feed | board | replies ≤ 5 % AND contacts/prices ≥ 30 % |
| services feed | board | replies ≤ 2 % AND contacts/prices ≥ 15 % |
| conversation | conversation | distinct authors ≤ 50 % OR replies ≥ 15 % |
| monologue | conversation | the longest run of one author ≥ `MAX_RUN_SHARE` |

The last board row is the **services feed** (owner's measurement, 29.11.2026):
almost nobody answers (≤ 2 %), and a fifth of the sample is priced or says
«пишите в личку». The first two rows missed it in both directions — the author
gate needs 75 % distinct authors while a services chat has FEW (the sellers
write), and the quiet-contact gate needs 30 %. Counted over the live campaign,
13 of 134 accepted chats were exactly
this: four freight boards, flat rentals, a wholesale market, fitness offers, a
tours chat, all of them already published to. Nine of the thirteen the arithmetic
now refuses on its own, without a model call.

Then the **language**, which is not a structure test at all. The digest is
written in the chat's own language (`PROMPT.txt`), so every language is served —
an English-, Turkish- or Chinese-speaking audience is a client too — with ONE
exception: Ukrainian chats are out (the owner's rule, 21.11.2026). The directory
mark cannot be trusted to settle it: it is not the language people write in
(Combot labels the Ukrainian «VAG Family Ukraine» as `RU` while its own
description is Ukrainian).

The **words** carry that verdict, not the letters. Serving words — `что`/`що`,
`если`/`якщо`, `это`/`це`, `нет`/`немає`, `очень`/`дуже`, `надо`/`треба`,
`и`/`і` — have no form in the other language and are the most frequent words of
any text, so even a short sample decides. A share above **0.6** makes the sample
Ukrainian (`probe.LANG_SHARE`); half and half stays, because a mixed diaspora
chat is still read in Russian. The letters і/ї/є/ґ against ы/э/ъ/ё stay as the
second signal — and they are exactly why the word list comes first: measured on
17.11, Ukrainian typed on a Russian keyboard layout («спильнота», «питання») has
**not one** of those letters, so the letter count saw no evidence at all and the
chat passed as Russian. (The Ukrainian «і» is the Cyrillic letter U+0456, a
different character from the Latin «i», so English words are counted in neither
alphabet.) A chat found to be Ukrainian is `rejected` with `VERDICT_FOREIGN` —
the value is historical, it now means exactly «Ukrainian» — and then left (see
"Leaving a refused chat").

**The language is decided in code only** (owner's rule, 29.11.2026). The model
was asked to name it before; now it is not asked at all, and its answer can no
longer create a refusal: the word list and the letters are the whole test, the
Ukrainian chat is refused BEFORE any request, and anything that slips through is
served. A refusal built on a model's wording is the one thing this project does
not want.

A sample under 40 messages is `unclear` (a quiet chat says nothing about what
kind of chat it is); one voice filling the sample is a monologue, not a board.

**The model is asked for EVERY chat the arithmetic has not already refused**
(owner's rule, 29.11.2026). Before, the ask was made only when the verdict was
`unclear`, and that gap was the problem: a services feed reads as a monologue —
few authors, no replies — which the arithmetic called a conversation, so 134 of
183 probed chats were never asked about at all. What the ask costs and what it
receives:

- the sample is the SAME `get_messages` the metrics come from — 100 of its 200
  messages, each trimmed to 200 characters, total capped at 14 000
  (`probe.MODEL_SAMPLE`), so the ask adds no Telegram request;
- each line carries the author, because «люди отвечают друг другу» is the half
  of the question the text alone cannot show;
- the answer is JSON (`PROBE_MAX_TOKENS` 700, 60 s deadline): `verdict`
  (`CONVERSATION`/`BOARD`), `threads` — the themes that return, with a short
  quote each, `answers` — how many messages answer another person, `ads_share`,
  and a one-line `reason`;
- **three anchors are checked in code, not by the wording**: a board is a board
  if the verdict says so, OR the ad share is 0.6 or more next to a positive
  verdict, OR fewer than two returning themes are named, OR not a single message
  answers another. A model that liked the chat but can name neither two threads
  nor one answer has said «board» in its own words. A prompt can be argued with,
  a check cannot;
- a broken or cut-off answer gets one retry with the shape spelt out; after that
  the arithmetic stands. A read or a model that fails still **never rejects a
  chat** — refusing a good chat over our own uncertainty is worse than one
  wasted run, and the publication-health machinery exists for what gets through;
- the `reason` plus the numbers («тем 2, ответов 7, реклама 10%») go into
  `probe_note`, so a refused chat comes with a human reason rather than a code;
- the ask runs once, at the permission check after the join, before the first
  post. At the join ceiling (15 a day) that is at most ~75k tokens a day, about
  one digest: 100 messages are ~6k against ~60k for a digest (measured: 2 629
  messages = 795k tokens).

Two verdicts mean "a digest does not belong here" and make a target `rejected`: a
listing board and a Ukrainian chat.

**Chats joined before that rule are re-probed once** (29.11.2026): the mandatory
ask arrived after them, and the boards among them were still publishing. The walk
is the service's job, not a tool's — only the service holds the accounts —
`tools/reprobe.py --start` sets a marker and the loop takes ONE chat per pass,
rewrites `probe_verdict`/`probe_note`, and sets a board `rejected`, which is what
`leave_tick` reads; a passing chat is left exactly as it was. The progress is
`outreach/reprobe.csv`, and the walk reports the refusals into «Проверка чатов»
when it ends. The tool imports the service, which reads the secrets file, so it
is run as the service user:
`sudo -u chatsum ./venv/bin/python tools/reprobe.py --start`.


### Forums (a supergroup split into topics)

A forum is not a defect of the chat, but one digest over its whole feed would
mix unrelated threads, and a post sent without a topic lands in «General» — which
is where the digest least belongs. Telegram hands the `forum` flag with the
entity, which the permission check fetches anyway, so detecting it costs no
extra request; the campaign then serves **one topic — the most discussed suitable
one**.

> The BOT (not the campaign) keeps its own per-chat pin instead of choosing:
> `chats.topic_id`, set by the owner in «⚙️ Настройки саммари» → «🧵 Тема»,
> used by every manual and scheduled run. See `docs/AlgDescription.md`,
> «One forum topic instead of the whole chat». The two never share a column:
> a campaign chat that the owner also added to his list is read through HIS
> pin, and the campaign keeps posting into `outreach_targets.topic_id`.

- **Which topic (owner's rule, 22.11.2026).** The old rule took the freshest
  thread — Telegram ranks topics by their last message — and picked «Правила»,
  «КУПЛЮ/ПРОДАМ» and «Навигация» as a digest's home. The choice is now made on
  evidence, and the CONVERSATION decides, not the size:
  - «General» (id `1`), closed, hidden and deleted topics are skipped, and so is a
    topic whose NAME is a stop word (`TOPIC_NAME_BLOCK`: правила, навигация,
    объявления, барахолка, куплю, продам, вакансии, услуги, отдам, обмен
    ссылками, подписки, реклама, прайс, price, market, ads, биржа, обо мне,
    о группе, о себе, работа/работу/работы). «Болталка», «Курилка»,
    «Флудилка» are deliberately NOT blocked — that is what a digest is for.
  - Up to `TOPIC_SCAN` (6) of the remaining topics are sampled, 100 messages each
    (`TOPIC_PICK_SAMPLE`), no model, no tokens. Each sample gives the DISCUSSION
    coefficient (the share of messages that answer another message) and the volume
    (messages/day). Boards are dropped, and so is a topic below
    `TOPIC_MIN_VOLUME` (10 messages a day — at 0,1/day the 200-message window
    would never fill); a sample that could not be read is «unknown» and never
    excludes a topic. The four most discussed are the shortlist (`TOPIC_PICK`)
    and the first is served. Size is only the tie-break: a huge one-way feed
    loses to a smaller live discussion.
  - The topic is chosen once, at the permission check after the join, and
    remembered in `outreach_targets.topic_id`; a target joined before the feature
    picks one at its next dispatch.
  - **Before the join** Telegram gives one answer only: the entity's `forum`
    flag. The topic LIST is members-only — `channels.getForumTopics` answers
    `CHANNEL_PRIVATE` until the account is inside (core.telegram.org, checked
    1.12.2026), so a forum cannot be judged before it is joined. The plan's
    `topics: 0` is the one case refused unjoined: a chat that must not be served
    is not worth a join and a leave. A forum with no live topic is judged after
    the join and left by the two-day rule below.
  - When nothing suitable is left the chat is NOT rejected at once:
    `topic_state=none`, nothing is posted, and the choice is retried on the next
    interval (the round is `posts_skipped` / `no_suitable_topic`). The first such
    answer starts a two-day wait (`topic_none_since`); after it the chat is
    `rejected` with `no_topic` and left by `leave_tick` (owner's rule,
    1.12.2026). `topics: 0` in the plan keeps the old behaviour — `rejected` with
    a reason instead of posting into «General»; a later plan that turns forums
    back on revives exactly those refusals (`probe_verdict=topics`) to
    `checking`.
  - A one-off review of every joined chat: `tools/rescan_topics.py --start`
    (as the service user — the tool imports the service and therefore the
    secrets file). The
    service walks them one per pass (60 s), only READS, rewrites the topic and
    writes `outreach/topics_rescan.csv`; `--status` shows what is done.
- **Reading.** `main.forum_topic_messages` reads the thread with
  `iter_messages(reply_to=<topic id>)` (i.e. `messages.getReplies`) and sorts it
  by id, newest first. Measured live on 17.11: the iterator does return the
  NEWEST messages first, while a NEGATIVE `add_offset` — the «last N» idiom of
  `getHistory` — returns an EMPTY page for `getReplies`, so the tail must not be
  read that way. The read is capped at `TOPIC_READ_LIMIT` (500) messages, above
  the post interval (`outreach.window_size`, 200 by default).
  `GetForumTopicsByID` adds the thread's LAST message id and date (one request,
  logged as `🧵 topic … top=… last=…`): a «liveliest» topic can still have been
  silent for days — the first live digests came out empty exactly because of
  that, not because of the reader.
  Inside a topic every message carries a `reply_to` header pointing at the root;
  that is a thread marker, not an answer, so it is not counted as a reply (the
  probe) and not pulled in as a parent (the collector).
- **Publishing.** The topic id is the id of the root service message — the value
  `messages.sendMessage` takes as `reply_to_msg_id` (NOT `ForumTopic.top_message`,
  which is the last message of the topic). Every route carries it: rich, the .md
  fallback, the link and the file. The id is stored in the summary's publication
  payload, so the «Опубликовать» button reposts into the same topic.
- **Cost.** One topic is one digest: the tokens of one summary and one post in
  the chat. A topic refused at send time (`TOPIC_CLOSED` / `TOPIC_DELETED`, 406) is a
  `topic_gone` failure: it does **not** touch the chat's publication health, the
  topic is forgotten and the next interval picks again. That is also why the
  scope is one topic, not N: each extra topic is another digest and another post.
- **Known limits.** The candidate order still starts from the topics' own order
  (last message first), so a very old but heavily discussed topic can be missed.
  A forum whose only open topic is «General» is set aside; a **silent** chosen
  topic yields an empty digest (the core treats it as a successful run and the
  owner gets a «no messages» line every interval — not yet backed off); a rich
  message *inside* a topic is expressible in the current layer (both fields
  exist on `sendMessage`) but not yet verified live; and a topic read looks no
  further back than its newest 500 messages (`TOPIC_READ_LIMIT`), so a
  post interval above 500 is not honoured in full.

A rejected chat is never posted to, spends no tokens, and is named on the
manual work list; on its own criteria (a Ukrainian chat, a listing board) it is
also left, so its subscription slot comes back. The probe **cannot replace the
join** — reading requires membership — it only stops the post.

## The report and the manual work list

Both are **projections of the DB**, written every pass (atomic, through a temp
file + `os.replace`, inheriting the process umask so the operator can read them;
`tempfile.mkstemp` was wrong here — it forces 0600).

- `BOT_OUTREACH_REPORT` (`outreach/report.csv`) — one row per target:
  `campaign, chat_id, username, title, topics, topic, account, state,
  probe_verdict, probe_note, joined_at, left_at, membership, publish_state,
  posts_ok, posts_failed, posts_skipped, last_post_at, last_error, attempts,
  admin_contact, consent, gate_bot, fit_score, mutes, next_run_at, updated_at`.
  `account` is the reader key serving the chat (READERS.txt) — with several
  accounts this column is what answers «which chat is on which account», and
  the membership columns are read for THAT account. `topics` is the
  plan's setting (0/1); `topic` names the forum thread served («Название (#id)»),
  or says why a forum is not posting («нет открытой темы», «тема потеряна,
  выбор повторится»); `left_at` is when the account gave the slot of a refused
  chat back (empty while it is still inside). The membership and publication
  columns are read from **their own tables**, not copied into the target: the run
  path acts on those records, so a report built from a copy could claim a chat
  works while the run path refuses it.
  `posts_ok` counts only copies that really reached the chat: a round whose copy
  was refused is not a post — a send failure increments `posts_failed`,
  anything else that kept the copy out (a spent limit, the short-post gate, a
  paused account) increments `posts_skipped`, and `last_post_at` stays where it
  was, so the messages of a round the chat never saw are not declared covered
  (18.11.2026: the report claimed 70 posts against 49 real deliveries).
- `BOT_OUTREACH_MANUAL` (`outreach/manual.csv`) — the chats that did not end up
  `joined` and were not left untried (`verify`, `gate`, `pending`, `failed`,
  `rejected`, `blocked`, `left`, `dropped`), with a ready-to-open `link` (`t.me/<name>`, or the
  invite `t.me/+hash` it was added with — an id is not a key) and an `action`
  line naming the real cause: «чат удаляет саммари», «чат запретил
  публикацию», «аккаунт не может открыть чат», «аккаунта нет в чате», «заявку
  не одобрили за 48 часов». The file is rewritten from scratch every pass, or it
  stops being trustworthy: a chat that came back to life leaves the list.
- **Nothing is ever deleted for failing.** A target disappears only when it was
  never tried and a `replace` plan omits it.

Not in a file: the captcha reminder (every 6 h) and the other notices for the
owner — they go to the ops group's topics, not to the operator's DM. Which class lands
in which topic, and how a line names the account to act with, is in
`docs/AlgDescription.md`, «Service messages for the owner (ops channel)». The
report is not sent as a document anywhere — the operator reads the files.

## The guests' own adds (the panel's second list)

The lists above answer «what happened to the PLAN». A chat a guest adds himself
through the bot's own «Добавить чат» is a different question, and the tables
above cannot answer it: `memberships` is keyed by the ACCOUNT
(`reader, chat_id`), and the shared guest reader is used by everyone — so a
personal failure never said WHICH guest could not get in, and an entry nobody
approved was deleted outright after 48 h.

`guest_joins` (`service/db.py`) is that record: one row per `(owner_id, ref)`
with the state (`joined` | `pending` | `failed` | `gave_up`), a short reason,
the chat id once it is known and the timestamps. It is written by
`ui._add_chat` for EVERY outcome — a chat that is now entered as well as a
failure, so the panel always shows the current state of that add — and it is
settled by the same membership watcher that discovers an approval or gives up
after `membership.GIVE_UP_HOURS` (48 h). So a chat the guest did get into (or one
whose request is approved later) leaves the list by itself.

The admin panel shows it as «👥 Не удалось вступить гостям» — right under «👥 Чат
для гостей» — with the number of unfinished adds on the button, the person who
tried (his `@username`, else the id), the chat, the reason and a `t.me` button
when there is something to open. A `t.me` link can be dead for a living chat:
Telegram answers «такого чата не существует» to an account it has BANNED there
(`publish_state.last_class = chat_banned`), so the link is not the thing to
check — the chat's public page is. The admin's own tool «чат для гостей»
(`reader_only`) is recorded too, with `via='panel'`: a chat the shared reader
could not be brought into is the owner's to-do whoever pressed.

The table is part of the CSV snapshot (full fidelity, 2026-12-01): its `ref` may
be a live invite link, so `backup/` and its git history must stay in the private
repository (`docs/backup.md`).

## Limits and risks

- **Volume is the signal that matters most.** Joining a stranger's chat is the
  action anti-spam bots ban for, so the ceiling is deliberately low — 15 joins a
  day per account since 28.11.2026 (140 before the pool, 20 in between) — and
  more accounts raise the total, not the per-account volume.
  The pause lowers the machine signature but not the volume, and a premium
  account doubles only the subscription ceiling (500 -> 1000), not the tolerance
  for volume. Telegram
  publishes no number — the real brakes are `FLOOD_WAIT`, the 500/1000
  subscription ceiling, and `account_state` (a restricted account pauses every
  publication from it).
- **Unsolicited posting is what Telegram calls spam.** Mitigations in place: one
  post at a time, a per-account anti-flood slot
  (`BOT_PUBLISH_MIN_INTERVAL`), publication health (a chat that refuses us or
  deletes our posts is dropped), the content probe, and the campaign's own
  pacing. A deletion counts from the FIRST one (`publish.REMOVAL_LIMIT = 1`,
  18.11.2026): the chat's filter or a moderator removed the post on purpose, and
  a second attempt repeats the offence under the same account every other chat
  is judging. Such a chat stays `removing` for good — unlike a `blocked` one, it
  is never retried automatically after `BLOCK_RETRY_HOURS`; only a reset in the
  panel brings it back.
- **The anti-spam portrait: a shared tail plus many chats, not the text of the
  digest.** Measured on 18.11.2026, when the reader account was already in the
  Lols.bot ban list: `lols_ban` from 17.11 03:22 MSK — the night AFTER the first
  posts — and their own numbers for the account were «1 message in 1 chat with
  **5.9% uniqueness**, joined 13 chats in a day, banned in 41 chats». That
  uniqueness is our **fixed tail**, the only literally identical part of every
  post: the «Темы по популярности…» header, the statistics block (removed on
  18.11.2026, see below) and the `@ChatSummariBot` signature. A digest of a dozen topics hides the tail; an
  empty one («Нет содержательных тем для сводки», 89 bytes of report with a
  ~200-byte tail) is almost nothing BUT the tail, and that is what a filing
  system reads as a template mailing. Rules that follow, and a post that breaks
  them is worth more than a ban:
  - a post shorter than **2 048 bytes** of published text is **not sent** into
    the chat — the rule is about the tail's share, not about content: at that
    size the shared tail is under ~15% of the post, and a normal digest (30–70
    KB) is never touched. The gate is measured on the rich text that would go
    out, it is checked BEFORE the anti-flood slot (a refusal costs neither the
    slot nor the quota), it is logged as `publish_skipped reason=too_short`, and
    it covers the automatic paths only (the campaign and a scheduled chat's own
    switch) — the owner's «Опубликовать» button is not overruled, because he has
    already seen the text (agreed 18.11.2026, `runner.MIN_PUBLISH_TEXT_BYTES`);
  - the shared tail is kept as short as it can be; statistics exist to be cut
    first, since they repeat in every chat — **cut on 18.11.2026**: the block is
    commented out in `main.py` (both the rich spoiler and the plain-text lines)
    and the tests now pin its absence, so a silent return fails the suite;
  - posts are paced instead of fired in a burst, and a new batch of chats is not
    published to on the same night it was joined.
  A Lols.bot entry is **network-wide**: it is read when the account joins any
  chat where that bot's check is on, so the reader is kicked within ~2 minutes
  (`left:chat_banned`) in each of them — measured 37 of 37 kicks with no post
  involved, median 1.7 min. It is not lifted by removing the chat or by changing
  the profile (both tried); the path is the appeal to `@example_userbot`, and only
  then a decision about a new account — a new account with the same posting
  pattern is banned the same way.
- **Consent became a step of its own (18.11.2026).** «The admin has not objected»
  is not permission, and the answer of a chat decides whether the campaign posts
  there at all: every target carries `admin_contact`, `consent`
  ('' not asked | `asked` | `granted` | `refused`) and `gate_bot`, and the
  admin list is read only AFTER the join — Telegram shows no participant list to
  a stranger, so asking before entering is impossible. A refusal drops the
  chat out of the publish queue for good without touching the membership, and
  out of the JOIN queue of EVERY campaign row: the verdict belongs to the chat,
  not to the row that heard it, so a duplicate is closed before it knocks and a
  request already sent is cancelled and given back (2.12.2026 — the second
  account asked to join «Технические писатели», where the refusal had stood
  since 20.11);
  `BOT_OUTREACH_REQUIRE_CONSENT=1` makes `granted` the only state that is
  served. An invite link an admin issues is stored next to the answer: it is
  both the proof of consent and the one way into a gated chat that skips the
  gate altogether.
- **Asking the admin is no longer a gate (21.11.2026).** The owner dropped the
  rule «post into a stranger's chat only on an explicit request»: asking costs
  days and gets the asking account muted by the chat, while the digest is what
  the chat can judge by itself. `consent` keeps its meaning as a RECORD
  ('' not asked | `asked` | `granted` | `refused`), a `refused` row still leaves
  the publish queue for good, and `BOT_OUTREACH_REQUIRE_CONSENT` stays 0 — the
  campaign no longer waits for permission before its first post.
- **The fit score ranks whom to ask.** The verdict probe answers «разговор или
  доска» and stops a post; the score (`probe.parse_score`, column `fit_score`)
  answers «насколько сюда подходит ежедневная сводка» on a 0-10 scale, with the
  ad share and the risks (bots banned in the rules, adult content, political
  flame) next to it, and once per chat (`fit_at`). One rule lives in code, not
  in the prompt: a high score with an ad share ≥ 0.6 is a board, because a
  prompt can be argued with and a check cannot.
- **Inspection cannot save joins**, only posts: the membership (and its slot) is
  spent either way. The language screen is the one exception — it refuses a
  Ukrainian chat before the join, so a chat we would leave later never costs a
  slot.
- **Leaving is one-way in practice.** A public chat can be joined again at once;
  a private one needs the admins' approval anew, and the exit is visible to them.
  That is why it happens only for a chat the campaign refused on its own criteria
  (below), never for one that merely muted us.
- **The sending account is not the owner's personal account** on purpose: mass
  joining and posting is the highest-risk activity in the project.

## Open questions (verify, do not assume)

- **History right after joining.** How far back a member can read immediately
  after a join is unmeasured — the first digest's interval (200 messages by
  default, no time window since 21.11.2026) and the 2-6 h delay before the first
  post are a guess that fits the observed behaviour.
- **A forum's topic ranking** is taken from the documented order of
  `messages.getForumTopics` (last message of the topic); the first page is
  assumed to be the liveliest. Confirmed on one real forum? Not yet.
- **Rich messages inside a topic.** The installed layer carries both `reply_to`
  and `rich_message` on `sendMessage`, and the service passes both, but the
  combination is not described in the public method page — verify on a live
  forum (a refused rich post falls back to the .md file, which also carries the
  topic).
- **Message links inside a topic.** The prompt builds citations as
  `https://t.me/c/<chat_id>/<message_id>`; Telegram's own "copy link" for a
  forum message is `.../<topic_id>/<message_id>`. Whether the shorter form
  resolves is unverified.
- **Probe thresholds are a first cut.** They are tuned from `probe_verdict` /
  `probe_note` in the report, on chats the campaign really meets.
- **Per-chat spend is not recorded.** `token_usage` is per user per day,
  `summaries.messages` keeps only the message charge (not tokens), and the
  report cannot carry the cost of a chat (or a campaign) until a per-chat token
  counter exists.
- **Which owner pays.** A campaign run charges the owner's budget and lands in
  that owner's `token_usage`, mixed with the admin's own runs.
- **The account is per chat, not per role.** `runner.run_for_owner` reads
  through `engine.reader_for_chat`, i.e. the chat's pin (`chats.reader`); the
  campaign writes the target's account there before a run
  (`outreach_targets.reader`). A dedicated outreach account therefore needs no
  new argument — it is the target's reader.
- **Alternative to name-based screening:** a structure measurement before the
  join is impossible (reading needs membership), so the probe is the scalable
  answer — but a cheaper pre-screen of the *pool* (e.g. per-source yield) is
  worth building if the pool keeps producing boards.
