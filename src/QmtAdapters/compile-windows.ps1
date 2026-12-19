#Requires -Version 5.1
<#
.EXAMPLE
    & "$Repo/src/QmtAdapters/compile-windows.ps1" -DependencyPrefix $Tools -BuildDirectory $Build -RegressionProbes
    & $ProxyPython -I -B "$Repo/tests/integration/qmt_cpp_adapters/plugin_rpc.py" "$Build/QmtPluginProbe.exe" `
        --parser-smoke "$Build/QmtParserSmoke.exe" --parser-library "$Build/ParserQmtProxy.dll" `
        --dll-dir "$Tools/Library/bin"
    if ($LASTEXITCODE -ne 0) { throw 'QMT plugin regression failed.' }

    Use the Python environment from proxy/requirements.txt. The test generates
    its SDK stubs, certificates and account locally. For a non-conda prefix,
    set --dll-dir to the bin directory containing the gRPC dependency DLLs.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$DependencyPrefix,
    [Parameter(Mandatory)][string]$BuildDirectory,
    [string]$RuntimeOutput,
    [string]$RapidJsonInclude,
    [switch]$RegressionProbes,
    [Alias('Collection')][switch]$Native,
    [switch]$Core,
    [string]$ConfigureFile,
    [ValidateScript({ $_ -gt 0 })][int]$Jobs = 4
)
$ErrorActionPreference = 'Stop'
if ($Native -and (-not $RuntimeOutput -or $RegressionProbes)) {
    throw 'Use -Native with -RuntimeOutput and optionally -Core. Probes are part of the full native build.'
}
if (-not $Native -and ($Core -or $ConfigureFile)) { throw 'Use -Core and -ConfigureFile with -Native.' }

# Developers can launch from an ordinary PowerShell or an existing x64 VS shell.
if (-not [Environment]::Is64BitProcess) { throw 'Run in 64-bit PowerShell.' }
# Explicitly select one executable. Windows PowerShell can return several app
# paths (for example conda CMake followed by the VS-bundled CMake).
function Find-BuildTool([string]$Name) {
    (Get-Command $Name -CommandType Application -ErrorAction Stop | Select-Object -First 1).Path
}
function Test-MsvcEnvironment {
    $version = $env:VCToolsVersion -as [version]
    $env:VSCMD_ARG_TGT_ARCH -eq 'x64' -and $version -and $version -ge [version]'14.30' -and
        (Get-Command cl.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1)
}
if (-not (Test-MsvcEnvironment)) {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $requirement = 'Install Visual Studio 2022 or later Build Tools with the Desktop development with C++ workload. See docs/qmt-setup.md.'
    if (-not (Test-Path -LiteralPath $vswhere -PathType Leaf)) { throw $requirement }
    $vs = & $vswhere -latest -version '[17.0,)' -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | Select-Object -First 1
    if ($LASTEXITCODE -ne 0 -or -not $vs) { throw $requirement }
    if ($env:VSCMD_VER) { throw "Open a fresh 64-bit PowerShell to activate $vs. The current shell already uses a different Visual Studio environment." }
    $vcvars = Join-Path $vs 'VC\Auxiliary\Build\vcvars64.bat'
    $vars = & $env:ComSpec /d /c ('call "{0}" >nul && set' -f $vcvars)
    if ($LASTEXITCODE -ne 0) { throw 'Visual Studio x64 environment initialization failed.' }
    foreach ($line in $vars) {
        $eq = $line.IndexOf('=')
        if ($eq -gt 0) {
            [Environment]::SetEnvironmentVariable($line.Substring(0, $eq), $line.Substring($eq + 1), 'Process')
        }
    }
    if (-not (Test-MsvcEnvironment)) { throw $requirement }
}
$deps = (Resolve-Path -LiteralPath $DependencyPrefix).Path
$bin = Join-Path $deps 'bin'
if (Test-Path (Join-Path $deps 'Library\include\grpcpp\grpcpp.h') -PathType Leaf) {
    # Windows conda packages use Library for native libraries and include files.
    $env:Path = "$deps;$deps\Scripts;$env:Path"
    $deps = Join-Path $deps 'Library'
    $bin = Join-Path $deps 'bin'
}
$env:Path = "$bin;$env:Path"
if (-not $RapidJsonInclude) { $RapidJsonInclude = Join-Path $deps 'include' }
$cmake = Find-BuildTool 'cmake.exe'
$ninja = Find-BuildTool 'ninja.exe'
$compiler = Find-BuildTool 'cl.exe'
Write-Host "MSVC $env:VCToolsVersion ($compiler), CMake $cmake, Ninja $ninja"
$build = [IO.Path]::GetFullPath($BuildDirectory)
$project = if ($Native) { Split-Path -Parent $PSScriptRoot } else { $PSScriptRoot }
$probes = if ($RegressionProbes) { 'ON' } else { 'OFF' }
# Imported package paths and the original worktree persist in CMakeCache.
$fresh = @()
$cache = Join-Path $build 'CMakeCache.txt'
if (Test-Path -LiteralPath $cache -PathType Leaf) {
    $lines = Get-Content -LiteralPath $cache
    $entry = $lines | Where-Object { $_ -match '^CMAKE_PREFIX_PATH:[^=]+=' } | Select-Object -First 1
    $source = $lines | Where-Object { $_ -match '^CMAKE_HOME_DIRECTORY:[^=]+=' } | Select-Object -First 1
    if (-not $entry -or ($entry -split '=', 2)[1].Replace('/', '\') -ne $deps -or
        -not $source -or ($source -split '=', 2)[1].Replace('/', '\') -ne $project) {
        $fresh += '--fresh'
    }
}
$options = @("-DQMT_BUILD_PLUGIN_PROBE=$probes")
if ($Native) {
    $options = @()
    if ($ConfigureFile) {
        # powershell.exe -File cannot portably accept arrays. Keep paths with spaces as individual arguments.
        $decoded = ConvertFrom-Json (Get-Content -LiteralPath $ConfigureFile -Raw -Encoding UTF8)
        foreach ($option in $decoded) {
            if ($option -isnot [string] -or $option -notmatch '^-D\w+(:\w+)?=') {
                throw 'Expected an array of CMake -D definitions.'
            }
            $options += $option
        }
    }
    $coreOnly = if ($Core) { 'ON' } else { 'OFF' }
    $options += "-DWT_CORE_ONLY=$coreOnly"
}
& $cmake @fresh -S $project -B $build -G Ninja "-DCMAKE_MAKE_PROGRAM=$ninja" "-DCMAKE_PREFIX_PATH=$deps" `
    "-DQMT_RAPIDJSON_INCLUDE=$RapidJsonInclude" '-DCMAKE_BUILD_TYPE=Release' @options
if ($LASTEXITCODE -ne 0) { throw "CMake configure failed ($LASTEXITCODE)." }
$targets = @()
if ($Native) {
    & $cmake --build $build --parallel $Jobs
    if ($LASTEXITCODE -ne 0) { throw "Native build failed ($LASTEXITCODE)." }
    & $cmake --install $build --prefix $RuntimeOutput
    if ($LASTEXITCODE -ne 0) { throw "Runtime install failed ($LASTEXITCODE)." }
} else {
    $targets = @('QmtProxySdk', 'ParserQmtProxy', 'TraderQmtProxy', 'QmtParserSmoke')
    if ($RegressionProbes) { $targets += @('QmtPluginProbe') }
    & $cmake --build $build --parallel $Jobs --target @targets
    if ($LASTEXITCODE -ne 0) { throw "CMake build failed ($LASTEXITCODE)." }

    foreach ($target in $targets) {
        $dir = if ($target -eq 'QmtProxySdk') { Join-Path $build 'sdk' } else { $build }
        $extension = if ($target -in @('QmtParserSmoke', 'QmtPluginProbe')) { 'exe' } else { 'dll' }
        Get-FileHash -LiteralPath (Join-Path $dir "$target.$extension") -Algorithm SHA256
    }
}

# Freeze imported third-party DLLs from the same dependency prefix. System
# libraries remain provided by Windows. dumpbin also lists delay-load imports.
if ($RuntimeOutput) {
    New-Item -ItemType Directory -Path $RuntimeOutput -Force -ErrorAction Stop | Out-Null
    $pending = [Collections.Generic.Queue[string]]::new()
    $seen = @{}
    $owned = @{}
    if ($Native) {
        foreach ($item in (Get-ChildItem -LiteralPath $RuntimeOutput -Recurse -File)) {
            if ($item.Extension -notin @('.dll', '.exe')) { continue }
            $owned[$item.Name] = $true
            $pending.Enqueue($item.FullName)
        }
        if (-not $pending.Count) { throw 'Native runtime contains no binaries.' }
    }
    foreach ($name in $targets) {
        if ($name -like '*Smoke' -or $name -like '*Probe') { continue }
        $folder = if ($name -eq 'QmtProxySdk') { Join-Path $build 'sdk' } else { $build }
        $owned["$name.dll"] = $true
        $pending.Enqueue((Join-Path $folder "$name.dll"))
    }
    while ($pending.Count) {
        $current = $pending.Dequeue()
        $imports = & dumpbin.exe /nologo /dependents $current
        if ($LASTEXITCODE) { throw 'Cannot read native imports.' }
        foreach ($line in $imports) {
            if ($line -notmatch '^\s*([\w.+-]+\.dll)\s*$') { continue }
            $name = $Matches[1]
            if ($seen[$name] -or $owned[$name]) { continue }
            $seen[$name] = $true
            $file = Join-Path $bin $name
            if (Test-Path -LiteralPath $file -PathType Leaf) {
                Copy-Item -LiteralPath $file -Destination $RuntimeOutput
                $pending.Enqueue($file)
            } elseif ($name -notmatch '^(api|ext)-ms-' -and
                      -not (Test-Path -LiteralPath (Join-Path ([Environment]::SystemDirectory) $name))) {
                throw "Missing runtime dependency: $name"
            }
        }
    }
}
