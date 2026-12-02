param(
    [switch]$AutoPrompt,
    [switch]$Background,
    [switch]$OpenDashboard,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

$PidFile = Join-Path $RepoRoot ".sync\sync.pid"
if (Test-Path $PidFile) {
    $ExistingPidRaw = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    $ExistingPid = 0
    if ($ExistingPidRaw -and [int]::TryParse($ExistingPidRaw.Trim(), [ref]$ExistingPid) -and (Get-Process -Id $ExistingPid -ErrorAction SilentlyContinue)) {
        Write-Host "[HIT Sync] Synchronization is already running (PID $ExistingPid)." -ForegroundColor Green
        Write-Host "[HIT Sync] Dashboard: http://127.0.0.1:5055" -ForegroundColor Cyan
        if ($OpenDashboard) {
            Start-Process "http://127.0.0.1:5055"
        }
        exit 0
    }
}

if ($AutoPrompt -and -not $Yes) {
    Add-Type -AssemblyName System.Windows.Forms
    $msg = "Start Real-Time GitHub Code Synchronization for Hit-Dashboard?`n`nBranch: collab-sync`nDashboard: http://127.0.0.1:5055`n`nYou can stop anytime using stop_sync.bat or the Stop Sync button."
    $choice = [System.Windows.Forms.MessageBox]::Show(
        $msg,
        "HIT Dashboard - GitHub Sync Permission",
        [System.Windows.Forms.MessageBoxButtons]::YesNo,
        [System.Windows.Forms.MessageBoxIcon]::Question
    )
    if ($choice -ne [System.Windows.Forms.DialogResult]::Yes) {
        Write-Host "[HIT Sync] Startup declined by user." -ForegroundColor Yellow
        exit 0
    }
} elseif (-not $Yes) {
    $ans = Read-Host "Start Real-Time GitHub Sync on branch 'collab-sync'? [Y/n]"
    if ($ans -match "^[nN]") {
        Write-Host "[HIT Sync] Cancelled by user." -ForegroundColor Yellow
        exit 0
    }
}

$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    Write-Host "[HIT Sync] ERROR: Python was not found in PATH." -ForegroundColor Red
    exit 1
}
$PythonExe = $PythonCmd.Source

$ArgsList = @("sync_agent.py", "start")
if ($OpenDashboard -or $AutoPrompt) {
    $ArgsList += "--open-dashboard"
}

if ($Background) {
    $Proc = Start-Process -FilePath $PythonExe -ArgumentList $ArgsList -WorkingDirectory $RepoRoot -WindowStyle Hidden -PassThru
    Start-Sleep -Milliseconds 900
    Write-Host "[HIT Sync] Started in background (PID $($Proc.Id))." -ForegroundColor Green
    Write-Host "[HIT Sync] Dashboard: http://127.0.0.1:5055" -ForegroundColor Cyan
    Write-Host "[HIT Sync] Run .\stop_sync.bat or click 'Stop Sync' in the dashboard to stop." -ForegroundColor Gray
} else {
    & $PythonExe @ArgsList
}
