"""Unified HollowGit CLI (local-first terminal workflow and optional planning server)."""

from __future__ import annotations

import argparse
import os
import sys

from hollowgit.client.session import (
    PREGEN_WINDOW,
    ClientError,
    enrich_next_session_window,
    get_roadmap_state,
    get_task_detail,
    init_session,
    run_session_milestone,
    save_and_check_file,
)
from hollowgit.client.storage import default_storage_dir
from hollowgit.server.app import ServerConfig, serve_forever
from hollowgit.server.llm_teaching import resolve_llm_config_from_env


def _load_env_file(path: str | None) -> None:
    """Load KEY=VALUE pairs into os.environ without printing values."""
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip()
                if key and key not in os.environ:
                    os.environ[key] = val.strip().strip('"').strip("'")


def _server_config_from_args(args) -> ServerConfig:
    _load_env_file(getattr(args, "env_file", None))
    llm_cfg = resolve_llm_config_from_env()
    return ServerConfig(
        host=args.host,
        port=args.port,
        cache_path=args.cache_path,
        verify_github=args.verify_github,
        github_token=os.environ.get("GITHUB_TOKEN"),
        llm_config=llm_cfg,
    )


def _cmd_server(args) -> int:
    serve_forever(_server_config_from_args(args))
    return 0


def _cmd_start(args) -> int:
    _load_env_file(getattr(args, "env_file", None))
    roadmap = init_session(
        args.source,
        args.workspace,
        args.server_url,
        storage_dir=args.storage_dir,
        include_excerpts=not args.no_excerpts,
        teaching_mode=args.teaching_mode,
        language_llm=args.language_llm,
        enable_milestones=not args.no_milestones,
    )
    p = roadmap["progress"]
    r = roadmap["repo"]
    roll = roadmap.get("rolling_enrichment") or {}
    print(f"Session ready: {r['owner']}/{r['name']} @ {r['head_sha'][:7]}")
    print(f"  Workspace:   {roadmap['session']['workspace_dir']}")
    print(f"  Mode:        {roadmap['session']['server_url']}")
    print(f"  Tasks:       {p['total']} (enriched: {roll.get('enriched_count', 0)}/{p['total']}, provisioned: {len(roadmap['provisioning'])}, milestones: {len(roadmap['milestones'])})")
    print(f"  Cache hit:   {roadmap['session']['cached_from_server']} | history_trust: {roadmap['history_trust']} | teaching: {roadmap['teaching_status']}")
    print(f"  Next task:   {p['active_task_id']}")
    return 0


def _cmd_enrich(args) -> int:
    _load_env_file(getattr(args, "env_file", None))
    res = enrich_next_session_window(
        args.workspace,
        start_task_id=args.start_task_id,
        window_size=args.window_size,
        server_url=args.server_url,
        force_refresh=args.force_refresh,
    )
    roll = (res.get("roadmap") or {}).get("rolling_enrichment") or {}
    print(f"Enriched {res.get('enriched_count', 0)} task(s) (total enriched: {roll.get('enriched_count', 0)}/{roll.get('total_tasks', 0)}).")
    return 0


def _cmd_status(args) -> int:
    roadmap = get_roadmap_state(args.workspace)
    p = roadmap["progress"]
    r = roadmap["repo"]
    print(f"{r['owner']}/{r['name']} @ {r['head_sha'][:7]} — {p['passed']}/{p['total']} ({p['percent']}%)")
    for t in roadmap["tasks"]:
        mark = {
            "passed": "[PASS]",
            "unlocked": "[NEXT]",
            "milestone_pending": "[TEST]",
            "regressed": "[REGR]",
            "locked": "[LOCK]",
        }.get(t["status"], "[    ]")
        print(f"  {mark} {t['order']:>3}. {t['id']}  {t['title']} ({t['path']} L{t['start_line']}-{t['end_line']})")
    return 0


def _cmd_show(args) -> int:
    detail = get_task_detail(args.workspace, args.task_id)
    task = detail["task"]
    tf = task["target"]["files"][0]
    ref = tf["source_ref"]
    print(f"Task #{task['order']} [{detail['status']}] {task['id']}: {task['title']}")
    print(f"File: {tf['path']} ({tf['mode']}, lines {ref['start_line']}-{ref['end_line']})")
    print(f"Goal: {task['teaching']['goal']}")
    print(f"History: {task['teaching']['history_note']}")
    print("--- Target Slice ---")
    print(detail["target_code"], end="" if detail["target_code"].endswith("\n") else "\n")
    return 0


def _cmd_check(args) -> int:
    detail = get_task_detail(args.workspace, args.task_id)
    path = detail["task"]["target"]["files"][0]["path"]
    res = save_and_check_file(args.workspace, path, content=None, task_id=detail["task"]["id"])
    for chk in res.get("checks", []):
        tag = "PASS" if chk["ok"] else "FAIL"
        print(f"[{tag}] {chk['type']} ({chk['path']}): {chk['detail']}")
    if res.get("regressed"):
        print(f"REGRESSED: {', '.join(res['regressed'])} (relocked: {', '.join(res.get('relocked', []))})")
    if res.get("milestone_ready"):
        print(f"Code checks passed. Run milestone with: hollowgit milestone --workspace {args.workspace} {res['task_id']} --consent --trust-workspace")
    return 0 if res.get("ok") else 1


def _cmd_milestone(args) -> int:
    res = run_session_milestone(
        args.workspace,
        args.task_id,
        consent=args.consent,
        workspace_trust=args.trust_workspace,
        timeout_s=args.timeout,
    )
    if res.get("result"):
        r = res["result"]
        print(f"[{r['code']}] exit={r['exit_code']} duration={r['duration_s']}s")
        if r.get("output_tail"):
            print(r["output_tail"])
    else:
        print(f"[{res.get('code', 'error')}] {res.get('error', '')}")
    return 0 if res.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(prog="hollowgit", description="HollowGit MVP CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("server", help="Run the stateless aicore planning server")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8787)
    p_srv.add_argument("--cache-path", default=os.path.join(default_storage_dir(), "server-cache.sqlite3"))
    p_srv.add_argument("--verify-github", action="store_true")
    p_srv.add_argument("--env-file", help="Optional KEY=VALUE env file to load (e.g. .env)")
    p_srv.set_defaults(func=_cmd_server)

    p_start = sub.add_parser("start", help="Initialise a learner workspace from a GitHub URL or local repo")
    p_start.add_argument("source", help="Public GitHub URL, sample:good|notests|failing|hanging, or local repo path")
    p_start.add_argument("--workspace", required=True)
    p_start.add_argument("--server-url", default="local", help="'local' (default, zero-server) or HTTP aicore server URL")
    p_start.add_argument("--storage-dir")
    p_start.add_argument("--teaching-mode", default="auto", choices=["auto", "deterministic"])
    p_start.add_argument("--language-llm", default="en")
    p_start.add_argument("--env-file", help="Optional KEY=VALUE env file to load for BYOK LLM")
    p_start.add_argument("--no-excerpts", action="store_true")
    p_start.add_argument("--no-milestones", action="store_true")
    p_start.set_defaults(func=_cmd_start)

    p_enr = sub.add_parser("enrich", help="Enrich the next rolling window of unenriched tasks")
    p_enr.add_argument("--workspace", required=True)
    p_enr.add_argument("--start-task-id")
    p_enr.add_argument("--window-size", type=int, default=PREGEN_WINDOW)
    p_enr.add_argument("--server-url")
    p_enr.add_argument("--env-file", help="Optional KEY=VALUE env file to load for BYOK LLM")
    p_enr.add_argument("--force-refresh", action="store_true")
    p_enr.set_defaults(func=_cmd_enrich)

    p_st = sub.add_parser("status", help="Show roadmap progress for a learner workspace")
    p_st.add_argument("--workspace", required=True)
    p_st.set_defaults(func=_cmd_status)

    p_sh = sub.add_parser("show", help="Show task teaching and target slice")
    p_sh.add_argument("--workspace", required=True)
    p_sh.add_argument("task_id", nargs="?")
    p_sh.set_defaults(func=_cmd_show)

    p_ck = sub.add_parser("check", help="Run AST/directive/text checks for a task")
    p_ck.add_argument("--workspace", required=True)
    p_ck.add_argument("task_id", nargs="?")
    p_ck.set_defaults(func=_cmd_check)

    p_ml = sub.add_parser("milestone", help="Run consent-gated milestone tests in learner workspace")
    p_ml.add_argument("--workspace", required=True)
    p_ml.add_argument("task_id")
    p_ml.add_argument("--consent", action="store_true")
    p_ml.add_argument("--trust-workspace", action="store_true")
    p_ml.add_argument("--timeout", type=float)
    p_ml.set_defaults(func=_cmd_milestone)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ClientError, FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
