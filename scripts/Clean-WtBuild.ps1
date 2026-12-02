[CmdletBinding()]
param([switch]$Apply, [switch]$DefinitionsOnly, [string]$StorageConfig)

# 仅配置的旧构建直属任务；冻结输入、依赖目录及查看器登记统一保护。
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($StorageConfig)) { throw '需要显式 -StorageConfig，缺少配置停止清理。' }
$rawLayout=Get-Content -LiteralPath $StorageConfig -Raw -Encoding UTF8 | ConvertFrom-Json
$storageEntry=Join-Path $rawLayout.runtime.storage_tools 'scripts\storage.py'
$validated=& $rawLayout.maintenance.python -B $storageEntry --storage-config $StorageConfig inspect
if($LASTEXITCODE -ne 0){throw '完整存储配置校验失败。'}
$snapshot=$validated | ConvertFrom-Json
$configurationSha=$snapshot.sha256.ToUpperInvariant()
if((Get-FileHash -LiteralPath $StorageConfig -Algorithm SHA256).Hash -cne $configurationSha){throw '配置在解析后变化，停止清理。'}
$cleanupRoot=[IO.Path]::GetFullPath($snapshot.paths.'maintenance.legacy_build_root')
$cleanupDrive=([IO.Path]::GetPathRoot($cleanupRoot)).Substring(0,1)
$rootItem = Get-Item -LiteralPath $cleanupRoot -Force
if ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '清理根目录为链接，停止。' }
$reportRoot = $snapshot.paths.'work.maintenance_reports'
[IO.Directory]::CreateDirectory($reportRoot) | Out-Null

if (-not ('WtBuildTreeFacts' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Collections.Generic;
public class WtBuildTreeFacts {
    public long Bytes; // 普通文件的逻辑大小，不跟随链接。
    public long Files; // 普通文件数量。
    public DateTime LastActivityUtc = DateTime.MinValue; // 全树最近的创建或修改时间。
    public bool HasReparse; // 链接需要人工核查，整项保留。
    public string Error; // 元数据读取失败时整项保留。
    void Observe(FileSystemInfo item) {
        if (item.LastWriteTimeUtc > LastActivityUtc) LastActivityUtc = item.LastWriteTimeUtc;
        if (item.CreationTimeUtc > LastActivityUtc) LastActivityUtc = item.CreationTimeUtc;
    }
    public static WtBuildTreeFacts Read(string path) {
        var result = new WtBuildTreeFacts();
        try {
            FileSystemInfo first = Directory.Exists(path) ? (FileSystemInfo)new DirectoryInfo(path) : new FileInfo(path);
            result.Observe(first);
            if ((first.Attributes & FileAttributes.ReparsePoint) != 0) { result.HasReparse = true; return result; }
            if (!(first is DirectoryInfo)) { result.Bytes = ((FileInfo)first).Length; result.Files = 1; return result; }
            var pending = new Stack<DirectoryInfo>(); pending.Push((DirectoryInfo)first);
            while (pending.Count > 0) {
                foreach (var item in pending.Pop().EnumerateFileSystemInfos()) {
                    result.Observe(item);
                    if ((item.Attributes & FileAttributes.ReparsePoint) != 0) { result.HasReparse = true; continue; }
                    if (item is DirectoryInfo) pending.Push((DirectoryInfo)item);
                    else { result.Bytes += ((FileInfo)item).Length; result.Files++; }
                }
            }
        } catch (Exception error) { result.Error = error.Message; }
        return result;
    }
}
'@
}

function Get-ReferencedProcesses([string]$ItemPath, [object[]]$Processes) {
    $referenceIds = [Collections.Generic.List[int]]::new()
    foreach ($process in $Processes) {
        if ($process.ProcessId -eq $PID) { continue }
        foreach ($source in @($process.ExecutablePath, $process.CommandLine)) {
            if ([string]::IsNullOrEmpty($source)) { continue }
            $normalized = $source.Replace('/', '\')
            $index = $normalized.IndexOf($ItemPath, [StringComparison]::OrdinalIgnoreCase)
            if ($index -lt 0) { continue }
            $next = $index + $ItemPath.Length
            if ($next -eq $normalized.Length -or $normalized[$next] -in @('\', '"', "'", ' ', "`t")) {
                $referenceIds.Add([int]$process.ProcessId); break
            }
        }
    }
    return @($referenceIds | Select-Object -Unique)
}

function Get-PermanentRoots([string]$Configuration) {
    if ([string]::IsNullOrWhiteSpace($Configuration)) { throw '需要显式 -StorageConfig；缺少配置时停止清理。' }
    $configurationPath = [IO.Path]::GetFullPath($Configuration)
    $layout = Get-Content -LiteralPath $configurationPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $layout.runtime.PSObject.Properties['viewer_root']) { throw '已采用查看器配置缺失，停止清理。' }
    $entry = Join-Path $layout.runtime.storage_tools 'scripts\storage_retention.py'
    $raw = & $layout.maintenance.python -B $entry --storage-config $configurationPath references
    if ($LASTEXITCODE -ne 0) { throw '当前引用读取失败，停止清理。' }
    $references = $raw | ConvertFrom-Json
    if ($references.storage_sha256.ToUpperInvariant() -cne $configurationSha) { throw '引用读取期间配置变化，停止清理。' }
    foreach ($path in @($references.paths)) {
        if ($path -isnot [string] -or -not [IO.Path]::IsPathRooted($path)) { throw '保护路径错误，停止清理。' }
    }
    return @($references.paths)
}

function Test-PermanentReference([string]$ItemPath, [string[]]$Roots) {
    foreach ($protectedPath in $Roots) {
        if ($protectedPath -ieq $ItemPath -or $protectedPath.StartsWith($ItemPath + '\', [StringComparison]::OrdinalIgnoreCase) -or $ItemPath.StartsWith($protectedPath + '\', [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

if ($DefinitionsOnly) { return }
$permanentRoots = @(Get-PermanentRoots $StorageConfig)
$processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
$cutoffUtc = [DateTime]::UtcNow.AddHours(-24)
$records = [Collections.Generic.List[object]]::new()
$freeBefore = (Get-Volume -DriveLetter $cleanupDrive).SizeRemaining
foreach ($item in Get-ChildItem -LiteralPath $cleanupRoot -Force) {
    $resolved = [IO.Path]::GetFullPath($item.FullName)
    if ([IO.Path]::GetDirectoryName($resolved) -ine $cleanupRoot) { throw "清理项越界：$resolved" }
    $facts = [WtBuildTreeFacts]::Read($resolved)
    $processIds = @(Get-ReferencedProcesses $resolved $processes)
    $reason = if (Test-PermanentReference $resolved $permanentRoots) { 'AdoptedDependency' } elseif ($facts.Error) { 'Unreadable' } elseif ($facts.HasReparse) { 'ContainsLink' } elseif ($processIds.Count) { 'RunningDependency' } elseif ($facts.LastActivityUtc -ge $cutoffUtc) { 'Recent' } else { 'Eligible' }
    $record = [pscustomobject]@{Path=$resolved; Bytes=$facts.Bytes; Files=$facts.Files; LastActivityUtc=$facts.LastActivityUtc; Reason=$reason; ProcessIds=$processIds; Error=$facts.Error; Result='Kept'}
    if ($Apply -and $reason -eq 'Eligible') {
        # 删除前重查进程与文件活动，避免沿用过期的预览清单。
        $currentConfigurationSha=(Get-FileHash -LiteralPath $StorageConfig -Algorithm SHA256).Hash
        if($currentConfigurationSha -cne $configurationSha){throw '配置在扫描后变化，停止清理。'}
        $currentProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop)
        $currentFacts = [WtBuildTreeFacts]::Read($resolved)
        $currentReferences = @(Get-ReferencedProcesses $resolved $currentProcesses)
        if ((Test-PermanentReference $resolved @(Get-PermanentRoots $StorageConfig)) -or $currentFacts.Error -or $currentFacts.HasReparse -or $currentFacts.LastActivityUtc -ge [DateTime]::UtcNow.AddHours(-24) -or $currentReferences.Count) {
            $record.Result = 'ChangedSinceScan'
        } else {
            try {
                Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction Stop
                $record.Result = if (Test-Path -LiteralPath $resolved) { 'StillPresent' } else { 'Removed' }
            } catch { $record.Result='Failed'; $record.Error=$_.Exception.Message }
        }
    }
    $records.Add($record)
}
$report = [pscustomobject]@{Root=$cleanupRoot; Apply=[bool]$Apply; GeneratedUtc=[DateTime]::UtcNow; CutoffUtc=$cutoffUtc; FreeBeforeBytes=$freeBefore; FreeAfterBytes=(Get-Volume -DriveLetter $cleanupDrive).SizeRemaining; Items=@($records.ToArray())}
$reportPath = Join-Path $reportRoot ((Get-Date -Format 'yyyyMMdd-HHmmss') + $(if ($Apply) {'-apply.json'} else {'-preview.json'}))
$report | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $reportPath -Encoding utf8
$records | Group-Object Reason | ForEach-Object { [pscustomobject]@{Reason=$_.Name; Count=$_.Count; GB=[Math]::Round(($_.Group | Measure-Object Bytes -Sum).Sum / 1GB,2)} } | Format-Table -AutoSize
Write-Output "Report: $reportPath"
if ($Apply) {
    $records | Group-Object Result | Select-Object Name,Count | Format-Table -AutoSize
    if (@($records | Where-Object {$_.Result -in @('Failed','StillPresent')}).Count) { throw '部分清理失败，详见报告。' }
}
