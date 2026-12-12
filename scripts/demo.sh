#!/usr/bin/env bash
# Serve the built UI and synthetic venue from the same loopback origin.
set -euo pipefail
cd "$(dirname "$0")/.."
web="${BIS_FRONT_DIR:-../aik-front}"
for program in npm node uv ffmpeg ffprobe; do
    if ! command -v "$program" >/dev/null; then
        echo "Не установлена команда $program. См. README.md." >&2
        exit 1
    fi
done
if [[ ! -f "$web/package-lock.json" ]]; then
    echo "Укажите путь к aik-front в BIS_FRONT_DIR." >&2
    exit 1
fi
web="$(cd "$web" && pwd)"
(
    cd "$web"
    if [[ ! -x node_modules/.bin/vite || ! -x node_modules/.bin/tsc ]]; then
        npm ci
    fi
    npm run build
)
export BIS_STATIC="$web/dist"
port="${BIS_DEMO_PORT:-8100}"
echo "После запуска откройте http://127.0.0.1:$port/host"
exec uv run --frozen python -m bis demo --port "$port"
