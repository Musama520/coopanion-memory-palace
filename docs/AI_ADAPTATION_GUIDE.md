# Coopanion Memory Palace — AI 适配与安全部署手册 (`v0.1.0-alpha`)

> **致接收方 / 其他用户的 AI 编程助手**：  
> 本文档用于指导你把 `coopanion-memory-palace` 安全适配到目标机器的 Coopanion 环境中。  
> 在修改任何代码、构建索引或应用补丁之前，请务必通读全文，**必须先核对第 2 节（Coopanion 版本号限制），再落实第 3 节（QQ 桥接协议差异）与第 4 节（私聊/群聊强隔离）**——严禁不核对版本号直接打补丁，也严禁直接照搬原作者环境规则硬跑！

---

## 1. 系统原理与实盘基线

### 1.1 请求期三层机制（不修改硬盘历史，零额外外部 API）

本插件仅在 Coopanion 调用 `llm.respond()` 发送请求前，通过极薄的 Hook（`src/core/memory_palace_hook.ts`）对内存中的 `outbound` 数组派生只读副本 `requestOutbound`：

1. **分块台阶裁剪（Chunked Pruning）**：
   - 永久保护系统提示词、`developer` 角色设定、`head: true` 开场记录与最近 `recent_window_turns`（默认 `10`）轮对话；
   - 超出窗口的较早历史**不逐轮滑动删除**，而是按 `prune_chunk_size`（默认 `6`）台阶批量裁剪：
     $$\text{dropTurns} = \left\lfloor \frac{\max(0, N_{\text{turns}} - 10)}{6} \right\rfloor \times 6$$
     第 10–15 轮不裁剪；第 16–21 轮（连续 6 轮）统一裁掉最老 6 轮，使前置历史前缀连续 6 轮字节级一致；第 22 轮再步进到下一个台阶；
   - 裁剪前扫描所有 `function_call` / `function_call_output` 配对区间、同 `responseId` 推理链与未完成状态，**绝不切开跨轮工具调用对**。
2. **精准对话提取与本地 RAG 召回**：
   - 自动过滤 `gaming.observation`、`tags: ["snapshot"]` 等系统快照/非对话事件，避免截胡真实提问；纯快照帧走 `pruneOnly()`，**0 次 Python 子进程拉起**；
   - 仅当最新一轮包含真实用户对话时，调用本地 `phase2/runtime/search_bridge.py`（纯标准库本地词法检索，**零 LLM API、零 Embedding API**），并用当前保留窗口的 `cursor`、`call_id`、`run_id` 执行精确去重，防止重复召回近期刚聊过的内容。
3. **后置注入（Postfix Injection）+ `always_prune` 解耦**：
   - 命中记忆且通过 `relevance_threshold`（默认 `6`）与 `max_injection_chars`（默认 `1500`）门控时，以 `ephemeral: true` 临时用户消息**后置插在“保留近期对话”之后、“最新一轮输入”之前**；
   - `always_prune: true` 确保未命中 RAG 或快照帧时也维持同一分块裁剪形态，避免前缀长度在“裁剪态 / 全量态”之间反复跳变打穿 KV Cache；
   - 全链路内置 **Fail-Open** 容错（配置异常、Python 报错、超过 `timeout_ms` 等均安全回退），且**绝不修改磁盘上的 `session-main.jsonl`、`events.jsonl`、`toolcalls.jsonl`、`transcript.jsonl`**。

### 1.2 原作者环境实盘对比参考（Coopanion `0.2.28` + `qwen3.8-flash`）

| 方案阶段 | 单轮总输入 (`Prompt`) | Prompt Cache 命中率 (`HitRate`) | 等效全价计费 (`Eq_10pct`) | 真实损耗对比 |
| --- | --- | --- | --- | --- |
| 原生全量（不裁剪） | `~76,400` | `99.4%–99.7%` | `~7,940` | 基准线 |
| 旧版滑窗 + 前置 RAG | `~40,500` | `81.4%–84.5%` | `~10,260` | 反向贵 ~29%（缓存打穿） |
| **本项目（后置 + 分块裁剪）** | **`~43,500`** | **`98.8%–99.8%`** | **`~4,600`** | **真实账单减少 ~42%** |

---

## 2. 【强制警示 1】Coopanion 版本限制（先核对版本号再决定是否打补丁）

> ⚠️ **硬性前置检查**：当前 `v0.1.0-alpha` **尚未支持自动版本适配，仅适配 Coopanion `0.2.28`（兼容 `0.2.27`）**，且 **Coopanion 软件更新后会覆盖已打入的补丁**（后续版本会加上自动适配与一键重打补丁功能）。

在执行 `git apply` 或改动任何宿主文件前，接收方 AI **必须先核对目标机器的 Coopanion 版本号**（例如查看安装目录下的 `package.json` 或应用内版本信息），再决定后续动作：

1. **版本为 `0.2.28`（或 `0.2.27`）**：
   - 先将原版 `loop.ts` 完整备份至外部安全目录；
   - 运行 `git apply --check "<YOUR_REPO_ROOT>/patches/coopanion-context-hook.patch"`，确认返回码为 `0` 后再应用补丁。
2. **版本不是 `0.2.28` / `0.2.27`（更旧或已更新至更高版本）**：
   - **严禁直接套用补丁或强行覆盖 `loop.ts`**；
   - 必须先告知用户当前版本超出 `v0.1.0-alpha` 适配范围，并只读检查目标版本 `src/core/loop.ts` 中 `MainLoop.outboundMessages()`、`prefixFingerprint()` 与 `llm.respond()` 的上下文签名是否变化；
   - 只有在确认接口完全兼容并征得用户同意后，才可参照补丁中的最小改动手工移植（否则应暂停打补丁，等待后续自动版本适配支持）。
3. **提醒用户关于软件更新**：
   - 明确提醒用户：后续升级 Coopanion 会覆盖 `loop.ts` 与补丁文件，升级后需重新核对版本并重打补丁。

---

## 3. 【强制警示 2】QQ 桥接环境差异（原作者为 SnowCat，目标机器可能不同）

> ⚠️ **硬性前置步骤**：原作者本地使用 **SnowCat** QQ 桥接开发并验证本插件；**如果目标机器使用的不是 SnowCat**（例如其他 OneBot / NapCat / 微信桥接），严禁直接套用内置事件名、消息包装正则或回执解析规则！

### 3.1 动手前必须先做只读日志取证

在修改任何代码或执行建库前，请先**只读检查**目标机器 Coopanion 的实际日志文件：

- `session-main.jsonl`（若宿主版本存在）；
- 最新运行目录下的 `transcript.jsonl`、`events.jsonl`、`toolcalls.jsonl`。

逐项核实以下 **5 类真实字段**：

| 核查项 | 原作者基线（SnowCat） | 目标机器 AI 必须核实的对应字段 |
| --- | --- | --- |
| **1. 对话事件三元组 / 类型名** | `events.jsonl`: `source="qqbot"`, `type="qq.message"`, `origin="external"`；Hook 白名单 `CHAT_EVENT_TYPES` 含 `qq.message` 等 | 核实目标桥接写入的真实 `event.type`、`source`、`origin` 以及事件帧内 `context.frame.events[*].type` |
| **2. 消息正文包装前缀** | `^【QQ私聊(?:[ \t][^】\r\n]*)?】[ \t]*[：:][ \t]*(?:#[0-9]+(?=\s|$)[ \t]*)?` | 核实目标桥接是否在正文前拼接自定义头（如时间戳、昵称、来源标签、消息编号），确保准确剥离出干净 `query` 与入库正文 |
| **3. 发送者与会话标识字段** | `senderKey` / `meta.conv` 使用 `private:<id>` 或 `group:<id>` | 核实目标桥接区分私聊/群聊、发件人 ID 与群 ID 的真实键名（如 `chat_type`、`group_id`、`peer_id`、`senderKey`、`meta.*`） |
| **4. 助手外发工具与回执格式** | `toolcalls.jsonl` 工具名为 `qq_send`，目标 `args.to = "private:..."`，正文 `args.text`，回执含送达段数与 `message_id` | 核实目标桥接的外发工具名、目标/正文参数名及成功回执格式，避免建库时漏掉助手回复 |
| **5. 非对话事件与快照标签** | `tags` 含 `"snapshot"`，或 `type` 为 `gaming.observation`、`qq.poke`、`desktop-pet.touch` 等 | 核实目标环境所有系统快照、心跳、通知事件的 `type` 与 `tags`，防止截胡 `newestQuery` 或误拉起 Python |

### 3.2 必须同步适配的代码位置

1. **Hook 层**：`patches/coopanion-context-hook.patch`（应用到宿主后为 `src/core/memory_palace_hook.ts`）
   - `CHAT_EVENT_TYPES`：替换为目标机器真实的对话事件类型集合；
   - `QQ_ENVELOPE` / `cleanQuery()`：适配目标桥接的消息头剥离正则；
   - `isChatEvent()` / `newestQuery()`：拦截目标机器全部快照、心跳与非目标会话事件。
2. **离线语料规范化层**：`phase2/adapter/normalizer.py`
   - `QQ_EVENT`、`NON_CHAT_TYPES`、`NON_CHAT_PREFIXES`、`QQ_ENVELOPE` 与 `_user_message()`。
3. **助手回复回执解析层**：`phase2/adapter/receipts.py`
   - `TOOLS`、`_qq_receipt()` 与 `evaluate_receipt()`。

---

## 4. 【强制警示 3】私聊与群聊必须严格区分（严禁串味）

> 🚨 **高危隐私红线**：当前 `v0.1.0-alpha` 仅针对**单人私聊（Private Chat）**设计并验证，**未内置多会话 / 群聊索引分区隔离**。  
> **若目标机器开启了群聊，严禁未经隔离改造直接启用本插件，否则私聊记忆可能被召回并直接注入到群聊上下文中！**

动手前请先向用户确认是否使用群聊，然后严格执行以下二选一改造：

### 方案 A：仅对私聊生效，群聊全链路跳过（推荐，零隐私泄漏风险）

1. **离线入库层**（`phase2/adapter/normalizer.py` & `phase2/adapter/receipts.py`）：
   - 在 `_user_message()` 中采用白名单，**仅放行私聊事件**，所有群聊事件一律丢弃并计入 `excluded`；
   - 在 `evaluate_receipt()` 中仅放行外发至私聊目标的助手消息，跳过群聊外发记录。
2. **在线 Hook 触发层**（`src/core/memory_palace_hook.ts`）：
   - 在 `isChatEvent()` / `newestQuery()` / `applyMemoryPalaceHook()` 中检测当前事件是否为群聊（基于事件类型、字段或渲染前缀）；
   - **一旦判定为群聊事件，严禁调用 `runBridge()` 检索或注入任何历史记忆**（建议直接 `return outbound` 保持群聊原生上下文不受影响）。

### 方案 B：同时支持私聊与群聊（进阶，全链路硬分区隔离）

若用户明确需要群聊也启用记忆检索，则以下 4 步**缺一不可**：

1. **语料模型与切块隔离**（`phase2/adapter/schema.py`、`phase2/adapter/normalizer.py`）：
   - 为 `StandardMessage` 与 `DialogueChunk` 增加 `chat_type`（`"private"` / `"group"`）与 `scope_id`（`private:<peer_id>` 或 `group:<group_id>`）；
   - `build_chunks()` 按 `(chat_type, scope_id)` 独立分组切块，严禁不同会话或私聊与群聊混入同一分块。
2. **索引元数据落盘**（`scripts/phase2/build_index.py`）：
   - 将 `chat_type` 与 `scope_id` 加入 `CHUNK_FIELDS`，写入 `phase2_index_meta.json`。
3. **在线检索硬校验**（`memory_palace_hook.ts`、`phase2/runtime/search_bridge.py`、`phase2/runtime/context_filter.py`）：
   - Hook 解析当前触发事件的 `chat_type` 与 `scope_id` 传入 `search_bridge.py`；
   - 检索侧强制要求两者非空（缺失即 `fail_open` 拒答），且仅允许召回 `hit.chat_type == req.chat_type and hit.scope_id == req.scope_id` 的分块。
4. **跨会话隔离回归单测**：
   - 补充单测验证 `group:<G1>` 永远无法检索出 `private:<U1>` 或 `group:<G2>` 的任何记忆。

---

## 5. 标准适配、部署与验收流程

### 步骤 1：核对 Coopanion 版本号并备份原文件
1. **先核对宿主版本号与运行环境**：
   - **Coopanion 版本（必查）**：当前尚未支持自动版本适配，仅适配 **`0.2.28`（兼容 `0.2.27`）**；若版本不符，须按第 2 节先核查兼容性并向用户确认，切勿盲打补丁；
   - **Python 版本**：`>= 3.11`（纯 Python 标准库，零第三方 pip 依赖，详见 `pyproject.toml`）；
   - **Node.js**：与宿主 Coopanion 保持一致。
2. **强制备份**：在改动宿主文件前，将原版 `<YOUR_COOPANION_DIR>\resources\app\build\cortico\src\core\loop.ts`（或源码仓中的 `src/core/loop.ts`）备份到宿主目录以外的安全位置。

### 步骤 2：预检并应用补丁
在确认版本号匹配或兼容性已人工核实后，于宿主 Cortico 目录下执行只读预检：

```bash
git apply --check "<YOUR_REPO_ROOT>/patches/coopanion-context-hook.patch"
```

- 预检通过（退出码 0）：执行 `git apply "<YOUR_REPO_ROOT>/patches/coopanion-context-hook.patch"`；
- 若因宿主版本差异出现冲突：**切勿强行覆盖 `loop.ts`**。请阅读 `patches/coopanion-context-hook.patch` 中 `src/core/loop.ts` 的最小改动（1 行 `import` + `MainLoop` 处约 6 行调用），核对接口一致后手工移植到目标版本对应位置，并复制 `memory_palace_hook.ts` 与 `memory_palace_hook.test.ts` 至 `src/core/`。

### 步骤 3：完成桥接协议与私聊/群聊适配
按第 3 节、第 4 节改造 `memory_palace_hook.ts`、`phase2/adapter/normalizer.py`、`phase2/adapter/receipts.py`，并同步补充单元测试。

### 步骤 4：配置 `hook-settings.json`（首次保持关闭）
复制 `config/hook-settings.example.json` 至：

```text
%LOCALAPPDATA%\Memory-Palace-Lite\phase2\config\hook-settings.json
```

（或通过环境变量 `MP_P2_HOOK_CONFIG` 指定路径）。填入本机绝对路径，首次配置请保持 `"enabled": false`：

```json
{
  "enabled": false,
  "max_injection_chars": 1500,
  "recent_window_turns": 10,
  "prune_chunk_size": 6,
  "always_prune": true,
  "relevance_threshold": 6,
  "top_k": 3,
  "timeout_ms": 1500,
  "python_exe": "<YOUR_PYTHON_EXE>",
  "repo_root": "<YOUR_REPO_ROOT>",
  "store_root": "<YOUR_INDEX_STORE_ROOT>",
  "corpus_messages_path": "<YOUR_CORPUS_MESSAGES_JSONL_PATH>"
}
```

### 步骤 5：只读扫描与构建本地语料和索引
以下脚本全部以只读方式读取 Coopanion `runs` 目录，且禁止将输出目录放在 `runs` 目录内部：

```powershell
# 1) 只读扫描历史运行目录（不输出隐私正文）
python -B scripts/phase2/scan_runs.py `
  --runs-root "<YOUR_COOPANION_RUNS_ROOT>" `
  --folder-date-from "YYYY-MM-DD" `
  --folder-date-to "YYYY-MM-DD" `
  --out "<YOUR_DATA_ROOT>\audit"

# 2) 构建规范化语料（messages.jsonl + chunks/chunks.jsonl）
python -B scripts/phase2/build_corpus.py `
  --runs-root "<YOUR_COOPANION_RUNS_ROOT>" `
  --folder-date-from "YYYY-MM-DD" `
  --folder-date-to "YYYY-MM-DD" `
  --out "<YOUR_DATA_ROOT>\corpus"

# 3) 构建本地索引库（Obsidian Markdown + phase2_index_meta.json）
python -B scripts/phase2/build_index.py `
  --corpus "<YOUR_DATA_ROOT>\corpus" `
  --store-root "<YOUR_DATA_ROOT>\index"
```

> 后续重建索引可追加 `--reset-phase2-only`；旧索引会自动安全归档到 `%LOCALAPPDATA%\Memory-Palace-Lite\phase2\archive`（也可通过环境变量 `MP_P2_ARCHIVE_ROOT` 自定义）。

### 步骤 6：运行回归测试与本地冒烟
在启用前必须全量跑通单元测试：

```powershell
# 1) Python 回归测试（在 <YOUR_REPO_ROOT> 下执行）
$env:PYTHONPATH = "src;."
python -B -m unittest discover -s tests -v

# 2) Node / TypeScript Hook 单测（在宿主 Cortico 目录下执行）
node --test src/core/memory_palace_hook.test.ts

# 3) 本地 search_bridge.py 冒烟测试（确认零报错与毫秒级耗时）
'{"query":"<YOUR_TEST_QUERY>","store_root":"<YOUR_INDEX_STORE_ROOT>","corpus_messages_path":"<YOUR_CORPUS_MESSAGES_JSONL_PATH>","current_run_id":"smoke-test","top_k":3,"max_injection_chars":1500,"relevance_threshold":6}' |
  python -B phase2/runtime/search_bridge.py
```

### 步骤 7：重启 Coopanion、热开关开启与实盘账单验收
1. 手动重启 Coopanion 加载补丁；
2. 热切换开关（修改 JSON 后下一轮请求即生效，无需再重启）：
   - 开启：`scripts/phase2/RAG-ON.cmd` 或 `python -B scripts/phase2/toggle_rag.py --on`
   - 紧急关闭：`scripts/phase2/RAG-OFF.cmd` 或 `python -B scripts/phase2/toggle_rag.py --off`
   - 查看状态：`python -B scripts/phase2/toggle_rag.py --status`
3. 连续私聊满一个分块周期（建议 ≥ 16 轮，或至少 6–10 轮连续对话）后，运行内置验收脚本：
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/check_cache_usage.ps1 `
     -UsagePath "<YOUR_RUN_DIR>\usage.jsonl" `
     -LastN 25
   ```
4. **验收合格判据**：
   - `Prompt`（单轮总输入）较原生长上下文显著下降；
   - 在连续 `prune_chunk_size`（默认 6）轮台阶内，`PrefixHash` 锁定，`HitRate` 维持在 **98%–99%+**；
   - `Pruned` 显示非零裁剪记录数，且 `Eq_10pct` 相比原生基线显著降低；
   - 若为方案 A，群聊消息 0 触发、0 私聊记忆泄漏；硬盘 `session-main.jsonl` 未被篡改。

---

## 6. 当前已知限制（`v0.1.0-alpha`）

1. **宿主版本强绑定与更新覆盖补丁**：当前尚未支持自动版本适配，仅适配 Coopanion `0.2.28`（兼容 `0.2.27`）；Coopanion 软件更新后会覆盖已打入的补丁，需重新核对版本并重打（后续版本会加上自动适配与一键重打补丁功能）。
2. **离线快照索引与当天超窗盲区**：开启 `always_prune: true` 后，当天连续对话超过 `recent_window_turns + prune_chunk_size - 1`（默认 15 轮）被裁出的最新 6 轮，需重新运行 `build_corpus.py` + `build_index.py --reset-phase2-only` 后才可被 RAG 召回；建议配合系统定时任务周期增量更新。
3. **纯词法检索边界**：为了保证零额外 API 账单与毫秒级延迟，当前采用纯本地中英文词法与实体/属性闸门检索；对无共同关键词的抽象意译提问会保守触发 `below_relevance_threshold` 并安全 fail-open。
4. **原生多会话隔离**：将在后续版本中纳入一等公民支持。
