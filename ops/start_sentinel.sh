#!/bin/sh
# HCQ Sentinel PC 收件箱启动器
# 单独前台运行：sh ops/start_sentinel.sh
# 默认 0.0.0.0:8098；用 HCQ_SENTINEL_PORT / HCQ_SENTINEL_TOKEN / HCQ_SENTINEL_WATCHLIST 覆盖
ROOT=/root/robot
PY=/root/robot/venv310/bin/python
PORT=${HCQ_SENTINEL_PORT:-8098}

cd "$ROOT" || exit 1
mkdir -p logs

if ss -ltn 2>/dev/null | grep -q ":$PORT "; then
  echo "sentinel already listening on :$PORT"
  exit 0
fi

export HCQ_SENTINEL_HOST=${HCQ_SENTINEL_HOST:-0.0.0.0}
export HCQ_SENTINEL_PORT=$PORT
nohup "$PY" -m plugins.core_utils.sentinel.server >> logs/sentinel.log 2>&1 &
echo "sentinel started on :$PORT (log: logs/sentinel.log)"
