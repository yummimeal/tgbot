#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
umask 077
docker compose version >/dev/null || { echo 'Требуется Docker Engine с плагином Compose v2.' >&2; exit 1; }
if [[ ! -f .env ]]; then
    read -r -s -p 'Вставьте токен от BotFather и нажмите Enter (ввод скрыт): ' token
    printf '\n'
    if [[ ! "$token" =~ ^[0-9]+:[a-zA-Z0-9_-]+$ ]]; then
        echo 'Формат токена не распознан. Запустите установку ещё раз.' >&2
        exit 1
    fi
    # A Telegram command is kept in a comment for the operator. Compose ignores comments.
    claim=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
    digest=$(printf %s "$claim" | sha256sum | cut -d' ' -f1)
    cfg=$(mktemp .bot-config.XXXXXXXX)
    trap 'rm -f -- "$cfg"' EXIT
    printf '# /claim %s\nBOT_TOKEN=%s\nCLAIM_HASH=%s\nBOT_TIMEZONE=Europe/Moscow\n' "$claim" "$token" "$digest" > "$cfg"
    ln -- "$cfg" .env || { echo 'Настройки уже созданы другим процессом. Повторите запуск.' >&2; exit 1; }
    rm -f -- "$cfg"
    trap - EXIT
    unset token claim digest
fi
docker compose config -q
docker compose up -d --build
echo 'Состояние контейнера:'
docker compose ps
echo 'Для первого подключения передайте руководителю команду ниже. Он вводит её в личном чате с ботом:'
sed -n 's/^# \(\/claim .*\)$/\1/p' .env
echo 'Проверить запуск: docker compose logs --tail=30 bot'
