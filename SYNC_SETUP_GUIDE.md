# Real-Time Multi-Laptop GitHub Synchronization Guide

This project includes a safe, real-time collaborative GitHub synchronization system designed for teams using **Google Antigravity** across multiple Windows laptops.

---

## 1. Architecture Overview

- **Shared Repository**: `https://github.com/babishpk1025/hitdashboard.git`
- **Shared Sync Branch**: `collab-sync` (protects `main` for reviewed releases/merges)
- **Change Detection (`sync_tool/engine.py`)**:
  - Uses `watchdog` to immediately detect **created**, **modified**, **renamed**, and **deleted** files.
  - Waits **4 seconds** (configurable in `sync_config.json`, `3–5s` window) after the last save before committing and pushing.
- **Automatic Download**:
  - Polls `origin/collab-sync` every **6 seconds** (`target 5–10s` end-to-end sync delay).
  - Performs safe fast-forward merges (`git merge --ff-only`) when the working tree is clean, or clean rebases (`git rebase`) **only** when local and remote edits touch **different files**.
- **Conflict Protection (Zero Silent Overwrites)**:
  - Before pulling or pushing, compares locally modified files against remotely updated files.
  - If two laptops edit the **same file**, auto-sync **pauses immediately**, sends a **Windows notification**, and highlights the conflict in the Synchronization Dashboard with diff inspection and `.remote` copy comparison tools.
  - Never uses `git push --force`, `git reset --hard`, or automatic conflicting merges.
- **Concurrency Safety**:
  - Serializes all Git commands with an internal thread lock, `.sync/git_op.lock`, and `.git/index.lock` checks so simultaneous Git operations cannot collide.
- **Security Guardrails (`sync_tool/security.py`)**:
  - Respects `.gitignore` (`git check-ignore`).
  - Explicitly blocks `.env`, `.env.*` (except `.env.example`), `*.db`, `*.sqlite*`, private keys (`*.pem`, `*.key`, `id_rsa*`), and credential JSON files.
  - Scans every modified/created file for hardcoded API keys, GitHub tokens, Supabase secret keys, private key blocks, and database passwords before staging.
  - Uses **Windows Git Credential Manager** (`credential.helper=manager`) — no passwords or tokens are stored in project files.
  - Marks `students.db` with `git update-index --skip-worktree` on each laptop to avoid binary SQLite conflicts.

---

## 2. Files Added

| File | Purpose |
|---|---|
| `sync_config.json` | Team sync settings (branch `collab-sync`, 4s debounce, 6s poll, port `5055`) |
| `sync_agent.py` | CLI & background daemon (`start`, `stop`, `status`, `sync-now`) |
| `sync_tool/engine.py` | Watchdog watcher, lock manager, safe fetch/commit/rebase/push, conflict detector |
| `sync_tool/security.py` | `.gitignore` + secret scanner + credential helper verification |
| `sync_tool/dashboard.py` | Local web server (`http://127.0.0.1:5055`) serving the Synchronization Dashboard |
| `sync_tool/templates/dashboard.html` | Live Synchronization Dashboard UI |
| `sync_tool/notifier.py` | Windows desktop notification helper |
| `start_sync.bat` / `start_sync.ps1` | Windows startup script (asks permission, starts daemon, opens dashboard) |
| `stop_sync.bat` / `stop_sync.ps1` | Clean stop mechanism |
| `setup_laptop.bat` / `setup_laptop.ps1` | One-time onboarding script for each teammate's laptop |
| `.vscode/tasks.json` | Antigravity / VS Code folder-open startup task (prompts user permission) |

---

## 3. Setting Up Each Laptop

### Laptop 1 (Primary Laptop — Already Initialized)
1. Ensure you are on branch `collab-sync` (`git branch`).
2. Start sync anytime by double-clicking **`start_sync.bat`** or running:
   ```powershell
   .\start_sync.ps1 -Background -OpenDashboard
   ```
3. Open the Synchronization Dashboard at **http://127.0.0.1:5055**.

### Laptop 2 (and Additional Team Laptops)
1. Clone the repository (if not already cloned):
   ```powershell
   git clone https://github.com/babishpk1025/hitdashboard.git
   cd Hit-Dashboard
   ```
2. Run **`setup_laptop.bat`** (or `.\setup_laptop.ps1`). It will:
   - Verify Git and Python
   - Enable Git Credential Manager (`credential.helper=manager`)
   - Configure your Git `user.name` and `user.email`
   - Install `requirements.txt` (including `watchdog`)
   - Switch to the shared `collab-sync` branch
   - Apply `--skip-worktree` to `students.db`
3. Copy `.env.example` to `.env` locally and add your real credentials (`.env` is never uploaded).
4. Start synchronization using **`start_sync.bat`** (sign into GitHub via Git Credential Manager if prompted on first push/fetch).

---

## 4. Automatic Startup on Project Open (With Permission)

`.vscode/tasks.json` defines `"Start GitHub Sync (With Permission)"` with `"runOn": "folderOpen"`.
When you open the project in Google Antigravity / VS Code:
1. Allow automatic tasks when the IDE prompts (one-time per workspace).
2. A permission dialog asks whether to start Real-Time GitHub Synchronization on `collab-sync`.
3. Click **Yes** to start in the background and open the dashboard at `http://127.0.0.1:5055`.

### Stopping Synchronization
You can stop synchronization cleanly at any time using any of these methods:
- Click the red **Stop Sync** button on the Synchronization Dashboard (`http://127.0.0.1:5055`).
- Double-click **`stop_sync.bat`** (or run `.\stop_sync.ps1`).
- Run `python sync_agent.py stop`.
- Or run the IDE task **`Stop GitHub Sync`**.

---

## 5. Resolving Conflicts Safely

If two laptops modify the **same file** at the same time:
1. Auto-sync **pauses** without overwriting either laptop's work.
2. Both the **Windows notification** and the **Synchronization Dashboard** display a red Conflict Warning showing the file and remote author/commit.
3. On the dashboard, you can:
   - Click **Compare Diff** to inspect local vs remote changes.
   - Click **Save `.remote` Copy** to save `<filename>.remote` beside your file and compare side-by-side in Antigravity.
   - Click **Merge in Editor (Git Markers)** to safely commit your local snapshot first and open standard Git conflict markers (`<<<<<<<` / `=======` / `>>>>>>>`) in Antigravity, then click **Complete Merge & Push** after resolving.
   - Or manually reconcile your local file and click **Keep My Resolved File & Merge Remote**.

*(Remember to delete any temporary `.remote` comparison file after resolving if you don't want it synced.)*

---

## 6. Two-Laptop Verification Checklist

1. **Both laptops on `collab-sync`**: Run `python sync_agent.py status` on both laptops and confirm `Online`, branch `origin/collab-sync`, and `Credential Helper: manager`.
2. **Laptop A -> Laptop B**:
   - Edit or create a test file (e.g. `sync_test.txt`) on Laptop A and save.
   - Within ~4–5s, Laptop A's dashboard logs `Pushed to GitHub`.
   - Within ~5–10s total, Laptop B's dashboard logs `Downloaded Updates` and `sync_test.txt` appears/updates automatically on Laptop B.
3. **Laptop B -> Laptop A**:
   - Edit `sync_test.txt` on Laptop B and save (or rename/delete it).
   - Confirm Laptop A receives the update/rename/deletion within ~5–10s.
4. **Conflict Test**:
   - Pause or disconnect Wi-Fi briefly on Laptop B, edit `README.md` on both Laptop A (pushed) and Laptop B, reconnect Laptop B -> confirm Conflict Warning triggers on Laptop B and neither file is overwritten.
5. **Security Test**:
   - Edit `.env` -> confirm `Pending Local Changes` remains `0` and `.env` is never committed or pushed.
6. **Merging to `main` (When Team Is Ready)**:
   ```powershell
   git checkout main
   git pull origin main
   git merge collab-sync
   git push origin main
   git checkout collab-sync
   ```
