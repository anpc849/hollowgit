# HollowGit MVP

Reconstruct public repositories task by task in dependency-first order using **AST+closure** code matching, **directive checks**, **hash-verified provisioning** of non-authorable files, and **consent-gated local milestones**.

## Architecture

- **`hollowgit/core/`** — Deterministic AST-only pipeline (manifest extraction from git blobs only, canonical `hg-c14n-v1` hashing, dependency graph + Tarjan SCC cuts, source-order file splitting, hostile-manifest & plan validation, streaming-capped milestone executor).
- **`hollowgit/server/`** — Stateless `aicore` HTTP server (`GET /health`, `POST /v1/plans` with gzip, `GET /v1/plans/<plan_id>`). Never clones repositories and never runs `git`. Includes SQLite content-keyed caching, optional GitHub Layer-3 verification, and optional OpenRouter LLM phase/teaching enrichment (from client-uploaded bounded excerpts, with provisional token/call gates, 1-step repair, and deterministic fallback).
- **`hollowgit/client/`** — Local client engine (strict public GitHub URL validation, safe `--no-checkout` cloning with `core.autocrlf=false`, local plan hydration & verification against `blob_oid`, provisioning materialisation, save-time AST/directive checking, regression re-locking of downstream tasks, and JSON CLI bridge for editors).
- **`hollowgit/workbench/`** — Self-contained interactive local browser workbench (no external CDN dependencies) that talks to the `aicore` server over HTTP and reads/writes real files in your learner workspace.
- **`extension/`** — VS Code extension MVP (pure CommonJS JS, zero build step): Activity Bar Roadmap TreeView, Task Webview panel, `onDidSaveTextDocument` AST/directive check + regression re-lock, and Workspace Trust + modal consent gate for milestones.

---

## Quick Start: Test-Drive the MVP in 1 Command

Use the project virtualenv (`prototype/.venv-hollowgit-proto`, where `hollowgit` is installed in editable mode):

```bash
prototype/.venv-hollowgit-proto/bin/hollowgit workbench
```

*(Or equivalently: `prototype/.venv-hollowgit-proto/bin/python -m hollowgit workbench`.)*

This automatically starts:
- `aicore` planning server on `http://127.0.0.1:8787`
- Interactive Web Workbench on `http://127.0.0.1:8788`

Open **http://127.0.0.1:8788** in your browser and click **Start Learning Session**:
1. Pick **`sample:good`** (offline, 7 tasks, includes Python directive comments and a runnable `unittest` milestone) or any local repo / public `https://github.com/<owner>/<repo>` URL.
2. In the editor, try:
   - Typing code (or clicking **Fill Target (Test Helper)**) and pressing **`Ctrl+S` / Save & Check**.
   - On `sampletool/util.py`: deleting `# noqa: E501` triggers `DIRECTIVE_MISMATCH`, while adding an ordinary comment, trailing comma, or CRLF passes AST+directive checks.
   - On `tests/test_core.py` (milestone task): code checks pass first, then click **Run Milestone Tests...** to approve the consent & workspace-trust modal and run the real local `unittest` suite.
   - After completing tasks, breaking `sampletool/core.py` and saving triggers regression detection and automatically re-locks downstream dependent tasks.

### Optional: Enable OpenRouter LLM Teaching

The server defaults to deterministic mode (0 external API calls). To test live OpenRouter teaching prose, export `OPENROUTER_KEY` or `OPENROUTER_API_KEY` (and optionally `OPENROUTER_MODEL`) before starting:

```bash
set -a; source openrouter_key.env; set +a
prototype/.venv-hollowgit-proto/bin/hollowgit workbench
```

### Optional: Run Server & CLI Separately

```bash
# Terminal 1: start stateless aicore server
prototype/.venv-hollowgit-proto/bin/hollowgit server --port 8787

# Terminal 2: initialize & work from CLI
prototype/.venv-hollowgit-proto/bin/hollowgit start sample:good --workspace /tmp/hg-demo
prototype/.venv-hollowgit-proto/bin/hollowgit status --workspace /tmp/hg-demo
prototype/.venv-hollowgit-proto/bin/hollowgit show --workspace /tmp/hg-demo
prototype/.venv-hollowgit-proto/bin/hollowgit check --workspace /tmp/hg-demo
```

### VS Code Extension (Install `.vsix` or Development Host)

1. Package (or use the pre-built `extension/hollowgit-0.1.0.vsix`):
   ```bash
   npm --prefix extension run package
   ```
2. Install in VS Code (`code --install-extension extension/hollowgit-0.1.0.vsix`) or launch with `--extensionDevelopmentPath=/path/to/hollowgit/extension`.
3. Start the `aicore` server (`prototype/.venv-hollowgit-proto/bin/hollowgit server --port 8787`).
4. Set `hollowgit.pythonPath` in VS Code Settings to `/path/to/hollowgit/prototype/.venv-hollowgit-proto/bin/python`.
5. Open an empty learner folder and run **`HollowGit: Open Repository`** from the Command Palette.

---

## Verification & Automated Tests

```bash
# Lint Python MVP + tests
prototype/.venv-hollowgit-proto/bin/ruff check hollowgit tests

# Python MVP end-to-end test suite (pytest or unittest)
prototype/.venv-hollowgit-proto/bin/pytest -v

# Live GitHub + OpenRouter end-to-end verification (requires network & openrouter_key.env)
prototype/.venv-hollowgit-proto/bin/python tests/live_verify.py

# VS Code extension automated tests
npm --prefix extension test

# Existing prototype verification runners
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_pocketflow.py
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_milestones.py
```
