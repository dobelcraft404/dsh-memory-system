# run-kb-sync.ps1 - silent scheduled entry for tools\kb_sync.py --apply --quiet.
# ASCII-only on purpose: Windows PowerShell 5.1 reads BOM-less files as ANSI.
# A log is written only when the sync fails or prints something, so clean runs
# (triggered by the KB Auto Sync Obsidian plugin, or the optional timer) do not accumulate empty files.
[CmdletBinding()]
param(
    [string]$Root = 'D:\dsh-memory-system',
    [string]$Python = ''
)

$ErrorActionPreference = 'Stop'
$logDir = Join-Path $Root 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$taskLog = Join-Path $logDir ("task-kb-sync-{0}-{1}.log" -f $stamp, $PID)

function Write-TaskLog([string]$Line) {
    Add-Content -LiteralPath $taskLog -Value $Line -Encoding UTF8
}

trap {
    try { Write-TaskLog ("[{0}] FATAL: {1}" -f (Get-Date -Format o), $_.Exception.Message) } catch {}
    exit 1
}

function Test-PythonHealth {
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return $false }
    try {
        $probe = & $Path -c "import encodings, json, logging, re; print('ok')" 2>$null
        return ($LASTEXITCODE -eq 0 -and (($probe -join '') -match 'ok'))
    } catch {
        return $false
    }
}

function Resolve-Python {
    param([string]$Explicit)
    $candidates = @()
    if ($Explicit) { $candidates += $Explicit }
    $candidates += @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe')
    )
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }
    foreach ($candidate in $candidates) {
        if (Test-PythonHealth -Path $candidate) { return $candidate }
    }
    return $null
}

$pythonPath = Resolve-Python -Explicit $Python
if (-not $pythonPath) {
    Write-TaskLog ("[{0}] ERROR: no healthy python.exe found" -f (Get-Date -Format o))
    exit 127
}
$syncScript = Join-Path $Root 'tools\kb_sync.py'
if (-not (Test-Path -LiteralPath $syncScript)) {
    Write-TaskLog ("[{0}] ERROR: missing {1}" -f (Get-Date -Format o), $syncScript)
    exit 2
}

try {
    $previous = [Console]::OutputEncoding
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $OutputEncoding = [Text.Encoding]::UTF8
    $env:PYTHONIOENCODING = 'utf-8'
    $output = & $pythonPath -X utf8 $syncScript --root $Root --apply --quiet 2>&1
    $code = $LASTEXITCODE
    [Console]::OutputEncoding = $previous
    if ($code -ne 0 -or $output) {
        Write-TaskLog ("[{0}] kb_sync exit={1}" -f (Get-Date -Format o), $code)
        foreach ($line in @($output)) { Write-TaskLog ([string]$line) }
    }
    exit $code
} catch {
    Write-TaskLog ("[{0}] EXCEPTION: {1}" -f (Get-Date -Format o), $_.Exception.Message)
    exit 1
}
