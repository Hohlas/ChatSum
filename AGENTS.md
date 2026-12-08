# Project goal
ChatSum is a Telegram bot (userbot) that produces AI summaries of chats: on owner command and on schedule. One codebase, two runtime modes (exactly one at a time): a long-lived process on VPS (`python3 main.py`) and short-run duty on GitHub Actions (cron `*/11`, leader/standby via the `state` branch).

# Solution quality
- If inputs are missing or contradictory, say so directly.
- Rely on verifiable primary sources — documents holding first-hand information: official docs, standards, API specifications. When using secondary sources, state their type and origin explicitly.
- Choose pragmatic solutions grounded in best practices. Prefer soundness and accuracy over ease of implementation.
- When alternatives exist, list them with reasoning.
- Prefer facts and well-supported conclusions. Mark assumptions, hypotheses, and ideas explicitly. No guesswork or speculation.

# Dialogue rules
- Treat my ideas critically: do not accept them as truth without verification — I may lack expertise.
- Push back with facts, not opinions. You are not obliged to agree — you are obliged to argue your case.
- Ask clarifying questions when a request is ambiguous or lacks context.

# Response rules
- Answer in plain Russian.
- Explain via goal, reason, and consequence.
- Avoid jargon, loanwords, and narrow terms. If a term is necessary, define it on first use.

## Language rules
- Reason step by step in English.
- Keep code, identifiers, comments, specs, plans, and audit notes in English. Do not translate them.
- Write the final answer to the user in Russian only.

# Mandatory rules
- Before starting a session, read `docs/AlgDescription.md` (design and invariants) and `docs/CONTEXT_HANDOFF.md` (live state). Stable knowledge lives only in AlgDescription, current state only in the handoff — do not duplicate between them. Do not update them unless asked.
- Entry points are thin: `main.py` (~390 lines, VPS) and `run_once.py` (~260 lines, Actions duty); heavy code lives in the `chatsum/` package (largest modules ~1.1–1.4k lines: `llm_service.py`, `analysis.py`, `commands.py`, `summary_core.py`). Use targeted reads (grep, Read with offset/limit) for any module over ~60 KB.
- Dependencies — `requirements.txt` (telethon, apscheduler, openai, httpx, telegraph, dotenv); reproducible pins in `requirements.lock` (dev: `requirements-dev.lock`). Python >= 3.10, env `./venv`; tests: `./venv/bin/python -m pytest -q tests/` (or legacy `./venv/bin/python tests/test_run_once.py`) — must stay green.
- For bugfixes, do not refactor "along the way".
- Secrets (`private.txt`, `telegram_session.txt`, `*.session` — in `.gitignore`) — never commit, print, or display.
- Prod: the GitHub Actions schedule is disabled (manual duty only, see `.github/workflows/summarize.yml`); pushes to `main` still affect the VPS bot and the next manual run. Runtime edits (`main.py`, `run_once.py`, `chatsum/`, `.github/workflows/`) carry risk — tests must be green after changes.
- `git commit`, `git push` — only on explicit user request.

# Project layout
.
├── main.py                     # Thin VPS entry: builds ChatSumBot and starts it
├── run_once.py                 # Thin Actions entry: leader/standby, inbox, due tasks, state
├── chatsum/                    # Package: constants, clients, analysis, publish, duty, commands
├── tests/
│   └── test_run_once.py        # Unit tests (735 PASS; pytest or run from repo root)
├── tools/                      # One-off helpers: gen_session.py, get_channel_id.py, legacy test_bot.py
├── scripts/                    # sh: setup, start/stop (screen), push_github_secrets, systemd-unit
├── docs/
│   ├── AlgDescription.md       # Agent onboarding: algorithm, gate numbers, incidents (read first)
│   ├── CONTEXT_HANDOFF.md      # Last-session context (live state)
│   ├── CONFIG_MANAGEMENT.md    # Config formats
│   └── audit.md                # Context audit (not a source of truth)
├── .github/workflows/
│   └── summarize.yml           # Manual duty (schedule disabled), timeout 150, tests step
├── SCHEDULE.txt                # Slots `chat|HH:MM|limit` (MSK)
├── PROMPT.txt                  # Summary prompt
├── EXCLUDED_USERS.txt / PRIORITY_USERS.txt
├── private.txt.example         # Secrets template (private.txt itself — local only)
├── requirements.txt / requirements.lock (dev: requirements-dev.txt / -dev.lock)
└── README.md                   # User docs (setup, both modes)
