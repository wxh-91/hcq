# 记忆系统四阶段评估（2026-12-09）

## 0. 评估边界

- 评估对象：`/home/wxh/robot` 的 HCQ 记忆子系统，包含 `memory.json`、`episodic.log`、`knowledge.db`、`profile.md`、`workspace/butler.db`、`plugins/core_utils/experience.db`、`workspace/agent_runtime/agent.db`，以及 `memory_center.py`、`memory.py`、`ai.py` 中的读写路径。
- 不纳入评估：本次豆包会话的框架记忆；手机端 WebView 的 `localStorage` 会话；模型厂商侧的记忆能力。
- 方法：文件计数、SQLite 表结构核对、代码路径检查、最近样本抽查。事实与推测在 4.2 分列。

## 1. 样本范围

- 时间范围：2026-12-03 至 2026-12-06（最近可用记录窗口）；审计日志全量覆盖 2026-10-04 16:39 至 2026-12-06 21:54。
- 任务/对话数量：多 Agent 任务 3 条（全部为 2026-12-03 回归测试）；工具审计 57 条（12-03 49 条为回归任务的工具调用、12-06 8 条为策略测试调用）；工具回执 49 条（12-03）；服务端可回查的对话原文 0 条。
- 涉及用户/项目/任务：用户 `1556998894` / `dsh`；项目 `/home/wxh/robot`；任务会话 `regression-20261203`。

## 2. 阶段评估

### 【阶段1评估】

- 已记录内容：
  - 工具调用：`audit.log` 1436 条，字段 `ts/tool/args/sender_id/status/elapsed/result_preview`；`workspace/tool_ledger.jsonl` 80 条，字段 `ts/receipt_id/turn_id/call_id/tool/status/args/result`。
  - 多 Agent 任务：`workspace/agent_runtime/agent.db` 的 `tasks` 表 3 条，字段 `task_id/session_id/user_id/model/goal/title/status/score/reasons/created_at/finished_at/summary/error/meta`。
  - 任务结果反馈：同上，`status/summary/error` 有值；`score` 仅 3 条，`reasons` 为“回归测试”。
  - 环境事实：`host_env.db` 的 `sys_env` 表 15 条键值（如 Edge 路径、WSL IP），无时间、来源、置信度字段。
  - 短期上下文：`memory_center.py:162` `_conversations` 为进程内 dict，无落盘代码。
- 存放位置：`/home/wxh/robot/audit.log`、`workspace/tool_ledger.jsonl`、`workspace/agent_runtime/agent.db`、`host_env.db`、进程内 `MemoryCenter._conversations`。
- 可回查证据：工具调用可按 `ts` 回查；任务可按 `task_id` 回查（`sqlite3 workspace/agent_runtime/agent.db`）。对话原文不可回查：服务没有会话日志，`episodic.log` 不存在，`knowledge.db` 的 `conversation_summary` 为 0 行。
- 缺失项：原始交互持久化；每条记录的显式 `source` 与 `scope`（`audit.log` 只有 `sender_id`，`tool_ledger` 只有 `turn_id`，两者不互通）；任务与工具调用的统一关联键。
- 判定：**未通过**。部分满足：工具调用与 3 条任务轨迹可回查；核心要求“记录原始交互”不满足。

### 【阶段2评估】

- 已沉淀四类记忆：
  - 事实：0 条。`memory.json` 的 `memories` 为空数组；`workspace/butler.db` 不存在（`plugins/core_utils/butler/store.py` 定义的 `facts` 表从未在生产库创建）。
  - 偏好：`profile.md` 2 条偏好文本（说话直接、不卖萌不废话）+ 2 条身份文本，手工维护、只读加载；`knowledge.db` 的 `user_preferences` 0 行；代码中无 `set_preference` 写入方法。
  - 待办/承诺：无记忆记录。`scheduler.db` 仅 2 条 APScheduler job 的 pickle 状态，无创建来源、承诺语义、完成状态。
  - 失败案例/教训：`knowledge.db` 的 `solution_history` 1 条（2026-11-12 的 B 站登录修复记录）；`skill_base` 6 条排障类条目；无失败根因、复现条件、证据链。
- 字段完整度：
  - `memory.py` 的 `MemoryRecord` 仅 `content/created_at/last_accessed_at/access_count/confidence/status`，缺 `source/occurred_at/scope/evidence/validity`。
  - `experience_bank` 的 `sops` 有 `category/source/adopt_count/success_count/fail_count/created_at/last_used_at`，字段相对完整，但属“程序经验”，不计入阶段2四类。
  - `solution_history` 仅 `problem/solution/created_at`。
- 去重合并机制：`memory.py::add_memory` 直接 append，无查重、无合并，仅 `MAX_MEMORY_RECORDS`（默认 100）截断；`knowledge_db.add_solution` 无 upsert。
- 复用证据：`ai.py:2261` 存在长期记忆注入路径，但 `memory.json` 为空，无命中记录可回查；实际复用只发生在 `experience_bank`：4 条 SOP，`adopt_count` 合计 75，`success_count` 6，`fail_count` 3。
- 缺失项：四类中事实、偏好、待办均无结构化记录；字段缺 `source/scope/evidence/validity`；无去重合并；`admin.py::recall_conversation` 期望 dict（`r.get(...)`），但 `MemoryCenter.recall_long_term` 返回 `List[str]`，命中时会出现 `AttributeError`（代码检查，未运行复现）。
- 判定：**未通过**。

### 【阶段3评估】

- 已扩展类型：仅“程序经验”一类，`experience.db` 的 `sops` 4 条（`source` 为 `human` 3 条、`auto_distill` 1 条；`adopt_count` 29/5/14/27）。关系记忆、反思记忆、规则约束均无表、无记录。
- 扩展依据数据：只有 `adopt_count/success_count/fail_count` 计数；无检索命中率、任务成功率变化、冲突率、人工修正成本。
- 使用场景：`ai.py:2316` 通过 `match_experience(prompt)` 注入 SOP 文本，命中后 `record_feedback(..., "adopt")`；任务结束按成功/失败回写 `success/fail`。
- 验收指标：无正式指标，只有累计计数；未定义“新增类型在什么阈值下保留或撤销”。
- 缺失项：其余类型未建立；扩展决策无数据支撑；无验收指标；阶段2未通过，阶段3不具备升级前提。
- 判定：**未通过**（程序经验单点存在，不构成阶段3通过）。

### 【阶段4评估】

- 治理机制：
  - `memory.py` 有 30 天半衰期、`confidence<0.3` 休眠、`<0.1` fading、7 天后删除、命中 `+0.2`。
  - `experience_bank.py` 有 30 天衰减因子 0.5、连续失败 3 次降权。
  - 但 `memories` 为 0 条，以上机制没有生产数据可验证。
  - 无冲突合并：`memory.json` 无 `valid_from/valid_to`，同一事实的新旧值不会互相失效。
  - 无摘要压缩运行证据：`conversation_summary` 0 行；`compress()` 只在 96000 token 且历史 >5 条时触发，未发生。
  - 无过期删除日志：`episodic.log` 不存在，`clear_expired()` 无对象。
- 质量指标：无检索命中率、复用后任务成功率、冲突率、过期率、人工修正成本的统计口径或报表。
- 过期/冲突处理证据：无。
- 回滚机制：文件级 `butler/undo.py` 存在，但 `workspace/undo.db`、`.trash`、`.snapshots` 均未创建；记忆层无版本号、无快照、无回滚入口。
- 缺失项：治理规则未运行；无冲突解决；无质量指标；无记忆级回滚。
- 判定：**未通过**。

## 3. 当前阶段自评

- 自评阶段：**阶段 0（阶段 1 未通过）**。具备工具级审计、3 条任务摘要、4 条程序经验；缺原始交互持久化，无法按会话回查“当时说了什么、做了什么”。
- 关键证据：`memory.json` 的 `memories` 为 0；`episodic.log` 不存在；`workspace/butler.db` 不存在；`conversation_summary` 0 行；`user_preferences` 0 行；`audit.log` 1436 条、`tool_ledger` 80 条、`agent.db` 3 条。
- 最大缺口：原始交互（用户消息、助手回复、工具结果）没有服务端持久化，重启即失。
- 不确定项：
  - 手机端 WebView `localStorage` 保存了会话列表（`www/index.html` 的 `LS_SESSIONS`），是否可作为阶段1的补充证据，需要明确评估范围。
  - `audit.log` 是否覆盖所有入口（HTTP、定时任务、移动端、CLI），未逐入口核对，属待验证。
  - `memory.json` 的 `memories` 为空是“从未写入”还是“写入后被清空”，无历史日志可判定，属推测项。

## 4. 评估结果

### 4.1 阶段判定

当前实际阶段为**阶段 0**，阶段 1 未通过。

- 通过依据：工具调用有 1436 条审计与 80 条回执；3 条多 Agent 任务有目标、状态、摘要、错误字段；4 条程序经验有来源与采纳/成功/失败计数。
- 降级依据：阶段1要求“记录原始交互”。服务端无会话日志；`MemoryCenter._conversations` 仅内存 dict；`episodic.log` 不存在；`conversation_summary` 为 0 行。因此不能判定阶段1通过，也不能据此进入阶段2。

### 4.2 证据核验

**成立证据（已核对文件或代码）**

1. `memory.json` 的 `memories` 为 `[]`，`episodic_state` 为 `{"date":"2026-12-03","flushed_turn":0}`。
2. `episodic.log` 不存在；`workspace/butler.db`、`workspace/undo.db`、`.trash` 均不存在。
3. `knowledge.db`：`skill_base` 6 行、`user_preferences` 0 行、`solution_history` 1 行、`conversation_summary` 0 行。
4. `experience.db` 的 `sops` 4 行，`adopt_count` 合计 75，`success_count` 合计 6，`fail_count` 合计 3。
5. `workspace/agent_runtime/agent.db` 的 `tasks` 3 行，全部为 2026-12-03 回归任务。
6. `audit.log` 1436 行（2026-10-04 至 2026-12-06）；`tool_ledger.jsonl` 80 行（2026-11-29 至 2026-12-03）。
7. `memory_center.py:162` 的 `_conversations` 为进程内 dict，文件中无 `open()/json.dump()/sqlite` 落盘路径。
8. `admin.py::recall_conversation` 对 `recall_long_term` 的返回项调用 `.get()`，而后者返回 `List[str]`；类型不一致。

**不足证据（存在但不足以判定通过）**

1. `audit.log` 有工具参数与结果预览，但无用户原始提问、无会话 ID，无法还原一次完整交互。
2. `tool_ledger.jsonl` 有 `turn_id`，但只覆盖 80 条，且与 `audit.log` 不是同一套主键，无法全量关联。
3. `agent.db` 仅有 3 条任务，样本不足以代表日常使用。
4. `profile.md` 有偏好文本，但无来源、更新时间、置信度，且无写入接口。

**推测项（未证实）**

1. `memories` 为空是“从未使用记住功能”，而非“历史数据被清空”。无历史快照可证实。
2. `episodic.log` 从未落盘，是因为没有会话达到 15 轮；由 `flushed_turn=0` 与文件缺失推断。
3. 手机端 `localStorage` 会话可被视为原始交互记录；取决于评估范围是否包含设备侧存储，尚未确认。

### 4.3 关键缺口（阻碍进入下一阶段的最多 3 项）

1. **原始交互无服务端持久化**：会话只在内存，重启即失；`episodic.log` 未生成；`conversation_summary` 为 0。导致“最近一次任务说了什么、失败在哪”无法回查。
2. **四类记忆没有结构化沉淀**：事实 0 条、偏好仅静态 `profile.md` 2 条、待办无记忆记录、失败案例仅 1 条关键词触发记录；字段缺 `source/scope/evidence/validity`。
3. **记忆读写链路不一致**：`recall_conversation` 返回类型不匹配；`add_memory` 无去重合并；`user_preferences` 无写入方法；`butler.db` 未创建。基础设施存在，但未形成闭环。

### 4.4 下一步改进方案（仅阶段1，最小动作）

| 目标 | 动作 | 产出物 | 验收指标 | 时间范围 |
|---|---|---|---|---|
| 阶段1通过：原始交互可回查 | 在 `MemoryCenter.append_message` 增加 append-only 落盘，写 `workspace/conversations/YYYY-MM-DD.jsonl`；字段 `ts/session_id/user_id/role/content/source/scope/turn_id`；异常吞掉，不阻塞对话 | 会话日志文件 | 核心 6 项（`ts/session_id/role/content/source/scope`）完整率 100%；`user_id/turn_id` 允许为空 | 0.5 天 |
| 同上 | 将 `episodic` 的 15 轮阈值改为可配置（阶段1设为 1），或直接复用同一日志，避免双写；本阶段不做摘要 | `episodic.py` 配置项或复用说明 | 不再出现“文件不存在”；每轮可在日志中查到 | 0.5 天 |
| 同上 | 给 `audit.log` / `tool_ledger` 补 `session_id` 与 `turn_id`（入口可取则写，取不到留空），使工具调用可回连会话 | 字段补齐 | 抽查 10 条工具调用，≥8 条可关联到会话 | 0.5 天 |
| 同上 | 新增只读查询脚本 `tools/memory_query.py`，支持按日期、session、关键词读取 | 查询脚本 | 能按 session 回查出完整一轮对话与工具调用 | 0.5 天 |
| 验收 | 连续 3 天、≥20 轮真实对话；重启服务后回查 | 验收记录 `docs/memory-stage1-acceptance.md` | 重启后消息回查率 ≥95%；字段完整率 100% | 2 个自然日（2026-12-10 至 2026-12-12） |

本方案只处理阶段1。阶段2的四类沉淀、阶段3的类型扩展、阶段4的治理指标不在本轮范围；待阶段1验收通过后再评估。

### 4.5 不建议做的事

1. 不引入向量库、Embedding、语义检索。当前没有可检索的原始记录，先建索引没有输入。
2. 不引入 Mem0、Letta、Cognee、Graphiti、Neo4j。当前缺口是“没有记录”，不是“检索算法不够”；引入外部服务会增加部署与迁移成本。
3. 不做实体记忆、关系记忆、反思记忆、规则约束的类型扩张。阶段2未通过，缺少类型扩张的复用数据。
4. 不改造衰减、压缩、冲突合并、记忆回滚。阶段4机制在代码中存在，但没有生产数据，先不改。
5. 不重构前端，不迁移手机端 `localStorage`，不改模型路由。这些与阶段1验收无关。

### 4.6 下一次评估需补充的证据

1. 10–20 轮真实对话原文，含 `session_id`、时间、用户消息、助手回复、工具调用与结果。
2. 服务重启后的回查输出：同一 `session_id` 能取回重启前的消息。
3. 字段完整率统计：抽查 10–20 条，逐条核对核心 6 项字段（`ts/session_id/role/content/source/scope`）。
4. 工具调用与会话的关联样本：至少 10 条，标注是否可回连。
5. 评估范围确认：手机端 `localStorage` 会话是否纳入；`audit.log` 覆盖的入口清单（HTTP / 定时任务 / CLI / 移动端）。

## 附录 A：证据文件清单

| 文件 | 大小/行数 | 最后修改 | 关键内容 |
|---|---|---|---|
| `memory.json` | 2227 B | 2026-12-03 22:00 | `memories: []`；`episodic_state.date=2026-12-03`，`flushed_turn=0` |
| `episodic.log` | 不存在 | — | 未落盘 |
| `knowledge.db` | 53248 B | 2026-11-12 22:47 | `skill_base` 6；`user_preferences` 0；`solution_history` 1；`conversation_summary` 0 |
| `profile.md` | 628 B | 2026-10-17 22:30 | 2 条偏好 + 2 条身份文本，静态只读 |
| `workspace/butler.db` | 不存在 | — | `facts/artifacts/task_links/events` 未建库 |
| `plugins/core_utils/experience.db` | 40960 B | 2026-12-03 21:59 | `sops` 4 条；adopt 75 / success 6 / fail 3 |
| `workspace/agent_runtime/agent.db` | 151552 B | 2026-12-03 | `tasks` 3 条 |
| `audit.log` | 716959 B / 1436 行 | 2026-12-06 21:54 | 工具审计，含 args 与 result_preview |
| `workspace/tool_ledger.jsonl` | 40156 B / 80 行 | 2026-12-03 22:56 | 工具回执，含 `turn_id/call_id/result` |
| `host_env.db` | 12288 B | 2026-10-31 16:35 | `sys_env` 15 条环境键值 |

## 附录 B：代码位置

- 短期上下文：`memory_center.py:155-230`（`_conversations`、`append_message`）。
- 长期记忆：`memory.py:20-30`（`MemoryRecord` 字段）、`memory.py:209-268`（`add_memory`、`search_memories`）。
- 情景记忆：`plugins/core_utils/episodic.py:13-140`（文件路径、15 轮阈值、只保留当天）。
- 记忆注入：`ai.py:2261-2273`。
- 解决方案写入：`ai.py:2809-2815`（关键词触发）、`memory.py:349-371`。
- 程序经验：`experience_bank.py:61-90`（表结构）、`ai.py:2316-2320`、`ai.py:2645-2661`（采纳/成功/失败回写）。
- 召回接口缺陷：`admin.py:103-113` 与 `memory_center.py:281-300`。

## 附录 C：本次未纳入评估

- 豆包会话框架自身的记忆与上下文压缩。
- 手机端 `www/index.html` 的 `localStorage` 会话（`LS_SESSIONS`）。
- 模型厂商侧的安全对齐与内置记忆。

---

## 落地状态（2026-12-09 追加）

阶段 1 的四项代码动作已落地并通过本地自测：会话日志、correlation、审计/收据字段、只读查询脚本。验收窗口为 2026-12-10 至 2026-12-12；在拿到真实对话与重启回查数据前，阶段判定仍为阶段 0 / 阶段 1 未通过。验收记录见 `docs/memory-stage1-acceptance.md`。
