"""JSON CLI bridge invoked off the main thread by the VS Code extension."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys

from hollowgit.core import env as env_mgr

from .session import (
    PREGEN_WINDOW,
    PROGRESS_PREFIX,
    ClientError,
    enrich_next_session_window,
    get_roadmap_state,
    get_task_detail,
    init_session,
    install_session_deps,
    materialize_provisioning,
    refresh_session_language,
    run_session_milestone,
    save_and_check_file,
    set_session_mode,
    setup_session_env,
)
from .practice import create_session_practice
from .storage import default_storage_dir, load_session_bundle
from .url_check import resolve_source


def _handle_sigterm(_signum: int, _frame) -> None:
    raise SystemExit(130)


def main(argv: list[str] | None = None) -> int:
    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        except (OSError, ValueError):
            pass
    # Ensure UTF-8 stdout/stderr on Windows (prevents UnicodeEncodeError on cp1252 with vi/zh/ja/ko prose).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(prog="hollowgit.client.bridge")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_url = sub.add_parser("validate-url")
    p_url.add_argument("--source", required=True)
    p_url.add_argument("--no-local", action="store_true")

    p_init = sub.add_parser("init")
    p_init.add_argument("--source", required=True)
    p_init.add_argument("--workspace", required=True)
    p_init.add_argument("--server-url", default="local")
    p_init.add_argument("--storage-dir")
    p_init.add_argument("--teaching-mode", default="auto")
    p_init.add_argument("--language-llm", default="en")
    p_init.add_argument("--no-excerpts", action="store_true")

    p_lang = sub.add_parser("refresh-language")
    p_lang.add_argument("--workspace", required=True)
    p_lang.add_argument("--language-llm", required=True)
    p_lang.add_argument("--server-url")
    p_lang.add_argument("--storage-dir")
    p_lang.add_argument("--no-excerpts", action="store_true")
    p_lang.add_argument("--force-refresh", action="store_true")

    p_enrich = sub.add_parser("enrich-next")
    p_enrich.add_argument("--workspace", required=True)
    p_enrich.add_argument("--start-task-id")
    p_enrich.add_argument("--window-size", type=int, default=PREGEN_WINDOW)
    p_enrich.add_argument("--server-url")
    p_enrich.add_argument("--storage-dir")
    p_enrich.add_argument("--force-refresh", action="store_true")
    excerpt_options = p_enrich.add_mutually_exclusive_group()
    excerpt_options.add_argument("--no-excerpts", dest="include_excerpts", action="store_false")
    excerpt_options.add_argument("--include-excerpts", dest="include_excerpts", action="store_true")
    p_enrich.set_defaults(include_excerpts=None)

    p_practice = sub.add_parser("create-practice")
    p_practice.add_argument("--workspace", required=True)
    p_practice.add_argument("--path", required=True)
    p_practice.add_argument("--server-url")
    p_practice.add_argument("--no-excerpts", action="store_true")

    p_road = sub.add_parser("roadmap")
    p_road.add_argument("--workspace", required=True)

    p_detail = sub.add_parser("task-detail")
    p_detail.add_argument("--workspace", required=True)
    p_detail.add_argument("--task-id")

    p_save = sub.add_parser("on-save")
    p_save.add_argument("--workspace", required=True)
    p_save.add_argument("--path", required=True)
    p_save.add_argument("--task-id")

    p_mat = sub.add_parser("materialize")
    p_mat.add_argument("--workspace", required=True)

    p_mile = sub.add_parser("run-milestone")
    p_mile.add_argument("--workspace", required=True)
    p_mile.add_argument("--task-id", required=True)
    p_mile.add_argument("--consent", action="store_true")
    p_mile.add_argument("--workspace-trust", action="store_true")
    p_mile.add_argument("--timeout", type=float)

    sub.add_parser("preflight")
    sub.add_parser("local-effort-options")

    p_env = sub.add_parser("setup-env")
    p_env.add_argument("--workspace", required=True)
    p_env.add_argument("--python-version")
    p_env.add_argument("--recreate", action="store_true")

    p_deps = sub.add_parser("install-deps")
    p_deps.add_argument("--workspace", required=True)
    p_deps.add_argument("--consent", action="store_true")
    p_deps.add_argument("--workspace-trust", action="store_true")
    p_deps.add_argument("--timeout", type=float, default=300.0)
    p_deps.add_argument("--target", choices=["python", "js_ts_jsx_tsx"])

    p_mode = sub.add_parser("set-mode")
    p_mode.add_argument("--workspace", required=True)
    p_mode.add_argument("--mode", required=True, choices=["free-edit", "strict", "reset"])

    p_del_cache = sub.add_parser("delete-cached-plan")
    p_del_cache.add_argument("--plan-id", required=True)
    p_del_cache.add_argument("--storage-dir")

    args = parser.parse_args(argv)
    default_env_storage = os.environ.get("HOLLOWGIT_STORAGE_DIR") or None
    try:
        if args.cmd == "validate-url":
            spec = resolve_source(args.source, allow_local=not args.no_local)
            out = {"ok": True, "source": spec.repo_meta(), "kind": spec.kind, "raw": spec.raw}
        elif args.cmd == "init":
            def _emit_progress(event: dict) -> None:
                try:
                    sys.stderr.write(f"{PROGRESS_PREFIX}{json.dumps(event, ensure_ascii=False)}\n")
                    sys.stderr.flush()
                except OSError:
                    pass

            out = {
                "ok": True,
                "roadmap": init_session(
                    args.source,
                    args.workspace,
                    args.server_url,
                    storage_dir=args.storage_dir or default_env_storage,
                    include_excerpts=not args.no_excerpts,
                    teaching_mode=args.teaching_mode,
                    language_llm=args.language_llm,
                    on_progress=_emit_progress,
                ),
            }
        elif args.cmd == "refresh-language":
            out = {
                "ok": True,
                "roadmap": refresh_session_language(
                    args.workspace,
                    args.language_llm,
                    server_url=args.server_url,
                    storage_dir=args.storage_dir or default_env_storage,
                    include_excerpts=not args.no_excerpts,
                    force_refresh=args.force_refresh,
                ),
            }
        elif args.cmd == "enrich-next":
            out = enrich_next_session_window(
                args.workspace,
                start_task_id=args.start_task_id,
                window_size=args.window_size,
                server_url=args.server_url,
                storage_dir=args.storage_dir or default_env_storage,
                force_refresh=args.force_refresh,
                include_excerpts=args.include_excerpts,
            )
        elif args.cmd == "create-practice":
            out = create_session_practice(
                args.workspace, args.path, server_url=args.server_url,
                include_excerpts=not args.no_excerpts, storage_dir=default_env_storage,
            )
        elif args.cmd == "roadmap":
            out = {"ok": True, "roadmap": get_roadmap_state(args.workspace)}
        elif args.cmd == "task-detail":
            out = {"ok": True, "detail": get_task_detail(args.workspace, args.task_id)}
        elif args.cmd == "on-save":
            out = save_and_check_file(args.workspace, args.path, task_id=args.task_id)
        elif args.cmd == "materialize":
            session, plan, _ = load_session_bundle(args.workspace)
            written = materialize_provisioning(session["workspace_dir"], plan, session["clone_dir"])
            out = {"ok": True, "written": len(written), "files": written}
        elif args.cmd == "run-milestone":
            out = run_session_milestone(
                args.workspace,
                args.task_id,
                consent=args.consent,
                workspace_trust=args.workspace_trust,
                timeout_s=args.timeout,
            )
        elif args.cmd == "preflight":
            out = {"ok": True, **env_mgr.detect_environment()}
        elif args.cmd == "local-effort-options":
            from hollowgit.server.llm_teaching import OpenAICompatibleEnricher, resolve_llm_config_from_env

            enricher = OpenAICompatibleEnricher.from_config(resolve_llm_config_from_env())
            out = {"ok": True, "options": enricher.local_effort_options}
        elif args.cmd == "setup-env":
            out = setup_session_env(
                args.workspace,
                python_version=args.python_version,
                recreate=args.recreate,
            )
        elif args.cmd == "install-deps":
            out = install_session_deps(
                args.workspace,
                consent=args.consent,
                workspace_trust=args.workspace_trust,
                timeout_s=args.timeout,
                target=args.target,
            )
        elif args.cmd == "set-mode":
            out = set_session_mode(args.workspace, args.mode)
        elif args.cmd == "delete-cached-plan":
            from hollowgit.server.cache import PlanCache

            storage = args.storage_dir or default_env_storage or default_storage_dir()
            cache_path = os.path.join(storage, "local-cache.sqlite3")
            deleted = 0
            if os.path.isfile(cache_path):
                cache = PlanCache(cache_path)
                try:
                    deleted = cache.delete_plan(args.plan_id)
                finally:
                    cache.close()
            out = {"ok": True, "deleted": deleted, "plan_id": args.plan_id}
        else:
            out = {"ok": False, "error": "E_CMD", "message": f"unknown command {args.cmd}"}
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except (ClientError, ValueError, FileNotFoundError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        msg = getattr(exc, "message", str(exc))
        print(json.dumps({"ok": False, "error": code, "message": msg}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
