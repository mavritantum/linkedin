#!/usr/bin/env bash
# Тонкая обёртка над Telegram Bot API — канал уведомлений для мониторинга вакансий (шаг 5 флоу).
# Требует TELEGRAM_BOT_TOKEN (и, кроме setup, TELEGRAM_CHAT_ID): из окружения или из .env в корне.
#
# Использование:
#   tools/telegram.sh setup                     — первичная настройка: ждёт сообщение пользователя
#                                                 боту, сам определяет chat_id, дописывает его в .env
#                                                 и шлёт подтверждение в чат
#   tools/telegram.sh send "текст"              — отправить сообщение
#   tools/telegram.sh send "текст" '<json>'     — то же с inline-клавиатурой (reply_markup как JSON)
#   tools/telegram.sh updates [offset]          — получить обновления: нажатия кнопок и ответы
#   tools/telegram.sh ack <callback_id> [текст] — подтвердить нажатие кнопки
set -euo pipefail

cmd="${1:-help}"
if [[ "$cmd" != "setup" && "$cmd" != "send" && "$cmd" != "updates" && "$cmd" != "ack" ]]; then
  grep '^#' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 1
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/.env"
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" && -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi
: "${TELEGRAM_BOT_TOKEN:?TELEGRAM_BOT_TOKEN не задан. Создайте бота у @BotFather (/newbot) и положите строку TELEGRAM_BOT_TOKEN=<токен> в .env в корне репозитория}"
API="https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}"

case "$cmd" in
  setup)
    echo "Жду сообщение боту (нажмите Start или напишите ему что-нибудь в Telegram)…" >&2
    chat_id=""
    chat_name=""
    for _ in 1 2 3; do
      resp="$(curl -sS "$API/getUpdates" --data-urlencode "timeout=50")" || resp=""
      read -r chat_id chat_name < <(printf '%s' "$resp" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
msgs = [u["message"] for u in d.get("result", []) if isinstance(u.get("message"), dict)]
if msgs:
    m = msgs[-1]
    print(m["chat"]["id"], m["chat"].get("first_name") or m["chat"].get("username") or "")
else:
    print("", "")
') || true
      [[ -n "$chat_id" ]] && break
    done
    if [[ -z "$chat_id" ]]; then
      echo "Сообщений нет. Откройте своего бота в Telegram, нажмите Start и запустите setup ещё раз." >&2
      exit 1
    fi
    CHAT_ID_VALUE="$chat_id" ENV_FILE="$ENV_FILE" python3 - <<'PY'
import os
path = os.environ["ENV_FILE"]
value = os.environ["CHAT_ID_VALUE"]
lines = []
if os.path.exists(path):
    with open(path) as f:
        lines = [l for l in f.read().splitlines() if not l.startswith("TELEGRAM_CHAT_ID=")]
lines.append(f"TELEGRAM_CHAT_ID={value}")
with open(path, "w") as f:
    f.write("\n".join(lines) + "\n")
PY
    curl -sS -X POST "$API/sendMessage" \
      --data-urlencode "chat_id=$chat_id" \
      --data-urlencode "text=✅ Канал настроен. Сюда будут приходить дайджесты вакансий." >/dev/null
    echo "Готово: chat_id=$chat_id (${chat_name:-имя неизвестно}) записан в .env, подтверждение отправлено в чат."
    ;;
  send)
    : "${TELEGRAM_CHAT_ID:?TELEGRAM_CHAT_ID не задан — выполните tools/telegram.sh setup}"
    text="${2:?send требует текст сообщения}"
    args=(--data-urlencode "chat_id=$TELEGRAM_CHAT_ID" --data-urlencode "text=$text")
    if [[ -n "${3:-}" ]]; then
      args+=(--data-urlencode "reply_markup=$3")
    fi
    curl -sS -X POST "$API/sendMessage" "${args[@]}"
    echo
    ;;
  updates)
    args=(--data-urlencode "timeout=0")
    if [[ -n "${2:-}" ]]; then
      args+=(--data-urlencode "offset=$2")
    fi
    curl -sS "$API/getUpdates" "${args[@]}"
    echo
    ;;
  ack)
    args=(--data-urlencode "callback_query_id=${2:?ack требует callback_query_id}")
    if [[ -n "${3:-}" ]]; then
      args+=(--data-urlencode "text=$3")
    fi
    curl -sS -X POST "$API/answerCallbackQuery" "${args[@]}"
    echo
    ;;
esac
