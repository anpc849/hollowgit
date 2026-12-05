"""HollowGit aicore HTTP server & in-process service.

Routes:
- ``GET  /health``
- ``POST /v1/plans``             (initial plan + first PREGEN_WINDOW=8 tasks)
- ``POST /v1/plans/enrich-batch`` (on-demand rolling eight-task enrichment + cache merge)
- ``GET  /v1/plans/<id>``
- ``POST /v1/practice`` (generate a playground without executing it)

The server NEVER clones a repository and NEVER runs a git binary on user input.
"""

from __future__ import annotations

import gzip
import io
import hashlib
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
from .cli_llm import is_cli_provider, is_loopback_host
from .github_verify import GitHubVerifier
from .llm_teaching import (
    MAX_BATCH_WINDOW,
    MENTOR_GUIDE_VERSION,
    PREGEN_WINDOW,
    SUPPORTED_LANGUAGES,
    LLMConfig,
    OpenAICompatibleEnricher,
    apply_task_enrichment_updates,
    compute_rolling_summary,
    extract_readme_context_deterministic,
    has_mentor_guide,
    normalize_language,
    resolve_llm_config,
    teaching_window,
)

from .practice import generate_practice

MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MB


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    cache_path: str = ".hollowgit-server/cache.sqlite3"
    verify_github: bool = False
    github_token: str | None = None
    github_api_base: str = "https://api.github.com"
    # Legacy OpenRouter fields (kept for full backward compatibility)
    openrouter_api_key: str | None = None
    openrouter_model: str = "google/gemini-2.5-flash"
    openrouter_url: str = "https://openrouter.ai/api/v1/chat/completions"
    # Provider-agnostic OpenAI-compatible & local CLI LLM fields
    llm_provider: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    llm_cli_path: str | None = None
    llm_config: LLMConfig | None = None
    initial_enrichment_window: int = PREGEN_WINDOW


class AicoreService:
    """Core request processor, usable directly in-process (Local-First) or behind ThreadingHTTPServer."""

    def __init__(self, config: ServerConfig):
        self.config = config
        self.cache = PlanCache(config.cache_path)
        self.verifier = GitHubVerifier(
            enabled=config.verify_github,
            token=config.github_token,
            api_base=config.github_api_base,
        )
        if config.llm_config is not None:
            self.enricher = OpenAICompatibleEnricher.from_config(config.llm_config)
        elif config.llm_provider or config.llm_base_url or config.llm_api_key:
            resolved = resolve_llm_config(
                provider=config.llm_provider,
                base_url=config.llm_base_url,
                api_key=config.llm_api_key or config.openrouter_api_key,
                model=config.llm_model if is_cli_provider(config.llm_provider) else (config.llm_model or config.openrouter_model),
                cli_path=config.llm_cli_path,
            )
            self.enricher = OpenAICompatibleEnricher.from_config(resolved)
        else:
            self.enricher = OpenAICompatibleEnricher(
                provider="openrouter",
                api_key=config.openrouter_api_key,
                model=config.openrouter_model,
                endpoint_url=config.openrouter_url,
            )

    def _llm_cache_mode(self, language: str, include_excerpts: bool = True) -> str:
        # The VS Code proxy chooses a fresh loopback port on each extension activation.
        endpoint = "" if self.enricher.provider == "vscode-lm" else self.enricher.endpoint_url
        identity = json.dumps((
            MENTOR_GUIDE_VERSION, include_excerpts,
            self.enricher.provider, self.enricher.model, endpoint, self.enricher.reasoning_effort,
            self.enricher.custom_reasoning_format,
        ))
        return f"llm:{language}:{hashlib.sha256(identity.encode()).hexdigest()}"

    def health(self) -> dict:
        return {
            "ok": True,
            "service": "hollowgit-aicore",
            "version": __version__,
            "planner_version": PLANNER_VERSION,
            "compare_mode": "ast",
            "github_verify_enabled": self.verifier.enabled,
            "llm_enabled": self.enricher.configured,
            "llm_provider": self.enricher.provider if self.enricher.configured else "off",
            "llm_transport": self.enricher.transport if self.enricher.configured else "off",
            "llm_model": self.enricher.model if self.enricher.configured else "",
            "rolling_pregen_window": self.config.initial_enrichment_window,
            "supported_languages": SUPPORTED_LANGUAGES,
            "cached_plans": self.cache.count(),
        }

    def create_plan(self, payload: dict, *, on_progress=None, load_excerpts=None) -> tuple[int, dict]:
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
        subpath_suffix = f"/{repo['subpath']}" if repo.get("subpath") else ""
        repo_id = f"{repo.get('host', 'github.com')}/{repo['owner']}/{repo['name']}{subpath_suffix}".lower()
        requested_llm = options.get("teaching_mode", "auto") != "deterministic"
        use_llm = self.enricher.configured and requested_llm
        language_llm = normalize_language(options.get("language_llm"))
        include_excerpts = bool(options.get("include_excerpts", True))
        cache_mode = self._llm_cache_mode(language_llm, include_excerpts) if use_llm else "deterministic"
        include_docs_raw = options.get("include_docs") or []
        include_docs = set(include_docs_raw) if include_docs_raw else None
        enable_milestones = bool(options.get("enable_milestones", True))
        force_refresh = bool(options.get("force_refresh", False))
        initial_window = teaching_window(options.get("initial_window", self.config.initial_enrichment_window))

        if not force_refresh and not include_docs and enable_milestones:
            cached_plan = self.cache.get_by_key(
                repo_id, repo["head_sha"], manifest["manifest_hash"], PLANNER_VERSION, cache_mode,
            )
            if cached_plan is not None:
                if on_progress is not None:
                    try:
                        on_progress({
                            "stage": "teaching",
                            "step": 4,
                            "total_steps": 5,
                            "percent": 82,
                            "label": "Loaded cached roadmap",
                            "detail": f"Cache hit ({len(cached_plan.get('tasks', []))} tasks)",
                            "meta": {"tasks": len(cached_plan.get("tasks", []))},
                        })
                    except Exception:
                        pass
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
        for task in det_plan["tasks"]:
            task["teaching_enriched"] = False
        det_plan["rolling_enrichment"] = compute_rolling_summary(
            det_plan, window_size=self.config.initial_enrichment_window,
        )
        if on_progress is not None:
            try:
                active_phases = sum(1 for p in det_plan.get("phases", []) if p.get("task_count", 0) > 0)
                on_progress({
                    "stage": "plan",
                    "step": 3,
                    "total_steps": 5,
                    "percent": 55,
                    "label": "Building roadmap",
                    "detail": f"Built {len(det_plan.get('tasks', []))} tasks across {active_phases} phases",
                    "meta": {"tasks": len(det_plan.get("tasks", []))},
                })
            except Exception:
                pass
        if not include_excerpts:
            excerpts = None
        elif load_excerpts is not None:
            excerpts = load_excerpts(det_plan, initial_window if use_llm else 0)
        if isinstance(excerpts, dict):
            readme_path = find_readme_path(excerpts.keys())
            if readme_path and isinstance(excerpts.get(readme_path), str):
                det_plan["readme_context"] = extract_readme_context_deterministic(
                    readme_path, excerpts[readme_path][:12_000],
                )

        # 5. Optional LLM teaching enrichment (initial rolling window)
        final_plan = det_plan
        llm_stats_dict: dict = {"enabled": False, "status": "deterministic", "calls": 0, "language": "en"}
        if use_llm:
            enriched_plan, llm_stats = self.enricher.enrich_plan(
                det_plan,
                excerpts=excerpts,
                language=language_llm,
                initial_window=initial_window,
                on_progress=on_progress,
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

        should_cache = (not include_docs) and enable_milestones and (
            (not use_llm) or final_plan.get("teaching_status") == "enriched"
        )
        if should_cache:
            self.cache.put(final_plan, repo_id, teaching_mode=cache_mode)

        return 200, {
            "plan": final_plan,
            "cached": False,
            "verification": verification.as_dict(),
            "llm_stats": llm_stats_dict,
        }

    def enrich_batch(self, payload: dict) -> tuple[int, dict]:
        """Enrich an on-demand batch of up to MAX_BATCH_WINDOW tasks and merge into SQLite cache."""
        if not isinstance(payload, dict):
            return 400, {"error": "E_SCHEMA", "message": "request body must be a JSON object"}

        plan_id = payload.get("plan_id")
        if not isinstance(plan_id, str) or not plan_id.strip():
            return 400, {"error": "E_SCHEMA", "message": "plan_id must be a non-empty string"}

        raw_tasks = payload.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return 400, {"error": "E_SCHEMA", "message": "tasks must be a non-empty list"}
        if len(raw_tasks) > MAX_BATCH_WINDOW:
            return 422, {
                "error": "E_BATCH_TOO_LARGE",
                "message": f"at most {MAX_BATCH_WINDOW} tasks may be enriched per batch request",
            }
        for item in raw_tasks:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("id"), str)
                or not isinstance((item.get("target") or {}).get("files"), list)
                or not item["target"]["files"]
            ):
                return 400, {"error": "E_SCHEMA", "message": "each task must include id and target.files"}

        language_llm = normalize_language(payload.get("language_llm"))
        include_excerpts = bool(payload.get("include_excerpts", True))
        cache_mode = self._llm_cache_mode(language_llm, include_excerpts)
        force_refresh = bool(payload.get("force_refresh", False))
        raw_excerpts = payload.get("excerpts")
        excerpts = raw_excerpts if include_excerpts and isinstance(raw_excerpts, dict) else {}
        readme_context = payload.get("readme_context") if isinstance(payload.get("readme_context"), dict) else None
        dep_paths = payload.get("dep_paths_by_id") if isinstance(payload.get("dep_paths_by_id"), dict) else None

        # 1. Serve any already-enriched tasks directly from cache!
        cached_entry = self.cache.get_by_id_and_mode(plan_id, cache_mode)
        cached_updates: dict[str, dict] = {}
        pending_tasks: list[dict] = []
        if cached_entry is not None and not force_refresh:
            cached_plan, _cached_repo_id = cached_entry
            if readme_context is None and isinstance(cached_plan.get("readme_context"), dict):
                readme_context = cached_plan["readme_context"]
            cached_by_id = {t["id"]: t for t in cached_plan.get("tasks") or []}
            for req_t in raw_tasks:
                ct = cached_by_id.get(req_t["id"])
                if ct and has_mentor_guide(ct):
                    cached_updates[req_t["id"]] = {
                        "title": ct.get("title", ""),
                        "teaching": ct.get("teaching", {}),
                        "confidence": ct.get("confidence", {}),
                        "teaching_enriched": True,
                    }
                else:
                    pending_tasks.append(req_t)
        else:
            pending_tasks = list(raw_tasks)

        if not pending_tasks:
            return 200, {
                "ok": True,
                "plan_id": plan_id,
                "language_llm": language_llm,
                "cached": True,
                "updates": cached_updates,
                "llm_stats": {
                    "enabled": self.enricher.configured,
                    "status": "cache_hit",
                    "calls": 0,
                    "language": language_llm,
                },
            }

        if not self.enricher.configured:
            return 200, {
                "ok": True,
                "plan_id": plan_id,
                "language_llm": language_llm,
                "cached": bool(cached_updates),
                "updates": cached_updates,
                "llm_stats": {
                    "enabled": False,
                    "status": "deterministic",
                    "calls": 0,
                    "language": language_llm,
                },
            }

        # 2. Call provider-agnostic LLM enricher for the unenriched tasks in this batch
        fresh_updates, llm_stats = self.enricher.enrich_task_batch(
            pending_tasks,
            language=language_llm,
            readme_context=readme_context,
            excerpts=excerpts,
            dep_paths_by_id=dep_paths,
        )

        # 3. Incrementally merge newly enriched tasks back into SQLite PlanCache
        if fresh_updates and cached_entry is not None:
            cached_plan, cached_repo_id = cached_entry
            apply_task_enrichment_updates(cached_plan, fresh_updates)
            self.cache.put(cached_plan, cached_repo_id, teaching_mode=cache_mode)

        merged_updates = {**cached_updates, **fresh_updates}
        return 200, {
            "ok": True,
            "plan_id": plan_id,
            "language_llm": language_llm,
            "cached": False,
            "updates": merged_updates,
            "llm_stats": llm_stats.as_dict(),
        }

    def create_practice(self, payload: dict) -> tuple[int, dict]:
        return generate_practice(self.enricher, payload)

    def get_plan(self, plan_id: str) -> dict | None:
        return self.cache.get_by_id(plan_id)

    def close(self) -> None:
        self.cache.close()


def _safe_gunzip(raw: bytes, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    """Decompress gzip stream with a hard upper bound to block gzip-bomb OOM DoS."""
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        out = gz.read(max_bytes + 1)
    if len(out) > max_bytes:
        raise OverflowError(f"decompressed payload exceeds {max_bytes} bytes")
    return out


def _make_handler(service: AicoreService):
    class Handler(BaseHTTPRequestHandler):
        timeout = 30.0

        def log_message(self, format: str, *args) -> None:
            # Keep server stdout clean; errors still surface via HTTP status.
            return

        def _send_json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self) -> None:
            self._send_json(405, {"error": "E_METHOD", "message": "CORS preflight is disabled"})

        def do_GET(self) -> None:
            try:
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
            except Exception:
                self._send_json(500, {"error": "E_INTERNAL", "message": "internal server error"})

        def do_POST(self) -> None:
            try:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path not in {"/v1/plans", "/v1/plans/enrich-batch", "/v1/practice"}:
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
                        raw = _safe_gunzip(raw, MAX_DECOMPRESSED_BYTES)
                    except OverflowError:
                        self._send_json(413, {"error": "E_TOO_LARGE", "message": "decompressed payload exceeds 64 MB"})
                        return
                    except (OSError, EOFError) as exc:
                        self._send_json(400, {"error": "E_BAD_GZIP", "message": str(exc)})
                        return
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": "E_BAD_JSON", "message": str(exc)})
                    return
                if parsed.path == "/v1/plans/enrich-batch":
                    status, result = service.enrich_batch(payload)
                elif parsed.path == "/v1/practice":
                    status, result = service.create_practice(payload)
                else:
                    status, result = service.create_plan(payload)
                self._send_json(status, result)
            except Exception:
                self._send_json(500, {"error": "E_INTERNAL", "message": "internal server error"})

    return Handler


def create_http_server(config: ServerConfig) -> tuple[ThreadingHTTPServer, AicoreService]:
    service = AicoreService(config)
    if service.enricher.configured and service.enricher.transport == "cli" and not is_loopback_host(config.host):
        provider_name = service.enricher.provider
        service.close()
        raise ValueError(
            f"CLI LLM provider {provider_name!r} is restricted to single-user local/loopback usage "
            f"(127.0.0.1 / localhost) to comply with provider Terms of Service. "
            f"Refusing to bind on {config.host!r}; use an API-key provider (openrouter, openai, gemini) "
            "for shared servers."
        )
    httpd = ThreadingHTTPServer((config.host, config.port), _make_handler(service))
    return httpd, service


def serve_forever(config: ServerConfig) -> None:
    httpd, service = create_http_server(config)
    host, port = httpd.server_address
    print(f"HollowGit aicore server listening on http://{host}:{port}")
    print(f"  planner: {PLANNER_VERSION} | compare_mode: ast | rolling_window: {config.initial_enrichment_window}")
    print(f"  cache:   {os.path.abspath(config.cache_path)}")
    print(f"  github:  {'enabled' if service.verifier.enabled else 'disabled (local/offline mode)'}")
    llm_desc = (
        f"{service.enricher.provider} ({service.enricher.model})"
        if service.enricher.configured
        else "disabled (deterministic mode)"
    )
    print(f"  llm:     {llm_desc}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.close()
