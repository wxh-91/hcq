# HCQ 记忆分化审计（2026-12-06）

## 一句话结论

当前不是“一套记忆”，而是六套彼此不连通的存储：短期会话、长期字符串、情景日志、知识库、静态档案、butler 五表。它们各自能跑，但合起来回答不了“上次那个脚本/那次下载/现在还在不在”这类管家问题。

## 现状盘点

| 层 | 存储 | 生命周期 | 检索方式 | 主要问题 |
|---|---|---|---|---|
| 短期上下文 | `memory_center._conversations`（进程内 dict） | 重启即丢；最多 300 条；96000 token 触发压缩 | 直接拼进 prompt | 进程重启丢；压缩只看 token，不看重要性 |
| 长期记忆 | `memory.json` 的 `memories` | 30 天半衰期；`confidence<0.3` 休眠、`<0.1` fading、7 天后删除；最多 100 条 | 关键词子串，命中 `confidence+0.2` | 整段字符串，无实体/属性/时间；无来源；自我强化 |
| 情景记忆 | `episodic.log` JSONL | 每 15 轮落盘；只保留当天 | 只查当天 | 跨天经验直接消失 |
| 知识库 | `knowledge.db` 三表 | 长期 | `LIKE` | 与 memory.json 重复；写入靠“解决/修复”关键词 |
| 档案 | `profile.md` | 手工维护 | 全文塞 prompt | 静态，不会随对话更新 |
| Butler 库 | `workspace/butler.db` 五表 | 长期，带 `valid_from/valid_to` | SQL | 字段最完整，但未接 `MemoryCenter`，目前是第二套记忆 |

关键常量（以代码为准）：`DECAY_HALF_LIFE_DAYS=30`、`DORMANT_THRESHOLD=0.3`、`FORGET_THRESHOLD=0.1`、`CLEANUP_GRACE_DAYS=7`、`ACCESS_BOOST=0.2`、`INITIAL_CONFIDENCE=0.8`；`MAX_HISTORY=150`（实际上限 300）；`CONTEXT_COMPRESS_THRESHOLD=96000`；`MAX_MEMORY_RECORDS` 默认 100。

## 五个结构性缺陷

1. **没有统一时间线**：六套存储各自记时间，无法按“昨天/上周/那个任务”回放。
2. **没有结构化事实**：长期记忆是整段字符串，无法表达“下载目录=downloads”“脚本=xxx.py 且已完成”。
3. **没有冲突解决**：同一件事的新旧值不会互相失效；只有 butler `facts` 有 `valid_to`，旧库没有。
4. **没有证据链**：不记录“从哪句话/哪个文件/哪次操作得出”，命中强化会让旧记忆越用越“真”。
5. **没有任务/产物链接**：Agent 跑完的长任务、生成的文件、执行过的脚本没有进入记忆，所以“那个脚本搞定了没”答不上来。

## 开源方案对照（不整体搬迁）

| 项目 | 可借的点 | 不建议直接搬的原因 |
|---|---|---|
| Mem0（Apache-2.0） | 原子事实提取、实体链接、语义+BM25 混合检索 | 默认依赖向量库/外部服务，重 |
| Graphiti / Zep（Apache-2.0） | 双时间：事实何时为真 vs 何时被记录；新值关闭旧值 | 需要 Neo4j，部署重 |
| Letta / MemGPT（Apache-2.0） | working / recall / archival 分层，Agent 自管理 | 要 Postgres，改造面大 |
| MemoryOS（Apache-2.0） | 短/中/长三层 + 用户画像 + 热度更新 | 偏研究代码，工程化不足 |
| Memobase（Apache-2.0） | 用户画像式长期记忆 | 与现有 SQLite 栈不一致 |
| A-MEM（MIT） | Zettelkasten 式笔记链接 | 需要自建链接/检索层 |
| Cognee / HippoRAG | 图式多跳 | 对单用户本地管家过重 |

## 建议的落地顺序（骨架优先，不引入新服务）

**P0：统一存储**

- 以 `workspace/butler.db` 为唯一事实库；保留 `facts(entity, attribute, value, valid_from, valid_to, source, confidence)`。
- 新增 `episodes(id, ts, kind, summary, refs_json, salience)`，把 `episodic.log` 与关键事件并进来。
- `memory.json` 迁移为 `facts` 或 `episodes`；`knowledge.db` 的 preferences/solutions 映射到 facts / procedural。
- 旧文件先只读保留，迁移脚本幂等，失败可回滚。

**P1：双时间与冲突解决**

- 每条事实同时记 `valid_from/valid_to` 与 `recorded_at`。
- 新值写入时关闭同 entity+attribute 的旧值；回答“当时/现在”时按时间点查询。

**P2：检索**

- SQLite FTS5/BM25 做中文子串兜底；可选本地 embedding 做语义召回。
- 每轮注入设预算：按相关性、confidence、时间排序，最多 N 条 / M token。
- 中文先用 jieba 预分词或保持子串，不强行上向量。

**P3：写入网关**

- 不逐句写；按“主人显式记住 / 重复出现 / 任务完成 / 压缩巩固”触发。
- 压缩时写结构化 facts，不写整段字符串。
- 写入带 `source`（对话/文件/工具回执），便于追溯。

**P4：任务与产物**

- `task_links` 把 task、artifact、episode、fact 串起来。
- 任务结束时写一条 episode，引用产物路径/URL；回答“那个脚本”时先查 task_links。

## 与 Sentinel 的关系

Sentinel 的事件写入 `butler.db` 的 `events` 表，天然可以作为“环境情景”来源。建议后续把高 salience 事件（查杀、权限变化、异常前台）转成 `episodes`，让管家能回答“昨天为什么杀了那个 App”。

## 状态

本文是审计与方案，尚未改代码、尚未迁移数据。下一步先做 P0 的 schema 与迁移脚本，再谈检索。
