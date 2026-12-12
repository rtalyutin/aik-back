#!/usr/bin/env bash
# Run from the repository root or any other directory. Never source .env.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -f ../aik-front/package-lock.json ]]; then
    echo "Рядом с aik-back нужен каталог aik-front." >&2
    exit 1
fi
if [[ ! -f .env ]]; then
    python3 scripts/init_env.py
fi
docker compose config --quiet
docker compose build cloud web
docker compose up --no-build -d --wait --wait-timeout 150
docker compose ps
echo "Адрес веб-приложения"
docker compose port web 8080
echo "При первом запуске создайте заведение и управляющего командой bootstrap из README.md."
