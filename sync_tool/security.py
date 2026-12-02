"""Security guardrails: .gitignore enforcement, secret scanning, and Git auth checks."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from typing import List, Tuple

from .config import SyncConfig

# High-confidence credential patterns that must never be committed.
SECRET_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("AWS Access Key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Personal Access Token", re.compile(r"\bghp_[A-Za-z0-9]{30,}\b")),
    ("GitHub Fine-Grained Token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    (
        "Supabase Secret Key",
        re.compile(r"\bsb_secret_(?!your_secret_key_here\b)[A-Za-z0-9_\-]{12,}\b"),
    ),
    (
        "PostgreSQL Credentials URL",
        re.compile(
            r"postgres(?:ql)?://[^:\s'\"]+:(?!your_db_password\b|password\b|<password>)[A-Za-z0-9!@#$%^&*_\-+=]{6,}@[^\s/'\"]+"
        ),
    ),
]

TEMP_EDITOR_PATTERNS = (
    "*.tmp",
    "*.temp",
    "*.swp",
    "*.swo",
    "*~",
    "~$*",
    "*.bak",
)


def normalize_rel(path: str, repo_root: str) -> str:
    if os.path.isabs(path):
        rel = os.path.relpath(path, repo_root)
    else:
        rel = path
    rel = rel.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def is_temp_editor_file(rel_path: str) -> bool:
    name = os.path.basename(rel_path)
    return any(fnmatch.fnmatch(name, pat) for pat in TEMP_EDITOR_PATTERNS)


def is_path_blocked(rel_path: str, cfg: SyncConfig, check_gitignore: bool = True) -> Tuple[bool, str]:
    """Return (blocked, reason) for a repository-relative path."""
    rel = normalize_rel(rel_path, cfg.repo_root)
    if not rel or rel == ".":
        return True, "empty path"

    parts = rel.split("/")
    for d in cfg.ignore_dirs:
        if d in parts:
            return True, f"ignored directory ({d})"

    if is_temp_editor_file(rel):
        return True, "temporary editor file"

    name = os.path.basename(rel)
    if rel in cfg.allowed_exceptions or name in cfg.allowed_exceptions:
        return False, ""

    if rel in cfg.skip_worktree_files or name in cfg.skip_worktree_files:
        return True, "excluded local database file"

    for pat in cfg.blocked_file_patterns:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat):
            return True, f"blocked security pattern ({pat})"

    abs_path = os.path.join(cfg.repo_root, rel.replace("/", os.sep))
    if os.path.isfile(abs_path):
        size_mb = os.path.getsize(abs_path) / (1024 * 1024)
        if size_mb > cfg.max_file_size_mb:
            return True, f"exceeds {cfg.max_file_size_mb:.0f} MB limit ({size_mb:.1f} MB)"

    if check_gitignore:
        try:
            proc = subprocess.run(
                ["git", "check-ignore", "-q", "--", rel],
                cwd=cfg.repo_root,
                capture_output=True,
                text=True,
                timeout=5,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if proc.returncode == 0:
                return True, "matched .gitignore"
        except Exception:
            pass

    return False, ""


def scan_file_for_secrets(rel_path: str, cfg: SyncConfig) -> List[str]:
    """Scan a file for accidental hardcoded secrets. Returns list of finding descriptions."""
    rel = normalize_rel(rel_path, cfg.repo_root)
    name = os.path.basename(rel)
    if rel in cfg.allowed_exceptions or name in cfg.allowed_exceptions:
        return []

    abs_path = os.path.join(cfg.repo_root, rel.replace("/", os.sep))
    if not os.path.isfile(abs_path):
        return []

    try:
        with open(abs_path, "rb") as f:
            raw = f.read(1024 * 1024)
        if b"\x00" in raw[:8192]:
            return []  # Binary file
        text = raw.decode("utf-8", errors="ignore")
    except OSError:
        return []

    findings: List[str] = []
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            findings.append(label)
    return findings


def check_git_credential_manager(repo_root: str) -> Tuple[bool, str]:
    """Verify Git is configured with a credential helper (such as Git Credential Manager)."""
    try:
        proc = subprocess.run(
            ["git", "config", "--get", "credential.helper"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        helper = proc.stdout.strip()
        if proc.returncode == 0 and helper:
            return True, helper
        return False, "not configured"
    except Exception as exc:
        return False, str(exc)
