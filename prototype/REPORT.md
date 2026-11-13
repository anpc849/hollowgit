# aicore prototype report: PocketFlow end-to-end

Branch: `proto/pocketflow-core`. Scope: `prototype/` only, plus spec fixes in
`docs/aicore_spec.md`. No LLM calls, no package installs, no writes to
`repo_reference/`.

## One command

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_pocketflow.py
```

It runs, from scratch, on
`repo_reference/PocketFlow-Tutorial-Codebase-Knowledge`:

1. manifest extraction from git blobs only;
2. deterministic plan (no LLM);
3. plan validators;
4. learner simulation from an empty workspace;
5. six negative tests and a synthetic JS/TS/TSX `append_in` syntax probe.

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
| 3 graph/order | resolved import edges, Python package-init edges, Tarjan SCC + deterministic cut fallback, dependency-first topological order | ✅ (PocketFlow is acyclic) |
| 3.5 phases | six deterministic role phases: Bootstrap, Utilities, Core, Wiring, Entry, Docs | ✅ |
| 4 splitting | whole file ≤ 400 lines; larger file cut before top-level symbols once the slice reaches 80 lines; source-order cuts | ✅ for `nodes.py`; `append_in` not exercised by this repo |
| 4.7 concatenation | byte partition, slice hashes, prefix hashes, `create` then `append` | ✅ |
| 5 plan schema | envelope, phases, tasks, `depends_on`/`unlocks`, `source_ref`, checks, provisioning, stats | ✅ (optional `evidence` omitted) |
| 6.1–6.2 validators | schema-ish, hashes, order, DAG, phases, coverage, cuts, provisioning, teaching ranges, Python hard forward refs | ✅ |
| 6.3 AST match | CPython `ast.dump(include_attributes=False)` oracle; comments/whitespace/formatting ignored, docstrings/import order kept | ✅ |
| 6.4 syntax | tree-sitter parse for Python and the five MVP grammars; synthetic closure probe for brace `append_in` | ⚠️ production normalisers unverified |
| 8 milestones | PocketFlow has no tests, so `milestones: []` and every task is `tier:"ast"` | ✅ |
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

## Synthetic JS/TS `append_in` finding

This is **synthetic**: the only repository run is Python. For a prefix cut before
`m2`/`other` inside a class:

| Language | Full snippet parses | Prefix parses plain | Prefix + synthesized `}` parses |
|---|---|---|---|
| JavaScript | yes | **no** | yes |
| TypeScript | yes | **no** | yes |
| TSX | yes | **no** | yes |
| Python | yes | yes (EOF dedents the class) | yes |

So section 6.4's plain rule ("tree-sitter parse with no errors") cannot validate an
`append_in` prefix in a brace language. The spec now records two acceptable fixes:
synthesize the missing closing delimiters for the check only, or use a structural
prefix check. The production choice remains unverified.

## Spec statements that were wrong, ambiguous or unimplementable

1. **Wrong: "header marker" for generated files (2.6).** PocketFlow's 165 generated
   docs carry `Generated by [AI Codebase Knowledge Builder]` in the footer. A literal
   header-only check finds none. Scanning the whole blob finds them, but then
   `nodes.py` is falsely classified generated because it embeds that string at lines
   836/846. The prototype scans the first 4 KiB for source files and the whole blob
   for docs/config; the spec is updated.
2. **Wrong: 35 Python symbols (7.1).** Extracting module assignments as `variable`
   symbols (allowed by 2.4) yields 42: 17 top-level callables, 18 methods, 7 module
   variables. The spec is updated to 42.
3. **Ambiguous: `commit_count` (2.5).** `--full-history` gives nodes.py 29,
   call_llm.py 29, crawl_github.py 17; the worked-example numbers (20/13/10) use
   default `git log -- <path>`. The spec now names the default form and reserves
   `--full-history` for add/delete/rename mining.
4. **Unimplementable as written: `append_in` syntax (6.4).** See the synthetic table.
   The spec now allows a check-only synthetic closure and marks it unverified.
5. **Ambiguous: `text_match` fields (5.6).** The spec showed `normalizer:"text-v1"`
   but no expected data. The prototype uses `expected_prefix_sha256` and
   `file_sha256`; 5.6 now names both.
6. **Ambiguous: authorable scope (3.1 vs 9.2).** The generic rule admits 21
   non-generated docs, `LICENSE`, `Dockerfile` and dotfiles, while 9.2 deliberately
   authors 9 files. The plan schema has no scope flag. The prototype documents a
   conservative "source + root dependency manifest + root README" policy and the
   spec now lists scope as open question 10.4 item 8.
7. **Under-specified: provisioning `reason` (5.8).** The enum is only illustrated
   (`vendored`, `generated`, `lockfile`, `asset`). The prototype also emits `doc`,
   `config`, `legal` for excluded-by-scope files. The spec does not forbid this, but
   the allowed values should be closed before the contract is frozen.
8. **Ambiguous: `commit_groups.added/deleted` (2.5).** The prototype records the
   commit's total numstat, not a per-file or per-range count, because blame gives
   only line ownership. The spec should say which one is intended.
9. **Optional, not implemented:** `symbol_refs`, `license`, `evidence`, `json_value`,
   YAML/TOML parsing, rename-heavy fixtures, milestones/`exec`, and `append_in` on a
   real brace-language file. None was required to run PocketFlow, but none is proven.

## Spec/user-decision fix: teaching source

All spec text that said the server fetches source from GitHub for teaching now says:

- the client uploads bounded excerpts at the pinned SHA;
- the server does **not** fetch or verify them;
- wrong or tampered data is the user's responsibility;
- the cache key remains `(repo, commit SHA, manifest_hash, planner_version)`.

This is recorded as 10.3 decision 6. The old open question was removed and the
remaining questions were renumbered. Manifest verification against GitHub (2.9
Layer 3) is unchanged: that is verification of manifest claims, not of excerpts.

## Limitations and unverified items

- `history_trust` is `"unverified"`: no GitHub sampling/token was used, so ordering
  confidence is capped at 0.5. History extraction itself is local and complete.
- Teaching text is a deterministic placeholder (`goal`, `history_note`, empty
  walkthrough/tradeoffs); no model was called.
- JS/TS/HTML/CSS symbol/import extraction is a stub. Only the syntax probe ran, on
  synthetic snippets.
- The prototype uses CPython `ast` for the Python oracle, as the spec's 6.3 oracle
  does. Production needs the tree-sitter normaliser, which is not implemented here.
- No milestone was executed; PocketFlow has no test command.
- The learner simulator compares the workspace prefix before every write, so a
  tampered/deleted chunk fails closed. It does not test a real editor save event.

## Files and commits

Commits on `proto/pocketflow-core`:

- `6a76855` `prototype: extract git-only manifest with tree-sitter symbols`
- `a9f70a7` `prototype: add deterministic dependency-first planner`
- `c3883bb` `prototype: validate plans and replay tasks byte-for-byte`
- `c4feee3` `prototype: count path commits with default history`
- `7025d6b` `prototype: report the PocketFlow run and correct the spec`

New files: `prototype/aicore/{__init__,gitio,classify,parsers,manifest,plan,validate,simulate}.py`,
`prototype/run_pocketflow.py`, `prototype/REPORT.md`.
Edited: `docs/aicore_spec.md` only.

`repo_reference/*` was read only through `git --no-optional-locks` (`ls-tree`,
`cat-file`, `log`, `rev-list`, `blame`, `show`, `rev-parse`). No checkout, reset,
fetch, pull, gc or write. All four reference repos were clean before and after.
