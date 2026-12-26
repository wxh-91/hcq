#!/usr/bin/env bash
# NapCat 启动器（只用 wxh 运行；默认直接启动并在当前终端显示二维码）
# 用法：./napcat.sh [start] | stop | restart | status | logs [N] | webui-url
set -u

ROOT="${HCQ_ROOT:-/home/wxh/robot}"
NAPCAT_HOME="${NAPCAT_HOME:-$HOME/Napcat}"
QQ_DIR="$NAPCAT_HOME/opt/QQ"
QQ_BIN="$QQ_DIR/qq"
NAP_CONFIG_DIR="$QQ_DIR/resources/app/app_launcher/napcat/config"
RUN_DIR="$ROOT/workspace/napcat"
LOG_FILE="$RUN_DIR/napcat.log"
PID_FILE="$RUN_DIR/napcat.pid"
PGID_FILE="$RUN_DIR/napcat.pgid"
URL_FILE="$RUN_DIR/webui_url.txt"
XVFB_SCREEN="-screen 0 1280x800x24"
TAIL_PID=""
CLEANING=0

say() { printf '[napcat %s] %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { say "错误：$*" >&2; exit 1; }

if [ "$(id -un)" != "wxh" ]; then
  die "只能以 wxh 用户运行（当前 $(id -un)）；不要用 root 或 sudo 启动本脚本"
fi

command -v xvfb-run >/dev/null 2>&1 || die "缺少 xvfb-run"
[ -x "$QQ_BIN" ] || die "找不到 QQ 可执行文件：$QQ_BIN"
[ -f "$QQ_DIR/resources/app/app_launcher/napcat/napcat.mjs" ] || die "找不到 NapCat 注入文件"

is_running() {
  [ -f "$PID_FILE" ] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  return 0
}

qq_pids() {
  pgrep -u wxh -f "$QQ_DIR/" 2>/dev/null || true
}

qq_bin_pids() {
  # 只列真正的 QQ(Electron) 进程：可执行文件是 $QQ_BIN，
  # 排除 xvfb-run 这类命令行里也带 QQ 路径的 shell 包装进程
  local p exe target
  target="$(readlink -f "$QQ_BIN" 2>/dev/null || echo "$QQ_BIN")"
  for p in $(pgrep -u wxh -f "$QQ_DIR/" 2>/dev/null || true); do
    exe="$(readlink -f "/proc/$p/exe" 2>/dev/null || true)"
    [ "$exe" = "$target" ] && echo "$p"
  done
}

qq_main_pids() {
  # QQ 主进程（browser 进程）：命令行里不带 --type= 的那个；
  # 子进程必须留给主进程自己回收，杀子进程会导致主进程 FATAL。
  local p cmd
  for p in $(qq_bin_pids); do
    cmd="$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null || true)"
    case "$cmd" in
      *--type=*) ;;
      *) echo "$p" ;;
    esac
  done
}

rotate_log() {
  mkdir -p "$RUN_DIR"
  chmod 700 "$RUN_DIR" 2>/dev/null || true
  if [ -f "$LOG_FILE" ]; then
    local size
    size="$(stat -c %s "$LOG_FILE" 2>/dev/null || echo 0)"
    if [ "${size:-0}" -gt 5242880 ]; then
      mv -f "$LOG_FILE" "$LOG_FILE.1"
    fi
  fi
}

write_webui_url() {
  [ -f "$NAP_CONFIG_DIR/webui.json" ] || return 0
  python3 - "$NAP_CONFIG_DIR/webui.json" "$URL_FILE" <<'PY'
import json, os, sys, urllib.parse
src, dst = sys.argv[1], sys.argv[2]
d = json.load(open(src, encoding='utf-8'))
host = d.get('host') or '127.0.0.1'
if host in ('::', '0.0.0.0', ''):
    host = '127.0.0.1'
port = d.get('port') or 6099
token = d.get('token') or ''
q = ('?token=' + urllib.parse.quote(str(token))) if token else ''
with open(dst, 'w', encoding='utf-8') as f:
    f.write(f'http://{host}:{port}/webui{q}\n')
os.chmod(dst, 0o600)
PY
}

port_open() {
  ss -ltn 2>/dev/null | grep -qE "[:.]$1[[:space:]]"
}

cleanup_group() {
  [ "$CLEANING" = "1" ] && return 0
  CLEANING=1
  trap - INT TERM HUP EXIT
  if [ -n "${TAIL_PID:-}" ]; then
    kill "$TAIL_PID" 2>/dev/null || true
    wait "$TAIL_PID" 2>/dev/null || true
    TAIL_PID=""
  fi

  local pgid="" pids i
  [ -f "$PGID_FILE" ] && pgid="$(cat "$PGID_FILE" 2>/dev/null || true)"

  # 先只给 QQ 主进程发 SIGTERM，等它在 Xvfb 还活着时走正常退出。
  # 不能一上来就 kill 整个进程组：Xvfb 同时死掉会触发 Electron 的
  # SessionLoss 看门狗，10 秒后 LOG(FATAL) "Failed to shutdown." 并写出约 2.5GB core dump。
  pids="$(qq_main_pids | tr '\n' ' ')"
  if [ -n "$pids" ]; then
    kill -TERM $pids 2>/dev/null || true
    for i in $(seq 1 15); do
      [ -z "$(qq_bin_pids)" ] && break
      sleep 1
    done
  fi

  # QQ 退出后再回收 xvfb-run / Xvfb 所在的整个进程组
  if [ -n "$pgid" ] && kill -0 "-$pgid" 2>/dev/null; then
    kill -TERM -- "-$pgid" 2>/dev/null || true
  elif [ -f "$PID_FILE" ]; then
    kill -TERM "$(cat "$PID_FILE" 2>/dev/null || true)" 2>/dev/null || true
  fi

  for i in $(seq 1 10); do
    [ -z "$(qq_pids)" ] && break
    sleep 1
  done
  if [ -n "$(qq_pids)" ]; then
    pkill -TERM -u wxh -f "$QQ_DIR/" 2>/dev/null || true
    sleep 2
  fi
  if [ -n "$(qq_pids)" ]; then
    pkill -KILL -u wxh -f "$QQ_DIR/" 2>/dev/null || true
    sleep 1
  fi
  rm -f "$PID_FILE" "$PGID_FILE"
  if [ -n "$(qq_pids)" ]; then
    say "清理后仍有残留进程：$(qq_pids | tr '\n' ' ')"
    return 1
  fi
  return 0
}

on_signal() {
  echo
  say "收到停止信号，正在回收 NapCat / QQ / Xvfb ..."
  cleanup_group || true
  say "已停止，无残留 QQ 进程"
  exit 0
}

status_brief() {
  local pids
  pids="$(qq_pids)"
  if [ -n "$pids" ]; then
    echo "QQ/NapCat 进程："
    ps -o pid,ppid,pgid,stat,etime,cmd -p $(echo "$pids" | tr '\n' ',' | sed 's/,$//') 2>/dev/null | head -20
  else
    echo "QQ/NapCat 进程：无"
  fi
  echo "监听端口："
  ss -ltn 2>/dev/null | grep -E ':(3000|6099)[[:space:]]' || echo "  3000/6099 未监听"
}

launch_detached() {
  rotate_log
  : > "$LOG_FILE"
  cd "$QQ_DIR" || die "无法进入 $QQ_DIR"
  # setsid：独立进程组；方便脚本统一回收，终端 Ctrl+C 不会直接打断 QQ 写坏数据
  setsid xvfb-run -a -s "$XVFB_SCREEN" "$QQ_BIN" --no-sandbox >> "$LOG_FILE" 2>&1 < /dev/null &
  local pid=$!
  echo "$pid" > "$PID_FILE"
  echo "$pid" > "$PGID_FILE"
  return 0
}

do_run() {
  if is_running; then
    say "NapCat 已在运行（pid $(cat "$PID_FILE")），不重复启动"
    status_brief
    say "需要重启请先 Ctrl+C/执行 ./napcat.sh stop；查看实时日志用 ./napcat.sh logs 200"
    return 0
  fi
  local stale
  stale="$(qq_pids)"
  if [ -n "$stale" ]; then
    say "发现上次残留 QQ 进程，先清理：$stale"
    cleanup_group || true
    CLEANING=0
  fi

  say "以 $(id -un) 启动 NapCat；保持本终端打开即可看到二维码"
  say "按 Ctrl+C 会先回收 QQ/Xvfb 再退出，不会留下孤儿进程"
  launch_detached
  local pid
  pid="$(cat "$PID_FILE")"
  trap on_signal INT TERM HUP EXIT

  # 前台跟随日志：二维码由 NapCat 直接打印到本终端
  tail -n +1 --pid="$pid" -f "$LOG_FILE" &
  TAIL_PID=$!
  wait "$TAIL_PID" 2>/dev/null || true
  TAIL_PID=""

  if kill -0 "$pid" 2>/dev/null; then
    say "NapCat 仍在后台运行（pid $pid）；日志跟随结束，按 Ctrl+C 停止"
    wait "$pid" 2>/dev/null || true
  fi
  say "NapCat 进程已退出，开始清理残留..."
  cleanup_group || true
  say "已退出"
}

do_stop() {
  if is_running || [ -n "$(qq_pids)" ]; then
    say "停止 NapCat ..."
  fi
  cleanup_group || true
  say "NapCat 已停止"
}

case "${1:-start}" in
  start|run) do_run ;;
  stop) do_stop ;;
  restart)
    do_stop
    CLEANING=0
    do_run
    ;;
  status)
    if is_running; then say "运行中（pid $(cat "$PID_FILE")）"; else say "未运行"; fi
    status_brief
    ;;
  logs)
    tail -n "${2:-80}" "$LOG_FILE" 2>/dev/null || die "暂无日志：$LOG_FILE"
    ;;
  webui-url)
    write_webui_url
    cat "$URL_FILE" 2>/dev/null || die "暂无 WebUI 地址"
    ;;
  *)
    echo "用法：$0 [start|stop|restart|status|logs N|webui-url]"
    echo "  直接运行 $0 即启动并在当前终端显示二维码"
    exit 2
    ;;
esac