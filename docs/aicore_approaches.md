# aicore: how the reference repos analyse code, and how git history can recover build order

Investigation date: 2026-11-13. All four reference repos were read in place (read-only),
under `repo_reference/`. Git commands used were read-only (`log`, `show`, `diff`, `rev-list`,
`ls-tree`, `cat-file`), always with `--no-optional-locks`; no checkout, fetch,
reset or gc was run. Line numbers are from the checked-out revisions and may shift later;
function/class names are the stable references.

Test-data revisions:

| Repo | HEAD | Commits | Tracked files |
|---|---|---|---|
| PocketFlow-Tutorial-Codebase-Knowledge | `05b24cb` (2026-05-30) | 151 | 207 |
| Codebase-to-Tutorial | `c238dba` (2025-05-02) | 103 | 197 |
| codeflow | `b70af01` (2026-10-20) | 223 | 178 |
| gitdiagram | `1f4e195` (2026-11-11) | 806 | 925 |

---

## 1. Summary and recommendation

There are four genuinely different answers in the reference set, not four variants of one:

1. **Whole-repo, LLM-only, file-level** (PocketFlow, Codebase-to-Tutorial): concatenate every
   included file, ask an LLM for "abstractions", then relationships, then chapter order, then
   write one tutorial chapter per abstraction. No AST, no import graph, no token budget, no
   git history.
2. **Deterministic static analysis, no LLM** (codeflow): one recursive tree request, per-file
   parse with tree-sitter/Babel/acorn and a regex fallback, build a file + function dependency
   graph, layer guess from paths, blast radius, health score. Git history is used only for
   per-file churn (commit count) and "ownership" (recent authors), via the GitHub API.
3. **Bounded-context, two-stage LLM with schema validation** (gitdiagram): rank and read at
   most 12 files (plus 28 reference-only files), build a deterministic "SOURCE INDEX" of
   imports, ask for an evidence-backed architecture explanation, then a JSON graph, validate
   paths/edges/schema, retry with feedback. No git history at all.
4. **Nothing in the set recovers file-creation order or intra-file implementation order from
   git.** That capability has to be built for aicore; section 3 and 4 are the investigation.

### Recommendation table

| Capability aicore needs | Adopt | Source | Why |
|---|---|---|---|
| File acquisition | Local full clone when history matters; GitHub tree API as fallback | codeflow `scanTree`, gitdiagram `getFileTree` | One recursive request + early excludes beats recursive Contents API crawling |
| Filtering | Extension/binary/dir excludes **before** reading, plus project `.gitignore` | codeflow `shouldExcludeFile`, `collect.js`; PocketFlow `crawl_local_files` | Avoids paying for vendored trees (codeflow: 51 vendor files, 38 MB, one commit) |
| Context budgeting | Hard caps + fair-share excerpting + a source index | gitdiagram `repository-context.ts`, `source-context.ts` | Only reference implementation that survives large repos without silent truncation |
| Code structure | Import graph from real parses, with explicit provenance | codeflow `extractCallGraphImportMap`, `Parser.getParserProvenance`; gitdiagram `source-references.ts` | Deterministic, cheap, and honest about regex fallback |
| LLM output contract | JSON schema (zod) + path/symbol validation + bounded repair | gitdiagram `graph-planner.ts`, `graph.ts` | 89–96% valid on first attempt in measured runs; repairs only structural errors |
| Evidence | Every relation cites a real file the model was shown | gitdiagram `edge-evidence.ts`, SOURCE INDEX | Catches 1.4–2.0% bogus citations and makes the output auditable |
| Teaching structure | Staged abstraction → relationship → order → chapter pipeline | PocketFlow `flow.py`, `nodes.py` | Good pedagogy, but only as an output layer, not as the analysis engine |
| File order | **Git first-add + rename graph + dependency graph**, not either alone | Section 3 | Creation order is a coin flip against import direction (47% consistency measured) |
| Intra-file order | AST topological order first; diff replay where the file grew incrementally; LLM only to narrate/resolve | Section 4 | 57–60% of Python-repo files were born whole (≥100 lines in first commit) |
| Cost control | Pre-flight estimate, input-token gate, per-stage usage audit | gitdiagram `cost-estimate.ts`, `stream/route.ts` | Production-proven: ~$0.005 and 8.3 s median per diagram |
| Verification | Deterministic renderer from structured data | gitdiagram `compileDiagramGraph` | Never ask an LLM for Mermaid/HTML syntax when it can be compiled |

**Recommended core design (detail in section 5):** a deterministic history + dependency core
that emits a *plan* with confidence, plus a bounded LLM "teaching layer" that names phases,
writes rationale, and resolves ambiguous ordering. Do **not** copy PocketFlow's whole-repo
prompt or LLM-only chapter order; do **not** copy gitdiagram's no-history assumption.

---

## 2. Per-approach / per-repo analysis

### 2.1 PocketFlow-Tutorial-Codebase-Knowledge — whole-repo LLM pipeline (no history)

Files: `main.py` (111 lines), `flow.py` (33), `nodes.py` (880), `utils/crawl_github_files.py`
(383), `utils/crawl_local_files.py` (146), `utils/call_llm.py` (185).

**Fetch / crawl.**
`FetchRepo` (`nodes.py:22`) chooses between `crawl_github_files` and `crawl_local_files`.

- GitHub path: recursive GitHub **Contents API** (`/repos/{o}/{r}/contents/{path}`), not the
  tree API (`crawl_github_files.py:214`). One HTTP request per directory and one download per
  file; `download_url` first, base64 contents endpoint as fallback. Includes/excludes are
  `fnmatch` on file name for include and on full path for exclude
  (`should_include_file`, line 45), plus a size cap. Directories are pruned only if they match
  an exclude pattern (line 321). There is no git clone for HTTPS URLs; SSH/`.git` URLs are
  cloned in full to a temp dir (line 70) and walked with `os.walk`.
- Local path: `crawl_local_files` walks with `os.walk`, loads `.gitignore` through `pathspec`
  (line 30) and prunes excluded directories before reading.
- Defaults: code-ish extensions and `*.md`/`*.rst`/Dockerfile/Makefile/yaml; excludes tests,
  docs, examples, build, vendor-ish and `.git`/`.github` (`main.py:10-36`). Per-file cap is
  100 KB by default (`main.py:52`), even though the crawler's own default is 1 MB.

**Filtering / chunking / structure.** There is **no chunking and no token budget**. Every
included file is concatenated into one string with `--- File Index {i}: {path} ---` headers
(`nodes.py:93-103`) and sent whole to the model for abstraction identification. No AST, no
import graph, no language detection. Order is whatever `os.walk` / API order produced.

**What goes to the LLM and what the prompts ask.**

| Node | Prompt content | Asked for |
|---|---|---|
| `IdentifyAbstractions` (`nodes.py:84`) | Full concatenated repo + numbered file list | 5–10 "core abstractions", each `name`, beginner `description` (~100 words), `file_indices` |
| `AnalyzeRelationships` (`nodes.py:240`) | Abstraction list + only the files referenced by abstractions | One-sentence project `summary` + `relationships` (`from`, `to`, `label`), every abstraction must appear at least once |
| `OrderChapters` (`nodes.py:410`) | Abstraction names + summary + relationships | Ordered list of abstraction indices, "foundational/user-facing first, lower-level later" |
| `WriteChapters` (`nodes.py:537`) | Chapter concept, full chapter list, **all previously written chapters verbatim**, relevant file contents | Beginner Markdown chapter, code blocks <10 lines, Mermaid sequence diagram, file references, links to other chapters |
| `CombineTutorial` (`nodes.py:753`) | No LLM | Deterministic Mermaid flowchart, `index.md`, chapter files |

The chapter prompt is strict about output shape (headings, links, diagrams) but the model
chooses the technical depth. `WriteChapters` is a `BatchNode`; it accumulates
`self.chapters_written_so_far` (`nodes.py:551`, `741`) so chapter N sees the full text of
chapters 1..N-1.

**Validation / structure.** Each LLM answer is parsed by string surgery:
`response.split("```yaml")[1].split("```")[0]` then `yaml.safe_load`
(`nodes.py:179`, `350`, `492`). Then manual checks: top-level type, required keys, string
types, index bounds, duplicate indices, and that every abstraction appears in the order list
(`nodes.py:498-527`). Failures raise; PocketFlow retries the node 5 times with 20 s waits
(`flow.py:17-21`). There is no JSON Schema/zod, no repair prompt, and no fallback if the model
omits the fence (an `IndexError`, not a useful error). Chapter output is only checked for a
leading `# Chapter N`; the heading is replaced or prepended if missing (`nodes.py:728-738`).

**Cost / token handling.** None. No token counting, no truncation, no summarisation of previous
chapters, no per-call budget. A repo with 100 files × 100 KB can exceed any context window and
the failure is an API error. Every chapter call grows with the full text of prior chapters, so
prompt size is roughly quadratic in chapter count. The only cost control is a prompt-keyed
JSON cache (`call_llm.py:26,128-158`) and file logging of every prompt/response.

**Failure modes.** Context overflow; model invents file indices; abstractions omit important
files; chapter order can put a low-level helper first; no evidence for relationships; YAML
fence missing; retries repeat the same oversized prompt; `BatchNode` concurrency interacting
with the shared `chapters_written_so_far` list is **unverified** (pocketflow is not installed
here, so the batch scheduling semantics could not be checked).

**Uses git history?** Only `git.Repo.clone_from` for SSH URLs (`crawl_github_files.py:70`).
No log, no blame, no commit data.

**Reusable ideas.** The staged decomposition is good pedagogy: concepts first, then
relationships, then an order, then prose. Numbered file handles (`idx # path`) are a simple way
to keep the model's references checkable. Passing prior chapter text gives continuity. The
output layout (`index.md` + `NN_name.md` + Mermaid overview) is a reasonable deliverable shape.

**Don't reuse.** Whole-repo prompt, LLM-only ordering, YAML-by-string-slicing, unbounded
previous-chapter context.

### 2.2 Codebase-to-Tutorial — the same pipeline, a useful history cautionary tale

This repo is a fork/snapshot of PocketFlow's project (shared root commit `41ecb66`). Its HEAD
`c238dba` is an ancestor of PocketFlow's HEAD `05b24cb`; PocketFlow is 48 commits ahead. The
working trees differ only slightly:

- default include/exclude patterns were edited (`main.py:10-36`; e.g. `Dockerfile` vs
  `*Dockerfile`, extra duplicate `docs/*` entries);
- a `--max-abstractions` flag was added (`main.py:44`, `nodes.py:89`);
- chapter calls drop the per-retry cache flag (`nodes.py:489`, `724`);
- no `use_cache` plumbing through `WriteChapters`.

Mechanism, prompts, validation, cost behaviour and git usage are otherwise identical to 2.1.
It is still worth including because its history is a clean example of why naive first-add
mining fails:

- 197 tracked files, of which **179 are under `docs/` and 157 contain the marker
  "Generated by [AI Codebase Knowledge Builder]"** — i.e. 91% of the repo is generated output
  from running the tool on other projects, not source.
- Commit `e62ee2c` ("init push", 2025-04-04) adds **158 files**, 157 of them under `output/`.
  A later rename moves `output/*` to `docs/*` (162 rename events in total, `-M`).
- 88% of current files trace their origin to the first 3 add-commits. File order from history
  would say "the docs chapters are the product"; the actual product is `nodes.py`,
  `crawl_github_files.py`, etc.

This is the canonical "vendored/generated data dominates the repo" case for section 3.

### 2.3 codeflow — deterministic static analysis, no LLM at all

This is the opposite end of the design space. There is no model call anywhere in the analysis
path. The whole engine lives in a single `index.html` (18,443 lines) inside marked blocks and
is reused by a Node CLI and a GitHub Action.

**Fetch.**
`GitHub.scan` (`index.html:3742`) tries `GitHub.scanTree` first: one request to
`/repos/{o}/{r}` for the default branch, then one recursive `/git/trees/{branch}?recursive=1`
(`index.html:3691`). It filters blobs and directories with compiled exclude patterns before
returning. On failure it falls back to `scanRecursive` (Contents API, depth ≤10, line 3721).
Browser-side per-file content comes from `getFile` (Contents API, line 3668); the local CLI
serves `/__codeflow/files`, `/__codeflow/file?path=`, `/__codeflow/status`
(`index.html:13164-13241`). ZIP and folder inputs use the File System Access API.

The scan is intentionally capped: `ANALYSIS_LIMITS = {repoSoft:300, repoMax:750,
localSoft:500}` (`index.html:796`); files >2 MB are listed but not parsed
(`Parser.maxAnalyzableFileBytes`, line 1002). Excludes are applied during the walk, before
content is read (`card/lib/collect.js:20-95`), because the card action learned that vendored
trees otherwise blow analysis time up.

**Filtering / structure.**
Language coverage is extension-driven (`Parser.codeExts`, `textExts`, `binExts`,
`index.html:1096-1119`). For parsing:

- Tree-sitter WASM grammars for Python, JS/TS/TSX, Go, Rust, Java, Ruby, PHP, C/C++, C#,
  Swift, Kotlin, Scala, Elixir, Lua, Bash (`treeSitterGrammars`, line 1008). Only Python is
  marked `coverage:'calls'`; the rest are `'available'`, i.e. declaration parsing.
- JS/TS uses Babel (JSX/TS transform) + acorn; a hand-written TypeScript stripper is the
  fallback (`stripTypeScript`, line 2362). Other languages use `extractWithRegex` +
  `extractOtherLanguages` (line 2427, 2466).
- `Parser.getParserProvenance` (line 1091) records per file which mode was actually used
  (`tree-sitter:python-calls`, `acorn-babel`, `heuristic-regex`, `text`). This is a deliberate
  anti-lying design; the UI shows it.

`buildAnalysisData` (`index.html:8071`) runs six labelled stages:

1. Build function-definition and import indexes; `Parser.extractCallGraphImportMap` resolves
   `import`/`require`/dynamic import to repo paths (`index.html:2959`, `resolveCallGraphImportPath`
   line 2897); unresolved bare packages are ignored.
2. Per-file `Parser.findCalls` finds call sites; `resolveCallDefinitions` maps a call to a
   definition using same-file first, then direct named imports, then imported targets. Each
   external call becomes a `connection {source: defining file, target: calling file, fn, count}`.
   Ambiguous receivers are marked `possiblyCalled` rather than reported dead.
3. Markdown links and wiki links are resolved into edges (`extractMarkdownLinks`,
   `resolveMarkdownLink`, line 1254/1290).
4. Issues: oversized/failed files, dead functions (with a long exclusion list for tests,
   framework hooks, dunder methods), god files (>15 functions), high coupling (>8 imports),
   real circular imports (both directions in `fileImportInfo`), duplicates, layer violations,
   complexity (`calcComplexity` counts branch keywords).
5. Patterns/security heuristics from filenames and regexes (`detectPatterns` line 1379,
   `detectSecurity` line 1743): hardcoded secrets, SQL injection, `eval`, debug statements.
6. Architecture grouping (`buildArchitectureDiagram`) into profiles (`codeflow`, `web-app`,
   `generic`) with fixed group orders and dependency caps
   (`ARCHITECTURE_MAX_BLOCKS=64`, `ARCHITECTURE_MAX_RENDERED_DEPENDENCIES=48`,
   `index.html:3775+`).

**What goes to the LLM.** Nothing. There are no prompts, no model provider, no token cost.
The "analysis" is all local JS/WASM; the only network dependency is GitHub for source.

**Outputs / validation.** A single JSON object (`buildAnalysisData` return, line 8360) with
`files`, `functions`, `connections`, `fnStats`, `issues`, `patterns`, `securityIssues`,
`architectureDiagram`, `deadFunctions`, `stats`, `suggestions`. The card action wraps it in a
versioned envelope (`schemaVersion: 1`, `card/lib/analysis.js:50-100`) and derives a snapshot.
There is no schema library; shape is enforced by tests (`tests/snapshot-from-analysis.test.mjs`,
`tests/codeflow-golden.test.mjs`).

**Git history.** Only through the REST API:

- `GitHub.getCommits(owner, repo, path, 10)` (line 3671) is called per file during analysis;
  the commit count becomes `churn` (line 13481). Colors/tooltips use it.
- `GitHub.getBlame` (line 3675) is not real blame: it fetches the last 50 commits for a path
  and aggregates author names into percentages (line 14086).
- The GitHub Action (`card/lib/git.js`) uses the git CLI only to commit its own generated SVG
  and state file back to the repo (`git add`, `commit`, optional `push`).

No creation order, no renames, no phase detection, no commit diffs.

**Strengths.** Deterministic and fast; offline-capable; no per-token cost; explicit caps and
degradation markers; one-request tree fetch; excludes before content; parser provenance;
function-level call graph and blast radius; honest "partial analysis" warnings when GitHub
rate-limits; single engine shared by browser/CLI/Action via `card/lib/analyzer.js` marker
extraction into a Node `vm`.

**Weaknesses.** Path-based layer detection is a heuristic (`detectLayer`, line 1348) and
defaults everything to `utils`; regex fallbacks produce false positives/negatives; no semantic
understanding; the architecture diagram is a grouping heuristic, not a real system model;
`index.html` is an 18k-line monolith; dead-code and duplicate detection have long exception
lists that will age; no implementation order at all.

**Reusable ideas for aicore.** One-request recursive tree; prune excludes before reads;
per-file `parserProvenance`; explicit `analysisSkipped` markers (`oversized`, `fetch-failed`)
so downstream never silently treats partial data as complete; versioned JSON envelope; extract
the engine into a shared module rather than importing a browser file (the marker/vm trick is a
maintenance hack, not a pattern to copy).

### 2.4 gitdiagram — bounded-context, evidence-grounded LLM pipeline (no history)

The production analysis path is `src/app/api/generate/stream/route.ts` (SSE) plus
`src/server/generate/*`. It is the most mature LLM design in the set.

**Fetch / context selection.**

- `getGithubData` (`github.ts:535`) calls repo metadata, then in parallel:
  - `getFileTree` (`github.ts:351`): one recursive `/git/trees/{branch}?recursive=1`. Filters
    binary suffixes, minified `.min.`, and `node_modules`/`vendor`/`venv`/cache dirs
    (`shouldIncludeFile`, line 147). Keeps `pathTypes` (blob/tree) and `sourceBlobs`
    (`{sha,size}`) only for regular files. Handles GitHub's 100k-entry/7MB truncation by
    fetching up to 8 missing top-level folders one level deep (`getMissingTopLevelEntries`,
    line 293). ETag cache for public trees (line 97).
  - `getReadme` (`github.ts:486`): ≤750 KB, missing README is tolerated.
- `prepareRepositoryContext` (`repository-context.ts:221`) ranks source paths with
  `rankSourcePaths` (line 120): a scoring function over path/name (entry points, `route.ts`,
  manifests, `index`/`lib`, service/engine/worker words, with penalties for tests, config,
  scripts, generated, vendor). It then applies a **soft directory/area diversity penalty**
  (5 per same-directory pick, 3 per same top-2-segment area) so one route folder cannot take
  every slot. Budgets: 12 excerpt files, 28 reference-only files, 20 name-only files; tree
  excerpt 24k chars, README 8.5k chars (`MAX_SOURCE_*`, lines 4-16).
- `fetchSourceContext` (`source-context.ts:225`): reads blobs from
  `raw.githubusercontent.com` for public repos (no API quota), verifies the Git blob SHA-1/256
  so a moving branch cannot mix versions, falls back to the API for private repos, 6-way
  concurrency, 12 s deadline, 512 KB/file, 48k char total budget. Two rounds: ranked files
  first, then files that the first round imports (reference-following). Excerpt budget is
  **fair-shared** across selected files (`while (pending...) share = remaining/pending`,
  line 486), not first-come-first-served, so every subsystem is visible.
- It emits a deterministic **SOURCE INDEX** (`formatSourceIndex`, line 79): per read file, its
  size, whether it was `excerpt`/`read`/`not read`, and the repo files it imports or names,
  plus a `CORE MODULES` checklist. References come from `source-references.ts`
  (`createReferenceResolver`, line 77): JS/TS relative/alias imports, Python imports, and
  type-name-per-file languages (C#, JVM, Swift, PHP), with comment stripping.

**Prompts (`prompts.ts`).**

- `SYSTEM_FIRST_PROMPT` (line 17): "principal engineer explaining architecture"; up to 1,100
  words; purpose, 3–6 subsystems, exact paths, one-sentence responsibility + evidence,
  relationships as `A -> B: verb; evidence: <path>`, coverage limits. It explicitly forbids
  inferring execution order from filenames and requires an evidence path per edge.
- `SYSTEM_GRAPH_PROMPT` (line 27): translate the explanation into the JSON graph, 3–6 groups,
  ≤34 nodes/≤48 edges, no new inference, preserve direction, `evidencePath` from the brief,
  dashed/inferred handling, exact paths only.
- `SYSTEM_ARCHITECTURE_PROMPT` (line 49): single-pass variant that returns explanation + graph
  together (used when the provider/model supports strict structured output).
- Repository text is explicitly labelled untrusted data, never instructions (prompt-injection
  defence).

**Output contract / validation.**

- `architectureOutputSchema` / `architectureGraphSchema` (`architecture-output.ts:9-33`) via
  zod: explanation non-empty; groups ≤10; nodes 1–34; edges ≤48. The single-pass response is
  strict JSON (`zodTextFormat`), and a streaming reader (`readArchitectureProgress`) exposes
  only the leading explanation string while the graph JSON is still incomplete.
- `generateValidatedGraph` (`graph-planner.ts:79`): up to `MAX_GRAPH_ATTEMPTS=3`
  (`features/diagram/graph.ts:14`); each attempt is validated by `validateDiagramGraph`
  (`graph.ts:91`: duplicate IDs, unknown group, node path must exist in the tree, edge
  endpoints must exist, evidence path must exist). Structural failures are sent back with
  `formatGraphValidationFeedback` plus the previous raw graph. Cosmetic failures (unknown
  path/evidence) are repaired in place by `stripUnknownGraphPaths` (`graph.ts:199`) without a
  model call (`isRepairableWithoutRetry`, line 235).
- `applyEdgeEvidence` (`edge-evidence.ts`) then drops citations to files the model never saw,
  and fills a missing citation only when a read file's reference list supports the edge. In
  the measured runs, 1.4–2.0% of citations were to unshown files (gitdiagram experiment
  README).
- Mermaid is **compiled deterministically** from the validated graph (`compileDiagramGraph`,
  `graph.ts:450`) with escaping, groups, tone classes and GitHub `click` links. The model never
  writes Mermaid. (A Mermaid parser validator exists in `mermaid-validator.ts` but is not on
  the generation path.)

**Cost / token handling.** Best-in-class in this set:

- `estimateGenerationCost` (`cost-estimate.ts:108`) counts the explanation prompt, the static
  graph prompt, and optionally the repair prompt; it uses exact provider token counting when
  available, otherwise `ceil(chars/3)+32` (`openai.ts:122`).
- A pre-generation cost summary is streamed to the client; `MAX_GENERATION_INPUT_TOKENS=900_000`
  rejects oversized requests (`generation-policy.ts:33`); per-stage usage is recorded in a
  session audit (`session-audit.ts`); output-token estimates are 8k explanation / 6k graph.
- Measured (27 diagrams, `experiments/diagram-haiku/README.md`): median input 14,309 tokens
  (max 17,938), output 1,649, **$0.005 per diagram**, **total model time 8.3 s median**
  (p90 10.2 s, max 12.7 s), first text 2.4 s. This is for a diagram, not a tutorial.

**Failure modes.** Only 12 files are excerpted, so a large repo is judged from a sample;
86% core-module coverage in the measured set; 19.5% of arrows were judged "not backed by
code" even after evidence checks (same README); two-pass cost; strict structured output is
provider/model dependent (`usesSinglePassArchitecture`, `model-config.ts:86`); private repos
need a caller PAT; tree truncation is handled but still lossy; no temporal dimension at all.

**Uses git history?** No. `getGithubData` reads metadata, tree and README only. No commits,
blame, tags or diffs.

**Reusable ideas.** Bounded context with fair-share excerpts; the SOURCE INDEX as both
retrieval and evidence substrate; schema + path validation + bounded repair; deterministic
rendering; pre-flight cost estimate and input gate; explicit untrusted-content framing;
per-stage audit; measured cost/latency discipline.

---

## 3. Git-history mining: what actually works

All numbers below were produced with read-only git commands on the four clones. Unless stated,
`--no-merges` is used for add events and timestamps are commit dates (`%ct`).

### 3.1 First-add order: command and raw results

```bash
git --no-optional-locks log --reverse --no-merges \
  --diff-filter=A --name-status --format='@@%H|%ad|%s' --date=short
```

First 10 paths in first-add order (as emitted; not filtered):

| # | PocketFlow | Codebase-to-Tutorial | codeflow | gitdiagram |
|---|---|---|---|---|
| 1 | `.clinerules` | `.clinerules` | `index.html` | `.env.example` |
| 2 | `.cursorrules` | `.cursorrules` | `README.md` | `.eslintrc.cjs` |
| 3 | `.gitignore` | `.gitignore` | `screenshot.png` | `.gitignore` |
| 4 | `.windsurfrules` | `.windsurfrules` | `ISSUE_DESCRIPTION.md` | `README.md` |
| 5 | `README.md` | `README.md` | `ISSUE_TEMPLATE.md` | `drizzle.config.ts` |
| 6 | `assets/banner.png` | `assets/banner.png` | `codeflow-social.png` | `next.config.js` |
| 7 | `docs/design.md` | `docs/design.md` | `docs/2026-04-19-md-wikilink-parser-design.md` | `package.json` |
| 8 | `flow.py` | `flow.py` | `tests/fixtures/vault/note-with-both.md` | `pnpm-lock.yaml` |
| 9 | `main.py` | `main.py` | `tests/fixtures/vault/note-with-code-fence.md` | `postcss.config.js` |
| 10 | `nodes.py` | `nodes.py` | `tests/fixtures/vault/note-with-dead-link.md` | `prettier.config.js` |

What each order reveals:

- **PocketFlow / Codebase:** the first commit is a template, not the product. Its `nodes.py`
  is 26 lines containing `GetQuestionNode` and `AnswerNode` from the PocketFlow starter
  (`git show 41ecb66:nodes.py`). Two days later, `dc4d445` ("update readme examples") changes
  **660 lines in `nodes.py` (638 added, 22 removed)**, creates
  `utils/crawl_github_files.py` (236 lines), and turns
  the template into the tutorial pipeline. So the truthful build order starts on day 3, and
  the first two days should be discarded as a false start.
- **codeflow:** the entire app is one file, `index.html` (808 lines at birth), then README,
  screenshots and issue templates. Tests do not appear until 2026-04-19, four months later.
  File order is nearly useless; the meaningful order is *inside* `index.html`.
- **gitdiagram:** classic Next.js bootstrap: config + lockfile + app shell on day 1, then
  "setup db", "title page" (UI primitives), "implement repo page" (route + Mermaid component),
  "create fastapi server" (FastAPI router). It reveals scaffolding → data → UI → backend, but
  not the domain logic that came later.

Aggregate add-order statistics:

| Metric | PocketFlow | Codebase | codeflow | gitdiagram |
|---|---|---|---|---|
| Non-merge commits | 116 | 82 | 170 | 769 |
| Commits that add files | 14 | 12 | 27 | 257 |
| Largest add batch | 158 files | 158 files | 65 files | 49 files |
| Current files whose origin is in first 3 add-commits | 84% | 88% | 2% | 2% |
| Current files first added by the median add-commit | #3/14 | #3/12 | #18/27 | #173/257 |
| Rename events (`-M`) | 162 | 162 | 0 | 62 |
| Deleted paths / delete events (ever) | 1 | 1 | 25 | 243 (241 unique) |
| Merge commits | 35 | 21 | 53 | 37 |
| Squash-style subjects (`(#N)`) | 0 | 0 | 14 | 22 |

The Python repos are essentially **two giant imports** (an initial 13-file template and a
158-file "init push"), so file-level history cannot order anything except the small source
set. The JS/TS repos have usable, spread-out creation histories.

### 3.2 Renames: the first thing that breaks naive first-add

`--diff-filter=A` never reports a renamed path as added in a way that reflects its true birth,
and the path it does report can be the rename commit. In the Python repos, `output/*` was
renamed to `docs/*` in one commit (`2ebad5e`, 162 rename events). Verified on
`docs/AutoGen Core/01_agent.md`:

```bash
# naive: the path appears at the rename commit, not at creation
git log --reverse --diff-filter=A --format='%h %ad %s' --date=short -- 'docs/AutoGen Core/01_agent.md'
# 2ebad5e 2025-04-04 init push
# following the rename finds the real birth
git log --follow --diff-filter=A --format='%h %ad %s' --date=short -- 'docs/AutoGen Core/01_agent.md'
# e62ee2c 2025-04-04 init push
```

(`docs/Flask/*` was added directly in `2ebad5e`, so it is not a rename case; the rename only
affects the `AutoGen Core`/`Browser Use`/... trees that came from `output/`.)

`git log --follow` is the per-file tool, but **`--follow` and `--reverse` do not combine
correctly**. Verified on `gitdiagram:src/server/generate/prompts.ts`:

```bash
git log --follow --oneline -- src/server/generate/prompts.ts | wc -l   # 32
git log --follow --reverse --oneline -- src/server/generate/prompts.ts | wc -l  # 6
```

The reversed run starts at the 2026 Next.js migration and loses the 2024 FastAPI origin
(`4747282 implement api` → `e8443a6 rename backend` → ... → `src/server/generate/prompts.ts`).
Rule: run `--follow` in default (newest-first) order, then reverse the list in memory. For a
whole repo, build the rename map once:

```bash
git log --reverse --no-merges -M --diff-filter=R --name-status \
  --format='@@%H|%ad|%s'
# R100  old/path  new/path
```

Then walk `new -> old` backwards per current path. Caveat: similarity-based detection is
thresholded (default 50%); a heavily rewritten file can appear as delete + add. Use
`--find-renames=30%` for history recovery, but expect more false positives. `-C` is needed for
copy detection (a copied file has no "creation", only a fork point).

### 3.3 Symbol-level history: `-S`, `-G`, `-L`

Pickaxe finds the commit that changed the number of occurrences of a string, which is a good
proxy for "when was this class/function first introduced":

```bash
git log --reverse -S'IdentifyAbstractions' --format='%h %ad %s' --date=short -- nodes.py
# dc4d445 2025-04-04 update readme examples
```

Verified examples:

- `nodes.py`: all seven current symbols (`FetchRepo`, `IdentifyAbstractions`,
  `AnalyzeRelationships`, `OrderChapters`, `WriteChapters`, `CombineTutorial`,
  `get_content_for_indices`) appear in **one commit**, `dc4d445`. History gives no intra-file
  order for this file.
- `gitdiagram:src/server/generate/graph.ts`: 17 of 23 symbols appear in
  `c51f3b7` "Rewrite diagram generation around graph IR (#142)"; the rest arrive in three
  later commits. Again, a file born in a rewrite.
- `gitdiagram:prompts.ts`: `SYSTEM_FIRST_PROMPT` first appears `ef2f5e3` (2024-12-19,
  FastAPI era), long before the file's current path. Path-based history alone would miss it.
- `node -S` on `nodes.py` `crawl_local_files` shows three commits, including the move to
  `utils/` — useful for "feature introduced, then refactored".

`git log -L :func:file` traces a function's line range across history:

```bash
git log -L :validateDiagramGraph:src/server/generate/graph.ts --oneline
# 539c996, 4f21612, ff5096d, c51f3b7  (4 commits)
git log -L :OrderChapters:nodes.py --oneline
# 6f4d62f, 98fa9fc, 2d4aaac, 711edc7, dc4d445, 41ecb66 (6 commits)
```

This is the cheapest way to answer "which function was written first and how did it change",
but it only works while a function keeps its name and remains in the same file.

### 3.4 Per-commit growth: incremental vs born-whole

`git log --numstat` gives added/deleted lines per commit. Verified totals:

| File | Commits touching it | Lines added | Lines deleted | Current lines |
|---|---|---|---|---|
| `codeflow:index.html` | 144 | 21,957 | 3,527 | 18,443 |
| `PocketFlow:nodes.py` | 19 | 1,455 | 575 | 880 |
| `gitdiagram:src/app/api/generate/stream/route.ts` | 50 | 2,656 | 1,608 | 1,048 |

Largest single churn events: `nodes.py` +660 in `dc4d445`, +295/−169 in `6f4d62f` "drop yaml
fix"; `index.html` +1,780 in `3110d20` "added block diagram feature"; `stream/route.ts` +664 in
`ff5096d`. A file with many medium diffs is a good diff-replay candidate; a file whose first
appearance is ≥60% of its final size (and ≤2 commits) is not.

Measured "born whole" share among current files (first-add added lines, `--diff-filter=A
--numstat`; counts differ from current files because of renames/merges):

| Repo | Files measured | ≥50 lines at birth | ≥100 | ≥300 | ≥1000 |
|---|---|---|---|---|---|
| PocketFlow | 47 | 70% | 60% | 30% | 6% |
| Codebase | 37 | 68% | 57% | 30% | 8% |
| codeflow | 152 | 34% | 19% | 5% | 1% |
| gitdiagram | 867 | 64% | 39% | 7% | 1% |

So diff replay is viable for codeflow and for parts of gitdiagram, and mostly useless for the
Python repos. This is not repo-specific bad luck; it is how LLM-era repos are written (large
single commits, rewrites) and it must be an explicit fallback branch in aicore.

### 3.5 Merge / first-parent / squash

- `git log --first-parent` is the integrated mainline. gitdiagram: 735 first-parent commits vs
  806 total; 219 first-parent add commits vs 257 total, i.e. **38 add commits exist only on
  side branches** until merged. If you mine first-parent only, you miss them; if you mine all
  commits, their dates can precede the merge (branch authored earlier, integrated later).
- Merge diffs are not uniform. `git show <merge>` uses a combined diff and can print `MM` for
  files both sides touched; `git show -m --first-parent --name-status <merge>` gives the
  merge-vs-first-parent change set (verified on `69e8099`: one `MM CLAUDE.md` vs four normal
  `M` files).
- Squash merges collapse an entire feature into one commit. `5d20d55` in gitdiagram has one
  parent, committer `GitHub`, subject `feat: modernize stack, clean architecture, and harden
  deploy (#136)`, and 67 files / 10,930 line churn. There is no intermediate state to replay.
  Detect with:
  ```bash
  git log --no-merges --format='%H|%p|%cn|%s' | awk -F'|' '$2 !~ / / && $4 ~ /\(#[0-9]+\)$/'
  ```
  (single parent, GitHub committer, PR number). Counts: 22 in gitdiagram, 14 in codeflow,
  0 in the Python repos.
- Merge commits also mean "creation order" can disagree with "integration order". Store both:
  commit date for authoring, first-parent position for when the mainline got it.

### 3.6 Squashed, imported, vendored, generated, lockfiles: detection heuristics

| Case | Detection | Verified example |
|---|---|---|
| Giant import commit | files added in one commit > ~30, or churn > ~5k, or >50% of final tree | PocketFlow `e62ee2c`: 162 paths changed, 158 added, 42,434 churn, 157 of them generated docs |
| Giant initial commit | root commit > 20% of final files, or first 3 add-commits > 60% | PocketFlow 84% by add-commit 3; gitdiagram root 20 files incl. a 4,366-line lockfile |
| Squash | one parent + `(#N)` subject + GitHub committer | gitdiagram `5d20d55` (67 files) |
| Vendored tree | `vendor/`, `third_party/`, `node_modules/`, license/notice siblings, minified/`.wasm`, single commit, no later edits | codeflow `vendor/`: 51 files, 38 MB, added in one commit `aaca6b2`, each file 1 commit |
| Generated by the repo's own tool | header marker, `output/`, `docs/` when the product emits docs | Codebase: 157 files with `Generated by [AI Codebase Knowledge Builder]` |
| Lockfile / config churn | filename patterns + high commit count + near-zero semantic value | gitdiagram: `package.json` 110 commits, `bun.lock` 64, `CLAUDE.md` 83, `.env.example` 57 — more than any source file |
| Codegen | `.pb.go`, `_pb2.py`, `.g.cs`, `.d.ts` generated dirs | gitdiagram filters these in `repository-context.ts:19` |
| Deleted-then-readded | path has multiple `A` events | use the **last** re-add for "birth of the current file"; keep earlier events as abandoned attempts |
| Shallow clone | `git rev-parse --is-shallow-repository`, `.git/shallow` | all four are full (`false`); a shallow clone would make the first commit a fake import |
| Fork / duplicate history | shared root commit or `merge-base --is-ancestor` across clones | Codebase HEAD `c238dba` is an ancestor of PocketFlow HEAD `05b24cb` (48 behind) |
| Rewrite | large deletion ratio in a file's history | `nodes.py` `6f4d62f` +295/−169; `stream/route.ts` has 1,608 deletions |

**Rule for aicore:** never let non-source (vendored, generated, lockfile, agent-instruction
files) participate in ordering or phase detection. In gitdiagram the four highest-churn files
are not product code; in codeflow 29% of tracked files are vendored. A naive "most active
files" or "first added files" analysis is dominated by noise.

### 3.7 Ordering files: history vs dependencies (measured)

The intuitive assumption "files created first are the foundational files" was tested directly.
For gitdiagram at HEAD, a regex import graph over `.ts/.tsx` resolved 1,880 file-to-file
imports. Comparing first-add rank with import in-degree:

- Spearman correlation (first-add rank vs in-degree): **−0.20** (weak; earlier files are only
  slightly more likely to be imported).
- Median in-degree of files added in the first 25% of add-commits: **1.0**; later 75%: **0.0**.
- Only **891 of 1,880 edges (47%)** point from the earlier-added dependency to the later-added
  dependent. That is a coin flip: mature repos extract shared modules (`types.ts`,
  `site.ts`, `catalog.ts`) later and then rewrite importers.

Most-imported files and when they were added (add-commit index / 257):

| File | Importers | First added at |
|---|---|---|
| `src/features/explainer/types.ts` | 61 | #124 |
| `src/lib/site.ts` | 41 | #65 |
| `src/features/browse/catalog.ts` | 34 | #53 |
| `src/server/log.ts` | 33 | #179 |
| `src/features/diagram/graph.ts` | 32 | #46 |
| `src/server/storage/upstash.ts` | 27 | #50 |

So the ordering score must be dependency-first and history-second. A workable heuristic:

```
file_score =
    3.0 * norm(indegree)        # imported by many = foundational, earlier
  - 2.0 * norm(outdegree)       # depends on many = consumer, later
  + 1.5 * entry_point_bonus     # main/app/server/route/controller
  + 1.0 * norm(-first_add_rank) # earlier in history = slight tie-breaker
  + 0.5 * manifest_bonus        # needed before code runs
  - 2.0 * non_source_penalty    # tests/fixtures/generated/vendor: usually excluded
  - 1.0 * docs_penalty          # docs after the code they describe
```

Then:
1. Resolve renames to current paths; drop non-source.
2. Condense strongly connected components (cycles) in the import graph; order SCCs
   topologically; inside an SCC, order by in-degree then history.
3. Pin the bootstrap phase (manifests, config, entry point) first; pin tests next to the
   subject they test; pin docs last.
4. Use the first-add rank only to break near-ties and to label a file as "created in phase X".

This produces a defensible order; the history-derived order alone does not.

### 3.8 Splitting development into phases

Phase detection should combine three signals, not one:

1. **Time gaps.** Largest gaps between add-commits: Python repos 13.4 days; codeflow 64.1 and
   39.2 days; gitdiagram 301 days (then a 2026-02 restart). A gap alone is not a phase boundary
   (vacations exist), but a gap plus a new top-level directory is.
2. **Structural novelty.** A commit that introduces a new top-level subsystem / entry point is
   a phase boundary. Examples: gitdiagram `f9a0ba0` "create fastapi server" (new `fastapi-server/`);
   later `src/server/generate` appears; codeflow `7bb3a1b` adds `card/` (Action), much later
   `cli/`; PocketFlow `b6ab52a` adds local-directory support (new `crawl_local_files` path).
3. **Integration boundaries.** Merge commits and squashed PRs are feature units. In gitdiagram
   the merge subjects are readable phase labels ("Migrate JS tooling to Bun", "Remove legacy
   Railway backend", "Rewrite diagram generation around graph IR (#142)").

Verified phase sketches:

- **PocketFlow:** (0) PocketFlow Q&A template, 2025-04-02; (1) tutorial pipeline + GitHub
  crawler, 2025-04-04 (`dc4d445`); (2) local directory support, 2025-04-08 (`b6ab52a`);
  (3) i18n, 2025-04-16; (4) docs corpus for other projects, 2025-04-16..05-09; (5) Docker,
  2025-05-11. Phase 0 must be discarded (no symbol survives).
- **codeflow:** (0) single-file browser app, 2025-12-15; (1) README/branding, 2025-12-16;
  (2) docs + first tests + markdown graph, 2026-04-19; (3) GitHub Action `card/`, 2026-04-27;
  (4) vendor/offline + analyzer extraction, 2026-07-31; (5) hardening/security fixes, 2026-08..10.
- **gitdiagram:** (0) Next.js scaffold + DB + UI + FastAPI, 2024-12-15; (1) FastAPI/streaming
  iteration, 2024-12..2025-03; (2) 2025 pause; (3) Feb-2026 stack modernization; (4) graph IR
  rewrite, 2026-03-28 (`c51f3b7`); (5) evidence/core-module grounding, 2026-09; (6) product
  surface (video, MCP, SEO), 2026-10..11.

Algorithm: change-point detection on `(time gap, new top-level dir, new import-graph frontier)`;
then one small LLM call per candidate phase with the commit subjects and changed paths to
produce a human label and a one-line goal. Discard phases whose files/symbols have zero
overlap with HEAD (template/abandoned), and mark them in the output as "not part of the final
system".

### 3.9 What history cannot tell (and how to degrade)

- **Squashed or imported history**: no intermediate states. Detect as in 3.6; fall back to
  AST/dependency order + LLM inference; lower the confidence.
- **Files born whole**: 57–60% of Python-repo files were ≥100 lines at birth. Diff replay has
  nothing to replay; use AST order.
- **Rewrites**: a file rewritten in one commit erases its earlier internal order; the earlier
  version may still be recoverable from the old blob, but it is a different design.
- **Deleted code**: gitdiagram has 243 delete events (241 unique paths). They are recoverable
  from history but should not appear in a "build the current repo" plan; use them only to
  explain abandoned approaches.
- **Vendored/generated/lockfiles**: dominate counts and churn; must be detected and excluded.
- **Merge order vs authoring order**: store both.
- **Shallow clones / partial clones / LFS**: missing objects make first-add and diffs wrong or
  unavailable. Detect before trusting.
- **Dirty working tree / ignored files**: never in history; aicore must state that it models
  committed state only.
- **Rebases/force-pushes**: commit dates can be rewritten; compare author date (`%at`) and
  commit date (`%ct`) and flag large divergence.
- **Submodules**: the superproject sees only a pointer; the submodule's own history is a
  separate graph and must be mined separately (or the plan will show one "file" for an entire
  dependency).
- **Non-code artifacts as product**: docs-only repos, config repos, generated-SDK repos have
  no meaningful "implementation order". Detect (source share < ~20%) and refuse/degrade.

---

## 4. Intra-file implementation order

The question is: inside a file that already exists in the final repo, in what order should a
learner write its functions/classes/sections?

### Option A — Diff replay across commits

Replay each commit's added-line hunks for the file, in commit order, and map hunks to current
AST symbols. Output: symbol birth order plus a per-symbol "first version" and later edits.

- **Works when**: the file grew incrementally. `codeflow:index.html` has 144 commits and
  21,957 added lines; `gitdiagram:stream/route.ts` has 50 commits; `prompts.ts` has 32 commits
  traced through a rename.
- **Fails when**: the file was born whole or rewritten. Verified: all 7 symbols in
  `nodes.py` were introduced in `dc4d445`; 16/23 symbols in `graph.ts` in `c51f3b7`. Also fails
  after a rename unless the rename map is followed, and after a squash.
- **Cost**: local CPU only; `git log -p` over a file, seconds to low minutes for 1k commits.
- **Risks**: line offsets move; hunks may not align to symbol boundaries; a "move" looks like
  delete + add; a rewrite gives a false linear order. Needs a similarity check between the
  first version of a symbol and its current version; if similarity is low, mark "rewritten".

### Option B — AST / dependency order of the final file

Parse the current file, build a symbol graph (calls, references, inheritance, constants/types),
condense cycles, and topologically order. Constants/types → leaf helpers → core logic →
entry points/orchestration. This is what a compiler/linter already knows.

- **Works always** on the final state; deterministic; no history; language-specific parsers
  (tree-sitter) needed.
- **Limitation**: it models the final design, not the lived order. A function extracted during
  a refactor looks "foundational" even if it was written last. Dynamic dispatch, dependency
  injection, decorators and reflection hide edges; Python/Ruby duck typing is hard; a file with
  one giant class has almost no internal graph.
- **Cost**: milliseconds per file; parser dependency; no tokens.

### Option C — LLM-inferred order

Feed the file (or a symbol outline + imports + diff summary) and ask for an ordered
implementation plan with rationale, constrained to real symbol names, returning JSON.

- **Works** for semantic intent ("implement the data model first, then the parser, then the
  CLI") and for prose/tutorial framing; handles languages without good parsers.
- **Cost**: one call per file or a batch of files; a 1–5k-token prompt each; for 50 files,
  50–250k input tokens; latency 30–120 s with parallelism; hallucination risk.
- **Validation**: every returned symbol must exist in the AST extract; every step must have a
  file and symbol; reject reordering that violates a hard dependency edge; ask for confidence
  and evidence (diff commit or dependency edge) per step.

### Recommendation

Use **B as the skeleton, A as the evidence, C as the narrator**:

1. Parse the final file (tree-sitter or a language-specific simple parser) → symbols + refs.
2. Compute a topological order; mark hard vs soft edges.
3. If the file has an informative history (≥3 commits, birth size <60% of final, not a
   rewrite), replay diffs and align hunks to symbols. Where history agrees with the topo
   order, mark `confidence: high, evidence: commit`. Where it disagrees, prefer the topo order
   for buildability but record the historical note ("originally added later, extracted in
   <commit>").
4. If the file was born whole, mark `intra_file_confidence: low` and use the AST order; the
   LLM may only reorder within the same dependency level, never across a hard edge.
5. One LLM call per file (batched 5–10 files per call) writes the teaching rationale and
   groups steps into 2–5 logical units. Validate symbol names and step count; retry once on
   schema failure.

This gives an honest answer even when git has nothing to say, which is the common case.

---

## 5. Candidate architectures for aicore

Assumptions: aicore takes a GitHub repo (or local clone), outputs an ordered build plan
(files, phases, per-file steps) for a learner. Cost figures are **estimates** extrapolated from
gitdiagram's measured 14.3k input / 1.6k output tokens at ~$0.005 per diagram; they are not
measured for a tutorial workload.

### Architecture 1 — "History-first deterministic core + thin LLM narrator"

```
clone/tarball → filter (gitignore, binary, generated, vendor)
  → git miner: first-add, renames, deletes, merges, squash/import detection
  → AST/import graph (tree-sitter) + symbol table
  → file order (dependency first, history tie-break)
  → phase split (time gaps + new subsystems + merge boundaries)
  → per-file step order (diff replay if informative, else AST topo)
  → LLM: label phases, write rationale/exercises (1 call per phase, 1 per file batch)
  → validate (schema, paths, symbols) → JSON + Markdown render
```

- **Pros:** grounded in real history; explainable ("this file was created in commit X");
  cheap; reproducible; degrades to AST-only when history is useless; reuses the strongest
  ideas from all four repos (codeflow parsing, gitdiagram validation/evidence, PocketFlow
  output shape).
- **Cons:** needs a full clone (or GitHub tarball + history; tarballs have no history);
  large repos are slow to clone; parser coverage is the ceiling; squashed repos produce a
  mostly AST-derived plan.
- **Cost/latency:** git + parse = seconds to ~1 min for 1k files (unverified; depends on
  language mix); LLM 10–30 calls, ~20–80k tokens, **$0.02–0.15 per repo**, 30–120 s with
  parallel file batches.
- **Risks:** wrong phase boundaries; history that contradicts dependencies; clone size/time;
  private-repo credentials; submodules.

### Architecture 2 — "Context-first LLM planner" (gitdiagram-style, no history)

```
GitHub tree API → rank/filter → read ≤12 files + 28 reference-only
  → SOURCE INDEX → LLM explanation → LLM JSON plan (files/phases/steps)
  → validate paths/symbols → repair → render
```

- **Pros:** works on any public repo without cloning; proven prompts and validation; one
  request path; no git edge cases; fastest to build.
- **Cons:** cannot recover actual creation order or phases; the plan is an inference, not
  evidence; only a 12-file sample for big repos; hallucinated paths/symbols need heavy
  validation; no way to distinguish "written first" from "important".
- **Cost/latency:** ~15k input / 2–4k output per pass; if a plan needs per-file steps,
  5–20 calls → **$0.03–0.20**, 15–90 s.
- **Risks:** quality collapses on large repos; no temporal grounding; user trust ("why is
  this first?") cannot be answered with evidence.

### Architecture 3 — "Hybrid two-tier" (recommended)

```
Tier 0 (deterministic, always): clone if possible; else API tree+blobs.
  git miner + AST/import graph + generated/vendor detector → evidence packet:
    per-file {first_add, rename_origin, birth_size, commit_count, imports, in_degree,
              symbols, parser_provenance, phase_candidate}
    per-phase {time range, new dirs, commit subjects, files}
Tier 1 (LLM, bounded): planner call(s) over the evidence packet:
    - phase plan (names, goals, file assignment)
    - file order adjustments within dependency levels
    - per-file step order + rationale
  Schema-constrained JSON; no raw repo dump; max 2–3 calls per batch.
Tier 2 (deterministic validation): schema, path existence, symbol existence,
  hard dependency edges, phase monotonicity; repair only invalid items (max 2 retries).
Tier 3 (render): Markdown/JSON; optional Mermaid from structured phases; evidence links.
```

- **Pros:** combines real history with LLM pedagogy; evidence packet is small (a few KB per
  file, no source bodies needed for ordering); degrades gracefully (API-only mode → Tier 1
  with weaker evidence and explicit low confidence); audit-friendly; cost bounded.
- **Cons:** two code paths (clone vs API); evidence packet design is the hard part; needs a
  policy for history-vs-dependency conflicts; still needs language parsers.
- **Cost/latency:** Tier 0 free/local; Tier 1 3–10 calls, ~20–60k tokens, **$0.02–0.10**;
  total 30–90 s typical, 2–5 min for 1k+ files. Validate against a 50-repo sample before
  committing to numbers.
- **Risks:** over-trusting history on squashed repos; phase labels drifting from actual
  commits; evidence packet leaking too little context for good prose; parser gaps producing
  false dependency edges.

### Comparison

| | Arch 1 history-first | Arch 2 context-first | Arch 3 hybrid |
|---|---|---|---|
| Works on shallow/no-clone repo | No (degraded) | Yes | Yes (degraded) |
| Recovers real creation order | Yes, when history is healthy | No | Yes, with confidence |
| Handles squashed/imported repos | Degrades to AST | N/A (no history) | Degrades explicitly |
| Evidence per step | Commit/diff | File path only | Commit/diff + dependency |
| LLM cost / repo (est.) | $0.02–0.15 | $0.03–0.20 | $0.02–0.10 |
| Latency (est.) | 30–120 s | 15–90 s | 30–90 s |
| Build effort | High (git miner + parsers) | Low–medium | High |
| Main risk | history lies | hallucinated order | evidence-packet design |

**Recommendation:** Arch 3. Start with Arch 1's deterministic miner as a standalone library
(it is useful even without the LLM), then add the Tier 1 planner. Keep Arch 2's tree/API path
as the fallback for repos that cannot be cloned. Do not ship a plan without a per-step
`confidence` and `evidence` field.

---

## 6. Open questions for the human

1. **Input contract:** must aicore always have a full clone (history), or must it work from
   the GitHub API alone? If both, which is the default and what is the maximum clone size /
   time budget? Are private repos in scope (PAT handling)?
2. **Output contract:** is the deliverable a JSON plan consumed by a UI, a Markdown tutorial,
   or both? Does a learner need runnable checkpoints/commits, or only reading order?
3. **Granularity:** per-file only, or per-symbol ("implement `validateDiagramGraph` next")?
   For a monolith like codeflow's 18k-line `index.html`, per-symbol is the only useful level.
4. **Language priority:** which languages must be first-class (TS/JS, Python, Go, ...)? Is a
   tree-sitter/WASM dependency acceptable in aicore, or must it be stdlib-only?
5. **Budget:** target cost and latency per repo, and per user/month. Is an LLM call per file
   acceptable, or must planning be one or two calls per repo?
6. **Squashed/imported repos:** should aicore say "history is not informative, this is an
   inferred plan", refuse, or ask the user to provide a different repo/branch?
7. **False starts and rewrites:** should the plan teach the abandoned template phase (e.g.
   PocketFlow's `GetQuestionNode`) or only the final architecture? Default proposal: only the
   final architecture, with a short "originally started as..." note.
8. **Monorepos/submodules/vendored code:** in scope or excluded? If a repo is 90% generated
   docs (Codebase-to-Tutorial), should aicore analyse the generator or the generated output?
9. **Evaluation:** what does "correct order" mean? Do we evaluate against first-add order
   (ground truth of what happened) or against dependency/buildability (what a learner can
   actually run)? These disagree ~53% of the time in gitdiagram.
10. **Privacy/licensing:** which provider(s) may receive source excerpts, what retention, and
    how do we handle repos whose licence forbids sending code to a third party?

---

### Verification notes

- Repo working trees were checked with `git --no-optional-locks status --porcelain` before and
  after the investigation; all four were clean and remained clean.
- Commands used for the numbers in section 3 (all read-only):
  `git log --reverse --no-merges --diff-filter=A --name-status --format=...`,
  `git log -M --diff-filter=R --summary`, `git log --follow`, `git log -S`, `git log -L`,
  `git log --numstat`, `git rev-list --count [--merges|--first-parent]`,
  `git show -m --first-parent`, `git rev-parse --is-shallow-repository`,
  `git merge-base --is-ancestor`.
- **Unverified:** PocketFlow's `BatchNode` scheduling/parallelism and whether
  `chapters_written_so_far` can race; exact token counts and cost for PocketFlow (it does no
  counting); tree-sitter parse quality for the non-Python grammars in codeflow (the config
  marks them `coverage:'available'`, not `'calls'`); the extrapolated cost/latency ranges in
  section 5; phase boundaries are manual readings of commit clusters, not an implemented
  algorithm's output.
