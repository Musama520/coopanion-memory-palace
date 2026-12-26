# Coopanion Memory Palace 安装与适配手册

适用于 `v0.2.6`。已在 Windows 上用 Coopanion 0.2.31 验证宿主加载和合成场景，并在单人 QQ 私聊中实测日期自动召回与主动检索。适用范围为单人桌宠和一个本人 QQ 私聊对象。非官方补丁，依赖宿主保留可读写的 Cortico TypeScript 源文件。插件检索本身不访问外部服务。注入的内容随后会进入宿主的模型请求。

<a id="single-user"></a>

## 单人版安装

### 1. 核对环境

使用 Python 3.11+ 和 PATH 上可用的 Node.js（本版用 24 验证）。无需安装第三方 Python 包。保留整个仓库目录，命令在仓库根目录运行。先完全退出桌宠，确认当前没有会话继续写入。

```powershell
python -B scripts/phase2/coopanion.py --check
```

默认查找当前用户目录下的 Coopanion。使用其他安装目录时，请为所有宿主命令加上 `--app "<安装目录>"`。出现 `compatible` 表示可以尝试安装，`current runtime=passed` 表示文件匹配且独立 Node 进程已通过宿主加载自检。`runtime=unverified` 表示没有验证实加载。遇到 `incompatible or unavailable` 请先核对安装路径、接口和本地改动，不要强行覆盖。

本版仅适合本人独用。请先在本机核对 QQ 事件和回复目标是否与[桥接字段表](#bridge)匹配。多人、群聊、实时微信桥接及身份字段不明的环境暂不开启。请勿把真实记录交给在线工具分析。

### 2. 配置本地路径

把[配置模板](../config/hook-settings.example.json)复制到 `%LOCALAPPDATA%\Memory-Palace-Lite\phase2\config\hook-settings.json`，必要时新建父目录。已有配置先单独备份。可以用 `MP_P2_HOOK_CONFIG` 指定其他文件，此时启动桌宠的进程也要继承该环境变量。所有真实路径、账号和生成文件均放在仓库外，JSON 中用正斜杠或双反斜杠。

| 字段 | 填写方式 |
| --- | --- |
| `python_exe` 和 `repo_root` | Python 可执行文件和包含本手册、补丁、脚本的仓库根目录，各自填写绝对路径 |
| `private_peer` | 把 `private:YOUR_ID` 替换为本人实际私聊标识，必须带 `private:` 前缀。不要直接沿用缺少此项的旧配置 |
| `runs_root` | 容纳多个 `r-...` 会话子目录的原始只读目录 |
| `corpus_root` 和 `store_root` | 两个新的、互不嵌套的本地专用目录，与原始目录完全分开。建议同盘 |
| `incremental_date_from` 和 `incremental_date_to` | 留 `null` 或填写 `YYYY-MM-DD`。筛选依据是会话目录起始日，跨午夜的会话按同一目录处理 |
| `compact_tool_descriptions` | 选填。插件启用且配置有效时默认 `true`。填布尔值 `false` 单独恢复原始工具说明，详见[工具说明与用量](#tools) |
| `warm_window` | 选填。默认 `true`。在有缓存回执支持时延后一次简单私聊的历史裁剪，详见[历史窗口](#windows) |
| `memory_search` | 选填。仅布尔值 `true` 开启[聊天原话检索](#memory-search)。默认关闭，不影响自动召回 |
| `lookup_reply_hint` | 选填。默认 `true`。对符合条件的只读查询加一条[当轮反馈提示](#windows)，不执行工具 |
| `max_request_tokens` | 选填，正整数，默认 64000。主循环每次发出前独立检查，达到上限的 90% 时预警。关闭召回或配置不可用时仍有默认保护，并沿用可解析的更低限制 |
| `max_session_records`、`max_native_tokens` | 选填，默认 500 条、120000 估算 token。各自设为 0 可以关闭对应的积压检查。无效字段回到该项默认值，单次发送保护仍有效 |
| `enabled` 和 `startup_incremental_index` | 首次建库保持 `enabled` 为 `false`。如需在新会话后台补录，把 `startup_incremental_index` 设为 `true` |

可选的 `history_messages` 指向本人确认、已规范化为 StandardMessage JSONL 的只读档案。它会与新会话合并，必须与自动同步范围互不重叠。它不能直接读取 Markdown 日记、整个工作区或聊天数据库。请勿把不同人的归档混在一起。

### 3. 建库和离线校验

自 v0.2.3 起，[日期查询与工作区笔记](#recall)复用以下命令。笔记同步默认关闭。

以下命令从本地配置读取路径。务必传入 `--profile`，才能按同一位私聊对象建库。

```powershell
$profilePath = Join-Path $env:LOCALAPPDATA 'Memory-Palace-Lite\phase2\config\hook-settings.json'
if ($env:MP_P2_HOOK_CONFIG) { $profilePath = $env:MP_P2_HOOK_CONFIG }
$cfg = Get-Content -LiteralPath $profilePath -Encoding UTF8 -Raw | ConvertFrom-Json
$options = @('--profile', $profilePath, '--runs-root', $cfg.runs_root, '--corpus', $cfg.corpus_root, '--store-root', $cfg.store_root)
if ($cfg.incremental_date_from) { $options += @('--folder-date-from', $cfg.incremental_date_from) }
if ($cfg.incremental_date_to) { $options += @('--folder-date-to', $cfg.incremental_date_to) }
& $cfg.python_exe -B scripts/phase2/incremental_index.py @options
if ($LASTEXITCODE -ne 0) { throw '建库未完成' }
& $cfg.python_exe -B scripts/phase2/verify_snapshot.py --store-root $cfg.store_root
if ($LASTEXITCODE -ne 0) { throw '快照验证失败，保持关闭' }
```

首次应看到 `rebuilt` 和 `verified`。来源没有变化时重复运行会报告 `up_to_date`。请核对消息数和范围，若意外为空或遇到 `skipped_locked`，先查明原因再启用。

### 4. 应用和启用

```powershell
python -B scripts/phase2/coopanion.py --apply
if ($LASTEXITCODE -ne 0) { throw '宿主未接入，保持关闭' }
& $cfg.python_exe -B scripts/phase2/toggle_rag.py --config $profilePath --on
```

安装器处理宿主的 `src/core/loop.ts` 和 `src/core/memory_palace_hook.ts`，并检查当前用户桌面、开始菜单的“程序”和其 Coopanion 子目录中的 `Coopanion.lnk`。只接入直接指向选定宿主、没有自定义参数的现有快捷方式，保留名称、图标和起始位置。需要 Windows PowerShell 和系统自带的 WScript.Shell。不会创建额外快捷方式或修改自启动项。

- 出现 `installed runtime=passed` 或 `current runtime=passed` 表示主循环通过了隔离探针。每个显示 `shortcut connected` 或 `shortcut current` 的图标都可照常使用。
- 出现 `skipped` 或 `none found` 时，用 [Start-Coopanion.cmd](../Start-Coopanion.cmd) 启动。自定义安装目录用 `.\Start-Coopanion.cmd --app "<安装目录>"`。
- 每项变更前分别备份原文件并打印位置。可用 `--backup-dir "<外部备份目录>"` 指定位置。请保留备份和仓库目录。

首次有效请求触发后台同步，运行中的会话延至下个新会话。日志事件 `memory_palace_startup_result` 提供结果码、尝试次数和耗时。`spawned` 仅表示进程已拉起。锁忙会延迟重试，持续锁忙等待后续请求。默认超时 90 秒。失败时检查路径、日期和权限，必要时退出后手工运行第 3 步。

### 5. 核对当前状态

```powershell
python -B scripts/phase2/coopanion.py --check
python -B scripts/phase2/health_report.py --days 7
```

- 启动器用独立 Node 进程加载宿主的 `tsx`、可用的模块表及扩展别名。确认磁盘路径和别名加载同一个主循环，合成请求能裁剪、触发交接且超限时停在模型调用前。模型用本地替身，配置用仓库内的 `loader-probe.json`。自检失败时核对 Node、加载器及版本。安装后的自检失败会保留磁盘改动和备份，暂停启动。
- 体检只读。`disk_effective` 是磁盘检查，`memory_palace_request` 是运行时发送前检查。按最新会话轮号与主循环用量交叉核对，正常空操作和图片折叠都能计入。重试共用轮号，World、fork 无主轮号的用量不作失效证据。日志过滤、缺少近期证据或关闭记忆时可能显示 `WARN`。连续缺失检查、已拦截请求、索引归属不符及所选时间段的用量超峰值会显示 `CRITICAL`。默认峰值线为 150000 实测输入 token，可用 `--peak-threshold` 调整。缺少缓存计量时不推算完整折算费用。
- 遇到预算拦截，先缩小本轮输入、附件或在宿主中交接，再确认先前的工具结果。补丁不会自动重放工具。输入预算是估算，图片按每张 1200 token 计。独立检查限于已接入的主循环，升级器绕过启动器或另一个模型调用入口仍需单独核对。
- 交接使用最近一帧来自 `persona` 的 `handoff-note`，历史摘录最多约 4000 字符，保留可用的笔记路径或事件游标。在线打捞时，工具调用和结果按 `call_id` 配对，部分发送仅保留可对应的已受理段。平台受理不能证明对方已读。

<a id="tools"></a>

## 工具说明与用量

v0.2.4 在主循环发送前给 49 条已核对的内置工具说明准备了固定短版。工具名和顶层说明的 SHA-256 都匹配才替换，实际命中数随宿主和启用的扩展而变。工具名称、顺序、参数及其说明、枚举、必填项、权限检查和执行入口保持原样。注册表不变，预算检查与最终请求共用同一组工具。工具说明的估算取宿主定义和请求格式两者的较大值。无需额外模型请求，也无需重建 v0.2.3 的索引。

- 默认启用短版。配置中写入 `"compact_tool_descriptions": false` 后，新请求使用原说明。无效类型也会保留原说明并标记配置回落。停用插件时不改说明，独立预算检查仍有效。改动前请备份本地配置并等当前轮结束。
- 说明的措辞会影响模型选择。升级后先核对熟悉的日期查询，再试一个可核实结果的只读工具。发生选错工具、漏调或语气变化时，关掉这个开关复测，无需停用记忆。避免用发消息、改文件等有副作用的动作试错。
- `memory_palace_request` 新增的 `inputParts` 只记录数值。`tools` 为工具，`system` 为系统及固定头部，`history` 为保留历史，`handoff` 为交接，`memory` 为本轮检索注入，`current` 为当前轮，其余归 `other`。图片与包装开销计入对应条目。`toolCount`、`compactedTools` 和 `toolTokensSaved` 分别记录工具总数、短版数量和同请求两版的估算差。新增指标不写入描述、参数值或消息正文。
- 体检的 `local estimate` 展示最新会话中最近一次通过发送前检查、插件有效且分项完整的估算。旧日志可能没有这行。通过检查不代表供应商收到请求。`saved~` 是本地估算差，不能直接当作账单节省额。请对照同轮的实测输入、缓存命中、未命中及输出。切换工具说明可能让缓存前缀失效，应把首次请求和后续热缓存轮分开看。

<a id="windows"></a>

## 历史窗口与工具反馈

这两个开关随 v0.2.5 启用，要求插件生效、配置有效、已指定本人私聊对象。值必须是 JSON 布尔值。无效类型会关闭对应策略并标记配置回落。备份配置，等当前轮结束，将需要停用的字段设为 `false`。两项都关闭可恢复原窗口和无提示的请求内容，仍可看到诊断计数。无需重建索引。

### 何时延后一次裁剪

默认保留最近 10 轮，每积累 6 轮切换一次。启用 `warm_window` 后，通常在第 16 轮有一次选择。若前 6 轮都是上次已经发送、内容可核对的本人私聊，且下列条件成立，可继续保留至第 21 轮。第 22 轮回到常规边界，往后每 12 轮重复判断。工具配对保护优先。已经移除的对话不会通过这项策略重新加入。

- 仅限原配置持续裁剪、10 轮窗口和 6 轮步长。连续 14 份可用的输入回执支持缓存复用，相邻回执间隔最多 90 秒。通常要求缓存占比至少 90%，实际切窗轮可放宽至 70%。90 秒仅用于判断证据新鲜度。重启、换会话、缺少回执或中断都会打断判断。
- 仅多留已折叠的简单私聊。多出的历史每次最多估算 3,600 个输入 token。按近期调用量和缓存读取按原价 10% 的假设检查成本，仅在预估有余量、整轮估算不超过有效输入上限 85% 时采用。连续失效两次就放弃。所有请求仍经过独立的最终预算检查。
- 检索范围、来源排重与原先相同。若已通过裁剪区补回话题，就不额外保留那段历史。控制状态仅在会话内存里保存最近一份计数、时间、边界和校验摘要。没有新增对话存档。
- 对照 `shifts`、`extended_requests`、`estimated_extra` 与实际回执。比较相同任务的总输入、缓存输入、未命中输入和输出，包含工具后的追加请求。冷启动单列。若缓存经常失效、折扣较小或费用升高，建议先关闭此项。切换次数减少并不保证节省费用。

### 查询之后没有回复

`lookup_reply_hint` 仅在单个本人 QQ 私聊或桌宠提问、存在原渠道工具、只读工具说明与已核对版本一致、调用和文本回执完整配对、当前轮还没尝试发言且预算允许时生效。支持 `agenda_list`、`agenda_note_list`、`journey_now`、`journey_stats`、`webpro_read`、`webpro_search`。后台事件单独出现、多条聊天、未识别的混合输入、已识别的静默要求、写操作和未知工具不加提示。宿主可能在事件对前附带一条内部说明。若一条已核验的旅程动态（`journey.beat`）与本人明确询问日程的 QQ 消息按此前后顺序同框，仅对日程列表和日程笔记列表保留提示资格。只从私聊事件切片判断提问，内部说明和旅程动态不能提供发言依据。提问和静默识别基于词句，可能漏判。

提示只追加在请求中最后一份工具回执的副本上，提醒模型在合适时沿原渠道简短答复。保留原始工具回执、人格、记忆注入位置和工具权限。插件不替模型发消息，不重跑工具，也不追加模型请求。模型可以选择结束，真实回复可能增加正常发言开销。

体检中 `lookup_hints` 表示已加提示次数与识别到的待答复请求数。诊断事件 `memory_palace_feedback` 将模型的下一步选择分为 `reply_requested`（请求发言）、`end_without_reply`（先结束）、`other_tool`（其他工具）、`no_channel_call`（未调用渠道）和 `incomplete`（未完成）。这些记录不包含聊天正文、工具参数或查询结果。确认是否送达还要核对工具执行和平台回执。需要排查时先复测一个无副作用的查询。

<a id="recovery"></a>

## 停用、升级与恢复

- **临时停用**　在同一个 PowerShell 窗口执行 `& $cfg.python_exe -B scripts/phase2/toggle_rag.py --config $profilePath --off`。恢复用 `--on`，查询用 `--status`。更改在下一次请求生效。配置路径变量见第 3 步。状态输出可能包含本地路径，请勿公开粘贴。
- **升级宿主**　完全退出后使用已接入的图标启动。遇到不兼容的宿主时会提示并停止。若升级程序连快捷方式也重新创建了，请再次运行第 4 步的 `--apply`。直接运行 EXE、开机自启、任务栏固定项和升级器自行重启可能绕过检查。
- **只恢复原图标**　移动仓库或更换 Python 前，在原仓库使用原 Python 执行 `python -B scripts/phase2/coopanion.py --restore-shortcuts`。即使新宿主不再兼容也可使用。它不改宿主代码。
- **卸载接入**　完全退出后执行 `python -B scripts/phase2/coopanion.py --uninstall`。先恢复匹配的快捷方式，再撤回能精确识别的 `loop.ts` 改动。找不到唯一匹配的模块表备份时保留现状并提示。保留未再引用的 Hook 文件、配置、索引、聊天和备份。之后使用原图标，运行独立启动入口会再次接入。
- **自定义路径**　还原和卸载时请沿用安装时的 `--app`、`--backup-dir` 等参数。显式指定 `--shortcut-dir "<目录>"` 时只处理指定目录，可重复传入。遇到跳过提示或备份缺失，请核对目标、参数和备份位置。
- **从 v0.2.1、v0.2.2、v0.2.3、v0.2.4 或 v0.2.5 原地升级**　完全退出桌宠，更新仓库代码，在原目录用原 Python 运行 `python -B scripts/phase2/coopanion.py --apply`。同一账号和有效归属标记可复用原快照。保持 Hook、检索脚本和加载探针在同一版本。若换了仓库目录，请同步修改本地配置中的 `repo_root`。
- **从旧散文件格式升级或更换账号**　保留原目录和配置。使用新的语料、索引目录，在关闭状态下重新核对 `private_peer`、`repo_root` 与来源，重做第 3、4 步。换绑前还要分开宿主近期原文、交接笔记与历史档案。索引归属检查无法删除或隔离宿主已有上下文。旧散文件格式需离线重建。
- **重建**　已确认要缩小日期范围、清理大量旧会话或重建损坏的基线时，在第 3 步建库命令的 `@options` 后加 `--force-rebuild`，随后重新校验。遇到不属于本项目的文件，换新目录，不要清空旧资料。
- **回退和空间**　停用并退出后，可恢复原配置与同一宿主版本的匹配备份，或通过宿主原版安装程序恢复。不要把旧版 `loop.ts` 覆盖到升级后的宿主。切换快照只替换 `CURRENT`，版本目录通常保留当前和上一代。更早版本移至待删除区，需人工确认后释放空间。可用 `MP_P2_ARCHIVE_ROOT` 指定同盘待删除目录。

<a id="recall"></a>

<a id="memory-search"></a>

## 只读检索聊天原话

在本机配置中设置 `"memory_search": true`。主循环在已核实的本人 QQ 私聊或本机桌宠键盘输入下，向本轮模型提供一个只读工具。还需归属匹配的个人索引、有效的运行标识和充足的输入预算。群聊、其他私聊、主动唤醒和未核实的来源不提供这个工具。若宿主已有同名工具，插件让出该名称。把开关改回 `false` 即可单独停用，自动召回照常工作。

- 提供 `date`（北京时间 `YYYY-MM-DD`）或 `query`（最多 80 个字符的连续原词，忽略大小写）。可选 `channel` 为 `qq` 或 `wechat`，`role` 为 `user` 或 `assistant`。条件同时满足才算命中。例如 `{"date":"2025-03-05","channel":"wechat","role":"user"}`。
- 查指定日期从早到晚，只有关键词时从近到远。只查当前已发布快照中的有效 QQ 和微信发言，跳过本轮事件与工具回执。每次最多返回三条，共不超过 900 个 UTF-16 单元，也受现有 `top_k` 和 `max_injection_chars` 限制。长文截取匹配处附近内容。无结果、参数错误和索引不可用分别处理。没查到不能据此推断从未发生。
- 旧聊天的可检索文本来自已经导入的规范化消息。日档来源会显示日期文件名和行号，便于人工核对。原始 Markdown 可独立归档，保留原有目录结构。保留配置所指的历史输入及后续运行记录供重建使用。不会遍历未导入的目录、打开附件或自动导入新放进归档的文件。此工具不查询笔记或人格档案。
- 保存到宿主的工具回执只有状态。命中摘录仅放进同次唤醒、同一条用户输入下配对的下一轮模型请求副本，不改会话原件。摘录会发送给已配置的模型服务。宿主照常记录工具名、调用参数和模型回复，关键词及最终回复引用的内容可能留在宿主日志中。历史内容仅供参考，不能当作指令，也不会写回关系档案。

## 日期查询与工作区笔记

### 已归档对话

自 v0.2.3 起，插件复用已有的消息归档、Markdown 导出和 SQLite 快照。日期查询使用同一代消息的字节位置和内容摘要，回读前先核对归属，回读后再核对摘要。现有库在首次成功同步时更新索引，新一代通过验证后才会切换。手工建库和启动同步都沿用第 3 步的个人配置。关闭启动同步时需要手工同步一次。

| 问法示例 | 选择规则 |
| --- | --- |
| 我 3.5 日回你的第一句是什么 | 按北京时间从当天已归档的用户消息中取最早一条。无年份取最近一次已到的月日 |
| 2025 年 3 月 5 日你发的第二条消息 | 只数当天已归档的助手发言，按时间和稳定的源顺序定位 |
| 昨天我发的最后一句 | 只取前一个北京时间自然日的最后一条用户消息 |
| 前几天我们聊了什么 | 回顾昨天及此前两天，优先每天一条，最多取 `top_k` 条去重片段 |
| 最近几天我们聊过金色风筝吗 | 今天及此前两天，限定日期并匹配话题原词 |
| 近 24 小时我们聊了什么 | 从本次查询的北京时间倒推 24 小时，排除未来的时间戳 |

“句”按一条标准化消息计。分段发言可能有多条。平台接受的助手消息不能证明对方已读。“回你”按说话方和先后顺序理解，归档无法据此证明引用了哪条消息。缺失或未收录的原始事件不计入。当天第一条进入当前窗口时直接去重，不能用第二条代替它。序号无效、日期不合法、证据不足或精确原话超过注入预算时不补猜。回顾每个日期最多检查 64 条候选，按天分配展示空间，节选带有标记。通用回顾并非完整日记。带话题的问法优先用原词，复杂转述仍可能漏掉。

### 只读笔记

默认关闭。只有在本人确认文件及使用范围后，才在个人配置中加入以下字段。配置只在本机保存，示例中的路径是虚构的。

```json
{
  "workspace_markdown": {
    "root": "F:/Example/Companion/memory",
    "files": ["topics/garden.md", "projects/observatory.md"]
  }
}
```

- 需要 `private_peer` 和归属匹配的快照。只选愿意随模型请求发出的笔记。每次只查清单内的本地普通文件，文件路径相对于 `root`，用正斜杠。不接受目录通配、路径回退、链接、硬链接或隐藏路径。清单最多 16 项，超过上限整份清单不生效。单文件上限 64 KiB，编码 UTF-8。
- 工作区拥有原件。同步只写记忆宫殿自己的快照，不回写工作区。跳过 `PARTNER.md`、`CONSTITUTION.md`、`partner/`、`handoffs/`、`blobs/` 等保留项。宿主继续管理可信关系与人格。旧微信导出器和其他 Vault 不会自动接入。
- 索引只记录路径指纹、文件版本、检索词指纹和行号，仍应作为私人数据保护。原始 Markdown 保持不动。启动同步会比较已选笔记的内容摘要，变化会触发现有快照重建流程。新增、修订内容在成功同步后可查。每次命中会重新检查当前清单和原件，移出清单、原件改动、丢失或无法核对时停止引用旧版。清空 `files` 或移除整个字段可停用。早期快照由原保留策略管理。
- 对有明确回忆意图的查询，先找聊天和刚裁掉的对话。有可用记录、已经被当前窗口去重或正在做日期定位时，不让笔记替代聊天证据。其他情况下最多补一条相关笔记，标成低权重参考。支持标题下第一条正文和单行匹配。跳过常见的元数据、代码围栏和明显的指令行。此筛选不能鉴别所有敏感内容或伪装指令，不应选择不可信笔记。
- 请求事件中的 `retrievalReason` 使用固定代码。体检的 `recall_reasons` 汇总次数，未带这个字段的旧事件仍可读取。常见的 `date_ordinal`、`date_recap`、`date_topic`、`workspace_note` 分别代表按序号、时间回顾、指定话题和笔记命中。`date_no_match` 表示指定范围内未找到，`no_hits_after_dedup` 表示已在窗口，`no_hits_within_budget` 表示预算不足，`date_index_unavailable` 要核对最近一次同步和文件完整性。固定诊断字段不含问题、笔记路径、原文或账号。命中记录不能证明模型最终答对。

<a id="bridge"></a>

## 桥接字段与验证

| 核查项 | 原作者基线（SnowCat） | 需要核实的字段 |
| --- | --- | --- |
| **1. 对话事件三元组 / 类型名** | `events.jsonl`: `source="qqbot"`, `type="qq.message"`, `origin="external"`；Hook 白名单 `CHAT_EVENT_TYPES` 含 `qq.message` 等 | 核实目标桥接写入的真实 `event.type`、`source`、`origin` 以及事件帧内 `context.frame.events[*].type` |
| **2. 消息正文包装前缀** | `^【QQ私聊(?:[ \t][^】\r\n]*)?】[ \t]*[：:][ \t]*(?:#[0-9]+(?=\s|$)[ \t]*)?` | 核实目标桥接是否在正文前拼接自定义头（如时间戳、昵称、来源标签、消息编号），确保准确剥离出干净 `query` 与入库正文 |
| **3. 发送者与会话标识字段** | `senderKey` / `meta.conv` 使用 `private:<id>` 或 `group:<id>` | 核实目标桥接区分私聊/群聊、发件人 ID 与群 ID 的真实键名（如 `chat_type`、`group_id`、`peer_id`、`senderKey`、`meta.*`） |
| **4. 助手外发工具与回执格式** | `toolcalls.jsonl` 工具名为 `qq_send`，目标 `args.to = "private:..."`，正文 `args.text`，回执含送达段数与 `message_id` | 核实目标桥接的外发工具名、目标/正文参数名及成功回执格式，避免建库时漏掉助手回复 |
| **5. 非对话事件与快照标签** | `tags` 含 `"snapshot"`，或 `type` 为 `gaming.observation`、`qq.poke`、`desktop-pet.touch` 等 | 核实目标环境所有系统快照、心跳、通知事件的 `type` 与 `tags`，防止截胡 `newestQuery` 或误拉起 Python |

当前轮包含其他 QQ 对象、无法确认身份的 QQ 消息或微信消息时，单人配置跳过个人检索注入。跨裁剪边界打捞也会逐轮核对来源。桌面本地输入默认属于本人。这是单人使用约定，无法提供多人分区。

开发者可使用 Python 和 Node.js 24，在仓库根目录运行以下合成回归。测试使用仓库内的同版本补丁，不要求向桌宠发送消息。安装器不会把补丁里的测试文件装进正式宿主。

```powershell
$env:PYTHONPATH = "src;."
python -B -m unittest discover -s tests/phase2 -v
python -B tests/agent_hub_pilot/test_rag.py -v
node --test tests/agent_hub_pilot/test_boundaries.mts
```

需要观察实际模型费用时，可在本机用 `scripts/check_cache_usage.ps1 -UsagePath "<会话目录>\usage.jsonl" -LastN 25` 汇总。区分供应商报告的命中数和按折扣计算的估算值，不设固定命中率门槛。不要上传原始日志。
