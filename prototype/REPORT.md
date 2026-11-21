# aicore prototype report: PocketFlow, gitdiagram and codeflow

Branch: `proto/milestones` (PocketFlow and JS/TS work were committed earlier). Scope: `prototype/` and `docs/aicore_spec.md`. No LLM
calls, no package installs, no writes to `repo_reference/`.

One command per repository:

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_pocketflow.py
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_gitdiagram.py
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_codeflow.py
```

Each runs: manifest → deterministic plan → validators → learner simulation from an
empty temp workspace → negative tests. The workspace is removed at the end.

## PocketFlow (Python baseline)

The original run is below. It still passes with the default scope decision by
passing an explicit `include_docs={"README.md"}` override for the historical worked
example.

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_pocketflow.py
```

It runs, from scratch, on
`repo_reference/PocketFlow-Tutorial-Codebase-Knowledge`:

1. manifest extraction from git blobs only;
2. deterministic plan (no LLM);
3. plan validators;
4. learner simulation from an empty workspace;
5. six negative tests.

The learner workspace is a temporary directory under the OS temp dir and is removed
at the end. `--out DIR` also writes `manifest.json` and `plan.json`; those artefacts
are deliberately not committed.

## Result

```text
== Step 1: manifest ==
[PASS] manifest extracted: 207 files, 9 authorable, sha256:d37cb92...
[PASS] canonical form is key-order independent: {"a":{"c":3,"d":4},"b":1}
[PASS] manifest_hash recomputes
== Step 2: plan ==
[PASS] plan covers the worked-example scope: files=9 tasks=14 lines=1925 sha256:7f989605...
[PASS] provisioning covers every non-authorable HEAD file: 198 provisioning entries
== Step 3: validators ==
[PASS] plan validates: no issues
== Step 4: learner simulation ==
[PASS] learner simulation completes: 14/14 tasks, 207 files compared
[PASS] workspace is byte-identical to the original repo: 207 files
== Step 5: negative tests ==
[PASS] negative: wrong character rejected
[PASS] negative: swapped task order rejected: E_GAP, E_HASH, E_ORDER, E_OVERLAP, E_SCHEMA
[PASS] negative: missing chunk rejected: E_GAP, E_GRAPH, E_HASH
[PASS] negative: CRLF/whitespace-only accepted per spec 6.3
[PASS] negative: comment-only accepted per spec 6.3
[PASS] negative: task before dependency rejected
== Synthetic JS/TS append_in prefix check ==
[PASS] synthetic javascript: plain=False closure=True
[PASS] synthetic typescript: plain=False closure=True
[PASS] synthetic tsx: plain=False closure=True
[PASS] synthetic python: plain=True closure=True
RESULT: PASS (steps 1-5, negative tests, synthetic JS/TS check)
```

Measured values for this run:

| Item | Value |
|---|---|
| HEAD | `05b24cbbb0fe409c5e23c9791f0342f07524ffdc` |
| manifest files / authorable | 207 / 9 |
| manifest_hash | `sha256:d37cb92bdc4d26147de5c766fb006097f3f3b42164581192024cbb7c9efe57f0` |
| plan_id | `sha256:7f989605ae9206454489ff94c74c1a7cabe3267ebe1dad7ba73cb3cfde9d28ea` |
| tasks / phases | 14 / 6 |
| authorable lines | 1,925 |
| provisioning entries | 198 (165 generated docs, 22 doc/legal, 8 config, 3 assets) |
| final workspace | 207/207 files byte-identical |
| validator issues | 0 |
| plan/package versions | tree-sitter 0.26.1; python 0.25.0; javascript 0.25.0; typescript 0.23.2; html 0.23.2; css 0.25.0 |

`manifest_hash` is a function of the extraction version. Changing `commit_count`
from `--full-history` to the default log changed the hash from
`6922b6c3...` to `d37cb92b...`; both runs are internally consistent. The spec's
worked-example counts use the default-log definition (2.5).

## What the prototype implements

| Spec area | Implementation | Status |
|---|---|---|
| 2.2–2.5 manifest | git blobs, classification, language, imports, symbols, history (add, renames, birth, growth, blame line origins, commit groups), `tooling`, limits, warnings | ✅ |
| 2.8 canonical hash | `hg-c14n-v1`: sorted keys, NFC, no floats, set arrays sorted, `manifest_hash` excludes `manifest_hash`/`client`/`limits`/`generated_at` | ✅ |
| 3 graph/order | resolved import edges, package-init/Next layout edges, Tarjan SCC + deterministic cut fallback, dependency-first topological order | ✅ (gitdiagram 2 SCCs, codeflow 0) |
| 3.5 phases | six deterministic role phases: Bootstrap, Utilities, Core, Wiring, Entry, Docs | ✅ |
| 4 splitting | whole file ≤ 400 lines; larger file cut at top-level/nested symbol boundaries; source-order cuts | ✅ all repos; `append_in` exercised on TypeScript/HTML |
| 4.7 concatenation | byte partition, slice hashes, prefix hashes, `create` then `append` | ✅ |
| 5 plan schema | envelope, phases, tasks, `depends_on`/`unlocks`, `source_ref`, checks, provisioning, stats | ✅ (optional `evidence` omitted) |
| 6.1–6.2 validators | schema-ish, hashes, order, DAG, phases, coverage, cuts, provisioning, teaching ranges, Python hard forward refs | ✅ |
| 6.3 code match | AST+closure (default), token-stream modes and separate `directive_match` (kind/text/anchor); Python CPython `ast`/tokenize; JS/TS/TSX/CSS canonical tree-sitter/tokens; ordinary comments/whitespace ignored, strings/import order kept | ✅ both modes; HTML exact text exception |
| 6.4 parser provenance | tree-sitter parser metadata is retained for ordering/confidence, not used as a pass gate | ✅ |
| 8 milestones | unittest detection, placement and consent-gated execution; no-tests repos have no milestones | ✅ |
| 9 worked example | 14 tasks and all task IDs exactly match 9.4; `nodes.py` cuts 1–83…753–880 match 9.6 | ✅ |

The reproduction matches the worked example's task IDs:
`t_b4b8148ccb`, `t_c47f5ab813`, `t_b88c39a839`, `t_321ed8381d`,
`t_4510401a80`, `t_a3fd36871d`, `t_52e9198a81`, `t_74ce5ecc70`,
`t_f5173c9cd8`, `t_67a16f338b`, `t_dd76179aaa`, `t_5600e69820`,
`t_0684c056b9`, `t_da35191247`. Dependencies also match 9.4, including
T1/T2 unlocking T3–T5, T6 depending on T3–T5, and T12 depending on T11.

## Negative tests

| Test | Result | Note |
|---|---|---|
| One wrong character in `nodes.py` | rejected (`ast_match` differs) | identifier changed |
| Swapped task order | rejected (`E_ORDER`, plus coverage errors) | task 6/7 order exchanged |
| Missing chunk (nodes 84–239) | rejected (`E_GAP`) | also `E_GRAPH` from stale dependencies |
| CRLF-only rewrite | **accepted** | spec 6.3 ignores whitespace/line endings; `ast` is equal |
| Comment-only addition | **accepted** | spec 6.3 ignores comments |
| Task submitted before dependency | rejected | simulator refuses to unlock |

The task brief listed CRLF and comment-only changes as tests that "must be rejected".
That conflicts with `docs/aicore_spec.md` 6.3, which deliberately ignores comments,
whitespace, indentation and line endings, and the prototype verifies that rule. If
the product wants byte-exact rejection, both the AST rule and the product statement
"code matches the original (AST-normalised)" must change. No code was changed to
force the two tests to fail.

## Synthetic JS/TS `append_in` probe (historical, now superseded)

Before the JS/TS repos ran, a synthetic prefix cut before `m2`/`other` inside a class
showed: full snippet parses; plain prefix fails for JavaScript, TypeScript and TSX;
prefix + synthesized `}` passes; Python prefix already parses. The real JS/TS run
confirmed the same policy on gitdiagram's `Presence` class (4 of 5 prefixes need one
closing brace) and on codeflow's HTML script/style regions (91 prefixes need a
closing-tag suffix).

## Spec statements that were wrong, ambiguous or unimplementable

1. **Wrong: "header marker" for generated files (2.6).** PocketFlow's 165 generated
   docs carry `Generated by [AI Codebase Knowledge Builder]` in the footer. A literal
   header-only check finds none. Scanning the whole blob finds them, but then
   `nodes.py` is falsely classified generated because it embeds that string at lines
   836/846. The prototype now scans the first five lines for source files and the
   whole blob for docs/config; the spec is updated.
2. **Wrong: 35 Python symbols (7.1).** Extracting module assignments as `variable`
   symbols (allowed by 2.4) yields 42: 17 top-level callables, 18 methods, 7 module
   variables. The spec is updated to 42.
3. **Ambiguous: `commit_count` (2.5).** `--full-history` gives nodes.py 29,
   call_llm.py 29, crawl_github.py 17; the worked-example numbers (20/13/10) use
   default `git log -- <path>`. The spec now names the default form and reserves
   `--full-history` for add/delete/rename mining.
4. **Incomplete prefixes no longer need a separate pass gate.** AST mode uses a
   check-only closure for brace languages; token mode needs none. Verified on real
   TypeScript class cuts and HTML script/style cuts.
5. **Ambiguous: `text_match` fields (5.6).** The spec showed `normalizer:"text-v1"`
   but no expected data. The prototype uses `expected_prefix_sha256`; 5.6 now names
   it. A byte-exact `file_sha256` is evidence for text/config only, because it would
   reject comment/whitespace changes the AST rule accepts.
6. **Ambiguous: authorable scope (3.1 vs 9.2).** The human decided source +
   run-critical config with docs provisioned (10.3 decision 8). The plan now carries
   an explicit `scope` field; PocketFlow keeps a per-run README override for its
   historical worked example.
7. **Under-specified: provisioning `reason` (5.8).** Measured values also include
   `doc`, `config`, `legal`, `fixture` and `unsupported`; 5.8 now closes the enum.
8. **Ambiguous: `commit_groups.added/deleted` (2.5).** The prototype records the
   commit's total numstat, not a per-file or per-range count, because blame gives
   only line ownership. The spec should say which one is intended.
9. **Optional, not implemented:** `symbol_refs`, `license`, `evidence`, `json_value`,
   YAML/TOML parsing, rename-heavy fixtures, and milestones/`exec`. `append_in` is now
   exercised on real TypeScript and HTML.

## gitdiagram (TypeScript/Next.js/React/CSS)

Command: `prototype/.venv-hollowgit-proto/bin/python -I prototype/run_gitdiagram.py`

```text
manifest: 925 files, 789 source, 794 authorable, sha256:eb13ac11...
plan:     1,045 tasks, 6 phases, 131 provisioning, 5 append_in, sha256:876bcda2...
validate: 0 issues
simulate: 1,045/1,045 tasks, 925/925 files byte-identical
negative: wrong char / swapped order / missing chunk / before-dependency rejected;
          CRLF-only and comment-only accepted
RESULT: PASS
```

| Stage | Time | Notes |
|---|---:|---|
| manifest (git blobs, symbols, imports, history/blame) | 24.7 s | 789 `git blame` calls; the main bottleneck |
| plan (graph, SCC cuts, phases, chunks) | 0.45 s | 1,975 graph edges, 2 SCCs cut with 5 edges |
| validation | 0.89 s | 0 issues |
| learner simulation | 7.65 s | 925 files, 135,033 authorable lines |
| negative tests | 2.30 s | 6 tests |
| peak RSS | 68.4 MB | |

Findings for (a)–(h):

- **(a) append_in / mid-class cuts.** 5 tasks, all in
  `workers/presence/src/index.ts` for the 544-line `Presence` class. 4 of the 5
  prefixes fail a plain tree-sitter parse; all 5 pass with one synthesized closing
  `}` (`synthetic_closure:true`). No mid-function cuts are made in this repo; 4 huge
  functions/components stay one `symbol` task with `W_OVERSIZED` (largest 1,080 lines,
  `public/video-engine/shots.js`).
- **(b) cycles.** 2 real SCCs: five `src/server/explainer/*` files and three
  `src/features/*/content.ts` files. The fallback cuts 5 edges (named in plan
  warnings); after cuts there are 0 SCCs and the order validates.
- **(c) huge file.** None in gitdiagram compared with codeflow; the largest source is
  `src/features/explainer/stage-engine.test.ts` at 1,183 lines. It is split into
  chunks; all task slices concatenate exactly.
- **(d) Next.js conventions.** 20 `page`, 58 `route`, 2 `layout`, 2 `loading`,
  1 `error`, 1 `not-found`; 78 page/route → nearest-layout edges. 42 CSS-module
  imports all resolve. Config files are phase-0 but their spec-3.2 soft edges are not
  encoded in the hard graph.
- **(e) aliases/barrels/dynamic.** 1,298 `~/` alias imports, **0 unresolved**; 1,953
  local imports with 11 unresolved (all `../.open-next/*` build artifacts not in
  HEAD); 52 dynamic imports, 15 unresolved (external packages such as
  `ffmpeg-static`, `stripe`, `mermaid`); 2 imports resolve to barrel `index.*`.
- **(f) classification sample.** 30 stratified files below. No source/generated/
  vendored file was misclassified after the fixes. Borderline: `experiments/**` is
  classified `source` (not `example`) because the path has no `examples/` segment;
  `.githooks/pre-push` is `unknown` (shell is outside the MVP language set); lockfiles
  keep `role:"unknown"`.
- **(g) caps.** 925/20,000 files, 789/5,000 source files, 135,033/300,000 lines:
  fits.
- **(h) timing.** See the table; manifest extraction (blame) dominates.

```text
config     bootstrap        .claude-plugin/marketplace.json
unknown    unknown          .githooks/pre-push
doc        agent-instruction CLAUDE.md
lockfile   unknown          bun.lock
source     core             cloudflare/edge-answers.ts
asset      unknown          docs/readme_img.png
source     core             experiments/video-bespoke/design.ts
source     core             experiments/video-models/sheets.py
config     bootstrap        gemini-extension.json
vendored   unknown          public/video-engine/assets/vendor/gsap.min.js
source     utility          scripts/cf-container-image.mjs
source     core             src/app/[username]/[repo]/placeholder-repo.tsx
source     test             src/app/advertise/sponsor-content.test.tsx
source     entry            src/app/api/generate/cancel/route.ts
source     entry            src/app/api/video/catalog/route.ts
source     test             src/app/llms.txt/route.test.ts
source     core             src/components/api-key-dialog.tsx
source     core             src/components/explainer/video-feedback.module.css
source     core             src/components/generation/readout.module.css
source     core             src/components/theme-toggle.tsx
source     test             src/features/browse/catalog.test.ts
source     test             src/features/diagram/markdown.test.ts
source     core             src/features/explainer/time-stretch.worker.ts
source     test             src/hooks/use-hydrated.test.tsx
source     utility          src/lib/placeholder-repo.ts
source     test             src/server/admin/state.test.ts
source     core             src/server/explainer/gate-notice.ts
source     test             src/server/explainer/store.test.ts
source     core             src/server/generate/github-errors.ts
source     core             src/server/generate/source-context.ts
```

## codeflow (JavaScript and one 18k-line HTML file)

Command: `prototype/.venv-hollowgit-proto/bin/python -I prototype/run_codeflow.py`

```text
manifest: 178 files, 90 source, 47 authorable, sha256:af73af71...
plan:     190 tasks, 6 phases, 131 provisioning, 91 append_in, sha256:5313c300...
validate: 0 issues
simulate: 190/190 tasks, 178/178 files byte-identical
negative: wrong char / swapped order / missing chunk / before-dependency rejected;
          CRLF-only and comment-only accepted
RESULT: PASS
```

| Stage | Time | Notes |
|---|---:|---|
| manifest | 2.72 s | includes the 979 KB HTML file and symbol parsing |
| plan | 3.52 s | HTML split into 92 chunks, 91 append_in |
| validation | 1.40 s | 0 issues |
| learner simulation | 5.45 s | 178 files, 29,069 authorable lines |
| negative tests | 2.74 s | 6 tests |
| peak RSS | 136.2 MB | |

Findings for (a)–(h):

- **(a) append_in.** 91 tasks: every HTML chunk after the first starts inside the
  open `<style>` (lines 32–775) or `<script type="text/babel">` (lines 779–18441).
  Plain HTML prefix parses fail; a check-only closing-tag suffix
  (`</style>`/`</script></body></html>`) makes all 91 pass. The first `<style>` chunks
  use a style suffix; script chunks use a script suffix. No JS/TS class or function
  mid-cuts occur outside the HTML file.
- **(b) cycles.** 0 SCCs in the authorable set. Test fixtures contain deliberate
  a1/a2/a3 and b1/b2/b3 cycles, but `/fixtures/` is provisioned and not in the graph.
- **(c) huge file.** `index.html` is 979,447 bytes / 18,443 lines. It is split into
  **92 tasks** at HTML element starts, CSS rule starts, and JS statement/property
  starts: min 139, median 200, p90 204, max 209 lines; 91 `append_in`. The slices
  concatenate byte-for-byte. Peak RSS 136 MB and plan+validation ≈5 s.
- **(d) Next.js.** No real Next.js app; the 5 file-system routes under
  `tests/fixtures/web-app-world` are fixtures and provisioned. 0 Next edges.
- **(e) aliases/barrels/dynamic.** No aliases or dynamic imports in the authorable
  set. 51 local imports, 2 unresolved, both inside fixtures (`./useAuth`, `./Button`);
  235 total imports, 186 external/unresolved (Node builtins and vendor packages).
- **(f) classification sample.** 30 stratified files below. `tests/fixtures/**` is now
  `fixture` and provisioned (44 files), which removed the false test-cycle SCCs.
  `vendor/**` is correctly vendored, `*.wasm` and fonts are assets, `*.pas/*.pp/*.lpr`
  are unsupported/unknown, and `index.html` is source/entry. `tests/fixtures/vault/*.md`
  is doc + fixture after moving the fixture rule before the doc rule.
- **(g) caps.** 178/20,000 files, 90/5,000 source files, 29,069/300,000 lines: fits.
- **(h) timing.** See the table; the HTML split is the largest plan cost.

```text
config     bootstrap        .gitattributes
doc        legal            LICENSE
source     core             card/analyze.js
asset      fixture          card/examples/compact-pink.svg
asset      fixture          card/examples/hero-private.svg
source     utility          card/lib/git.js
source     core             card/render/receipt.js
source     utility          scripts/vendor-browser-deps.mjs
source     test             tests/codeflow-golden.test.mjs
source     fixture          tests/fixtures/golden-world/src/math.js
unknown    fixture          tests/fixtures/pascal-world/MathUtils.pas
source     fixture          tests/fixtures/security-precision-world/app/api/users/route.ts
source     fixture          tests/fixtures/security-precision-world/lib/csp.ts
source     fixture          tests/fixtures/security-precision-world/test/client-ip.test.ts
source     fixture          tests/fixtures/three-cycles/b3.js
doc        fixture          tests/fixtures/vault/note-with-both.md
source     fixture          tests/fixtures/web-app-world/a-backend/youtube/analyzer.ts
source     fixture          tests/fixtures/web-app-world/src/app/page.tsx
source     test             tests/graph3d-config.test.mjs
source     test             tests/md-extractors.mjs
source     test             tests/remove-debug-statement.test.mjs
vendored   unknown          vendor/3d-force-graph/3d-force-graph.min.js
vendored   unknown          vendor/d3/d3.min.js
vendored   unknown          vendor/jspdf/jspdf.umd.min.js
vendored   unknown          vendor/licenses/babel-standalone-LICENSE.txt
vendored   unknown          vendor/licenses/jsrsasign-LICENSE.txt
vendored   unknown          vendor/licenses/tree-sitter-wasms-LICENSE.txt
vendored   unknown          vendor/react/react.production.min.js
vendored   unknown          vendor/tree-sitter-wasms/tree-sitter-elixir.wasm
vendored   unknown          vendor/tree-sitter-wasms/tree-sitter-lua.wasm
```

## Milestone prototype (pure Python sample)

Command:

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_milestones.py
```

The generator creates four deterministic git repos under an OS temp dir (nothing
inside this project or `repo_reference`):

- `good`: 8 files, five commits, `unittest` suite passes.
- `notests`: same package, no tests directory.
- `failing`: one assertion deliberately wrong.
- `hanging`: one test sleeps for 60 s.

Output (all scenarios):

```text
[PASS] (a) good plan validates: no issues
[PASS] (a) one milestone after the last non-doc task: t_46f62e579f == t_46f62e579f
[PASS] (a) good learner simulation passes: 8/8 tasks, 8 files
[PASS] (a) milestone test command passed: passed
[PASS] (b) wrong code is caught before exec: failed=t_46f62e579f, exec_calls=0
[PASS] (c) failing tests block the milestone and next task: exec=failed, next=README.md
[PASS] (d) hanging tests time out and leave no process: timed_out=True, elapsed=1.01s, stray=0
[PASS] (e) no-tests repo has no milestones and completes: milestones=0, tasks=6
[PASS] (f) exec without consent/trust is refused and runs nothing: consent_required, workspace_trust_required, server_refused
[PASS] (g) mid-plan milestone is rejected by placement evidence: early=failed, actual_after=t_46f62e579f
[PASS] (h) tests run in the learner workspace: cwd=.../ws-provenance, source=.../good
[PASS] all scenarios: no stray unittest processes: stray=0
RESULT: PASS (milestones a-h)
```

What was implemented:

- `_tooling` now detects `tests/` + unittest as
  `python -m unittest discover -s tests -v` when no pytest config exists.
- `build_plan(enable_milestones=True)` places one milestone after the last
  **non-doc** task, sets that task to `tier:"milestone"`, adds an `exec` check, and
  leaves docs after it. With no test command, `milestones: []`.
- `simulate()` runs code checks first, then the milestone executor; a failure leaves
  the next task locked. A mutator hook lets the runner corrupt a slice after writing
  it, proving code-match failure happens before exec.
- `prototype/aicore/milestones.py` enforces consent + workspace trust + client
  location, runs with a minimal environment and process group, enforces timeout,
  kills the group on timeout, and records exit code/duration/output tail.
- It is explicitly **not a sandbox**; no filesystem/network isolation beyond cwd and
  the minimal environment. It keeps only a 2,000-character output tail after
  `communicate`; a streaming byte cap and network isolation are not enforced yet.

Placement evidence for (g): taking the good plan, stopping after task 1, and running
the real milestone command gives `failed` (tests directory is absent). The actual
plan's milestone is after the last non-doc task and passes. The validator also
rejects a milestone placed before a non-doc task, an `exec` check on a non-milestone
task, and a missing/mismatched `after_task_id`.

Spec findings from this run:

1. **Python detection was pytest-only.** A `tests/` tree with stdlib `unittest` and
   no pytest config was previously detected as no tests. Added unittest discovery.
2. **"After the last source task" was ambiguous once tests are tasks.** The rule is
   now after the last non-doc task, including test tasks, before docs.
3. **`exec` was only a check-type name.** It now has executor semantics: deferred,
   consent/trust gated, learner-workspace only, server refused.
4. **Milestone invariants were not validated.** Added `after_task_id`, test-command,
   `exec`-check and non-doc placement checks.
5. **The executor is not a sandbox.** Section 8.4 now says so explicitly; a real
   sandbox, streaming output cap and network isolation remain required before broad
   untrusted-repo execution.

Existing runners were re-run after these changes and still print `RESULT: PASS`:
PocketFlow, gitdiagram and codeflow (the JS/TS runners explicitly disable milestone
placement because this prototype does not execute npm/bun).

## Code-match comparison: AST+closure vs token stream

Command:

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/compare_modes.py
```

The benchmark compares every code task prefix (1,166 prefixes) from PocketFlow,
gitdiagram, codeflow and the four sample repos. For each prefix it runs both modes
on the unchanged prefix and on deterministic mutations: wrong character, delete
token, insert token, swap adjacent statements, rename identifier, change string
value, change number (non-equivalent); whitespace in an inter-token gap, comment,
quote style, semicolon, trailing comma and CRLF (equivalent). Ground truth is the
canonical AST oracle (the same structural comparison AST mode uses, including its
closure rule for incomplete brace-language prefixes), never the token mode's verdict.
A generated mutation is kept only when the oracle's verdict matches its intended
class; otherwise it is dropped. That keeps labels independent of the mode under test,
but it is circular for AST mode: the label comes from the same comparison the AST
checker performs. The `Independent oracle (AST mode)` section below replaces that
label source with mutation-construction labels.
A fixed directive suite also passes: ordinary comments (including prose that mentions
`eslint` or `prettier`) are ignored, while `# type:`, `# noqa`, `// @ts-`,
`eslint-disable`, `prettier-ignore` and `istanbul ignore` changes are rejected.

```text
ast   self=1166 self_fail=0 accepted=5667 rejected=7870
      false_accept=0 false_reject=0 runtime=144.16s
token self=1166 self_fail=0 accepted=5667 rejected=7870
      false_accept=0 false_reject=0 runtime=219.02s

language   tasks  mutations  ast_fa ast_fr token_fa token_fr
css           46       377       0      0        0        0
javascript   139      1647       0      0        0        0
python        31       338       0      0        0        0
tsx          176      2057       0      0        0        0
typescript   774      9118       0      0        0        0
```

Both modes had **zero false accepts and zero false rejects** on 13,537 generated
mutations. Token mode is ~1.52x slower and needs ~143 lines of comparison code;
AST+closure needs ~92 lines and reuses the existing canonical tree. The benchmark
also found and fixed two generator issues before this result: trailing-comma
insertion inside a JSDoc directive comment, and CRLF/trailing whitespace inside
multi-line template literals. Those are now excluded/treated as string content.

Token rules implemented:

- Python uses `tokenize` (INDENT/DEDENT kept, NEWLINE/NL/ENDMARKER dropped) so block
  structure stays meaningful; incomplete prefixes yield the tokens emitted before
  `TokenError`.
- JS/TS/TSX/CSS use tree-sitter leaves; comments are dropped unless they are
  directives (`# type:`, `# noqa`, `// @ts-`, `/* eslint-`, shebang etc., which are
  kept as a separate token class). String values are compared without quote style;
  semicolons and trailing commas are dropped; CRLF is normalised; JSX text runs are
  whitespace-collapsed. Statement and import order are preserved.

**Recommendation:** keep **AST+closure as the default** (`DEFAULT_COMPARE_MODE =
"ast"`) because it is faster, smaller and already had zero errors; keep token mode
selectable with `build_plan(..., compare_mode="token")` or a check-level
`mode:"token"` because it removes the closure dependency and passed the same
correctness bar. Both modes are available; neither is weakened to force a pass.

The plan now emits no separate parse pass. A task is gated only by its code-match
check; a malformed file is just a code mismatch. `run_checks` handles `mode` on
`ast_match`; `simulate` runs code first, then an optional milestone exec.

## Cross-repo spec findings from the JS/TS run

Wrong or ambiguous statements found by the data:

1. **Generated `out` was too broad.** `src/app/out/.../route.ts` in gitdiagram is a
   real Next route, not a build output. Fixed to repo-root `out` only.
2. **Source marker scanning was too broad.** `auto-generated` in prose/string
   literals falsely classified `experiments/video-bespoke/judge.ts` and
   `diagram-export.test.tsx` as generated. Fixed to first five lines for source.
3. **Fixture role order.** `/tests/fixtures/` was matched as `test`; codeflow's
   fixture cycles then entered the graph and produced false SCCs (3 before, 0 after
   the fix). Fixture now wins over test/doc and is provisioned.
4. **Path-relative phases broke monotonicity.** 44 `E_PHASE` errors because
   `src/lib`/`src/hooks` files imported `src/features`/`src/components`; static
   path phases were bumped to the maximum dependency phase.
5. **Next layout edges included tests.** `route.test.ts` was getting a layout edge.
   Test/spec files are excluded from convention edges; real page+route count is 78.
6. **CSS `@config` is unsupported by tree-sitter-css 0.25.** It produced a parse
   error on `globals.css`; mapping `@config` to the same-length `@import` for parsing
   preserves offsets/value and makes the prefix parse.
7. **Dot in a basename is not an extension.** `./time-stretch.worker` was unresolved
   because `.worker` looked like an extension; the resolver retries known suffixes.
8. **Top-level-only HTML splitting was insufficient.** It left 2,678-, 2,900- and
   5,983-line chunks inside `Parser`/IIFE nodes. Nested statement/property boundaries
   reduce the max step to 209 lines.
9. **`file_sha256` conflicts with ignoring comments/whitespace.** A final byte hash
   rejects changes the AST rule accepts. It is now evidence for text/config only;
   source tasks are gated by `ast_match`.
10. **Plan scope needed a field.** The plan now carries `scope` (source +
    run-critical config, docs provisioned, tests included, explicit doc overrides).
11. **Provisioning `reason` needed an enum.** Measured reasons include
    `fixture`, `unsupported`, `doc`, `config`, `legal` in addition to the original
    four; the spec now lists them.
12. **Oversized JS/TS functions remain.** gitdiagram has 4 symbol tasks up to 1,080
    lines. The spec allows `W_OVERSIZED`; mid-function cutting is an open question.
13. **JS/TS milestones are not executed here.** Python `unittest` milestones are
    verified in the dedicated milestone section; npm/bun execution and a real
    sandbox remain unverified.

The HTML pass check uses exact `text_match` in the prototype (stronger than the
planned whitespace-insensitive HTML AST); that is recorded as an unverified profile,
not silently claimed as an AST pass.

## Spec/user-decision fix: teaching source

All spec text that said the server fetches source from GitHub for teaching now says:

- the client uploads bounded excerpts at the pinned SHA;
- the server does **not** fetch or verify them;
- wrong or tampered data is the user's responsibility;
- the cache key remains `(repo, commit SHA, manifest_hash, planner_version)`.

This is recorded as 10.3 decision 6. The old open question was removed and the
remaining questions were renumbered. Manifest verification against GitHub (2.9
Layer 3) is unchanged: that is verification of manifest claims, not of excerpts.

## Directive-comment check

Implemented in both AST and token modes. `parsers.directives` returns each directive's
kind, normalised text, source line and a code anchor. `plan.py` emits
`directive_match` for every task prefix that contains a directive; `validate.py`
compares kind, text and anchor in order and returns `DIRECTIVE_MISMATCH` on any
missing, extra, altered or moved directive. Ordinary comments remain ignored: the
anchor is the code before an inline directive, otherwise the next code line (or the
previous one at EOF), so deleting or changing an ordinary comment does not change
the sequence. The anchor is `header` for shebangs and encoding cookies. Text is
normalised for CRLF and outer whitespace; internal spacing is exact.

Supported kinds: Python `# type:`, `# noqa`, `# pylint:`, `# fmt:`, `# isort:`,
`# pragma`, shebang and encoding cookie (plus `# pyright:`/`# mypy:` retained from
the earlier token helper), and JS/TS/JSX/TSX `// @ts-`, `// eslint-disable|enable`,
`// prettier-ignore`, `// @jsx`, `/* eslint-disable|enable`, `/* prettier-ignore`,
`/* istanbul ignore`, `/** @jsx`. The broad `// eslint-` and `/* prettier-` patterns
from the earlier helper were narrowed to actual disable/enable and prettier-ignore
forms, because gitdiagram has a prose comment beginning `eslint-plugin-...`; that
prose is correctly ordinary. HTML/CSS directives are out of scope per the spec.

Tests are in `prototype/aicore/negatives.py` and run from both `run_pocketflow.py`
and the generic runner used by gitdiagram/codeflow. There are 14 synthetic Python/JS
cases: remove/alter/add/move a directive, remove a shebang, and remove/change an
ordinary comment, including an inline comment (accepted). Real directive tasks
are also mutated per language.
Counts: PocketFlow 0 directives/0 tasks; codeflow 0/0; gitdiagram 8 directives in
7 files and 7 tasks; the `good` sample has 2 directives in 1 file/1 task. Gitdiagram
JavaScript and TSX remove/alter/add tests all reject; ordinary-comment changes pass.

All four runners PASS after the change. `compare_modes.py` also PASSes with 0 false
accepts and 0 false rejects. The sample's directive lines are marked in the
visualiser with a `D` line marker and a directive badge; all four visualiser variants
were regenerated. Limits: the anchor is line-text based rather than a full statement
identity, so two identical adjacent code lines could make a move indistinguishable;
HTML/CSS directives are not checked; `# pyright:`/`# mypy:` are an intentional
deviation from the requested list, kept for compatibility with token mode.

## Independent oracle (AST mode)

The comparison in the previous section labels each mutation with canonical AST
equality, which is the same comparison AST mode uses. That makes its
"0 false accepts / 0 false rejects" circular for AST mode. `prototype/oracle_ast.py`
breaks the circle: the expected verdict comes only from the constructor that
produced the mutation. The AST checker is run afterwards and never influences the
label. A case counts as accepted only when its `ast_match` check passes and, when
the task carries one, its `directive_match` check also passes. `file_sha256` and
`text_match` are not part of this verdict; including a byte hash would reject every
mutation by construction.

Command (all in-scope AST prefixes; the script also writes
`prototype/out/oracle_ast_summary.json` and `prototype/out/ambiguous_ast.jsonl`,
both git-ignored):

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/oracle_ast.py \
    --max-prefixes-per-repo 0 --old-sample 100
```

The oracle reuses the real manifests and plans for PocketFlow, gitdiagram, codeflow
and the deterministic `good` sample repo. It covers Python, JavaScript, TypeScript,
TSX and JSX AST prefixes. HTML tasks use `text_match` and CSS has no required
statement/ASI constructors, so both are out of scope for this oracle (see Limits).

### Counts

| repo | plan tasks | AST prefixes available | run | mutations |
|---|---:|---:|---:|---:|
| pocketflow | 14 | 11 | 11 | 185 |
| gitdiagram | 1045 | 993 | 993 | 16460 |
| codeflow | 190 | 97 | 97 | 1571 |
| sample-good | 7 | 5 | 5 | 66 |
| **total** | **1256** | **1106** | **1106** | **18282** |

`MUST_ACCEPT` constructors: whitespace-only edits, ordinary-comment add/remove/edit,
quote-style swap with an unchanged value, an added/removed terminating semicolon
where the language ignores it or ASI restores it, a trailing comma before an array,
call or parameter list, and CRLF conversion. `MUST_REJECT` constructors: a
one-character edit inside an identifier, number or operator; a string/docstring
content edit; adjacent statement swap, delete and duplicate; chunk truncation;
one-place rename; import reorder; and directive removal/alteration. Every mutation
records its constructor, reason, file and task id in the machine summary.

| class | total | checker accepts | checker rejects | false accepts | false rejects |
|---|---:|---:|---:|---:|---:|
| MUST_ACCEPT | 8302 | 8294 | 8 | 0 | 8 |
| MUST_REJECT | 8534 | 1 | 8533 | 1 | 0 |
| AMBIGUOUS | 1446 | 1104 | 342 | - | - |

| constructor | label | total | accepts | rejects | false accepts | false rejects |
|---|---|---:|---:|---:|---:|---:|
| whitespace_only | MUST_ACCEPT | 1106 | 1106 | 0 | 0 | 0 |
| comment_add | MUST_ACCEPT | 1106 | 1106 | 0 | 0 | 0 |
| comment_remove | MUST_ACCEPT | 872 | 869 | 3 | 0 | 3 |
| comment_edit | MUST_ACCEPT | 874 | 874 | 0 | 0 | 0 |
| quote_style_swap | MUST_ACCEPT | 1100 | 1100 | 0 | 0 | 0 |
| crlf | MUST_ACCEPT | 1106 | 1106 | 0 | 0 | 0 |
| semicolon_add | MUST_ACCEPT | 17 | 17 | 0 | 0 | 0 |
| semicolon_remove_asi_equivalent | MUST_ACCEPT | 1050 | 1050 | 0 | 0 | 0 |
| trailing_comma | MUST_ACCEPT | 1071 | 1066 | 5 | 0 | 5 |
| single_char_edit_identifier | MUST_REJECT | 1083 | 0 | 1083 | 0 | 0 |
| single_char_edit_operator | MUST_REJECT | 21 | 0 | 21 | 0 | 0 |
| string_edit | MUST_REJECT | 1101 | 1 | 1100 | 1 | 0 |
| statement_swap | MUST_REJECT | 1021 | 0 | 1021 | 0 | 0 |
| statement_delete | MUST_REJECT | 1094 | 0 | 1094 | 0 | 0 |
| statement_duplicate | MUST_REJECT | 1103 | 0 | 1103 | 0 | 0 |
| truncate_chunk | MUST_REJECT | 1106 | 0 | 1106 | 0 | 0 |
| rename_one_place | MUST_REJECT | 1096 | 0 | 1096 | 0 | 0 |
| import_reorder | MUST_REJECT | 893 | 0 | 893 | 0 | 0 |
| directive_remove | MUST_REJECT | 8 | 0 | 8 | 0 | 0 |
| directive_alter | MUST_REJECT | 8 | 0 | 8 | 0 | 0 |
| newline_removal | AMBIGUOUS | 1100 | 1082 | 18 | - | - |
| ambiguous_quote_swap | AMBIGUOUS | 316 | 0 | 316 | - | - |
| ambiguous_trailing_comma | AMBIGUOUS | 30 | 22 | 8 | - | - |

### Disagreements

Nine cases disagreed with the construction label. The full list, with the same
minimal diff format, is in the summary JSON. Grouped by cause:

| # | label | constructor | path | checker | cause |
|---|---|---|---|---|---|
| 1 | MUST_REJECT | string_edit | gitdiagram:src/features/diagram/architecture-text.ts | accepted | string escape not compared |
| 2 | MUST_ACCEPT | trailing_comma | gitdiagram:public/video-engine/camera.js | rejected | directive anchor moved |
| 3 | MUST_ACCEPT | trailing_comma | gitdiagram:public/video-engine/kit.js | rejected | directive anchor moved |
| 4 | MUST_ACCEPT | trailing_comma | gitdiagram:public/video-engine/sound.js | rejected | directive anchor moved |
| 5 | MUST_ACCEPT | trailing_comma | gitdiagram:public/video-engine/reflow.js | rejected | directive anchor moved |
| 6 | MUST_ACCEPT | comment_remove | gitdiagram:src/components/browse-catalog-shared.ts | rejected | comment-only block shape |
| 7 | MUST_ACCEPT | comment_remove | gitdiagram:src/app/providers.tsx | rejected | comment-only block shape |
| 8 | MUST_ACCEPT | comment_remove | gitdiagram:src/features/diagram/sse.ts | rejected | comment-only block shape |
| 9 | MUST_ACCEPT | trailing_comma | sample-good:sampletool/util.py | rejected | directive anchor moved |

**False accept: a changed string escape.** `string_edit` changed the `n` in a
JavaScript string escape. `parsers._string_value` returns only the first
`string_fragment` child, so it drops both the escape sequence and any following
fragments; the checker therefore treats the two strings as equal.

```js
const s = "\n- ";   // accepted by the checker as equal to:
const s = "\Q- ";   // this, which evaluates to "Q- " (Node agrees)
```

The canonical trees are both `('string', '- ')`; the leading escape is missing from
the comparison.

**False rejects: removing a comment that is the only content of a block.**
`comment_remove` is MUST_ACCEPT. `_canonical_node` distinguishes a node whose only
named child is a comment (`('statement_block', ())`) from an otherwise empty node
(`('statement_block',)`), so comment removal inside an empty `catch {}` or arrow
block is rejected even though the AST is semantically identical. This happened in
the three paths above.

```js
try { work(); } catch { /* note */ }   // accepted by construction
try { work(); } catch { }              // checker says not equal
```

**False rejects: the directive anchor moves when the anchored code is edited.**
`trailing_comma` added a comma to a parameter list. The AST check passed, but the
`directive_match` anchor is the exact text of the code line after the directive, so
the anchor changed (for example `before:(function (kit) {` became
`before:(function (kit,) {`) and the directive check reported `DIRECTIVE_MISMATCH`.
This affects the four `public/video-engine/*.js` files, all of which start with
`// @ts-check`, and the sample `# noqa` before `def add(left, right):`. The sample's
own `unittest` suite still passes on the mutated file, so this is a checker false
reject, not a semantic change.

```python
# noqa
def add(left, right):    # accepted by construction; tests pass
# noqa
def add(left, right,):   # directive anchor differs
```

These are checker/parser findings. They were not fixed in this task; the oracle
reports them rather than adapting its labels. The string and empty-comment bugs are
small and local (`_string_value` and `_canonical_node`); the directive anchor is a
design trade-off in the directive check. A manual ASI probe also found a tree-sitter
limitation: removing the semicolon after `import x from "y"` when the next line
starts with `+` is valid JavaScript (Node parses it) but the TypeScript tree-sitter
parse errors, so the checker rejects it; that probe is not part of the corpus counts.

### Ambiguous bucket

Mutations whose verdict cannot be derived from construction are not dropped. They
are counted per constructor and written to `prototype/out/ambiguous_ast.jsonl` with
the checker verdict. Counts: `newline_removal` 1100, `ambiguous_quote_swap` 316,
`ambiguous_trailing_comma` 30. Ten representative cases:

**A1. `newline_removal` — PocketFlow `utils/call_llm.py` (checker rejected)**

```diff
-from google import genai
-import os
+from google import genai import os
```

**A2. `newline_removal` — gitdiagram `src/lib/site.ts` (checker accepted)**

```diff
-export const SITE_URL = "https://gitdiagram.com";
-export const GITHUB_REPO_URL = "https://github.com/ahmedkhaleel2004/gitdiagram";
+export const SITE_URL = "https://gitdiagram.com"; export const GITHUB_REPO_URL = "https://github.com/ahmedkhaleel2004/gitdiagram";
```

**A3. `newline_removal` — gitdiagram `src/hooks/use-hydrated.ts` (checker accepted)**

```diff
-export function useHydrated() {
-  return useSyncExternalStore(
+export function useHydrated() {   return useSyncExternalStore(
```

**A4. `ambiguous_quote_swap` — PocketFlow `utils/crawl_github_files.py` (rejected)**

```diff
-        print("Warning: No GitHub token found in environment variable 'GITHUB_TOKEN'.\n"
+        print('Warning: No GitHub token found in environment variable 'GITHUB_TOKEN'.\n'
```

**A5. `ambiguous_quote_swap` — gitdiagram `scripts/cf-container-image.mjs` (rejected)**

```diff
-    console.error("The image's Next.js cache was not kept.");
+    console.error('The image's Next.js cache was not kept.');
```

**A6. `ambiguous_quote_swap` — gitdiagram `scripts/bench.mjs` (rejected)**

```diff
-  '{"status":%{http_code},"connect":%{time_appconnect},...}\\n';
+  "{"status":%{http_code},"connect":%{time_appconnect},...}\\n";
```

**A7. `ambiguous_quote_swap` — PocketFlow `main.py` (rejected)**

```diff
-    parser.add_argument("-i", "--include", ..., help="Include file patterns (e.g. '*.py' '*.js'). ...")
+    parser.add_argument("-i", "--include", ..., help='Include file patterns (e.g. '*.py' '*.js'). ...')
```

**A8. `ambiguous_trailing_comma` — gitdiagram `src/hooks/use-hydrated.ts` (accepted)**

```diff
-import { useSyncExternalStore } from "react";
+import { useSyncExternalStore ,} from "react";
```

**A9. `ambiguous_trailing_comma` — gitdiagram `src/components/footer.tsx` (rejected)**

```diff
-          Made by{" "}
+          Made by{" ",}
```

**A10. `ambiguous_trailing_comma` — gitdiagram `src/features/admin/types.ts` (rejected)**

```diff
-}
+,}
```

The `}` bucket is deliberately conservative: some cases are import/export
specifier lists (where a trailing comma would actually be valid), some are JSX
expression containers, and some are interface/type braces. The oracle does not use
the checker verdict to reclassify them.

### JS/TS ASI targeted cases

A fixed synthetic suite checks the ASI rule directly, independently of the corpus:

| case | expected | checker |
|---|---|---|
| semicolon removed before a declaration | MUST_ACCEPT | accepted |
| semicolon removed at EOF | MUST_ACCEPT | accepted |
| semicolon removed before `}` | MUST_ACCEPT | accepted |
| semicolon removed before `++` | MUST_ACCEPT | accepted |
| semicolon removed before `(function ...)()` | MUST_REJECT | rejected |
| semicolon removed before `[...]` | MUST_REJECT | rejected |
| semicolon removed before a template literal | MUST_REJECT | rejected |
| semicolon removed before `+2` | MUST_REJECT | rejected |
| `return;` joined with the next line | MUST_REJECT | rejected |
| `x` joined with `++y` | MUST_REJECT | rejected |
| `x` joined with `--y` | MUST_REJECT | rejected |
| TypeScript line starting with `<number>` | AMBIGUOUS | rejected |

All 12 agreed with the construction labels (11 decided cases, one deliberately
ambiguous); the ambiguous case is recorded but not used as a pass/fail signal.

### Behavioural oracle (Python only)

For PocketFlow and the `good` sample, selected full-file `MUST_ACCEPT` mutations were
written into a temporary copy and executed. The sample uses its own `unittest` suite
(`python -B -I -c` with `unittest.defaultTestLoader.discover`). PocketFlow has no
test suite and its third-party dependencies (`pocketflow`, `yaml`, `dotenv`,
`requests`, `google`) are not installed; the oracle imports the mutated module with
small stubs and calls a pure helper (`get_content_for_indices`),
`create_tutorial_flow`, or checks `DEFAULT_INCLUDE_PATTERNS`. No network or LLM code
is executed.

Selected cases: 24 (14 `MUST_ACCEPT`, 10 `MUST_REJECT`).

- `MUST_ACCEPT` behaviour unchanged: **14/14**. This covers whitespace, comment
  add/remove/edit, quote swap, CRLF, semicolon add, trailing comma, in PocketFlow
  `nodes.py` and the sample `sampletool/__init__.py` / `util.py`.
- `MUST_REJECT` still passing the behavioural check: **7/10**. Those mutations hit
  unused code or a module the sample tests do not exercise (`sampletool/__init__.py`
  docstring, `string_edit`/`statement_swap`/`statement_duplicate` in PocketFlow
  `nodes.py`). They are reported as "accepted by tests but rejected by the checker";
  the checker is stricter by design. The three that failed behaviour were
  `single_char_edit_identifier` in `nodes.py`, `truncate_chunk` in `nodes.py`, and
  `single_char_edit_identifier` in `sampletool/util.py`.
- The sample `trailing_comma` false reject above has `checker=rejected` but
  `behaviour=ok`; the full `unittest` suite passes on the mutated file, confirming
  that the rejection is the directive-anchor bug, not a semantic change.

### Old generator's dropped mutations

`compare_modes.py` keeps a mutation only when its canonical-AST verdict matches the
intended class, so it silently drops candidates that disagree. A deterministic
sample of the first 100 real-repo prefixes recomputed the same generation with a
counting wrapper: **1,259 candidates, 1,160 retained, 99 dropped (7.9%)**. This is a
sample, not the full 1,166-prefix run; it shows the old benchmark was not merely
relabeling every candidate.

### Limits

- The oracle covers the required Python/JS/TS/TSX/JSX AST constructors; CSS AST
  tasks and HTML `text_match` tasks are outside it.
- Behavioural execution is limited to full-file Python tasks. Partial prefixes are
  not runnable, and JS/TS behavioural tests are not executed (no npm/bun run).
- PocketFlow has no own tests and no installed dependencies; the import smoke test
  uses stubs, so it exercises importability and a few pure helpers, not the full
  LLM pipeline.
- The directive anchor is code-text based; the trailing-comma findings show it is
  sensitive to edits on the anchored line. This is reported, not changed here.
- The two AST canonicalisation bugs and the tree-sitter import/ASI limitation are
  reported above. They were not fixed in this task, so the checker remains stricter
  (or looser, for string escapes) than the construction labels in those cases.
- No spec edit was needed: the disagreements are implementation/parser issues, not
  evidence that the pass rule in `docs/aicore_spec.md` is wrong.
- Token mode was not exercised; `compare_modes.py` was left untouched.

### Post-fix verification (`proto/ast-checker-fixes`)

All three checker findings above were fixed in `prototype/aicore/parsers.py`:

1. **String escapes (`_string_value` / `_decode_js_escape`)**: concatenate all
   `string_fragment`, `string_content`, and decoded `escape_sequence` children rather
   than returning only the first fragment, so `"\n- "` and `"\Q- "` differ while
   quote-equivalent escapes (`'a"b'` vs `"a\"b"`) match.
2. **Comment-only blocks (`_canonical_node`)**: collapse nodes whose non-comment
   children are empty to `(ntype,)` and unwrap `parenthesized_expression` ignoring
   comments, so removing comments inside an empty block (such as `catch { /* note */ }`)
   matches `catch { }`.
3. **Token-position directive anchors (`directives`)**: anchor directives by their
   position (`inline:<idx>`, `before:<idx>`, `after:<idx>`) in the normalised code
   token stream (ordinary comments, optional semicolons, and trailing commas removed)
   rather than raw line text. This keeps anchors stable across AST-equivalent edits
   on the anchored line and also catches directives moved between identical lines.

Regression tests for all three fixes were added in `prototype/aicore/negatives.py`
(and wired into `prototype/run_pocketflow.py`). Re-running the full independent
oracle (`--max-prefixes-per-repo 0 --old-sample 100`) and all four runners
(`run_pocketflow.py`, `run_milestones.py`, `run_codeflow.py`, `run_gitdiagram.py`)
yielded `RESULT: PASS`:

- `MUST_ACCEPT`: 8,302 / 8,302 accepted (**0 false rejects**)
- `MUST_REJECT`: 8,534 / 8,534 rejected (**0 false accepts**)
- `AMBIGUOUS`: 1,446 recorded (unchanged)
- ASI targeted suite: 11/11 decided cases matched (1 ambiguous)
- Behavioural oracle: 14/14 `MUST_ACCEPT` behaviour ok (7/10 `MUST_REJECT` still passing
  behaviour, rejected by the stricter AST checker)

The tree-sitter TypeScript limitation on `import x from "y"` followed by a line
starting with `+` remains a known upstream grammar limitation.

## Visualiser

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/visualize.py \
    [--variant good|notests|failing|hanging] [--open-path-only]
```

It builds the selected deterministic sample repo in an OS temp directory, runs
manifest -> plan -> validators, writes one self-contained static page to
`prototype/out/<variant>.html` (git-ignored), prints the absolute path, and deletes
the temp repo. `--open-path-only` prints only the path.

The page embeds the plan data and every task's source bytes as JSON. It shows the
header (repo, HEAD, hashes, versions, counts, warnings, validator issues); tasks in
plan order grouped by phase, expandable with dependencies, checks, milestone and
teaching fields; the task's target slice and expected partial file with the new lines
highlighted; an inline SVG file/import graph coloured by phase with cycle/cut
markers; a first-add history timeline with growth and commit groups; provisioning and
milestones; and a pure-JS learner simulator that grows a workspace tree and shows
locked/unlocked/passed tasks. It reads only the embedded JSON: no external assets,
network calls or URL literals.

Verified on all four variants (good 7 tasks, notests 5, failing 7, hanging 7). A
Python `html.parser` check loads the embedded JSON, compares every target slice and
expected partial byte-for-byte with the manifest git blob, and confirms zero
`http://` / `https://` literals. The page script passes `node --check` and executes
in a small Node DOM stub, including three simulator steps. No headless browser is
installed on this machine, so no screenshot or real rendered-layout check was made.
Limitations: the simulator replays the validated order without checking code;
milestones are displayed, not executed; and sample repos inherit the prototype's
hardcoded manifest repo identity (`The-Pocket/PocketFlow-...`).

## Limitations and unverified items

- `history_trust` is `"unverified"`: no GitHub sampling/token was used, so ordering
  confidence is capped at 0.5. History extraction itself is local and complete.
- Teaching text is a deterministic placeholder (`goal`, `history_note`, empty
  walkthrough/tradeoffs); no model was called.
- JS/TS/TSX/CSS symbol/import extraction is implemented and exercised on both repos.
  HTML uses an exact text check rather than the whitespace-insensitive HTML AST; the
  HTML normaliser remains unverified.
- The prototype uses CPython `ast` for the Python oracle, as the spec's 6.3 oracle
  does. JS/TS/CSS use the tree-sitter canonical traversal described in 6.3.
- Python `unittest` milestones are verified (see the milestone section); npm/bun
  milestones are not executed, and the executor is not a sandbox.
- The learner simulator compares the workspace prefix before every write, so a
  tampered/deleted chunk fails closed. It does not test a real editor save event.
- Directive comments are a distinct token class in token mode and are covered by the
  fixed directive suite. In AST mode, ordinary comments are ignored and directive
  comments are covered by the separate `directive_match` check (see
  `Directive-comment check`).

## Files and commits

New on `proto/milestones`: `prototype/aicore/milestones.py`,
`prototype/sample_repo/build_sample.py`, `prototype/run_milestones.py`.
The visualiser adds `prototype/visualize.py`; its output is ignored under `prototype/out/`.
The independent AST oracle adds `prototype/oracle_ast.py`; its summary and ambiguous
JSONL are ignored under `prototype/out/`.
Earlier JS/TS work added `prototype/aicore/{negatives,runner}.py`,
`prototype/run_gitdiagram.py`, `prototype/run_codeflow.py`, plus the JS/TS/CSS/HTML
extractor/splitter changes.
Edited: `prototype/REPORT.md` and `docs/aicore_spec.md`.

Use `git log --oneline proto/js-ts-repos` for the exact commit list. The earlier
PocketFlow commits remain `6a76855`, `a9f70a7`, `c3883bb`, `c4feee3`, `7025d6b`.

`repo_reference/*` was read only through `git --no-optional-locks` (`ls-tree`,
`cat-file`, `log`, `rev-list`, `blame`, `show`, `rev-parse`). No checkout, reset,
fetch, pull, gc or write. All four reference repos were clean before and after.
