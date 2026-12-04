# Discovers the installed wtpy package and tests a private copy with the new Porter.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ProxyPython,
    [Parameter(Mandatory)][string]$WtPython,
    [Parameter(Mandatory)][string]$Pair,
    [Parameter(Mandatory)][string]$Porter,
    [Parameter(Mandatory)][string[]]$DependencyBin,
    [Parameter(Mandatory)][string]$Output,
    [string]$NativeTraceDll,
    [string]$StockCode = '510300.SH',
    [string]$HistoryFirstDay = '20241105',
    [string]$HistoryLastDay = '20241122',
    [string]$Start = '202411110930',
    [string]$End = '202411221500'
)
$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$ProxyPython = (Resolve-Path $ProxyPython).Path
$WtPython = (Resolve-Path $WtPython).Path
$Pair = (Resolve-Path $Pair).Path
$Porter = (Resolve-Path $Porter).Path
$DependencyBin = @($DependencyBin | ForEach-Object { (Resolve-Path $_).Path })
if ((Split-Path $Porter -Leaf) -ine 'WtBtPorter.dll') { throw 'Expected a freshly built WtBtPorter.dll' }
if (Test-Path -LiteralPath $Output) { throw 'Choose a new verification directory' }
$Case = (New-Item -ItemType Directory -Path $Output).FullName
$Evidence = Join-Path $Case 'source'
& $ProxyPython -B (Join-Path $Repo 'src/QmtAdapters/qmt_proxy.py') history-evidence --pair $Pair --code $StockCode --first-day $HistoryFirstDay --last-day $HistoryLastDay --out $Evidence
if ($LASTEXITCODE) { throw 'QMT source verification failed' }

# Retain the installed Python dependencies and isolate the native loader used for this run.
$Source = & $WtPython -I -B -c "import importlib.util,pathlib; print(pathlib.Path(importlib.util.find_spec('wtpy').origin).parent)"
if ($LASTEXITCODE -or !(Test-Path -LiteralPath $Source -PathType Container)) { throw 'wtpy package missing' }
$Site = (New-Item -ItemType Directory -Path (Join-Path $Case 'site')).FullName
Copy-Item -Recurse -LiteralPath $Source -Destination (Join-Path $Site 'wtpy')
$Targets = @(Get-ChildItem -LiteralPath (Join-Path $Site 'wtpy/wrapper') -Filter 'WtBtPorter.dll' -Recurse | Where-Object { $_.Directory.Name -eq 'x64' })
if ($Targets.Count -ne 1) { throw 'Expected one x64 WtBtPorter.dll in the isolated wtpy package' }
Copy-Item -Force -LiteralPath $Porter -Destination $Targets[0].FullName
$Launcher = Join-Path $Repo 'src/QmtAdapters/wtpy_windows.py'
$Launch = @('--site', $Site, '--porter', $Porter)
foreach ($Directory in $DependencyBin) { $Launch += @('--dll-dir', $Directory) }
if ($NativeTraceDll) { $Launch += @('--trace-dll', $NativeTraceDll) }
$WtSymbol = (@{SH='SSE'; SZ='SZSE'})[$StockCode.Split('.')[1]] + '.ETF.' + $StockCode.Split('.')[0]
& $WtPython -I -B $Launcher @Launch (Join-Path $PSScriptRoot 'run_backtest.py') --config (Join-Path $PSScriptRoot 'example/configbt.json') --loader (Join-Path $Evidence 'loader.json') --source-bars (Join-Path $Evidence 'source-bars.csv') --symbol $WtSymbol --log (Join-Path $Repo 'dist/WtBtRunner/logcfgbt.yaml') --built-porter $Porter --start $Start --end $End --output (Join-Path $Case 'replay')
if ($LASTEXITCODE) { throw 'Native wtpy playback or reference comparison failed' }
Get-Content -Raw -LiteralPath (Join-Path $Case 'replay/result.json')
