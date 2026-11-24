#!/usr/bin/env bash
# Тонкая обёртка над Telegram Bot API — канал уведомлений для мониторинга вакансий (шаг 5 флоу).
# Требует TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID: из окружения или из .env в корне репозитория.
#
# Использование:
#   tools/telegram.sh send "текст"              — отправить сообщение
#   tools/telegram.sh send "текст" '<json>'     — то же с inline-клавиатурой (reply_markup как JSON)
#   tools/telegram.sh updates [offset]          — получить обновления: нажатия кнопок и ответы
#   tools/telegram.sh ack <callback_id> [текст] — подтвердить нажатие кнопки
set -euo pipefail

cmd="${1:-help}"
if [[ "$cmd" != "send" && "$cmd" != "updates" && "$cmd" != "ack" ]]; then
  grep '^#' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 1
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" && -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi
: "${TELEGRAM_BOT_TOKEN:?TELEGRAM_BOT_TOKEN не задан (окружение или .env в корне)}"
API="https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}"

case "$cmd" in
  send)
    : "${TELEGRAM_CHAT_ID:?TELEGRAM_CHAT_ID не задан (окружение или .env в корне)}"
    text="${2:?send требует текст сообщения}"
    args=(--data-urlencode "chat_id=$TELEGRAM_CHAT_ID" --data-urlencode "text=$text")
    if [[ -n "${3:-}" ]]; then
      args+=(--data-urlencode "reply_markup=$3")
    fi
    curl -sS -X POST "$API/sendMessage" "${args[@]}"
    ;;
  updates)
    args=(--data-urlencode "timeout=0")
    if [[ -n "${2:-}" ]]; then
      args+=(--data-urlencode "offset=$2")
    fi
    curl -sS "$API/getUpdates" "${args[@]}"
    ;;
  ack)
    args=(--data-urlencode "callback_query_id=${2:?ack требует callback_query_id}")
    if [[ -n "${3:-}" ]]; then
      args+=(--data-urlencode "text=$3")
    fi
    curl -sS -X POST "$API/answerCallbackQuery" "${args[@]}"
    ;;
esac
echo
