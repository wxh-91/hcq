# 插件系统 v2：钩子、信任边界、配置热更新

日期：2026-12-11
承接：`docs/plugin-system-20261211.md`（miaoli-plugin 评估 + 宿主加载器）
本轮把上次列的三个未完成项做完，并补了启停脚本。

## 1. 事件钩子

`HostAPI` 新增 `on_event(event, handler, priority)`。钩子签名：

```python
async def handler(state, context) -> dict | None
```

返回值按 state 增量合并：`messages` 追加、`prompts` 合并（值是 `(文本, order)`）、其余键覆盖。
单个钩子抛异常只跳过它，不影响整轮对话。

已接入两个点：

| 事件 | 执行位置 | 适用场景 |
|---|---|---|
| `on_turn_start` | 时间注入之后、路由之前（优先级 -100） | 注入提示词段、预置上下文 |
| `on_before_request` | fixer 之后、请求模型之前（优先级 -100） | 按需改写消息、补充工具前置条件 |

示例：`sys_health` 在 `on_turn_start` 注入了一段 `plugin_sys_health` 提示词，实测一轮对话的 state 里能看到这个键。

## 2. 信任边界

加载前对插件目录做内容哈希（相对路径 + 文件字节，跳过 `__pycache__`），和登记表比对：

- 未登记 → 拒绝加载，`Failure.reason` 写明原因；
- 登记过但内容变了 → 拒绝加载；
- 只有显式 `approve` 之后才认。

登记表在 `workspace/engine/plugin_trust.json`。开关 `ENGINE_PLUGIN_TRUST`：`strict`（默认）/ `off`。

```
./hcq_engine.sh plugins-trust          # 看每个插件是否通过
./hcq_engine.sh plugins-approve clock  # 登记（或改完代码后重新登记）
./hcq_engine.sh plugins-approve all
```

实测：往 `clock/main.py` 末尾加一行注释，整批重载直接失败，`clock` 报“哈希不一致”，`sys_health` 因依赖失败被 fast-fail；恢复文件并重新 approve 后两个都正常。

## 3. 配置热更新

每个插件一份 `workspace/plugins/<name>.json`，首次加载自动创建 `{}`。插件这样读：

```python
settings = (self.config or {}).get("settings") or {}
self.default_tz = settings.get("default_tz") or "Asia/Shanghai"
```

改完 JSON 后按插件重载：

```
./hcq_engine.sh plugins-reload clock
# 或 curl -X POST 127.0.0.1:8091/plugins/reload -d '{"name":"clock"}'
# 不带 name 就是整批重载
```

实测：`clock.json` 从上海改成 UTC，单插件重载后 `now` 输出 15:05 UTC；改回后输出 23:05 CST，无需重启引擎。

## 4. 一行命令拉起全部

新增 `hcq.sh`（唯一启动器；早期 `hcq_start.sh` 已并入并删除）：先起引擎服务组（8090 工具宿主 + 8091 引擎），再前台跑 `hcq_dev.sh`；Ctrl+C 一起停。

```bash
cd /home/wxh/robot
./hcq.sh
```

## 5. 当前结构

```
hcq_plugins/
  api.py      HostAPI（工具 / 事件钩子 / owner 记账）
  host.py     PluginHost（发现、拓扑加载、信任检查、单插件重载）
  paths.py    路径与配置读取（避免循环导入）
  trust.py    目录哈希登记表 + 命令行
  __init__.py 进程内单例

plugins_v2/
  clock/       时间服务 + now 工具，时区读配置
  sys_health/  依赖 clock，提供 uptime_report + on_turn_start 钩子
```

服务接口：`GET /plugins`、`POST /plugins/reload`（可带 `name`）。

## 6. 仍然没有的

- 钩子只接了 `on_turn_start` / `on_before_request`，`on_tool_calling` 还没开放；
- 信任是哈希比对，不是签名，能防误改不能防恶意替换（本地单用户场景够用）；
- 插件仍与宿主同进程，没有资源隔离；
- 配置依赖手动 reload，没有文件监听自动重载。
