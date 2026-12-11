# HCQ Sentinel（哨兵）

移动端环境感知与进程守卫单元。定位不是第二个聊天入口，而是 HCQ 在手机上的
“感官 + 反射弧”：持续收集事件、在白箱里留下证据、按主人规则做低风险自动处置。

## 为什么叫 Sentinel

它不是“杀毒软件”，也不是“远程控制”。它只做三件事：

1. **看见**：通知、前台应用、使用时长、电量/网络、可选的进程快照。
2. **判断**：确定性规则（保护名单、关注名单、广告组件特征、频率/CPU 阈值）。
3. **处置**：通知、静音、冻结、停止；默认只观察，主人显式打开 `auto_kill` 才动手。

PC 侧这个包只做收件箱、审计和规则快照；真正有权限的动作永远在手机本地执行。
这样 PC 关机、断网时哨兵仍然工作，PC 也不能替它“远程杀人”。

## 能力阶梯（必须先承认 Android 的边界）

| 层级 | 拿到什么 | 能做什么 | 不能做什么 |
|---|---|---|---|
| L0 普通应用 | 通知监听、UsageStats、Accessibility、前台服务 | 看通知、看前台应用/使用事件、读 UI 树、提醒、`killBackgroundProcesses` 尽力而为 | 看不到别的进程 CPU/内存；不能可靠 `force-stop` 别人 |
| L1 Shizuku（ADB uid 2000） | `ps`/`top`/`dumpsys`/`am force-stop`/`pm suspend` | 真实进程表、停止/冻结应用、组件级处置 | 需要每次重启后启动 Shizuku（无线调试），除非有 root |
| L2 Root | `/proc`、`kill`、完整包管理 | 完整进程/内核视角、无感停止 | 设备必须已 root |
| L3 Device Owner | 设备策略、静默安装/ suspend | 企业级托管 | 不等于通用进程查杀 |

**结论**：没有 Shizuku/root 时，“时刻监听背后进程并自动查杀”只能做到
“通知 + 前台应用 + 尽力而为的后台清理”，不能承诺可靠。要真查杀，先把
Shizuku 作为前置条件；root 是可选加强。

## 权限清单

- `POST_NOTIFICATIONS`：前台服务常驻通知（Android 13+）。
- `FOREGROUND_SERVICE` + `FOREGROUND_SERVICE_SPECIAL_USE`：持续运行。
- `RECEIVE_BOOT_COMPLETED`：开机自启（厂商自启动还需手动放行）。
- `PACKAGE_USAGE_STATS`：设置里的“使用情况访问权限”。
- `BIND_NOTIFICATION_LISTENER_SERVICE`：通知使用权。
- `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`：电池优化白名单（引导用户授权）。
- `KILL_BACKGROUND_PROCESSES`：无特权时的尽力清理。
- `QUERY_ALL_PACKAGES`：包可见性（侧载可用；上架商店有政策风险）。
- Shizuku：安装 App、无线调试启动、授予本应用权限。

## 事件契约

手机 POST `http://<PC>:8098/events`：

```json
{
  "source": "mobile:hcq-core",
  "kind": "notification|foreground|process|heartbeat|action|boot|permission",
  "payload": {
    "package": "com.example",
    "title": "...",
    "text": "...",
    "cpu": 12.5,
    "battery": 78,
    "foreground": "com.example",
    "permissions": {"notification": true, "usage": true, "shizuku_installed": false, "root": false},
    "action": "force_stop",
    "result": "ok"
  }
}
```

PC 返回 `advice`，但手机本地规则优先；PC 不在线时手机把事件写本地
`files/sentinel/events.jsonl` 和待发队列，联网后补传。

## 前人经验（GitHub / 公开项目）

- [MobileClaw](https://github.com/ChenKuanSun/MobileClaw)：通知驱动、LLM 推理、
  人工确认、特权执行器分离。抄它的“通知是入口”和“执行进程隔离”，不抄“每件事都等人点”。
- [OpenClaw Android](https://docs.openclaw.ai/platforms/android)：前台服务保活、
  通知过滤/免打扰/限流。抄它的常驻与节流。
- [DroidRun / MobileRun](https://github.com/droidrun/mobilerun)：Accessibility tree
  做结构化 UI 理解。抄它的“白箱节点树”，不把截图视觉当唯一输入。
- [App Manager](https://github.com/MuntashirAkon/AppManager)：Shizuku/root 下
  强制停止、冻结、组件禁用、执行后回读状态。抄它的“动作要有回执”。
- [KillMyApps](https://github.com/dedeadend/KillMyApps)：Root/Shizuku 双引擎、
  软/深/杀手级别、屏幕关闭/定时触发。抄它的分级和冷却，不默认全杀。
- [TaskManager](https://github.com/RohitKushvaha01/TaskManager)：真实进程表、
  CPU/RAM。抄它的进程视图。
- [SuperFreezZ](https://gitlab.com/SuperFreezZ/SuperFreezZ)：冻结比反复杀更省电，
  但解冻有 1–3 秒代价。抄“冻结优先于杀死”。
- [Shizuku](https://github.com/RikkaApps/Shizuku)：无 root 的 ADB 权限桥。

## 广告组件处置经验

不要一上来杀宿主 App。顺序应是：

1. `dumpsys package <pkg>` / AppManager 组件页找广告 Activity/Service/Receiver；
2. `pm disable-user --user 0 <component>` 只禁用广告组件（可逆、可回滚）；
3. 仍然后台唤醒，再 `pm suspend <pkg>` 冻结；
4. 最后才 `am force-stop <pkg>`；频繁杀死会触发链式拉起，反而更耗电。

HCQ 已有的 `android_bridge` 就是按“证据 → 动作 → 回读状态”做的，可直接复用其
`package_evidence` / `package_action` 思路。

## 运行

```bash
cd /home/wxh/robot
HCQ_SENTINEL_TOKEN='change-me' ./venv310/bin/python -m plugins.core_utils.sentinel.server
```

或用启动器：

```bash
sh ops/start_sentinel.sh
```

默认 `0.0.0.0:8098`；只在本机调试可设 `HCQ_SENTINEL_HOST=127.0.0.1`。
`HCQ_SENTINEL_WATCHLIST=com.foo,com.bar` 可先给关注名单。
日志写到 `logs/sentinel.log`。

## Android 侧落地（2026-12-06）

源码在 `D:\dsh-custom\deliverables\dsh-mobile-app`，包名 `com.hcq.core`。

- `android/src/com/hcq/core/sentinel/`：
  - `SentinelConfig`：`enabled / gateway_base / server_base / token / auto_kill / watchlist`。
  - `SentinelEventStore`：`files/sentinel/events.jsonl`，2MB 轮转。
  - `SentinelApi`：`files/sentinel/outbox.jsonl`，最多 500 条，失败保留补传。
  - `SentinelRuntime`：统一 `ingest()`，写证据、入 outbox、跑本地规则、刷新通知。
  - `UsageWatcher`：`UsageStatsManager` 取前台应用；`AppOps` 检查使用情况权限。
  - `ProcessGuard`：保护名单/关注名单/10 分钟冷却；root 下 `su -c am force-stop`，
    无 root 时 `killBackgroundProcesses` 尽力而为。
  - `NotificationCollector`：`NotificationListenerService`，取包名/标题/正文/分类。
  - `SentinelService`：前台服务，30s 心跳 + 前台变化 + outbox flush，`START_STICKY`。
  - `BootReceiver`：`BOOT_COMPLETED` 启动服务。
- `AndroidManifest.xml` 已声明：`POST_NOTIFICATIONS`、`FOREGROUND_SERVICE`、
  `FOREGROUND_SERVICE_SPECIAL_USE`、`RECEIVE_BOOT_COMPLETED`、`PACKAGE_USAGE_STATS`、
  `KILL_BACKGROUND_PROCESSES`、`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`、
  `QUERY_ALL_PACKAGES`；Service 为 `specialUse`，通知监听与开机接收器已注册。
- `MainActivity` 只在启动时调 `SentinelService.start()`、请求通知权限、把 UDP 发现的
  网关写入 `SentinelConfig`；`www/index.html` 未动。
- 构建：`bash android/build.sh`；产物 `dist/hcq-core.apk`（2026-12-06 22:37，66506B，
  versionCode 3 / 2.1-sentinel）。
- 无 UI 配置入口（调试期）：
  ```bash
  adb shell am start -n com.hcq.core/.MainActivity \
    --ez hcq_sentinel_auto_kill true \
    --es hcq_sentinel_watchlist "com.example.adapp" \
    --es hcq_sentinel_server_base "http://192.168.1.10:8098" \
    --es hcq_sentinel_token "change-me"
  ```
  也可以只传 `hcq_sentinel_auto_kill` / `hcq_sentinel_watchlist`，其余沿用上次值。

### 装到手机后的手动授权

1. 安装 `dist/hcq-core.apk`，打开一次，允许通知。
2. 设置 → 通知 → 通知使用权 → 勾选 HCQ Core。
3. 设置 → 应用 → 特殊权限 → 使用情况访问 → 允许 HCQ Core。
4. 电池优化 → 不优化 HCQ Core；厂商自启动/后台运行 → 允许。
5. 需要可靠查杀时再装 Shizuku，用无线调试启动并授权；当前 `ProcessGuard` 尚未接
   Shizuku API，只有 root 直杀和无 root 尽力清理两条路。

## 当前边界

- 这个包不替代 `android_bridge`；后者是 PC 经 ADB 的有权执行通道，Sentinel 是
  手机本地常驻感知通道。
- `ProcessGuard` 默认 `auto_kill=false`，只记录；打开后也只对关注名单包生效，
  保护名单/系统前缀永不自动杀，同一包 10 分钟冷却。
- 没有 Shizuku/root 时，“自动查杀”只能承诺 `killBackgroundProcesses` 的尽力而为，
  不能承诺可靠 `force-stop`；这是 Android 权限模型，不是代码没写。
- 前端不动：事件面板/权限引导/设置页等新 UI 等主人给新前端项目后再接。
- PC 收件箱默认 8098，尚未纳入 `hcq_dev.sh` 四端口管理；需要时常驻启动。
