"""Windows desktop notifications with safe cooldown and silent fallback."""

from __future__ import annotations

import subprocess
import threading
import time

_LAST_NOTIFY_AT: dict[str, float] = {}
_LOCK = threading.Lock()


def notify_windows(title: str, message: str, key: str = "default", cooldown_sec: float = 20.0) -> None:
    """Show a non-blocking Windows balloon/toast notification with rate limiting."""
    now = time.time()
    with _LOCK:
        last = _LAST_NOTIFY_AT.get(key, 0.0)
        if now - last < cooldown_sec:
            return
        _LAST_NOTIFY_AT[key] = now

    def _run() -> None:
        safe_title = title.replace("'", "''")[:80]
        safe_msg = message.replace("'", "''").replace("\n", " ")[:220]
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
            "$n.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Warning; "
            f"$n.BalloonTipTitle = '{safe_title}'; "
            f"$n.BalloonTipText = '{safe_msg}'; "
            "$n.Visible = $true; "
            "$n.ShowBalloonTip(5000); "
            "Start-Sleep -Milliseconds 1500; "
            "$n.Dispose()"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                capture_output=True,
                timeout=8,
            )
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
