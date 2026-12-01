param(
    [Parameter(Mandatory=$true)][string]$StorageConfig,
    [switch]$Apply
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
$layout=Get-Content -LiteralPath $StorageConfig -Raw -Encoding UTF8 | ConvertFrom-Json
if($layout.schema -cne 'guanheng.storage-layout.v1'){throw '存储配置版本错误'}
$maintenancePython=[string]$layout.maintenance.python
$entry=Join-Path $layout.runtime.storage_tools 'scripts\storage_retention.py'
if(-not(Test-Path -LiteralPath $maintenancePython -PathType Leaf) -or -not(Test-Path -LiteralPath $entry -PathType Leaf)){throw '维护程序缺失'}
$parameters=@('-B',$entry,'--storage-config',$StorageConfig,'sweep')
if($Apply){$parameters+='--apply'}
& $maintenancePython @parameters
exit $LASTEXITCODE
