# Coopanion Memory Palace 安装与适配手册

适用于 `v0.2.0-alpha.2`。在 Windows、Coopanion 0.2.28、单人桌宠和一个本人 QQ 私聊对象上使用。非官方补丁，依赖宿主保留可读写的 Cortico TypeScript 源文件。插件检索本身不访问外部服务。注入的内容随后会进入宿主的模型请求。

<a id="single-user"></a>

## 单人版安装

### 1. 核对环境

使用 Python 3.11+，无需安装第三方 Python 包。保留整个仓库目录，命令在仓库根目录运行。先完全退出桌宠，确认当前没有会话继续写入。

```powershell
python -B scripts/phase2/coopanion.py --check
```

默认查找当前用户目录下的 Coopanion。使用其他安装目录时，请为所有宿主命令加上 `--app "<安装目录>"`。出现 `compatible` 表示可以尝试安装，`current` 表示运行文件已经匹配。遇到 `incompatible or unavailable` 请先核对安装路径、接口和本地改动，不要强行覆盖。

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
| `enabled` 和 `startup_incremental_index` | 首次建库保持 `enabled` 为 `false`。如需在新会话后台补录，把 `startup_incremental_index` 设为 `true` |

可选的 `history_messages` 指向本人确认、已规范化为 StandardMessage JSONL 的只读档案。它会与新会话合并，必须与自动同步范围互不重叠。它不能直接读取 Markdown 日记、整个工作区或聊天数据库。请勿把不同人的归档混在一起。

### 3. 建库和离线校验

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

- 出现 `installed` 或 `current` 表示宿主已接入。每个显示 `shortcut connected` 或 `shortcut current` 的图标都可照常使用。
- 出现 `skipped` 或 `none found` 时，用 [Start-Coopanion.cmd](../Start-Coopanion.cmd) 启动。自定义安装目录用 `.\Start-Coopanion.cmd --app "<安装目录>"`。
- 每项变更前分别备份原文件并打印位置。可用 `--backup-dir "<外部备份目录>"` 指定位置。请保留备份和仓库目录。

首次有效请求触发后台同步，运行中的会话延至下个新会话。日志事件 `memory_palace_startup_result` 提供结果码、尝试次数和耗时。`spawned` 仅表示进程已拉起。锁忙会延迟重试，持续锁忙等待后续请求。默认超时 90 秒。失败时检查路径、日期和权限，必要时退出后手工运行第 3 步。

<a id="recovery"></a>

## 停用、升级与恢复

- **临时停用**　在同一个 PowerShell 窗口执行 `& $cfg.python_exe -B scripts/phase2/toggle_rag.py --config $profilePath --off`。恢复用 `--on`，查询用 `--status`。更改在下一次请求生效。配置路径变量见第 3 步。状态输出可能包含本地路径，请勿公开粘贴。
- **升级宿主**　完全退出后使用已接入的图标启动。遇到不兼容的宿主时会提示并停止。若升级程序连快捷方式也重新创建了，请再次运行第 4 步的 `--apply`。直接运行 EXE、开机自启、任务栏固定项和升级器自行重启可能绕过检查。
- **只恢复原图标**　移动仓库或更换 Python 前，在原仓库使用原 Python 执行 `python -B scripts/phase2/coopanion.py --restore-shortcuts`。即使新宿主不再兼容也可使用。它不改宿主代码。
- **卸载接入**　完全退出后执行 `python -B scripts/phase2/coopanion.py --uninstall`。先恢复匹配的快捷方式，再撤回能精确识别的 `loop.ts` 改动。保留未再引用的 Hook 文件、配置、索引、聊天和备份。之后使用原图标，运行独立启动入口会再次接入。
- **自定义路径**　还原和卸载时请沿用安装时的 `--app`、`--backup-dir` 等参数。显式指定 `--shortcut-dir "<目录>"` 时只处理指定目录，可重复传入。遇到跳过提示或备份缺失，请核对目标、参数和备份位置。
- **从 v0.2.0-alpha.1 原地升级**　完全退出桌宠，更新仓库代码，在原目录用原 Python 运行 `python -B scripts/phase2/coopanion.py --apply`。保留已有快照和配置，无需重建。若换了仓库目录，请同步修改本地配置中的 `repo_root`。
- **从旧散文件格式升级或更换账号**　保留原目录和配置。使用新的语料、索引目录，在关闭状态下重新核对 `private_peer`、`repo_root` 与来源，重做第 3、4 步。不要只改账号继续读旧库。旧散文件格式需离线重建。
- **重建**　已确认要缩小日期范围、清理大量旧会话或重建损坏的基线时，在第 3 步建库命令的 `@options` 后加 `--force-rebuild`，随后重新校验。遇到不属于本项目的文件，换新目录，不要清空旧资料。
- **回退和空间**　停用并退出后，可恢复原配置与同一宿主版本的匹配备份，或通过宿主原版安装程序恢复。不要把旧版 `loop.ts` 覆盖到升级后的宿主。切换快照只替换 `CURRENT`，版本目录通常保留当前和上一代。更早版本移至待删除区，需人工确认后释放空间。可用 `MP_P2_ARCHIVE_ROOT` 指定同盘待删除目录。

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

开发者可使用 Python 和 Node.js 24，在仓库根目录运行以下合成回归。测试使用仓库内的候选补丁，不要求向桌宠发送消息。安装器不会把补丁里的测试文件装进正式宿主。

```powershell
$env:PYTHONPATH = "src;."
python -B -m unittest discover -s tests/phase2 -v
python -B tests/agent_hub_pilot/test_rag.py -v
node --test tests/agent_hub_pilot/test_boundaries.mts
```

需要观察实际模型费用时，可在本机用 `scripts/check_cache_usage.ps1 -UsagePath "<会话目录>\usage.jsonl" -LastN 25` 汇总。区分供应商报告的命中数和按折扣计算的估算值，不设固定命中率门槛。不要上传原始日志。
