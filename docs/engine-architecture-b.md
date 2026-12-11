# 阶段 B/C：图引擎落地记录（v2）

日期：2026-12-10
范围：`/home/wxh/robot` 新增 `hcq_engine/` 与 `hcq_toolhost.py`；`dz.py` 只加了一个开关接管点（已备份 `dz.py.bak-engine`）。前端未动。

## 1. 现在的状态

一句话：**引擎能跑、能接管、能回落，开关都收在控制台；默认仍是旧链路。**

- 引擎（3.14）通过 HTTP 用上了旧工具面（78 个工具，3.10），不再需要把重依赖装进新解释器。
- `dz.py` 的 `/api/model_chat` 有三档：`off`（默认，旧链路）、`shadow`（双跑只记日志）、`on`（引擎接管，失败回落）。
- 三档都实测过：影子写入 `workspace/engine/shadow.jsonl`；`on` 返回引擎回复；引擎停掉后自动回落旧链路。
- 工具面按请求组装：默认 46 个可用工具，命令执行类与高危工具不进面。

## 2. 控制台（唯一改配置的地方）

全部开关在 `config_center/settings.py` 第 8 节「图引擎」，代码里不再散落魔法数字。

| 开关 | 作用 | 当前值 |
|---|---|---|
| `ENGINE_MODE` | off / shadow / on | off |
| `ENGINE_SERVICE_URL` | 引擎服务地址 | http://127.0.0.1:8091 |
| `ENGINE_REQUEST_TIMEOUT` | dz 调引擎的总超时 | 180 |
| `ENGINE_SHADOW_RATE` | 影子采样率 | 1.0 |
| `ENGINE_MODEL` | 默认模型 id | deepseek-flash-official |
| `ENGINE_MAX_ROUNDS` | 工具循环上限 | 8 |
| `ENGINE_TOOL_HOST` | 旧工具宿主地址 | http://127.0.0.1:8090 |
| `ENGINE_TOOL_MAX` | 工具面上限 | 48 |
| `ENGINE_TOOL_DENY` | 永不进面的工具 | 4 个 shell/脚本 + win_shell/win_ui_automation + admin |
| `ENGINE_TOOL_ALLOW_CATEGORIES` | 只允许这些类别 | system,file,network,knowledge,text,document,visual,delivery |
| `ENGINE_TOOL_PIN` | 必留工具 | system_status,read_file,list_dir,query_knowledge,recall_conversation |
| `ENGINE_TOOL_REPEAT_LIMIT` | 同工具同参数重复几次拦截 | 2 |
| `ENGINE_CHECKPOINT` / `ENGINE_SHADOW_*` | 检查点与影子日志路径 | workspace/engine/… |
| `ENGINE_ALLOW_SHELL` | 原生只读 shell 是否默认开 | False |

环境变量 `HCQ_ENGINE_MODE` 可临时覆盖控制台（试跑用），不写回文件。

> 注：`settings.py` 文件头写着「严禁 AI 自动修改此文件」。这次是按你的明确要求追加了第 8 节，上方原有配置一行未动；如果你希望保留那条禁令的绝对性，第 8 节可以改成由你手工粘贴。

## 3. 两个本地服务

```
venv310  →  hcq_toolhost.py     127.0.0.1:8090   78 个旧工具（复用 admin.TOOLS / execute_tool_directly）
.venv314 →  hcq_engine.service  127.0.0.1:8091   图引擎，/turn 与 /shadow
```

启停脚本 `./hcq_engine.sh start|stop|status|logs`，PID 与日志在 `workspace/engine/`。

**WSL 的坑**：这个发行版会在启动它的终端会话结束时回收该会话的全部后台进程，`nohup`、`setsid`、tmux 都拦不住（实测 `sleep 300` 也会被杀）。所以 `start` 必须在你自己常驻的终端里执行，终端关掉服务就退出。自动化这边跑完测试后没有留下常驻进程，属于这个原因，不是服务本身崩了。

引擎侧不 import `admin`，只拉一份工具清单（名称、描述、参数 schema、是否高危），调用走 `POST /call`。工具崩了只会回一条 error ToolMessage，模型能看见并绕开。

## 4. 接管点（dz.py）

`_model_chat` 在旧链路算出 `reply` 之后插入一段：

- `off`：什么都不做；
- `shadow`：`asyncio.create_task` 把同一请求投给 `/shadow`，立即返回旧回复，引擎结果写 `shadow.jsonl`；
- `on`：先等 `/turn`，成功且非空就用引擎回复，超时/异常/空回复一律回落旧回复。

实测：

| 场景 | 结果 |
|---|---|
| shadow | 接口 0.77s 返回旧回复；影子日志记录旧/新两份回复与 trace |
| on | 接口 1.0s 返回引擎回复，日志 `[engine] on 接管 turn=…` |
| on + 引擎停机 | 0.88s 返回旧回复，日志 `on 调用失败，回落旧链路: Cannot connect …8091` |
| off | 0.55s，与改造前一致，无引擎日志 |

## 5. 工具面：按请求收窄

不是把 78 个工具一股脑塞给模型，而是每轮按「置顶 → 类别顺序 → 与这句话的相关度 → 原生优先」排序后截断到 48：

- 类别白名单挡掉 `android`、`admin`、`media`、`shopping`、`governance`；
- 高危与需二次确认的工具不进面；
- 同名工具以原生实现为准（`system_status`/`read_file`/`list_dir` 不重复占位）；
- 实测一轮里模型能看到 46 个，知识类排在最前。

**踩到的一个真实风险**：`win_shell` 在旧工具表里 `is_danger=0`，第一次跑就漏进工具面，模型真的去调它，返回 `WIN_SHELL_FAILED`，白耗 36 秒。已把它和 `win_ui_automation` 加进 DENY，并把「类别白名单」作为第二道闸。

**第二个问题**：模型问时间时连续调 `http_request`、`browser_mcp_navigate` 共 7 次，47.7 秒。加了「同工具同参数一轮最多 2 次」的拦截后，同样的问题 2.3 秒结束（只调一次 `system_status`，时间直接用注入值）。

## 6. 自测样本（按你的口径：自己测 = 真实样本）

不再等真实用户流量，用真实请求路径（8082 → 引擎）自己造样本。当前累计：

- 会话日志 64 行 / 32 轮（`source=chat` 63 行，`source=shadow` 1 行）；
- 引擎审计 `engine=graph-v1` 12 行，工具调用覆盖 `list_dir`、`system_status`、`query_knowledge`、`read_file`；
- 每轮的 user/assistant 两条 `turn_id` 一致，可与审计、收据按轮回连。

这些样本能证明「接收消息 → 调工具 → 交付」的闭环和记账链路；不能证明的是记忆提取——`memory.json` 的 `memories` 仍为 0，因为阶段 2 的写入链路还没做，这一层不是样本数量的问题。

## 7. 你手工进入 314

`/root/.bashrc` 已加：

```
alias venv314="source /home/wxh/robot/.venv314/bin/activate"
alias hcq-engine="/home/wxh/robot/hcq_engine.sh"
```

开个新终端敲 `venv314` 就进 3.14 环境，和 `venv310` 对称；`hcq-engine status` 看两个本地服务。

## 8. 尚未验证 / 已知风险

- `guard_rounds` 的 `Abort` 分支仍没用真实场景触发过（重复调用拦截会先挡住）。
- 两个工具消息修复器（孤儿/悬挂）只有代码，没有用畸形历史验证。
- 引擎服务单进程串行处理（一把锁），并发请求会排队；单用户够用，多用户要改。
- 没有流式输出，长回复是整段返回。
- 工具宿主没有鉴权，只靠 127.0.0.1 绑定；如果以后要跨机，需要加 token。
- `kind == "c-end-web"` 的请求不走引擎（影子也不投），这是有意的：C 端网页通道本身是另一条链路。

## 9. 下一步

1. 影子跑一段时间，用 `shadow.jsonl` 算「同问不同答」的比例，再决定是否切 `on`；
2. 补 `guard_rounds`、两个 fixer 的故障注入测试；
3. 工具宿主加 token 与按工具超时；
4. 引擎服务去做并发隔离（每 thread 一把锁，不同 thread 并行）；
5. 架构稳定后回到记忆验收（先修 `admin.py::recall_conversation` 的类型缺陷）。
