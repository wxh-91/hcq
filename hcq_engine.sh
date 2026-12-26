#!/usr/bin/env bash
# 图引擎本地服务组（阶段 B/C）：工具宿主 8090 + 引擎 8091
#   ./hcq_engine.sh start | stop | status | logs
#   ./hcq_engine.sh plugins-list | plugins-reload [name] | plugins-approve [name|all] | plugins-trust
#
# 注意：WSL 会在启动它的终端会话结束时回收后台进程（nohup/setsid 也拦不住）。
# 所以请在你自己常驻的终端里执行 start；终端关掉，服务就跟着退出。
set -u
cd /home/wxh/robot || exit 1
if [ "$(id -u)" -eq 0 ] && [ "${1:-status}" != "status" ] && [ "${1:-status}" != "logs" ]; then
  echo "[hcq_engine] 错误：当前是 root。请改用 wxh 运行（不要用 root 启动）。" >&2
  exit 1
fi
RUN=workspace/engine
mkdir -p "$RUN"
TOOL_PID="$RUN/toolhost.pid"
ENG_PID="$RUN/service.pid"
TOOL_LOG="$RUN/toolhost.log"
ENG_LOG="$RUN/service.log"
PY314=.venv314/bin/python

start_one() {  # $1=name $2=pidfile $3=log $4...=cmd
  local name="$1" pidfile="$2" log="$3"
  shift 3
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    echo "$name already running (pid $(cat "$pidfile"))"
    return 0
  fi
  : > "$log"
  nohup "$@" >>"$log" 2>&1 &
  echo $! >"$pidfile"
  sleep 1
  if kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    echo "$name started (pid $(cat "$pidfile"))"
  else
    echo "$name failed, see $log"
    tail -5 "$log"
  fi
}

stop_one() {
  local name="$1" pidfile="$2"
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    kill "$(cat "$pidfile")" && echo "$name stopped"
  else
    echo "$name not running"
  fi
  rm -f "$pidfile"
}

case "${1:-status}" in
  start)
    start_one toolhost "$TOOL_PID" "$TOOL_LOG" venv310/bin/python hcq_toolhost.py --port 8090
    start_one engine   "$ENG_PID"  "$ENG_LOG"  "$PY314" -m hcq_engine.service --port 8091
    ;;
  stop)
    stop_one engine "$ENG_PID"
    stop_one toolhost "$TOOL_PID"
    ;;
  status)
    for pair in "toolhost:$TOOL_PID" "engine:$ENG_PID"; do
      name="${pair%%:*}"; pidfile="${pair#*:}"
      if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
        echo "$name UP (pid $(cat "$pidfile"))"
      else
        echo "$name DOWN"
      fi
    done
    curl -s --max-time 2 http://127.0.0.1:8090/health || true
    echo
    curl -s --max-time 2 http://127.0.0.1:8091/health || true
    echo
    ;;
  logs)
    tail -20 "$TOOL_LOG" 2>/dev/null
    echo ---
    tail -20 "$ENG_LOG" 2>/dev/null
    ;;
  plugins-list|plugins)
    curl -s --max-time 10 http://127.0.0.1:8091/plugins | python3 -m json.tool 2>/dev/null || echo "引擎未启动"
    ;;
  plugins-reload)
    curl -s --max-time 30 -X POST http://127.0.0.1:8091/plugins/reload \
      -H 'Content-Type: application/json' -d "{\"name\":\"${2:-}\"}" \
      | python3 -m json.tool 2>/dev/null || echo "引擎未启动"
    ;;
  plugins-approve)
    "$PY314" -m hcq_plugins.trust approve "${2:-all}"
    ;;
  plugins-trust)
    "$PY314" -m hcq_plugins.trust list
    ;;
  *)
    echo "usage: $0 start|stop|status|logs|plugins-list|plugins-reload [name]|plugins-approve [name|all]|plugins-trust"
    ;;
esac
