"""Unit and integration tests for local headless CLI LLM providers (Antigravity, Codex, OpenCode)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from hollowgit.core.manifest import build_manifest, build_teaching_excerpts
from hollowgit.core.sample import build_sample_repo
from hollowgit.server.app import AicoreService, ServerConfig, create_http_server
from hollowgit.server.cli_llm import (
    CLI_BATCH_SIZE,
    CLI_MAX_WORKERS,
    CliProviderError,
    call_cli_chat,
    is_cli_provider,
    is_loopback_host,
    parse_antigravity_output,
    parse_codex_output,
    parse_opencode_output,
    resolve_cli_binary,
)
from hollowgit.server.llm_teaching import (
    OpenAICompatibleEnricher,
    _is_fatal_llm_error,
    resolve_llm_config,
    resolve_llm_config_from_env,
)


class _FakePopen:
    """In-memory subprocess.Popen double that records invocation details and returns scripted output."""

    def __init__(self, handler):
        self._handler = handler
        self.returncode = 0
        self._polled = False
        self.terminated = False
        self.killed = False

    def __call__(self, argv, *, stdin=None, stdout=None, stderr=None, cwd=None, env=None):
        self._argv = list(argv)
        self._cwd = cwd
        self._env = dict(env or {})
        return self

    def communicate(self, input=None, timeout=None):  # noqa: A002
        res = self._handler(self._argv, self._cwd, self._env, input or b"", timeout)
        if isinstance(res, BaseException):
            raise res
        rc, out_b, err_b = res
        self.returncode = rc
        self._polled = True
        return out_b, err_b

    def poll(self):
        return self.returncode if self._polled else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self._polled = True

    def wait(self, timeout=None):
        if not self._polled:
            raise subprocess.TimeoutExpired(self._argv, timeout or 1)
        return self.returncode


class CliLlmTests(unittest.TestCase):
    def test_config_resolution_and_defaults_for_cli_providers(self):
        self.assertTrue(is_cli_provider("antigravity"))
        self.assertTrue(is_cli_provider("agy"))
        self.assertTrue(is_cli_provider("codex"))
        self.assertTrue(is_cli_provider("opencode"))
        self.assertFalse(is_cli_provider("openrouter"))
        self.assertFalse(is_cli_provider("custom"))

        # Alias "agy" resolves cleanly to "antigravity" with CLI transport defaults.
        cfg = resolve_llm_config(provider="agy")
        self.assertEqual(cfg.provider, "antigravity")
        self.assertEqual(cfg.transport, "cli")
        self.assertTrue(cfg.configured)
        self.assertEqual(cfg.endpoint_url, "")
        self.assertEqual(cfg.api_key, "")
        self.assertEqual(cfg.model, "")
        self.assertFalse(cfg.requires_api_key)
        self.assertEqual(cfg.batch_size, CLI_BATCH_SIZE)
        self.assertEqual(cfg.batch_size, 8)
        self.assertEqual(cfg.reasoning_effort, "medium")
        self.assertEqual(cfg.max_workers, CLI_MAX_WORKERS)
        self.assertIsNone(cfg.timeout_s)

        # Env resolution supports cli_path, timeout, max_workers, and model.
        env_cfg = resolve_llm_config_from_env({
            "HOLLOWGIT_LLM_PROVIDER": "opencode",
            "HOLLOWGIT_LLM_MODEL": "openai/gpt-4o",
            "HOLLOWGIT_LLM_CLI_PATH": "/custom/bin/opencode",
            "HOLLOWGIT_LLM_TIMEOUT_S": "95",
            "HOLLOWGIT_LLM_MAX_WORKERS": "2",
        })
        self.assertEqual(env_cfg.provider, "opencode")
        self.assertEqual(env_cfg.transport, "cli")
        self.assertEqual(env_cfg.model, "openai/gpt-4o")
        self.assertEqual(env_cfg.cli_path, "/custom/bin/opencode")
        self.assertEqual(env_cfg.timeout_s, 95.0)
        self.assertEqual(env_cfg.max_workers, 2)
        self.assertEqual(resolve_llm_config_from_env({
            "HOLLOWGIT_LLM_PROVIDER": "codex", "HOLLOWGIT_CODEX_REASONING_EFFORT": "low",
        }).reasoning_effort, "low")
        self.assertEqual(resolve_llm_config_from_env({
            "HOLLOWGIT_LLM_PROVIDER": "codex", "HOLLOWGIT_CODEX_REASONING_EFFORT": "low",
            "HOLLOWGIT_LLM_REASONING_EFFORT": "high",
        }).reasoning_effort, "high")

        # "auto" must never implicitly enable a local CLI provider.
        auto_cfg = resolve_llm_config_from_env({})
        self.assertFalse(auto_cfg.configured)
        self.assertEqual(auto_cfg.provider, "off")

    def test_loopback_policy_guard_on_http_server(self):
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("localhost"))
        self.assertTrue(is_loopback_host("::1"))
        self.assertTrue(is_loopback_host("[::1]"))
        self.assertFalse(is_loopback_host("0.0.0.0"))
        self.assertFalse(is_loopback_host("192.168.1.50"))
        self.assertFalse(is_loopback_host("example.com"))

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.sqlite3")
            # Non-loopback host + CLI provider must be rejected to protect user ToS compliance.
            with self.assertRaises(ValueError) as ctx:
                create_http_server(ServerConfig(
                    host="0.0.0.0",
                    port=0,
                    cache_path=cache_path,
                    llm_provider="codex",
                ))
            self.assertIn("Terms of Service", str(ctx.exception))

            # Loopback host + CLI provider is allowed, and model does NOT inherit openrouter_model!
            httpd, svc = create_http_server(ServerConfig(
                host="127.0.0.1",
                port=0,
                cache_path=cache_path,
                llm_provider="codex",
            ))
            try:
                self.assertEqual(svc.enricher.provider, "codex")
                self.assertEqual(svc.enricher.transport, "cli")
                self.assertEqual(svc.enricher.model, "")
                health = svc.health()
                self.assertTrue(health["llm_enabled"])
                self.assertEqual(health["llm_provider"], "codex")
                self.assertEqual(health["llm_transport"], "cli")
            finally:
                httpd.server_close()
                svc.close()

    def test_output_parsers_for_all_three_clis(self):
        # 1. Antigravity JSON envelope
        agy_stdout = json.dumps({
            "conversation_id": "conv-123",
            "status": "SUCCESS",
            "response": '{"tasks": [{"id": "t_1", "goal": "Build parser"}]}',
            "usage": {"input_tokens": 1200, "output_tokens": 340},
        })
        text, it, ot = parse_antigravity_output(agy_stdout)
        self.assertIn('"t_1"', text)
        self.assertEqual((it, ot), (1200, 340))

        # Antigravity error envelope raises classified fatal error on auth/quota
        with self.assertRaises(CliProviderError) as agy_err:
            parse_antigravity_output(json.dumps({
                "status": "ERROR",
                "error": "Unauthenticated: please sign in to Antigravity",
            }))
        self.assertTrue(agy_err.exception.fatal)
        self.assertEqual(agy_err.exception.code, "E_CLI_AUTH")

        # 2. Codex JSONL + -o file
        codex_stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": '{"phases": []}'}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 900, "output_tokens": 150}}),
        ])
        text, it, ot = parse_codex_output(codex_stdout, last_message_text='{"phases": [{"id": "p0", "name": "Core"}]}')
        self.assertIn('"Core"', text)
        self.assertEqual((it, ot), (900, 150))

        # Codex fallback to agent_message when -o file is empty
        text_fb, _, _ = parse_codex_output(codex_stdout, last_message_text="")
        self.assertEqual(text_fb, '{"phases": []}')

        # 3. OpenCode JSONL stream
        oc_stdout = "\n".join([
            json.dumps({"type": "step_start", "sessionID": "ses_1", "part": {"type": "step-start"}}),
            json.dumps({"type": "text", "sessionID": "ses_1", "part": {"type": "text", "text": '{"readme_context": '}}),
            json.dumps({"type": "text", "sessionID": "ses_1", "part": {"type": "text", "text": '{"summary": "Hello"}}'}}),
            json.dumps({
                "type": "step_finish",
                "sessionID": "ses_1",
                "part": {"type": "step-finish", "reason": "stop", "tokens": {"input": 500, "output": 80}},
            }),
        ])
        text, it, ot = parse_opencode_output(oc_stdout)
        self.assertEqual(text, '{"readme_context": {"summary": "Hello"}}')
        self.assertEqual((it, ot), (500, 80))

    def test_call_cli_chat_isolation_stdin_and_flags_for_all_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = os.path.join(tmp, "fake-cli")
            with open(fake_bin, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")

            self.assertEqual(resolve_cli_binary("codex", cli_path=fake_bin), os.path.abspath(fake_bin))

            # A. Antigravity invocation check
            captured = {}

            def agy_handler(argv, cwd, env, stdin_bytes, timeout):
                captured.update(argv=argv, cwd=cwd, env=env, stdin=stdin_bytes.decode("utf-8"), timeout=timeout)
                # Verify cwd is an isolated empty temp dir
                self.assertEqual(os.listdir(cwd), [])
                payload = json.dumps({
                    "status": "SUCCESS",
                    "response": '{"ok": true}',
                    "usage": {"input_tokens": 111, "output_tokens": 22},
                })
                return 0, payload.encode("utf-8"), b""

            with mock.patch("hollowgit.server.cli_llm.subprocess.Popen", _FakePopen(agy_handler)):
                content, it, ot = call_cli_chat(
                    "antigravity",
                    "SYS_PROMPT",
                    '{"hello": "world"}',
                    model="gemini-2.5-flash",
                    cli_path=fake_bin,
                    timeout_s=45.0,
                    environ={"PATH": os.environ.get("PATH", ""), "HOLLOWGIT_LLM_API_KEY": "secret-should-strip"},
                )
            self.assertEqual(content, '{"ok": true}')
            self.assertEqual((it, ot), (111, 22))
            self.assertIn("-p", captured["argv"])
            self.assertIn("--output-format", captured["argv"])
            self.assertIn("json", captured["argv"])
            self.assertIn("--mode=plan", captured["argv"])
            self.assertIn("--disable-slash-commands", captured["argv"])
            self.assertIn("--sandbox", captured["argv"])
            self.assertIn("--model", captured["argv"])
            self.assertIn("gemini-2.5-flash", captured["argv"])
            self.assertEqual(captured["argv"][captured["argv"].index("--effort") + 1], "medium")
            self.assertNotIn("SYS_PROMPT", " ".join(captured["argv"]))
            self.assertIn("SYS_PROMPT", captured["stdin"])
            self.assertEqual(captured["timeout"], 45.0)
            self.assertIn('{"hello": "world"}', captured["stdin"])
            self.assertNotIn("HOLLOWGIT_LLM_API_KEY", captured["env"])

            # B. Codex invocation check (writes -o file inside isolated cwd)
            codex_cap = {}

            def codex_handler(argv, cwd, env, stdin_bytes, timeout):
                codex_cap.update(argv=argv, cwd=cwd, env=env, stdin=stdin_bytes.decode("utf-8"))
                self.assertEqual(os.listdir(cwd), [])
                o_idx = argv.index("-o")
                out_path = argv[o_idx + 1]
                with open(out_path, "w", encoding="utf-8") as fh:
                    fh.write('{"tasks": []}')
                ev = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 222, "output_tokens": 33}})
                return 0, (ev + "\n").encode("utf-8"), b""

            with mock.patch("hollowgit.server.cli_llm.subprocess.Popen", _FakePopen(codex_handler)):
                content, it, ot = call_cli_chat(
                    "codex",
                    "SYS_CODEX",
                    '{"tasks": [1]}',
                    model="gpt-5.3-codex",
                    cli_path=fake_bin,
                    reasoning_effort="high",
                )
            self.assertEqual(content, '{"tasks": []}')
            self.assertEqual((it, ot), (222, 33))
            self.assertEqual(codex_cap["argv"][1], "exec")
            self.assertIn("--ephemeral", codex_cap["argv"])
            self.assertIn("--skip-git-repo-check", codex_cap["argv"])
            self.assertIn("--sandbox", codex_cap["argv"])
            self.assertIn("read-only", codex_cap["argv"])
            self.assertIn("--json", codex_cap["argv"])
            self.assertEqual(codex_cap["argv"][-1], "-")
            self.assertIn('model_reasoning_effort="high"', codex_cap["argv"])
            self.assertIn("SYS_CODEX", codex_cap["stdin"])

            # C. OpenCode invocation check (denies ALL tools via OPENCODE_PERMISSION)
            oc_cap = {}

            def oc_handler(argv, cwd, env, stdin_bytes, timeout):
                oc_cap.update(argv=argv, cwd=cwd, env=env, stdin=stdin_bytes.decode("utf-8"), timeout=timeout)
                self.assertEqual(os.listdir(cwd), [])
                lines = [
                    json.dumps({"type": "text", "part": {"type": "text", "text": '{"phases": []}'}}),
                    json.dumps({"type": "step_finish", "part": {"type": "step-finish", "tokens": {"input": 333, "output": 44}}}),
                ]
                return 0, ("\n".join(lines) + "\n").encode("utf-8"), b""

            with mock.patch("hollowgit.server.cli_llm.subprocess.Popen", _FakePopen(oc_handler)):
                content, it, ot = call_cli_chat(
                    "opencode",
                    "SYS_OC",
                    '{"phases": []}',
                    model="openai/gpt-4o",
                    cli_path=fake_bin,
                    environ={"PATH": os.environ.get("PATH", ""), "HOLLOWGIT_OPENCODE_SERVER_URL": "http://127.0.0.1:4096"},
                )
            self.assertEqual(content, '{"phases": []}')
            self.assertEqual((it, ot), (333, 44))
            self.assertEqual(oc_cap["argv"][1], "run")
            self.assertIn("--format", oc_cap["argv"])
            self.assertIn("json", oc_cap["argv"])
            self.assertIn("--archived", oc_cap["argv"])
            self.assertIn("--server", oc_cap["argv"])
            self.assertIn("http://127.0.0.1:4096", oc_cap["argv"])
            self.assertIn("openai/gpt-4o#medium", oc_cap["argv"])
            self.assertIsNone(oc_cap["timeout"])
            self.assertEqual(oc_cap["env"]["OPENCODE_PERMISSION"], '{"*":"deny"}')
            self.assertEqual(oc_cap["env"]["OPENCODE_DISABLE_DEFAULT_PLUGINS"], "true")

    def test_opencode_unknown_variant_uses_configured_model(self):
        with mock.patch("hollowgit.server.cli_llm.resolve_cli_binary", return_value="fake-opencode"), mock.patch(
            "hollowgit.server.cli_llm._run_cli_subprocess",
            side_effect=[
                (1, "", "Unknown variant: medium"),
                (0, '{"type":"text","part":{"type":"text","text":"{}"}}', ""),
            ],
        ) as run:
            self.assertEqual(call_cli_chat("opencode", "SYS", "USER", model="demo/reasoning#balanced")[0], "{}")
        self.assertIn("demo/reasoning#medium", run.call_args_list[0].args[0])
        self.assertIn("demo/reasoning#balanced", run.call_args_list[1].args[0])

    def test_cli_failfast_on_auth_quota_and_missing_binary(self):
        # Missing binary -> fatal error, never retries.
        missing_err = CliProviderError("codex", "codex not found", code="E_CLI_NOT_FOUND", fatal=True)
        self.assertTrue(_is_fatal_llm_error(missing_err))

        # Sequential enrich_task_batch stops immediately on subbatch 1 fatal auth error (only 1 call total).
        calls = 0

        def fail_auth(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise CliProviderError("codex", "codex CLI authentication required: not logged in", code="E_CLI_AUTH", fatal=True)

        cfg = resolve_llm_config(provider="codex", batch_size=2, max_workers=1)
        enricher = OpenAICompatibleEnricher.from_config(cfg)
        tasks = [
            {
                "id": f"t_{i}",
                "title": f"Task {i}",
                "target": {"files": [{"path": f"f{i}.py", "source_ref": {"start_line": 1, "end_line": 3}, "symbols": []}]},
                "depends_on": [],
                "teaching": {},
                "confidence": {},
            }
            for i in range(4)
        ]
        with mock.patch("hollowgit.server.llm_teaching.call_cli_chat", side_effect=fail_auth):
            updates, stats = enricher.enrich_task_batch(tasks, language="en")
        self.assertEqual(updates, {})
        self.assertEqual(calls, 1)
        self.assertEqual(stats.status, "degraded")
        self.assertTrue(any("authentication required" in w for w in (stats.warnings or [])))

    def test_cli_timeout_terminates_child_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = os.path.join(tmp, "fake-agy")
            with open(fake_bin, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")

            fake_proc = _FakePopen(lambda argv, cwd, env, inp, timeout: subprocess.TimeoutExpired(argv, timeout))
            with mock.patch("hollowgit.server.cli_llm.subprocess.Popen", fake_proc):
                with self.assertRaises(TimeoutError):
                    call_cli_chat("antigravity", "SYS", "USER", cli_path=fake_bin, timeout_s=1.0)
            self.assertTrue(fake_proc.terminated)
            self.assertTrue(fake_proc.killed)

    def test_end_to_end_aicore_service_with_cli_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = build_sample_repo(tmp, variant="good")
            extraction = build_manifest(repo_dir, {"host": "github.com", "owner": "demo", "name": "good"})
            manifest = extraction.manifest
            excerpts = build_teaching_excerpts(extraction)

            def scripted_cli(provider, system_prompt, user_payload, **kwargs):
                req = json.loads(user_payload)
                if "readme_content" in req:
                    return json.dumps({
                        "readme_context": {
                            "summary": "CLI-enriched sample repository.",
                            "architecture_notes": ["Clean modular layout"],
                            "prerequisites": ["Python 3.11+"],
                            "python_version": None,
                            "setup_commands": [],
                            "run_commands": [],
                            "test_commands": ["pytest"],
                        }
                    }), 200, 80
                if "phases" in req:
                    return json.dumps({
                        "phases": [
                            {"id": p["id"], "name": f"CLI {p['default_name']}", "summary": "Phase via CLI"}
                            for p in req["phases"]
                        ]
                    }), 180, 60
                return json.dumps({
                    "tasks": [
                        {
                            "id": t["id"],
                            "title": f"Build {t['path']}",
                            "goal": f"Implement {t['path']} via CLI teaching.",
                            "why_here": "Core building block.",
                            "walkthrough": [
                                {
                                    "path": t["path"],
                                    "start_line": t["start_line"],
                                    "end_line": t["end_line"],
                                    "title": "Main logic",
                                    "text": "Walk through the slice step by step.",
                                }
                            ],
                            "senior_tradeoffs": ["Keep functions small and testable."],
                        }
                        for t in req.get("tasks", [])
                    ]
                }), 400, 200

            svc = AicoreService(ServerConfig(
                cache_path=os.path.join(tmp, "cache.sqlite3"),
                llm_provider="antigravity",
                llm_model="gemini-2.5-flash",
            ))
            try:
                with mock.patch("hollowgit.server.llm_teaching.call_cli_chat", side_effect=scripted_cli):
                    status, result = svc.create_plan({
                        "manifest": manifest,
                        "excerpts": excerpts,
                        "options": {"language_llm": "vi"},
                    })
                self.assertEqual(status, 200)
                plan = result["plan"]
                self.assertEqual(plan["teaching_status"], "enriched")
                self.assertEqual(result["llm_stats"]["provider"], "antigravity")
                self.assertEqual(result["llm_stats"]["model"], "gemini-2.5-flash")
                self.assertGreater(result["llm_stats"]["calls"], 0)
                self.assertGreater(result["llm_stats"]["input_tokens"], 0)
                self.assertTrue(any(t.get("teaching_enriched") for t in plan["tasks"]))
            finally:
                svc.close()

    def test_cancel_during_teaching_cleans_up_fresh_clone_tmp_and_cli_process(self):
        from hollowgit.client.session import init_session

        with tempfile.TemporaryDirectory() as tmp:
            storage = os.path.join(tmp, "storage")
            ws = os.path.join(tmp, "practice-pong")
            fake_bin = os.path.join(tmp, "fake-codex")
            with open(fake_bin, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")

            recorded_tmp_dirs: list[str] = []

            def cancelled_cli(argv, cwd, env, inp, timeout):
                recorded_tmp_dirs.append(cwd)
                self.assertTrue(os.path.isdir(cwd))
                raise SystemExit(130)

            fake_proc = _FakePopen(cancelled_cli)
            cfg = resolve_llm_config(provider="codex", cli_path=fake_bin)
            real_popen = subprocess.Popen
            fake_bin_abs = os.path.abspath(fake_bin)

            def selective_popen(argv, *args, **kwargs):
                if isinstance(argv, (list, tuple)) and argv and os.path.abspath(str(argv[0])) == fake_bin_abs:
                    return fake_proc(argv, **kwargs)
                return real_popen(argv, *args, **kwargs)

            with mock.patch("subprocess.Popen", side_effect=selective_popen):
                with self.assertRaises(SystemExit) as ctx:
                    init_session(
                        "sample:good",
                        ws,
                        "local",
                        storage_dir=storage,
                        llm_config=cfg,
                    )
            self.assertEqual(ctx.exception.code, 130)
            # Child CLI process was terminated and its /tmp dir was removed.
            self.assertTrue(fake_proc.terminated)
            self.assertEqual(len(recorded_tmp_dirs), 1)
            self.assertFalse(os.path.exists(recorded_tmp_dirs[0]))
            # Freshly cloned repo and staging dirs under storage/clones were removed.
            clones_dir = os.path.join(storage, "clones")
            if os.path.exists(clones_dir):
                self.assertEqual(os.listdir(clones_dir), [])
            # Incomplete workspace directory was not left behind.
            self.assertFalse(os.path.exists(ws))

    def test_delete_cached_plan_bridge_and_cache(self):
        from hollowgit.client.bridge import main as bridge_main
        from hollowgit.server.cache import PlanCache

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "local-cache.sqlite3")
            cache = PlanCache(cache_path)
            try:
                plan = {
                    "plan_id": "plan-pong-123",
                    "repo": {"head_sha": "abc1234"},
                    "manifest_hash": "mh1",
                    "planner_version": "0.1.0",
                }
                cache.put(plan, "github.com/demo/pong", teaching_mode="llm:vi")
                cache.put(plan, "github.com/demo/pong", teaching_mode="deterministic")
                self.assertEqual(cache.count(), 2)
            finally:
                cache.close()

            rc = bridge_main(["delete-cached-plan", "--plan-id", "plan-pong-123", "--storage-dir", tmp])
            self.assertEqual(rc, 0)

            cache2 = PlanCache(cache_path)
            try:
                self.assertEqual(cache2.count(), 0)
            finally:
                cache2.close()


if __name__ == "__main__":
    unittest.main()
