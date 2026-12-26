#!/usr/bin/env bash
# QQ Bridge 启停（wxh 用户；独立于 dz.py 的 OneBot11 -> 18082 桥接进程）
# 用法：./qq_bridge.sh {start|stop|restart|status|logs [N]}
set -u

ROOT="${HCQ_ROOT:-/home/wxh/robot}"
RUN_DIR="$ROOT/workspace/qq_bridge"
LOG_FILE="$RUN_DIR/bridge.log"
PID_FILE="$RUN_DIR/bridge.pid"
PGID_FILE="$RUN_DIR/bridge.pgid"
PY="$ROOT/venv310/bin/python"
APP="$ROOT/qq_bridge.py"

say() { printf '[qq_bridge %s] %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { say "错误：$*" >&2; exit 1; }

[ "$(id -un)" = "wxh" ] || die "只能以 wxh 用户运行（当前 $(id -un)）"
[ -x "$PY" ] || die "找不到 Python：$PY"
[ -f "$APP" ] || die "找不到桥接程序：$APP"

is_running() {
  [ -f "$PID_FILE" ] || return 1
  local pid; pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
}

bridge_pids() { pgrep -u wxh -f "$PY $APP" 2>/dev/null || true; }

rotate_log() {
  mkdir -p "$RUN_DIR"; chmod 700 "$RUN_DIR" 2>/dev/null || true
  if [ -f "$LOG_FILE" ] && [ "$(stat -c %s "$LOG_FILE" 2>/dev/null || echo 0)" -gt 5242880 ]; then
    mv -f "$LOG_FILE" "$LOG_FILE.1"
  fi
}

do_stop() {
  local pid="" pgid=""
  [ -f "$PID_FILE" ] && pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [ -f "$PGID_FILE" ] && pgid="$(cat "$PGID_FILE" 2>/dev/null || true)"
  if [ -n "$pgid" ] && kill -0 "-$pgid" 2>/dev/null; then
    kill -TERM -- "-$pgid" 2>/dev/null || true
  elif [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
  fi
  local i
  for i in $(seq 1 8); do
    [ -z "$(bridge_pids)" ] && break
    sleep 1
  done
  if [ -n "$(bridge_pids)" ]; then
    pkill -TERM -u wxh -f "$PY $APP" 2>/dev/null || true
    sleep 2
  fi
  if [ -n "$(bridge_pids)" ]; then
    pkill -KILL -u wxh -f "$PY $APP" 2>/dev/null || true
    sleep 1
  fi
  rm -f "$PID_FILE" "$PGID_FILE"
  say "已停止"
}

do_start() {
  if is_running; then say "已在运行（pid $(cat "$PID_FILE")）"; return 0; fi
  local stale; stale="$(bridge_pids)"
  if [ -n "$stale" ]; then say "清理上次残留进程：$stale"; do_stop >/dev/null 2>&1 || true; fi
  rotate_log; : > "$LOG_FILE"
  cd "$ROOT" || die "无法进入 $ROOT"
  setsid "$PY" "$APP" >> "$LOG_FILE" 2>&1 < /dev/null &
  local pid=$!
  echo "$pid" > "$PID_FILE"; echo "$pid" > "$PGID_FILE"
  sleep 2
  if ! kill -0 "$pid" 2>/dev/null; then
    say "启动失败，日志："; tail -n 30 "$LOG_FILE" 2>/dev/null || true
    rm -f "$PID_FILE" "$PGID_FILE"; return 1
  fi
  say "已启动（pid $pid，日志 $LOG_FILE）"
}

case "${1:-status}" in
  start) do_start ;;
  stop) do_stop ;;
  restart) do_stop; do_start ;;
  status)
    if is_running; then say "运行中（pid $(cat "$PID_FILE")）"; else say "未运行"; fi
    pgrep -af "$PY $APP" 2>/dev/null || true
    ;;
  logs) tail -n "${2:-80}" "$LOG_FILE" 2>/dev/null || die "暂无日志" ;;
  *) echo "用法：$0 {start|stop|restart|status|logs [N]}"; exit 2 ;;
esac