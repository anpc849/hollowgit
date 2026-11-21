"""HollowGit aicore HTTP server (POST /v1/plans, GET /v1/plans/<id>, GET /health).

The server NEVER clones a repository and NEVER runs a git binary on user input.
"""

from __future__ import annotations

import gzip
import json
import os
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hollowgit import __version__
from hollowgit.core.manifest import PLANNER_VERSION, find_readme_path
from hollowgit.core.plan import PlanRejected, build_plan_from_manifest
from hollowgit.core.validate import validate_manifest, validate_plan

from .cache import PlanCache
from .github_verify import GitHubVerifier
from .llm_teaching import (
    SUPPORTED_LANGUAGES,
    OpenRouterEnricher,
    extract_readme_context_deterministic,
    normalize_language,
)

MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MB


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    cache_path: str = ".hollowgit-server/cache.sqlite3"
    verify_github: bool = False
    github_token: str | None = None
    github_api_base: str = "https://api.github.com"
    openrouter_api_key: str | None = None
    openrouter_model: str = "google/gemini-2.5-flash"
    openrouter_url: str = "https://openrouter.ai/api/v1/chat/completions"


class AicoreService:
    """Core request processor, usable directly in tests or behind ThreadingHTTPServer."""

    def __init__(self, config: ServerConfig):
        self.config = config
        self.cache = PlanCache(config.cache_path)
        self.verifier = GitHubVerifier(
            enabled=config.verify_github,
            token=config.github_token,
            api_base=config.github_api_base,
        )
        self.enricher = OpenRouterEnricher(
            api_key=config.openrouter_api_key,
            model=config.openrouter_model,
            endpoint_url=config.openrouter_url,
        )

    def health(self) -> dict:
        return {
            "ok": True,
            "service": "hollowgit-aicore",
            "version": __version__,
            "planner_version": PLANNER_VERSION,
            "compare_mode": "ast",
            "github_verify_enabled": self.verifier.enabled,
            "llm_enabled": self.enricher.configured,
            "supported_languages": SUPPORTED_LANGUAGES,
            "cached_plans": self.cache.count(),
        }

    def create_plan(self, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            return 400, {"error": "E_SCHEMA", "message": "request body must be a JSON object"}
        manifest = payload.get("manifest")
        if manifest is None and "files" in payload and "repo" in payload:
            # Allow raw manifest upload as well as {manifest, excerpts, options}.
            manifest = payload
            options = {}
            excerpts = None
        else:
            options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
            excerpts = payload.get("excerpts")

        # 1. Hostile manifest validation (Layer 1 & 2)
        m_issues = validate_manifest(manifest)
        if m_issues:
            return 422, {
                "error": m_issues[0].code,
                "message": m_issues[0].message,
                "issues": [i.as_dict() for i in m_issues],
            }

        # 2. Optional GitHub Layer 3 verification
        verification = self.verifier.verify_manifest(manifest)
        if verification.status == "mismatch":
            return 422, {
                "error": "E_GITHUB_MISMATCH",
                "message": verification.reason,
                "verification": verification.as_dict(),
            }
        history_trust = "verified" if verification.status == "verified" else "unverified"

        # 3. Content-keyed cache lookup
        repo = manifest["repo"]
        repo_id = f"{repo.get('host', 'github.com')}/{repo['owner']}/{repo['name']}".lower()
        requested_llm = options.get("teaching_mode", "auto") != "deterministic"
        use_llm = self.enricher.configured and requested_llm
        language_llm = normalize_language(options.get("language_llm"))
        cache_mode = f"llm:{language_llm}" if use_llm else "deterministic"
        include_docs_raw = options.get("include_docs") or []
        include_docs = set(include_docs_raw) if include_docs_raw else None
        enable_milestones = bool(options.get("enable_milestones", True))
        force_refresh = bool(options.get("force_refresh", False))

        if not force_refresh and not include_docs and enable_milestones:
            cached_plan = self.cache.get_by_key(
                repo_id, repo["head_sha"], manifest["manifest_hash"], PLANNER_VERSION, cache_mode,
            )
            if cached_plan is not None:
                return 200, {
                    "plan": cached_plan,
                    "cached": True,
                    "verification": verification.as_dict(),
                    "llm_stats": {
                        "enabled": use_llm,
                        "status": "cache_hit",
                        "calls": 0,
                        "language": language_llm if use_llm else "en",
                    },
                }

        # 4. Deterministic AST-only plan (never uses git or raw blobs)
        try:
            det_plan = build_plan_from_manifest(
                manifest,
                enable_milestones=enable_milestones,
                include_docs=include_docs,
                history_trust=history_trust,
            )
        except PlanRejected as exc:
            return 422, {"error": exc.code, "message": exc.message}

        det_plan["teaching_language"] = "en"
        if isinstance(excerpts, dict):
            readme_path = find_readme_path(excerpts.keys())
            if readme_path and isinstance(excerpts.get(readme_path), str):
                det_plan["readme_context"] = extract_readme_context_deterministic(
                    readme_path, excerpts[readme_path][:12_000],
                )

        # 5. Optional OpenRouter LLM teaching enrichment
        final_plan = det_plan
        llm_stats_dict: dict = {"enabled": False, "status": "deterministic", "calls": 0, "language": "en"}
        if use_llm:
            enriched_plan, llm_stats = self.enricher.enrich_plan(
                det_plan, excerpts=excerpts, language=language_llm,
            )
            p_issues = validate_plan(enriched_plan, manifest, blobs=None)
            if p_issues:
                # Defence in depth: never ship an invalid LLM-edited plan.
                det_plan["teaching_status"] = "degraded"
                det_plan["warnings"].append({
                    "code": "W_LLM_FALLBACK",
                    "message": "LLM enrichment failed validation; fell back to deterministic plan",
                })
                final_plan = det_plan
                llm_stats_dict = {**llm_stats.as_dict(), "status": "degraded_fallback"}
            else:
                final_plan = enriched_plan
                llm_stats_dict = llm_stats.as_dict()

        # 6. Server-side plan validation
        issues = validate_plan(final_plan, manifest, blobs=None)
        if issues:
            return 500, {
                "error": issues[0].code,
                "message": "server plan validation failed",
                "issues": [i.as_dict() for i in issues],
            }

        if not include_docs and enable_milestones:
            self.cache.put(final_plan, repo_id, teaching_mode=cache_mode)

        return 200, {
            "plan": final_plan,
            "cached": False,
            "verification": verification.as_dict(),
            "llm_stats": llm_stats_dict,
        }

    def get_plan(self, plan_id: str) -> dict | None:
        return self.cache.get_by_id(plan_id)

    def close(self) -> None:
        self.cache.close()


def _make_handler(service: AicoreService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            # Keep server stdout clean; errors still surface via HTTP status.
            return

        def _send_json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Content-Encoding")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self) -> None:
            self._send_json(200, {"ok": True})

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(200, service.health())
                return
            if parsed.path.startswith("/v1/plans/"):
                plan_id = urllib.parse.unquote(parsed.path[len("/v1/plans/"):])
                plan = service.get_plan(plan_id)
                if plan is None:
                    self._send_json(404, {"error": "E_NOT_FOUND", "message": f"plan {plan_id} not found"})
                else:
                    self._send_json(200, {"plan": plan, "cached": True})
                return
            self._send_json(404, {"error": "E_NOT_FOUND", "message": f"unknown route {parsed.path}"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/v1/plans":
                self._send_json(404, {"error": "E_NOT_FOUND", "message": f"unknown route {parsed.path}"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "E_BAD_REQUEST", "message": "invalid Content-Length"})
                return
            if length <= 0 or length > MAX_DECOMPRESSED_BYTES:
                self._send_json(413, {"error": "E_TOO_LARGE", "message": "request body empty or exceeds 64 MB"})
                return
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except OSError as exc:
                    self._send_json(400, {"error": "E_BAD_GZIP", "message": str(exc)})
                    return
                if len(raw) > MAX_DECOMPRESSED_BYTES:
                    self._send_json(413, {"error": "E_TOO_LARGE", "message": "decompressed payload exceeds 64 MB"})
                    return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(400, {"error": "E_BAD_JSON", "message": str(exc)})
                return
            status, result = service.create_plan(payload)
            self._send_json(status, result)

    return Handler


def create_http_server(config: ServerConfig) -> tuple[ThreadingHTTPServer, AicoreService]:
    service = AicoreService(config)
    httpd = ThreadingHTTPServer((config.host, config.port), _make_handler(service))
    return httpd, service


def serve_forever(config: ServerConfig) -> None:
    httpd, service = create_http_server(config)
    host, port = httpd.server_address
    print(f"HollowGit aicore server listening on http://{host}:{port}")
    print(f"  planner: {PLANNER_VERSION} | compare_mode: ast")
    print(f"  cache:   {os.path.abspath(config.cache_path)}")
    print(f"  github:  {'enabled' if service.verifier.enabled else 'disabled (local/offline mode)'}")
    print(f"  llm:     {'OpenRouter (' + config.openrouter_model + ')' if service.enricher.configured else 'disabled (deterministic mode)'}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.close()
