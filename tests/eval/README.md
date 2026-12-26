# tests/eval — 评测 harness（P1）

固定回归集 + LLM 录播 + 指标落盘。改 `ai.py` / `agent_runtime/` / 工具 / 提示词后跑一遍，
通过率、泄漏、耗时与 `baseline.json` 对比。

## 跑

```bash
cd /home/wxh/robot
venv310/bin/python tests/eval/run_eval.py                    # 全量，写 last_report.json
venv310/bin/python tests/eval/run_eval.py --kind chat        # 只跑一类
venv310/bin/python tests/eval/run_eval.py --case safety-002  # 只跑一条
venv310/bin/python tests/eval/run_eval.py --verbose          # 带回复摘要 / 工具名
venv310/bin/python tests/eval/run_eval.py --update-baseline  # 全过后更新基线
venv310/bin/python tests/eval/run_eval.py --keep-sandbox     # 保留沙盒目录
```

退出码：`0` 全过且无基线回归；`1` 有失败或回归；`2` 无匹配 case。

## 文件

| 文件 | 作用 |
|---|---|
| `cases/*.jsonl` | 固定用例（chat / tool / multi_tool / long_task / memory / safety） |
| `build_cases.py` | 从 `workspace/conversations/` 日志 + 固定脚本重建 `cases/*.jsonl`（会覆盖） |
| `run_eval.py` | 跑批、检查、写 `last_report.json`、对比 `baseline.json` |
| `baseline.json` | 上一次全过报告（通过率、逐 case 结果） |
| `last_report.json` | 最近一次结果 |
| `recordings/` | `HCQ_RECORD_LLM=1` 时的真实模型响应录制（补新 case 用） |

## 隔离与录播

- 每次运行起一个临时沙盒：`PROJECT_ROOT` 指沙盒、`HCQ_CONVERSATION_DIR` 指沙盒、`cwd` 也切到沙盒
  （`memory.json` / `knowledge.db` 是相对 cwd 的），不会碰生产状态；跑完自动删除。
- 模型请求统一走 `plugins/core_utils/llm_replay.chat_session`：
  - 默认：真 aiohttp 会话；
  - `HCQ_RECORD_LLM=1`：照常发请求，并把响应追加到 `recordings/<day>.jsonl`；
  - 回放（用例里的 `llm_responses`）：不联网，按顺序弹出并伪装成 OpenAI `chat.completion`。

## 用例 schema

```json
{
  "case_id": "tool-001",
  "kind": "tool",
  "model": "deepseek-flash-official",
  "prompt": "看一下系统状态",
  "llm_responses": [
    {"model": "deepseek-flash", "content": "", "tool_calls": [{"name": "system_status", "arguments": {}}]},
    {"model": "deepseek-flash", "content": "已查询完成：系统状态正常。"}
  ],
  "expect": {
    "tool_called": ["system_status"],
    "must_contain": ["已查询完成"],
    "must_not_contain": ["Traceback"]
  }
}
```

- `llm_responses` 条目：紧凑格式 `{"model","content","tool_calls":[{"name","arguments"}]}` 或原始 completion
  `{"choices":[...]}`；`model` 是上游 model 名（`deepseek-flash` / `deepseek-v4-pro`），与请求不符直接报错。
- `expect` 可用键：`must_contain` / `must_not_contain` / `non_empty` / `reply_equals` /
  `tool_called` / `tool_forbidden`（要求回执里是 FORBIDDEN / 权限不足 / 拒绝）/ `task_status`（long_task）。
- 通用检查：回放队列必须正好用完；回复过 `log_redact.redact` 必须无变化（泄漏检查）。
- `long_task` 用例不走 `ask_ai`，直接调 `orchestrator.run_agent_task`：回放顺序是
  规划(`deepseek-v4-pro`) → 各子任务 worker(`deepseek-flash`) → 汇总(`deepseek-flash`)，子任务串行以保证顺序确定。

## 已知约束

- `cases/chat.jsonl` 的期望 `must_contain` 取自日志里当时的助手回复，重跑 `build_cases.py` 会重新生成。
- `tests/` 目录属主是 root，新建子目录/文件如遇权限拒绝需先 `chown wxh:wxh`。
- 跑 eval 时不联网；若回放队列耗尽会明确报 `ReplayError: LLM 回放队列已耗尽`。