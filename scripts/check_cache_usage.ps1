<#
.SYNOPSIS
    统计 Coopanion 实盘 usage.jsonl（及可选 log.jsonl）中的单轮输入、Prompt Cache 命中率、
    裁剪记录数与等效全价计费（Eq_10pct），用于验收后置注入与分块裁剪效果。

.DESCRIPTION
    兼容 Windows PowerShell 5.1 与 PowerShell 7+。
    仅以只读方式读取本地日志文件，不会修改任何 Coopanion 文件或进程。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts/check_cache_usage.ps1 `
        -UsagePath "<YOUR_RUN_DIR>\usage.jsonl" -LastN 25

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts/check_cache_usage.ps1 `
        -UsagePath "<YOUR_RUN_DIR>" -LastN 25 -CacheDiscount 0.1
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$UsagePath = "<YOUR_USAGE_JSONL_PATH>",

    [Parameter(Mandatory = $false)]
    [string]$LogPath = "",

    [Parameter(Mandatory = $false)]
    [ValidateRange(1, 5000)]
    [int]$LastN = 25,

    [Parameter(Mandatory = $false)]
    [ValidateRange(0.0, 1.0)]
    [double]$CacheDiscount = 0.1
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Get-PropValue {
    param(
        [Parameter(Mandatory = $false)]$Obj,
        [Parameter(Mandatory = $true)][string]$Path
    )
    if ($null -eq $Obj) { return $null }
    $current = $Obj
    foreach ($segment in ($Path -split "\.")) {
        if ($null -eq $current) { return $null }
        $prop = $current.PSObject.Properties[$segment]
        if ($null -eq $prop) { return $null }
        $current = $prop.Value
    }
    return $current
}

function Get-FirstNonNull {
    param(
        [Parameter(Mandatory = $false)]$Obj,
        [Parameter(Mandatory = $true)][string[]]$Paths,
        [Parameter(Mandatory = $false)]$Default = $null
    )
    foreach ($p in $Paths) {
        $val = Get-PropValue -Obj $Obj -Path $p
        if ($null -ne $val -and "$val" -ne "") {
            return $val
        }
    }
    return $Default
}

function Try-ParseTime {
    param([Parameter(Mandatory = $false)]$Raw)
    if ($null -eq $Raw -or "$Raw".Trim() -eq "") { return $null }
    try {
        return [DateTimeOffset]::Parse("$Raw", [System.Globalization.CultureInfo]::InvariantCulture)
    } catch {
        return $null
    }
}

if ([string]::IsNullOrWhiteSpace($UsagePath) -or $UsagePath -like "*<YOUR_*>*") {
    Write-Error "请通过 -UsagePath 传入本机真实 usage.jsonl 文件路径或 run 目录路径。"
    exit 1
}

$resolvedUsage = $UsagePath
if (Test-Path -LiteralPath $resolvedUsage -PathType Container) {
    $resolvedUsage = Join-Path $resolvedUsage "usage.jsonl"
}
if (-not (Test-Path -LiteralPath $resolvedUsage -PathType Leaf)) {
    Write-Error "未找到 usage.jsonl：$resolvedUsage"
    exit 1
}

$resolvedUsageFull = (Resolve-Path -LiteralPath $resolvedUsage).ProviderPath

# 若未显式指定 LogPath，则尝试自动读取同目录下的 log.jsonl 以提取 Pruned / Injected 指标
$resolvedLog = $LogPath
if ([string]::IsNullOrWhiteSpace($resolvedLog)) {
    $parentDir = [System.IO.Path]::GetDirectoryName($resolvedUsageFull)
    $candidateLog = Join-Path $parentDir "log.jsonl"
    if (Test-Path -LiteralPath $candidateLog -PathType Leaf) {
        $resolvedLog = $candidateLog
    }
}

$hookEvents = New-Object System.Collections.ArrayList
if (-not [string]::IsNullOrWhiteSpace($resolvedLog) -and (Test-Path -LiteralPath $resolvedLog -PathType Leaf)) {
    foreach ($line in (Get-Content -LiteralPath $resolvedLog -Encoding UTF8)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        if ($line -notmatch "memory_palace_hook") { continue }
        try {
            $entry = $line | ConvertFrom-Json
        } catch {
            continue
        }
        $eventName = Get-FirstNonNull -Obj $entry -Paths @("event", "meta.event", "data.event") -Default ""
        if ("$eventName" -ne "memory_palace_hook") { continue }
        $tsRaw = Get-FirstNonNull -Obj $entry -Paths @("ts", "timestamp", "time") -Default ""
        $tsObj = Try-ParseTime -Raw $tsRaw
        $prunedVal = Get-FirstNonNull -Obj $entry -Paths @("data.prunedRecords", "prunedRecords", "data.pruned_records") -Default $null
        $injectedVal = Get-FirstNonNull -Obj $entry -Paths @("data.injectedChars", "injectedChars", "data.injected_chars") -Default 0
        $pruneOnlyVal = Get-FirstNonNull -Obj $entry -Paths @("data.pruneOnly", "pruneOnly") -Default $false
        [void]$hookEvents.Add([PSCustomObject]@{
            Time      = $tsObj
            Pruned    = if ($null -ne $prunedVal) { [int]$prunedVal } else { $null }
            Injected  = [int]$injectedVal
            PruneOnly = [bool]$pruneOnlyVal
            Used      = $false
        })
    }
}

$rawLines = @(Get-Content -LiteralPath $resolvedUsage -Encoding UTF8 |
    Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
    Select-Object -Last $LastN)

if ($rawLines.Count -eq 0) {
    Write-Warning "usage.jsonl 中没有可统计的记录：$resolvedUsage"
    exit 0
}

$summary = New-Object System.Collections.ArrayList
foreach ($line in $rawLines) {
    try {
        $row = $line | ConvertFrom-Json
    } catch {
        continue
    }

    $usageObj = Get-PropValue -Obj $row -Path "usage"
    if ($null -eq $usageObj) { $usageObj = $row }

    $promptRaw = Get-FirstNonNull -Obj $usageObj -Paths @(
        "inputTokens", "input_tokens", "prompt_tokens", "promptTokens", "totalInputTokens"
    ) -Default (Get-FirstNonNull -Obj $row -Paths @(
        "inputTokens", "input_tokens", "prompt_tokens", "promptTokens"
    ) -Default 0)

    $cachedRaw = Get-FirstNonNull -Obj $usageObj -Paths @(
        "cachedTokens", "cached_tokens", "cache_read_input_tokens", "cacheReadTokens",
        "prompt_tokens_details.cached_tokens", "input_tokens_details.cached_tokens"
    ) -Default (Get-FirstNonNull -Obj $row -Paths @(
        "cachedTokens", "cached_tokens", "cache_read_input_tokens", "cacheReadTokens"
    ) -Default 0)

    $prompt = [double]$promptRaw
    $cached = [double]$cachedRaw
    $uncached = [Math]::Max(0.0, $prompt - $cached)
    $hitRateNum = if ($prompt -gt 0) { [Math]::Round(100.0 * $cached / $prompt, 2) } else { 0.0 }
    $eq10 = [Math]::Round($uncached + ($CacheDiscount * $cached), 1)

    $tsRaw = Get-FirstNonNull -Obj $row -Paths @("ts", "timestamp", "time") -Default ""
    $tsObj = Try-ParseTime -Raw $tsRaw
    $timeDisplay = if ($null -ne $tsObj) { $tsObj.ToLocalTime().ToString("HH:mm:ss") } else { "$tsRaw" }

    $prefixHash = [string](Get-FirstNonNull -Obj $row -Paths @("prefixHash", "prefix_hash", "usage.prefixHash") -Default "")
    if ($prefixHash.Length -gt 12) { $prefixHash = $prefixHash.Substring(0, 12) }

    $pruned = Get-FirstNonNull -Obj $row -Paths @("prunedRecords", "pruned_records", "hook.prunedRecords") -Default $null
    $injected = Get-FirstNonNull -Obj $row -Paths @("injectedChars", "injected_chars", "hook.injectedChars") -Default $null

    if ($null -eq $pruned -and $null -ne $tsObj -and $hookEvents.Count -gt 0) {
        $best = $null
        $bestDelta = [double]::PositiveInfinity
        foreach ($ev in $hookEvents) {
            if ($ev.Used -or $null -eq $ev.Time) { continue }
            $deltaSec = ($tsObj - $ev.Time).TotalSeconds
            # Hook 日志在请求发出前记录，usage.jsonl 在响应完成后落盘，允许最大 180 秒窗口匹配
            if ($deltaSec -ge -2.0 -and $deltaSec -le 180.0 -and $deltaSec -lt $bestDelta) {
                $best = $ev
                $bestDelta = $deltaSec
            }
        }
        if ($null -ne $best) {
            $best.Used = $true
            $pruned = $best.Pruned
            if ($null -eq $injected) { $injected = $best.Injected }
        }
    }

    [void]$summary.Add([PSCustomObject]@{
        Time       = $timeDisplay
        PrefixHash = if ($prefixHash) { $prefixHash } else { "-" }
        Prompt     = [int]$prompt
        Cached     = [int]$cached
        Uncached   = [int]$uncached
        HitRateNum = $hitRateNum
        HitRate    = ("{0:N2}%" -f $hitRateNum)
        Pruned     = if ($null -ne $pruned) { [int]$pruned } else { "-" }
        Injected   = if ($null -ne $injected) { [int]$injected } else { "-" }
        Eq_10pct   = $eq10
    })
}

if ($summary.Count -eq 0) {
    Write-Warning "未解析到有效的 JSON usage 记录。"
    exit 0
}

$summary |
    Select-Object Time, PrefixHash, Prompt, Cached, Uncached, HitRate, Pruned, Injected, Eq_10pct |
    Format-Table -AutoSize

$avgPrompt = [Math]::Round(($summary | Measure-Object -Property Prompt -Average).Average, 1)
$avgHit = [Math]::Round(($summary | Measure-Object -Property HitRateNum -Average).Average, 2)
$avgEq = [Math]::Round(($summary | Measure-Object -Property Eq_10pct -Average).Average, 1)
$prunedRounds = @($summary | Where-Object { $_.Pruned -is [int] -and $_.Pruned -gt 0 }).Count
$injectedRounds = @($summary | Where-Object { $_.Injected -is [int] -and $_.Injected -gt 0 }).Count

Write-Host ("=== 近 {0} 轮均值 | AvgPrompt={1} | AvgHitRate={2:N2}% | AvgEq_10pct={3} (折扣={4}) | Pruned轮次={5} | RAG注入轮次={6} ===" -f `
    $summary.Count, $avgPrompt, $avgHit, $avgEq, $CacheDiscount, $prunedRounds, $injectedRounds)
