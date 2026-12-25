#!/usr/bin/env bash
set -euo pipefail

# 报社局域网多人协同模式一键启动脚本（V6.0）
# 用法：
#   PAODAN_HOST=0.0.0.0 PAODAN_PORT=8765 ./deploy/team_server/start_team_server.sh

export PAODAN_TEAM_MODE=1
export PAODAN_HOST="${PAODAN_HOST:-0.0.0.0}"
export PAODAN_PORT="${PAODAN_PORT:-8765}"
export PAODAN_DB_PATH="${PAODAN_DB_PATH:-./data/paodan_team.db}"

mkdir -p "$(dirname "$PAODAN_DB_PATH")"

echo "[Paodan Team Server] 启动局域网协同模式..."
echo "  监听地址: http://${PAODAN_HOST}:${PAODAN_PORT}"
echo "  共享数据库: ${PAODAN_DB_PATH}"
echo "  提示：请仅在报社内网 / VPN 环境中开放该端口，切勿直接暴露到公网。"

exec python3 -m app.dashboard.server --host "${PAODAN_HOST}" --port "${PAODAN_PORT}" --db "${PAODAN_DB_PATH}"
