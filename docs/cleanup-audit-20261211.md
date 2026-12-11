# 重复清理与单启动器收口（2026-12-11）

## 一、结论

- 日常只剩 **一个启动器**：`./hcq.sh`（start / stop / restart / status / logs / engine 透传）。
- 实时日志是启动器的固定行为，`--no-live` 已从 `hcq.sh` 与 `hcq_dev.sh` 中彻底删除，没有隐藏开关。
- 删除了旧备份包、散落 `.bak`、重复启动器、逐字节重复的下载文件、可再生的 `__pycache__`，共 **2,236,598 字节（约 2.24 MB / 2.13 MiB）**。
- 重新打了一份源码备份：`backups/hcq_source_latest.zip`（固定名，只保留最新一份，含 SHA256）。
- Windows 的 `Downloads` 目录里没有项目备份包，只有一张截图和 `desktop.ini`，未做删除。

## 二、启动器收口

| 文件 | 处置 | 说明 |
|---|---|---|
| `hcq.sh` | 新增，唯一入口 | 引擎 + 四端口一起启停；前台实时日志；Ctrl+C 两级回收 |
| `hcq_start.sh` | 删除 | 旧的一键启动器，功能并入 `hcq.sh` |
| `hcq_dev.sh` | 保留为内部实现 | 四端口启动/接管/回收；`--no-live` 参数与 `LIVE` 变量已删除 |
| `hcq_engine.sh` | 保留为内部实现 | 8090/8091；通过 `./hcq.sh engine ...` 透传插件命令 |

`hcq.sh` 的关键行为：

- `./hcq.sh` / `start`：先 `hcq_engine.sh start`，再 `hcq_dev.sh --no-forward`（不传 `--no-live`）。
- 起引擎后自动 `tail -F` 引擎 `toolhost.log` / `service.log`，前缀 `[engine]`。
- `stop`：`hcq_dev.sh --stop` 回收四端口，再 `hcq_engine.sh stop` 回收 8090/8091。
- `restart`：stop → 1 秒 → start。
- 如果四端口已在运行且无需接管（`hcq_dev.sh` 返回 0），启动器不会误杀正在运行的引擎。
- 传入 `--no-live` 会直接报错：实时日志固定开启。

## 三、删除清单（有证据的重复）

| 路径 | 大小 | 依据 |
|---|---:|---|
| `backups/ai.py.before-agent-runtime-20261129` | 151,926 B | 旧版本快照 |
| `backups/aup_role_20261117_234850/` | 281,289 B | 旧版本快照 |
| `backups/dz.py.before-agent-runtime-20261129` | 18,592 B | 旧版本快照 |
| `backups/hcq_dev.sh.before-20261203` | 12,285 B | 旧版本快照 |
| `backups/lc_integration_20261115_222105/` | 90,112 B | 旧版本快照 |
| `backups/models.json.20261203-official` | 4,516 B | 旧配置快照 |
| `backups/models.json.before-20261203` | 3,308 B | 旧配置快照 |
| `backups/tasks.before-agent-runtime-20261129/` | 106,223 B | 旧版本快照 |
| `dz.py.bak-engine` | 21,974 B | 打引擎补丁前的手工备份，当前 `dz.py` 已是最新 |
| `hcq_start.sh` | 601 B | 启动器功能重复 |
| `jm.py` | 3,322 B | 与 `plugins/jm_tool` 的 `download_jm_comic` 功能重复；插件为最新实现，CLI 删除（`XMKJ.txt` 条目同步移除） |
| `downloads/download` | 577 B | 与 `downloads/download_001049.html` SHA256 完全相同，保留后者 |
| `downloads/pdf-test.pdf` | 20,597 B | 与 `downloads/pdf-test_001015.pdf` SHA256 完全相同，保留后者 |
| `red_team_sandbox/patches/P-20261107-135816-...patch.txt` | 89 B | 与 135919 版逐字节相同，保留较新 |
| 各目录 `__pycache__/`（44 个） | 约 1.51 MB | 可再生字节码缓存，不属于源码 |

合计释放 **2,236,598 字节（约 2.13 MiB）**。删除日志：`workspace/cleanup-20261211.log`（`jm.py` 为清理后复检时补删）。

## 四、职责重复：改为一处实现

`dz.py` 里的 `_preprocess_alias()` 与 `alias_utils.preprocess_alias()` 是同一套别名解析逻辑，属于“功能重复、职责重复”。

处置：删除 `dz.py` 内的 914 字节实现，改为：

```python
from alias_utils import preprocess_alias as _preprocess_alias
```

现在别名解析只有 `alias_utils.py` 一处实现；`dz.py` 已通过 `py_compile`。

## 五、确认“不是重复、故意保留”的部分

| 对象 | 为什么保留 |
|---|---|
| `memory.py` + `memory_center.py` | 前者是 `memory.json` 存储层，后者是长期记忆统一出入口；是分层，不是重复 |
| `plugins/` + `plugins_v2/` | 前者是 78 个业务工具插件，后者是引擎侧 v2 插件宿主（clock/sys_health）；职责不同 |
| `ai.py` + `hcq_engine/` | 旧链路与新图引擎并存，正是 `off/shadow/on` 三档的切换基础 |
| `hcq_toolhost.py` + `admin.py` | 前者是跨进程 HTTP 桥，后者是工具注册表；一个传输层、一个业务层 |
| `backup_manifest.json` + `.meta.json` | 不是备份包，是 `plugins/system_ops/wj.py` 的备份清单缓存，删了会破坏备份工具 |
| `downloads/` 内的 mp3、`欧根亲王/` 等 | 用户素材，不是重复文件 |
| `secrets/` | 私钥/敏感配置，未纳入备份，也未删除 |

## 六、删除后复检

- 全项目逐字节扫描（排除 `venv310`、`.venv314`、`.git`、`node_modules`、`monitor`、`downloads`、`backups`、零字节文件）：**0 组有意义的重复文件**。
- 根目录及两级子目录：**0 个** `*.bak*` / `*.before*` / `*.orig`。
- `git status` 中仍有用户此前对 docs 的删除/修改，属于工作区现状，不是本轮产生的重复。

## 七、重新备份

- 文件：`backups/hcq_source_latest.zip`
- 大小 / 文件数 / SHA256：见同目录的 `.zip.json` 与 `.zip.sha256`（每次重建覆盖，始终只有最新一份）
- 校验文件：`backups/hcq_source_latest.zip.sha256`
- 元信息：`backups/hcq_source_latest.zip.json`

已用 `unzip -t` 验证无损坏，并确认包含 `hcq.sh`、`hcq_dev.sh`、`dz.py`、`alias_utils.py`、`hcq_engine/service.py`、`hcq_plugins/host.py`、`.env`、`models.json`、`config_center/settings.py`。

**排除项**：`venv310`、`.venv314`、`.git`、`secrets/`、`downloads/`、`monitor/data`、`monitor/bin`、`node_modules`、`workspace`（仅保留 `plugins` 与 `engine/plugin_trust.json`）、`*.log`、`__pycache__`。

`.env` 含 API Key，已打进本地备份；`secrets/`（私钥）刻意排除，避免备份包变成密钥包。

## 八、便携开源工具

根目录的 `open_source.py` 就是那个单文件工具（R23 终端版，14,635 B）：

- 刷新 README 结构 → `git add -A` → 禁止入库路径检查 → 大文件检查 → 密钥/敏感词正则扫描 → 生成中文 commit → commit → push（失败重试一次）。
- 支持 `--dry-run`、`--no-push`、`-m`、`--interactive`、`--no-clean`。
- 远端：GitHub 仓库 `wxh-91/hcq`（`origin`，SSH 方式）。仓库当前是 **public**。
- SSH 认证已用 BatchMode 方式验证，返回 `Hi wxh-91! You've successfully authenticated`。也就是说 **不需要密码**，key 本身可用（无口令或已由 ssh-agent 解锁）。
- “便携”体现在单文件、只依赖本机 git 与 Python 标准库，可直接拷到任何项目根目录用。

**已执行开源推送。**

- 先把 `.hcq_dev/`、`workspace/engine/checkpoints.db*`、`workspace/engine/*.jsonl`、`workspace/tool_ledger.jsonl`、`workspace/android_bridge/pending.json` 等运行态加入 `.gitignore`，避免把 PID、影子日志、运行账本推到 public 仓库。
- `open_source.py --dry-run` 扫描通过：126 个文件，无禁止路径、无大文件、无密钥命中。
- 正式执行 `open_source.py -m "chore: 收口单启动器并清理重复"`：本地提交成功，得到 commit `b042e76`。
- 第一次 push 失败，原因是 `main` 没有 upstream（`git push` 不知道推哪）；补了一次：
  `git push -u origin main`，结果 `64cbadf..b042e76  main -> main`，upstream 已绑定。
- 远端是 public 仓库 `wxh-91/hcq`；本次只提交源码/文档/测试，`.env`、`models.json`、`secrets/`、`backups/`、`downloads/` 均未入库。

以后改了代码，仍然用：

```
cd /home/wxh/robot
venv310/bin/python open_source.py --dry-run   # 先扫描，不 commit
venv310/bin/python open_source.py             # 提交并推送
```

如果 `--dry-run` 被敏感信息扫描拦下，按它打印的 `文件:行号` 处理后再跑；不要绕过扫描。
