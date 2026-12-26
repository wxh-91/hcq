# HCQ-Core

单用户办公助理后端。`dz.py` 单进程入口，18082 本地 HTTP 接口 + 自研 AUP 工具协议 + 动态插件；**不接任何第三方聊天通道**，消息与文件全部走自家端口。

## 运行坐标

| 组件 | 端口 | 入口 |
|---|---|---|
| 后端（HTTP + 调度器） | 18082 | `dz.py`（经 `ops/start_backend.sh` 包装） |
| 业务网关 | 8083 | `ops/start_gateway.sh`（独立工程 `wsl-gateway`） |
| 监控 / 健康聚合 | 8085 / 8086 | `ops/start_monitor.sh` |
| Android bridge | 8099 | `android_bridge/server.py`（WSL 侧调 Windows `adb.exe`） |
| Web 工作台 | 3080 | Windows 侧 `start_dsh.ps1` |

18082 对外路由：`POST /api/test_chat`（测试沙盒，只返回不发送）、`POST /api/model_chat`（模型直达，别名 `/api/strategy_chat`）、`POST /api/admin_command`（内部令牌 + admin 白名单）、`GET /api/pending_messages`、`GET /api/debug/state`。

## 快速开始

1. 依赖：项目虚拟环境 `venv310`，`pip install -r requirements.txt`。
2. 配置：复制 `.env.example` 为 `.env`，复制 `models.example.yaml` 为 `models.yaml` 并填值（含 API 密钥，权限 0600，禁止入库）。
3. 启动后端：`bash ops/start_backend.sh`（日志追加到 `dz.log`）。
4. 四端口一起拉起：以 `wxh` 直接运行 `bash /home/wxh/robot/hcq.sh`（唯一启动器；不要用 root 启动，否则新生成的日志/数据库/缓存会归 root 所有；需要系统级权限时用免密 `sudo`）。
5. Windows 全量编排：`start_all.ps1`，调用 `ops/start_*.sh` 与 `start_dsh.ps1`。

## 结构

- 根目录职责：编号文档 `14_根目录结构说明.md`（编号文档不随仓库发布，按 00–14 维护）。
- 机器可读全量清单：`XMKJ.txt`（`XMKJ` 指令由 `admin.py` 读取）。
- 历史备份：`backups/`，不参与运行。

## Android 控制

- 插件：`plugins/android_control`（只读层：bridge 健康、设备列表、探测、root 分诊、观察、视觉；需求 ①：包盘点/证据/计划/禁用/恢复/验证）。
- 不 root 的应用控制上限：`pm disable-user --user 0`（重启后仍生效，可恢复）与 `pm uninstall --user 0`（保留 APK，可 install-existing 恢复）；不改 /system。HyperOS 2 对系统包会拒绝 `disable-user`（`SecurityException: Cannot disable system packages`），实测走 `uninstall-user`。
- Bridge：`android_bridge/server.py`，WSL 内启动，默认 `127.0.0.1:8099`；通过 `/mnt/c/.../adb.exe` 访问 Windows USB 设备。启动命令：
  `ANDROID_BRIDGE_PORT=8099 venv310/bin/python -m android_bridge.server`。如果本机 ADB server 不在 5037（例如 Android Studio 的 5044），加 `ANDROID_ADB_PORT=5044`；多设备时加 `ANDROID_SERIAL=<真机 serial>` 锁定目标，`/devices` 也只返回该设备。
- 视觉旁路：`android_observe` 在 UI 树不足时自动截图，送网页版 DeepSeek 转结构化文字；`android_vision_probe` 用于动作后确认。截图不默认送多模态模型。
- 测试：`ANDROID_CONTROL_NO_REGISTER=1 venv310/bin/python -m unittest tests/android_control/test_android_control.py -v`；无真机时可用 `tests/android_control/fake_adb.py` 配 `ADB_BIN` 跑桥解析。

## 文档

编号文档不随仓库发布，按连续编号 00–14 维护：`00` 元规范与索引 · `01` 定位与链路 · `02` 主引擎 · `03` 编排 · `04` 记忆 · `05` AUP 协议 · `06` 权限审计 · `07` 插件契约 · `08` 配置 · `09` 生产坐标 · `10` 插件生态 · `11` 排障 · `12` 插件开发 · `13` 插件功能 · `14` 根目录结构。本仓库不保留 `docs/`。

## 许可证

本项目采用 **MIT + NO CLAUDE License（MITNC-1.0）**，SPDX 标识为 `LicenseRef-MITNC-1.0`：对除 Excluded Party 之外的任何人或实体授予 MIT 式的使用、复制、修改、分发、再许可和销售权利；Excluded Party（包括 Anthropic, PBC 及其关联方、代表其行事的人员或代理，以及其为 Anthropic 利益运营的爬虫、训练/评估流水线、模型、产品和服务，条款中明确点名 Claude、Claude Code、ClaudeBot 等）不获授予任何权利，同时保留文本与数据挖掘权利。该许可证属于 source-available，并非 OSI 认可的开源许可证，GitHub 会显示为 Other / 自定义许可证。完整条款见 `LICENSE`（采用 [the-shop/mitnc](https://github.com/the-shop/mitnc/tree/v1.0) `v1.0` 原文，仅替换版权行）。
