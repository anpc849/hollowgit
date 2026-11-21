"""Local Workbench HTTP app (talks to the aicore server over real HTTP)."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from hollowgit.client.session import (
    ClientError,
    get_roadmap_state,
    get_task_detail,
    init_session,
    run_session_milestone,
    save_and_check_file,
)
from hollowgit.client.storage import default_storage_dir

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
}


class WorkbenchState:
    def __init__(self, server_url: str, storage_dir: str, repo_root: str | None = None):
        self.server_url = server_url.rstrip("/")
        self.storage_dir = os.path.abspath(storage_dir)
        self.repo_root = os.path.abspath(repo_root) if repo_root else os.getcwd()
        self._lock = threading.Lock()
        self.active_workspace: str | None = None

    def server_health(self) -> dict:
        try:
            with urllib.request.urlopen(self.server_url + "/health", timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def quick_sources(self) -> list[dict]:
        sources = [
            {
                "label": "Sample Python Tool (with unittest milestone)",
                "source": "sample:good",
                "badge": "offline · 7 tasks · milestone",
            },
            {
                "label": "Sample Failing Tests (test milestone blocking)",
                "source": "sample:failing",
                "badge": "offline · failing milestone",
            },
            {
                "label": "Sample No Tests (code-match only)",
                "source": "sample:notests",
                "badge": "offline · 5 tasks",
            },
        ]
        ref_dir = os.path.join(self.repo_root, "repo_reference")
        for folder, label, badge in (
            ("PocketFlow-Tutorial-Codebase-Knowledge", "PocketFlow (Python)", "local ref · 13 tasks"),
            ("codeflow", "codeflow (JS + 18k-line HTML)", "local ref · 190 tasks"),
            ("gitdiagram", "gitdiagram (TS/Next.js/React)", "local ref · 1,045 tasks"),
        ):
            candidate = os.path.join(ref_dir, folder)
            if os.path.isdir(candidate) and os.path.exists(os.path.join(candidate, ".git")):
                sources.append({"label": label, "source": candidate, "badge": badge})
        return sources

    def allocate_workspace(self, source: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", source.rstrip("/").rsplit("/", 1)[-1])[:40].strip("-") or "repo"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        ws = os.path.join(self.storage_dir, "workspaces", f"{slug}-{stamp}")
        os.makedirs(ws, exist_ok=True)
        return ws


def _make_handler(state: WorkbenchState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_static(self, rel_name: str) -> None:
            target = (STATIC_DIR / rel_name).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json(404, {"error": "E_NOT_FOUND", "message": f"static file {rel_name} not found"})
                return
            data = target.read_bytes()
            ctype = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_static("index.html")
                return
            if path in {"/styles.css", "/app.js"}:
                self._send_static(path.lstrip("/"))
                return

            try:
                if path == "/api/info":
                    self._send_json(200, {
                        "ok": True,
                        "server_url": state.server_url,
                        "server_health": state.server_health(),
                        "active_workspace": state.active_workspace,
                        "quick_sources": state.quick_sources(),
                    })
                    return
                if path == "/api/session/roadmap":
                    ws = (qs.get("workspace") or [state.active_workspace])[0]
                    if not ws:
                        self._send_json(200, {"ok": True, "active": False})
                        return
                    self._send_json(200, {"ok": True, "active": True, "roadmap": get_roadmap_state(ws)})
                    return
                if path == "/api/session/task":
                    ws = (qs.get("workspace") or [state.active_workspace])[0]
                    if not ws:
                        self._send_json(400, {"ok": False, "error": "E_NO_SESSION", "message": "No active session"})
                        return
                    tid = (qs.get("id") or [None])[0]
                    self._send_json(200, {"ok": True, "detail": get_task_detail(ws, tid)})
                    return
                self._send_json(404, {"ok": False, "error": "E_NOT_FOUND", "message": f"unknown route {path}"})
            except (ClientError, FileNotFoundError, ValueError) as exc:
                code = getattr(exc, "code", type(exc).__name__)
                self._send_json(400, {"ok": False, "error": code, "message": str(exc)})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "E_BAD_JSON", "message": str(exc)})
                return

            try:
                if path == "/api/session/init":
                    source = (body.get("source") or "").strip()
                    if not source:
                        self._send_json(400, {"ok": False, "error": "E_SCHEMA", "message": "source is required"})
                        return
                    ws = (body.get("workspace_dir") or "").strip() or state.allocate_workspace(source)
                    roadmap = init_session(
                        source,
                        ws,
                        state.server_url,
                        storage_dir=state.storage_dir,
                        include_excerpts=bool(body.get("include_excerpts", True)),
                        teaching_mode=body.get("teaching_mode", "auto"),
                        enable_milestones=bool(body.get("enable_milestones", True)),
                    )
                    with state._lock:
                        state.active_workspace = os.path.abspath(ws)
                    self._send_json(200, {"ok": True, "workspace": state.active_workspace, "roadmap": roadmap})
                    return

                if path == "/api/session/open":
                    ws = (body.get("workspace_dir") or "").strip()
                    if not ws:
                        self._send_json(400, {"ok": False, "error": "E_SCHEMA", "message": "workspace_dir is required"})
                        return
                    roadmap = get_roadmap_state(ws)
                    with state._lock:
                        state.active_workspace = os.path.abspath(ws)
                    self._send_json(200, {"ok": True, "workspace": state.active_workspace, "roadmap": roadmap})
                    return

                ws = (body.get("workspace_dir") or "").strip() or state.active_workspace
                if not ws:
                    self._send_json(400, {"ok": False, "error": "E_NO_SESSION", "message": "No active session"})
                    return

                if path == "/api/session/save":
                    res = save_and_check_file(
                        ws,
                        body["path"],
                        content=body.get("content"),
                        task_id=body.get("task_id"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/session/check":
                    res = save_and_check_file(
                        ws,
                        body["path"],
                        content=None,
                        task_id=body.get("task_id"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/session/milestone":
                    res = run_session_milestone(
                        ws,
                        body["task_id"],
                        consent=bool(body.get("consent", False)),
                        workspace_trust=bool(body.get("workspace_trust", False)),
                        timeout_s=body.get("timeout_s"),
                    )
                    self._send_json(200, res)
                    return

                self._send_json(404, {"ok": False, "error": "E_NOT_FOUND", "message": f"unknown route {path}"})
            except (ClientError, FileNotFoundError, KeyError, ValueError) as exc:
                code = getattr(exc, "code", type(exc).__name__)
                self._send_json(400, {"ok": False, "error": code, "message": str(exc)})

    return Handler


def create_workbench_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8788,
    server_url: str = "http://127.0.0.1:8787",
    storage_dir: str | None = None,
    repo_root: str | None = None,
    initial_workspace: str | None = None,
) -> tuple[ThreadingHTTPServer, WorkbenchState]:
    state = WorkbenchState(
        server_url=server_url,
        storage_dir=storage_dir or default_storage_dir(),
        repo_root=repo_root,
    )
    if initial_workspace:
        state.active_workspace = os.path.abspath(initial_workspace)
    httpd = ThreadingHTTPServer((host, port), _make_handler(state))
    return httpd, state
