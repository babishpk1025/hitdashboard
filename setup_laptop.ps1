$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

Write-Host "=== HIT Dashboard - Multi-Laptop Sync Setup ===" -ForegroundColor Cyan

# 1. Verify Git & Python
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "ERROR: Git is not installed or not in PATH." -ForegroundColor Red
    exit 1
}
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "ERROR: Python is not installed or not in PATH." -ForegroundColor Red
    exit 1
}

# 2. Verify Git Credential Manager
$credHelper = (git config --get credential.helper 2>$null)
if (-not $credHelper) {
    Write-Host "Configuring Git Credential Manager (secure credential storage)..." -ForegroundColor Yellow
    git config --global credential.helper manager
} else {
    Write-Host "Git Credential Helper: $credHelper" -ForegroundColor Green
}

# 3. Verify Git author identity
$gitName = (git config --get user.name 2>$null)
$gitEmail = (git config --get user.email 2>$null)
if (-not $gitName) {
    $gitName = Read-Host "Enter your Git author name (e.g. Babish K)"
    git config user.name "$gitName"
}
if (-not $gitEmail) {
    $gitEmail = Read-Host "Enter your Git author email"
    git config user.email "$gitEmail"
}
Write-Host "Git Identity: $gitName <$gitEmail>" -ForegroundColor Green

# 4. Install Python dependencies
Write-Host "Installing Python dependencies (including watchdog)..." -ForegroundColor Cyan
python -m pip install -r requirements.txt

# 5. Fetch & switch to collab-sync branch safely
Write-Host "Fetching remote branches from origin..." -ForegroundColor Cyan
git fetch origin
$currentBranch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($currentBranch -ne "collab-sync") {
    $ans = Read-Host "Current branch is '$currentBranch'. Switch to shared 'collab-sync' branch? [Y/n]"
    if ($ans -notmatch "^[nN]") {
        $hasLocalBranch = git show-ref --verify --quiet refs/heads/collab-sync
        if ($LASTEXITCODE -eq 0) {
            git checkout collab-sync
        } else {
            git checkout -b collab-sync origin/collab-sync
        }
    }
}

# 6. Exclude local SQLite database from real-time sync
$trackedDb = git ls-files students.db
if ($trackedDb) {
    git update-index --skip-worktree students.db
    Write-Host "Marked 'students.db' as skip-worktree (excluded from sync)." -ForegroundColor Green
}

# 7. Check .env
if (-not (Test-Path ".env")) {
    Write-Host "WARNING: '.env' not found! Copy '.env.example' to '.env' and fill your private credentials locally." -ForegroundColor Yellow
    Write-Host "NEVER commit '.env' to GitHub." -ForegroundColor Yellow
} else {
    Write-Host "Local '.env' detected (protected by .gitignore)." -ForegroundColor Green
}

Write-Host "`nSetup complete! Run .\start_sync.bat to start Real-Time Sync and open the Dashboard." -ForegroundColor Green
