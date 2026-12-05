"""End-to-end automated tests for HollowGit (core, server, client, bridge)."""

from __future__ import annotations

import copy
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

from hollowgit.client.session import (
    enrich_next_session_window,
    get_roadmap_state,
    get_task_detail,
    init_session,
    refresh_session_language,
    run_session_milestone,
    save_and_check_file,
    set_session_mode,
)
from hollowgit.client.url_check import resolve_source, validate_github_url
from hollowgit.core import env as venv_mgr
from hollowgit.core import manifest, milestones, parsers, sample, validate
from hollowgit.server.app import ServerConfig, create_http_server
from hollowgit.server.llm_teaching import (
    LLMConfig,
    extract_readme_context_deterministic,
    extract_task_slice_excerpt,
    resolve_llm_config_from_env,
)


def _http_json(url: str, body: dict | None = None, *, use_gzip: bool = False) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    method = "GET"
    if body is not None:
        method = "POST"
        raw = json.dumps(body).encode("utf-8")
        if use_gzip:
            data = gzip.compress(raw)
            headers["Content-Encoding"] = "gzip"
        else:
            data = raw
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class CoreAndValidationTests(unittest.TestCase):
    def test_ast_only_rejects_token_mode(self):
        with self.assertRaises(ValueError):
            parsers.compare_code("python", b"x = 1\n", b"x = 1\n", mode="token")

    def test_python_check_matches_unparseable_reference_as_source(self):
        path = "fragment.py"
        reference = b"if value < 0:\n    # Handle a negative value"
        extended = reference + b"\n    pass\n"
        valid_reference = b"if value < 0:\n    raise ValueError('negative')\n"
        manifest_data = {"files": [{"path": path, "language": "python"}]}

        cases = (
            (reference, reference, False, True, "source matches"),
            (reference, reference.replace(b"\n", b"\r\n") + b"\r\n", False, True, "source matches"),
            (reference, reference.replace(b"0", b"1"), False, False, "first difference at line 1"),
            (reference, reference.replace(b"    #", b" #"), False, False, "first difference at line 2"),
            (reference, extended, False, False, "source differs"),
            (reference, extended, True, True, "source matches"),
            (reference, reference + b" now", True, False, "first difference at line 2"),
            (valid_reference, reference, False, False, "AST differs"),
            (valid_reference, b"if value<0: raise ValueError('negative')\n", False, True, "AST match"),
        )
        with tempfile.TemporaryDirectory() as workspace:
            for original, learner, allow_suffix, expected_ok, expected_detail in cases:
                with self.subTest(learner=learner, allow_suffix=allow_suffix):
                    with open(os.path.join(workspace, path), "wb") as handle:
                        handle.write(learner)
                    task = {
                        "target": {"files": [{"path": path, "source_ref": {"end_byte": len(original)}}]},
                        "pass": {"checks": [{"type": "ast_match", "path": path}]},
                    }
                    check, = validate.run_checks(
                        task, workspace, {path: original}, manifest_data, allow_prefix_suffix=allow_suffix,
                    )
                    self.assertEqual(check["ok"], expected_ok)
                    self.assertIn(expected_detail, check["detail"])

    def test_hostile_manifest_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = sample.build_sample_repo(tmp, "good")
            ext = manifest.build_manifest(repo)
            self.assertEqual(validate.validate_manifest(ext.manifest), [])

            # Tampered hash
            bad_hash = copy.deepcopy(ext.manifest)
            bad_hash["manifest_hash"] = "sha256:" + "0" * 64
            codes = {i.code for i in validate.validate_manifest(bad_hash)}
            self.assertIn("E_HASH", codes)

            # Path traversal
            bad_path = copy.deepcopy(ext.manifest)
            bad_path["files"][0]["path"] = "../etc/passwd"
            bad_path["manifest_hash"] = manifest.manifest_hash(bad_path)
            codes = {i.code for i in validate.validate_manifest(bad_path)}
            self.assertIn("E_PATH", codes)

            # Case collision
            case_dup = copy.deepcopy(ext.manifest)
            dup_entry = copy.deepcopy(case_dup["files"][0])
            dup_entry["path"] = dup_entry["path"].upper()
            case_dup["files"].append(dup_entry)
            case_dup["manifest_hash"] = manifest.manifest_hash(case_dup)
            codes = {i.code for i in validate.validate_manifest(case_dup)}
            self.assertIn("E_PATH", codes)

            # Authorable line cap violation
            big_lines = copy.deepcopy(ext.manifest)
            src_entry = next(f for f in big_lines["files"] if f["class"] == "source")
            src_entry["lines"] = 300001
            big_lines["manifest_hash"] = manifest.manifest_hash(big_lines)
            codes = {i.code for i in validate.validate_manifest(big_lines)}
            self.assertIn("E_CAP_LINES", codes)

    def test_js_package_manager_priority_detection(self):
        pkg = json.dumps({"scripts": {"test": "vitest run"}}).encode("utf-8")
        # 1. Explicit packageManager wins over lockfile
        pkg_explicit = json.dumps({"packageManager": "pnpm@9.0.0", "scripts": {"test": "vitest run"}}).encode("utf-8")
        t1 = manifest._tooling({"package.json": pkg_explicit}, {"package.json", "yarn.lock"})
        self.assertEqual(t1["test_commands"][0]["command"], "pnpm run test")
        # 2. bun.lock wins when packageManager unset
        t2 = manifest._tooling({"package.json": pkg}, {"package.json", "bun.lock"})
        self.assertEqual(t2["test_commands"][0]["command"], "bun run test")
        # 3. Default falls back to npm test
        t3 = manifest._tooling({"package.json": pkg}, {"package.json"})
        self.assertEqual(t3["test_commands"][0]["command"], "npm test")

    def test_python_ast_ignores_docstrings_but_checks_real_strings(self):
        doc_a = (
            b'"""Module doc."""\nclass S:\n    """Implements cursor """\n'
            b'    def f(self):\n        """Run.\n        \n        Args: none\n        """\n'
            b'        return "ok"\n'
        )
        doc_b = b'class S:\n    """Implements cursor"""\n    def f(self):\n        return "ok"\n'
        doc_wrong_str = b'class S:\n    def f(self):\n        return "ok "\n'
        self.assertTrue(parsers.ast_equal("python", doc_a, doc_b))
        self.assertFalse(parsers.ast_equal("python", doc_a, doc_wrong_str))
        # Docstring-only class/function body normalises to Pass
        self.assertTrue(
            parsers.ast_equal("python", b'class E(Exception):\n    """err"""\n', b'class E(Exception):\n    pass\n')
        )
        self.assertFalse(
            parsers.ast_equal("python", b'class E(Exception):\n    """err"""\n', b'class E(Exception):\n    x = 1\n')
        )

        # Multi-line string literals tolerate cosmetic leading/trailing spaces & tabs (e.g. ASCII art / prompts)
        # while still catching real content mismatches and reporting exact AST-level diff line numbers!
        target_art = (
            b'import random\n'
            b'# original comment\n'
            b'one = """\n'
            b'\t("==========")\n'
            b'\t("|   0    |")\n'
            b'\t("==========")\n'
            b'        \n'
            b'      """\n'
            b'four = """\n'
            b'        ("| 0    0 |")\n'
            b'        ("|        |")\n'
            b'        ("| 0    0 |")\n'
            b'        """\n'
        )
        learner_art_clean = (
            b'import random\n'
            b'# my own comment\n'
            b'one = """\n'
            b'        ("==========")\n'
            b'        ("|   0    |")\n'
            b'        ("==========")\n'
            b'\n'
            b'        """\n'
            b'four = """\n'
            b'    ("| 0    0 |")\n'
            b'    ("|        |")\n'
            b'    ("| 0    0 |")\n'
            b'    """\n'
        )
        self.assertTrue(parsers.ast_equal("python", learner_art_clean, target_art))

        # Real content bug inside `four` (extra 0 on line 11) fails and points directly to `four` (line 11),
        # NEVER misleadingly blaming the harmless comment on line 2 or whitespace on line 4!
        learner_art_buggy = learner_art_clean.replace(b'    ("|        |")', b'    ("|   0    |")')
        self.assertFalse(parsers.ast_equal("python", learner_art_buggy, target_art))
        diff_msg = parsers.python_ast_diff_detail(learner_art_buggy, target_art)
        self.assertIn("assignment 'four'", diff_msg)
        self.assertIn("line 11", diff_msg)

        # Incomplete file reports the missing statement cleanly
        missing_msg = parsers.python_ast_diff_detail(b"import random\n", target_art)
        self.assertIn("missing assignment 'one'", missing_msg)

        # SyntaxError reports exact syntax error line
        syn_msg = parsers.python_ast_diff_detail(b"def broken(:\n    pass\n", target_art)
        self.assertIn("syntax error at line 1", syn_msg)

        # Standalone block-comment strings & Ellipsis stubs match cleanly; nested diff ignores skipped comments
        nested_target = (
            b'def compute(n):\n'
            b'    """Docstring."""\n'
            b'    # step 1\n'
            b'    total = 0\n'
            b'    for i in range(n):\n'
            b'        # step 2\n'
            b'        total += i\n'
            b'    return total\n'
        )
        nested_learner_ok = (
            b'def compute(n):\n'
            b'    """Different note"""\n'
            b'    total = 0\n'
            b'    """Extra block comment"""\n'
            b'    for i in range(n):\n'
            b'        total += i\n'
            b'    return total\n'
        )
        self.assertTrue(parsers.ast_equal("python", nested_learner_ok, nested_target))
        self.assertTrue(parsers.ast_equal("python", b"class Stub:\n    ...\n", b"class Stub:\n    pass\n"))

        nested_learner_bug = (
            b'def compute(n):\n'
            b'    total = 0\n'
            b'    for i in range(n):\n'
            b'        total += i\n'
            b'    return total + 1\n'
        )
        nested_diff = parsers.python_ast_diff_detail(nested_learner_bug, nested_target)
        self.assertIn("function 'compute'", nested_diff)
        self.assertIn("return statement at line 5", nested_diff)

        # JS/TS AST: ignores comments, semicolons, quotes, backtick-vs-quote & multi-line template edge whitespace,
        # and reports accurate AST-level diff line numbers!
        js_target = (
            b'// header comment\n'
            b'const banner = `\n'
            b'    hello\n'
            b'    world\n'
            b'`;\n'
            b'function add(a, b) {\n'
            b'  return a + b;\n'
            b'}\n'
        )
        js_learner_ok = (
            b'const banner = `\n'
            b'  hello\n'
            b'  world\n'
            b'`\n'
            b'function add(a, b) {\n'
            b'  return a + b\n'
            b'}\n'
        )
        self.assertTrue(parsers.ast_equal("javascript", js_learner_ok, js_target))
        self.assertTrue(parsers.ast_equal("javascript", b"const x = `hi`\n", b'const x = "hi";\n'))
        self.assertFalse(parsers.ast_equal("javascript", b'const x = "hi "\n', b'const x = "hi";\n'))
        js_learner_bug = js_learner_ok.replace(b"return a + b", b"return a - b")
        self.assertFalse(parsers.ast_equal("javascript", js_learner_bug, js_target))
        js_diff = parsers.ast_diff_detail("javascript", js_learner_bug, js_target)
        self.assertIn("line 6", js_diff)

    def test_milestone_executor_gates_timeout_and_stream_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            m_noisy = {
                "id": "m1",
                "commands": [{"kind": "test", "command": "python -c \"print('A' * 120000)\"", "cwd": ".", "timeout_s": 10}],
            }
            # Refuses server mode, missing consent, missing workspace trust
            self.assertEqual(milestones.run_milestone(m_noisy, tmp, consent=True, workspace_trust=True, location="server").code, "server_refused")
            self.assertEqual(milestones.run_milestone(m_noisy, tmp, consent=False, workspace_trust=True).code, "consent_required")
            self.assertEqual(milestones.run_milestone(m_noisy, tmp, consent=True, workspace_trust=False).code, "workspace_trust_required")

            # Runs with streaming byte cap
            res = milestones.run_milestone(m_noisy, tmp, consent=True, workspace_trust=True)
            self.assertTrue(res.ok)
            self.assertTrue(res.truncated_output)
            self.assertLessEqual(len(res.output_tail), milestones.TAIL_CHARS)

            # Timeout kills hanging process group
            m_hang = {
                "id": "m2",
                "commands": [{"kind": "test", "command": "python -c \"import time; time.sleep(30)\"", "cwd": ".", "timeout_s": 0.6}],
            }
            res_hang = milestones.run_milestone(m_hang, tmp, consent=True, workspace_trust=True)
            self.assertFalse(res_hang.ok)
            self.assertTrue(res_hang.timed_out)
            self.assertEqual(res_hang.code, "timeout")

    def test_url_validator(self):
        spec = validate_github_url("https://github.com/octocat/Hello-World/")
        self.assertEqual(spec.owner, "octocat")
        self.assertEqual(spec.name, "Hello-World")
        self.assertIsNone(spec.ref)
        self.assertIsNone(spec.subpath)

        branch_spec = validate_github_url("https://github.com/octocat/Hello-World/tree/main")
        self.assertEqual(branch_spec.ref, "main")
        self.assertIsNone(branch_spec.subpath)
        self.assertEqual(branch_spec.clone_url, "https://github.com/octocat/Hello-World.git")

        sub_spec = validate_github_url(
            "https://github.com/ndleah/python-mini-project/tree/main/Dice_Rolling_Stimulator"
        )
        self.assertEqual(sub_spec.owner, "ndleah")
        self.assertEqual(sub_spec.name, "python-mini-project")
        self.assertEqual(sub_spec.ref, "main")
        self.assertEqual(sub_spec.subpath, "Dice_Rolling_Stimulator")
        self.assertEqual(sub_spec.clone_url, "https://github.com/ndleah/python-mini-project.git")

        for bad in (
            "http://github.com/a/b",
            "https://user:token@github.com/a/b",
            "https://github.com/a/b.git",
            "https://gitlab.com/a/b",
            "https://github.com/a/b/tree",
            "https://github.com/a/b/blob/main/app.py",
            "https://github.com/a/b/issues",
            "https://github.com/a/b/tree/main/..",
        ):
            with self.assertRaises(ValueError):
                validate_github_url(bad)
        self.assertEqual(resolve_source("sample:good").kind, "sample")

    def test_subfolder_manifest_and_plan_scoping(self):
        from hollowgit.core.plan import build_plan_from_manifest

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "monorepo")
            os.makedirs(os.path.join(repo, "Dice_Rolling_Stimulator"), exist_ok=True)
            os.makedirs(os.path.join(repo, "Other_Project"), exist_ok=True)
            with open(os.path.join(repo, "Dice_Rolling_Stimulator", "dice.py"), "w", encoding="utf-8") as f:
                f.write("import random\n\ndef roll():\n    return random.randint(1, 6)\n")
            with open(os.path.join(repo, "Dice_Rolling_Stimulator", "README.md"), "w", encoding="utf-8") as f:
                f.write("# Dice Rolling Simulator\n")
            with open(os.path.join(repo, "Other_Project", "other.py"), "w", encoding="utf-8") as f:
                f.write("x = 42\n")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "init", "-b", "main", repo], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            subprocess.run(["git", "-C", repo, "add", "."], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            subprocess.run(["git", "-C", repo, "commit", "-m", "init"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

            ext = manifest.build_manifest(repo, subpath="Dice_Rolling_Stimulator")
            self.assertEqual(validate.validate_manifest(ext.manifest), [])
            self.assertEqual(ext.manifest["repo"].get("subpath"), "Dice_Rolling_Stimulator")
            paths = {f["path"] for f in ext.manifest["files"]}
            self.assertEqual(paths, {"dice.py", "README.md"})
            self.assertEqual(ext.authorable, ["dice.py"])

            plan = build_plan_from_manifest(ext.manifest)
            self.assertEqual(plan["repo"].get("subpath"), "Dice_Rolling_Stimulator")
            self.assertEqual(validate.validate_plan(plan, ext.manifest, blobs=ext.blobs), [])
            self.assertEqual([t["target"]["files"][0]["path"] for t in plan["tasks"]], ["dice.py"])

            with self.assertRaises(ValueError):
                manifest.build_manifest(repo, subpath="Does_Not_Exist")

    def test_preflight_and_isolated_repo_venv(self):
        env_report = venv_mgr.detect_environment()
        self.assertTrue(env_report["ready"], f"preflight failed: {env_report}")

        with tempfile.TemporaryDirectory() as tmp:
            info = venv_mgr.ensure_repo_venv(tmp, force_python=True)
            self.assertTrue(info["ready"], f"venv creation failed: {info}")
            self.assertTrue(os.path.isfile(info["python_bin"]))
            # Verify milestone execution actually uses the isolated repo venv interpreter.
            m = {
                "id": "m_venv",
                "commands": [{
                    "kind": "test",
                    "command": "python -c \"import os, sys; print(os.path.realpath(sys.prefix))\"",
                    "cwd": ".",
                    "timeout_s": 15,
                }],
            }
            res = milestones.run_milestone(
                m, tmp, consent=True, workspace_trust=True, venv_dir=info["path"],
            )
            self.assertTrue(res.ok, f"venv milestone failed: {res}")
            self.assertIn(os.path.realpath(info["path"]), res.output_tail)

            # Dependency install refuses without explicit consent & workspace trust.
            self.assertEqual(venv_mgr.install_repo_deps(tmp, consent=False, workspace_trust=True)["code"], "consent_required")
            self.assertEqual(venv_mgr.install_repo_deps(tmp, consent=True, workspace_trust=False)["code"], "workspace_trust_required")

            # Workspace-local .vscode/settings.json configures isolated Python & disables Copilot locally
            # while preserving any pre-existing workspace settings.
            os.makedirs(os.path.join(tmp, ".vscode"), exist_ok=True)
            settings_file = os.path.join(tmp, ".vscode", "settings.json")
            with open(settings_file, "w", encoding="utf-8") as handle:
                json.dump({"editor.tabSize": 4}, handle)
            written = venv_mgr.ensure_workspace_vscode_settings(tmp, info)
            self.assertEqual(written, settings_file)
            with open(settings_file, "r", encoding="utf-8") as handle:
                cfg = json.load(handle)
            self.assertEqual(cfg["editor.tabSize"], 4)
            self.assertIn(".hollowgit/venv/", cfg["python.defaultInterpreterPath"])
            self.assertTrue(cfg["python.terminal.activateEnvironment"])
            self.assertIn(".hollowgit/venv", cfg["python-envs.workspaceSearchPaths"])
            self.assertEqual(cfg["github.copilot.enable"], {"*": False})
            self.assertFalse(cfg["github.copilot.editor.enableAutoCompletions"])

    def test_python_version_detection_and_readme_fallback(self):
        # Spec sanitiser & PEP 440 evaluator
        self.assertEqual(venv_mgr.sanitize_python_spec("^3.10"), ">=3.10,<4.0")
        self.assertEqual(venv_mgr.sanitize_python_spec("python-3.10.14"), "3.10.14")
        self.assertEqual(venv_mgr.sanitize_python_spec("3.10+"), ">=3.10")
        self.assertIsNone(venv_mgr.sanitize_python_spec("3.10; rm -rf /"))

        self.assertTrue(venv_mgr.version_satisfies_spec("3.10.15", "3.10"))
        self.assertTrue(venv_mgr.version_satisfies_spec("3.10.15", ">=3.9,<3.11"))
        self.assertFalse(venv_mgr.version_satisfies_spec("3.12.3", ">=3.9,<3.11"))
        self.assertTrue(venv_mgr.version_satisfies_spec("3.11.4", "~=3.11.0"))
        self.assertFalse(venv_mgr.version_satisfies_spec("3.12.0", "~=3.11.0"))

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Fallback to LLM-extracted README python_version when no config files declare one
            readme_ctx = {
                "source_path": "README.md",
                "extracted_by": "llm",
                "python_version": {"spec": ">=3.10,<3.12", "raw_mention": "Python 3.10 or 3.11"},
            }
            req = venv_mgr.detect_python_requirement(tmp, clone_blobs={}, readme_context=readme_ctx)
            self.assertEqual(req["spec"], ">=3.10,<3.12")
            self.assertEqual(req["source"], "README.md (LLM)")

            # 2. Explicit pyproject.toml overrides README fallback
            blobs = {"pyproject.toml": b'[project]\nname = "demo"\nrequires-python = ">=3.11"\n'}
            req2 = venv_mgr.detect_python_requirement(tmp, clone_blobs=blobs, readme_context=readme_ctx)
            self.assertEqual(req2["spec"], ">=3.11")
            self.assertEqual(req2["source"], "pyproject.toml")

            # 3. Explicit .python-version overrides pyproject.toml
            blobs[".python-version"] = b"3.10.12\n"
            req3 = venv_mgr.detect_python_requirement(tmp, clone_blobs=blobs, readme_context=readme_ctx)
            self.assertEqual(req3["spec"], "3.10.12")
            self.assertEqual(req3["source"], ".python-version")

            # 4. Deterministic README extractor parses natural prose fallback
            det = extract_readme_context_deterministic(
                "README.md",
                "# Demo\n\nA tiny GUI clock app.\n\nRequires Python 3.10 or higher.\n",
            )
            self.assertEqual(det["summary"], "A tiny GUI clock app.")
            self.assertEqual(det["python_version"]["spec"], ">=3.10")

    def test_extract_task_slice_excerpt_uses_exact_slice_lines_and_preserves_class_methods(self):
        # Simulate a 500-line file with imports at top, giant prompt + class in slice 2, CLI in slice 3.
        lines = [f"# header line {i}" for i in range(1, 104)]
        lines.append("CRITIC_PROMPT = '''")
        lines.extend([f"prompt rule {i} " + ("x" * 60) for i in range(40)])
        lines.append("'''")
        lines.append("class MiniAGI:")
        for m_idx in range(10):
            lines.append(f"    def method_{m_idx}(self, x):")
            lines.extend([f"        step_{k} = x + {k}  # detail" for k in range(25)])
        slice2_end = len(lines)
        lines.append("def get_bool_env(name: str) -> bool:")
        lines.append("    return name == 'true'")
        lines.append('if __name__ == "__main__":')
        lines.append("    print('run cli')")
        full_text = "\n".join(lines)

        # The long slice includes its complete source and original line numbers.
        s2 = extract_task_slice_excerpt(full_text, 104, slice2_end)
        self.assertGreater(len(s2), 6_000)
        self.assertIn(f"{slice2_end}: {lines[slice2_end - 1]}", s2)
        self.assertIn("104: CRITIC_PROMPT", s2)
        self.assertIn("class MiniAGI:", s2)
        self.assertIn("def method_0", s2)
        self.assertIn("def method_9", s2)
        self.assertNotIn("# header line 1", s2)

        # Slice 3 excerpt must strictly show lines slice2_end+1..end (get_bool_env + __main__)!
        s3 = extract_task_slice_excerpt(full_text, slice2_end + 1, len(lines))
        self.assertIn("def get_bool_env", s3)
        self.assertIn('if __name__ == "__main__":', s3)
        self.assertNotIn("class MiniAGI:", s3)
        self.assertNotIn("# header line 1", s3)


class ServerMockIntegrationsTests(unittest.TestCase):
    def test_github_layer3_verification_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = sample.build_sample_repo(tmp, "good")
            ext = manifest.build_manifest(repo, repo_meta={
                "host": "github.com", "owner": "acme", "name": "demo", "is_public": True,
            })
            tree_items = [
                {"path": f["path"], "type": "blob", "sha": f["blob_oid"]}
                for f in ext.manifest["files"]
            ]
            seen_if_none_match = []

            class MockGitHub(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_GET(self):
                    inm = self.headers.get("If-None-Match")
                    if inm:
                        seen_if_none_match.append(inm)
                        self.send_response(304)
                        self.end_headers()
                        return
                    payload = json.dumps({"sha": ext.head_sha, "truncated": False, "tree": tree_items}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("ETag", '"etag-v1"')
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            gh = HTTPServer(("127.0.0.1", 0), MockGitHub)
            gh_thread = threading.Thread(target=gh.serve_forever, daemon=True)
            gh_thread.start()
            gh_base = f"http://127.0.0.1:{gh.server_address[1]}"

            cfg = ServerConfig(
                host="127.0.0.1", port=0,
                cache_path=os.path.join(tmp, "cache.sqlite3"),
                verify_github=True, github_api_base=gh_base,
            )
            httpd, service = create_http_server(cfg)
            srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            srv_thread.start()
            srv_url = f"http://127.0.0.1:{httpd.server_address[1]}"

            try:
                status, res = _http_json(srv_url + "/v1/plans", {"manifest": ext.manifest}, use_gzip=True)
                self.assertEqual(status, 200)
                self.assertEqual(res["plan"]["history_trust"], "verified")
                self.assertFalse(res["cached"])

                # Second request hits ETag 304 and SQLite plan cache
                status2, res2 = _http_json(srv_url + "/v1/plans", {"manifest": ext.manifest}, use_gzip=True)
                self.assertEqual(status2, 200)
                self.assertTrue(res2["cached"])
                self.assertEqual(seen_if_none_match, ['"etag-v1"'])

                # Tampered blob_oid rejected with 422 E_GITHUB_MISMATCH
                tampered = copy.deepcopy(ext.manifest)
                tampered["files"][0]["blob_oid"] = "deadbeef" * 5
                tampered["manifest_hash"] = manifest.manifest_hash(tampered)
                status3, res3 = _http_json(srv_url + "/v1/plans", {"manifest": tampered})
                self.assertEqual(status3, 422)
                self.assertEqual(res3["error"], "E_GITHUB_MISMATCH")
            finally:
                httpd.shutdown()
                httpd.server_close()
                service.close()
                gh.shutdown()
                gh.server_close()

    def test_openrouter_llm_enrichment_repair_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = sample.build_sample_repo(tmp, "good")
            ext = manifest.build_manifest(repo)
            excerpts = manifest.build_teaching_excerpts(ext)
            mode = {"behavior": "repair_then_ok", "calls": 0}

            class MockOpenRouter(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    user_msg = json.loads(req_body["messages"][1]["content"])
                    mode["calls"] += 1

                    if mode["behavior"] == "fail":
                        self.send_response(500)
                        self.end_headers()
                        return

                    if mode["behavior"] == "readme_only_empty_tasks":
                        if "readme_content" in user_msg:
                            content = json.dumps({
                                "readme_context": {
                                    "summary": "Only README succeeded.",
                                    "architecture_notes": [],
                                    "prerequisites": [],
                                    "python_version": None,
                                    "setup_commands": [],
                                    "run_commands": [],
                                    "test_commands": [],
                                }
                            })
                        elif "phases" in user_msg:
                            content = json.dumps({"phases": []})
                        else:
                            content = json.dumps({"tasks": []})
                    elif mode["behavior"] == "echoed_input_only_no_prose":
                        if "readme_content" in user_msg:
                            content = json.dumps({"readme_context": {"summary": "Echo test"}})
                        elif "phases" in user_msg:
                            # Echo back input phases without localized name/summary
                            content = json.dumps({"phases": user_msg["phases"]})
                        else:
                            # Echo back input tasks without title/goal/why_here/walkthrough
                            content = json.dumps({"tasks": user_msg.get("tasks", [])})
                    elif mode["behavior"] == "echoed_input_plus_schema_tasks":
                        if "readme_content" in user_msg:
                            content = json.dumps({"schema": {"readme_context": {"summary": "Schema README"}}})
                        elif "phases" in user_msg:
                            # Model echoed input "phases" AND put localized output inside "schema.phases"!
                            content = json.dumps({
                                "phases": user_msg["phases"],
                                "schema": {
                                    "phases": [
                                        {"id": p["id"], "name": f"Giai doan {p['default_name']}", "summary": "Tom tat"}
                                        for p in user_msg["phases"]
                                    ]
                                },
                            })
                        else:
                            # Model echoed input "tasks" AND put Vietnamese teaching inside "schema.tasks" (nested teaching + str lines)!
                            req_tasks = user_msg.get("tasks", [])
                            content = json.dumps({
                                "tasks": req_tasks,
                                "schema": {
                                    "tasks": [
                                        {
                                            "id": t["id"],
                                            "title": f"Xay dung {t['path']}",
                                            "teaching": {
                                                "goal": f"Hieu cach {t['path']} hoat dong.",
                                                "why_here": "Phu thuoc da san sang.",
                                                "walkthrough": [{
                                                    "path": "./" + t["path"],
                                                    "start_line": str(t["start_line"]),
                                                    "end_line": str(t["end_line"] + 5),
                                                    "title": "Khoi tao khoi lenh",
                                                    "text": "Dau tien ta khai bao va phan tich khoi lenh.",
                                                    "line_notes": [
                                                        {
                                                            "line": t["start_line"],
                                                            "symbol": "main_sym",
                                                            "meaning": "Bien/ham chinh dung trong buoc nay.",
                                                        }
                                                    ],
                                                }],
                                                "senior_tradeoffs": ["Giu code gon gang."],
                                            },
                                        }
                                        for t in req_tasks
                                    ]
                                },
                            })
                    elif mode["behavior"] == "truncated_then_targeted_retry":
                        if "readme_content" in user_msg:
                            content = json.dumps({"readme_context": {"summary": "Truncated recovery repo"}})
                        elif "phases" in user_msg:
                            content = json.dumps({
                                "phases": [
                                    {"id": p["id"], "name": f"Phase {p['default_name']}", "summary": "OK"}
                                    for p in user_msg["phases"]
                                ]
                            })
                        else:
                            req_tasks = user_msg.get("tasks", [])
                            mode.setdefault("task_call_ids", []).append([t["id"] for t in req_tasks])
                            # First multi-task call returns TRUNCATED JSON inside an unclosed ```json fence:
                            # task 0 is complete, task 1 is cut off mid-string!
                            if not mode.get("truncated_once") and len(req_tasks) >= 2:
                                mode["truncated_once"] = True
                                first_ok = json.dumps({
                                    "id": req_tasks[0]["id"],
                                    "title": f"Salvaged {req_tasks[0]['path']}",
                                    "goal": f"Salvaged goal for {req_tasks[0]['path']}",
                                    "why_here": "Early module.",
                                    "walkthrough": [{
                                        "path": req_tasks[0]["path"],
                                        "start_line": req_tasks[0]["start_line"],
                                        "end_line": req_tasks[0]["end_line"],
                                        "title": "Salvaged step",
                                        "text": "First, we start with this module.",
                                    }],
                                })
                                content = (
                                    '```json\n{"tasks": ['
                                    + first_ok
                                    + f', {{"id": "{req_tasks[1]["id"]}", "title": "Cut off mid-stream'
                                )
                            else:
                                content = json.dumps({
                                    "tasks": [
                                        {
                                            "id": t["id"],
                                            "title": f"Retried {t['path']}",
                                            "goal": f"Goal for {t['path']}",
                                            "why_here": "Fits order.",
                                            "walkthrough": [{
                                                "path": t["path"],
                                                "start_line": t["start_line"],
                                                "end_line": t["end_line"],
                                                "title": "Step 1",
                                                "text": "Guided explanation.",
                                            }],
                                        }
                                        for t in req_tasks
                                    ]
                                })
                    elif mode["behavior"] == "split_on_multi_task":
                        if "readme_content" in user_msg:
                            content = json.dumps({"readme_context": {"summary": "Split recovery repo"}})
                        elif "phases" in user_msg:
                            content = json.dumps({
                                "phases": [
                                    {"id": p["id"], "name": f"Split {p['default_name']}", "summary": "OK"}
                                    for p in user_msg["phases"]
                                ]
                            })
                        else:
                            req_tasks = user_msg.get("tasks", [])
                            if len(req_tasks) >= 2:
                                # Simulate model always truncating multi-task batches before task 1 completes
                                content = '{"tasks": [{"id": "cut_off'
                            else:
                                t = req_tasks[0]
                                content = json.dumps({
                                    "tasks": [{
                                        "id": t["id"],
                                        "title": f"Single {t['path']}",
                                        "goal": f"Single-task goal for {t['path']}",
                                        "why_here": "Recovered via split.",
                                        "walkthrough": [{
                                            "path": t["path"],
                                            "start_line": t["start_line"],
                                            "end_line": t["end_line"],
                                            "title": "Single step",
                                            "text": "Recovered cleanly.",
                                        }],
                                    }]
                                })
                    elif mode["behavior"] == "loose_schema_and_task_id":
                        if "readme_content" in user_msg:
                            content = "Here is the JSON:\n```json\n" + json.dumps({
                                "readme_context": {"summary": "Wrapped in prose."}
                            }) + "\n```"
                        elif "phases" in user_msg:
                            content = json.dumps({
                                "schema": {
                                    "phases": [
                                        {"phase_id": p["id"], "name": p["default_name"] + " VI", "summary": "OK"}
                                        for p in user_msg["phases"]
                                    ]
                                }
                            })
                        else:
                            req_tasks = user_msg.get("tasks", [])
                            content = "Sure! ```json\n" + json.dumps({
                                "schema": {
                                    "tasks": [
                                        {
                                            "task_id": t["id"],
                                            "title": f"VI {t['path']}",
                                            "goal": f"Muc tieu {t['path']}",
                                            "why_here": "Vi ly do kien truc.",
                                            "walkthrough": [{
                                                "path": t["path"],
                                                "start_line": t["start_line"],
                                                "end_line": t["end_line"],
                                                "text": "Giai thich chi tiet.",
                                            }],
                                        }
                                        for t in req_tasks
                                    ]
                                }
                            }) + "\n```"
                    elif mode["behavior"] == "repair_then_ok" and mode["calls"] == 1:
                        content = "NOT VALID JSON {"
                    elif "readme_content" in user_msg:
                        content = json.dumps({
                            "readme_context": {
                                "summary": "Deterministic sample tool for HollowGit.",
                                "architecture_notes": ["Modular CLI over core + util."],
                                "prerequisites": ["Python 3.10+"],
                                "python_version": {"spec": ">=3.10", "raw_mention": "Python 3.10+"},
                                "setup_commands": [],
                                "run_commands": ["python -m sampletool.cli"],
                                "test_commands": ["python -m unittest"],
                            }
                        })
                    elif "phases" in user_msg:
                        assert "readme_context" in user_msg
                        content = json.dumps({
                            "phases": [
                                {"id": p["id"], "name": p["default_name"] + " (LLM)", "summary": "Custom summary"}
                                for p in user_msg["phases"]
                            ]
                        })
                    else:
                        assert "readme_context" in user_msg
                        req_tasks = user_msg.get("tasks", [])
                        # Simulate partial batch response on first task batch to verify missing-task retry!
                        if not mode.get("dropped_once") and len(req_tasks) > 2:
                            mode["dropped_once"] = True
                            req_tasks = req_tasks[:2]
                        content = json.dumps({
                            "tasks": [
                                {
                                    "id": t["id"],
                                    "title": f"Build {t['path']} <script>alert(1)</script>",
                                    "goal": f"Learn how {t['path']} works.",
                                    "why_here": "Dependencies are now in place.",
                                    "walkthrough": [{
                                        "path": t["path"],
                                        "start_line": t["start_line"],
                                        "end_line": t["end_line"],
                                        "text": "Clean walkthrough note.",
                                    }],
                                    "senior_tradeoffs": ["Keep modules decoupled."],
                                }
                                for t in req_tasks
                            ]
                        })

                    reply = json.dumps({
                        "choices": [{"message": {"content": content}}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 60},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)

            llm_srv = HTTPServer(("127.0.0.1", 0), MockOpenRouter)
            threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
            llm_url = f"http://127.0.0.1:{llm_srv.server_address[1]}/chat/completions"

            cfg = ServerConfig(
                host="127.0.0.1", port=0,
                cache_path=os.path.join(tmp, "cache.sqlite3"),
                openrouter_api_key="test-mock-key",
                openrouter_url=llm_url,
            )
            httpd, service = create_http_server(cfg)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            srv_url = f"http://127.0.0.1:{httpd.server_address[1]}"

            try:
                status, res = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest, "excerpts": excerpts,
                })
                self.assertEqual(status, 200)
                self.assertEqual(res["plan"]["teaching_status"], "enriched")
                self.assertGreaterEqual(res["llm_stats"]["repairs"], 1)
                self.assertIn("README.md", excerpts)
                self.assertEqual(res["plan"]["readme_context"]["extracted_by"], "llm")
                self.assertEqual(res["plan"]["readme_context"]["python_version"]["spec"], ">=3.10")
                # XSS script tag was stripped AND every task in the batch was enriched (including retried ones!)
                for task in res["plan"]["tasks"]:
                    self.assertNotIn("<script>", task["title"])
                    self.assertTrue(task["title"].startswith("Build "), f"Task missed enrichment: {task['title']}")
                    self.assertGreater(task["confidence"]["teaching"], 0.0)
                self.assertEqual(validate.validate_plan(res["plan"], ext.manifest), [])

                # Now simulate OpenRouter outage -> degrades cleanly, never fails plan, and NEVER caches degraded plan!
                mode["behavior"] = "fail"
                status2, res2 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "options": {"force_refresh": True, "language_llm": "fr"},
                })
                self.assertEqual(status2, 200)
                self.assertEqual(res2["plan"]["teaching_status"], "degraded")
                self.assertEqual(validate.validate_plan(res2["plan"], ext.manifest), [])

                # README succeeds but 0 tasks match -> MUST be "degraded" (never falsely "enriched") and NOT cached!
                mode["behavior"] = "readme_only_empty_tasks"
                status3, res3 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "excerpts": excerpts,
                    "options": {"language_llm": "vi"},
                })
                self.assertEqual(status3, 200)
                self.assertEqual(res3["plan"]["teaching_status"], "degraded")
                self.assertEqual(res3["plan"]["rolling_enrichment"]["enriched_count"], 0)

                # Because degraded vi plan was NOT cached, retrying immediately with loose schema/task_id prose succeeds!
                mode["behavior"] = "loose_schema_and_task_id"
                status4, res4 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "excerpts": excerpts,
                    "options": {"language_llm": "vi"},
                })
                self.assertEqual(status4, 200)
                self.assertEqual(res4["cached"], False)
                self.assertEqual(res4["plan"]["teaching_status"], "enriched")
                self.assertTrue(all(t["title"].startswith("VI ") for t in res4["plan"]["tasks"]))
                self.assertTrue(all(t["teaching"].get("walkthrough") for t in res4["plan"]["tasks"]))
                # Echoed input tasks with NO teaching prose MUST be rejected as degraded (never falsely enriched!)
                mode["behavior"] = "echoed_input_only_no_prose"
                status5, res5 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "excerpts": excerpts,
                    "options": {"language_llm": "ja"},
                })
                self.assertEqual(status5, 200)
                self.assertEqual(res5["plan"]["teaching_status"], "degraded")
                self.assertEqual(res5["plan"]["rolling_enrichment"]["enriched_count"], 0)

                # Echoed input "tasks"/"phases" alongside real "schema.tasks"/"schema.phases" MUST pick the real output!
                mode["behavior"] = "echoed_input_plus_schema_tasks"
                status6, res6 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "excerpts": excerpts,
                    "options": {"language_llm": "ja"},
                })
                self.assertEqual(status6, 200)
                self.assertEqual(res6["cached"], False)
                self.assertEqual(res6["plan"]["teaching_status"], "enriched")
                self.assertTrue(any(p["name"].startswith("Giai doan ") for p in res6["plan"]["phases"]))
                self.assertTrue(all(t["title"].startswith("Xay dung ") for t in res6["plan"]["tasks"]))
                self.assertTrue(all(t["teaching"].get("walkthrough") for t in res6["plan"]["tasks"]))
                first_wt = res6["plan"]["tasks"][0]["teaching"]["walkthrough"][0]
                self.assertEqual(first_wt.get("title"), "Khoi tao khoi lenh")
                self.assertEqual(first_wt["line_notes"][0]["symbol"], "main_sym")

                # Truncated JSON salvage: task #1 is salvaged from truncated batch and NEVER re-sent in retry!
                mode["behavior"] = "truncated_then_targeted_retry"
                mode["truncated_once"] = False
                mode["task_call_ids"] = []
                status7, res7 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "excerpts": excerpts,
                    "options": {"language_llm": "ko"},
                })
                self.assertEqual(status7, 200)
                self.assertEqual(res7["plan"]["teaching_status"], "enriched")
                self.assertEqual(res7["plan"]["rolling_enrichment"]["pending_count"], 0)
                self.assertGreaterEqual(res7["llm_stats"]["repairs"], 1)
                # Confirm the salvaged task was NOT re-requested in any subsequent retry call!
                salvaged_titles = [t["id"] for t in res7["plan"]["tasks"] if t["title"].startswith("Salvaged ")]
                self.assertEqual(len(salvaged_titles), 1)
                salvaged_id = salvaged_titles[0]
                calls_containing_salvaged = [ids for ids in mode["task_call_ids"] if salvaged_id in ids]
                self.assertEqual(len(calls_containing_salvaged), 1)

                # Adaptive batch split: when multi-task batches always truncate, splitting recovers 100% of tasks!
                mode["behavior"] = "split_on_multi_task"
                status8, res8 = _http_json(srv_url + "/v1/plans", {
                    "manifest": ext.manifest,
                    "excerpts": excerpts,
                    "options": {"language_llm": "de"},
                })
                self.assertEqual(status8, 200)
                self.assertEqual(res8["plan"]["teaching_status"], "enriched")
                self.assertTrue(all(t["title"].startswith("Single ") for t in res8["plan"]["tasks"]))

                # Deterministic walkthrough de-overlap: overshooting ranges (L1-5, L4-15, L8-11) become L1-2, L4-6, L8-11!
                from hollowgit.server.llm_teaching import _sanitise_walkthrough_list
                sample_src = "\n".join([
                    "from googletrans import Translator, LANGUAGES",  # L1
                    "translator = Translator()",  # L2
                    "",  # L3 blank
                    "language_options = LANGUAGES.items()",  # L4
                    "language_codes = []",  # L5
                    "language_names = []",  # L6
                    "",  # L7 blank
                    "def errors():",  # L8
                    "    print('err')",  # L9
                    "    return None",  # L10
                    "    # end",  # L11
                ])
                cleaned = _sanitise_walkthrough_list(
                    [
                        {"path": "translate.py", "start_line": 1, "end_line": 5, "title": "Init", "text": "Start", "line_notes": [{"line": 1, "symbol": "Translator", "meaning": "cls"}, {"line": 2, "symbol": "translator", "meaning": "inst"}]},
                        {"path": "translate.py", "start_line": 4, "end_line": 15, "title": "Langs", "text": "Options", "line_notes": [{"line": 4, "symbol": "language_options", "meaning": "pairs"}, {"line": 6, "symbol": "language_names", "meaning": "names"}]},
                        {"path": "translate.py", "start_line": 8, "end_line": 11, "title": "Errors", "text": "Helper"},
                    ],
                    "translate.py", 1, 11, file_text=sample_src,
                )
                self.assertEqual([(w["start_line"], w["end_line"]) for w in cleaned], [(1, 2), (4, 6), (8, 11)])
            finally:
                httpd.shutdown()
                httpd.server_close()
                service.close()
                llm_srv.shutdown()
                llm_srv.server_close()


class FullClientServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = ServerConfig(
            host="127.0.0.1", port=0,
            cache_path=os.path.join(self.tmp.name, "cache.sqlite3"),
        )
        self.api_httpd, self.api_service = create_http_server(cfg)
        threading.Thread(target=self.api_httpd.serve_forever, daemon=True).start()
        self.server_url = f"http://127.0.0.1:{self.api_httpd.server_address[1]}"

    def tearDown(self):
        self.api_httpd.shutdown()
        self.api_httpd.server_close()
        self.api_service.close()
        self.tmp.cleanup()

    def test_full_learning_loop_directives_milestones_and_regression_relock(self):
        ws = os.path.join(self.tmp.name, "learner-good")
        storage = os.path.join(self.tmp.name, "storage-direct")
        roadmap = init_session("sample:good", ws, self.server_url, storage_dir=storage)
        self.assertEqual(roadmap["progress"]["total"], 7)
        self.assertEqual(len(roadmap["milestones"]), 1)
        # README.md was materialized with hash check
        self.assertTrue(os.path.exists(os.path.join(ws, "README.md")))

        # Complete every task in plan order
        for task_summary in roadmap["tasks"]:
            tid = task_summary["id"]
            detail = get_task_detail(ws, tid)
            path = detail["task"]["target"]["files"][0]["path"]
            expected = detail["expected_prefix"]

            if path == "pyproject.toml":
                # Config text_match must accept missing final EOF newline and CRLF
                no_eof_crlf = expected.rstrip("\n").replace("\n", "\r\n")
                ok_cfg = save_and_check_file(ws, path, content=no_eof_crlf, task_id=tid)
                self.assertTrue(ok_cfg["ok"], f"expected config text_match without trailing newline to pass: {ok_cfg}")
                self.assertTrue(ok_cfg["task_passed"])
                continue

            if path == "sampletool/util.py":
                # 1. Removing directive comment MUST fail with DIRECTIVE_MISMATCH
                no_dir = expected.replace("# noqa: E501\n", "")
                bad_res = save_and_check_file(ws, path, content=no_dir, task_id=tid)
                self.assertFalse(bad_res["ok"])
                self.assertTrue(any(c.get("code") == "DIRECTIVE_MISMATCH" for c in bad_res["checks"]))

                # 2. Adding ordinary comment + trailing comma + CRLF MUST pass!
                equiv = expected.replace("def add(left, right):", "def add(left, right,):  # my note").replace("\n", "\r\n")
                ok_res = save_and_check_file(ws, path, content=equiv, task_id=tid)
                self.assertTrue(ok_res["ok"], f"expected AST+directive pass: {ok_res}")
                self.assertTrue(ok_res["task_passed"])
                continue

            if task_summary["tier"] == "milestone":
                # Wrong code blocks milestone execution
                wrong = save_and_check_file(ws, path, content="x = 1\n", task_id=tid)
                self.assertFalse(wrong["ok"])
                refused_code = run_session_milestone(ws, tid, consent=True, workspace_trust=True)
                self.assertEqual(refused_code["code"], "code_check_failed")

                # Valid code -> milestone_ready, NOT passed until tests approved & run
                ok_code = save_and_check_file(ws, path, content=expected, task_id=tid)
                self.assertTrue(ok_code["milestone_ready"])
                self.assertFalse(ok_code["task_passed"])

                # Refuses without consent / trust
                no_consent = run_session_milestone(ws, tid, consent=False, workspace_trust=True)
                self.assertEqual(no_consent["code"], "consent_required")
                no_trust = run_session_milestone(ws, tid, consent=True, workspace_trust=False)
                self.assertEqual(no_trust["code"], "workspace_trust_required")

                # Passes with consent + trust
                mile_res = run_session_milestone(ws, tid, consent=True, workspace_trust=True)
                self.assertTrue(mile_res["ok"], f"milestone failed: {mile_res}")
                self.assertEqual(mile_res["code"], "passed")
            else:
                res = save_and_check_file(ws, path, content=expected, task_id=tid)
                self.assertTrue(res["ok"], f"task {path} failed: {res}")
                self.assertTrue(res["task_passed"])

        final = get_roadmap_state(ws)
        self.assertTrue(final["progress"]["complete"])
        self.assertTrue(final["progress"]["graduated"])
        self.assertEqual(final["progress"]["passed"], 7)

        # Graduated / Free-Edit Mode: learner customizations never regress completed tasks
        # and Copilot isolation keys are removed from workspace .vscode/settings.json.
        custom_res = save_and_check_file(ws, "sampletool/core.py", content="def custom_feature():\n    return 42\n")
        self.assertTrue(custom_res["ok"])
        self.assertTrue(custom_res["graduated"])
        self.assertEqual(custom_res["regressed"], [])
        self.assertEqual(custom_res["roadmap"]["progress"]["passed"], 7)
        with open(os.path.join(ws, ".vscode", "settings.json"), "r", encoding="utf-8") as handle:
            grad_cfg = json.load(handle)
        self.assertNotIn("github.copilot.enable", grad_cfg)
        self.assertIn(".hollowgit/venv/", grad_cfg["python.defaultInterpreterPath"])

        # Re-enabling strict mode restores spec 1.3 #10 regression re-locking!
        set_session_mode(ws, "strict")
        core_task = next(t for t in final["tasks"] if t["path"] == "sampletool/core.py")
        regr = save_and_check_file(ws, "sampletool/core.py", content="def broken():\n    pass\n")
        self.assertIn(core_task["id"], regr["regressed"])
        self.assertGreaterEqual(len(regr["relocked"]), 1)
        self.assertFalse(regr["roadmap"]["progress"]["complete"])

        # Test client bridge CLI (used by VS Code extension)
        proc = subprocess.run(
            [sys.executable, "-m", "hollowgit.client.bridge", "roadmap", "--workspace", ws],
            capture_output=True, text=True, check=True,
        )
        bridge_out = json.loads(proc.stdout)
        self.assertTrue(bridge_out["ok"])
        self.assertEqual(bridge_out["roadmap"]["progress"]["total"], 7)

    def test_multi_slice_over_http(self):
        repo = os.path.join(self.tmp.name, "source-multi-slice")
        os.makedirs(repo)
        # Generate enough top-level symbols to exceed the planner's whole-file threshold.
        with open(os.path.join(repo, "nodes.py"), "w", encoding="utf-8", newline="\n") as handle:
            for index in range(160):
                handle.write(f"def node_{index}(value):\n    return value + {index}\n\n")
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        git = [
            "git", "-C", repo, "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
            "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
        ]
        subprocess.run([*git, "add", "--", "nodes.py"], check=True)
        subprocess.run([*git, "commit", "-qm", "Add multi-slice fixture"], check=True)

        ws = os.path.join(self.tmp.name, "learner-multi-slice")
        storage = os.path.join(self.tmp.name, "storage-multi-slice")
        roadmap = init_session(repo, ws, self.server_url, storage_dir=storage)
        nodes_tasks = [t for t in roadmap["tasks"] if t["path"] == "nodes.py"]
        self.assertGreaterEqual(len(nodes_tasks), 4)
        first_slice, second_slice = nodes_tasks[:2]
        self.assertEqual(first_slice["status"], "unlocked")

        # 1. Pass nodes.py slice 1
        det1 = get_task_detail(ws, first_slice["id"])
        r1 = save_and_check_file(ws, "nodes.py", content=det1["expected_prefix"])
        self.assertTrue(r1["task_passed"])
        self.assertEqual(r1["regressed"], [])

        # 2. Start typing slice 2 below slice 1 (valid partial code) -> slice 1 MUST NOT regress!
        partial_valid = det1["expected_prefix"] + "\n# working on slice 2\nTEMP_VAR = 123\n"
        r2 = save_and_check_file(ws, "nodes.py", content=partial_valid)
        self.assertEqual(r2["regressed"], [])
        self.assertEqual(r2["task_id"], second_slice["id"])
        self.assertTrue(r2["deps_satisfied"])

        # 3. Save mid-statement SyntaxError inside slice 2 -> slice 1 STILL MUST NOT regress!
        partial_syntax_err = det1["expected_prefix"] + "\ndef unfinished_slice2(x,\n"
        r3 = save_and_check_file(ws, "nodes.py", content=partial_syntax_err)
        self.assertEqual(r3["regressed"], [])
        self.assertEqual(r3["task_id"], second_slice["id"])
        self.assertTrue(r3["deps_satisfied"])

        # 4. Break slice 1 itself -> slice 1 genuinely regresses!
        r4 = save_and_check_file(ws, "nodes.py", content="BROKEN = True\n")
        self.assertIn(first_slice["id"], r4["regressed"])

        # 5. Restore slice 1 while keeping partial slice 2 lines -> slice 1 recovers immediately!
        r5 = save_and_check_file(ws, "nodes.py", content=partial_valid)
        self.assertTrue(r5["task_passed"])
        self.assertEqual(r5["task_id"], first_slice["id"])
        self.assertEqual(r5["regressed"], [])

    def test_language_llm_end_to_end_and_cache_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen_languages: list[str] = []

            class MockLangOpenRouter(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    sys_msg = req_body["messages"][0]["content"]
                    user_msg = json.loads(req_body["messages"][1]["content"])
                    lang = (user_msg.get("target_language") or {}).get("code", "en")
                    seen_languages.append(lang)
                    assert lang in sys_msg

                    if "readme_content" in user_msg:
                        content = json.dumps({
                            "readme_context": {
                                "summary": f"[{lang}] Sample tool overview",
                                "architecture_notes": [f"[{lang}] Clean modules"],
                                "prerequisites": [],
                                "python_version": {"spec": ">=3.10", "raw_mention": "Python >=3.10"},
                                "setup_commands": [],
                                "run_commands": [],
                                "test_commands": [],
                            }
                        })
                    elif "phases" in user_msg:
                        content = json.dumps({
                            "phases": [
                                {"id": p["id"], "name": f"[{lang}] {p['default_name']}", "summary": f"Summary ({lang})"}
                                for p in user_msg["phases"]
                            ]
                        })
                    else:
                        content = json.dumps({
                            "tasks": [
                                {
                                    "id": t["id"],
                                    "title": f"[{lang}] Build {t['path']}",
                                    "goal": f"Goal in {lang} for {t['path']}",
                                    "why_here": f"Order note in {lang}",
                                    "walkthrough": [{
                                        "start_line": t["start_line"], "end_line": t["end_line"],
                                        "text": "Implement the source block.", "path": t["path"],
                                    }],
                                    "senior_tradeoffs": [f"Tradeoff ({lang})"],
                                }
                                for t in user_msg.get("tasks", [])
                            ]
                        })
                    reply = json.dumps({
                        "choices": [{"message": {"content": content}}],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 30},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)

            llm_srv = HTTPServer(("127.0.0.1", 0), MockLangOpenRouter)
            threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
            llm_url = f"http://127.0.0.1:{llm_srv.server_address[1]}/chat/completions"

            cfg = ServerConfig(
                host="127.0.0.1",
                port=0,
                cache_path=os.path.join(tmp, "lang_cache.sqlite3"),
                openrouter_api_key="test-mock-key",
                openrouter_url=llm_url,
            )
            httpd, service = create_http_server(cfg)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            srv_url = f"http://127.0.0.1:{httpd.server_address[1]}"

            try:
                ws = os.path.join(tmp, "learner-lang")
                storage = os.path.join(tmp, "storage-lang")
                # 1. Start session in English
                road_en = init_session("sample:good", ws, srv_url, storage_dir=storage, language_llm="en")
                self.assertEqual(road_en["teaching_language"], "en")
                self.assertTrue(road_en["tasks"][0]["title"].startswith("[en]"))

                # Complete task #1 before switching language
                first = road_en["tasks"][0]
                det = get_task_detail(ws, first["id"])
                save_res = save_and_check_file(ws, first["path"], content=det["expected_prefix"], task_id=first["id"])
                self.assertTrue(save_res["task_passed"])

                # 2. Switch language to Vietnamese -> generates [vi] plan AND preserves completed task!
                road_vi = refresh_session_language(ws, "vi")
                self.assertEqual(road_vi["teaching_language"], "vi")
                self.assertTrue(road_vi["tasks"][0]["title"].startswith("[vi]"))
                self.assertEqual(road_vi["progress"]["passed"], 1)
                self.assertIn("vi", seen_languages)

                # 3. Switching back to English hits SQLite cache (both en & vi coexist in cache!)
                calls_before = len(seen_languages)
                road_en_cached = refresh_session_language(ws, "en")
                self.assertEqual(road_en_cached["teaching_language"], "en")
                self.assertTrue(road_en_cached["session"]["cached_from_server"])
                self.assertEqual(len(seen_languages), calls_before)
                self.assertEqual(road_en_cached["progress"]["passed"], 1)
            finally:
                httpd.shutdown()
                httpd.server_close()
                service.close()
                llm_srv.shutdown()
                llm_srv.server_close()

    def test_rolling_pregen_eight_task_window_and_incremental_cache_merge(self):
        """Verify eight-task initial concurrent window, on-demand enrich-batch, and SQLite cache merge."""
        with tempfile.TemporaryDirectory() as tmp:
            # Build a 14-module local git repo (> PREGEN_WINDOW=8 tasks).
            repo_dir = os.path.join(tmp, "bigrepo")
            os.makedirs(os.path.join(repo_dir, "pkg"), exist_ok=True)
            with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as fh:
                fh.write("# BigRepo\n\nA 14-module Python package for testing rolling pre-generation.\n")
            with open(os.path.join(repo_dir, "pkg", "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write('"""Package init."""\n')
            for i in range(1, 15):
                with open(os.path.join(repo_dir, "pkg", f"mod_{i:02d}.py"), "w", encoding="utf-8") as fh:
                    fh.write(f"VALUE_{i} = {i}\n\ndef compute_{i}(x):\n    return x + VALUE_{i}\n")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "tester@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "tester@example.com",
            }
            subprocess.run(["git", "init", "-b", "main", repo_dir], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init 14 modules"], check=True, capture_output=True, env=env)

            lock = threading.Lock()
            seen_task_excerpts: dict[str, str] = {}
            call_count = {"n": 0}

            class MockRollingLLM(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    user_msg = json.loads(req_body["messages"][1]["content"])
                    with lock:
                        call_count["n"] += 1

                    if "readme_content" in user_msg:
                        content = json.dumps({
                            "readme_context": {
                                "summary": "14-module rolling test repo.",
                                "architecture_notes": ["Flat modular pkg."],
                                "prerequisites": [],
                                "python_version": None,
                                "setup_commands": [],
                                "run_commands": [],
                                "test_commands": [],
                            }
                        })
                    elif "phases" in user_msg:
                        content = json.dumps({
                            "phases": [
                                {"id": p["id"], "name": p["default_name"] + " (AI)", "summary": "AI phase"}
                                for p in user_msg["phases"]
                            ]
                        })
                    else:
                        items = user_msg.get("tasks", [])
                        with lock:
                            for t in items:
                                seen_task_excerpts[t["id"]] = t.get("excerpt", "")
                        content = json.dumps({
                            "tasks": [
                                {
                                    "id": t["id"],
                                    "title": f"[AI] {t['path']}",
                                    "goal": f"Implement {t['path']}",
                                    "why_here": "Fits dependency order.",
                                    "walkthrough": [{
                                        "start_line": t["start_line"], "end_line": t["end_line"],
                                        "text": "Implement the source block.", "path": t["path"],
                                    }],
                                    "senior_tradeoffs": ["Keep functions small."],
                                }
                                for t in items
                            ]
                        })
                    reply = json.dumps({
                        "choices": [{"message": {"content": content}}],
                        "usage": {"prompt_tokens": 80, "completion_tokens": 40},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)

            llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockRollingLLM)
            threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
            llm_url = f"http://127.0.0.1:{llm_srv.server_address[1]}/v1/chat/completions"

            cfg = ServerConfig(
                host="127.0.0.1",
                port=0,
                cache_path=os.path.join(tmp, "rolling.sqlite3"),
                openrouter_api_key="test-rolling-key",
                openrouter_url=llm_url,
            )
            httpd, service = create_http_server(cfg)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            srv_url = f"http://127.0.0.1:{httpd.server_address[1]}"

            try:
                ws = os.path.join(tmp, "ws-rolling")
                storage = os.path.join(tmp, "storage-rolling")
                roadmap = init_session(
                    repo_dir, ws, srv_url, storage_dir=storage, language_llm="vi", setup_venv=False,
                )
                total = roadmap["progress"]["total"]
                self.assertEqual(total, 15)  # pkg/__init__.py + 14 modules
                roll = roadmap["rolling_enrichment"]
                self.assertEqual(roll["enriched_count"], 8)
                self.assertEqual(roll["pending_count"], 7)
                self.assertFalse(roll["needs_prefetch"])  # 8 ahead >= threshold 4
                self.assertEqual(set(seen_task_excerpts), {t["id"] for t in roadmap["tasks"][:8]})
                for idx, t in enumerate(roadmap["tasks"]):
                    if idx < 8:
                        self.assertTrue(t["teaching_enriched"])
                        self.assertTrue(t["title"].startswith("[AI] "))
                    else:
                        self.assertFalse(t["teaching_enriched"])

                # Trigger on-demand rolling enrichment for tasks 9..15
                task_9 = roadmap["tasks"][8]
                batch_res = enrich_next_session_window(ws, start_task_id=task_9["id"], window_size=8)
                self.assertTrue(batch_res["ok"])
                self.assertEqual(batch_res["enriched_count"], 7)
                self.assertFalse(batch_res["cached"])
                roll_after = batch_res["roadmap"]["rolling_enrichment"]
                self.assertEqual(roll_after["enriched_count"], 15)
                self.assertEqual(roll_after["pending_count"], 0)
                # Verify every single late task received its own full source excerpt!
                for t in batch_res["roadmap"]["tasks"][8:]:
                    self.assertTrue(t["teaching_enriched"])
                    self.assertTrue(t["title"].startswith("[AI] "))
                    self.assertTrue(seen_task_excerpts.get(t["id"], ""), f"missing excerpt for {t['path']}")

                # Re-opening the same repo in a fresh workspace hits the merged SQLite cache at 0 LLM calls!
                calls_before_reopen = call_count["n"]
                ws2 = os.path.join(tmp, "ws-rolling-2")
                roadmap2 = init_session(
                    repo_dir, ws2, srv_url, storage_dir=storage, language_llm="vi", setup_venv=False,
                )
                self.assertTrue(roadmap2["session"]["cached_from_server"])
                self.assertEqual(roadmap2["rolling_enrichment"]["enriched_count"], 15)
                self.assertEqual(call_count["n"], calls_before_reopen)
            finally:
                httpd.shutdown()
                httpd.server_close()
                service.close()
                llm_srv.shutdown()
                llm_srv.server_close()

    def test_local_first_zero_server_mode_and_ollama_without_api_key(self):
        """Verify direct in-process Local-First planning + Ollama local LLM without API key."""
        # 1. Verify env resolution for Ollama, LM Studio, OpenAI, Gemini, Off
        ollama_env = resolve_llm_config_from_env({"HOLLOWGIT_LLM_PROVIDER": "ollama"})
        self.assertTrue(ollama_env.configured)
        self.assertFalse(ollama_env.requires_api_key)
        self.assertEqual(ollama_env.endpoint_url, "http://127.0.0.1:11434/v1/chat/completions")

        off_env = resolve_llm_config_from_env({"HOLLOWGIT_LLM_PROVIDER": "off", "OPENROUTER_API_KEY": "ignored"})
        self.assertFalse(off_env.configured)

        openai_env = resolve_llm_config_from_env({"OPENAI_API_KEY": "sk-test"})
        self.assertTrue(openai_env.configured)
        self.assertEqual(openai_env.provider, "openai")

        with tempfile.TemporaryDirectory() as tmp:
            auth_headers: list[str | None] = []
            ollama_calls = {"n": 0}

            class MockOllama(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    auth_headers.append(self.headers.get("Authorization"))
                    ollama_calls["n"] += 1
                    length = int(self.headers.get("Content-Length", "0"))
                    req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    user_msg = json.loads(req_body["messages"][1]["content"])
                    if "readme_content" in user_msg:
                        content = json.dumps({
                            "readme_context": {
                                "summary": "Local Ollama overview.",
                                "architecture_notes": [],
                                "prerequisites": [],
                                "python_version": None,
                                "setup_commands": [],
                                "run_commands": [],
                                "test_commands": [],
                            }
                        })
                    elif "phases" in user_msg:
                        content = json.dumps({
                            "phases": [
                                {"id": p["id"], "name": f"[Ollama] {p['default_name']}", "summary": "Local"}
                                for p in user_msg["phases"]
                            ]
                        })
                    else:
                        content = json.dumps({
                            "tasks": [
                                {
                                    "id": t["id"],
                                    "title": f"[Ollama] {t['path']}",
                                    "goal": "Generated locally by Ollama.",
                                    "why_here": "Dependency order.",
                                    "walkthrough": [{
                                        "start_line": t["start_line"], "end_line": t["end_line"],
                                        "text": "Implement the source block.", "path": t["path"],
                                    }],
                                    "senior_tradeoffs": [],
                                }
                                for t in user_msg.get("tasks", [])
                            ]
                        })
                    reply = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)

            ollama_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockOllama)
            threading.Thread(target=ollama_srv.serve_forever, daemon=True).start()
            ollama_endpoint = f"http://127.0.0.1:{ollama_srv.server_address[1]}/v1/chat/completions"

            try:
                ws = os.path.join(tmp, "ws-local")
                storage = os.path.join(tmp, "storage-local")
                ollama_cfg = LLMConfig(
                    provider="ollama",
                    endpoint_url=ollama_endpoint,
                    api_key="",
                    model="qwen2.5-coder:7b",
                    requires_api_key=False,
                )
                # Zero HollowGit HTTP server — server_url="local"!
                road = init_session(
                    "sample:good",
                    ws,
                    server_url="local",
                    storage_dir=storage,
                    language_llm="vi",
                    setup_venv=False,
                    llm_config=ollama_cfg,
                )
                self.assertEqual(road["session"]["server_url"], "local")
                self.assertEqual(road["teaching_status"], "enriched")
                self.assertTrue(road["tasks"][0]["title"].startswith("[Ollama] "))
                self.assertTrue(os.path.isfile(os.path.join(storage, "local-cache.sqlite3")))
                # Ollama calls must NOT send an Authorization header when api_key is empty!
                self.assertTrue(auth_headers)
                self.assertTrue(all(h is None for h in auth_headers))

                # Second init in a fresh workspace hits the local SQLite cache at 0 Ollama calls!
                calls_before = ollama_calls["n"]
                ws2 = os.path.join(tmp, "ws-local-2")
                road2 = init_session(
                    "sample:good",
                    ws2,
                    server_url="local",
                    storage_dir=storage,
                    language_llm="vi",
                    setup_venv=False,
                    llm_config=ollama_cfg,
                )
                self.assertTrue(road2["session"]["cached_from_server"])
                self.assertEqual(ollama_calls["n"], calls_before)

                # Bridge CLI also works in zero-server local mode without any running server
                ws_cli = os.path.join(tmp, "ws-cli-local")
                env = {**os.environ, "HOLLOWGIT_LLM_PROVIDER": "off", "HOLLOWGIT_STORAGE_DIR": storage}
                proc = subprocess.run(
                    [sys.executable, "-m", "hollowgit.client.bridge", "init", "--source", "sample:good", "--workspace", ws_cli],
                    capture_output=True, text=True, check=True, env=env,
                )
                cli_out = json.loads(proc.stdout)
                self.assertTrue(cli_out["ok"])
                self.assertEqual(cli_out["roadmap"]["session"]["server_url"], "local")
                self.assertEqual(cli_out["roadmap"]["progress"]["total"], 7)
            finally:
                ollama_srv.shutdown()
                ollama_srv.server_close()

    def test_security_hardening_failfast_and_bounded_io(self):
        import gzip
        import time
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pathlib import Path
        from hollowgit.client.storage import save_json_if_changed
        from hollowgit.client.url_check import validate_github_url, validate_http_url
        from hollowgit.core.manifest import _tooling
        from hollowgit.core.validate import _read_workspace_file, validate_plan
        from hollowgit.core.env import _sanitized_installer_env
        from hollowgit.server.app import _safe_gunzip
        from hollowgit.server.cache import PlanCache
        from hollowgit.server.github_verify import GitHubVerifier
        from hollowgit.server.llm_teaching import OpenAICompatibleEnricher, _is_fatal_llm_error

        # 1. package.json packageManager command injection must be blocked (allowlist only npm/yarn/pnpm/bun)
        evil_pkg = json.dumps({
            "packageManager": "sh -c 'echo pwned'@1.0.0",
            "scripts": {"test": "jest"},
        }).encode("utf-8")
        tooling = _tooling({"package.json": evil_pkg}, {"package.json"})
        self.assertEqual(tooling["package_managers"], [])
        self.assertEqual(tooling["test_commands"][0]["command"], "npm test")

        # 2. Leading '-' in GitHub owner/repo/ref must be rejected (blocks git option injection)
        for bad_url in (
            "https://github.com/-evil/repo",
            "https://github.com/acme/-repo",
            "https://github.com/acme/repo/tree/--upload-pack=evil",
        ):
            with self.assertRaises(ValueError):
                validate_github_url(bad_url)

        # 3. Non-HTTP(S) schemes must be rejected (blocks file:// SSRF)
        with self.assertRaises(ValueError):
            validate_http_url("file:///etc/passwd")

        # 4. Gzip bomb must be blocked cleanly by bounded stream decompression
        bomb = gzip.compress(b"A" * 2048)
        with self.assertRaises(OverflowError):
            _safe_gunzip(bomb, max_bytes=512)
        self.assertEqual(_safe_gunzip(bomb, max_bytes=4096), b"A" * 2048)

        # 5. Server HTTP responses must not expose wildcard CORS
        with tempfile.TemporaryDirectory() as tmp:
            httpd, srv = create_http_server(ServerConfig(host="127.0.0.1", port=0, cache_path=os.path.join(tmp, "c.sqlite3")))
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{httpd.server_address[1]}/health"
                with urllib.request.urlopen(url, timeout=5) as resp:
                    self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))
            finally:
                httpd.shutdown()
                httpd.server_close()
                srv.close()

        # 6. GitHubVerifier must reject path-traversal owner/name/head_sha before issuing any HTTP call
        verifier = GitHubVerifier(enabled=True, token="dummy")
        res = verifier.verify_manifest({
            "repo": {"host": "github.com", "is_public": True, "owner": "../../evil", "name": "repo", "head_sha": "abc1234"},
            "files": [],
        })
        self.assertEqual(res.status, "mismatch")
        self.assertEqual(len(verifier._call_timestamps), 0)

        # 7. LLM enricher must block file:// endpoint and fail-fast on HTTP 401 / ConnectionError (no retry storm!)
        self.assertTrue(_is_fatal_llm_error(ConnectionAbortedError("WinError 10053")))
        file_enricher = OpenAICompatibleEnricher(
            provider="custom", base_url="file:///etc/passwd", api_key="", model="m", requires_api_key=False,
        )
        with self.assertRaises(ValueError):
            file_enricher._call_chat("sys", "usr")

        auth_calls = {"n": 0}

        class UnauthorizedHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    self.rfile.read(length)
                auth_calls["n"] += 1
                payload = b'{"error":"invalid_api_key"}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        unauth_srv = HTTPServer(("127.0.0.1", 0), UnauthorizedHandler)
        threading.Thread(target=unauth_srv.serve_forever, daemon=True).start()
        try:
            enr = OpenAICompatibleEnricher(
                provider="custom",
                base_url=f"http://127.0.0.1:{unauth_srv.server_address[1]}/v1",
                api_key="bad-key",
                model="test-m",
                requires_api_key=True,
            )
            fake_plan = {
                "repo": {"owner": "acme", "name": "demo"},
                "phases": [{"id": "p0", "name": "Core", "task_count": 3}],
                "tasks": [
                    {
                        "id": f"t_{i}",
                        "title": f"Write f{i}.py",
                        "phase": {"id": "p0", "name": "Core"},
                        "depends_on": [],
                        "target": {"files": [{"path": f"f{i}.py", "source_ref": {"start_line": 1, "end_line": 5}}]},
                        "teaching": {"goal": "g"},
                        "confidence": {},
                    }
                    for i in range(3)
                ],
                "warnings": [],
            }
            out_plan, stats = enr.enrich_plan(
                fake_plan, excerpts={"README.md": "# Demo", "f0.py": "x=1\n"}, language="en",
            )
            self.assertEqual(out_plan["teaching_status"], "degraded")
            # Must abort on the very first 401 (README call) instead of firing 10+ retries!
            self.assertEqual(auth_calls["n"], 1)
            self.assertEqual(stats.calls, 0)
        finally:
            unauth_srv.shutdown()
            unauth_srv.server_close()

        # 8. PlanCache enforces bounded max_entries eviction on SSD
        cache = PlanCache(":memory:", max_entries=2)
        try:
            for i in range(4):
                cache.put(
                    {
                        "plan_id": f"p_{i}",
                        "repo": {"head_sha": f"sha{i}"},
                        "manifest_hash": f"mh{i}",
                        "planner_version": "v1",
                    },
                    f"github.com/acme/repo{i}",
                    teaching_mode="llm:en",
                )
            self.assertEqual(cache.count(), 2)
        finally:
            cache.close()

        # 9. save_json_if_changed skips redundant SSD writes & installer env strips host secrets
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            self.assertTrue(save_json_if_changed(p, {"a": 1}))
            mtime1 = p.stat().st_mtime_ns
            time.sleep(0.02)
            self.assertFalse(save_json_if_changed(p, {"a": 1}))
            self.assertEqual(p.stat().st_mtime_ns, mtime1)

            # _read_workspace_file must block symlink escape outside workspace
            outside = Path(tmp) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            ws = Path(tmp) / "ws"
            ws.mkdir()
            link = ws / "leak.txt"
            os.symlink(outside, link)
            self.assertIsNone(_read_workspace_file(str(ws), "leak.txt"))
            self.assertIsNone(_read_workspace_file(str(ws), "../outside.txt"))

        old_env = os.environ.get("OPENROUTER_API_KEY")
        os.environ["OPENROUTER_API_KEY"] = "sk-should-be-stripped"
        try:
            san = _sanitized_installer_env()
            self.assertNotIn("OPENROUTER_API_KEY", san)
        finally:
            if old_env is None:
                os.environ.pop("OPENROUTER_API_KEY", None)
            else:
                os.environ["OPENROUTER_API_KEY"] = old_env

        # 10. validate_plan returns E_SCHEMA instead of KeyError on malformed plan
        issues = validate_plan({"schema_version": "1.0.0"}, {"files": [], "manifest_hash": "x"})
        self.assertTrue(any(i.code == "E_SCHEMA" for i in issues))


class CCppSupportTests(unittest.TestCase):
    def test_c_and_cpp_classification_and_header_disambiguation(self):
        from hollowgit.core import classify

        c_hdr = b"#ifndef MATH_H\n#define MATH_H\n#ifdef __cplusplus\nextern \"C\" {\n#endif\nint add(int a, int b);\n#ifdef __cplusplus\n}\n#endif\n#endif\n"
        cpp_hdr = b"#pragma once\n#include <vector>\nnamespace app {\nclass Box { public: int size() const; };\n}\n"

        self.assertEqual(classify.classify("src/main.c", b"int main(void) { return 0; }\n"), "source")
        self.assertEqual(classify.language("src/main.c", b"int main(void) { return 0; }\n", "source"), "c")
        self.assertEqual(classify.language("include/math.h", c_hdr, "source"), "c")
        self.assertEqual(classify.language("include/box.h", cpp_hdr, "source"), "cpp")
        for ext in (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".inl"):
            self.assertEqual(classify.classify(f"src/file{ext}", b"int x = 1;\n"), "source")
            self.assertEqual(classify.language(f"src/file{ext}", b"int x = 1;\n", "source"), "cpp")

        self.assertEqual(classify.role("src/main.c", "source"), "entry")
        self.assertEqual(classify.role("src/main.cpp", "source"), "entry")
        self.assertEqual(classify.role("include/math.h", "source"), "utility")
        self.assertEqual(classify.role("tests/math_test.cpp", "source"), "test")
        self.assertEqual(classify.role("test_math.c", "source"), "test")

        for cfg in ("CMakeLists.txt", "Makefile", "GNUmakefile", "meson.build", "vcpkg.json"):
            cls = classify.classify(cfg, b"all:\n\t@echo ok\n")
            self.assertEqual(cls, "config")
            self.assertEqual(classify.role(cfg, cls), "bootstrap")
            self.assertTrue(classify.path_is_authorable(cfg, cls, "bootstrap"))

    def test_c_and_cpp_ast_equality_prefix_and_diff(self):
        c_target = (
            b"/* header comment */\n"
            b"#include <stdio.h>\n"
            b"#define SCALE 2\n"
            b"static const unsigned long add_scaled(int *a, int b) {\n"
            b"    // compute sum\n"
            b"    int v = *a + b++;\n"
            b"    return (unsigned long)(v * SCALE);\n"
            b"}\n"
        )
        c_ok = (
            b"#include <stdio.h>\n"
            b"#define SCALE   2\n"
            b"static const unsigned long add_scaled(int* a, int b)\n"
            b"{\n"
            b"  int v = *a + b++;\n"
            b"  return (unsigned long)(v * SCALE);\n"
            b"}\n"
        )
        self.assertTrue(parsers.ast_equal("c", c_ok, c_target))
        self.assertFalse(parsers.ast_equal("c", c_ok.replace(b"b++", b"++b"), c_target))
        self.assertFalse(parsers.ast_equal("c", c_ok.replace(b"unsigned long", b"signed long"), c_target))
        self.assertFalse(parsers.ast_equal("c", c_ok.replace(b"const ", b"volatile "), c_target))
        self.assertFalse(parsers.ast_equal("c", c_ok.replace(b"SCALE   2", b"SCALE 3"), c_target))
        self.assertFalse(parsers.ast_equal("c", b"#ifdef FOO\nint x = 1;\n#endif\n", b"#ifndef FOO\nint x = 1;\n#endif\n"))
        self.assertFalse(parsers.ast_equal("c", b"char c = 'a';\n", b"char c = 'b';\n"))

        c_bug = c_ok.replace(b"* SCALE", b"+ SCALE")
        diff_msg = parsers.ast_diff_detail("c", c_bug, c_target)
        self.assertIsNotNone(diff_msg)
        self.assertIn("line 6", diff_msg)
        syn_msg = parsers.ast_diff_detail("c", b"int bad( {\n    return 0;\n}\n", c_target)
        self.assertIn("syntax error at line 1", syn_msg)

        cpp_target = (
            b"namespace app {\n"
            b"class Box {\n"
            b"public:\n"
            b"    virtual int get(const int& x) const { return x; }\n"
            b"};\n"
            b"auto make(int&& v) { return [&v](int k) { return v + k; }; }\n"
            b"}\n"
        )
        cpp_ok = (
            b"// C++ implementation\n"
            b"namespace app {\n"
            b"class Box {\n"
            b"public:\n"
            b"  virtual int get(const int &x) const {\n"
            b"    return x;\n"
            b"  }\n"
            b"};\n"
            b"auto make(int &&v) {\n"
            b"  return [&v](int k) { return v + k; };\n"
            b"}\n"
            b"}\n"
        )
        self.assertTrue(parsers.ast_equal("cpp", cpp_ok, cpp_target))
        self.assertFalse(parsers.ast_equal("cpp", cpp_ok.replace(b"virtual ", b""), cpp_target))
        self.assertFalse(parsers.ast_equal("cpp", cpp_ok.replace(b"int &&v", b"int &v"), cpp_target))
        self.assertFalse(parsers.ast_equal("cpp", cpp_ok.replace(b"[&v]", b"[v]"), cpp_target))
        self.assertFalse(parsers.ast_equal("cpp", b"int *p = nullptr;\n", b"int *p = NULL;\n"))

        # Container-aware prefix matching inside a namespace (append_in slice)
        ns_prefix = b"namespace app {\nint first(int x) { return x + 1; }\n"
        ns_full = b"namespace app {\nint first(int x) { return x + 1; }\nint second(int x) { return x + 2; }\n}\n"
        ns_regressed = b"namespace app {\nint first(int x) { return x + 9; }\nint second(int x) { return x + 2; }\n}\n"
        self.assertTrue(parsers.ast_prefix_equal("cpp", ns_full, ns_prefix, allow_container_closure=True))
        self.assertFalse(parsers.ast_prefix_equal("cpp", ns_regressed, ns_prefix, allow_container_closure=True))

    def test_c_and_cpp_symbols_includes_and_directives(self):
        cpp_src = (
            b"#ifndef WIDGET_HPP\n"
            b"#define WIDGET_HPP\n"
            b"#include <vector>\n"
            b"#include \"core/base.hpp\"\n"
            b"#include <myproj/config.h>\n"
            b"extern \"C\" {\n"
            b"    void c_entry(void);\n"
            b"}\n"
            b"namespace ui {\n"
            b"using Id = unsigned long;\n"
            b"template <typename T>\n"
            b"class Widget {\n"
            b"public:\n"
            b"    int render(T v) { return 0; } // NOLINT(readability-convert-member-functions-to-static)\n"
            b"};\n"
            b"}\n"
            b"#endif\n"
        )
        files = {"src/widget.hpp", "include/core/base.hpp", "include/myproj/config.h"}
        imports, warnings = parsers.module_imports("cpp", cpp_src, "src/widget.hpp", files)
        self.assertEqual(warnings, [])
        by_raw = {i.raw: i for i in imports}
        self.assertTrue(by_raw["vector"].external)
        self.assertIsNone(by_raw["vector"].resolved_path)
        self.assertEqual(by_raw["core/base.hpp"].resolved_path, "include/core/base.hpp")
        self.assertFalse(by_raw["core/base.hpp"].external)
        self.assertEqual(by_raw["myproj/config.h"].resolved_path, "include/myproj/config.h")

        syms = parsers.module_symbols("cpp", cpp_src)
        sym_pairs = {(s.name, s.kind, s.parent) for s in syms}
        self.assertIn(("WIDGET_HPP", "macro", None), sym_pairs)
        self.assertIn(("c_entry", "function", None), sym_pairs)
        self.assertIn(("ui", "namespace", None), sym_pairs)
        self.assertIn(("Id", "type", "ui"), sym_pairs)
        self.assertIn(("Widget", "class", "ui"), sym_pairs)
        self.assertIn(("render", "method", "Widget"), sym_pairs)
        widget_sym = next(s for s in syms if s.name == "Widget")
        self.assertEqual(widget_sym.start_line, 11)  # widened to include template <typename T>

        dirs = parsers.directives("cpp", cpp_src)
        self.assertEqual(len(dirs), 1)
        self.assertEqual(dirs[0]["kind"], "c-line")
        self.assertIn("NOLINT", dirs[0]["text"])

    def test_c_and_cpp_end_to_end_manifest_plan_and_session(self):
        from hollowgit.core.plan import build_plan_from_manifest

        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        with tempfile.TemporaryDirectory() as tmp:
            # 1. C++ repo with CMakeLists.txt (enable_testing), ambiguous .h header (C++ ref param),
            #    #include dependency chain, and a >420-line namespace file for multi-slice verification.
            cpp_repo = os.path.join(tmp, "cpp_repo")
            for sub in ("include", "src", "tests"):
                os.makedirs(os.path.join(cpp_repo, sub), exist_ok=True)

            with open(os.path.join(cpp_repo, "CMakeLists.txt"), "w", encoding="utf-8") as f:
                f.write(
                    "cmake_minimum_required(VERSION 3.16)\n"
                    "project(calc LANGUAGES CXX)\n"
                    "enable_testing()\n"
                    "add_executable(calc_test src/calc.cpp src/ops.cpp tests/calc_test.cpp)\n"
                    "add_test(NAME calc_test COMMAND calc_test)\n"
                )
            # No `class`/`namespace` keywords — relies on C++-repo parse fallback for `.h`!
            with open(os.path.join(cpp_repo, "include", "calc.h"), "w", encoding="utf-8") as f:
                f.write("#pragma once\nint add_ref(const int& a, int b);\n")
            with open(os.path.join(cpp_repo, "src", "calc.cpp"), "w", encoding="utf-8") as f:
                f.write("#include \"calc.h\"\nint add_ref(const int& a, int b) {\n    return a + b;\n}\n")
            with open(os.path.join(cpp_repo, "src", "main.cpp"), "w", encoding="utf-8") as f:
                f.write("#include <iostream>\n#include \"calc.h\"\nint main() {\n    std::cout << add_ref(2, 3) << \"\\n\";\n    return 0;\n}\n")
            with open(os.path.join(cpp_repo, "tests", "calc_test.cpp"), "w", encoding="utf-8") as f:
                f.write("#include \"calc.h\"\nint main() {\n    return add_ref(2, 3) == 5 ? 0 : 1;\n}\n")

            ops_lines = ["namespace ops {"]
            for idx in range(60):
                ops_lines.extend([
                    f"int op_{idx}(int x) {{",
                    f"    int a = x + {idx};",
                    "    int b = a * 2;",
                    "    int c = b - 1;",
                    "    int d = c + 3;",
                    "    int e = d ^ 1;",
                    "    return e;",
                    "}",
                ])
            ops_lines.append("}")
            with open(os.path.join(cpp_repo, "src", "ops.cpp"), "w", encoding="utf-8") as f:
                f.write("\n".join(ops_lines) + "\n")

            subprocess.run(["git", "init", "-b", "main", cpp_repo], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env)
            subprocess.run(["git", "-C", cpp_repo, "add", "."], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env)
            subprocess.run(["git", "-C", cpp_repo, "commit", "-m", "init cpp repo"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env)

            ext = manifest.build_manifest(cpp_repo)
            self.assertEqual(validate.validate_manifest(ext.manifest), [])
            by_path = {f["path"]: f for f in ext.manifest["files"]}
            self.assertEqual(by_path["include/calc.h"]["language"], "cpp")
            self.assertEqual(by_path["src/calc.cpp"]["language"], "cpp")
            self.assertTrue(any(c["command"] == "ctest --test-dir build --output-on-failure" for c in ext.manifest["tooling"]["test_commands"]))

            plan = build_plan_from_manifest(ext.manifest, blobs=ext.blobs)
            self.assertEqual(validate.validate_plan(plan, ext.manifest, blobs=ext.blobs), [])
            task_paths = [t["target"]["files"][0]["path"] for t in plan["tasks"]]
            self.assertLess(task_paths.index("include/calc.h"), task_paths.index("src/calc.cpp"))
            self.assertLess(task_paths.index("include/calc.h"), task_paths.index("src/main.cpp"))
            ops_slices = [t for t in plan["tasks"] if t["target"]["files"][0]["path"] == "src/ops.cpp"]
            self.assertGreater(len(ops_slices), 1)
            self.assertEqual(len(plan["milestones"]), 1)
            self.assertEqual([c["kind"] for c in plan["milestones"][0]["commands"]], ["build", "build", "test"])

            # Verify full local session + save-time AST checks + non-regressing multi-slice prefix check
            ws_cpp = os.path.join(tmp, "ws_cpp")
            storage_cpp = os.path.join(tmp, "storage_cpp")
            state = init_session(
                cpp_repo, ws_cpp, server_url="local", storage_dir=storage_cpp,
                teaching_mode="deterministic", enable_milestones=False, setup_venv=False,
            )
            self.assertEqual(state["repo_env"]["kind"] if "repo_env" in state else state["session"]["repo_env"]["kind"], "none")
            for task in state["tasks"]:
                if task["path"] == "src/ops.cpp":
                    continue
                detail = get_task_detail(ws_cpp, task["id"])
                if task["path"] == "src/calc.cpp":
                    # Wrong code fails first
                    bad = save_and_check_file(ws_cpp, task["path"], content='#include "calc.h"\nint add_ref(const int& a, int b) { return a - b; }\n', task_id=task["id"])
                    self.assertFalse(bad["ok"])
                    # Equivalent code with custom comments & whitespace passes
                    good = save_and_check_file(ws_cpp, task["path"], content='// learner comment\n#include "calc.h"\nint add_ref(const int &a, int b) {\n  return a + b;\n}\n', task_id=task["id"])
                    self.assertTrue(good["ok"], good)
                else:
                    res = save_and_check_file(ws_cpp, task["path"], content=detail["expected_prefix"], task_id=task["id"])
                    self.assertTrue(res["ok"], f"{task['path']} failed: {res}")

            ops_tasks = [t for t in state["tasks"] if t["path"] == "src/ops.cpp"]
            first_detail = get_task_detail(ws_cpp, ops_tasks[0]["id"])
            res1 = save_and_check_file(ws_cpp, "src/ops.cpp", content=first_detail["expected_prefix"], task_id=ops_tasks[0]["id"])
            self.assertTrue(res1["ok"], res1)
            second_detail = get_task_detail(ws_cpp, ops_tasks[1]["id"])
            res2 = save_and_check_file(ws_cpp, "src/ops.cpp", content=second_detail["expected_prefix"], task_id=ops_tasks[1]["id"])
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["regressed"], [])

            # 2. Pure C repo with Makefile test target
            c_repo = os.path.join(tmp, "c_repo")
            os.makedirs(os.path.join(c_repo, "include"), exist_ok=True)
            os.makedirs(os.path.join(c_repo, "src"), exist_ok=True)
            with open(os.path.join(c_repo, "Makefile"), "w", encoding="utf-8") as f:
                f.write("all:\n\t@echo build\ntest:\n\t@echo test\n")
            with open(os.path.join(c_repo, "include", "sum.h"), "w", encoding="utf-8") as f:
                f.write("#ifndef SUM_H\n#define SUM_H\nint sum_pair(int a, int b);\n#endif\n")
            with open(os.path.join(c_repo, "src", "sum.c"), "w", encoding="utf-8") as f:
                f.write("#include \"sum.h\"\nint sum_pair(int a, int b) { return a + b; }\n")
            with open(os.path.join(c_repo, "src", "main.c"), "w", encoding="utf-8") as f:
                f.write("#include <stdio.h>\n#include \"sum.h\"\nint main(void) { printf(\"%d\\n\", sum_pair(1, 2)); return 0; }\n")

            subprocess.run(["git", "init", "-b", "main", c_repo], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env)
            subprocess.run(["git", "-C", c_repo, "add", "."], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env)
            subprocess.run(["git", "-C", c_repo, "commit", "-m", "init c repo"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env)

            c_ext = manifest.build_manifest(c_repo)
            self.assertEqual(validate.validate_manifest(c_ext.manifest), [])
            c_by_path = {f["path"]: f for f in c_ext.manifest["files"]}
            self.assertEqual(c_by_path["include/sum.h"]["language"], "c")
            self.assertEqual(c_by_path["src/sum.c"]["language"], "c")
            self.assertEqual(c_ext.manifest["tooling"]["test_commands"][0]["command"], "make test")
            c_plan = build_plan_from_manifest(c_ext.manifest, blobs=c_ext.blobs)
            self.assertEqual(validate.validate_plan(c_plan, c_ext.manifest, blobs=c_ext.blobs), [])
            c_order = [t["target"]["files"][0]["path"] for t in c_plan["tasks"]]
            self.assertEqual(c_order[0], "Makefile")
            self.assertLess(c_order.index("include/sum.h"), c_order.index("src/sum.c"))
            self.assertLess(c_order.index("include/sum.h"), c_order.index("src/main.c"))

    def test_init_session_and_bridge_stream_progress_events(self):
        from hollowgit.client.session import PROGRESS_PREFIX

        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            storage = os.path.join(tmp, "storage")
            events: list[dict] = []
            state = init_session(
                "sample:good",
                ws,
                server_url="local",
                storage_dir=storage,
                teaching_mode="deterministic",
                setup_venv=False,
                on_progress=events.append,
            )
            self.assertGreater(len(state["tasks"]), 0)
            stages = [ev["stage"] for ev in events]
            for expected_stage in ("clone", "manifest", "plan", "workspace", "ready"):
                self.assertIn(expected_stage, stages)
            percents = [ev["percent"] for ev in events]
            self.assertEqual(percents, sorted(percents))
            self.assertEqual(percents[-1], 100)

            # Bridge CLI emits HOLLOWGIT_PROGRESS lines on stderr while stdout remains pure JSON.
            ws2 = os.path.join(tmp, "ws2")
            proc = subprocess.run(
                [
                    sys.executable, "-m", "hollowgit.client.bridge",
                    "init", "--source", "sample:good", "--workspace", ws2,
                    "--storage-dir", storage, "--teaching-mode", "deterministic",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            stdout_payload = json.loads(proc.stdout)
            self.assertTrue(stdout_payload["ok"])
            progress_lines = [
                json.loads(line[len(PROGRESS_PREFIX):])
                for line in proc.stderr.splitlines()
                if line.startswith(PROGRESS_PREFIX)
            ]
            self.assertGreaterEqual(len(progress_lines), 4)
            self.assertEqual(progress_lines[-1]["stage"], "ready")
            self.assertEqual(progress_lines[-1]["percent"], 100)

    def test_language_scoped_env_detection_c_cpp_python_js_and_vendored_ignore(self):
        # 1. Core preflight checks contain only universal tools (incl. optional Docker; never forcing venv or node).
        core_report = venv_mgr.detect_environment()
        core_ids = {c["id"] for c in core_report["checks"]}
        self.assertEqual(core_ids, {"git", "python", "tree_sitter", "gh", "docker"})
        docker_chk = next(c for c in core_report["checks"] if c["id"] == "docker")
        self.assertFalse(docker_chk["required"])
        self.assertTrue(core_report["ready"])

        # 1b. C/C++ compiler standard compatibility checks & OS install hints.
        self.assertEqual(
            venv_mgr.check_compiler_standard_compat({"name": "g++", "version": "13.3.0"}, "C++20", is_cpp=True),
            (True, ">=10.0"),
        )
        self.assertEqual(
            venv_mgr.check_compiler_standard_compat({"name": "g++", "version": "7.5.0"}, "C++20", is_cpp=True),
            (False, ">=10.0"),
        )
        self.assertEqual(
            venv_mgr.check_compiler_standard_compat({"name": "clang++", "version": "16.0.6"}, "C++23", is_cpp=True),
            (True, ">=16.0"),
        )
        self.assertEqual(
            venv_mgr.check_compiler_standard_compat({"name": "gcc", "version": "4.8.5"}, "C11", is_cpp=False),
            (False, ">=4.9"),
        )
        self.assertIn("build-essential", venv_mgr.build_c_cpp_install_hint(["C++ compiler (g++/clang++)", "cmake"], build_system="cmake", platform_name="linux"))
        self.assertIn("cmake", venv_mgr.build_c_cpp_install_hint(["C++ compiler (g++/clang++)", "cmake"], build_system="cmake", platform_name="linux"))
        self.assertIn("xcode-select --install", venv_mgr.build_c_cpp_install_hint(["C++ compiler (g++/clang++)"], build_system="make", platform_name="darwin"))
        self.assertIn("winget install", venv_mgr.build_c_cpp_install_hint(["C++ compiler (g++/clang++)"], build_system="make", platform_name="win32"))

        with tempfile.TemporaryDirectory() as tmp:
            # 2. Pure C++ repo with a vendored third_party/*.py must NOT trigger Python venv or JS!
            cpp_ws = os.path.join(tmp, "cpp_ws")
            os.makedirs(cpp_ws, exist_ok=True)
            cpp_manifest = {
                "files": [
                    {"path": "Makefile", "class": "config", "role": "bootstrap", "language": "text", "is_binary": False},
                    {"path": "src/main.cpp", "class": "source", "role": "entry", "language": "cpp", "is_binary": False},
                    {"path": "include/cache.hpp", "class": "source", "role": "utility", "language": "cpp", "is_binary": False},
                    {"path": "third_party/plot.py", "class": "vendored", "role": "unknown", "language": "python", "excluded_reason": "vendored", "is_binary": False},
                    {"path": "examples/demo.py", "class": "source", "role": "fixture", "language": "python", "is_binary": False},
                ],
            }
            cpp_blobs = {"Makefile": b"CXXFLAGS = -O2 -std=c++17 -Wall\nall:\n\tg++ $(CXXFLAGS) src/main.cpp\n"}
            langs = venv_mgr.detect_repo_languages(cpp_manifest, cpp_ws)
            self.assertEqual(langs, ["c_cpp"])

            env_info = venv_mgr.ensure_repo_env(cpp_ws, manifest=cpp_manifest, clone_blobs=cpp_blobs)
            self.assertEqual(env_info["kind"], "c_cpp")
            self.assertEqual(env_info["languages"], ["c_cpp"])
            self.assertIsNone(env_info["path"])
            self.assertIsNone(env_info["python_bin"])
            self.assertFalse(os.path.exists(os.path.join(cpp_ws, ".hollowgit", "venv")))
            c_env = env_info["environments"][0]
            self.assertEqual(c_env["build_system"], "make")
            self.assertEqual(c_env["cpp_standard"], "C++17")
            self.assertEqual(c_env["standard_source"], "Makefile")
            self.assertEqual(c_env["dep_files"], ["Makefile"])

            # 3. CMake C++ repo extracts CMake minimum version and C++20 standard.
            cmake_req = venv_mgr.detect_c_cpp_requirements(
                cpp_ws,
                manifest={"files": [
                    {"path": "CMakeLists.txt", "class": "config", "role": "bootstrap", "language": "text", "is_binary": False},
                    {"path": "src/app.cpp", "class": "source", "role": "core", "language": "cpp", "is_binary": False},
                ]},
                clone_blobs={"CMakeLists.txt": b"cmake_minimum_required(VERSION 3.16)\nset(CMAKE_CXX_STANDARD 20)\n"},
            )
            self.assertEqual(cmake_req["build_system"], "cmake")
            self.assertEqual(cmake_req["required_cmake"], ">=3.16")
            self.assertEqual(cmake_req["cpp_standard"], "C++20")

            # 4. JS/TS repo detects only js_ts_jsx_tsx (no Python/C++), Node version, and packageManager.
            js_ws = os.path.join(tmp, "js_ws")
            os.makedirs(js_ws, exist_ok=True)
            js_manifest = {
                "files": [
                    {"path": "package.json", "class": "config", "role": "bootstrap", "language": "json", "is_binary": False},
                    {"path": "src/index.ts", "class": "source", "role": "entry", "language": "typescript", "is_binary": False},
                ],
            }
            js_blobs = {
                ".nvmrc": b"v20.11.0\n",
                "package.json": b'{"packageManager":"pnpm@9.0.0","engines":{"node":">=18.0.0"}}\n',
            }
            self.assertEqual(venv_mgr.detect_repo_languages(js_manifest, js_ws), ["js_ts_jsx_tsx"])
            self.assertEqual(venv_mgr.detect_node_requirement(js_ws, clone_blobs=js_blobs)["spec"], "20.11.0")
            self.assertEqual(venv_mgr.detect_js_package_manager(js_ws, manifest=js_manifest, clone_blobs=js_blobs), "pnpm")

            # 5. Hybrid C++ + Python repo activates both providers, ordered by primary source count.
            hybrid_manifest = {
                "files": [
                    {"path": "src/a.cpp", "class": "source", "role": "core", "language": "cpp", "is_binary": False},
                    {"path": "src/b.cpp", "class": "source", "role": "core", "language": "cpp", "is_binary": False},
                    {"path": "bindings/py.py", "class": "source", "role": "core", "language": "python", "is_binary": False},
                    {"path": "pyproject.toml", "class": "config", "role": "bootstrap", "language": "toml", "is_binary": False},
                ],
            }
            self.assertEqual(venv_mgr.detect_repo_languages(hybrid_manifest, tmp), ["c_cpp", "python"])

            # 6. README fallback for Node.js version + JS/Python install hints.
            readme_node = venv_mgr.detect_node_requirement(
                js_ws,
                readme_context={"summary": "Requires Node.js 18+ and npm.", "source_path": "README.md"},
            )
            self.assertEqual(readme_node["spec"], ">=18")
            self.assertEqual(readme_node["source"], "README.md")
            # Prose mentioning cluster "node 1" / "node 2" must NOT false-positive as a Node.js version.
            self.assertIsNone(
                venv_mgr.detect_node_requirement(
                    js_ws,
                    readme_context={"summary": "Replicates data from node 1 to node 2.", "source_path": "README.md"},
                )
            )
            self.assertIn("nvm install 20", venv_mgr.build_js_install_hint(node_ver=None, req_spec=">=20", ver_match=False, pm="npm", pm_ver=None, platform_name="linux"))
            self.assertIn("nvm use 18", venv_mgr.build_js_install_hint(node_ver="16.0.0", req_spec=">=18", ver_match=False, pm="npm", pm_ver="8.0.0", platform_name="linux"))
            self.assertIn("corepack enable", venv_mgr.build_js_install_hint(node_ver="20.0.0", req_spec=">=18", ver_match=True, pm="pnpm", pm_ver=None, platform_name="linux"))
            self.assertIn("python3-venv", venv_mgr.build_python_install_hint(missing_venv=True, platform_name="linux"))
            self.assertIn("uv python install >=3.11", venv_mgr.build_python_install_hint(required_python=">=3.11", has_uv=True, platform_name="linux"))

            # 7. Static Web (HTML / CSS only) repo gets a clean static_web card with no venv created.
            web_ws = os.path.join(tmp, "web_ws")
            os.makedirs(web_ws, exist_ok=True)
            web_manifest = {
                "files": [
                    {"path": "index.html", "class": "source", "role": "entry", "language": "html", "is_binary": False},
                    {"path": "styles.css", "class": "source", "role": "core", "language": "css", "is_binary": False},
                ],
            }
            web_env = venv_mgr.ensure_repo_env(web_ws, manifest=web_manifest)
            self.assertEqual(web_env["kind"], "static_web")
            self.assertEqual(web_env["languages"], ["static_web"])
            self.assertTrue(web_env["ready"])
            self.assertFalse(os.path.exists(os.path.join(web_ws, ".hollowgit", "venv")))
            self.assertEqual(web_env["environments"][0]["summary"], "No extra runtime required")

            # 8. Container config (.devcontainer/devcontainer.json, Dockerfile) is detected cleanly.
            dc_ws = os.path.join(tmp, "dc_ws")
            os.makedirs(os.path.join(dc_ws, ".devcontainer"), exist_ok=True)
            with open(os.path.join(dc_ws, ".devcontainer", "devcontainer.json"), "w", encoding="utf-8") as f:
                f.write("{}\n")
            with open(os.path.join(dc_ws, "Dockerfile"), "w", encoding="utf-8") as f:
                f.write("FROM ubuntu:24.04\n")
            dc_env = venv_mgr.ensure_repo_env(dc_ws, manifest=cpp_manifest, clone_blobs=cpp_blobs)
            self.assertIsNotNone(dc_env["container"])
            self.assertIn(".devcontainer/devcontainer.json", dc_env["container"]["files"])
            self.assertIn("Dockerfile", dc_env["container"]["files"])
            self.assertTrue(dc_env["container"]["has_devcontainer"])
            self.assertTrue(dc_env["container"]["has_dockerfile"])

            # 9. Targeted install_repo_deps respects --target so hybrid repos install the intended stack.
            empty_ws = os.path.join(tmp, "empty_ws")
            os.makedirs(empty_ws, exist_ok=True)
            py_no_deps = venv_mgr.install_repo_deps(empty_ws, consent=True, workspace_trust=True, target="python")
            self.assertTrue(py_no_deps["ok"])
            self.assertEqual(py_no_deps["code"], "no_deps")
            self.assertIn("requirements.txt", py_no_deps["message"])
            js_no_deps = venv_mgr.install_repo_deps(empty_ws, consent=True, workspace_trust=True, target="js_ts_jsx_tsx")
            self.assertTrue(js_no_deps["ok"])
            self.assertEqual(js_no_deps["code"], "no_deps")
            self.assertIn("package.json", js_no_deps["message"])


if __name__ == "__main__":
    unittest.main()
