#!/usr/bin/env bash
# HCQ 唯一启动器（single entrypoint）
#
# 全部启停都从这里走，不要再记 hcq_start.sh / hcq_dev.sh / hcq_engine.sh。
#
#   ./hcq.sh                 启动：引擎服务组(8090/8091) + 四端口(18082/8083/8085/8086)
#   ./hcq.sh start           同上
#   ./hcq.sh stop            回收：四端口托管进程 + 引擎服务组
#   ./hcq.sh restart         先回收，再启动
#   ./hcq.sh status          只体检，不启动
#   ./hcq.sh logs            打印最近日志（不驻留）
#   ./hcq.sh engine <子命令>  透传引擎插件命令，例如 plugins-list / plugins-reload clock
#
# 实时日志是固定行为，没有“关闭实时日志”的开关（不提供 --no-live）。
# Ctrl+C 会先回收四端口，再回收引擎。
set -u

ROOT="${HCQ_ROOT:-/home/wxh/robot}"
RUN="$ROOT/workspace/engine"
TAIL_PID=""

cd "$ROOT" || { echo "[hcq] 项目根目录不存在：$ROOT" >&2; exit 1; }

# 本机单用户部署统一使用 wxh 运行；root 启动会与 wxh 服务抢端口并把日志/缓存写成 root 所有。
if [ "$(id -u)" -eq 0 ]; then
  case "${1:-start}" in
    status|logs|-h|--help|help) ;;
    *)
      echo "[hcq] 错误：当前是 root。请改用 wxh 运行（sudo -u wxh ./hcq.sh ${1:-start}），不要用 root 启动。" >&2
      exit 1
      ;;
  esac
fi

say() { printf '[hcq %s] %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { say "错误：$*" >&2; exit 1; }

stop_tail() {
  if [ -n "${TAIL_PID:-}" ]; then
    kill "$TAIL_PID" 2>/dev/null || true
    wait "$TAIL_PID" 2>/dev/null || true
    TAIL_PID=""
  fi
}

tail_engine_logs() {
  local files=() f
  for f in "$RUN/toolhost.log" "$RUN/service.log"; do
    [ -f "$f" ] && files+=("$f")
  done
  if [ "${#files[@]}" -eq 0 ]; then
    say "引擎日志尚未生成，启动后自动出现"
    return 0
  fi
  (
    stdbuf -oL tail -n 10 -F "${files[@]}" 2>/dev/null \
      | sed -u -e 's/^\[engine\] //' -e 's/^/[engine] /'
  ) &
  TAIL_PID=$!
  say "引擎实时日志已接入：toolhost / service"
}

do_start() {
  local rc engine_was_up=0
  if ./hcq_engine.sh status 2>/dev/null | grep -q '^toolhost UP' \
     && ./hcq_engine.sh status 2>/dev/null | grep -q '^engine UP'; then
    engine_was_up=1
  fi
  ENGINE_WAS_UP="$engine_was_up"
  say "启动引擎服务组（8090 工具宿主 / 8091 图引擎）"
  if ! ./hcq_engine.sh start; then
    die "引擎启动失败，已中止；先看 workspace/engine/*.log"
  fi

  tail_engine_logs
  trap 'stop_tail; say "收到退出信号，回收引擎服务组..."; if [ "${ENGINE_WAS_UP:-0}" -eq 0 ]; then ./hcq_engine.sh stop >/dev/null 2>&1 || true; fi; exit 130' INT TERM
  trap 'stop_tail' EXIT

  say "引擎已起，拉起主后端（实时日志常开）"
  ./hcq_dev.sh --no-forward "$@"
  rc=$?

  stop_tail
  if [ "$rc" -eq 0 ]; then
    say "四端口已在运行且未接管；引擎保持运行，本次启动器退出"
    exit 0
  fi
  if [ "${ENGINE_WAS_UP:-0}" -eq 0 ]; then
    say "主后端已退出，回收本次启动的引擎服务组..."
    ./hcq_engine.sh stop >/dev/null 2>&1 || true
  else
    say "主后端已退出；引擎此前已在运行，保持不动"
  fi
  exit "$rc"
}

do_stop() {
  say "回收四端口托管进程"
  ./hcq_dev.sh --stop || true
  say "回收引擎服务组"
  ./hcq_engine.sh stop || true
  say "回收完成"
}

do_status() {
  ./hcq_dev.sh --status || true
  echo
  ./hcq_engine.sh status || true
}

cmd="${1:-start}"
[ "$#" -gt 0 ] && shift

case "$cmd" in
  start)
    for a in "$@"; do
      if [ "$a" = "--no-live" ]; then
        die "实时日志是固定行为，不支持 --no-live"
      fi
    done
    do_start "$@"
    ;;
  stop)
    do_stop
    ;;
  restart)
    do_stop
    sleep 1
    do_start
    ;;
  status)
    do_status
    ;;
  logs)
    echo "===== hcq_dev.log (last 40)"
    tail -n 40 "$ROOT/hcq_dev.log" 2>/dev/null || true
    echo "===== engine/service.log (last 40)"
    tail -n 40 "$RUN/service.log" 2>/dev/null || true
    echo "===== engine/toolhost.log (last 20)"
    tail -n 20 "$RUN/toolhost.log" 2>/dev/null || true
    ;;
  engine)
    exec ./hcq_engine.sh "$@"
    ;;
  -h|--help|help)
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *)
    die "未知子命令：$cmd（用 ./hcq.sh --help）"
    ;;
esac
