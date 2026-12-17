#!/usr/bin/env bash
# 一条命令起两个进程：后端 API（8000）+ 网页前端（3000）。
# 用法：./scripts/dev.sh        Ctrl+C 会同时停掉两个进程。
set -euo pipefail
cd "$(dirname "$0")/.."

PY=".venv/bin/python"
[ -x "$PY" ] || { echo "找不到 .venv，先在仓库根目录按 README 建虚拟环境"; exit 1; }

echo "→ 后端 http://localhost:8000（文档 /docs）"
"$PY" -m uvicorn travel_agent.api.app:app --host 127.0.0.1 --port 8000 --reload &
BACK=$!
trap 'kill $BACK 2>/dev/null || true' EXIT INT TERM

cd frontend
[ -d node_modules ] || npm ci
echo "→ 前端 http://localhost:3000"
npm run dev -- --hostname 127.0.0.1
