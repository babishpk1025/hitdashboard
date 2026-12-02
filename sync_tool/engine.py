"""Core Real-Time Multi-Laptop Git Synchronization Engine."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .config import SyncConfig, load_config
from .notifier import notify_windows
from .security import (
    check_git_credential_manager,
    is_path_blocked,
    normalize_rel,
    scan_file_for_secrets,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


@dataclass
class ConflictInfo:
    file: str
    local_status: str
    remote_commits: List[Dict[str, str]] = field(default_factory=list)
    detected_at: str = ""
    message: str = ""


@dataclass
class ActivityEntry:
    timestamp: str
    level: str  # info, success, warning, error, security
    action: str
    detail: str


class RepoWatchHandler(FileSystemEventHandler):
    """Watchdog event handler detecting created, modified, renamed, and deleted files."""

    def __init__(self, engine: "SyncEngine") -> None:
        super().__init__()
        self.engine = engine

    def _handle(self, event: FileSystemEvent, kind: str, dest: Optional[str] = None) -> None:
        if event.is_directory:
            return
        self.engine.on_fs_event(kind, event.src_path, dest)

    def on_created(self, event: FileSystemEvent) -> None:
        self._handle(event, "created")

    def on_modified(self, event: FileSystemEvent) -> None:
        self._handle(event, "modified")

    def on_deleted(self, event: FileSystemEvent) -> None:
        self._handle(event, "deleted")

    def on_moved(self, event: FileSystemEvent) -> None:
        self._handle(event, "renamed", getattr(event, "dest_path", None))


class SyncEngine:
    """Thread-safe, lock-protected real-time GitHub synchronization engine."""

    def __init__(self, cfg: Optional[SyncConfig] = None) -> None:
        self.cfg = cfg or load_config()
        os.makedirs(self.cfg.sync_dir, exist_ok=True)

        self.hostname = socket.gethostname()
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._debounce_timer: Optional[threading.Timer] = None
        self._pending_fs_events: Dict[str, str] = {}
        self._suppress_watcher_until = 0.0

        self._observer: Optional[Observer] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._lan_thread: Optional[threading.Thread] = None

        self.paused = False
        self.running = False
        self.repo_url = ""
        self.current_branch = ""
        self.expected_branch = self.cfg.branch
        self.git_user_name = ""
        self.git_user_email = ""
        self.credential_helper = ""
        self.credential_ok = False

        self.online = True
        self.last_sync_time = "Never"
        self.last_upload_time = "Never"
        self.last_download_time = "Never"
        self.upload_status = "Idle"
        self.download_status = "Idle"
        self.pending_changes: List[Dict[str, str]] = []
        self.security_warnings: List[str] = []
        self.conflicts: List[ConflictInfo] = []
        self.merge_in_progress = False
        self.ahead_count = 0
        self.behind_count = 0
        self.last_commit_sha = ""
        self.last_commit_msg = ""
        self.peers: Dict[str, Dict[str, Any]] = {}
        self.activity: List[ActivityEntry] = []

    # ── Logging & State Persistence ────────────────────────────────────

    def _log(self, level: str, action: str, detail: str) -> None:
        ts = utc_now_iso()
        entry = ActivityEntry(timestamp=ts, level=level, action=action, detail=detail)
        with self._state_lock:
            self.activity.insert(0, entry)
            self.activity = self.activity[:60]
        try:
            with open(self.cfg.log_file, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] [{level.upper()}] {action}: {detail}\n")
        except OSError:
            pass

    def _save_state_snapshot(self) -> None:
        try:
            data = self.get_status_dict()
            tmp = self.cfg.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.cfg.state_file)
        except OSError:
            pass

    def get_status_dict(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "running": self.running,
                "paused": self.paused,
                "hostname": self.hostname,
                "repo_root": self.cfg.repo_root,
                "repo_url": self.repo_url,
                "remote": self.cfg.remote,
                "current_branch": self.current_branch,
                "expected_branch": self.expected_branch,
                "branch_mismatch": bool(
                    self.current_branch and self.current_branch != self.expected_branch
                ),
                "git_user": f"{self.git_user_name} <{self.git_user_email}>".strip(),
                "credential_ok": self.credential_ok,
                "credential_helper": self.credential_helper,
                "online": self.online,
                "last_sync_time": self.last_sync_time,
                "last_upload_time": self.last_upload_time,
                "last_download_time": self.last_download_time,
                "upload_status": self.upload_status,
                "download_status": self.download_status,
                "pending_changes": list(self.pending_changes),
                "pending_count": len(self.pending_changes),
                "ahead_count": self.ahead_count,
                "behind_count": self.behind_count,
                "last_commit_sha": self.last_commit_sha,
                "last_commit_msg": self.last_commit_msg,
                "conflicts": [asdict(c) for c in self.conflicts],
                "merge_in_progress": self.merge_in_progress,
                "security_warnings": list(self.security_warnings),
                "debounce_seconds": self.cfg.debounce_seconds,
                "poll_interval_seconds": self.cfg.poll_interval_seconds,
                "peers": list(self._active_peers_locked()),
                "activity": [asdict(a) for a in self.activity[:30]],
            }

    def _active_peers_locked(self) -> List[Dict[str, Any]]:
        now = time.time()
        active = []
        stale = []
        for host, info in self.peers.items():
            if now - info.get("last_seen", 0) > 35:
                stale.append(host)
            else:
                active.append(info)
        for host in stale:
            self.peers.pop(host, None)
        return active

    # ── Safe Git Execution & Locks ─────────────────────────────────────

    def _acquire_file_lock(self, timeout: float = 15.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                fd = os.open(self.cfg.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                return True
            except FileExistsError:
                # Check if lock is stale (> 60s old)
                try:
                    age = time.time() - os.path.getmtime(self.cfg.lock_file)
                    if age > 60:
                        os.remove(self.cfg.lock_file)
                        continue
                except OSError:
                    pass
                time.sleep(0.2)
            except OSError:
                return False
        return False

    def _release_file_lock(self) -> None:
        try:
            if os.path.exists(self.cfg.lock_file):
                os.remove(self.cfg.lock_file)
        except OSError:
            pass

    def _wait_for_git_index_lock(self, timeout: float = 8.0) -> bool:
        index_lock = os.path.join(self.cfg.repo_root, ".git", "index.lock")
        deadline = time.time() + timeout
        while os.path.exists(index_lock):
            if time.time() >= deadline:
                return False
            time.sleep(0.25)
        return True

    def _git(self, args: List[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
        # Guard against forbidden destructive flags anywhere in code paths
        forbidden = {"--force", "-f", "--hard", "reset", "push --force"}
        for a in args:
            if a in ("--force", "--force-with-lease"):
                raise ValueError(f"Forbidden destructive git flag: {a}")
        if args[:2] == ["reset", "--hard"]:
            raise ValueError("Forbidden destructive git reset --hard")

        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_EDITOR": "true",
            "GIT_SEQUENCE_EDITOR": "true",
        }
        return subprocess.run(
            ["git", *args],
            cwd=self.cfg.repo_root,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            encoding="utf-8",
            errors="replace",
        )

    def _git_bytes(self, args: List[str], timeout: float = 15.0) -> subprocess.CompletedProcess[bytes]:
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_EDITOR": "true",
            "GIT_SEQUENCE_EDITOR": "true",
        }
        return subprocess.run(
            ["git", *args],
            cwd=self.cfg.repo_root,
            capture_output=True,
            timeout=timeout,
            env=env,
        )

    # ── Git Status & Metadata Helpers ──────────────────────────────────

    def _read_metadata(self) -> None:
        remote_res = self._git(["remote", "get-url", self.cfg.remote])
        branch_res = self._git(["rev-parse", "--abbrev-ref", "HEAD"])
        name_res = self._git(["config", "--get", "user.name"])
        email_res = self._git(["config", "--get", "user.email"])
        head_res = self._git(["log", "-1", "--format=%h|%s"])
        cred_ok, cred_helper = check_git_credential_manager(self.cfg.repo_root)

        merge_head = os.path.join(self.cfg.repo_root, ".git", "MERGE_HEAD")
        with self._state_lock:
            self.repo_url = remote_res.stdout.strip() if remote_res.returncode == 0 else "Unknown"
            self.current_branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "Unknown"
            self.git_user_name = name_res.stdout.strip()
            self.git_user_email = email_res.stdout.strip()
            self.credential_ok = cred_ok
            self.credential_helper = cred_helper
            self.merge_in_progress = os.path.exists(merge_head)
            if head_res.returncode == 0 and "|" in head_res.stdout:
                sha, msg = head_res.stdout.strip().split("|", 1)
                self.last_commit_sha = sha
                self.last_commit_msg = msg

    def _ensure_skip_worktree(self) -> None:
        """Ensure excluded binary DB files (like students.db) stay skip-worktree on every laptop."""
        for rel in self.cfg.skip_worktree_files:
            ls_res = self._git(["ls-files", "--error-unmatch", "--", rel])
            if ls_res.returncode == 0:
                self._git(["update-index", "--skip-worktree", "--", rel])

    def _parse_porcelain_changes(self) -> List[Dict[str, str]]:
        """Parse `git status --porcelain=v1 -z` into structured pending changes."""
        res = self._git_bytes(["status", "--porcelain=v1", "-z", "-uall"])
        if res.returncode != 0:
            return []

        tokens = res.stdout.split(b"\x00")
        items: List[Dict[str, str]] = []
        i = 0
        while i < len(tokens):
            raw = tokens[i]
            i += 1
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace")
            if len(line) < 4:
                continue
            xy = line[:2]
            path = line[3:]
            orig_path = ""
            if ("R" in xy or "C" in xy) and i < len(tokens):
                orig_path = tokens[i].decode("utf-8", errors="replace")
                i += 1

            rel = normalize_rel(path, self.cfg.repo_root)
            blocked, reason = is_path_blocked(rel, self.cfg, check_gitignore=False)
            if blocked:
                continue

            kind = self._classify_xy(xy)
            items.append(
                {
                    "status": xy.strip() or "?",
                    "kind": kind,
                    "path": rel,
                    "orig_path": normalize_rel(orig_path, self.cfg.repo_root) if orig_path else "",
                }
            )
        return items

    @staticmethod
    def _classify_xy(xy: str) -> str:
        if "?" in xy or "A" in xy:
            return "added"
        if "D" in xy:
            return "deleted"
        if "R" in xy:
            return "renamed"
        if "U" in xy or xy in ("AA", "DD"):
            return "conflicted"
        return "modified"

    def _refresh_ahead_behind(self) -> Tuple[int, int]:
        branch = self.current_branch or self.cfg.branch
        res = self._git(["rev-list", "--left-right", "--count", f"HEAD...{self.cfg.remote}/{branch}"])
        if res.returncode != 0:
            return 0, 0
        parts = res.stdout.strip().split()
        if len(parts) == 2:
            ahead, behind = int(parts[0]), int(parts[1])
            with self._state_lock:
                self.ahead_count = ahead
                self.behind_count = behind
            return ahead, behind
        return 0, 0

    def _fetch_remote(self) -> bool:
        branch = self.current_branch or self.cfg.branch
        try:
            res = self._git(["fetch", self.cfg.remote, branch], timeout=20.0)
        except subprocess.TimeoutExpired:
            with self._state_lock:
                self.online = False
                self.download_status = "Offline (fetch timeout)"
            return False

        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            is_net_err = any(
                k in err.lower()
                for k in (
                    "could not resolve host",
                    "unable to access",
                    "failed to connect",
                    "timed out",
                    "network is unreachable",
                    "connection reset",
                )
            )
            with self._state_lock:
                self.online = not is_net_err
                self.download_status = f"Offline / Fetch error: {err[:120]}"
            return False

        with self._state_lock:
            self.online = True
        return True

    # ── Conflict Detection & Remote Info ───────────────────────────────

    def _remote_changed_files(self, base_ref: str, target_ref: str) -> Set[str]:
        res = self._git(["diff", "--name-only", f"{base_ref}..{target_ref}"])
        if res.returncode != 0:
            return set()
        files = set()
        for line in res.stdout.splitlines():
            p = line.strip()
            if p:
                blocked, _ = is_path_blocked(p, self.cfg, check_gitignore=False)
                if not blocked:
                    files.add(p)
        return files

    def _get_remote_commits_for_file(self, file_path: str) -> List[Dict[str, str]]:
        branch = self.current_branch or self.cfg.branch
        res = self._git(
            [
                "log",
                "-n",
                "3",
                "--format=%h|%an|%ae|%ai|%s",
                f"HEAD..{self.cfg.remote}/{branch}",
                "--",
                file_path,
            ]
        )
        commits: List[Dict[str, str]] = []
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split("|", 4)
                if len(parts) == 5:
                    commits.append(
                        {
                            "sha": parts[0],
                            "author": parts[1],
                            "email": parts[2],
                            "date": parts[3],
                            "message": parts[4],
                        }
                    )
        return commits

    def _record_conflicts(self, overlapping_files: Set[str], local_map: Dict[str, str]) -> None:
        now = utc_now_iso()
        conflicts: List[ConflictInfo] = []
        for path in sorted(overlapping_files):
            remote_commits = self._get_remote_commits_for_file(path)
            author = remote_commits[0]["author"] if remote_commits else "another teammate"
            conflicts.append(
                ConflictInfo(
                    file=path,
                    local_status=local_map.get(path, "modified"),
                    remote_commits=remote_commits,
                    detected_at=now,
                    message=f"Edited locally and remotely by {author}. Auto-sync paused to protect both edits.",
                )
            )

        with self._state_lock:
            self.conflicts = conflicts
            self.upload_status = "Paused (Conflict detected)"
            self.download_status = "Paused (Conflict detected)"

        files_str = ", ".join(c.file for c in conflicts[:4])
        self._log(
            "error",
            "Conflict Detected",
            f"Overlapping changes on {files_str}. Manual resolution required; no files were overwritten.",
        )
        notify_windows(
            "HIT Sync Conflict Detected",
            f"Both you and a teammate modified: {files_str}. Open http://127.0.0.1:{self.cfg.dashboard_port} to resolve safely.",
            key=f"conflict:{files_str}",
            cooldown_sec=30.0,
        )
        self._broadcast_lan_packet(conflict_files=[c.file for c in conflicts])

    # ── Meaningful Commit Message Generator ────────────────────────────

    def _build_commit_message(self, changes: List[Dict[str, str]]) -> str:
        counts = {"added": 0, "modified": 0, "deleted": 0, "renamed": 0}
        names: List[str] = []
        body_lines: List[str] = []
        for c in changes:
            kind = c["kind"]
            counts[kind] = counts.get(kind, 0) + 1
            names.append(os.path.basename(c["path"]))
            if kind == "renamed" and c.get("orig_path"):
                body_lines.append(f"R {c['orig_path']} -> {c['path']}")
            else:
                tag = {"added": "A", "modified": "M", "deleted": "D"}.get(kind, "M")
                body_lines.append(f"{tag} {c['path']}")

        parts = []
        if counts["added"]:
            parts.append(f"add {counts['added']}")
        if counts["modified"]:
            parts.append(f"update {counts['modified']}")
        if counts["renamed"]:
            parts.append(f"rename {counts['renamed']}")
        if counts["deleted"]:
            parts.append(f"delete {counts['deleted']}")

        summary_action = ", ".join(parts) if parts else "update"
        short_names = ", ".join(names[:3])
        if len(names) > 3:
            short_names += f" (+{len(names) - 3} more)"

        title = f"sync({self.hostname}): {summary_action} [{short_names}]"
        body = "\n".join(body_lines[:30])
        return f"{title}\n\n{body}"

    # ── Stage & Security Gate ──────────────────────────────────────────

    def _safe_stage_changes(self, changes: List[Dict[str, str]]) -> Tuple[List[Dict[str, str]], List[str]]:
        """Validate security rules, scan for secrets, and stage safe files only."""
        safe_changes: List[Dict[str, str]] = []
        warnings: List[str] = []

        for c in changes:
            rel = c["path"]
            blocked, reason = is_path_blocked(rel, self.cfg, check_gitignore=True)
            if blocked:
                warnings.append(f"Skipped {rel}: {reason}")
                continue

            if c["kind"] != "deleted":
                secrets = scan_file_for_secrets(rel, self.cfg)
                if secrets:
                    warnings.append(
                        f"SECURITY BLOCKED {rel}: detected {', '.join(secrets)} — will NOT commit or push!"
                    )
                    self._log(
                        "security",
                        "Secret Blocked",
                        f"Blocked staging {rel} because it matched: {', '.join(secrets)}",
                    )
                    notify_windows(
                        "HIT Sync Security Alert",
                        f"Blocked {rel}: potential secret detected ({', '.join(secrets)}).",
                        key=f"secret:{rel}",
                        cooldown_sec=30.0,
                    )
                    continue

            # Stage this specific path safely (including deletions/renames)
            if c["kind"] == "renamed" and c.get("orig_path"):
                self._git(["add", "-A", "--", c["orig_path"], rel])
            else:
                self._git(["add", "-A", "--", rel])
            safe_changes.append(c)

        with self._state_lock:
            self.security_warnings = warnings
        return safe_changes, warnings

    # ── Core Sync Cycles ───────────────────────────────────────────────

    def run_upload_cycle(self, manual: bool = False) -> None:
        if self.paused and not manual:
            return
        # Wait briefly if a poll cycle is currently finishing so debounce uploads are never dropped
        if not self._op_lock.acquire(timeout=10.0):
            return
        try:
            if not self._acquire_file_lock():
                return
            try:
                self._run_upload_locked(manual=manual)
            finally:
                self._release_file_lock()
        finally:
            self._op_lock.release()
            self._save_state_snapshot()

    def _run_upload_locked(self, manual: bool = False) -> None:
        self._read_metadata()
        self._ensure_skip_worktree()

        if self.merge_in_progress:
            with self._state_lock:
                self.upload_status = "Paused (Git merge in progress)"
            return

        if self.current_branch != self.expected_branch:
            with self._state_lock:
                self.upload_status = f"Paused (On branch '{self.current_branch}', expected '{self.expected_branch}')"
            return

        changes = self._parse_porcelain_changes()
        with self._state_lock:
            self.pending_changes = changes

        if self.conflicts and not manual:
            return

        branch = self.current_branch
        fetched = self._fetch_remote()
        ahead, behind = self._refresh_ahead_behind() if fetched else (self.ahead_count, 0)

        # Check conflict before staging/rebasing if remote has new commits
        if fetched and behind > 0:
            remote_files = self._remote_changed_files("HEAD", f"{self.cfg.remote}/{branch}")
            local_map = {c["path"]: c["kind"] for c in changes}
            if any(c.get("orig_path") for c in changes):
                for c in changes:
                    if c.get("orig_path"):
                        local_map[c["orig_path"]] = "renamed"

            overlap = set(local_map.keys()) & remote_files
            if overlap:
                self._record_conflicts(overlap, local_map)
                return

            if ahead > 0:
                base_res = self._git(["merge-base", "HEAD", f"{self.cfg.remote}/{branch}"])
                if base_res.returncode == 0:
                    base = base_res.stdout.strip()
                    local_committed = self._remote_changed_files(base, "HEAD")
                    remote_since_base = self._remote_changed_files(base, f"{self.cfg.remote}/{branch}")
                    committed_overlap = local_committed & remote_since_base
                    if committed_overlap:
                        self._record_conflicts(committed_overlap, {p: "committed" for p in committed_overlap})
                        return

        # Stage and commit safe local changes
        if changes:
            if not self._wait_for_git_index_lock():
                return
            with self._state_lock:
                self.upload_status = "Staging & scanning..."
            safe_changes, _ = self._safe_stage_changes(changes)
            if safe_changes:
                msg = self._build_commit_message(safe_changes)
                commit_res = self._git(["commit", "-m", msg])
                if commit_res.returncode == 0:
                    self._log("info", "Local Commit", msg.splitlines()[0])
                else:
                    err = (commit_res.stderr or commit_res.stdout).strip()
                    if "nothing to commit" not in err.lower():
                        with self._state_lock:
                            self.upload_status = f"Commit failed: {err[:120]}"
                        self._log("error", "Commit Failed", err)
                        return

        # Re-check ahead/behind and integrate non-conflicting remote commits before pushing
        if fetched:
            ahead, behind = self._refresh_ahead_behind()
            if behind > 0:
                with self._state_lock:
                    self.download_status = "Integrating non-conflicting remote commits..."
                self._suppress_watcher_until = time.time() + 2.5
                rebase_res = self._git(["rebase", f"{self.cfg.remote}/{branch}"])
                if rebase_res.returncode != 0:
                    # Abort immediately — never leave broken state or lose local commits
                    self._git(["rebase", "--abort"])
                    self._log(
                        "error",
                        "Rebase Aborted",
                        "Rebase encountered a conflict and was safely aborted. Manual merge needed.",
                    )
                    remote_files = self._remote_changed_files("HEAD", f"{self.cfg.remote}/{branch}")
                    self._record_conflicts(remote_files or {"(check diff)"}, {})
                    return
                with self._state_lock:
                    self.last_download_time = utc_now_iso()
                    self.download_status = "Up to date"
                self._log("success", "Synced Remote", f"Integrated remote commits from {self.cfg.remote}/{branch}")
                ahead, behind = self._refresh_ahead_behind()

        # Push if ahead and online
        if ahead > 0:
            if not fetched:
                with self._state_lock:
                    self.upload_status = f"Offline ({ahead} local commit(s) queued)"
                return
            with self._state_lock:
                self.upload_status = "Pushing to GitHub..."
            push_res = self._git(["push", self.cfg.remote, branch], timeout=25.0)
            if push_res.returncode == 0:
                now = utc_now_iso()
                with self._state_lock:
                    self.last_upload_time = now
                    self.last_sync_time = now
                    self.upload_status = "Synced (Up to date)"
                    self.conflicts = []
                self._log("success", "Pushed to GitHub", f"Pushed {ahead} commit(s) to {self.cfg.remote}/{branch}")
            else:
                err = (push_res.stderr or push_res.stdout).strip()
                with self._state_lock:
                    self.upload_status = f"Push deferred: {err[:120]}"
                self._log("warning", "Push Deferred", err)
        else:
            with self._state_lock:
                if not self.security_warnings:
                    self.upload_status = "Up to date"
                else:
                    self.upload_status = "Up to date (some files blocked by security)"

        # Refresh pending list
        with self._state_lock:
            self.pending_changes = self._parse_porcelain_changes()
        self._read_metadata()
        self._refresh_ahead_behind()

    def run_download_cycle(self) -> None:
        if self.paused:
            return
        if not self._op_lock.acquire(blocking=False):
            return
        try:
            if not self._acquire_file_lock(timeout=3.0):
                return
            try:
                self._run_download_locked()
            finally:
                self._release_file_lock()
        finally:
            self._op_lock.release()
            self._save_state_snapshot()

    def _run_download_locked(self) -> None:
        self._read_metadata()
        if self.merge_in_progress:
            with self._state_lock:
                self.download_status = "Paused (Git merge in progress)"
            return

        if self.current_branch != self.expected_branch:
            with self._state_lock:
                self.download_status = f"Paused (On branch '{self.current_branch}')"
            return

        changes = self._parse_porcelain_changes()
        with self._state_lock:
            self.pending_changes = changes

        if not self._fetch_remote():
            return

        branch = self.current_branch
        ahead, behind = self._refresh_ahead_behind()

        if behind == 0:
            with self._state_lock:
                self.download_status = "Up to date"
                if self.last_sync_time == "Never":
                    self.last_sync_time = utc_now_iso()
            # If we have ahead commits from earlier offline work and no conflict, push them!
            if ahead > 0 and not self.conflicts:
                self._run_upload_locked()
            return

        # Remote has new commits!
        if changes:
            remote_files = self._remote_changed_files("HEAD", f"{self.cfg.remote}/{branch}")
            local_map = {c["path"]: c["kind"] for c in changes}
            overlap = set(local_map.keys()) & remote_files
            if overlap:
                self._record_conflicts(overlap, local_map)
                return
            # Non-conflicting local edits exist; if user just edited, let debounce handle commit+rebase
            if self._debounce_timer is not None and self._debounce_timer.is_alive():
                with self._state_lock:
                    self.download_status = f"{behind} remote commit(s) waiting for local save debounce"
                return
            # Otherwise integrate via upload/rebase cycle
            self._run_upload_locked()
            return

        # Clean working tree!
        if ahead == 0:
            if not self._wait_for_git_index_lock():
                return
            changed_files = sorted(self._remote_changed_files("HEAD", f"{self.cfg.remote}/{branch}"))
            with self._state_lock:
                self.download_status = f"Downloading {behind} commit(s)..."
            self._suppress_watcher_until = time.time() + 2.5
            ff_res = self._git(["merge", "--ff-only", f"{self.cfg.remote}/{branch}"])
            now = utc_now_iso()
            if ff_res.returncode == 0:
                with self._state_lock:
                    self.last_download_time = now
                    self.last_sync_time = now
                    self.download_status = f"Updated ({len(changed_files)} file(s))"
                    self.conflicts = []
                summary = ", ".join(changed_files[:4]) + (
                    f" (+{len(changed_files) - 4} more)" if len(changed_files) > 4 else ""
                )
                self._log(
                    "success",
                    "Downloaded Updates",
                    f"Pulled {behind} commit(s) from {self.cfg.remote}/{branch}: {summary or 'no file diff'}",
                )
            else:
                err = (ff_res.stderr or ff_res.stdout).strip()
                with self._state_lock:
                    self.download_status = f"Download paused: {err[:120]}"
                self._log("warning", "Fast-Forward Skipped", err)
        else:
            # ahead > 0 and behind > 0 with clean tree -> check overlap and rebase
            self._run_upload_locked()

        self._read_metadata()
        self._refresh_ahead_behind()

    # ── Conflict Resolution Actions (User-Controlled) ──────────────────

    def get_conflict_diff(self, file_path: str) -> Dict[str, Any]:
        branch = self.current_branch or self.cfg.branch
        diff_res = self._git(["diff", f"{self.cfg.remote}/{branch}", "--", file_path])
        remote_show = self._git(["show", f"{self.cfg.remote}/{branch}:{file_path}"])
        return {
            "file": file_path,
            "diff": diff_res.stdout if diff_res.returncode == 0 else diff_res.stderr,
            "remote_exists": remote_show.returncode == 0,
        }

    def save_remote_copy(self, file_path: str) -> Tuple[bool, str]:
        """Save remote version alongside local file as `<file>.remote` for safe manual comparison."""
        branch = self.current_branch or self.cfg.branch
        res = self._git_bytes(["show", f"{self.cfg.remote}/{branch}:{file_path}"])
        if res.returncode != 0:
            return False, res.stderr.decode("utf-8", errors="replace").strip()

        target = os.path.join(self.cfg.repo_root, file_path.replace("/", os.sep) + ".remote")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(res.stdout)
        self._log("info", "Saved Remote Copy", f"Saved remote version to {file_path}.remote for comparison")
        return True, f"{file_path}.remote"

    def start_safe_editor_merge(self) -> Tuple[bool, str]:
        """Commit local edits safely, then run `git merge` so the user can resolve markers in Antigravity."""
        with self._op_lock:
            if not self._acquire_file_lock():
                return False, "Another git operation is active"
            try:
                self._read_metadata()
                branch = self.current_branch or self.cfg.branch
                changes = self._parse_porcelain_changes()
                if changes:
                    safe_changes, _ = self._safe_stage_changes(changes)
                    if safe_changes:
                        msg = self._build_commit_message(safe_changes)
                        c_res = self._git(["commit", "-m", msg])
                        if c_res.returncode != 0:
                            return False, (c_res.stderr or c_res.stdout).strip()

                self._suppress_watcher_until = time.time() + 2.5
                m_res = self._git(["merge", "--no-commit", f"{self.cfg.remote}/{branch}"])
                self._read_metadata()
                if m_res.returncode == 0:
                    # Clean merge!
                    if self.merge_in_progress:
                        self._git(["commit", "--no-edit"])
                    with self._state_lock:
                        self.conflicts = []
                    self._log("success", "Merge Clean", "Merged remote changes cleanly")
                    return True, "Merged cleanly! Click Sync Now or wait for auto-push."
                else:
                    self._log(
                        "warning",
                        "Merge Markers Added",
                        "Opened conflict markers in affected files. Resolve in Antigravity, then click Complete Merge.",
                    )
                    return True, "Conflict markers added to file(s). Edit in Antigravity, save, then click Complete Merge."
            finally:
                self._release_file_lock()
                self._save_state_snapshot()

    def complete_merge_and_push(self) -> Tuple[bool, str]:
        """After user removes conflict markers and saves, complete merge commit and push."""
        with self._op_lock:
            if not self._acquire_file_lock():
                return False, "Another git operation is active"
            try:
                self._read_metadata()
                if not self.merge_in_progress:
                    with self._state_lock:
                        self.conflicts = []
                    return False, "No merge in progress; re-checking status."

                # Ensure no conflict markers remain in tracked files
                check = self._git(["diff", "--check"])
                if check.returncode != 0 and "conflict" in (check.stdout + check.stderr).lower():
                    return False, "Conflict markers (<<<<<<< / ======= / >>>>>>>) are still present in files."

                changes = self._parse_porcelain_changes()
                for c in changes:
                    abs_p = os.path.join(self.cfg.repo_root, c["path"].replace("/", os.sep))
                    if os.path.isfile(abs_p):
                        with open(abs_p, "r", encoding="utf-8", errors="ignore") as f:
                            txt = f.read()
                        if "<<<<<<<" in txt and "=======" in txt and ">>>>>>>" in txt:
                            return False, f"Conflict markers still found in {c['path']}."

                self._safe_stage_changes(changes)
                c_res = self._git(["commit", "--no-edit"])
                if c_res.returncode != 0:
                    return False, (c_res.stderr or c_res.stdout).strip()

                with self._state_lock:
                    self.conflicts = []
                self._log("success", "Merge Completed", "Conflict resolved and merge committed.")
            finally:
                self._release_file_lock()

        self.run_upload_cycle(manual=True)
        return True, "Merge committed and synchronized!"

    def recheck_conflicts(self) -> None:
        with self._state_lock:
            self.conflicts = []
        self.run_download_cycle()
        self.run_upload_cycle(manual=True)

    def resolve_keep_current_and_merge(self) -> Tuple[bool, str]:
        """Keep the user's current local content for conflicted files while merging other remote files."""
        with self._op_lock:
            if not self._acquire_file_lock():
                return False, "Another git operation is active"
            try:
                self._read_metadata()
                branch = self.current_branch or self.cfg.branch
                conflict_paths = [c.file for c in self.conflicts]
                if not conflict_paths and not self.merge_in_progress:
                    return False, "No active conflicts to resolve."

                # Snapshot current local content of conflicted files before merge
                saved_bytes: Dict[str, Optional[bytes]] = {}
                for rel in conflict_paths:
                    abs_p = os.path.join(self.cfg.repo_root, rel.replace("/", os.sep))
                    if os.path.isfile(abs_p):
                        with open(abs_p, "rb") as f:
                            saved_bytes[rel] = f.read()
                    else:
                        saved_bytes[rel] = None

                if not self.merge_in_progress:
                    changes = self._parse_porcelain_changes()
                    if changes:
                        safe_changes, _ = self._safe_stage_changes(changes)
                        if safe_changes:
                            msg = self._build_commit_message(safe_changes)
                            c_res = self._git(["commit", "-m", msg])
                            if c_res.returncode != 0:
                                return False, (c_res.stderr or c_res.stdout).strip()

                    self._suppress_watcher_until = time.time() + 2.5
                    self._git(["merge", "--no-commit", "--no-ff", f"{self.cfg.remote}/{branch}"])

                # Restore the user's chosen local bytes for the conflicted files only
                for rel, data in saved_bytes.items():
                    abs_p = os.path.join(self.cfg.repo_root, rel.replace("/", os.sep))
                    if data is None:
                        if os.path.exists(abs_p):
                            os.remove(abs_p)
                        self._git(["rm", "-f", "--", rel])
                    else:
                        os.makedirs(os.path.dirname(abs_p), exist_ok=True)
                        with open(abs_p, "wb") as f:
                            f.write(data)
                        self._git(["add", "--", rel])

                # Stage any other resolved paths and commit the merge
                self._git(["commit", "--no-edit"])
                with self._state_lock:
                    self.conflicts = []
                self._log("success", "Conflict Resolved", f"Kept local resolved version for {', '.join(conflict_paths)} and merged remote.")
            finally:
                self._release_file_lock()
                self._save_state_snapshot()

        self.run_upload_cycle(manual=True)
        return True, "Resolved and synchronized with GitHub!"

    # ── Watchdog & Lifecycle ───────────────────────────────────────────

    def on_fs_event(self, kind: str, src_path: str, dest_path: Optional[str] = None) -> None:
        if self._stop_event.is_set():
            return
        if time.time() < self._suppress_watcher_until:
            return

        rel = normalize_rel(src_path, self.cfg.repo_root)
        blocked, _ = is_path_blocked(rel, self.cfg, check_gitignore=False)
        dest_blocked = True
        dest_rel = ""
        if dest_path:
            dest_rel = normalize_rel(dest_path, self.cfg.repo_root)
            dest_blocked, _ = is_path_blocked(dest_rel, self.cfg, check_gitignore=False)

        if blocked and (not dest_path or dest_blocked):
            return

        target = dest_rel if (dest_path and not dest_blocked) else rel
        with self._state_lock:
            self._pending_fs_events[target] = kind
            if not self.paused and not self.conflicts:
                self.upload_status = f"Change detected ({target}) — waiting {self.cfg.debounce_seconds:.0f}s..."

        # Reset debounce timer (wait 3-5s after last modification)
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
        self._debounce_timer = threading.Timer(self.cfg.debounce_seconds, self._on_debounce_fired)
        self._debounce_timer.daemon = True
        self._debounce_timer.start()
        self._save_state_snapshot()

    def _on_debounce_fired(self) -> None:
        with self._state_lock:
            self._pending_fs_events.clear()
        self.run_upload_cycle(manual=False)

    def _poll_loop(self) -> None:
        # Initial sync check right at startup
        self.run_download_cycle()
        self.run_upload_cycle(manual=False)
        while not self._stop_event.wait(self.cfg.poll_interval_seconds):
            self.run_download_cycle()

    # ── Optional Best-Effort LAN Peer Discovery & Conflict Broadcast ───

    def _broadcast_lan_packet(self, conflict_files: Optional[List[str]] = None) -> None:
        payload = json.dumps(
            {
                "app": "hit-dashboard-sync",
                "host": self.hostname,
                "user": self.git_user_name or self.hostname,
                "branch": self.current_branch,
                "state": "conflict" if conflict_files else ("paused" if self.paused else "active"),
                "conflict_files": conflict_files or [],
                "ts": utc_now_iso(),
            }
        ).encode("utf-8")
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.5)
            sock.sendto(payload, ("255.255.255.255", 5056))
            sock.close()
        except OSError:
            pass

    def _lan_loop(self) -> None:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", 5056))
            sock.settimeout(2.0)
        except OSError:
            if sock:
                sock.close()
            return

        last_bcast = 0.0
        while not self._stop_event.is_set():
            now = time.time()
            if now - last_bcast >= 10.0:
                self._broadcast_lan_packet(
                    conflict_files=[c.file for c in self.conflicts] if self.conflicts else None
                )
                last_bcast = now
            try:
                data, addr = sock.recvfrom(4096)
                msg = json.loads(data.decode("utf-8", errors="ignore"))
                if msg.get("app") != "hit-dashboard-sync":
                    continue
                peer_host = msg.get("host", "")
                if not peer_host or peer_host == self.hostname:
                    continue
                with self._state_lock:
                    self.peers[peer_host] = {
                        "host": peer_host,
                        "ip": addr[0],
                        "user": msg.get("user", peer_host),
                        "branch": msg.get("branch", ""),
                        "state": msg.get("state", "active"),
                        "conflict_files": msg.get("conflict_files", []),
                        "last_seen": time.time(),
                        "ts": msg.get("ts", ""),
                    }
                if msg.get("conflict_files"):
                    c_str = ", ".join(msg["conflict_files"])
                    notify_windows(
                        "Teammate Conflict Alert",
                        f"{msg.get('user', peer_host)} hit a sync conflict on: {c_str}",
                        key=f"peer_conflict:{peer_host}:{c_str}",
                        cooldown_sec=30.0,
                    )
            except socket.timeout:
                continue
            except Exception:
                continue
        sock.close()

    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._read_metadata()
        self._ensure_skip_worktree()
        self.running = True
        self._log(
            "info",
            "Sync Started",
            f"Watching {self.cfg.repo_root} on branch '{self.current_branch}' -> {self.cfg.remote}/{self.cfg.branch}",
        )

        handler = RepoWatchHandler(self)
        self._observer = Observer()
        self._observer.schedule(handler, self.cfg.repo_root, recursive=True)
        self._observer.start()

        self._poll_thread = threading.Thread(target=self._poll_loop, name="GitPollLoop", daemon=True)
        self._poll_thread.start()

        self._lan_thread = threading.Thread(target=self._lan_loop, name="LanPeerLoop", daemon=True)
        self._lan_thread.start()
        self._save_state_snapshot()

    def pause(self) -> None:
        self.paused = True
        with self._state_lock:
            self.upload_status = "Paused by user"
            self.download_status = "Paused by user"
        self._log("warning", "Sync Paused", "Automatic upload and download paused by user.")
        self._save_state_snapshot()

    def resume(self) -> None:
        self.paused = False
        with self._state_lock:
            self.upload_status = "Resuming..."
            self.download_status = "Resuming..."
        self._log("info", "Sync Resumed", "Automatic synchronization resumed.")
        threading.Thread(target=lambda: (self.run_download_cycle(), self.run_upload_cycle(manual=True)), daemon=True).start()
        self._save_state_snapshot()

    def stop(self) -> None:
        if not self.running:
            return
        self._log("info", "Sync Stopping", "Shutting down synchronization engine cleanly.")
        self.running = False
        self._stop_event.set()
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=3.0)
        self._release_file_lock()
        self._save_state_snapshot()
