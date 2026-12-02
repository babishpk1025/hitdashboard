"""Local Synchronization Dashboard web server (runs independently of app.py)."""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from flask import Flask, jsonify, render_template, request
from werkzeug.serving import make_server

from .engine import SyncEngine


class DashboardServer:
    """Thread-safe local Flask server for the Synchronization Dashboard."""

    def __init__(self, engine: SyncEngine, on_shutdown: Optional[Callable[[], None]] = None) -> None:
        self.engine = engine
        self.on_shutdown = on_shutdown
        self.app = Flask(__name__, template_folder="templates")
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._register_routes()

    def _register_routes(self) -> None:
        app = self.app

        @app.get("/")
        def index():
            return render_template("dashboard.html")

        @app.get("/api/status")
        def api_status():
            return jsonify(self.engine.get_status_dict())

        @app.post("/api/sync-now")
        def api_sync_now():
            def _run():
                self.engine.run_download_cycle()
                self.engine.run_upload_cycle(manual=True)

            threading.Thread(target=_run, daemon=True).start()
            return jsonify({"ok": True, "message": "Synchronization triggered."})

        @app.post("/api/pause")
        def api_pause():
            self.engine.pause()
            return jsonify({"ok": True, "paused": True})

        @app.post("/api/resume")
        def api_resume():
            self.engine.resume()
            return jsonify({"ok": True, "paused": False})

        @app.post("/api/recheck")
        def api_recheck():
            threading.Thread(target=self.engine.recheck_conflicts, daemon=True).start()
            return jsonify({"ok": True, "message": "Re-checking repository status."})

        @app.get("/api/conflict-diff")
        def api_conflict_diff():
            file_path = request.args.get("file", "")
            if not file_path:
                return jsonify({"ok": False, "error": "Missing file parameter"}), 400
            return jsonify({"ok": True, **self.engine.get_conflict_diff(file_path)})

        @app.post("/api/save-remote-copy")
        def api_save_remote_copy():
            data = request.get_json(silent=True) or {}
            file_path = data.get("file", "")
            if not file_path:
                return jsonify({"ok": False, "error": "Missing file parameter"}), 400
            ok, msg = self.engine.save_remote_copy(file_path)
            return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

        @app.post("/api/merge-in-editor")
        def api_merge_in_editor():
            ok, msg = self.engine.start_safe_editor_merge()
            return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

        @app.post("/api/complete-merge")
        def api_complete_merge():
            ok, msg = self.engine.complete_merge_and_push()
            return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

        @app.post("/api/keep-local-merge")
        def api_keep_local_merge():
            ok, msg = self.engine.resolve_keep_current_and_merge()
            return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

        @app.post("/api/stop")
        def api_stop():
            def _shutdown():
                if self.on_shutdown:
                    self.on_shutdown()

            threading.Timer(0.3, _shutdown).start()
            return jsonify({"ok": True, "message": "Sync service is stopping..."})

    def start(self) -> None:
        host = self.engine.cfg.dashboard_host
        port = self.engine.cfg.dashboard_port
        self._server = make_server(host, port, self.app, threaded=True)
        self._thread = threading.Thread(target=self._server.serve_forever, name="DashboardHTTP", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
