#!/usr/bin/env bash
# Bootstrap окружения ChatSum: venv + зависимости + заготовка файла секретов.
# Идемпотентен: безопасно запускать повторно (чинит битое venv).
# Дальше: установите файл секретов и смотрите README.
# Секреты живут ВНЕ репозитория — в /etc/chatsum/chatsum.env; их подаёт systemd
# (см. README «Хранение секретов на сервере»). Внутри проекта файла с секретами нет.
set -euo pipefail
cd "$(dirname "$0")/.."   # корень репо (сам скрипт живёт в scripts/)

VENV_DIR="venv"

echo "== 1/4 Python =="
if ! command -v python3 >/dev/null; then
  echo "❌ python3 не найден. Ubuntu/Debian: sudo apt install -y python3 python3-venv python3-pip"
  exit 1
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "❌ Нужен Python 3.10+, найден: $(python3 --version)"
  exit 1
fi
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
  echo "❌ Нет модуля venv. Ubuntu/Debian: sudo apt install -y python3-venv"
  exit 1
fi
echo "✅ $(python3 --version)"

echo "== 2/4 Виртуальное окружение ($VENV_DIR) =="
NEED_VENV=0
if [ ! -x "$VENV_DIR/bin/python" ]; then
  NEED_VENV=1
elif ! "$VENV_DIR/bin/python" -c 'import telethon' 2>/dev/null; then
  echo "⚠️  $VENV_DIR существует, но зависимости битые — пересоздаю."
  NEED_VENV=1
fi
if [ "$NEED_VENV" = 1 ]; then
  rm -rf "$VENV_DIR"
  python3 -m venv "$VENV_DIR"
fi
echo "✅ venv готов"

echo "== 3/4 Зависимости =="
"$VENV_DIR/bin/pip" install -q -r requirements.txt
"$VENV_DIR/bin/python" -c 'import telethon, dotenv; print("✅ зависимости на месте")'

echo "== 4/4 Конфигурация и gh =="
if [ -f /etc/chatsum/chatsum.env ]; then
  echo "✅ файл секретов найден: /etc/chatsum/chatsum.env"
else
  echo "i️  Файла секретов /etc/chatsum/chatsum.env пока нет. Установите его (от root):"
  echo "      install -o chatsum -g chatsum -m 600 chatsum.env.example /etc/chatsum/chatsum.env"
  echo "      sudo nano /etc/chatsum/chatsum.env   # впишите реальные ключи"
fi
if command -v gh >/dev/null; then
  echo "✅ gh найден: $(gh --version | head -1)"
else
  echo "ℹ️  gh не найден — для сервиса он не нужен (Actions-режим выведен из эксплуатации)."
fi

echo ""
echo "Готово. Дальше:"
echo "  1. Заполните /etc/chatsum/chatsum.env (Telegram API + ключи провайдера + " \
     "ADMIN/GUEST_TELEGRAM_SESSION + BOT_API_TOKEN)"
echo "  2. Сгенерируйте строковые сессии читателей: ./$VENV_DIR/bin/python tools/gen_reserve_session.py"
echo "  3. Запустите сервис: ./$VENV_DIR/bin/python bot_service.py"
