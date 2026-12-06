#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    echo "请先在项目目录运行 uv sync --frozen --python 3.11"
    exit 1
fi
exec .venv/bin/python -m app.services.ugc.launcher
