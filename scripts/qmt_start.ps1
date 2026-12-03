#requires -Version 5.1
[CmdletBinding()]
param([string]$Root)

$ErrorActionPreference = 'Stop'

function Read-DeploymentJson([string]$Path) {
    try {
        Get-Content -Raw -Encoding UTF8 -LiteralPath $Path | ConvertFrom-Json
    } catch {
        throw "Cannot read deployment JSON: $Path"
    }
}

function Invoke-DeploymentCommand([string]$Executable, [string[]]$Arguments, [string]$Action) {
    $output = & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Action failed (exit $LASTEXITCODE)."
    }
    ($output -join "`n") | ConvertFrom-Json
}

$repo = Split-Path -Parent $PSScriptRoot
$localRoot = Join-Path $repo '.qmt-runtime'
$paths = Read-DeploymentJson (Join-Path $localRoot 'deployment-input.json')
$base = if ($paths.runtime_root) { $paths.runtime_root } else { $localRoot }
if (!$Root) {
    $Root = Join-Path $base 'materials/market-readonly-01'
}
$Root = (Resolve-Path -LiteralPath $Root).ProviderPath
$hostPython = Join-Path $base 'host/Scripts/python.exe'
$wtService = Join-Path $base 'wt/Scripts/guanheng-wt-service.exe'
foreach ($file in @($hostPython, $wtService)) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Deployment executable missing: $file"
    }
}

$pair = Join-Path $Root 'pair'
$account = (Read-DeploymentJson (Join-Path $pair 'deployment.json')).host
if ($account.writes_enabled -isnot [bool] -or $account.writes_enabled) {
    throw 'Expected a read-only account pair.'
}
$session = (Get-Process -Id $PID).SessionId
$pairedSession = $account.transport.windows_session_id
if ($pairedSession -isnot [int] -and $pairedSession -isnot [long]) {
    throw 'The account pair does not record a valid Windows session ID.'
}
if ($session -ne $pairedSession) {
    throw "Windows session differs from the pair (current $session, paired $pairedSession)."
}
$strategy = $account.trade_binding.strategy_name
$market = Join-Path $PSScriptRoot 'qmt_market.py'
# 复用市场入口对配对及四个角色的核验。QMT 未运行时，接口可暂未连接。
$marketState = Invoke-DeploymentCommand $hostPython @('-I', '-B', $market, 'status', '--root', $Root) 'Market pair check'

$servicePath = Join-Path $Root 'service.json'
$service = Read-DeploymentJson $servicePath
$wtState = Invoke-DeploymentCommand $wtService @('status', '--service-config', $servicePath) 'WT status'
if ($wtState.state -eq 'status_read_pending') {
    throw 'WT status is busy. Run this script again when the current WT operation finishes.'
}

# WT start 沿当前代恢复。校验实际将采用的运行配置，避免启动另一套配对。
$runtimePath = $service.bootstrap_configuration
$runtimeSha = $service.bootstrap_configuration_sha256
if ($wtState.current) {
    $generationPath = Join-Path $service.generation_root "$($wtState.current.wt_control_id)/generation.json"
    if (Test-Path -LiteralPath $generationPath -PathType Leaf) {
        $runtimePath = (Read-DeploymentJson $generationPath).runtime_configuration
    }
    $runtimeSha = $wtState.current.wt_configuration_sha256
}
if ((Get-FileHash -LiteralPath $runtimePath).Hash -ne $runtimeSha) {
    throw 'WT runtime configuration SHA256 differs.'
}
$runtime = Read-DeploymentJson $runtimePath
$tradeHost = $runtime.components.trade_host
if (@($runtime.components.PSObject.Properties.Name).Count -ne 1 -or $tradeHost.kind -ne 'qmt_trade') {
    throw 'Expected a WT runtime with only the QMT account Host.'
}
if ((Get-FileHash -LiteralPath $tradeHost.descriptor).Hash -ne $tradeHost.sha256) {
    throw 'WT account Host descriptor SHA256 differs.'
}
$descriptor = Read-DeploymentJson $tradeHost.descriptor
$manifestSha = (Get-FileHash -LiteralPath (Join-Path $pair 'manifest.json')).Hash
if ($descriptor.pair_directory -ne $pair -or $descriptor.pair_manifest_sha256 -ne $manifestSha) {
    throw 'WT account Host and market Hosts must use the same pair.'
}

$started = Invoke-DeploymentCommand $wtService @('start', '--service-config', $servicePath) 'WT start'
if (!$started.ready -or !$started.components.trade_host.ready) {
    throw "WT account Host is not ready (WT state: $($started.state))."
}

Write-Host "WT account Host is ready. Once the market Hosts are listening, run '$strategy' in QMT terminal mode."
$marketReady = $marketState.quotes.fresh -and $marketState.quotes.connected
foreach ($role in @('history', 'analysis', 'batch', 'reference')) {
    $marketReady = $marketReady -and $marketState.endpoints.$role.binding_verified
}
if ($marketReady) {
    Write-Host 'The market Hosts already serve the authenticated pair.'
    return
}

Write-Host 'Keep this window open for the market Hosts.'
& $hostPython -I -B $market serve --root $Root
if ($LASTEXITCODE -ne 0) {
    throw "Market Hosts exited (exit $LASTEXITCODE). Check their output. The WT account Host remains running."
}
