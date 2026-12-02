"""CLI and background service entrypoint for Real-Time Multi-Laptop GitHub Sync."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

import psutil

from sync_tool.config import load_config
from sync_tool.dashboard import DashboardServer
from sync_tool.engine import SyncEngine


def _read_pid(pid_file: str) -> int | None:
    if not os.path.exists(pid_file):
        return None
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        if psutil.pid_exists(pid):
            proc = psutil.Process(pid)
            cmd = " ".join(proc.cmdline()).lower()
            if "sync_agent.py" in cmd or "python" in proc.name().lower():
                return pid
    except Exception:
        pass
    return None


def _api_call(host: str, port: int, path: str, method: str = "GET") -> dict | None:
    url = f"http://{host}:{port}{path}"
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def cmd_start(open_browser: bool = False) -> int:
    cfg = load_config()
    os.makedirs(cfg.sync_dir, exist_ok=True)

    existing_pid = _read_pid(cfg.pid_file)
    if existing_pid is not None:
        print(f"[HIT Sync] Already running (PID {existing_pid}). Dashboard: http://{cfg.dashboard_host}:{cfg.dashboard_port}")
        if open_browser:
            webbrowser.open(f"http://{cfg.dashboard_host}:{cfg.dashboard_port}")
        return 0

    with open(cfg.pid_file, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    engine = SyncEngine(cfg)
    stop_signal = threading.Event()

    def shutdown() -> None:
        if stop_signal.is_set():
            return
        stop_signal.set()
        engine.stop()
        dashboard.stop()
        try:
            if os.path.exists(cfg.pid_file):
                os.remove(cfg.pid_file)
        except OSError:
            pass

    dashboard = DashboardServer(engine, on_shutdown=shutdown)

    def _sig_handler(signum, frame) -> None:
        shutdown()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    engine.start()
    dashboard.start()

    url = f"http://{cfg.dashboard_host}:{cfg.dashboard_port}"
    print(f"[HIT Sync] Running on branch '{engine.current_branch}' (PID {os.getpid()}).")
    print(f"[HIT Sync] Synchronization Dashboard: {url}")
    print("[HIT Sync] Press Ctrl+C or run stop_sync.bat to stop.")

    if open_browser:
        webbrowser.open(url)

    try:
        while not stop_signal.is_set():
            time.sleep(0.5)
    finally:
        shutdown()
    return 0


def cmd_stop() -> int:
    cfg = load_config()
    res = _api_call(cfg.dashboard_host, cfg.dashboard_port, "/api/stop", method="POST")
    if res and res.get("ok"):
        for _ in range(20):
            if _read_pid(cfg.pid_file) is None:
                print("[HIT Sync] Stopped cleanly.")
                return 0
            time.sleep(0.2)

    pid = _read_pid(cfg.pid_file)
    if pid is not None:
        try:
            proc = psutil.Process(pid)
            proc.terminate()
            proc.wait(timeout=5)
            print(f"[HIT Sync] Stopped process PID {pid}.")
        except Exception as exc:
            print(f"[HIT Sync] Failed to stop PID {pid}: {exc}")
            return 1

    try:
        if os.path.exists(cfg.pid_file):
            os.remove(cfg.pid_file)
    except OSError:
        pass
    print("[HIT Sync] Sync service is stopped.")
    return 0


def cmd_status() -> int:
    cfg = load_config()
    data = _api_call(cfg.dashboard_host, cfg.dashboard_port, "/api/status")
    running = data is not None
    if data is None and os.path.exists(cfg.state_file):
        with open(cfg.state_file, "r", encoding="utf-8") as f:
            data = json.load(f)

    if not data:
        print("[HIT Sync] Status: Stopped (no previous state found).")
        return 0

    print("=== HIT Dashboard Real-Time Sync Status ===")
    print(f"Service        : {'RUNNING' if running else 'STOPPED'}")
    print(f"Repository     : {data.get('repo_url', '-')}")
    print(f"Branch         : {data.get('remote', 'origin')}/{data.get('current_branch', '-')}")
    print(f"Network        : {'Online' if data.get('online') else 'Offline'}")
    print(f"Last Sync      : {data.get('last_sync_time', 'Never')}")
    print(f"Upload Status  : {data.get('upload_status', '-')}")
    print(f"Download Status: {data.get('download_status', '-')}")
    print(f"Pending Local  : {data.get('pending_count', 0)} file(s)")
    print(f"Conflicts      : {len(data.get('conflicts', []))}")
    if running:
        print(f"Dashboard URL  : http://{cfg.dashboard_host}:{cfg.dashboard_port}")
    return 0


def cmd_sync_now() -> int:
    cfg = load_config()
    res = _api_call(cfg.dashboard_host, cfg.dashboard_port, "/api/sync-now", method="POST")
    if res and res.get("ok"):
        print("[HIT Sync] Triggered immediate sync on running service.")
        return 0

    print("[HIT Sync] Service not running; executing single safe sync cycle...")
    engine = SyncEngine(cfg)
    engine.run_download_cycle()
    engine.run_upload_cycle(manual=True)
    return cmd_status()


def main() -> int:
    parser = argparse.ArgumentParser(description="HIT Dashboard Real-Time GitHub Sync Agent")
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start real-time sync service and dashboard")
    p_start.add_argument("--open-dashboard", action="store_true", help="Open dashboard in browser")

    sub.add_parser("stop", help="Stop running sync service")
    sub.add_parser("status", help="Show current sync status")
    sub.add_parser("sync-now", help="Trigger immediate download + upload cycle")

    args = parser.parse_args()
    if args.command == "start":
        return cmd_start(open_browser=args.open_dashboard)
    if args.command == "stop":
        return cmd_stop()
    if args.command == "status":
        return cmd_status()
    if args.command == "sync-now":
        return cmd_sync_now()
    return 1


if __name__ == "__main__":
    sys.exit(main())
