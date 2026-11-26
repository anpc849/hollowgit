# HollowGit — Open-Source Community Roadmap (`todo.md`)

Actionable engineering roadmap for evolving HollowGit into a polished, **local-first, community-owned open-source project** (`AGPL-3.0-only`) that anyone can install and run for free on their own machine.

---

## 1. Remove Static LLM Gates & Implement Rolling Pre-Generation (10-Task Sliding Window)

### Context / Problem
In `hollowgit/server/llm_teaching.py`, `OpenRouterEnricher.enrich_plan` currently attempts to enrich **all** tasks synchronously during `POST /v1/plans` under fixed gates (`MAX_WALL_S = 120.0`, `MAX_CALLS = 16`, `BATCH_SIZE = 5`) and a single upfront `max_total_bytes = 240_000` excerpt upload (`hollowgit/core/manifest.py`).
On large repositories such as `claude-code-from-scratch` (152 tasks), synchronous sequential calls hit the 120s wall-clock gate after 5 batches (25 tasks), leaving tasks 26..152 at deterministic English fallback (`confidence.teaching = 0.0`), while later files also miss excerpts due to the single-request 240 KB cap.

Even in a local BYOK open-source setup, rolling pre-generation is critical: it makes opening a large repository fast (~4–6 seconds instead of 2+ minutes) and avoids wasting the learner's own LLM API credits on tasks they haven't reached yet.

### Tasks
- [ ] **1.1 Initial window on plan creation (`POST /v1/plans`)**:
  - Enrich only: (a) `README.md` (`readme_context`), (b) `phases` labels/summaries, and (c) the **first `PREGEN_WINDOW = 10` tasks** (2 batches of 5 tasks, executed concurrently via `ThreadPoolExecutor(max_workers=2)` to cut initial latency to ~4–6 seconds).
  - Mark tasks `1..10` with `teaching_enriched: True` and remaining tasks `11..N` with `teaching_enriched: False` (pending rolling enrichment).
- [ ] **1.2 On-demand batch enrichment (`POST /v1/plans/enrich-batch` & local direct call)**:
  - Accept `{ plan_id, repo, manifest_hash, language_llm, readme_context, tasks: [...], excerpts: { path: text } }` for a specific window of task IDs (e.g. tasks `11..20`).
  - Upload/pass full bounded excerpts (up to 32 KB/file) **only for the files referenced by that 10-task batch**, completely eliminating the 240 KB whole-repo excerpt starvation on 150+ task repos.
  - Replace the whole-repo `MAX_CALLS = 16` and `MAX_WALL_S = 120.0` ceiling with per-batch timeouts (`30s` per batch call, max 10 tasks per batch).
  - Persist merged enriched batches back into the local SQLite cache (`PlanCache`) so re-opening the repo or revisiting tasks never re-spends LLM tokens.
- [ ] **1.3 Background sliding-window prefetch in Client & VS Code Extension**:
  - In `hollowgit/client/session.py` (`enrich_next_session_window(workspace_dir, window_size=10)`) and `extension/src/extension.js`:
  - Whenever the learner passes or selects a task and fewer than `PREFETCH_THRESHOLD = 4` enriched tasks remain ahead of `active_task_id`, trigger an asynchronous background batch enrichment for the next 10 unenriched tasks.
  - Merge the returned teaching prose (`title`, `goal`, `why_here`, `walkthrough`, `senior_tradeoffs`, `confidence.teaching`) into local `.hollowgit/plan.json` and refresh the sidebar without interrupting the editor.

---

## 2. Local-First Zero-Server Mode & Flexible BYOK / Local LLM Support

### Context / Problem
Today, users must manually start a local HTTP server (`hollowgit server --port 8787`) before opening a repo in VS Code, and LLM enrichment is wired specifically to OpenRouter via an environment variable. For an open-source desktop learning tool, the out-of-the-box experience should work immediately with zero server setup and support both free local models (Ollama/LM Studio) and any BYOK API provider.

### Tasks
- [ ] **2.1 Direct local planning mode (no mandatory background server)**:
  - Allow `hollowgit/client/session.py` and the VS Code extension bridge to invoke `hollowgit.core.plan` + local SQLite cache + local LLM enricher directly in-process when `hollowgit.serverUrl` is empty or set to `"local"`.
  - Keep `hollowgit server` intact as an optional self-hostable HTTP server for classrooms, university labs, coding clubs, or teams sharing a local cache.
- [ ] **2.2 Provider-agnostic OpenAI-compatible LLM adapter (BYOK & Local Models)**:
  - Generalize `hollowgit/server/llm_teaching.py` (`OpenRouterEnricher`) to support configurable `base_url`, `api_key`, and `model`:
    - **Local LLMs (100% free & offline)**: Ollama (`http://localhost:11434/v1`), LM Studio, vLLM.
    - **BYOK Cloud APIs**: OpenRouter, OpenAI, Google Gemini (OpenAI-compatible endpoint), Anthropic-compatible gateways.
  - Store optional user API keys securely in VS Code `context.secrets` (`SecretStorage`) via the HollowGit Settings panel instead of requiring manual shell exports.
- [ ] **2.3 Clean internal separation of hydration helper**:
  - Move `hydrate_plan_from_clone` out of `hollowgit/core/plan.py` into `hollowgit/core/hydrate.py` to keep planning and local hydration cleanly decoupled and easier for community contributors to navigate.

---

## 3. Repository Cleanup & Public GitHub Release Preparation

### Tasks
- [ ] **3.1 Remove historical `prototype/` files & migrate local dev virtualenv**:
  - Confirm with maintainers and remove historical `prototype/` source scripts (`git rm -r prototype/`) while migrating the local development virtualenv to a standard `.venv/` at repository root.
  - Update remaining docstrings referencing `prototype/` (`hollowgit/core/parsers.py`, `tests/live_verify.py`).
- [ ] **3.2 Community health files & GitHub Actions CI**:
  - Add `CONTRIBUTING.md` (how to run tests, code style, adding new language parsers, opening PRs).
  - Add `.github/workflows/ci.yml` running `ruff check hollowgit tests`, `pytest -v`, and `npm --prefix extension test` on every PR and push.
  - Add GitHub Issue templates (Bug Report, Feature Request, New Language Support) and Pull Request template.
- [ ] **3.3 Clean branch & release prep**:
  - Merge `mvp/hollowgit-product` into `main`, verify `git log` / author metadata, and tag `v0.1.0` upon public GitHub release.

---

## 4. Open-Source Distribution (PyPI, VS Code Marketplace, Open VSX)

### Tasks
- [ ] **4.1 PyPI packaging (`pip install hollowgit` / `uvx hollowgit`)**:
  - Finalize `pyproject.toml` metadata (`authors`, `urls`, `classifiers`, `keywords`, `license = "AGPL-3.0-only"`) and publish releases via GitHub Actions trusted publishing.
- [ ] **4.2 VS Code Marketplace & Open VSX publication**:
  - Add extension icon, screenshots/GIFs, repository URL, and automated `.vsix` publishing to both VS Code Marketplace and Open VSX (for Cursor, Windsurf, VSCodium).
  - Auto-discover `hollowgit` in PATH / `uvx` / `.venv` so new users rarely need to configure `hollowgit.pythonPath` manually.

---

## 5. Deferred Pedagogical, Multi-Language & UX Polish

- [ ] **5.1 Senior task ordering refinement (`hollowgit/core/plan.py`)**:
  - Refine phase/role assignment for empty `tests/__init__.py` or test-only package markers so they appear at the start of the `Test` phase rather than `Bootstrap` unless imported earlier.
- [ ] **5.2 Optional `uv` managed-Python preference for GUI / stdlib-heavy repos**:
  - In `hollowgit/core/venv_mgr.py`, optionally allow `uv venv --python-preference only-managed` when a repo's `readme_context.prerequisites` mentions `tkinter` on Linux/WSL hosts where `/usr/bin/python3` lacks `python3-tk`.
- [ ] **5.3 Expand language coverage (community contributions)**:
  - Add full AST normalization, import resolution, and directive checks for Go, Rust, Java, and C/C++ via tree-sitter grammars.
