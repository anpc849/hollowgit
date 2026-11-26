# HollowGit

> **Rebuild real open-source repositories by hand — task by task, in dependency-first order — so you keep your engineering intuition sharp in the AI era.**

HollowGit is an **open-source community project** (licensed under **GNU AGPL v3.0**) that turns any public GitHub repository into a structured, hands-on reconstruction curriculum inside VS Code or a local browser workbench.

Instead of passively reading generated summaries or letting AI autocomplete entire files for you, HollowGit reconstructs how senior engineers actually build a codebase: it analyses the repository's import dependency graph, git history, and AST structure, then guides you to type the codebase back into existence with inline Ghost Code, AST+closure verification, isolated virtual environments, and consent-gated local test milestones.

---

## Why HollowGit?

AI coding assistants make it effortless to generate code — and dangerously easy to lose touch with how real software systems are structured, wired together, and debugged from scratch.

Because HollowGit learns from public open-source repositories built by the global developer community, HollowGit itself is published as a free, open-source community tool under **AGPL-3.0-only** so future generations of developers can always practice real software engineering without paywalls or closed-source lock-in.

---

## Key Features

- **Dependency-First + Git-History Task Planning**: Computes a deterministic topological build order using tree-sitter import extraction, Tarjan strongly-connected-component (SCC) cycle breaking, git birth-history tie-breaking, and source-order AST splitting for large files (>400 lines).
- **Strict AST+Closure Verification**: Compares your code against the target repository via tree-sitter AST matching — ignoring whitespace, formatting, ordinary comments, and Python PEP 257 docstrings while strictly enforcing runtime code and pragma/linter directives (`# noqa`, `# type: ignore`, etc.).
- **Multi-Slice Prefix Validation**: Large files split into multiple tasks validate earlier slices by AST prefix, so typing later sections below never falsely regresses completed tasks.
- **Copilot-Style Inline Ghost Code & Hints**: Shows multi-line inline Ghost Code, auto-closed delimiter handling, compact typo hints with hover diffs, native CodeLens status banners, and Diagnostics directly in VS Code.
- **Automatic Per-Repo Environment Isolation**: Detects required Python versions (`.python-version`, `pyproject.toml`, `README.md`, etc.), creates an isolated `.hollowgit/venv` per practice project, configures VS Code's Python interpreter, and isolates Copilot while you are actively learning.
- **Consent-Gated Local Milestones**: Runs the target repository's real test suite locally inside your learner workspace only after explicit Workspace Trust and modal user approval.
- **Graduated Free-Edit Mode**: Upon reaching 100% completion, HollowGit automatically pauses strict AST regression checks and restores your normal editor settings so you can freely refactor and extend your finished project.
- **Optional Multi-Language Rolling LLM Teaching (Local LLM & BYOK)**: Runs 100% offline in deterministic mode with zero API calls, or enriches phases and task walkthroughs in 10 languages (`en`, `vi`, `zh`, `ja`, `ko`, `es`, `fr`, `de`, `pt`, `hi`) in fast **10-task rolling windows** (concurrent initial window + background prefetch) using **Ollama / LM Studio** (100% free local models) or your own API key (**OpenRouter**, **OpenAI**, **Google Gemini**, or any OpenAI-compatible endpoint).

---

## Architecture

HollowGit is designed to run **locally on your machine** (with an optional self-hostable HTTP planning server for classrooms, study groups, or teams):

- **`hollowgit/core/`** — Deterministic AST-only pipeline: git-blob manifest extraction (`manifest.py`, `gitio.py`), file classification (`classify.py`), tree-sitter parsers (`parsers.py`), dependency graph + Tarjan SCC ordering + file splitting (`plan.py`), hostile-manifest & plan validation (`validate.py`), per-repo virtualenv manager (`venv_mgr.py`), and streaming-capped milestone executor (`milestones.py`).
- **`hollowgit/server/`** — Local / self-hostable `aicore` HTTP server (`GET /health`, `POST /v1/plans`, `GET /v1/plans/<plan_id>`). Never clones repositories and never executes `git`. Includes SQLite content-keyed caching (`cache.py`), optional GitHub REST Trees verification (`github_verify.py`), and optional BYOK LLM phase/task teaching enrichment (`llm_teaching.py`).
- **`hollowgit/client/`** — Local client engine (`session.py`, `storage.py`, `url_check.py`, `bridge.py`): strict public GitHub URL validation, safe `--no-checkout` partial cloning, local plan hydration against `blob_oid`, hash-verified provisioning of non-authorable assets/configs, save-time AST/directive checking, downstream regression re-locking, and JSON CLI bridge for editors.
- **`hollowgit/workbench/`** — Self-contained local browser workbench (zero external CDN dependencies) for trying HollowGit directly in your browser.
- **`extension/`** — Pure CommonJS VS Code extension (zero runtime npm dependencies, compatible with VS Code, Cursor, Windsurf, VSCodium, and Remote-WSL).

---

## Quick Start

### Prerequisites

- Python `>= 3.11`
- `git`
- Node.js (only needed if packaging/testing the VS Code extension)
- Optional: [`uv`](https://docs.astral.sh/uv/) for fast per-repo Python version management

### 1. Install HollowGit Locally

```bash
git clone https://github.com/<your-org-or-user>/hollowgit.git
cd hollowgit

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Try the Local Web Workbench (1 Command)

```bash
hollowgit workbench
```

*(Or `python -m hollowgit workbench`.)*

This starts:
- Local `aicore` planning server on `http://127.0.0.1:8787`
- Interactive Web Workbench on `http://127.0.0.1:8788`

Open **http://127.0.0.1:8788** in your browser and click **Start Learning Session**:
1. Try **`sample:good`** (offline built-in sample, 7 tasks with directive checks and a runnable `unittest` milestone) or paste any public `https://github.com/<owner>/<repo>` URL.
2. Type code in the editor and press **`Ctrl+S` / Save & Check**.
3. Run consent-gated milestone tests when you reach a test task.

### 3. Optional: Enable Local LLM (Ollama) or BYOK Teaching Explanations

HollowGit defaults to **deterministic offline mode** (0 external LLM calls). To enable AI-written architecture walkthroughs and senior trade-off notes in your preferred language, choose either a free local model or a BYOK provider:

```bash
# Option A: 100% Free Local LLM with Ollama (no API key required)
export HOLLOWGIT_LLM_PROVIDER="ollama"
export HOLLOWGIT_LLM_MODEL="qwen2.5-coder:7b"

# Option B: BYOK with OpenRouter, OpenAI, or Google Gemini
export OPENROUTER_API_KEY="your-key-here"
# (or OPENAI_API_KEY / GEMINI_API_KEY; optional HOLLOWGIT_LLM_MODEL / HOLLOWGIT_LLM_BASE_URL)

hollowgit workbench --verify-github
```

You can also pass a local `.env` file via `--env-file path/to/your.env`. Never commit `.env` files to git.

### 4. Use the VS Code Extension (Local-First — Zero Server Needed)

1. Package the extension:
   ```bash
   npm --prefix extension install
   npm --prefix extension run package
   ```
2. Install the generated `.vsix` in VS Code (or launch an Extension Development Host with `--extensionDevelopmentPath=./extension`):
   ```bash
   code --install-extension extension/hollowgit-0.1.0.vsix --force
   ```
3. In VS Code Settings, set `hollowgit.pythonPath` to your virtualenv's Python binary (e.g. `<path-to-hollowgit>/.venv/bin/python`).
4. Click the **HollowGit** book icon in the Activity Bar (or run **`HollowGit: Open Repository`** from the Command Palette) and paste a public GitHub repository URL. By default, HollowGit runs **in-process (`hollowgit.serverUrl = "local"`)** with no background server required.
5. *(Optional)* Click the gear icon (**Settings**) in the HollowGit sidebar to select **Ollama / LM Studio** or enter a BYOK API key (stored securely in VS Code `SecretStorage`, never in workspace files).

### 5. CLI Usage

```bash
# Initialize and work directly in Local-First mode (no server needed!)
hollowgit start sample:good --workspace /tmp/hg-demo
hollowgit status --workspace /tmp/hg-demo
hollowgit show --workspace /tmp/hg-demo
hollowgit check --workspace /tmp/hg-demo

# Optional: run self-hosted HTTP server for classrooms / study groups
hollowgit server --port 8787
```

---

## Development & Verification

```bash
# Lint Python source & tests
ruff check hollowgit tests

# Run Python end-to-end & unit test suite
pytest -v

# Run VS Code extension unit tests
npm --prefix extension test

# Optional live smoke test against real GitHub & OpenRouter (requires network & OPENROUTER_API_KEY)
python tests/live_verify.py
```

---

## Acknowledgments & Reference Codebases

HollowGit's architecture was designed after an empirical study of four open-source (MIT-licensed) repository-analysis and tutorial-generation projects. We are grateful to their authors for sharing their work openly with the community:

1. [**PocketFlow-Tutorial-Codebase-Knowledge**](https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge) (MIT — Zachary Huang / The-Pocket)
   - Inspired HollowGit's staged pedagogical presentation (high-level phases → architectural relationships → step-by-step task walkthroughs), while empirically demonstrating why whole-repo LLM prompts without AST/import graphs or token budgets break down on larger repositories.
2. [**Codebase-to-Tutorial**](https://github.com/subhadeeproy3902/Codebase-to-Tutorial) (MIT — fork of PocketFlow-Tutorial-Codebase-Knowledge)
   - Served as our canonical empirical case study for detecting tool-generated documentation corpora (`Generated by ...` markers) and tracking mass directory rename chains (`output/* -> docs/*`) during git-history mining so generated files never pollute task ordering.
3. [**codeflow**](https://github.com/braedonsaunders/codeflow) (MIT — Braedon Saunders)
   - Inspired HollowGit's deterministic static-analysis backbone: upfront filtering of vendored/binary/lockfile trees before reading content, tree-sitter import/call-graph extraction, explicit parser provenance reporting, and honest degradation warnings.
4. [**gitdiagram**](https://github.com/ahmedkhaleel2004/gitdiagram) (MIT — Ahmed Khaleel)
   - Inspired HollowGit's bounded-context fair-share excerpt budgeting, evidence-grounded LLM output contracts with strict JSON validation and bounded single-step repair, deterministic compilation of structural outputs, and explicit prompt-injection framing for untrusted repository text.

HollowGit builds on these lessons with its own core focus: **interactive, AST-verified code reconstruction from scratch** using dependency-first topological ordering, git birth-history tie-breaking, Tarjan SCC cycle cuts, source-order AST file splitting, inline Ghost Code, and consent-gated local test milestones.

---

## Roadmap

See [todo.md](todo.md) for the current open-source community roadmap (including 10-task rolling pre-generation for large repositories, zero-server local-first mode, Ollama / OpenAI-compatible BYOK providers, and PyPI / VS Code Marketplace / Open VSX distribution).

---

## License

HollowGit is licensed under the **GNU Affero General Public License v3.0 (`AGPL-3.0-only`)** — see [LICENSE](LICENSE) for the full text.

We chose **AGPL-3.0** deliberately so that HollowGit remains **free, open, and community-owned**:
- Students, individual developers, educators, and engineers learning on their own machines can freely use, study, modify, and share HollowGit.
- Anyone who modifies HollowGit or hosts it as a network/SaaS service must release their complete corresponding source code under **AGPL-3.0** as well — preventing HollowGit from being absorbed into a closed-source commercial product.
