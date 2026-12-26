#!/usr/bin/env bash
# HCQ-Core WSL 开发启动器（单用户 8083）
#
# 职责：
#   - 只覆盖 WSL 侧四端口：8083 网关、18082 后端、8085 KULA、8086 健康聚合。
#   - 启动时接管已在监听的本项目服务（默认）；Ctrl+C / --stop 回收全部托管进程及其子进程。
#   - 前台实时打印 dz.log / uvicorn.log / kula.log / health.log；默认过滤 5 秒轮询噪音。
#   - 不启动 3080 前端、不启动 Windows 通知器/局域网广播；那些属于 start_all.ps1。
#
# 用法：
#   ./hcq_dev.sh                 启动（接管已在运行项）并前台驻留 + 实时日志
#   ./hcq_dev.sh --status        只体检（端口 / PID / 内存 / 归属），不启动
#   ./hcq_dev.sh --stop          回收记录 + 端口上匹配本项目的全部进程
#   ./hcq_dev.sh --no-takeover   复用已在运行的服务但不接管（旧行为）
#   ./hcq_dev.sh --verbose-logs  实时日志不过滤轮询噪音
#   ./hcq_dev.sh --no-forward    跳过 Windows 8083 portproxy 刷新
#   ./hcq_dev.sh --no-monitor    不启动 8085/8086
#   ./hcq_dev.sh --models        探测 models.json 中每个模型的可用性
#   ./hcq_dev.sh --help

set -euo pipefail

ROOT="${HCQ_ROOT:-/home/wxh/robot}"
OPS="$ROOT/ops"
STATE="$ROOT/.hcq_dev"
LOG="$ROOT/hcq_dev.log"
WINDOWS_PS="/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
FORWARD_HELPER='D:\dsh-custom\refresh-lan-forward.ps1'

MODE="start"
DO_FORWARD=1
DO_MONITOR=1
TAKEOVER=1
VERBOSE_LOGS=0
FAILED=0
OWNED_NAMES=()
STREAM_GROUPS=()
LAST_PID=""

usage() {
  sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'
}

die()  { printf '[hcq_dev %s] 错误：%s\n' "$(date '+%H:%M:%S')" "$*" >&2; exit 1; }

for arg in "$@"; do
  case "$arg" in
    --status) MODE="status" ;;
    --stop) MODE="stop" ;;
    --models) MODE="models" ;;
    --no-forward) DO_FORWARD=0 ;;
    --no-monitor) DO_MONITOR=0 ;;
    --no-takeover) TAKEOVER=0 ;;
    --verbose-logs) VERBOSE_LOGS=1 ;;
    --help|-h) usage; exit 0 ;;
    *) die "未知参数：$arg（用 --help 查看用法）" ;;
  esac
done

[ -d "$ROOT" ] || die "项目根目录不存在：$ROOT"
[ -d "$OPS" ] || die "缺少 ops 目录：$OPS"
if [ "$MODE" != "status" ] && [ "$MODE" != "models" ] && [ "$(id -u)" -eq 0 ]; then
  printf '[hcq_dev %s] 错误：当前是 root。请改用 wxh 运行（不要用 root 启动，避免端口冲突及日志/数据库归属 root 所有）。\n' "$(date '+%H:%M:%S')" >&2
  exit 1
fi

say() {
  local msg
  msg=$(printf '[hcq_dev %s] %s' "$(date '+%H:%M:%S')" "$*")
  printf '%s\n' "$msg" >> "$LOG" 2>/dev/null || true
  printf '%s\n' "$msg" || true
}

warn() {
  local msg
  msg=$(printf '[hcq_dev %s] 警告：%s' "$(date '+%H:%M:%S')" "$*")
  printf '%s\n' "$msg" >> "$LOG" 2>/dev/null || true
  printf '%s\n' "$msg" >&2 || true
}

pid_file() { printf '%s/%s.pid' "$STATE" "$1"; }

# ---------------------------------------------------------------- 端口与进程

port_up() {
  # 不用 grep -q：pipefail 下 grep 提前退出会让 ss 收到 SIGPIPE，整条管道误判失败。
  ss -ltn "sport = :$1" 2>/dev/null | grep 'LISTEN' >/dev/null
}

port_pids() {
  ss -ltnp "sport = :$1" 2>/dev/null \
    | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' \
    | sort -u
}

is_alive() {
  local pid="$1" state
  [ -n "$pid" ] || return 1
  [ -d "/proc/$pid" ] || return 1
  state=$(awk '{print $3}' "/proc/$pid/stat" 2>/dev/null || true)
  [ "$state" != "Z" ]
}

proc_matches() {
  local name="$1" pid="$2" cmd
  [ -r "/proc/$pid/cmdline" ] || return 1
  cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline")
  case "$name" in
    gateway) [[ "$cmd" == *uvicorn* && "$cmd" == *gateway:app* ]] ;;
    backend) [[ "$cmd" == *dz.py* ]] ;;
    monitor) [[ "$cmd" == *start_monitor.sh* || "$cmd" == *kula* || "$cmd" == *server.py* ]] ;;
    *) return 1 ;;
  esac
}

service_ports() {
  case "$1" in
    gateway) echo 8083 ;;
    backend) echo 18082 ;;
    monitor) echo "8085 8086" ;;
  esac
}

service_script() {
  case "$1" in
    gateway) echo "$OPS/start_gateway.sh" ;;
    backend) echo "$OPS/start_backend.sh" ;;
    monitor) echo "$OPS/start_monitor.sh" ;;
  esac
}

recorded_pids() {
  local name="$1" pf pid port
  pf=$(pid_file "$name")
  [ -s "$pf" ] || return 0
  while read -r pid port; do
    [ -n "${pid:-}" ] || continue
    if is_alive "$pid" && proc_matches "$name" "$pid"; then
      printf '%s\n' "$pid"
    fi
  done < "$pf" | sort -u
}

service_pids() {
  local name="$1" pid port
  {
    recorded_pids "$name"
    for port in $(service_ports "$name"); do
      for pid in $(port_pids "$port"); do
        if proc_matches "$name" "$pid"; then
          printf '%s\n' "$pid"
        fi
      done
    done
  } | sort -u
}

pid_service_port() {
  local name="$1" pid="$2" port
  for port in $(service_ports "$name"); do
    if port_pids "$port" | grep -x "$pid" >/dev/null; then
      echo "$port"
      return 0
    fi
  done
  echo ""
}

record_pid() {
  local name="$1" pid="$2" port="${3:-}" pf line
  pf=$(pid_file "$name")
  mkdir -p "$STATE"
  line="$pid $port"
  grep -qxF "$line" "$pf" 2>/dev/null || printf '%s\n' "$line" >> "$pf"
}

add_owned() {
  local name="$1" item
  for item in ${OWNED_NAMES[@]+"${OWNED_NAMES[@]}"}; do
    [ "$item" = "$name" ] && return 0
  done
  OWNED_NAMES+=("$name")
}

# 先子后父：进程组之外的子进程也能被回收（接管来的服务没有统一 pgid）。
kill_tree() {
  local pid="$1" sig="$2" child
  for child in $(ps -o pid= --ppid "$pid" 2>/dev/null); do
    kill_tree "$child" "$sig"
  done
  kill -"$sig" "$pid" 2>/dev/null || true
}

wait_ready() {
  local port="$1" pid="$2" timeout="${3:-45}" i=0
  while (( i < timeout * 2 )); do
    if port_up "$port"; then return 0; fi
    if ! is_alive "$pid"; then return 1; fi
    sleep 0.5
    i=$((i + 1))
  done
  return 1
}

tail_logs() {
  local name="$1"
  case "$name" in
    gateway)
      [ -f "/mnt/d/dsh-custom/wsl-gateway/uvicorn.log" ] && tail -n 18 "/mnt/d/dsh-custom/wsl-gateway/uvicorn.log"
      ;;
    backend)
      [ -f "$ROOT/dz.log" ] && tail -n 18 "$ROOT/dz.log"
      ;;
    monitor)
      [ -f "$ROOT/monitor/kula.log" ] && { echo "--- kula.log"; tail -n 12 "$ROOT/monitor/kula.log"; }
      [ -f "$ROOT/monitor/health.log" ] && { echo "--- health.log"; tail -n 12 "$ROOT/monitor/health.log"; }
      ;;
  esac
}

# ---------------------------------------------------------------- 启动 / 接管 / 回收

spawn() {
  local name="$1" script="$2" port="$3"; shift 3
  local pf tmp launcher i
  pf=$(pid_file "$name")
  tmp="$pf.tmp"
  rm -f "$tmp"
  mkdir -p "$STATE"

  setsid bash -c '
    tmp=$1
    shift
    echo $$ > "$tmp"
    exec bash "$@"
  ' _ "$tmp" "$script" "$@" >>"$LOG" 2>&1 &
  launcher=$!

  for ((i = 0; i < 30; i++)); do
    [ -s "$tmp" ] && break
    sleep 0.1
  done

  if [ -s "$tmp" ]; then
    LAST_PID=$(awk 'NR == 1 {print $1}' "$tmp")
  else
    LAST_PID="$launcher"
    warn "未能读取 $name 的实际 PID，退化使用启动器 PID $LAST_PID"
  fi
  rm -f "$tmp"
  record_pid "$name" "$LAST_PID" "$port"
}

adopt_or_reuse() {
  local name="$1" pids pid port
  pids=$(service_pids "$name")
  if [ -z "$pids" ]; then
    warn "$name 端口已被外部进程占用（pid $(port_pids "$(service_ports "$name" | awk '{print $1}')" | tr '\n' ' ')），复用但不接管"
    return 0
  fi
  if [ "$TAKEOVER" -eq 1 ]; then
    for pid in $pids; do
      port=$(pid_service_port "$name" "$pid")
      record_pid "$name" "$pid" "$port"
    done
    add_owned "$name"
    say "接管已运行的 $name（pid $(echo "$pids" | tr '\n' ' ')）；Ctrl+C 将一并回收"
  else
    say "$name 已在运行（pid $(echo "$pids" | tr '\n' ' ')），复用但不接管（--no-takeover）"
  fi
  return 0
}

start_service() {
  local name="$1" script="$2" port="$3" timeout="$4"; shift 4
  local pid

  if port_up "$port"; then
    adopt_or_reuse "$name"
    return 0
  fi

  say "启动 $name（端口 $port）..."
  spawn "$name" "$script" "$port" "$@"
  pid="$LAST_PID"
  add_owned "$name"

  if wait_ready "$port" "$pid" "$timeout"; then
    say "$name 就绪：$port（pid $pid）"
  else
    FAILED=$((FAILED + 1))
    warn "$name 等待 $port 超时（pid $pid），最近日志："
    tail_logs "$name" | sed 's/^/    /' || true
  fi
}

start_monitor_service() {
  local missing=() port pid

  for port in 8085 8086; do
    port_up "$port" || missing+=("$port")
  done

  if [ "${#missing[@]}" -eq 0 ]; then
    adopt_or_reuse monitor
    return 0
  fi

  if [ "${#missing[@]}" -lt 2 ]; then
    adopt_or_reuse monitor
  fi

  say "启动 monitor（缺失端口：${missing[*]}）..."
  spawn monitor "$OPS/start_monitor.sh" 8085
  pid="$LAST_PID"
  add_owned monitor

  for port in "${missing[@]}"; do
    if wait_ready "$port" "$pid" 40; then
      say "monitor 就绪：$port（pid $pid）"
    else
      FAILED=$((FAILED + 1))
      warn "monitor 等待 $port 超时（pid $pid），最近日志："
      tail_logs monitor | sed 's/^/    /' || true
    fi
  done
}

stop_service() {
  local name="$1" pids pid i remaining pf
  pids=$(service_pids "$name")
  pf=$(pid_file "$name")

  if [ -z "$pids" ]; then
    rm -f "$pf"
    return 0
  fi

  say "回收 $name（pid $(echo "$pids" | tr '\n' ' ')）..."
  for pid in $pids; do
    kill_tree "$pid" TERM
  done

  for ((i = 0; i < 15; i++)); do
    remaining=""
    for pid in $pids; do
      is_alive "$pid" && remaining="$remaining $pid"
    done
    [ -z "$remaining" ] && break
    sleep 0.4
  done

  for pid in $remaining; do
    kill_tree "$pid" KILL
  done
  rm -f "$pf"
}

do_stop() {
  local name any=0
  for name in gateway backend monitor; do
    if [ -n "$(service_pids "$name")" ]; then
      any=1
      stop_service "$name"
    fi
  done
  if [ "$any" -eq 0 ]; then
    say "没有发现本项目在跑的 WSL 服务（端口 18082/8083/8085/8086 均无匹配进程）"
  else
    say "全部托管服务已回收"
  fi
}

cleanup() {
  local rc=$? name pg
  trap - EXIT INT TERM

  if [ "${#STREAM_GROUPS[@]}" -gt 0 ]; then
    for pg in "${STREAM_GROUPS[@]}"; do
      kill -TERM -- "-$pg" 2>/dev/null || true
    done
  fi

  if [ "${#OWNED_NAMES[@]}" -gt 0 ]; then
    say "退出，回收本脚本托管的全部服务（含接管项）..."
    for name in "${OWNED_NAMES[@]}"; do
      stop_service "$name"
    done
    OWNED_NAMES=()
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ---------------------------------------------------------------- Windows 端口转发

forward_matches() {
  local ip="$1" show
  show=$(timeout 20 "$WINDOWS_PS" -NoProfile -Command \
    "& 'C:\Windows\System32\netsh.exe' interface portproxy show all" 2>&1 | tr -d '\r' || true)
  printf '%s\n' "$show" | awk -v ip="$ip" '
    $1 == "0.0.0.0" && $2 == "8083" && $3 == ip && $4 == "8083" { found = 1 }
    END { exit(found ? 0 : 1) }
  '
}

refresh_forward() {
  local ip ps_out rc uac_cmd
  if [ ! -x "$WINDOWS_PS" ]; then
    warn "找不到 Windows PowerShell，跳过 8083 portproxy 刷新"
    return 1
  fi

  ip=$(hostname -I 2>/dev/null | awk '{print $1}')
  [ -n "$ip" ] || { warn "未取到 WSL IP，跳过 8083 portproxy 刷新"; return 1; }

  if forward_matches "$ip"; then
    say "8083 portproxy 已指向当前 WSL IP ${ip}，无需刷新"
    return 0
  fi

  say "刷新 Windows 8083 portproxy -> ${ip}:8083 ..."
  set +e
  ps_out=$(timeout 30 "$WINDOWS_PS" -NoProfile -ExecutionPolicy Bypass \
    -File "$FORWARD_HELPER" -WslIp "$ip" 2>&1)
  rc=$?
  set -e
  printf '%s\n' "$ps_out" | sed 's/^/    /' || true

  if [ "$rc" -eq 0 ] && forward_matches "$ip"; then
    say "8083 portproxy 已刷新"
    return 0
  fi

  warn "直接刷新未成功（通常需要管理员），尝试 UAC 提权..."
  uac_cmd="try { \$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -PassThru -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','$FORWARD_HELPER','-WslIp','$ip'); exit \$p.ExitCode } catch { Write-Error \$_.Exception.Message; exit 1 }"

  set +e
  timeout 60 "$WINDOWS_PS" -NoProfile -ExecutionPolicy Bypass -Command "$uac_cmd" 2>&1 | sed 's/^/    /'
  rc=$?
  set -e

  if [ "$rc" -eq 0 ] && forward_matches "$ip"; then
    say "8083 portproxy 已刷新（提权）"
    return 0
  fi

  warn "8083 portproxy 未刷新；请以管理员运行 ${FORWARD_HELPER}，或直接运行 start_all.ps1"
  return 1
}

# ---------------------------------------------------------------- 实时日志

start_live_logs() {
  local spec tag file
  for spec in \
    "backend|$ROOT/dz.log" \
    "gateway|/mnt/d/dsh-custom/wsl-gateway/uvicorn.log" \
    "monitor|$ROOT/monitor/kula.log" \
    "monitor|$ROOT/monitor/health.log"; do
    tag=${spec%%|*}
    file=${spec#*|}
    [ -f "$file" ] || continue

    TAG="$tag" FILE="$file" VERBOSE="$VERBOSE_LOGS" setsid bash -c '
      if [ "$VERBOSE" = "1" ]; then
        stdbuf -oL tail -n 0 -F "$FILE" 2>/dev/null | sed -u "s/^/[$TAG] /"
      else
        stdbuf -oL tail -n 0 -F "$FILE" 2>/dev/null \
          | sed -u "s/^/[$TAG] /" \
          | grep --line-buffered -v -E "GET /api/pending_messages|GET /api/system_stats|GET /v1/pending|OPTIONS /"
      fi
    ' &
    STREAM_GROUPS+=($!)
  done

  if [ "${#STREAM_GROUPS[@]}" -eq 0 ]; then
    warn "没有可接入的日志文件，实时日志未启动"
  else
    say "实时日志已接入：backend / gateway / monitor（默认过滤 5 秒轮询噪音，--verbose-logs 查看全部）"
  fi
}

# ---------------------------------------------------------------- 体检与模型探测

status_all() {
  local name port pid addr rss owner owned_any
  local -a rows=("gateway 8083" "backend 18082" "monitor 8085" "monitor 8086")

  echo
  echo "==== HCQ-Core WSL 四端口 ===="
  printf '%-8s %-6s %-18s %-8s %-9s %s\n' "服务" "端口" "监听" "PID" "内存" "归属"
  for row in "${rows[@]}"; do
    name=${row%% *}
    port=${row##* }
    addr=$(ss -ltnp "sport = :$port" 2>/dev/null | awk 'NR == 2 {print $4}')
    pid=$(port_pids "$port" | head -n 1)
    rss="-"
    if [ -n "$pid" ] && is_alive "$pid"; then
      rss=$(ps -o rss= -p "$pid" 2>/dev/null | awk '{printf "%.1fMB", $1/1024}')
    fi
    owned_any=0
    if [ -n "$pid" ]; then
      if recorded_pids "$name" | grep -x "$pid" >/dev/null; then owned_any=2
      elif service_pids "$name" | grep -x "$pid" >/dev/null; then owned_any=1
      fi
    fi
    if [ -n "$addr" ]; then
      case "$owned_any" in
        2) owner="托管" ;;
        1) owner="本项目" ;;
        *) owner="外部" ;;
      esac
      printf '%-8s %-6s %-18s %-8s %-9s %s\n' "$name" "$port" "$addr" "${pid:--}" "$rss" "$owner"
    else
      printf '%-8s %-6s %-18s %-8s %-9s %s\n' "$name" "$port" "未监听" "-" "-" "-"
    fi
  done
  echo
  if port_up 8083 && port_up 18082 && port_up 8085 && port_up 8086; then
    return 0
  fi
  return 1
}

probe_models() {
  local py="$ROOT/venv310/bin/python" tmp
  [ -x "$py" ] || { warn "缺少 Python：$py"; return 1; }
  tmp=$(mktemp /tmp/hcq_model_probe.XXXXXX.py)
  cat > "$tmp" <<'PY'
import concurrent.futures as cf
import json
import ssl
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, "/home/wxh/robot")
from models_store import load_models_doc

cfg = load_models_doc()  # 统一读取 models.yaml（兼容旧 models.json），自动合并 provider 配置/密钥

ctx = ssl.create_default_context()


def probe(item):
    name, meta = item
    if str(meta.get("kind") or "") == "c-end-web":
        return name, "SKIP", 0.0, "C 端网页通道，不参与探活"
    base = str(meta.get("base_url") or "").rstrip("/")
    keys = meta.get("api_keys") or []
    model = meta.get("model") or name
    if not base or not keys:
        return name, "SKIP", 0.0, "缺少 base_url 或 api_key"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(base + "/chat/completions", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + keys[0])
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            resp.read()
            return name, str(resp.status), time.time() - started, "ok"
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace").replace("\n", " ")
        return name, str(exc.code), time.time() - started, text[:160]
    except Exception as exc:  # noqa: BLE001
        return name, "ERR", time.time() - started, str(exc)[:160]


items = list((cfg.get("models") or {}).items())
with cf.ThreadPoolExecutor(max_workers=8) as pool:
    results = list(pool.map(probe, items))

print("默认模型: %s" % cfg.get("default_model"))
print("%-28s %-6s %-7s %s" % ("模型", "状态", "耗时", "摘要"))
for name, status, cost, note in results:
    print("%-28s %-6s %6.1fs %s" % (name, status, cost, note))
PY
  say "探测 models.yaml 中的模型（每个一次最小请求）..."
  "$py" "$tmp"
  rm -f "$tmp"
}

# ---------------------------------------------------------------- 主流程

if [ "$MODE" = "status" ]; then
  if status_all; then exit 0; else exit 1; fi
fi

if [ "$MODE" = "stop" ]; then
  do_stop
  exit 0
fi

if [ "$MODE" = "models" ]; then
  probe_models
  exit 0
fi

mkdir -p "$STATE"
touch "$LOG"

for cmd in setsid ss awk sed tail grep timeout ps; do
  command -v "$cmd" >/dev/null 2>&1 || die "缺少命令：$cmd"
done
command -v stdbuf >/dev/null 2>&1 || warn "缺少 stdbuf，实时日志可能出现缓冲延迟"

say "HCQ-Core WSL 开发启动器（单用户 8083）"
say "根目录 ${ROOT}；日志 ${LOG}"
if [ "$TAKEOVER" -eq 1 ]; then
  say "模式：接管已在运行的本项目服务（Ctrl+C 会一并回收）"
else
  say "模式：复用已在运行的服务，不接管（--no-takeover）"
fi

start_service gateway "$OPS/start_gateway.sh" 8083 45

if [ "$DO_FORWARD" -eq 1 ]; then
  refresh_forward || true
else
  say "已跳过 8083 portproxy 刷新（--no-forward）"
fi

start_service backend "$OPS/start_backend.sh" 18082 60

if [ "$DO_MONITOR" -eq 1 ]; then
  start_monitor_service
else
  say "已跳过 8085/8086（--no-monitor）"
fi

echo
status_all || true
if [ "$FAILED" -gt 0 ]; then
  warn "有 ${FAILED} 个端口未就绪；日志见 ${LOG} 与各服务日志"
fi

if [ "${#OWNED_NAMES[@]}" -eq 0 ]; then
  say "全部服务已在运行且未接管；本次没有需要管理的进程，退出"
  exit 0
fi

start_live_logs
say "已进入前台驻留；Ctrl+C 停止并回收全部托管进程（含接管项）"

while :; do
  sleep 2
  alive=0
  for name in "${OWNED_NAMES[@]}"; do
    if [ -n "$(service_pids "$name")" ]; then
      alive=1
      break
    fi
  done
  if [ "$alive" -eq 0 ]; then
    warn "本脚本托管的所有服务都已退出"
    exit 1
  fi
done
