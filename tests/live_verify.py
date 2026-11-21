#!/usr/bin/env python3
"""Live end-to-end verification against real GitHub and OpenRouter APIs.

Never prints or logs any API key or credential.
Run with:
    prototype/.venv-hollowgit-proto/bin/python tests/live_verify.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from hollowgit.client.session import get_task_detail, init_session  # noqa: E402
from hollowgit.core import gitio  # noqa: E402
from hollowgit.server.app import ServerConfig, create_http_server  # noqa: E402


def _load_openrouter_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENROUTER_KEY")
    if key:
        return key.strip()
    env_path = os.path.join(ROOT, "openrouter_key.env")
    if os.path.isfile(env_path):
        with open(env_path, encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() in {"OPENROUTER_API_KEY", "OPENROUTER_KEY"}:
                        return v.strip().strip('"').strip("'")
    return ""


def main() -> int:
    api_key = _load_openrouter_key()
    model = os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash")
    print(f"OpenRouter key loaded: {'yes' if bool(api_key) else 'NO'} | model: {model}")

    with tempfile.TemporaryDirectory(prefix="hollowgit-live-") as tmp:
        cfg = ServerConfig(
            host="127.0.0.1",
            port=0,
            cache_path=os.path.join(tmp, "live-cache.sqlite3"),
            verify_github=True,
            github_token=os.environ.get("GITHUB_TOKEN"),
            openrouter_api_key=api_key or None,
            openrouter_model=model,
        )
        httpd, service = create_http_server(cfg)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        server_url = f"http://127.0.0.1:{httpd.server_address[1]}"
        storage = os.path.join(tmp, "storage")

        try:
            # 1. Live OpenRouter enrichment on sample:good (7 tasks)
            print("\n== 1. Live OpenRouter LLM teaching on sample:good ==")
            t0 = time.monotonic()
            ws1 = os.path.join(tmp, "ws-sample")
            r1 = init_session(
                "sample:good", ws1, server_url,
                storage_dir=storage, include_excerpts=True, teaching_mode="auto",
            )
            dt1 = time.monotonic() - t0
            print(f"status: teaching={r1['teaching_status']} history_trust={r1['history_trust']} tasks={r1['progress']['total']} wall={dt1:.2f}s")
            print("llm_stats:", json.dumps(r1["session"]["llm_stats"]))
            print("phases:", [(p["id"], p["name"]) for p in r1["phases"] if p["task_count"] > 0])
            sample_detail = get_task_detail(ws1, r1["tasks"][0]["id"])
            print("sample task 1 title:", sample_detail["task"]["title"])
            print("sample task 1 goal:", sample_detail["task"]["teaching"]["goal"])

            # 2. Live GitHub partial clone + Layer 3 GitHub verification + OpenRouter on PocketFlow
            print("\n== 2. Live GitHub URL clone + Layer 3 verify + OpenRouter on PocketFlow ==")
            t1 = time.monotonic()
            ws2 = os.path.join(tmp, "ws-pocketflow")
            gh_url = "https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge"
            r2 = init_session(
                gh_url, ws2, server_url,
                storage_dir=storage, include_excerpts=True, teaching_mode="auto",
            )
            dt2 = time.monotonic() - t1
            print(f"repo: {r2['repo']['owner']}/{r2['repo']['name']} @ {r2['repo']['head_sha'][:7]}")
            print(f"status: teaching={r2['teaching_status']} history_trust={r2['history_trust']} tasks={r2['progress']['total']} wall={dt2:.2f}s")
            print("verification:", json.dumps(r2["session"]["verification"]))
            print("llm_stats:", json.dumps(r2["session"]["llm_stats"]))
            print("phases:", [(p["id"], p["name"]) for p in r2["phases"] if p["task_count"] > 0])

            # Check whether GitHub actually honored --filter=blob:limit=1m
            clone_dir = json.load(open(os.path.join(ws2, ".hollowgit", "session.json")))["clone_dir"]
            manifest_data = json.load(open(os.path.join(ws2, ".hollowgit", "manifest.json")))
            print("clone metadata:", json.dumps(manifest_data["clone"]))
            print("partial_clone_filter:", gitio.partial_clone_filter(clone_dir))

            # 3. Cache hit check (second init must hit cache with 0 LLM calls)
            print("\n== 3. Live cache-hit verification on PocketFlow ==")
            t2 = time.monotonic()
            ws3 = os.path.join(tmp, "ws-pocketflow-cached")
            r3 = init_session(
                gh_url, ws3, server_url,
                storage_dir=storage, include_excerpts=True, teaching_mode="auto",
            )
            dt3 = time.monotonic() - t2
            print(f"cached={r3['session']['cached_from_server']} llm_stats={json.dumps(r3['session']['llm_stats'])} wall={dt3:.2f}s")

            assert r1["teaching_status"] == "enriched", f"sample teaching not enriched: {r1['teaching_status']}"
            assert r2["session"]["verification"]["status"] == "verified", f"GitHub Layer 3 not verified: {r2['session']['verification']}"
            assert r2["history_trust"] == "verified", f"history_trust not verified: {r2['history_trust']}"
            assert r2["teaching_status"] == "enriched", f"PocketFlow teaching not enriched: {r2['teaching_status']}"
            assert r3["session"]["cached_from_server"] is True, "second PocketFlow request did not hit cache"
            print("\nLIVE VERIFICATION: PASS")
            return 0
        finally:
            httpd.shutdown()
            httpd.server_close()
            service.close()


if __name__ == "__main__":
    raise SystemExit(main())
