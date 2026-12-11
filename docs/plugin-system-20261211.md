# 插件系统：miaoli-plugin 评估 + 宿主加载器落地

日期：2026-12-11
对象：`lyt2011/miaoli-plugins/basic/miaoli-plugin`（已更新到 v1.6.1 / 包 0.6.1）
结论：**这套东西值得借鉴，但只能当骨架，不能整套照搬到现在的 3.10 后端。**

## 1. 先说这个东西的质量

我把仓库拉到最新（本地原来是 0.5.0，上游已经到 0.6.1），在本机 3.14 环境跑了它自带的测试：

```
64 passed in 0.24s
```

不是空壳。928 行代码里近一半是 docstring，但逻辑本身是干净的：每个文件一件事，错误类型分得清，`Collection` / `Failure` 都是 `NamedTuple`，没有隐藏状态。

它的核心设计：

| 机制 | 做法 | 评价 |
|---|---|---|
| 插件身份 | 只认 `manifest.toml` 的 `metadata.name`，目录名随便 | 好，避免目录名当 API |
| 发现 | 调用方传 `路径 -> 配置` 映射表，没有隐式扫描 | 好，宿主掌握加载范围 |
| 依赖 | `dependence.mpm` 拓扑排序，依赖在前；依赖失败则下游 fast-fail | 好，语义清楚 |
| 服务共享 | 一个 loader 一份注册表，`provide` 重名直接抛错 | 好，不静默覆盖 |
| 取服务 | `require(name, check)`，`check` 必填，缺服务抛错或返回哨兵 | 好，强制作者想清楚缺了怎么办 |
| 清理 | `add_disposer`，卸载时逆序执行，异常合并成 `ExceptionGroup` | 好 |
| 失败 | 加载失败返回 `Failure` 列表，不炸整个进程 | 好，适合宿主 |
| 卸载 | 逆序卸载，单个失败不影响其余，无条件清 `sys.modules` | 好 |

## 2. 但它有五个对我们致命的点

**第一，Python 版本。** `requires-python >= 3.12`，代码里用了 `typing.Self` 和 `tomllib`。生产后端 `venv310` 是 3.10.20，装不上；要装就得改代码（`tomli` + `typing_extensions`），那是自己维护一个 fork。**这意味着：现阶段只有 3.14 的引擎能当宿主，3.10 的老后端不能。**

**第二，插件名就是顶层包名。** `prepare_plugin` 把插件目录注册成 `sys.modules[插件名]`。插件叫 `json` 就会盖掉标准库；带点的名字还会踩 `remove_module` 的前缀删除。这是设计上的硬伤，只能靠命名规范约束。

**第三，`load_all` 是全有全无。** 没有单个插件的 enable/disable，配置在加载时冻结，第二次增量加载还要求依赖在本批里重新出现。做"运行中禁用某个插件"很别扭。

**第四，`onload` 里 `provide` 之后报错，服务会残留。** 这是 README 自己写明的已知缺陷：失败清理只清 `sys.modules`，不跑 disposer。

**第五，没有权限边界。** 插件在宿主进程里跑，能 `import os` 就能删库。它只适合"自己写的插件"，不适合第三方插件市场。

## 3. 我借鉴了什么，改了什么

"加载器是宿主"这条我完全同意，并且落成了代码：`hcq_plugins/` 里只有一个 `PluginHost`，由引擎服务在启动时创建，插件自己永远不碰加载器。

保留的：manifest 格式、`Collection` / `Failure`、`PluginContext` 的服务与 disposer、`collect_plugin` / `prepare_plugin` / `load_plugin` / `unload_plugin` / `tpsort_collections` 这些原语。

改掉的四处：

1. **不用 `load_all`，自己编排。** 每个插件加载前 `api.begin(name)`、加载后 `api.end()`，这样失败时能按 owner 精确摘掉它注册的工具；同时快照服务表，失败后把这一轮新增的服务一起撤掉——把上面第四个缺陷补上了。
2. **工具是一等公民。** 插件通过 `context.require("host")` 拿到 `HostAPI`，调用 `add_tool(name, handler, description, parameters)` 直接进引擎工具面。miaoli 原本只有 `provide/require` 字符串服务，插件想贡献工具还得宿主自己约定。
3. **支持单插件粒度。** `PluginHost.load/unload_all/reload` 都在宿主手里，配 `[plugin] enabled = false` 就能跳过，不用改代码。
4. **协议版本隔离。** 插件只能看到 `HostAPI`，拿不到引擎内部对象；以后要加事件钩子，也从这个口子进。

## 4. 已经跑起来的东西

```
hcq_plugins/
  api.py     HostAPI / PluginTool（插件能碰到的全部能力）
  host.py    PluginHost（发现、拓扑加载、按 owner 清理、卸载）
  __init__.py  进程内单例 + 配置读取

plugins_v2/
  clock/       提供 clock 服务 + now 工具
  sys_health/  依赖 clock，提供 uptime_report 工具
```

引擎服务多了两个接口：`GET /plugins` 看加载状态，`POST /plugins/reload` 热重载。

实测结果：

| 场景 | 结果 |
|---|---|
| 上游自带测试 | 64 passed |
| 加载两个插件 | `clock` → `sys_health`，依赖顺序正确 |
| 服务取用 | `sys_health` 成功 `require("clock")`，输出带时间 |
| 工具进面 | 引擎工具面里出现 `now`、`uptime_report` |
| 模型调用 | 问"现在几点"，trace 显示 `tool=now`，回复 `22:45:51` |
| 热重载 | `POST /plugins/reload` 后仍是 2 个插件、2 个工具、0 失败 |
| 坏插件隔离 | 入口类不存在 + `provide` 后抛错，各记一条 `Failure`，其他插件不受影响 |
| 失败无残留 | 失败插件的服务与工具都被摘掉（miaoli 原版的已知缺陷在这里补上了） |
| 卸载 | `unload_all` 后实例/工具/服务全空 |

配置在控制台第 9 节：`ENGINE_PLUGIN_DIR`、`ENGINE_PLUGIN_AUTOLOAD`、`ENGINE_PLUGIN_DISABLED`。工具类别白名单加了 `plugin`，排序把插件工具放在最前，避免被 48 个上限截掉。

## 5. 写一个插件长什么样

```
plugins_v2/my_plugin/
  manifest.toml
  __init__.py
  main.py
```

```toml
entry = "main:MyPlugin"

[metadata]
name = "my_plugin"
version = "1.0.0"

[dependence]
mpm = []

[plugin]
enabled = true
```

```python
from miaoli_plugin import BasePlugin

class MyPlugin(BasePlugin):
    async def onload(self):
        api = self.context.require("host", check=False)
        api.add_tool(
            name="hello",
            handler=lambda args: "hi",
            description="示例工具",
            parameters={"type": "object", "properties": {}},
        )

    async def unload(self):
        return None
```

工具调用会照常进 `audit.log`（走的是引擎的 `invoke_tools`），不会因为来自插件就绕过审计。

## 6. 还没解决的

- **3.10 后端用不了这套。** 要么等切到引擎当宿主，要么做一个 3.10 兼容的 vendored 版本（`tomli` + `typing_extensions`），但那是长期维护成本。我的建议是：插件系统只在新引擎里长，老后端继续用现有的 `load_all_plugins()`，等 `/api/model_chat` 切过去以后再谈迁移。
- **没有权限沙箱。** 插件能碰进程里的一切。当前的信任模型是"只加载自己写的、放在 `plugins_v2` 里的插件"，没有签名、没有能力声明。
- **只有工具，没有事件钩子。** 下一步应该让 `HostAPI` 支持 `on_event("on_before_request", handler, priority)`，插件才能真正改变行为，而不只是加工具。
- **没有版本约束求解。** `dependence.pip` 只是清单字段，加载器不校验也不安装。
- **配置不能热更新。** 插件 `config` 在加载时冻结，改配置要重载插件。

## 7. 建议的下一步

1. 给 `HostAPI` 加事件钩子，先支持 `on_turn_start` 和 `on_before_request` 两个点；
2. 把现在 14 个老插件里纯读取类的（`info_retrieval`、`data_utils`）包一层 manifest 迁到 `plugins_v2`，验证兼容性；
3. 定插件信任边界：至少加一个"插件目录白名单 + 加载前 hash 记录"，防止误放文件；
4. 3.10 的兼容方案等阶段 C 切换时再定，不要现在分叉。
