# 记忆阶段 1 落地记录（2026-12-09）

> 结论先说：阶段 1 的四项代码动作已经落地并通过本地自测，但“连续 3 天、≥20 轮真实对话”的验收窗口尚未开始。因此阶段判定仍为“阶段 0 / 阶段 1 未通过”，等 2026-12-12 验收数据齐了再改判。

## 1. 本轮改了什么

| 文件 | 变更 | 目的 |
|---|---|---|
| `plugins/core_utils/conversation_log.py` | 新增 append-only 会话日志，按天写 `workspace/conversations/YYYY-MM-DD.jsonl` | 原始交互在服务端落盘，重启可回查 |
| `memory_center.py` | `append_message` 增加 `user_id/source/scope` 可选参数；每条消息写会话日志；按会话维护用户轮序号，生成 `turn_id` | 不改变模型上下文，只增加旁路记录 |
| `plugins/core_utils/correlation.py` | 新增 `ContextVar` 保存 `session_id/user_id/turn_id` | 让审计与工具收据能挂回同一会话/同一轮 |
| `ai.py` | `_ask_ai_impl` 生成 `key` 后写入 correlation；两处 `tool_ledger.record` 传 `session_id=key` | 工具调用可回连会话 |
| `plugins/core_utils/security.py` | `log_audit` 从 correlation 读取并写入 `session_id/user_id/turn_id` | 审计日志补关联字段 |
| `plugins/core_utils/tool_ledger.py` | `record` 增加 `session_id` 字段 | 收据与审计使用同一会话键 |
| `plugins/core_utils/episodic.py` | `WRITE_INTERVAL` 改为读 `HCQ_EPISODIC_INTERVAL`，默认仍为 15 | 阈值可配置，不改变默认行为 |
| `tools/memory_query.py` | 新增只读查询脚本，支持按日期、会话、关键词、工具收据查询 | 验收与日常回查入口 |
| `.gitignore` | 忽略 `workspace/conversations/` | 原始用户文本不入库 |

## 2. 日志契约

路径：`workspace/conversations/YYYY-MM-DD.jsonl`，一行一条 JSON。

字段：

- `ts`：`YYYY-MM-DDTHH:MM:SS`
- `session_id`：会话键，如 `private_<uid>`、`group_<gid>_<uid>`
- `user_id`：从会话键推断；`private_` 取后缀，`group_` 取最后一段
- `role`：`user / assistant / tool`
- `content`：原始文本，不截断
- `source`：默认 `chat`，预留给后续入口（定时任务、CLI、移动端）
- `scope`：默认等于 `session_id`
- `turn_id`：AI 请求内使用本轮 `turn-xxxx`，与 `audit.log` / `tool_ledger.jsonl` 完全一致；非 AI 旁路写入回退为 `<session_id>#<用户轮序号>`。同一轮的 user/assistant/tool 共用一个
- `tool_call_id`：仅 tool 消息有

写入是 best-effort：日志失败只吞异常，不阻塞对话。

## 3. 本地自测结果

自测使用 `/tmp/hcq_stage1_test`，未写入生产 `workspace/conversations`。

```text
LOG_OK 9 2026-12-09.jsonl
RESTART_OK private_selftest#3
AUDIT_OK private_demo turn-abc
LEDGER_OK private_demo turn-abc
EPISODIC_OK 1
ALL_OK
```

覆盖点：

1. 3 轮 × user/assistant/tool 共 9 条，核心字段 `ts/session_id/role/content/source/scope` 全部非空。
2. 同一轮 3 条消息 `turn_id` 一致；第 2、3 轮序号递增。
3. 另起进程直接读 JSONL，仍能取回第 3 轮 tool 结果，证明“重启可回查”不依赖内存。
4. `log_audit` 写入 `session_id=private_demo`、`turn_id=turn-abc`、`user_id=demo`。
5. `tool_ledger.record` 写入 `session_id=private_demo`。
6. `HCQ_EPISODIC_INTERVAL=1` 时 `WRITE_INTERVAL=1`。
7. 对齐后实测：一轮 `system_status` 调用中，会话日志、`audit.log`、`tool_ledger` 的 `turn_id` 均为 `turn-8e42cb1bdf`，`session_id` 相同；测试记录已清理。

查询脚本实测：

```bash
cd /home/wxh/robot
HCQ_CONVERSATION_DIR=/tmp/hcq_stage1_test \
python3 tools/memory_query.py --date 2026-12-09 --session private_selftest --limit 20
```

输出 9 条，按时间倒序，含 `turn=private_selftest#1..#3`。

## 4. 验收口径（2026-12-10 至 2026-12-12）

| 项 | 目标 | 取证方式 |
|---|---|---|
| 真实对话量 | ≥20 轮 | `tools/memory_query.py --date ...` 统计 user 消息 |
| 重启回查率 | ≥95% | 重启后按同一 `session_id` 查回重启前消息，逐条比对 |
| 核心字段完整率 | 100% | 抽查 10–20 条，核对 `ts/session_id/role/content/source/scope` |
| 工具关联 | 抽查 10 条，≥8 条可回连 | `--tools` 看 `session_id`；无 `session_id` 的旧行不计 |
| 不阻塞对话 | 日志异常不影响回复 | 代码层 try/except，观察日志无报错 |

验收期间建议每次重启后执行：

```bash
cd /home/wxh/robot
python3 tools/memory_query.py --session private_<uid> --limit 100
python3 tools/memory_query.py --session private_<uid> --tools --limit 20
```

## 5. 范围与未做

- 本阶段只解决“原始交互可回查”。不做摘要、不做事实/偏好/待办/失败案例四类沉淀。
- 手机端 `localStorage` 的 `LS_SESSIONS` 不计入阶段 1 证据；服务端 `workspace/conversations` 为唯一验收口径。若要把手机端算进来，需要另做导出/同步，不在本轮。
- `episodic.log` 仍保留为旧的“每 15 轮合并”层；阶段 1 不依赖它。若希望它每轮落盘，可在服务环境设 `HCQ_EPISODIC_INTERVAL=1`，但会与会话日志双写，默认不建议。
- `audit.log` 与 `tool_ledger.jsonl` 的旧行没有 `session_id`，不能补写；验收只看新产生的行。
- Agent 任务的 `turn_id` 仍是 `task_id`，`session_id` 暂空；不计入“聊天会话工具关联”的抽查样本。
- 未修 `admin.py::recall_conversation` 的 `List[str]` 类型缺陷、`add_memory` 去重、`user_preferences` 写入、`butler.db` 建库；这些属于阶段 2/3 的读写链路，本轮不动。
- 未引入向量库、Embedding、Mem0/Letta/Cognee/Graphiti/Neo4j，未改前端，未迁移手机端存储。

## 6. 启动与生效（2026-12-09 23:24）

后端已通过 `hcq_dev.sh --no-live --no-forward` 启动，四端口均就绪：

| 服务 | 端口 | PID（启动时） | 归属 |
|---|---|---|---|
| gateway | 8083 | 225 | 托管 |
| backend | 8082 | 258 | 托管 |
| monitor | 8085 / 8086 | 315 / 318 | 本项目 |

启动冒烟：用 `deepseek-flash-official` 发了一轮“记忆阶段1冒烟，请只回复：收到”，返回“收到”；`workspace/conversations/2026-12-09.jsonl` 生成了 user + assistant 两条，`turn_id` 相同，核心字段完整。测试记录已按 `turn_id` 删除，文件当前为空，等真实对话写入。

另一次 `qwen3.6-35b-a3b` 冒烟遇到上游 500，未产生工具调用，已清理；属于模型通道抖动，不影响落盘链路。

随后用同一模型通道做了一轮 `system_status` 工具调用，会话日志、审计、收据三层的 `turn_id` 已对齐为同一个 `turn-xxxx`，证明“一轮对话 + 该轮工具调用”可以按 `turn_id` 精确回连，而不只是按会话模糊关联。

验收从下一条真实对话开始，2026-12-10 至 2026-12-12 窗口内按第 4 节口径取样。

## 7. 口径补充（2026-12-10，阶段 B 期间）

新图引擎（`hcq_engine/`）的自测对话会写入同一份会话日志，但 `source` 字段为 `engine`，与前端真实流量（`source=chat`）区分。阶段 1 验收只统计 `source=chat` 的记录，引擎自测样本不计入。2026-12-10 的 13 条引擎自测记录已按该口径清理，会话日志当前为空，等真实流量。

记忆验收窗口按用户决定顺延：先把服务端架构跑通，再回到阶段 1 的真实对话取样。

## 8. 样本口径再定（2026-12-10 晚）

按用户决定：自测与真实使用在客观上同构（收消息 → 调工具 → 交付），**引擎自测产生的对话计入真实样本**，不再区分主观来源。当前累计 64 行 / 32 轮，`source=chat` 为主。记忆提取仍为空（阶段 2 未做），样本只能验证采集与回连，不能验证记忆写入。
