#!/usr/bin/env python3
"""Commit and push the CSV state copy — the offsite half of the backup, by hand.

The service does this itself when `BOT_BACKUP_GIT_PUSH=1` (see
`service/backup.py::git_commit_push`); this tool is exactly the same step,
run manually. Uses: check a freshly rotated `BOT_BACKUP_GIT_TOKEN`, or push
right now without waiting for the interval.

Run it as the SERVICE user — only that account can read the token file:

    sudo -u chatsum /home/chatsum/git/ChatPrivate/venv/bin/python \
        /home/chatsum/git/ChatPrivate/tools/backup_push.py

Modes:

    (без ключа)  коммит каталога копии и push — то же, что делает сервис
    --check      спросить GitHub, принимает ли он этот токен (ничего не пишет)
    --probe      проверить право ЗАПИСИ: создать и сразу удалить служебную
                 ветку `chatsum-token-check` (в репозитории ничего не остаётся)

Prints the result: {'committed': bool, 'pushed': bool, 'ahead': int,
'head': str|None, 'error': str|None}. Exit code 0 when nothing failed, 2 on a
refused commit or push (the reason is in `error`).
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

# This file lives in tools/; the repository root is its parent. The settings
# path (BOT_CONFIG.txt) and BOT_BACKUP_DIR are relative to the working
# directory of the service, which is that root — so the tool works from any
# directory it is started in.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

# Same fallback as bot_service.py: systemd passes the secrets file through
# EnvironmentFile=, a manual run reads it here instead. That file is 600 and
# belongs to the service user, so running the tool as anybody else is a dead
# end — say so plainly instead of letting dotenv raise.
SECRETS_FILE = os.environ.get("CHATSUM_ENV_FILE", "/etc/chatsum/chatsum.env")
try:
    load_dotenv(SECRETS_FILE, override=False)
except OSError as exc:
    print(f"не удалось прочитать файл секретов {SECRETS_FILE}: {exc}\n"
          "Запускать инструмент нужно от имени сервисного пользователя:\n"
          f"  sudo -u chatsum {os.path.join(ROOT, 'venv/bin/python')} "
          f"{os.path.abspath(__file__)}", file=sys.stderr)
    raise SystemExit(2)

from service import backup  # noqa: E402
from service.config import Config  # noqa: E402

# The throwaway branch of `--probe`: created and deleted in the same run.
PROBE_REF = "refs/heads/chatsum-token-check"


def _backup_repo(cfg: Config) -> str:
    """The checkout that owns BOT_BACKUP_DIR (normally the private state repo)."""
    return os.path.abspath(os.path.expanduser(
        cfg.backup_git_repo or ROOT))


def _git(cfg: Config, args: list):
    """One git call with the service's credentials (full output for the user)."""
    env = backup._git_env(cfg.backup_git_token)
    return backup._git(_backup_repo(cfg), args, env=env, timeout=60)


def _check(cfg: Config) -> int:
    """Does GitHub accept this token at all? Nothing is written anywhere.

    `git push --dry-run` still does the handshake with the server, so a wrong
    or expired token is refused right here. A token that is merely read-only
    passes this check and fails on a real push — see `--probe`.
    """
    proc = _git(cfg, [*backup._auth_args(cfg.backup_git_token), "push",
                      "--dry-run", "origin",
                      f"HEAD:refs/heads/{cfg.backup_git_branch}"])
    ok = proc.returncode == 0
    print(("✅ GitHub принял токен" if ok else "❌ GitHub отказал в токене")
          + f" · ветка {cfg.backup_git_branch} · {(proc.stderr or '').strip()}")
    return 0 if ok else 2


def _probe(cfg: Config) -> int:
    """Proves the token may WRITE: a throwaway branch appears and is removed.

    A dry run cannot show this — the server only checks the right to update a
    ref once it is asked to update one. The branch name is fixed, so a run
    interrupted between the two calls leaves one predictable ref to delete.
    """
    push = _git(cfg, [*backup._auth_args(cfg.backup_git_token), "push", "origin",
                      f"HEAD:{PROBE_REF}"])
    if push.returncode != 0:
        print("❌ право записи не подтверждено: "
              + backup._git_failure(push.stderr or push.stdout))
        return 2
    drop = _git(cfg, [*backup._auth_args(cfg.backup_git_token), "push", "origin",
                      "--delete", PROBE_REF])
    if drop.returncode != 0:
        print("⚠️ ветка создана (право записи есть), но не удалилась: "
              + backup._first_line(drop.stderr or drop.stdout))
        return 2
    print("✅ право записи подтверждено (служебная ветка создана и удалена)")
    return 0


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cfg = Config.from_env()
    if not cfg.backup_dir:
        print("BOT_BACKUP_DIR пуст: выгрузка выключена, отправлять нечего.",
              file=sys.stderr)
        return 2
    if not cfg.backup_git_token:
        print("BOT_BACKUP_GIT_TOKEN пуст (нет файла секретов или строки в нём): "
              "push без токена не пройдёт.", file=sys.stderr)
        return 2
    if "--check" in args:
        return _check(cfg)
    if "--probe" in args:
        return _probe(cfg)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    result = backup.git_commit_push(
        _backup_repo(cfg), cfg.backup_dir,
        message=f"backup: {stamp} CSV snapshot · manual run",
        branch=cfg.backup_git_branch, token=cfg.backup_git_token)
    print(f"каталог: {cfg.backup_dir} · ветка: {cfg.backup_git_branch} · "
          f"токен: {'есть' if cfg.backup_git_token else 'НЕТ'}")
    print(result)
    return 2 if result["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
