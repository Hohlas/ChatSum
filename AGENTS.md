# Project goal
ChatSum is a Telegram summarizer service (stage 2): one classic bot (Bot API, aiogram) as the only DM UI for the admin and many guest users, served by a pool of **reader accounts** in one process (the owner's personal account `admin`, the guest reader slot, the other guest slots used by the campaign, and optional per-user accounts from `USER_READERS`). Point of entry: `./venv/bin/python bot_service.py`. The old modes (GitHub Actions duty, VPS userbot) are retired; the analysis core is split between `main.py` (the run layer) and `core/`.

# Solution quality
- If inputs are missing or contradictory, say so directly.
- Rely on verifiable primary sources (official docs, standards, API specs); when a source is secondary, name its type and origin.
- Separate facts and supported conclusions from assumptions and hypotheses, and mark the latter explicitly.
- Choose pragmatic solutions grounded in best practices; prefer soundness and accuracy over ease of implementation.
- When alternatives exist, list them with reasoning.

# Dialogue rules
- Treat my ideas critically: do not accept them without verification — I may lack expertise.
- Push back with facts, not opinions; you are not obliged to agree, you are obliged to argue your case.
- Ask clarifying questions when a request is ambiguous or lacks context.

# Response rules
- Answer first: the verdict in one or two sentences; if the premise is wrong, say so there. A few lines is the norm, one line is a valid answer.
- Then why, and what it means for the owner: causes, consequences, decisions. The owner leads the project, not the code.
- If more is truly needed, put the short version first and the rest under «Детали».
- Do not restate the question or narrate what was read and checked; keep a detail only if the owner must act on it, otherwise drop it.
- Avoid jargon, loanwords and narrow terms; define a term on first use.

## Language rules
- Reason step by step in English.
- Keep code, identifiers, comments, specs, plans and audit notes in English; do not translate them.
- Write the final answer to the user in Russian only.

# Mandatory rules
- This is the public snapshot of the service: personal data and the private deployment files (`docs/`, `TERMS.txt`, `READERS.txt`, `EXCLUDED_USERS.txt`, `PRIORITY_USERS.txt`, `backup/`, `outreach/`, `ops/outbox/sent/`) are not part of it. `BOT_CONFIG.txt` is included as a sanitized example. Read `README.md` for the service description and launch.
- Read files over 60 KB in a targeted way only (Grep, rg by keyword, Read with offset/limit).
- Dependencies — `requirements.txt` (ranges), dev tools — `requirements-dev.txt` (pytest), the exact installed set — `requirements.lock`. Python >= 3.10, env `./venv`; tests: `./venv/bin/python -m pytest -q tests/test_bot_service.py` (must stay green).
- Prod is live on VPS: the runtime code is `bot_service.py`, `main.py`, `core/` and `service/`; edits reach the service only after a restart, and tests must be green before it.
- The retired userbot mode keeps no backward compatibility: the analysis code is free to refactor.
- Use subagents:
  - for research across docs and code;
  - for independent tasks that can run in parallel.
- Before changing code, load the `code` skill.

# Project layout
.
├── bot_service.py        # Entry point: process wiring (config, DB, bot, readers, scheduler, loops)
├── main.py               # Run layer: run_analysis / create_summary and the config loaders
├── core/                 # Analysis core (shared summarizer): config, llm, generation, summary,
│                         #   report, render, resume, telegraph, chunk, collect, commands, text,
│                         #   files, errors
├── service/
│   ├── config.py         # Env + BOT_CONFIG settings (reader slots, limits; repr redacts secrets)
│   ├── db.py, db_*.py    # SQLite/aiosqlite schema and queries (SCHEMA in db_schema.py)
│   ├── engine.py         # resolve a chat, ensure reader membership, run a summary
│   ├── runner*.py        # summary execution: role routing, quotas, cap, publication
│   ├── ui*.py            # aiogram UI: routers, menus, filters, schedules, admin panel (DM only)
│   ├── publisher.py, inline_publish.py    # delivery seams: Bot API post, inline result
│   ├── publish*.py       # publication health: error classes, rights, pacing, statuses
│   ├── outreach.py, outreach_report.py, plan.py, probe.py    # campaign: plan, joins, posts, report
│   ├── alerts.py, ops.py, daily.py, topup.py, pool.py    # alerts, ops topics, campaign reporting
│   ├── membership.py, letters.py, guest_talk.py    # joins, admin letters, guest correspondence
│   ├── payments.py, stars.py    # Stars catalog, payments and ledger
│   ├── i18n.py, uiformat.py     # User-facing texts (ru/en) and display formatters
│   └── backup.py, log.py, errors.py, scheduler.py, quota.py, refs.py, mention.py,
│       htmlsafe.py, restriction.py, records.py, digest.py, share.py, payload.py, period.py
├── tests/test_bot_service.py    # Unit tests: no network, run from repo root, addressable groups
├── tools/                # One-off CLI tools: find_chats, make_plan, sessions, ops, backup, probes
├── scripts/              # setup.sh, telegram-bot-service.service.example (systemd)
├── .github/workflows/tests.yml    # CI: runs the pytest suite; a red CI blocks a change
├── assets/               # Tracked images
├── MODEL_CONFIG.txt      # Provider params, two role slots and the shared reserve model
├── BOT_CONFIG.txt        # Non-secret service settings (this file wins over the environment)
├── PROMPT.txt            # Shared summary prompt
├── LICENSE               # MIT
├── chatsum.env.example   # Template for /etc/chatsum/chatsum.env (secrets stay outside the repo)
├── requirements.txt, requirements-dev.txt, requirements.lock
└── README.md             # User docs (launch section «Запуск: сервис»)

Data: `bot_service.db` (gitignored state); in the private deployment `backup/` (tracked CSV snapshot), `outreach/` and `ops/outbox/` are work directories, `html_reports/` is gitignored output.
