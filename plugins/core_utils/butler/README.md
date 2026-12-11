# HCQ Butler Skeleton

这不是完整实现，而是把「主人主权 / 可逆执行 / 记忆 / 事件」四条线的接缝先固定下来。
默认 **audit 模式**：策略只记录、风险操作附一句提醒，但不拦截；`shadow` 用于静默观察，`enforce` 留给需要硬拦截时再切。

## 模块

| 模块 | 作用 | 当前状态 |
|---|---|---|
| `owner.py` | 给定时任务、文件监听、CLI/Agent 独立运行注入唯一的 owner 身份 | 已接线到 `agent_runtime/orchestrator.run_agent_task` |
| `policy.py` | L0–L3 风险分级与决策，配置在 `config/autonomy.json` | 已接线到 `admin.execute_tool_directly`（audit） |
| `undo.py` | `.trash` / `.snapshots` / SQLite undo 台账，支持 `restore(token)` | `write_file` 的 `.bak` 已登记；删除类工具待接 |
| `memory.py` | entities / facts / artifacts / task_links | 表与 API 已就绪，写入方待接 |
| `events.py` | 统一事件表 + salience + 进程内订阅 | 表与 API 已就绪，OS 适配器待写 |

## 三条接线

1. `agent_runtime/orchestrator.py::run_agent_task`
   入口调用 `ensure_owner_context("agent_task")`。HTTP 请求已有上下文时不动；定时/脚本/事件触发时补 owner 身份，避免高危工具 `FORBIDDEN`。

2. `admin.py::execute_tool_directly`
   在 `check_permission` 之前调用 `evaluate_tool_call(...)`：
   - `audit`：只写日志；`level >= warn_level` 在结果前加一句提醒，照常执行。
   - `shadow`：只写日志，不改变执行、不提醒。
   - `enforce`：`level >= block_level` 拦截；`level >= warn_level` 在结果前加一句提醒。
   - 拦截返回结构化 `AUPResult(error_code="AUTONOMY_BLOCKED")`，审计照常落盘。

3. `plugins/system_ops/wj.py::write_file`
   覆盖已有文件时仍生成 `.bak`，同时 `register_backup()` 登记 undo token。
   后续 `delete_file` / `move_file` / `execute_shell` 的删除分支应改为 `soft_delete()`。

## 主人身份

`HCQ_OWNER_ID` 优先，未设置时取 `cl.DEFAULT_ADMIN`（当前 `1556998894`）。`ensure_owner_context()` 只在 `trust.get_context()` 为空时注入 `127.0.0.1 / admin`，不会覆盖 HTTP 请求上下文。需要临时换主人时改环境变量即可，不用改代码。

## 配置

`config/autonomy.json`：
```json
{
  "mode": "audit",
  "block_level": 3,
  "warn_level": 2,
  "overrides": {
    "aup_execute_shell": {"level": 2, "reversible": false}
  },
  "extra_catastrophic": []
}
```

- `mode=audit`（默认）：记录 + 一句提醒，不拦截。
- `mode=shadow`：只记录 `[butler.policy][shadow] ... WOULD_BLOCK`，不提醒。
- `mode=enforce`：L3 拦截、L2 提醒后执行；仅在想恢复硬拦截时使用。
- `overrides` 可按工具覆盖等级，不用改代码。

## 设计边界

- 策略是确定性的，不依赖模型“自觉拒绝”；模型只负责提出工具调用。
- L3 只覆盖灾难性/涉第三方动作；普通删除、停服务属于 L2，提醒后执行。
- `undo.restore()` 默认不覆盖已存在的原路径，必须显式 `force=True`。
- 所有表都在 `workspace/butler.db` 与 `workspace/undo.db`，可用 `HCQ_BUTLER_DB` / `HCQ_BUTLER_HOME` 指向测试目录。

## 下一步（按依赖顺序）

1. **P0 收尾**：把 `delete_file` / `move_file` / shell 删除分支接 `soft_delete`；所有写操作接 `snapshot_file`。
2. **P1 记忆**：任务结束时写 `link_artifact(task_id, path)`；用 `recall_facts` / `find_task_links` 做“那个脚本”回忆接口。
3. **P2 感知**：写 `file_watch.py` / `android_notify.py` 适配器，只调用 `events.emit_event()`；salience 先规则后分类器。
4. **P3 呈现**：通知预算、digest、日志分层；这些是 UI/网关层，不需要动本包。

## 快速自检

```bash
cd /home/wxh/robot
./venv310/bin/python -m py_compile plugins/core_utils/butler/*.py
./venv310/bin/python - <<'PY'
from plugins.core_utils.butler import policy, undo, memory, events, owner
print(policy.classify("read_file", {"filepath": "x"}))
print(policy.classify("aup_execute_shell", {"cmd": "rm -rf /"}))
print(owner.OWNER_ID, memory.stats())
PY
```
