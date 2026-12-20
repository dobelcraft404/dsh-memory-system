# register-kb-sync-task.ps1 - OPTIONAL fallback only: register DSH-Memory-KbSync (every 30 minutes).
# Not needed while the local Obsidian plugin "KB Auto Sync" handles archive edits on save.
# ASCII-only on purpose for Windows PowerShell 5.1 compatibility.
[CmdletBinding()]
param(
    [string]$Root = 'D:\dsh-memory-system',
    [string]$Python = ''
)
$ErrorActionPreference = 'Stop'
$runner = Join-Path $Root 'windows\run-kb-sync.ps1'
$hidden = Join-Path $Root 'windows\run-hidden.vbs'
$syncScript = Join-Path $Root 'tools\kb_sync.py'
foreach ($required in @($runner, $hidden, $syncScript)) {
    if (-not (Test-Path -LiteralPath $required)) { throw "Missing required file: $required" }
}
$pwshPath = (Get-Process -Id $PID).Path
if (-not $pwshPath -or -not (Test-Path -LiteralPath $pwshPath)) {
    $pwshPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
}
$wscriptPath = Join-Path $env:SystemRoot 'System32\wscript.exe'
if (-not (Test-Path -LiteralPath $wscriptPath)) { throw "wscript.exe not found" }

$arguments = @(
    '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass',
    '-File', "`"$runner`"", '-Root', "`"$Root`""
)
if ($Python) { $arguments += @('-Python', "`"$Python`"") }
$vbsArgs = @('//B', '//Nologo', "`"$hidden`"", "`"$Root`"", "`"$pwshPath`"") + $arguments

$action = New-ScheduledTaskAction -Execute $wscriptPath -Argument ($vbsArgs -join ' ') -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) `
    -RepetitionInterval (New-TimeSpan -Minutes 30) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -Hidden `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask -TaskName 'DSH-Memory-KbSync' -Action $action -Trigger $trigger `
    -Settings $settings -Force `
    -Description 'DSH memory archive <-> Obsidian INDEX sync (tools/kb_sync.py), every 30 minutes' | Out-Null
Write-Host '[tasks] Registered DSH-Memory-KbSync (every 30 minutes).'
