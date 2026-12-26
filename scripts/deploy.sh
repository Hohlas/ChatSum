#!/usr/bin/env bash
# Deploy ChatSum: offline smoke, restart the systemd service, live smoke.
#
# Run on the VPS from the repository (normally with sudo):
#   sudo scripts/deploy.sh
#   sudo scripts/deploy.sh --service chatsum-bot-service
#   sudo CHATSUM_SERVICE_USER=chatsum scripts/deploy.sh
#
# The live smoke runs as the service user so it can read
# /etc/chatsum/chatsum.env; it never writes to the database or sends messages.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="${CHATSUM_SERVICE:-chatsum-bot-service}"
SERVICE_USER="${CHATSUM_SERVICE_USER:-chatsum}"
PY="$ROOT/venv/bin/python"
export PYTHONDONTWRITEBYTECODE=1

usage() {
  cat <<EOF
Usage: $0 [--service NAME] [--user USER]

Restarts the systemd unit and verifies the host with tools/smoke.py:
  1. offline smoke (no network/secrets);
  2. systemctl restart + wait until active;
  3. live smoke as the service user (config, DB, Bot API, reader sessions, RAG).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --service)
      SERVICE="${2:?--service needs a unit name}"
      shift 2
      ;;
    --user)
      SERVICE_USER="${2:?--user needs a user name}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Неизвестный аргумент: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ! -x "$PY" ]]; then
  echo "❌ Не найден venv: $PY (сначала запустите scripts/setup.sh)" >&2
  exit 1
fi

cd "$ROOT"

echo "== 1/3: offline smoke =="
"$PY" tools/smoke.py

echo "== 2/3: restart $SERVICE =="
if ! command -v systemctl >/dev/null 2>&1; then
  echo "❌ systemctl не найден: deploy рассчитан на systemd-хост" >&2
  exit 1
fi
if [[ "$(id -u)" -eq 0 ]]; then
  SYSTEMCTL=(systemctl)
else
  SYSTEMCTL=(sudo systemctl)
fi
"${SYSTEMCTL[@]}" restart "$SERVICE"
active=0
for _ in $(seq 1 60); do
  if "${SYSTEMCTL[@]}" is-active --quiet "$SERVICE"; then
    active=1
    break
  fi
  sleep 1
done
if [[ "$active" != 1 ]]; then
  echo "❌ $SERVICE не поднялся за 60 секунд" >&2
  "${SYSTEMCTL[@]}" status --no-pager "$SERVICE" || true
  exit 1
fi

echo "== 3/3: live smoke =="
run_live() {
  if [[ "$(id -un)" == "$SERVICE_USER" ]] || ! command -v sudo >/dev/null 2>&1; then
    "$PY" "$ROOT/tools/smoke.py" live --service "$SERVICE"
  elif [[ "$(id -u)" -eq 0 ]]; then
    sudo -u "$SERVICE_USER" -H -- "$PY" "$ROOT/tools/smoke.py" live --service "$SERVICE"
  else
    sudo -u "$SERVICE_USER" -H -- "$PY" "$ROOT/tools/smoke.py" live --service "$SERVICE"
  fi
}
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  echo "⚠️  Пользователь $SERVICE_USER не найден: live smoke пойдёт от текущего пользователя" >&2
  "$PY" "$ROOT/tools/smoke.py" live --service "$SERVICE"
else
  run_live
fi
echo "✅ deploy smoke OK"
