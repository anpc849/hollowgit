# HollowGit — Next Tasks & Commercial Production Roadmap (`todo.md`)

Actionable engineering roadmap for scaling HollowGit from local MVP (`mvp/hollowgit-product`, commit `6b69e2f`) to the commercial SaaS product (\$5–\$10/month Unlimited tier backed by Rolling Pre-Generation, Shared Cache, Supabase, and Cloudflare).

---

## 1. Remove Static LLM Gates & Implement Rolling Pre-Generation (10-Task Sliding Window)

### Context / Problem
In `hollowgit/server/llm_teaching.py`, `OpenRouterEnricher.enrich_plan` currently attempts to enrich **all** tasks synchronously during `POST /v1/plans` under fixed gates (`MAX_WALL_S = 120.0`, `MAX_CALLS = 16`, `BATCH_SIZE = 5`) and a single upfront `max_total_bytes = 240_000` excerpt upload (`hollowgit/core/manifest.py`).
On large repositories such as `claude-code-from-scratch` (152 tasks), synchronous sequential calls hit the 120s wall-clock gate after 5 batches (25 tasks), leaving tasks 26..152 at deterministic English fallback (`confidence.teaching = 0.0`), while later files also miss excerpts due to the single-request 240 KB cap.

### Tasks
- [ ] **1.1 Initial window on `POST /v1/plans`**:
  - Enrich only: (a) `README.md` (`readme_context`), (b) `phases` labels/summaries, and (c) the **first `PREGEN_WINDOW = 10` tasks** (2 batches of 5 tasks, executed concurrently via `ThreadPoolExecutor(max_workers=2)` to cut initial plan latency to ~4–6 seconds).
  - Mark tasks `1..10` with `teaching_enriched: True` and remaining tasks `11..N` with `teaching_enriched: False` (pending rolling enrichment).
- [ ] **1.2 On-demand batch enrichment endpoint (`POST /v1/plans/enrich-batch`)**:
  - Accept `{ plan_id, repo, manifest_hash, language_llm, readme_context, tasks: [...], excerpts: { path: text } }` for a specific window of task IDs (e.g. tasks `11..20`).
  - Client uploads full bounded excerpts (up to 32 KB/file) **only for the files referenced by that 10-task batch**, completely eliminating the 240 KB whole-repo excerpt starvation on 150+ task repos.
  - Remove the whole-repo `MAX_CALLS = 16` and `MAX_WALL_S = 120.0` ceiling in favor of per-batch timeouts (`30s` per batch call, max 10 tasks per request).
- [ ] **1.3 Background sliding-window prefetch in Client & VS Code Extension**:
  - In `hollowgit/client/session.py` (`enrich_next_session_window(workspace_dir, window_size=10)`) and `extension/src/extension.js`:
  - Whenever the learner passes a task (or selects a task) and fewer than `PREFETCH_THRESHOLD = 4` enriched tasks remain ahead of `active_task_id`, trigger an asynchronous background `enrich-batch` call for the next 10 unenriched tasks.
  - Merge the returned teaching prose (`title`, `goal`, `why_here`, `walkthrough`, `senior_tradeoffs`, `confidence.teaching`) into local `.hollowgit/plan.json` and refresh the sidebar without interrupting the editor.

---

## 2. Client / Server IP Boundary Split (Protect Proprietary Planning & Teaching IP)

### Context / Problem
Currently `hollowgit/core/` and `hollowgit/server/` sit in the same package as `hollowgit/client/`. Notice `hollowgit/client/session.py` imports `hydrate_plan_from_clone` from `hollowgit/core/plan.py`. In production, `.vsix` extensions can be unzipped by users, so proprietary planning and LLM logic must never be shipped inside the client bundle.

### Tasks
- [ ] **2.1 Extract client-side plan hydration out of `hollowgit/core/plan.py`**:
  - Move `hydrate_plan_from_clone` into a client-safe module (`hollowgit/core/hydrate.py` or `hollowgit/client/hydrate.py`).
  - Verify `hollowgit/client/` and client-side `hollowgit/core/` modules (`classify.py`, `gitio.py`, `manifest.py`, `milestones.py`, `parsers.py`, `validate.py`, `venv_mgr.py`, `hydrate.py`) have **zero imports** from `hollowgit/core/plan.py` or `hollowgit/server/`.
- [ ] **2.2 Separate client vs server packaging targets**:
  - Keep `hollowgit/core/plan.py` (dependency DAG + git birth-history topological ordering, Tarjan SCC condensation, >400-line AST splitting & `E_DEFUSE` forward-ref defusing) and `hollowgit/server/` (`app.py`, `llm_teaching.py`, `cache.py`, `github_verify.py`) strictly in the server deployment package.
  - Package only the client bridge + AST/manifest/venv modules with the VS Code extension.

---

## 3. Shared Multi-Tenant Cache (Supabase Postgres Index + Cloudflare R2)

### Context / Problem
`hollowgit/server/cache.py` currently stores full `plan_json` blobs in a local SQLite file (`PlanCache`). In production, storing 50–150 KB JSON blobs directly in Supabase Free Postgres would exhaust the 500 MB database limit after ~5,000 plans, whereas Cloudflare R2 provides 10 GB free storage (~250,000 compressed plans) with \$0 egress.

### Tasks
- [ ] **3.1 Storage-agnostic `PlanCacheBackend` interface**:
  - Keep `SqlitePlanCache` as the zero-config default for local development and unit tests.
  - Implement `CloudPlanCache` using **Supabase Postgres** for lightweight metadata lookup (`plan_cache_index` table, ~200 bytes/row) and **Cloudflare R2** (S3-compatible API) for storing compressed `plans/<plan_id>/<teaching_mode>.json.gz` objects.
- [ ] **3.2 Partial / incremental batch cache merging**:
  - When User A enriches batches `1..10` and `11..20` of a repo in language `vi`, persist the merged enriched tasks back to the shared cache entry (`enriched_task_ids` / `enriched_count`) so User B opening the same `(repo_id, head_sha, manifest_hash, planner_version, language_llm)` gets an instant cache hit at **\$0.00 LLM cost**.

---

## 4. Supabase Setup (Authentication, Free Plan Quota, Subscriptions, & Fair-Use Guardrails)

### Tasks
- [ ] **4.1 Supabase Auth for VS Code Extension**:
  - Add sign-in / account status in the HollowGit Settings panel (`Sign in with GitHub / Google`).
  - Handle OAuth callback via VS Code URI handler (`vscode://hollowgit.hollowgit/auth-callback`), storing the session JWT securely in VS Code `context.secrets` (`SecretStorage`) and forwarding `Authorization: Bearer <token>` on `/v1/plans` and `/v1/plans/enrich-batch`.
- [ ] **4.2 Free Plan vs. Pro Plan (Unlimited Repos, Capped Task Quota on Free Tier)**:
  - **Core product rule**: Free users can open and initialize **unlimited repositories** (no repo count limit so they can freely explore and try HollowGit on any repo), **but are capped on the number of LLM-enriched tasks generated** (e.g., a global Free quota of `FREE_TASK_QUOTA = 15` or `20` tasks total, or only the first `N` tasks per session within their free task allowance).
  - When a Free user completes their unlocked tasks and reaches a locked task (or triggers `enrich-batch` beyond their free task quota), the server returns a structured `402 / quota_exceeded` response (`{ error: "free_task_quota_reached", unlocked_tasks, free_quota_limit, upgrade_url }`).
  - In the VS Code Sidebar & Editor: display a clear, non-destructive **"Unlock All Tasks — Upgrade to Pro"** call-to-action card when the learner hits a locked task, allowing them to subscribe and immediately resume from that exact task without losing local progress.
- [ ] **4.3 Minimal Supabase Postgres schema (Free-tier optimized, <200 bytes/row)**:
  - `profiles`: `user_id (uuid PK)`, `email`, `plan_tier ('free' | 'pro')`, `free_tasks_used int DEFAULT 0`, `free_tasks_limit int DEFAULT 20`, `subscription_status`, `current_period_end`, `created_at`.
  - `daily_usage`: `(user_id, usage_date)` composite PK, `new_repos_count int`, `enriched_tasks_count int` — enforces fair-use anti-bot guardrails on the Pro Unlimited tier (e.g. max 20 new repository initializations/day/user and 300 newly generated tasks/day/user).
  - `plan_cache_index`: `(plan_id, teaching_mode)` composite PK, `repo_id`, `head_sha`, `manifest_hash`, `planner_version`, `r2_object_key`, `total_tasks`, `enriched_tasks`, `updated_at`.
- [ ] **4.4 Billing webhook integration (Stripe / LemonSqueezy / Paddle)**:
  - Webhook endpoint (`POST /v1/billing/webhook`) verifying provider signature and updating `profiles.plan_tier` and `subscription_status` for the \$5/month Early-Bird, \$10/month Pro Unlimited, and Annual plans.
- [ ] **4.5 Supabase Free-tier keep-alive**:
  - Add a daily scheduled ping (`SELECT 1` via Cloudflare Cron Trigger) so the Supabase Free project never auto-pauses during low-traffic periods.

---

## 5. Cloudflare & Production Server Deployment

### Tasks
- [ ] **5.1 Cloudflare R2 & Edge configuration**:
  - Create R2 bucket `hollowgit-plans` for compressed plan storage.
  - Configure Cloudflare proxy, SSL, WAF rules, and per-IP rate limiting in front of the API domain.
- [ ] **5.2 Production Python API container**:
  - Add production `Dockerfile` and multi-worker ASGI/WSGI or threaded server entrypoint for `hollowgit.server`.
  - Configure required environment variables (names only): `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `OPENROUTER_KEY`, `GITHUB_TOKEN`, `BILLING_WEBHOOK_SECRET`.

---

## 6. Deferred Pedagogical & UX Polish

- [ ] **6.1 Senior task ordering refinement (`hollowgit/core/plan.py`)**:
  - Refine phase/role assignment for empty `tests/__init__.py` or test-only package markers so they appear at the start of the `Test` phase rather than `Bootstrap` unless imported earlier.
- [ ] **6.2 Optional `uv` managed-Python preference for GUI / stdlib-heavy repos**:
  - In `hollowgit/core/venv_mgr.py`, optionally allow `uv venv --python-preference only-managed` when a repo's `readme_context.prerequisites` mentions `tkinter` on Linux/WSL hosts where `/usr/bin/python3` lacks `python3-tk`.
