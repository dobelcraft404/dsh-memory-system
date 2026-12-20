param(
    [string]$Workspace = (Get-Location).Path,
    [string[]]$Targets = @((Split-Path $PSScriptRoot -Parent))
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$log = Join-Path $env:TEMP 'grant-elevated.log'
function Log($m) { $m | Tee-Object -FilePath $log -Append }

Log "start $(Get-Date -Format o)"
Log ("admin=" + ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole('Administrators'))

& node $PSCommandPath.Replace('.ps1','.mjs') $Workspace @Targets *>&1 | ForEach-Object { Log $_ }

Log '--- icacls 检查 ---'
foreach ($target in $Targets) {
    & icacls $target *>&1 | Select-String -Pattern 'Mandatory|S-1-16' | ForEach-Object { Log $_.Line.Trim() }
}
Log "done $(Get-Date -Format o)"
