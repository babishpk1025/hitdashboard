"""Configuration loader for real-time GitHub synchronization."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import List


@dataclass
class SyncConfig:
    repo_root: str
    remote: str = "origin"
    branch: str = "collab-sync"
    debounce_seconds: float = 4.0
    poll_interval_seconds: float = 6.0
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 5055
    skip_worktree_files: List[str] = field(default_factory=lambda: ["students.db"])
    ignore_dirs: List[str] = field(
        default_factory=lambda: [
            ".git",
            ".sync",
            "__pycache__",
            "venv",
            ".venv",
            "env",
            "node_modules",
            ".idea",
        ]
    )
    blocked_file_patterns: List[str] = field(
        default_factory=lambda: [
            ".env",
            ".env.*",
            "*.pem",
            "*.key",
            "*.pfx",
            "*.p12",
            "*.jks",
            "*.db",
            "*.sqlite",
            "*.sqlite3",
            "id_rsa*",
            "id_ed25519*",
            "*credentials*.json",
            "*serviceAccount*.json",
            "*.log",
        ]
    )
    allowed_exceptions: List[str] = field(default_factory=lambda: [".env.example"])
    max_file_size_mb: float = 25.0

    @property
    def sync_dir(self) -> str:
        return os.path.join(self.repo_root, ".sync")

    @property
    def pid_file(self) -> str:
        return os.path.join(self.sync_dir, "sync.pid")

    @property
    def lock_file(self) -> str:
        return os.path.join(self.sync_dir, "git_op.lock")

    @property
    def log_file(self) -> str:
        return os.path.join(self.sync_dir, "sync.log")

    @property
    def state_file(self) -> str:
        return os.path.join(self.sync_dir, "state.json")


def load_config(repo_root: str | None = None) -> SyncConfig:
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg_path = os.path.join(repo_root, "sync_config.json")
    data = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    return SyncConfig(
        repo_root=repo_root,
        remote=str(data.get("remote", "origin")),
        branch=str(data.get("branch", "collab-sync")),
        debounce_seconds=max(3.0, float(data.get("debounce_seconds", 4.0))),
        poll_interval_seconds=max(3.0, float(data.get("poll_interval_seconds", 6.0))),
        dashboard_host=str(data.get("dashboard_host", "127.0.0.1")),
        dashboard_port=int(data.get("dashboard_port", 5055)),
        skip_worktree_files=list(data.get("skip_worktree_files", ["students.db"])),
        ignore_dirs=list(data.get("ignore_dirs", SyncConfig(repo_root).ignore_dirs)),
        blocked_file_patterns=list(
            data.get("blocked_file_patterns", SyncConfig(repo_root).blocked_file_patterns)
        ),
        allowed_exceptions=list(data.get("allowed_exceptions", [".env.example"])),
        max_file_size_mb=float(data.get("max_file_size_mb", 25.0)),
    )
