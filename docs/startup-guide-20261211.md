# 服务全停后，怎么在电脑上重新拉起

环境：Windows + WSL（Ubuntu），项目 `/home/wxh/robot`。
两个 Python：`venv310`（3.10，主后端）、`.venv314`（3.14，图引擎）。

**只有一个启动器：`./hcq.sh`。** 不再使用 `hcq_start.sh`（已删除）。

## 一、最短流程（照这个敲）

1. 打开 **Windows Terminal**，新建一个 **Ubuntu** 标签；或打开 PowerShell 执行：

   ```
   wsl -d Ubuntu -u root
   ```

   用 root 是因为 `hcq_dev.sh` 要求 root 才能接管 8082/8083 端口。

2. 进项目目录：

   ```
   cd /home/wxh/robot
   ```

3. 一条命令拉起全部：

   ```
   ./hcq.sh
   ```

   它按顺序做三件事：

   - 起引擎服务组：8090 工具宿主 + 8091 图引擎；
   - 起主后端：8082 后端、8083 网关、8085/8086 监控；
   - 前台实时打印四端口日志 + 引擎 `[engine]` 日志。

   **这个终端窗口要一直开着。** 这个 WSL 发行版会在终端会话结束时回收它的全部子进程，`nohup`/`setsid`/tmux 都拦不住。

4. 看到四端口表格（8082/8083/8085/8086 都 `LISTEN`）和 `已进入前台驻留`，就算起来了。浏览器打开：

   ```
   http://localhost:8083
   ```

5. 停止：在这个窗口按 **Ctrl+C**；或在另一个终端执行：

   ```
   ./hcq.sh stop
   ```

   Ctrl+C 会先回收四端口托管进程，再回收 8090/8091。

## 二、体检与看日志

另开一个 Ubuntu 终端：

```
cd /home/wxh/robot
./hcq.sh status     # 四端口 + 8090/8091 + 两边 /health
./hcq.sh logs       # 最近日志，不驻留
```

`status` 里应看到 `toolhost UP`、`engine UP`，以及：

```
{"ok": true, "tools": 78}
{"ok": true, "mode": "off", ...}
```

## 三、重启

```
./hcq.sh restart
```

等价于 `stop` → 等 1 秒 → `start`。日常改完 `config_center/settings.py` 用这个。

## 四、进虚拟环境

`~/.bashrc` 里已经有别名，新开终端直接敲：

```
venv310     # 主后端 (3.10)
venv314     # 图引擎 (3.14)
```

提示符出现 `(venv310)` / `(.venv314)` 即成功。不需要记 `source .../activate` 的长路径。

## 五、切换引擎模式

改 `config_center/settings.py` 第 8 节（控制台唯一入口）：

```
ENGINE_MODE = "off"      # 只用旧 ai.py
ENGINE_MODE = "shadow"   # 旧链路返回，影子跑引擎并记 workspace/engine/shadow.jsonl
ENGINE_MODE = "on"       # 引擎接管，失败自动回落旧链路
```

改完 `./hcq.sh restart`。临时试跑不改文件：

```
HCQ_ENGINE_MODE=shadow ./hcq.sh
```

## 六、插件

全部从启动器透传，不再单记 `hcq_engine.sh`：

```
./hcq.sh engine plugins-trust
./hcq.sh engine plugins-approve all
./hcq.sh engine plugins-list
./hcq.sh engine plugins-reload clock
```

插件配置：`workspace/plugins/<插件名>.json`，改完 reload 对应插件即可，不用重启。

## 七、端口与进程归属

| 端口 | 服务 | 由谁拉起 |
|---|---|---|
| 8082 | 主后端（dz.py） | `./hcq.sh` |
| 8083 | 网关（OpenAI 兼容） | `./hcq.sh` |
| 8085 / 8086 | 监控 / 健康聚合 | `./hcq.sh` |
| 8090 | 旧工具宿主（78 工具） | `./hcq.sh` |
| 8091 | 图引擎 | `./hcq.sh` |

## 八、常见问题

**端口被占 / 起不来**：先 `./hcq.sh stop`，确认 `./hcq.sh status` 全 DOWN，再 `./hcq.sh`。

**关掉终端服务就没了**：正常现象，见第一节第 3 步；保持窗口开着。

**on 模式回复像旧版**：看 `dz.log` 有没有 `[engine] on 调用失败，回落旧链路`，多半是 8091 没起，`./hcq.sh status` 确认。

**插件没加载**：`./hcq.sh engine plugins-trust` 看是否“未登记/哈希不一致”，`plugins-approve` 后 `plugins-reload`。

**改了 settings.py 不生效**：控制台是启动时读取，`./hcq.sh restart`；插件配置除外，reload 即可。

**实时日志能不能关**：不能。启动器固定实时日志，没有 `--no-live` 这个开关。
