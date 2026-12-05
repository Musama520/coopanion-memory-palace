# Coopanion Memory Palace (`v0.1.0-alpha`)

> **面向 Coopanion 的缓存友好型（Cache-Friendly）本地记忆宫殿与上下文瘦身插件**  
> 通过“请求前内存分块裁剪 + 本地 RAG 后置注入”，在不修改本地完整聊天记录的前提下，压低长对话 Token 消耗，同时把大模型 Prompt Cache 命中率锁死在 **98%–99%**。

⚠️ **当前状态：`v0.1.0-alpha` 纪念初版**  
核心链路已在真实长对话中跑通并完成单轮账单实盘验证，但仍处于早期迭代阶段：**目前尚未支持自动版本适配，仅适配 Coopanion `0.2.28`（兼容 `0.2.27`），软件更新后会覆盖补丁**，且尚未内置自动增量入库；后续会加上自动适配与一键重打补丁功能。欢迎试玩、提 Issue 或 PR。

---

## 实盘省流效果（Coopanion `0.2.28` + `qwen3.8-flash`）

很多传统 RAG 方案虽然压低了总 Token，但因为每轮滑动裁剪或中段注入记忆，破坏了大模型的 KV Cache 前缀，导致**“总 Token 少了，但缓存命中率暴跌，实际账单反而变贵”**。

本项目采用 **Postfix Injection（后置注入）+ Chunked Pruning（分块台阶裁剪）** 解决了这一问题。同会话真实 25 轮运行日志（`usage.jsonl`）对比如下：

| 方案阶段 | 单轮总输入 (`Prompt`) | Prompt Cache 命中率 | 等效全价计费 (`按缓存1折估算`) | 真实损耗对比 |
| --- | --- | --- | --- | --- |
| **原生全量（不裁剪）** | `~76,400` | `99.4%–99.7%` | `~7,940` | 基准线 |
| **旧版滑窗 + 前置 RAG** | `~40,500` | `81.4%–84.5%` | `~10,260` | **反向贵 ~29%**（缓存打穿） |
| **本项目（后置 + 分块裁剪）** | **`~43,500`** | **`98.8%–99.8%`** | **`~4,600`** | **真实账单减少 ~42%** |

*注：原生会话在无裁剪情况下很容易膨胀至 10 万+ Token，长对话场景下本项目可将上下文稳态锁死在 4.3 万–5.5 万区间，真实损耗降幅可达 **55%–65%+**。*

---

## 核心工作原理

本项目不是简单的“外挂搜索工具”，而是由三层机制协同工作：

1. **请求前内存拦截与分块裁剪（压低总量 + 锁死前缀）**
   - 严禁修改硬盘上的 `session-main.jsonl`，仅在发往 LLM 前拦截内存上下文；
   - 不采用“每聊 1 轮往前滑 1 轮”的滑窗，而是按 `recent_window_turns`（默认 `10`）+ `prune_chunk_size`（默认 `6`）台阶成批裁剪（满 16 轮一次性切掉最老 6 轮），确保相邻多轮上下文前缀字节级一致，同时严格保护 `function_call` / `function_call_output` 工具调用对不被截断。
2. **精准对话提取与本地 RAG 召回（切完不失忆）**
   - 自动过滤 `gaming.observation`、`snapshot` 等系统快照事件，仅针对真实用户消息触发本地检索；非对话帧保持 **0 次 Python 拉起**（<1ms 跳过）；
   - 仅在高相关性命中时，按字符预算（默认 `1500` 字符）精准注入相关历史记忆。
3. **后置注入（Postfix Injection，保住 99% 缓存）**
   - 将检索到的记忆片段贴在**保留的近期对话之后、最新一条提问之前**；
   - 即使每轮召回的记忆不同，前面数万字的“系统提示词 + 近期对话”依然 100% 命中 Prompt Cache。

---

## 使用前必读（三条重要限制）

### 1. 宿主版本限制（仅适配 Coopanion `0.2.28` / 兼容 `0.2.27`）
- 当前 `v0.1.0-alpha` **尚未支持自动版本适配**，补丁仅适配 **Coopanion `0.2.28`（兼容 `0.2.27`）**；
- **Coopanion 软件更新后会覆盖已打入的补丁**，且非适配版本切勿强行覆盖 `loop.ts`（需先检查 `git apply --check` 或核对 `loop.ts` 变更后手工移植）；
- 后续版本会加上**自动适配与一键重打补丁**功能。

### 2. QQ 桥接协议差异（原作者为 SnowCat）
- 本项目在原作者本地基于 **SnowCat** QQ 桥接环境开发与验证；
- **如果你使用的不是 SnowCat**（例如其他 OneBot / NapCat / 微信桥接），请勿直接硬套事件过滤规则。请先查看你本机的 `session-main.jsonl` 与最新 `transcript.jsonl`，核实真实对话事件类型（`event.type`）与系统快照标签，再相应调整 `memory_palace_hook.ts` 中的 `CHAT_EVENT_TYPES` 与 `phase2/adapter/normalizer.py`。
- 仓库内附带了 [`docs/AI_ADAPTATION_GUIDE.md`](docs/AI_ADAPTATION_GUIDE.md)，可直接喂给你的 AI 编程助手自动完成本机适配。

### 3. 私聊与群聊必须严格区分
- 当前 `v0.1.0-alpha` **仅针对单人私聊（Private Chat）设计并验证**，未内置多会话/群聊分区隔离；
- **如果你同时开启了群聊，切勿直接裸跑**：请在入库与 Hook 触发层二选一改造——要么**跳过群聊仅对私聊生效**，要么在索引元数据中增加 `chat_type` 与 `group_id / peer_id` 强隔离，**严禁将私聊记忆召回并注入到群聊中**。

---

## 快速开始

> **声明**：本项目为非官方社区外挂补丁，不附带 Coopanion 任何原生源码。操作前请务必备份你的 `loop.ts`。

1. **检查版本并备份原文件**
   - 确认 Coopanion 版本（已验证 `0.2.27` / `0.2.28`），手动备份 `resources/app/build/cortico/src/core/loop.ts`。
2. **校验并应用补丁**
   ```bash
   git apply --check patches/coopanion-context-hook.patch
   git apply patches/coopanion-context-hook.patch
   ```
3. **配置参数**
   - 复制 `config/hook-settings.example.json` 为本机 `hook-settings.json`（默认读取路径 `%LOCALAPPDATA%\Memory-Palace-Lite\phase2\config\hook-settings.json`，也可通过环境变量 `MP_P2_HOOK_CONFIG` 指定），填入你的 Python 绝对路径、仓库路径、索引路径与语料路径。
4. **构建本地历史索引**
   - 运行 `scripts/phase2/build_corpus.py` 与 `scripts/phase2/build_index.py`，将你的历史聊天记录只读入库并生成本地索引。
   - 可使用 `scripts/phase2/RAG-ON.cmd` / `scripts/phase2/RAG-OFF.cmd`（或 `scripts/phase2/toggle_rag.py`）热切换开关。
5. **重启并验收**
   - 手动重启 Coopanion，聊满一个分块周期后，使用 `scripts/check_cache_usage.ps1` 检查 `HitRate`、`Pruned` 与 `Eq_10pct`。

---

## Roadmap

- [x] 本地轻量中文检索 + 字符预算控制
- [x] 非对话/快照事件过滤，防 `gaming.observation` 截胡
- [x] 后置注入（Postfix Injection）+ 分块裁剪（Chunked Pruning）保 Prompt Cache
- [x] `always_prune` 常态裁剪解耦开关
- [ ] **定时/一键增量入库**（解决开启 `always_prune` 后当天超窗新对话的记忆盲区）
- [ ] **Coopanion 自动版本适配与更新后一键重打补丁功能**（解决软件更新覆盖补丁及跨版本行号漂移问题）
- [ ] **私聊 / 群聊原生分区隔离**
- [ ] 可选轻量本地 Embedding 混合检索

---

## License

[MIT License](LICENSE)
