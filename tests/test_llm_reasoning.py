"""Mocked provider requests and task batching for AI teaching."""

import io
import json
import unittest
import urllib.error
from unittest import mock

from hollowgit.server.app import AicoreService, ServerConfig
from hollowgit.server.llm_teaching import OpenAICompatibleEnricher, resolve_llm_config


class LlmReasoningTests(unittest.TestCase):
    def test_http_effort_fields(self):
        cases = [
            ("openai", "gpt-6.2-sol", "", "auto", "medium", {"reasoning_effort": "medium"}),
            ("openai", "gpt-4o-mini", "", "auto", "medium", {}),
            ("gemini", "gemini-3-flash", "", "auto", "high", {"reasoning_effort": "high"}),
            ("openrouter", "google/gemini-2.5-flash", "", "auto", "medium", {"reasoning": {"effort": "medium"}}),
            ("ollama", "gpt-oss:20b", "", "auto", "medium", {"reasoning_effort": "medium"}),
            ("ollama", "deepseek-r1", "", "auto", "off", {"reasoning_effort": "none"}),
            ("vscode-lm", "model", "http://127.0.0.1:65123/v1", "auto", "medium", {"reasoning_effort": "medium"}),
            ("custom", "model", "https://example.test/v1", "chat-completions", "medium", {"reasoning_effort": "medium"}),
            ("custom", "model", "https://example.test/v1", "auto", "medium", {}),
            ("custom", "gpt-6.2-sol", "https://api.openai.com/v1", "auto", "medium", {"reasoning_effort": "medium"}),
            ("openai", "gpt-6.2-sol", "", "auto", "default", {}),
        ]
        for provider, model, base, fmt, effort, expected_fields in cases:
            with self.subTest(provider=provider, model=model, effort=effort, fmt=fmt):
                config = resolve_llm_config(
                    provider=provider, model=model, base_url=base, api_key="test",
                    reasoning_effort=effort, custom_reasoning_format=fmt,
                )
                with mock.patch("hollowgit.server.llm_teaching.local_reasoning_options", return_value=(effort,)), mock.patch(
                    "hollowgit.server.llm_teaching.OpenAICompatibleEnricher._post_chat",
                    return_value={"choices": [{"message": {"content": "{}"}}]},
                ) as post:
                    self.assertEqual(OpenAICompatibleEnricher.from_config(config)._call_chat("system", "user")[0], "{}")
                payload = post.call_args.args[1]
                self.assertIsNone(post.call_args.args[3])
                self.assertEqual({k: payload[k] for k in ("reasoning", "reasoning_effort") if k in payload}, expected_fields)
                if model == "gpt-6.2-sol":
                    self.assertNotIn("temperature", payload)

    def test_lm_studio_native_request_does_not_store_chat(self):
        config = resolve_llm_config(provider="lmstudio", model="demo/model", reasoning_effort="high")
        enricher = OpenAICompatibleEnricher.from_config(config)
        with mock.patch("hollowgit.server.llm_reasoning._local_metadata", return_value={
            "models": [{"key": "demo/model", "reasoning": {"allowed_options": ["high"]}}],
        }) as metadata, mock.patch.object(enricher, "_post_chat", return_value={
            "output": [{"type": "reasoning", "content": "hidden"}, {"type": "message", "content": "{}"}],
            "stats": {"input_tokens": 12, "total_output_tokens": 23},
        }) as post:
            self.assertEqual(enricher._call_chat("system", "user"), ("{}", 12, 23))
        self.assertTrue(metadata.call_args.args[0].endswith("/api/v1/models"))
        url, payload, _, _ = post.call_args.args
        self.assertTrue(url.endswith("/api/v1/chat"))
        self.assertEqual(payload, {
            "model": "demo/model", "system_prompt": "system", "input": "user", "store": False, "reasoning": "high",
        })

    def test_only_explicit_effort_error_retries_with_provider_default(self):
        config = resolve_llm_config(provider="gemini", model="gemini-3-flash", api_key="test")
        enricher = OpenAICompatibleEnricher.from_config(config)
        for code, retries in ((400, True), (401, False), (429, False)):
            error = urllib.error.HTTPError(config.endpoint_url, code, "test", None, io.BytesIO(
                b'{"error":{"message":"Reasoning effort medium is not supported"}}',
            ))
            with self.subTest(code=code), mock.patch.object(enricher, "_post_chat", side_effect=[
                error, {"choices": [{"message": {"content": "{}"}}]},
            ]) as post:
                if retries:
                    self.assertEqual(enricher._call_chat("system", "user")[0], "{}")
                    self.assertNotIn("reasoning_effort", post.call_args.args[1])
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        enricher._call_chat("system", "user")
                self.assertEqual(post.call_count, 2 if retries else 1)

    def test_window_and_single_request_are_both_eight_tasks(self):
        tasks = [{
            "id": f"t_{i}",
            "target": {"files": [{"path": f"f{i}.py", "source_ref": {"start_line": 1, "end_line": 3}}]},
        } for i in range(10)]

        for provider in ("codex", "openrouter"):
            config = resolve_llm_config(provider=provider, api_key="test", batch_size=20, max_workers=1)
            enricher = OpenAICompatibleEnricher.from_config(config)

            def reply(_system, user_payload):
                items = json.loads(user_payload)["tasks"]
                return json.dumps({"tasks": [
                    {"id": item["id"], "goal": "Build a function.", "walkthrough": [
                        {"start_line": 1, "end_line": 3, "text": "Implement its behavior."},
                    ]}
                    for item in items
                ]}), 10, 10

            with self.subTest(provider=provider), mock.patch.object(enricher, "_call_chat", side_effect=reply) as chat:
                updates, stats = enricher.enrich_task_batch(tasks)
                self.assertEqual([len(json.loads(call.args[1])["tasks"]) for call in chat.call_args_list], [8])
                self.assertIsNone(config.timeout_s)
                self.assertEqual(len(updates), 8)
                self.assertEqual(stats.calls, 1)
                explicit = resolve_llm_config(provider=provider, api_key="test", timeout_s=42)
                self.assertEqual(explicit.timeout_s, 42)

    def test_cache_identity_includes_effort_but_not_ephemeral_vscode_port(self):
        def mode(port, effort):
            config = resolve_llm_config(
                provider="vscode-lm", base_url=f"http://127.0.0.1:{port}/v1", api_key="test",
                model="demo/model", reasoning_effort=effort,
            )
            service = AicoreService(ServerConfig(cache_path=":memory:", llm_config=config))
            try:
                return service._llm_cache_mode("vi")
            finally:
                service.cache.close()

        self.assertEqual(mode(65200, "medium"), mode(65201, "medium"))
        self.assertNotEqual(mode(65200, "medium"), mode(65200, "high"))
