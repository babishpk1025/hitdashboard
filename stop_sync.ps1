$ErrorActionPreference = "SilentlyContinue"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

$PythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
if ($PythonExe) {
    & $PythonExe sync_agent.py stop
} else {
    $PidFile = Join-Path $RepoRoot ".sync\sync.pid"
    if (Test-Path $PidFile) {
        $PidVal = Get-Content $PidFile | Select-Object -First 1
        if ($PidVal) { Stop-Process -Id $PidVal -Force }
        Remove-Item $PidFile -Force
        Write-Host "[HIT Sync] Stopped PID $PidVal."
    } else {
        Write-Host "[HIT Sync] Not running."
    }
}
