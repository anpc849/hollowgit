# aicore technical spec: core pipeline and extension/server contract

Status: core architecture specification (originally drafted 2026-11-13; updated for open-source release).
Scope: the `aicore` core pipeline and the contract between the VS Code extension and the planning engine/server.
Companion investigation: [`docs/aicore_approaches.md`](aicore_approaches.md).

> **Note (Open-Source Community Edition):** HollowGit is licensed under **GNU AGPL v3.0 (`AGPL-3.0-only`)** and designed as a local-first community learning tool. While this spec uses "extension" and "server" to describe the logical separation between client-side git/AST execution and the stateless `aicore` planner, both run locally on the learner's machine (or on an optional self-hosted server for classrooms/teams). Any historical references to internal local notes (`PROJECT_PROFILE.md`) or earlier commercial-product drafts reflect early design history only.

**Verification legend used throughout**

- **✅ verified**: produced by a command run for this document against the four
  reference clones.
- **⚠️ partly verified**: the data or convention was observed, but the production
  implementation (usually tree-sitter WASM) was not available here.
- **❌ unverified**: design proposal or external behaviour that could not be tested
  in this environment.

All reference repos were read with read-only git commands (`log`, `show`,
`diff`, `rev-list`, `ls-tree`, `cat-file`, `blame`) and `--no-optional-locks`.
No checkout, reset, fetch, pull or gc was run in them. Tree-sitter is not installed
in this environment; CPython `ast`, Node's parser and regex probes were used as
oracles, and every tree-sitter claim is marked unverified.

---

## 1. Overview and data flow

### 1.1 Product in one paragraph

A user pastes a public GitHub URL. The extension clones the repo into its own
storage, extracts a bounded metadata **manifest**, and sends it to the server. The
server builds a dependency graph, produces a deterministic base roadmap, asks an LLM
only for phase labels and per-task teaching prose, validates the result, and returns
an ordered **plan**. The user retypes the original code into their own learner repo,
task by task. A task passes when the learner's file matches the original at the task's
source range (code-matched by AST or token stream where a parser exists). A milestone may also
run the original repo's own tests locally. When all tasks pass, the learner repo
behaves like the original.

Nothing in this MVP lets the user write different code: the target is the original
source, referenced by commit, byte range and SHA-256, not embedded in the task.

### 1.2 Where each step runs

| Step | Runs on | Trust |
|---|---|---|
| URL shape check, `github.com/<owner>/<repo>` only | extension | user input |
| Clone public repo, full history, partial blobs, no checkout | extension | untrusted network + local git |
| Git extraction (tree, adds, renames, deletes, blame, commit summaries) | extension | untrusted result |
| Parse files, extract imports/symbols, classify files | extension (tree-sitter WASM) | untrusted result |
| Compute content hashes and manifest | extension | untrusted manifest |
| Validate manifest schema, limits and consistency | server | treats manifest as hostile |
| Verify tree/paths/blob OIDs/sample contents against GitHub | server | GitHub API is trusted for repo state |
| Build dependency graph, SCCs, ordering, splitting | server | deterministic |
| LLM phase labels, task titles and teaching | server only | model output is untrusted |
| Validate plan (topology, concatenation, cuts, schema) | server and extension | defence in depth |
| Cache plan | server | keyed by content |
| Store plan and original clone | extension | local |
| Fetch original blob, compare learner file by code match | extension | local |
| Run milestones (original tests/build) | extension, learner machine | **untrusted code execution**; consent required |

The server **never clones a repository and never runs a git binary on user input**.
It may read GitHub's public REST/raw endpoints at a pinned commit SHA to verify the
manifest. Teaching source is **not** fetched by the server: the extension uploads
bounded excerpts at the pinned SHA (10.3). The server does not verify those excerpts;
wrong or tampered data is the user's responsibility. The extension keeps no GitHub
token; the server holds its own token for manifest verification.

### 1.3 End-to-end sequence

```text
User            Extension                              Server
 |  paste URL      |                                      |
 |---------------->| validate URL                          |
 |                 | clone --no-checkout --filter=...       |
 |                 | git extraction                        |
 |                 | tree-sitter parse                     |
 |                 | manifest (metadata, no code)          |
 |                 |------------ POST /v1/plans ---------->|
 |                 |                                      | schema + limits
 |                 |                                      | GitHub tree/SHA verify
 |                 |                                      | dependency graph
 |                 |                                      | deterministic base plan
 |                 |                                      | LLM roadmap + teaching
 |                 |                                      | validators
 |                 |<----------- plan JSON ----------------|
 |                 | store plan, show task 1               |
 |  type task 1    |                                      |
 |---------------->| on save: fetch original blob          |
 |                 | code match (AST or token)             |
 |                 | unlock next task                      |
 |  ...            |                                      |
 |  milestone      | run original tests locally (consent)  |
```

Numbered contract:

1. Extension validates the URL and rejects non-GitHub hosts, credentials in the URL,
   `.git` suffixes and paths. Public repos only in MVP.
2. Extension clones into
   `globalStorageUri/aicore/repos/<owner>/<repo>/<head_sha>` with
   `--no-checkout`, `core.autocrlf=false`, `GIT_TERMINAL_PROMPT=0`, no submodule
   recursion and LFS smudge disabled. Preferred filter `blob:limit=1m`; fall back to
   a full clone when the server/transport does not support filters. The local filter
   test in this environment showed a `file://` transport ignoring `--filter` with
   `warning: filtering not recognized by server, ignoring`, so the extension must
   check `remote.origin.partialclonefilter` and record the actual mode. GitHub's
   support for filters is **❌ unverified here**.
3. Extension resolves `head_sha`, default branch, shallow status and submodule/LFS
   state. A shallow clone is rejected for history-based planning (or accepted only
   with `history_trust: "unverified"` and low confidence).
4. Extension extracts the manifest (section 2), computes `manifest_hash`, and uploads
   it with `Content-Encoding: gzip`. The extension also keeps a local content cache
   of the original blobs needed by the plan.
5. Server validates the manifest (section 2.9). If it fails, the response is a
   structured error; no plan is generated.
6. Server builds the dependency graph and deterministic base order (section 3),
   computes task slices (section 4), and calls the LLM for phase labels, task titles
   and teaching (section 5). LLM output never changes a cut, never adds a file and
   never removes a hard dependency.
7. Server validates the plan (section 6), writes the cache entry
   `(repo_id, head_sha, manifest_hash, planner_version)`, and returns the plan. The
   response includes `plan_id`, `history_trust`, warnings and a per-task `confidence`.
8. Extension validates the plan schema again, stores it next to the clone, and shows
   the first task. It never copies **authorable source** into the learner repo;
   non-authorable files are materialised separately under the provisioning rules
   (5.8).
9. On save, the extension fetches the original blob from its own clone by
   `blob_oid`, verifies hashes, extracts the expected slice/prefix, and runs the task
   checks. A task completes only when all checks pass; then the next task unlocks.
10. If a completed task's file is edited later, the extension revalidates that file's
    completed tasks and locks dependents if a prefix no longer matches.
11. Milestones are optional and consent-gated. They run in the learner repo, not in
    the original clone, and never on the server.
12. A cache hit returns the plan without any model call.

### 1.4 Degradation rules

- **Manifest invalid**: reject. No partial plan.
- **History shallow/unusable**: still plan from dependency + AST, set
  `history_trust: "degraded"`, cap ordering confidence, add a warning.
- **Squashed/imported history**: plan from dependency + AST; mark affected phases
  `history_evidence: "weak"`.
- **Teaching excerpt missing or oversized** (client upload failure, huge file,
  provider outage): return the deterministic plan with teaching prose omitted or
  symbol-name-only, set `teaching: "degraded"`. Do not fail the plan because prose
  failed. The server does not re-fetch or verify the excerpt.
- **LLM output invalid after one repair**: keep the deterministic plan and labels;
  drop the invalid adjustments. Never ship an invalid ordering.
- **Clone/partial-blob fetch fails during a task check**: fail closed with a clear
  error; do not compare against the learner's working tree.

---

## 2. Manifest schema

### 2.1 Principles

The manifest is **metadata plus hashes**, not a copy of the repo. It is bounded,
deterministic, and sufficient for the server to (a) validate against GitHub, (b) build
the file graph, (c) choose phases, and (d) decide task cuts. Source excerpts for
teaching are uploaded by the client as bounded slices at the pinned SHA; the server
does not fetch them from GitHub and does not verify them. Wrong or tampered excerpts
are the user's responsibility (10.3).

### 2.2 Top-level object

| Field | Type | R/O | Meaning |
|---|---|---|---|
| `schema_version` | string | R | Exact `"1.0.0"` for this spec. Major mismatch is rejected. |
| `repo` | object | R | `{host, owner, name, url, default_branch, head_sha, head_committed_at, license_spdx, is_public}`. `host` must be `github.com`. Owner/name are case-insensitive for identity but preserved for display. |
| `client` | object | R | `{name, version, platform, git_version, parser_versions{language: version}, timezone}`. Excluded from `manifest_hash`. No secrets, no machine username, no paths outside the repo. |
| `clone` | object | R | `{mode:"full"|"partial", filter, history:"full", is_shallow, submodules, lfs, checkout:false, autocrlf:false}`. The extension records what actually happened, not what it asked for. |
| `git` | object | R | Repository-level history summary; see 2.5. |
| `files` | array | R | Current HEAD files only, sorted by path (UTF-8 byte order). Deleted paths are not files; they appear in `git.deleted_paths`. |
| `commit_summaries` | array | O | Bounded commit evidence for phase labels; see 2.5. Required when the LLM roadmap stage is enabled; can be omitted for a dependency-only degraded plan. |
| `tooling` | object | O | Detected test/build commands; see section 8. Required for milestone placement; absent means "no tests detected". |
| `limits` | object | R | Client-declared caps actually applied: `max_files`, `max_source_files`, `max_file_bytes`, `max_symbols_per_file`, `max_manifest_bytes`, `truncated`, `omitted_files`. Excluded from `manifest_hash`. |
| `warnings` | array | O | Extraction warnings, e.g. `shallow_clone`, `filter_ignored`, `lfs_pointer`, `unsupported_language`, `parse_error`. |
| `manifest_hash` | string | R | `sha256` of the canonical core (2.8); excluded from its own hash. |

### 2.3 File entry

| Field | Type | R/O | Meaning |
|---|---|---|---|
| `path` | string | R | Repo-relative, `/` separators, no `./`, no trailing slash. NFC, UTF-8. |
| `class` | enum | R | `source`, `vendored`, `generated`, `lockfile`, `asset`, `config`, `doc`. |
| `role` | enum | O | `bootstrap`, `entry`, `core`, `utility`, `test`, `fixture`, `example`, `agent-instruction`, `legal`, `unknown`. Tests stay `class:"source"` with `role:"test"`. |
| `language` | string | R | `python`, `javascript`, `typescript`, `tsx`, `jsx`, `html`, `css`, `json`, `yaml`, `toml`, `markdown`, `text`, `binary`, `unknown`. |
| `size_bytes` | integer | R | Exact blob size. |
| `lines` | integer | R | `0` for empty/binary; otherwise number of `\n`-terminated or final lines. |
| `content_sha256` | string | R | SHA-256 of the raw blob bytes at `head_sha`. |
| `blob_oid` | string | R | Git blob object id (`sha1` for SHA-1 repos). Verified independently by the server against GitHub's tree. |
| `mode` | string | R | Git mode: `100644`, `100755`, `120000` (symlink, excluded), `160000` (submodule, excluded). |
| `is_binary` | boolean | R | Detected from NUL bytes / size / extension; binaries have no imports or symbols. |
| `encoding` | string | O | `utf-8`, `utf-8-bom`, `latin-1` (only if decoded), or `binary`. MVP plans only UTF-8/ASCII source; others are excluded or degraded. |
| `parser` | object | O | `{name, version, mode:"tree-sitter"|"regex"|"text", coverage:"parsed"|"declarations"|"calls", errors}`. Provenance, not a quality claim. |
| `imports` | array | R | See 2.4. Empty array for files without imports. |
| `symbols` | array | R | See 2.4. Empty array for files without symbols. |
| `symbol_refs` | array | O | Intra-file references used by the definitions-before-uses validator: `{from, to, kind:"call"|"type"|"value"|"jsx", line, hard:boolean}`. Only for authorable files up to 2,000 symbols. |
| `history` | object | R | See 2.5. For binary/asset files it may be `{first_add_commit, add_index, ...}` without line origins. |
| `excluded_reason` | string | O | For non-authorable files: `vendored`, `generated`, `lockfile`, `asset`, `binary`, `submodule`, `symlink`, `too_large`, `unsupported`. |
| `license` | object | O | `{spdx, source:"repo"|"file_header"|"unknown"}` for legal review. |

### 2.4 Imports and symbols

```json
"imports": [
  {
    "raw": "utils.crawl_github_files",
    "kind": "static",
    "line": 5,
    "resolved_path": "utils/crawl_github_files.py",
    "resolved_symbol": null,
    "external": false
  }
],
"symbols": [
  {
    "name": "FetchRepo",
    "kind": "class",
    "start_line": 22,
    "end_line": 81,
    "start_byte": 588,
    "end_byte": 3014,
    "parent": null,
    "exported": true
  }
]
```

- `imports.kind`: `static`, `dynamic`, `type-only`, `side-effect`, `require`, `asset`
  (`<script src>`, `<link href>`, CSS `url()`), `style` (`@import`).
- `resolved_path` is the current HEAD path, or `null` for external/unresolved. The
  server checks that a non-null path exists in `files`.
- `symbols.kind`: `function`, `class`, `method`, `const`, `variable`, `interface`,
  `type`, `enum`, `component`, `hook`, `css-rule`, `css-keyframes`, `html-element`,
  `module`. Line and byte ranges are 1-based lines, 0-based half-open bytes.
- Symbols may nest (`parent` name), but ranges of siblings must not overlap. The
  validator allows a child inside a parent.
- `symbol_refs` is optional because it is the most parser-sensitive field; when
  present, the server uses it only for warnings and definitions-before-uses checks,
  never to reorder a file (section 4.2 explains why).

The JSON snippets in 2.4 and 2.5 are shape examples; their byte offsets and
`line_origins` ranges are illustrative, not extracted data. Section 9 uses real
hashes, offsets and commits.

### 2.5 History and commit grouping

```json
"history": {
  "first_add_commit": "41ecb66...",
  "first_add_date": "2025-04-02T...Z",
  "first_add_path": "nodes.py",
  "add_index": 1,
  "commit_count": 20,
  "birth_added_lines": 26,
  "birth_deleted_lines": 0,
  "last_commit": "05b24cb...",
  "growth": "incremental",
  "rewritten": false,
  "renames": [
    {"commit": "...", "from": "old/path.py", "to": "new/path.py", "similarity": 96}
  ],
  "line_origins": [[1, 1, "dc4d445..."], [2, 2, "98fa9fc..."], [3, 5, "dc4d445..."]],
  "history_confidence_bp": 8000
}
```

- `first_add_commit` is the first commit **ancestral to HEAD** that added the path,
  following renames back to the original path. `first_add_date` is the author date
  (ISO 8601 UTC); `commit_summaries` also record commit date to expose rebases.
- `add_index` is the 1-based position of the add event among all add commits
  ancestral to HEAD, ordered by `git log --reverse`. It is a tie-breaker, not a truth.
- `commit_count` counts commits touching the current path using **default history
  simplification** (`git log --format=%H -- <path>`). `--full-history` is used for
  add/delete/rename mining (2.7 pitfall 1), not for this count; the worked-example
  numbers (nodes.py 20, utils/call_llm.py 13, utils/crawl_github_files.py 10) use the
  default form. ✅
- `birth_added_lines` / `birth_deleted_lines` come from the add commit's numstat.
  `growth` is `born_whole` (birth >= 60% of current lines, or <= 2 substantive
  commits), `incremental`, `rewritten` (large delete ratio or symbol replacement), or
  `unknown`.
- `renames` is chronological. `similarity` is git's rename score when available.
- `line_origins` is optional run-length-encoded `git blame --line-porcelain` output:
  `[start_line, end_line, commit]`, 1-based inclusive, covering `1..lines` exactly
  when present. It is emitted only for authorable text files up to 5,000 lines.
  Blame attributes moved lines to the moving commit unless `-C` is used; the manifest
  records `history_algo_version` in `git` so a change invalidates the cache.
- `commit_groups` is optional and derived from `line_origins`:
  `[{commit, date, subject, added, deleted, line_ranges}]`, where `line_ranges` are
  current-file ranges. It is the explicit "commit grouping" the ordering and splitting
  stages consume; omit it when `line_origins` is absent. Do not invent ranges from
  commit dates alone.
- `history_confidence_bp` is an integer 0-10,000, not a float, so it hashes
  deterministically.

`git` object:

| Field | Meaning |
|---|---|
| `root_commits` | Root commit SHAs (usually one). |
| `commit_count`, `non_merge_commit_count`, `add_commit_count`, `merge_commit_count` | Bounded counts. |
| `squash_candidates` | `[{sha, subject, files, additions, deletions}]` detected by single parent + `(#N)` subject + GitHub committer. |
| `deleted_paths` | Paths deleted at least once, with last delete commit; used to suppress abandoned phases. |
| `renames` | Repo-level rename count and a bounded sample; per-file renames live in `files[].history`. |
| `history_complete` | `false` if shallow, filtered, truncated or LFS pointers prevent extraction. |
| `history_algo_version` | e.g. `"full-history+follow+blame-v1"`. |

`commit_summaries` (bounded, e.g. 2,000 entries):

```json
{"sha":"dc4d445...","index":4,"author_date":"2025-04-04","commit_date":"2025-04-04",
 "subject":"update readme examples","is_merge":false,"is_squash":false,
 "files_added":1,"files_changed":4,"additions":660,"deletions":22}
```

The LLM roadmap stage gets commit subjects and path lists, never file bodies.

### 2.6 File classification rules

Classification runs in this order; the first match wins. It is deterministic and
conservative: when in doubt, exclude from authoring and mark `excluded_reason`.

| Class | Rule | Real evidence |
|---|---|---|
| `lockfile` | Exact names: `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lock`, `poetry.lock`, `Pipfile.lock`, `Cargo.lock`, `go.sum`, `composer.lock`, `Gemfile.lock`. | gitdiagram has 3 lockfiles, including `bun.lock` (291,974 bytes, 64 commits). ✅ |
| `vendored` | Any path segment `vendor`, `third_party`, `node_modules`, `.venv`, `venv`, `site-packages`; or a directory with a sibling license/notice and no edits after one import commit. | codeflow `vendor/`: 51 files, 39,439,109 bytes, one import commit. ✅ |
| `generated` | Suffix `.min.js`, `.min.css`, `.map`, `.pb.go`, `_pb2.py`, `.g.cs`; a build directory (`dist`, `build`, `.next`, `.open-next`, or a repo-root `out`); or a marker (`Generated by`, `DO NOT EDIT`, `@generated`, `auto-generated`) in the first five lines for source files, or anywhere in the blob for docs/config. | Codebase-to-Tutorial: 157 of 179 `docs/*.md` carry `Generated by [AI Codebase Knowledge Builder]`. ✅ PocketFlow's 165 generated docs carry it in the footer; scanning only the header misses them, while scanning all of `nodes.py` falsely matches the marker in a string literal. gitdiagram's `src/app/out/[campaign]/route.ts` is a real Next.js route, not a build output, so only a repo-root `out` is generated. |
| `asset` | Binary/media/font/wasm/images: `.png .jpg .jpeg .gif .svg .webp .ico .woff .woff2 .ttf .otf .eot .mp4 .webm .mp3 .wav .wasm .pdf .zip`. | codeflow has 12 assets, 19 wasm files under vendor. ✅ |
| `config` | Known manifests/config names (`package.json`, `tsconfig.json`, `next.config.*`, `tailwind.config.*`, `postcss.config.*`, `requirements.txt`, `pyproject.toml`, `Dockerfile`, `docker-compose.yml`, dotfiles) and `.json/.jsonc/.yml/.yaml/.toml/.ini/.cfg`. | gitdiagram: 64 config files. ✅ |
| `doc` | `.md .mdx .rst .txt .adoc`, plus `LICENSE`, `NOTICE`, `COPYING`. | PocketFlow: 188 doc-class files (186 `.md` under `docs/` + `README.md` + `LICENSE`). ✅ |
| `source` | Known code extensions not matched above. Tests are `source` + `role:"test"`. | See counts below. |
| `unknown` | Anything else. Excluded from the plan. | codeflow has 3 Pascal fixtures; gitdiagram has hook/patch/csv files. ✅ |

Measured classification (✅; classifier in this document, paths and sizes from
`git ls-tree -r -l HEAD`):

| Repo | source | of which test | config | doc | asset | vendored | lockfile | generated | unknown | total |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| PocketFlow | 7 | 0 | 9 | 188 | 3 | 0 | 0 | 0 | 0 | 207 |
| Codebase-to-Tutorial | 7 | 0 | 7 | 180 | 3 | 0 | 0 | 0 | 0 | 197 |
| codeflow | 89 | 70 | 8 | 14 | 12 | 51 | 0 | 1 | 3 | 178 |
| gitdiagram | 787 | 246 | 64 | 26 | 38 | 1 | 3 | 2 | 4 | 925 |

The lesson is the one from `aicore_approaches.md` §3.6: raw counts and churn are
dominated by non-product files. gitdiagram's top churn is `package.json` (110
commits), `CLAUDE.md` (83), `bun.lock` (64), `README.md` (58), `.env.example` (57);
only after that does source appear (`src/app/[username]/[repo]/page.tsx`, 56). ✅

### 2.7 Extraction commands and pitfalls

All commands are run by the extension against its own clone; `--no-optional-locks`
is used everywhere. The server never runs these.

```bash
git -C <clone> --no-optional-locks rev-parse HEAD
git -C <clone> --no-optional-locks rev-parse --is-shallow-repository
git -C <clone> --no-optional-locks rev-list --count HEAD
git -C <clone> --no-optional-locks ls-tree -r -l HEAD
git -C <clone> --no-optional-locks cat-file blob <oid>

# add events, including adds hidden by merge simplification
git -C <clone> --no-optional-locks log --reverse --no-merges --full-history \
  --diff-filter=A --name-status --format='@@%H|%aI|%cI|%s'

# renames (build the map once)
git -C <clone> --no-optional-locks log --reverse --no-merges --full-history \
  -M --diff-filter=R --name-status --format='@@%H|%aI|%s'

# deletes (for abandoned phases)
git -C <clone> --no-optional-locks log --full-history --diff-filter=D \
  --name-status --format='@@%H|%aI|%s'

# per-file growth and commit grouping
git -C <clone> --no-optional-locks log --full-history --numstat \
  --format='@@%H|%aI|%s' -- <path>

# line origins (bounded to authorable text files)
git -C <clone> --no-optional-locks blame --line-porcelain HEAD -- <path>
```

Pitfalls, with verified examples:

1. **Default history simplification hides add/delete events.** In PocketFlow,
   `git log -- utils/fix_yaml.py` returns nothing, but
   `git log --full-history -- utils/fix_yaml.py` shows `98fa9fc` (add) and
   `6f4d62f` (delete). Use `--full-history` for add/delete/rename mining. ✅
2. **`--follow` and `--reverse` do not combine correctly.** Run `--follow` newest
   first and reverse in memory; the reversed run loses the rename origin (verified
   in `aicore_approaches.md` on gitdiagram `prompts.ts`). ✅
3. **A rename can look like an add.** `--diff-filter=A` may report the rename
   commit; resolve the path chain before assigning `first_add_commit`. The
   Codebase-to-Tutorial `output/* -> docs/*` rename (162 events) is the canonical
   case. ✅
4. **Unmerged side-branch work is not in the final repo.** Restrict "current file"
   history to commits ancestral to HEAD; use `--all` only for abandoned-attempt
   evidence. Side-branch adds can have earlier dates than their merge. ✅
5. **Merge diffs are not uniform.** `git show <merge>` uses a combined diff and can
   print `MM`; `git show -m --first-parent --name-status <merge>` gives the
   merge-vs-first-parent change set. Store author date and commit date separately. ✅
6. **Shallow/partial clones.** A shallow clone makes the first commit a fake import.
   Check `--is-shallow-repository`; a partial clone is fine for tree metadata but
   blob reads may fetch lazily. Prefetch blobs for authorable files during manifest
   extraction so task checks work offline. ⚠️ (partial filter support unverified here)
7. **LFS pointers.** A 130-byte text file beginning `version https://git-lfs...` is
   not the real content. Detect and exclude or mark `lfs_pointer`. All four
   reference repos have no LFS attributes. ✅
8. **CRLF/BOM/encoding.** Hash raw bytes. The reference repos are LF/UTF-8 with no
   BOM in sampled files (codeflow `index.html`: 0 CRLF, 18,443 LF; gitdiagram
   `types.ts`: 0 CRLF, no BOM). ✅ Still set `core.autocrlf=false` and normalise
   only for comparison, never for hashing.
9. **Submodules/symlinks.** Mode `160000` is a pointer, not code; mode `120000` is a
   symlink. Exclude or materialise; do not parse. None of the four reference repos
   has either at HEAD. ✅

### 2.8 Canonicalisation and `manifest_hash`

Use a small, explicit profile, `hg-c14n-v1`, implemented identically in TypeScript
and Python. Do not claim RFC 8785 unless the implementation passes its test vectors;
this profile avoids the hard cases by allowing only integers.

Rules:

1. Encode UTF-8, no BOM.
2. Object keys sorted by Unicode code point. No insignificant whitespace
   (`{"a":1,"b":2}`).
3. Strings NFC; escape only what JSON requires; keep non-ASCII as UTF-8.
4. Numbers are integers (confidence is basis points). No floats, `NaN` or `Infinity`.
5. Booleans and `null` are literals. Optional fields with no value are omitted, not
   set to `null`; required arrays are always present, even empty.
6. Arrays with set semantics are sorted: `files` by path, `imports` by
   `(line, kind, raw)`, `symbols` by `(start_byte, end_byte, name)`,
   `commit_summaries` by `index`, `squash_candidates` by `sha`, `deleted_paths`
   by path, `root_commits` by sha, `warnings` by `(code, path, message)`.
7. Arrays with semantic order are preserved: `renames` (chronological),
   `line_origins`, `symbol_refs` (by line), `commit_groups` (by commit).
8. Paths use `/`, no leading `./`, no trailing `/`; SHAs are lowercase hex;
   timestamps are `YYYY-MM-DDTHH:MM:SSZ`.
9. Hash the **core**: everything except `manifest_hash`, `client`, `limits` and any
   `generated_at`. Then `manifest_hash = "sha256:" + hex(sha256(c14n(core)))`.

The exact exclusion list is part of `schema_version`; changing it is a breaking
change. `planner_version` includes the extraction version, prompt version, model
family and validator version, so a cache entry is never reused across incompatible
plans.

Verified properties (✅, Python implementation):

- Two objects with different key insertion order and whitespace produce the same
  SHA-256 (`1062f9847f7ec428...` in the probe).
- Changing array order changes the hash.
- SHA-256 of an empty file is
  `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.

The extension sends `manifest_hash`; the server recomputes it from the body and
rejects a mismatch. This also makes the server's cache key independent of JSON
serialisation order.

### 2.9 Server-side validation and anti-abuse

Validation is layered; each layer has a definite action.

**Layer 1 — shape and limits (reject)**

- JSON only, UTF-8, depth <= 32, no duplicate object keys, no `NaN`/`Infinity`.
- `schema_version` major match; unknown fields rejected (except a namespaced
  `x_` extension object), so a client cannot smuggle data.
- Limits below. The product-level caps accepted by the human are exactly 20,000
  files, 5,000 source files and 300,000 authorable lines; the other rows are
  internal implementation bounds, not product decisions.

| Limit | Value | Rationale |
|---|---:|---|
| `max_files` | 20,000 | Accepted product cap. GitHub's recursive tree API truncates around 100k entries/7 MB; 20k keeps validation and UI sane. |
| `max_source_files` | 5,000 | Accepted product cap. |
| `max_authorable_lines` | 300,000 | Accepted product cap; a retyping plan above this is not a usable MVP workload. |
| `max_file_bytes` (authorable) | 2,000,000 | Internal parser bound; codeflow `index.html` is 979,447 bytes. |
| `max_file_lines` | 20,000 | Internal parser bound; codeflow `index.html` is 18,443 lines. |
| `max_symbols_per_file` | 5,000 | Metadata bound; larger files fall back to line chunks. |
| `max_imports_per_file` | 2,000 | Metadata bound. |
| `max_manifest_bytes` | 16 MiB gzipped/64 MiB raw | Manifest is metadata only; 16 MiB compressed is generous. |
| `max_tasks` | 10,000 | Internal plan/UI bound. |
| `max_phases` | 12 | Pedagogical bound; merge smallest adjacent phases above this. |
| `max_commit_summaries` | 2,000 | LLM-input bound. |
| `max_path_length` | 1,024 bytes | Filesystem/API safety. |
| `max_string_length` | 4,096 chars for free text; 512 for titles/paths | Prompt-injection and UI bound. |

- If a limit is exceeded, reject with a machine-readable code and the first offending
  field; do not silently sample.

**Layer 2 — internal consistency (reject or repair)**

- Paths: no `..`, no absolute path, no backslash, no NUL/control characters, no
  `.git/`, no Windows reserved names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`...), no
  trailing dot/space. Reject case-insensitive duplicates.
- `size_bytes` equals blob length implied by `content_sha256`? The server cannot know
  length from a hash; check the GitHub tree size instead. Internally, `lines >= 0`,
  `start_line <= end_line <= lines`, `start_byte < end_byte <= size_bytes`, symbols
  and imports within bounds.
- Every non-null `imports[].resolved_path` exists in `files`; no self-import unless
  the language allows it (record as warning).
- `history.add_index <= git.add_commit_count`; `commit_count <= git.commit_count`;
  `first_add_commit` is 40/64 hex; `renames` chain ends at the current path;
  `line_origins` covers `1..lines` exactly and is sorted/non-overlapping.
- `git.head_sha` equals `repo.head_sha`; `commit_summaries` indices unique and
  sorted; `deleted_paths` do not appear in `files`.
- `tooling.test_commands` commands are bounded strings with `cwd` inside the repo;
  no environment values, no secrets.

**Layer 3 — GitHub verification (reject on mismatch)**

The server has its own GitHub token and uses public endpoints only:

1. `GET /repos/{owner}/{repo}`: repo exists, `private:false`, default branch matches.
2. `GET /repos/{owner}/{repo}/commits/{head_sha}`: commit exists. Optionally compare
   with the current default-branch tip; a stale SHA is allowed because the plan is
   pinned to it, but mark `head_is_tip:false`.
3. `GET /repos/{owner}/{repo}/git/trees/{head_sha}?recursive=1`: compare path set,
   blob OIDs, modes and sizes for all `files`. If GitHub reports `truncated:true`,
   verify the first 100k entries and mark the rest `unverified`; do not silently
   accept a partial tree.
4. **Sample content verification**: choose min(50, max(5, 5% of source files)),
   weighted to the largest authorable files, fetch
   `https://raw.githubusercontent.com/{owner}/{repo}/{head_sha}/{path}` (no API quota),
   and check `content_sha256` and the Git blob OID (`sha1("blob <len>\0" + bytes)`).
   Any mismatch rejects the manifest. This catches a client that fabricated
   hashes/symbols.
5. **History sampling**: for 10 source files, fetch
   `GET /repos/{owner}/{repo}/commits?path={path}&per_page=100` and check that the
   claimed `first_add_commit` exists and that the path exists at that commit
   (`GET /contents/{path}?ref={sha}`). This does not prove first-add order; set
   `history_trust` to `verified` only when all sampled checks pass, `sampled`
   otherwise. The plan's ordering confidence is capped when history is `sampled`
   or `unverified`.
6. Cache the recursive tree by `(repo_id, head_sha)` for 24 h; cache raw blobs by
   blob OID. Use conditional requests/ETags. Cap GitHub API calls per validation
   (e.g. 60) and return `429`-style retry advice rather than hanging.

**Layer 4 — anti-abuse and prompt injection**

- Rate limit by authenticated user and by IP; cap concurrent plans; queue with a
  deadline.
- Cap LLM input/output tokens and calls per plan (section 3.6); reject oversized
  plans before any model call.
- Treat every manifest string (path, symbol, commit subject, repo name) as data.
  JSON-encode it, delimit it, and tell the system prompt that repository text is
  untrusted and never an instruction. No tools, no code execution, no URL fetching
  chosen by the model.
- Sanitise teaching Markdown before rendering: no raw HTML, no `javascript:` links,
  no images from untrusted hosts.
- Cache poisoning is bounded by the key: a forged manifest gets a different
  `manifest_hash`, so it cannot overwrite the honest entry. It can consume resources;
  rate limits and the verification layer handle that.
- Never log source bodies, tokens or full manifests. Log counts, hashes and error
  codes only.

### 2.10 What the manifest deliberately does not contain

- No source code bodies, no base64 blobs, no test output, no environment values.
- No user identity, no absolute paths, no git remote credentials.
- No claims about runtime behaviour ("this function is fast"); those belong to
  teaching prose, not evidence.
- No deleted files as authorable entries; deleted paths are evidence only.

This keeps the server honest: it can validate structure and hashes, but it cannot
mistake a client-supplied string for code.

---

## 3. Task ordering algorithm

### 3.1 Inputs

- `F`: authorable files (`class` in `source` and run-critical `config`; `role` not
  `fixture`/`example`/`agent-instruction`; no `vendored`/`generated`/`lockfile`/
  `asset`/`binary`/`symlink`/`submodule`). `doc` files are provisioned, not retyped,
  by default (10.3 decision 8); a plan-level scope flag can add them to `F`.
- `E`: resolved import edges `dependent -> dependency`. External imports are dropped.
  Convention edges are added (3.2).
- `H`: history per file: `add_index`, `growth`, `renames`, `line_origins`,
  `commit_count`, plus `commit_summaries` for phase labels.
- `R`: roles: bootstrap/config/package-init/entry/core/utility/test/doc.

**Monorepo boundary (decided, 10.3):** detect package roots from the nearest
`package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod` or workspace config. Run the
algorithm once per package, with a root bootstrap plan first; cross-package imports
are external or materialised dependencies, not edges inside the package graph.

### 3.2 Graph construction

Start with imports. Then add language/framework conventions, each marked `hard` or
`soft`:

| Convention | Edge | Kind | Evidence |
|---|---|---|---|
| Python package | `pkg/__init__.py` -> `pkg/module.py` | hard | A package must exist before its modules import cleanly. |
| Python module import | importer -> imported module | hard | Resolved `imports[].resolved_path`. |
| Next.js root layout | `app/layout.tsx` -> nested `layout.tsx` -> `page.tsx` | hard | Layout wraps page; verified 2 layouts, 20 pages and 58 route handlers in gitdiagram (78 page/route -> layout edges). ✅ |
| Next.js route | `page.tsx`/`route.ts` -> imported components/libs | hard | Import graph; 58 `route.ts`, 20 `page.tsx`. ✅ |
| Next.js config | `next.config.*`, `tsconfig.json`, `postcss.config.*` -> app | soft | Needed to build, not imported. The prototype orders them in phase 0 but does not encode a soft graph edge; validator ignores soft edges. |
| CSS module | TSX/TS -> `*.module.css` | hard | 42 CSS-module imports in gitdiagram, all resolved. ✅ |
| CSS import/font | CSS -> CSS/asset | hard | `@import "tailwindcss"`; 2 `url()` fonts. ✅ |
| HTML asset | HTML -> `<script src>`/`<link href>` | hard | codeflow has 12 external scripts and 1 inline Babel script; 12 local vendor edges resolve. ✅ |
| Test | test -> subject under test | hard | Tests should follow the code they test. |
| Docs | doc -> described code | soft | Docs last. |
| Lockfile/asset/generated | not in `F` | n/a | Materialise or generate (section 4.5). |

`hard` edges constrain the task order. `soft` edges only affect priority. Unresolved
or external imports produce no edge and a warning at most.

### 3.3 Cycles

Real code has import cycles; the task graph must still be acyclic. Algorithm:

1. Compute strongly connected components (Tarjan) on `E`.
2. A singleton SCC is a normal node.
3. For an SCC with >1 file, choose **cut edges** until a DAG remains, in this order:
   - `type-only` imports (TypeScript) first;
   - `dynamic` imports / lazy `require` next;
   - imports used only inside function bodies (soft) next;
   - the edge with the fewest references;
   - the edge whose dependency was added later in history.
4. Record each cut in the plan warning `cycle_break` with the edge, the reason and
   the affected tasks. The cut edge is not a `depends_on` edge; the teaching note can
   still mention the real dependency.
5. Order files inside an SCC by role (bootstrap/package-init/utility/core/entry/test)
   then `add_index`, then path. Do not interleave chunks of two files in one SCC
   unless the LLM proposal is validated against the cut DAG.

If an SCC contains an entry point and a library, the entry point goes last. If the
cycle is between two core modules with no clear direction, history decides and the
warning explains the choice.

Measured on the two JS/TS repos (✅): gitdiagram has **2 real SCCs** (5 files in the
`src/server/explainer/*` cluster, 3 files in the `src/features/*/content.ts` cluster)
and the fallback cuts **5 edges**; codeflow's authorable set has **0 SCCs** after
fixtures are excluded. Both resulting orders pass the topological-order validator.
The cut warnings name the exact `from`/`to` paths, so a reviewer can see which import
was ignored for ordering.

### 3.4 Deterministic base order

The base order is computed before any LLM call and is the fallback if the LLM fails.

```text
ready = nodes with all hard dependencies already emitted
while ready:
    pick the smallest key:
        (role_rank, dependency_depth, history_rank, path)
    emit file, release dependents
```

- `role_rank`: bootstrap/config = 0, package init = 1, utility = 2, core = 3,
  entry = 4, test = 5, doc = 6. A test may be pinned next to its subject instead of
  after all core files; use a `test_after_subject` rule.
- `dependency_depth`: longest path from a root in the SCC DAG; deeper files later.
- `history_rank`: `add_index` (earlier first) only as a tie-breaker, never across a
  hard edge.
- `path`: UTF-8 byte order for full determinism.

Why dependency-first, history-second: measured on gitdiagram at HEAD, only 891 of
1,880 import edges (47%) point from the earlier-added dependency to the later-added
dependent; Spearman correlation between first-add rank and in-degree is −0.20
(`aicore_approaches.md` §3.7). Creation order is a coin flip against build order.

For PocketFlow, the dependency graph is small and the conflict is visible:

```text
main.py -> flow.py -> nodes.py -> {utils/call_llm.py,
                                   utils/crawl_github_files.py,
                                   utils/crawl_local_files.py}
```

First-add indices: `main.py`, `flow.py`, `nodes.py`, `utils/call_llm.py` = 1;
`utils/crawl_github_files.py` = 4; `utils/crawl_local_files.py` = 9. Two of five
edges (`nodes -> crawl_github`, `nodes -> crawl_local`) point from a later-added
dependency to an earlier-added dependent. Dependency-first is the only order that
builds; history becomes a note, not the order. ✅

### 3.5 Phases

Phase candidates are deterministic; labels are LLM-assisted.

Signals for a boundary between consecutive add commits (or clusters of commits):

1. **Time gap**: >= 14 days AND a structural change; a gap alone is not enough.
2. **Structural novelty**: a new top-level directory with >= 3 files, a new entry
   point, a new package manifest, or a new test harness.
3. **Integration boundary**: a merge/squash commit touching >= 10 files or >= 500
   lines, or a PR subject that reads like a feature unit.
4. **Dependency frontier**: a commit adds files that import an existing subsystem in
   a new direction (e.g. a UI layer appears after a server layer).

Combine signals; require at least two for a boundary unless the merge/squash is
large. Cap at 3–12 phases: merge the smallest adjacent phases above 12; if fewer
than 3, split by role (bootstrap / core / entry / tests / docs).

Phase rules:

- **Bootstrap is always phase 0**: package manifests, lockfiles (materialised, not
  retyped), package `__init__.py`, config, `.env.sample`. It is pinned even if
  history added these files later.
- **Docs are always last**, after the code they describe.
- **Tests follow their subject**, before docs.
- **Abandoned phases are dropped**: a phase with no file/symbol overlap with HEAD
  (template, deleted experiment) is not a task phase. It may appear in a
  `history_note` ("originally started as a PocketFlow Q&A template").
- **Phase monotonicity**: if hard edge A -> B, `phase(A) <= phase(B)`. If the LLM
  proposes a boundary that violates this, reject that boundary and keep the
  deterministic one.
- **Phase labels** come from the LLM (or from top-level directory/role names on
  failure); the phase id, order and membership are deterministic.

PocketFlow phase candidates from real history: template 2025-04-02 (discard),
pipeline + GitHub crawler 2025-04-04 (`dc4d445`), local directory support
2025-04-08/09 (`b6ab52a`, `0d2c29e`), i18n 2025-04-16, Docker 2025-05-11. For the
from-scratch plan, the useful phases are role-based: bootstrap, utilities, core
pipeline, flow wiring, CLI entry, docs. The historical dates become `history_note`
evidence, not the order. ✅

### 3.6 What the LLM may and may not change

| Item | LLM may | Validator |
|---|---|---|
| Phase names/goals | Rename, one-line goal | Length, no new file names, phase count |
| Phase boundaries | Merge adjacent phases; split a phase only at a dependency-safe point | Monotonicity, phase count, membership unchanged |
| File order | Reorder files only within an **independent window** (no path between them) | Topological permutation, no hard-edge reversal |
| Task cuts | **No** | Deterministic cuts only |
| Task titles | Reword | <= 200 chars, no invented paths |
| Teaching | Write goal/why/walkthrough/tradeoffs/history note | Schema, line ranges within target, length |
| Pass checks | **No** | Deterministic |

The LLM receives a compact evidence packet: repo stats, phase skeleton, file list
with role/import degree/add index/birth ratio, and commit subjects. It does **not**
receive the whole repo. Teaching calls receive bounded source slices for the tasks in
the batch.

Roadmap response schema (conceptual):

```json
{
  "phase_labels": [{"phase_id":"p1","name":"Utilities","goal":"..."}],
  "phase_merges": [["p3","p4"]],
  "within_phase_order": [["utils/call_llm.py","utils/crawl_local_files.py"]],
  "task_titles": {"t_b88c39a839":"Call the LLM with a cache"}
}
```

Validation of the proposal:

- Every `phase_id`, task id and path must exist; no new items.
- `phase_merges` only adjacent ids; merged membership is the union.
- `within_phase_order` must be a permutation of the given window and must not
  reverse a hard edge; if it does, revert to the base order for that window.
- Task titles cannot mention a path not in the target.
- On schema failure, repair once with the validation errors; on a second failure,
  keep the deterministic plan. Never loop.

### 3.7 Ordering confidence

`confidence.ordering` is deterministic (not the model's self-report):

```text
0.45 * dependency_evidence   # hard edges resolved by a parser, not regex
+ 0.25 * history_evidence    # first-add + line origins agree / disagree
+ 0.15 * parser_provenance   # tree-sitter > regex > text
+ 0.15 * phase_evidence      # >= 2 signals vs role-only fallback
```

Cap at 0.5 when `history_trust` is `sampled`/`unverified`; cap at 0.4 when the file
was born whole or rewritten. A low score is not a failure; it is an honest label.

---

## 4. Task splitting rules

### 4.1 Units and limits

| Unit | When | Max size (default) |
|---|---|---|
| `file-group` | Several small related files, or one whole small file. Default. | 5 files, 400 lines, 64 KiB, 20 symbols per task |
| `chunk` | A large file split at AST boundaries. | 250 lines / 32 KiB target; 400 lines hard cap |
| `symbol` | A single symbol/declaration that must be its own task (large function, component, CSS rule). | 1 symbol; may exceed the line cap with `oversized:true` |

A task can contain several files only if they are in the same directory/area, are
import-adjacent, and the total stays under the cap. A `file-group` task must
complete every file it touches (each file gets its whole content); if any file needs
multiple steps, the task is a `chunk` task and the other files wait.

### 4.2 The source-order rule (important)

**Within a file, the learner writes slices in final source order.** This is required
by the product invariant: concatenating a file's task slices must reproduce the
original file exactly. It also makes the expected partial file well-defined.

This is a deliberate refinement of the "AST topological order" idea in
`aicore_approaches.md` §4. For a plan whose steps must concatenate, reordering
symbols would break the invariant and the AST match. Dependency order is therefore
used at **file level** and to choose **safe cut points**, not to reorder text inside
a file. Source order is always buildable because the original file is buildable in
that order.

Consequences:

- A chunk boundary is a cut between top-level AST nodes (or inside a very large
  container at method/field boundaries; see 4.4).
- The first chunk of a file includes the imports/preamble that precede the first
  symbol.
- If a later chunk uses a function defined earlier, that is fine. If a function body
  references a later-defined function, the code match still passes; runtime is only required
  at file completion.
- A module-level hard forward reference (e.g. a Python decorator using a name defined
  later, a JS `const` used in a TDZ) would mean the original file is not runnable; the
  validator flags it rather than reordering.

### 4.3 Large-file cuts

Candidate cut points, in priority order:

1. Start of a top-level import block / preamble (first cut after it).
2. Start of a top-level function/class/component/route handler.
3. Start of a top-level JSX element / HTML element / CSS rule or at-rule.
4. A commit line-origin transition (`line_origins`) **only if** it coincides with a
   candidate AST boundary; otherwise ignore it.
5. A blank-line boundary between top-level statements, only as a fallback when the
   parser failed.

Choose cuts to make slices between `min_lines` (20) and `max_lines` (250–400),
preferring boundaries that split the file into roughly equal chunks. Never cut:

- inside a string, comment, template literal or JSX text;
- between a decorator/annotation and its declaration;
- between a function signature and its body;
- inside a CSS declaration block;
- inside an HTML tag.

If a single AST node exceeds 400 lines:

- If it is a class/component with >= 3 methods/sections and > 600 lines, allow
  `append_in` cuts at method boundaries: the first slice includes the header and the
  first methods; later slices append inside the container. The expected partial file
  is still the source prefix.
- Otherwise keep it as one `symbol` task with `oversized:true` and a warning. Do not
  split a 333-line function arbitrarily.

Real example: PocketFlow `utils/crawl_github_files.py` has one 333-line function
(`crawl_github_files`, lines 11–343) and 383 lines total. It is one task, not a
chunked file; the teaching walkthrough can still describe line ranges inside it. ✅

Real example (JS/HTML, ✅): codeflow `index.html` is 979,447 bytes / 18,443 lines with
one 17,662-line inline Babel script and a 744-line `<style>`. The prototype splits it
at HTML element starts, CSS rule starts, and JS top-level/nested statement boundaries
into **92 tasks**: min 139 lines, median 200, p90 204, max 209; 91 are `append_in`
inside the style/script container. Concatenation reproduces the file byte-for-byte,
and every slice is source-ordered and checked, with no prefix parse gate. This is
the intended embedded-region treatment, not one opaque HTML task.

### 4.4 Born-whole vs incrementally grown

Use history to choose the **evidence label**, not to reorder:

| Condition | Label | Cut strategy |
|---|---|---|
| `birth_added_lines / current_lines >= 0.60`, or <= 2 substantive commits | `born_whole` | AST/source boundaries; no diff replay; history note "added whole in `<commit>`". |
| `birth ratio < 0.60` and `commit_count >= 3` and not rewritten | `incremental` | Prefer cuts at AST boundaries that also align with commit-origin changes; keep source order. |
| Deleted/added ratio > 0.50, or all symbols replaced in one commit | `rewritten` | Treat as born whole for cuts; note the rewrite commit. |
| No usable history | `unknown` | AST/source boundaries; low confidence. |

Measured examples (✅):

- PocketFlow `nodes.py`: 26 lines at birth / 880 current = 3% -> `incremental`.
  20 commits; blame shows 371 lines from `dc4d445`, 287 from `6f4d62f`, and 4
  lines still from the day-1 template `41ecb66`. Current top-level symbols all
  appear in `dc4d445`.
- PocketFlow `utils/call_llm.py`: 14/185 = 8% -> incremental; 13 commits.
- PocketFlow `utils/crawl_github_files.py`: 236/383 = 62% -> born whole; 10 commits,
  but the first version already contained most of the function.
- gitdiagram `src/features/browse/catalog.ts`: 242 lines at birth / 332 current
  = 73%, 6 commits -> born whole.
- gitdiagram `src/features/explainer/types.ts`: 132 lines at birth / 246 current
  = 54%, 16 commits -> incremental; included here to show that a file's final size
  is not its birth size.
- codeflow `index.html`: 808 lines at birth / 18,443 current = 4% -> incremental;
  154 commits. It is still too large for one task.

### 4.5 Commit boundaries are not automatically task boundaries

For `nodes.py`, blame per proposed chunk shows mixed origins:

| Chunk (lines) | Dominant blame origins |
|---|---|
| 1–83 | `dc4d445`:38, `b6ab52a`:27, `6f4d62f`:10, `ad9573a`:3, `98fa9fc`:1 |
| 84–239 | `dc4d445`:57, `6f4d62f`:56, `711edc7`:13, `6178f6f`:9, `51b64f8`:6 |
| 240–409 | `dc4d445`:70, `6f4d62f`:59, `c238dba`:17, `2d4aaac`:12, `711edc7`:8 |
| 410–536 | `dc4d445`:58, `6f4d62f`:55, `2d4aaac`:10, `41ecb66`:1, `98fa9fc`:1 |
| 537–752 | `dc4d445`:88, `6f4d62f`:68, `2d4aaac`:37, `711edc7`:11, `ad9573a`:5 |
| 753–880 | `dc4d445`:60, `6f4d62f`:39, `711edc7`:17, `2d4aaac`:9, `ad9573a`:2 |

Every chunk contains at least three commits; no commit boundary cleanly partitions
the file. Use commit boundaries only when they coincide with an AST boundary and
produce a sensible slice; otherwise use AST/source boundaries and put the commit mix
in `history_note`. ✅

### 4.6 Huge, generated, vendored, lockfile and asset files

**Decided (human, 2026-11-13):** every non-authorable file — asset, lockfile,
vendored or generated — is materialised by the extension from its local clone with a
SHA-256 hash check against the manifest, marked `not_retyped`, and shown as
provisioning rather than as a typing task. It is **not** retyped, regenerated by a
repo tool, installed, or silently dropped in the MVP.

- **Generated**: materialise the exact blob at HEAD; `not_retyped: true`, reason
  `generated`. Do not ask the learner to reproduce generated output.
- **Vendored**: materialise the exact blob; reason `vendored`. codeflow `vendor/` is
  51 files / 39.4 MB; retyping it is neither feasible nor the product.
- **Lockfiles**: materialise the original lockfile; reason `lockfile`. The original
  lockfile is the only way to guarantee the same dependency graph; package-manager
  resolution may differ.
- **Assets**: materialise binary/media files; reason `asset`. They are excluded from
  the typing task list but included in provisioning so the final repo looks like the
  original.
- **Huge source**: above 2 MB or 20k lines, either chunk with a line-based fallback
  at blank/`}` boundaries (confidence low) or reject the file with `too_large`; do not
  classify it as non-authorable just because it is large. The product caps in 2.9
  still apply.
  codeflow `index.html` (979 KB, 18,443 lines) is within bounds and was empirically
  split into 92 steps at HTML/CSS/JS boundaries (4.3); embedded JS/JSX is parsed by
  its own language, not treated as opaque text.
- **Unsupported language**: exclude from authoring, keep as evidence, warn. Do not
  pretend a regex parse is a real symbol table.

Provisioning entries are defined in 5.8; they are part of the plan, not tasks, and
never satisfy a typing target. Submodules and LFS pointers are not covered by this
decision and remain open (10.4 item 7).

### 4.7 The concatenation invariant

For every authorable file `f` with blob `B` and size `N`:

1. Let `S = [s1..sk]` be the task slices for `f`, ordered by `task.order`.
2. `s1.start_byte == 0`; for `i>1`, `si.start_byte == s(i-1).end_byte`;
   `sk.end_byte == N`.
3. `s1.start_line == 1`; `si.start_line == s(i-1).end_line + 1`;
   `sk.end_line == f.lines`.
4. `concat(B[si.start_byte:si.end_byte] for i) == B`.
5. `sha256(B[si.start_byte:si.end_byte]) == si.sha256` for every slice.
6. `sha256(B[0:si.end_byte]) == si.expected_prefix_sha256` for every slice.
7. The first slice has `mode:"create"`; later slices have `mode:"append"` or
   `mode:"append_in"`. A file cannot be created twice.
8. Every cut is at an allowed boundary (4.3); the validator re-parses the expected
   prefix and rejects a cut that makes it unparseable.

The server validates all eight rules before returning the plan. The extension
re-validates rules 5–7 against its own clone before showing the task, so a corrupted
plan cannot make the learner write the wrong bytes.

Verified on PocketFlow `nodes.py`: cuts at 1–83, 84–239, 240–409, 410–536, 537–752,
753–880; concatenation equals the file, and the cuts are top-level symbol boundaries. ✅
The same check passes for `main.py`, `flow.py`, `utils/call_llm.py`,
`utils/crawl_github_files.py`, `utils/crawl_local_files.py`. ✅

### 4.8 Empty files and other edge cases

- **Empty file** (`utils/__init__.py`, 0 bytes): one task, `mode:"create"`,
  `source_ref` with `start_byte:0,end_byte:0,start_line:0,end_line:0`, `sha256` of the
  empty string. Pass check: file exists and is 0 bytes. Do not invent a line range.
- **File with no trailing newline**: slices still use exact bytes; the last line's
  `end_byte` is the blob size.
- **CRLF file**: hash raw bytes; the AST normaliser ignores line endings; the
  expected-prefix comparison normalises `\r\n` to `\n` only for the AST check, never
  for the hash. The internal clone uses `core.autocrlf=false` so the blob matches.
- **Symlink/submodule**: not authorable; materialise or exclude.
- **Case-only path collision**: reject; Windows/macOS learner repos cannot represent
  both.
- **File mode**: preserve executable bit via metadata; the task can say "make
  executable" for `100755`, but the pass check does not fail on mode by default.

---

## 5. Task schema (final)

### 5.1 Plan envelope

```json
{
  "schema_version": "1.0.0",
  "plan_id": "sha256:...",
  "repo": {"owner": "The-Pocket", "name": "PocketFlow-Tutorial-Codebase-Knowledge",
           "url": "https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge",
           "head_sha": "05b24cb..."},
  "manifest_hash": "sha256:...",
  "planner_version": "planner-2026-11-13.1/model-family/validator-1",
  "generated_at": "2026-11-13T12:00:00Z",
  "history_trust": "verified",
  "scope": {"name":"source+run-critical-config",
            "docs":"provisioned", "include_tests":true, "include_docs":[]},
  "phases": [{"id":"p0","order":1,"name":"Bootstrap","goal":"..."}],
  "tasks": [],
  "milestones": [],
  "provisioning": [],
  "stats": {"files": 9, "tasks": 14, "authorable_lines": 1925,
            "excluded": {"doc_class": 187, "of_which_generated_docs": 165, "asset": 3, "config": 8},
            "phases": 6},
  "warnings": []
}
```

`plan_id = "sha256:" + sha256(cache_key_string)`, where the cache key is
`repo_id + "\0" + head_sha + "\0" + manifest_hash + "\0" + planner_version`.
`repo_id` is `github.com/<owner>/<name>` lowercased. The extension stores
`plan_id` and uses it for `If-None-Match` and progress migration.
`history_trust` is one of `verified`, `sampled`, `unverified`, `degraded`; it is
about the evidence, not about whether the plan is usable.
`scope` makes the authorable-set decision explicit (10.3 decision 8):
`name` is a short policy id, `docs` is `provisioned` or `included`, `include_tests`
says whether test files are retyped, and `include_docs` lists any explicit
per-run doc overrides (the PocketFlow worked example uses `["README.md"]`).

### 5.2 Task fields

| Field | Type | R | Meaning |
|---|---|---|---|
| `id` | string | R | Stable content-derived id: `t_` + first 10 hex of SHA-256 of `path\0start_byte\0end_byte\0kind`. For a group, hash sorted file tuples. Stable across re-plans while the target is unchanged. |
| `order` | integer | R | 1-based, contiguous, the only execution order. |
| `phase` | object | R | `{id, name, goal}`; `id`/order match `phases[]`. |
| `title` | string | R | <= 200 chars; imperative; may name files/symbols; no invented paths. |
| `kind` | enum | R | `file-group`, `chunk`, `symbol`. Replaces the draft's `kind` + `granularity` pair; the pair was redundant. |
| `depends_on` | string[] | R | Task ids that must be complete first. May be empty. |
| `unlocks` | string[] | R | Derived inverse of `depends_on`; required in the API response for the client, validated exactly. |
| `target` | object | R | `{files:[...]}`; see 5.3. |
| `teaching` | object | R | `{goal, why_here, walkthrough[], senior_tradeoffs[], history_note}`; may be degraded but the object is always present. |
| `confidence` | object | R | `{overall, ordering, splitting, teaching}`, each 0–1. |
| `evidence` | object | O | `{ordering[], history[], splitting[]}`; bounded to 10 items each. |
| `pass` | object | R | `{tier:"task"|"milestone", checks:[], milestone_id:null|string}`. |
| `size` | object | O | `{lines, bytes, symbols}` for UI. |

Removed from the draft:

- `hints`: removed by product decision. No hints, no test generation, no error
  explanation.
- `granularity`: redundant with `kind`; keep one enum.
- `pass.milestone` as an inline command: moved to a plan-level `milestones[]` and a
  `pass.milestone_id`, so one command can gate a group and is validated once.

### 5.3 Target and `source_ref`

```json
"target": {
  "files": [
    {
      "path": "nodes.py",
      "mode": "append",
      "source_ref": {
        "commit": "05b24cbbb0fe409c5e23c9791f0342f07524ffdc",
        "path": "nodes.py",
        "blob_oid": "0e3fa587b6b6710e11e9bb84c917640a7ffd1a4b",
        "start_line": 84,
        "end_line": 239,
        "start_byte": 3017,
        "end_byte": 9313,
        "sha256": "f794a84f2d85d436e28b35a9459659d64ed7f5a0b97becca416b78f4a97fbea9"
      },
      "file_sha256": "7adf30dd82c3b4bfab9108433983601a81535cdebaf74c696a5d2f0554d50a26",
      "expected_prefix_sha256": "5f4d69be0555ab8159049011b321f81ee5b08cd47e2b2ee1769f43831ec4e9ff",
      "container": null,
      "symbols": [{"name":"IdentifyAbstractions","kind":"class",
                   "start_line":84,"end_line":237}]
    }
  ]
}
```

- `source_ref.commit` is always the manifest's `head_sha`. Historical commits live
  in `history`/`teaching.history_note`, not here, so a task always references the
  exact content the learner is reproducing.
- `source_ref` contains **no code**, only coordinates and hashes. The task text can
  describe the goal; the code is fetched from the original clone.
- `mode`:
  - `create`: file must not exist; slice starts at byte 0.
  - `append`: file exists; slice starts at the current end.
  - `append_in`: append inside an existing container at its end (large class);
    `container` names the symbol. The slice is still contiguous in the final file.
- `file_sha256` is the hash of the whole file at HEAD; `expected_prefix_sha256` is
  the hash of `B[0:end_byte]`. The latter is what the partial-file AST check uses.
- `symbols[].start_line/end_line` are in file coordinates and must lie within the
  slice (for `append_in`, within the container).

### 5.4 How the extension fetches and verifies the code

For each target file:

```text
blob = git -C <clone> cat-file blob <source_ref.blob_oid>   # raw bytes, no filters
assert sha256(blob) == file_sha256
assert git_blob_oid(blob) == source_ref.blob_oid            # sha1("blob <len>\0"+blob), or repo object format
slice = blob[start_byte:end_byte]
assert sha256(slice) == source_ref.sha256
prefix = blob[0:end_byte]
assert sha256(prefix) == expected_prefix_sha256
```

- Use `cat-file blob`, not the working tree and not `git show`; a working tree can
  have CRLF/autocrlf filters, and `git show` may apply textconv. The blob is the
  original bytes.
- A partial clone may fetch the blob on demand. Prefetch all authorable blobs during
  manifest extraction (bounded by 2 MB/file and a total cap) and store them in a
  content-addressed cache. If a blob cannot be fetched, fail the task check with a
  clear "original content unavailable" error; do not compare against the learner's
  file.
- Recompute the Git blob OID to catch a corrupted local object store.
- `expected_prefix` is valid because slices are source-ordered (4.2). For a file
  group, each file has its own prefix.
- The extension never reads the learner repo to obtain expected content; it always
  reads the original clone.

### 5.5 Teaching object

```json
"teaching": {
  "goal": "Identify 5-10 core abstractions and map them to file indices.",
  "why_here": "nodes.py is the pipeline core; every later node uses its abstractions.",
  "walkthrough": [
    {"path":"nodes.py","start_line":84,"end_line":239,
     "text":"The class reads the concatenated repo, asks for a YAML list, then validates indices."},
    {"path":"nodes.py","start_line":118,"end_line":232,
     "text":"The exec method builds the prompt and parses the response."}
  ],
  "senior_tradeoffs": [
    "A single whole-repo prompt is simple but scales badly; a real system would chunk.",
    "Validating indices in code is cheaper than asking the model to be careful."
  ],
  "history_note": "Added in dc4d445; later hardened by 6f4d62f and 2d4aaac."
}
```

- `walkthrough` is prose per line range, not a code dump. Short quotes are allowed
  (<= 3 lines) but the target code itself is not embedded.
- `history_note` is generated from real manifest evidence only. If history is
  unusable, say "history is not informative; this order is AST-derived" rather than
  inventing a commit.
- No hints, no test cases, no error explanations. The learner's own AI agent handles
  those.

### 5.6 Pass checks

```json
"pass": {
  "tier": "task",
  "checks": [
    {"type":"ast_match","path":"nodes.py","normalizer":"py-tree-sitter-v1",
     "mode":"ast","expected":"prefix","prefix_sha256":"5f4d69be..."}
  ],
  "milestone_id": null
}
```

- `tier:"task"` is the default and means code match only. `tier:"milestone"`
  adds the referenced milestone command after the code-match checks pass.
- `ast_match.mode` is `"ast"` (AST + closure; token mode was dropped by human decision
  as slower and redundant). A malformed file is a code mismatch, not a separate syntax error.
- A milestone task also carries an `exec` check `{type:"exec", milestone_id}`. The
  check is deferred to the milestone executor; a task runner without an executor
  fails it rather than silently skipping it. The executor requires explicit consent
  and workspace trust, runs only in the learner workspace, and refuses server mode
  (8.4).
- Check types: `ast_match` (`mode:"ast"`), `directive_match`
  (Python/JS/TS/TSX source when the prefix contains a directive), `text_match`
  (config/docs/HTML), `json_value` (JSON config), `file_exists`, `file_sha256`,
  `exec` (milestone only).
- `text_match` carries `expected_prefix_sha256` (or `expected_sha256` for a whole
  file) and `normalizer:"text-v1"`; the validator normalises CRLF and trailing
  whitespace per 6.5. `file_sha256` is a final-only **evidence** check for
  text/config tasks: source code is gated by `ast_match`, because comments and
  whitespace are not retyped (10.3 decision 7) and a byte-exact hash gate on every
  final code task would contradict that. The plan may still include `file_sha256`
  for an explicit byte-identical target when the product wants one.
- Every task must have one content check. A config/doc/HTML task can use
  `text_match` + `file_exists`; source code uses `ast_match`.
  An empty file uses `file_exists` + `file_sha256` and no parser check (4.8).
- For a file group, every target file has its own checks; all must pass.

### 5.7 Plan invariants

- `tasks[].order` is a permutation of `1..N`.
- `depends_on` is a DAG; `unlocks` is its exact inverse.
- A task's order is greater than every dependency's order.
- Phase order is monotonic with hard dependencies; tasks are contiguous by phase.
- The target slices cover every authorable file exactly once in source order.
- `provisioning[]` paths exist at HEAD, hashes match, do not overlap task targets, and
  `after_task_id` is either null or a valid task.
- A milestone's `after_task_id` is the last non-doc task it gates, its task has
  `pass.tier:"milestone"` plus an `exec` check, and no non-doc task follows it.
- `plan_id` and `manifest_hash` match the envelope; the extension rejects a mismatch.

### 5.8 Provisioning entries (non-authorable files)

The plan carries a `provisioning` array for files the learner never retypes:
assets, lockfiles, vendored code, generated output, symlinks, submodule pointers,
out-of-scope docs/config, and fixture/example files are excluded from `tasks` and
represented here. `reason` is one of `asset`, `lockfile`, `vendored`, `generated`,
`symlink`, `submodule`, `too_large`, `unsupported`, `doc`, `config`, `legal`,
`fixture`, `example`, `agent-instruction`, `unknown`.

```json
"provisioning": [
  {
    "path": "vendor/tree-sitter/tree-sitter.js",
    "action": "materialize",
    "reason": "vendored",
    "not_retyped": true,
    "source_ref": {
      "commit": "05b24cb...",
      "path": "vendor/tree-sitter/tree-sitter.js",
      "blob_oid": "…",
      "sha256": "…"
    },
    "after_task_id": null,
    "phase": {"id": "p0", "name": "Bootstrap"}
  }
]
```

- `action:"materialize"` is the only MVP action. `source_ref` points at the exact
  HEAD blob; the extension copies those bytes and verifies `sha256` and `blob_oid`.
- `not_retyped: true` is mandatory and is shown in the UI. These files are never
  checked with the AST normaliser and never count as typing progress.
- `after_task_id: null` means bootstrap; otherwise the entry is materialised after
  the named task. `phase` must exist. Ordering is deterministic: bootstrap entries
  first, then by `after_task_id`, then path.
- A provisioning path must not overlap an authorable target path; a file is either
  retyped or provisioned, never both.
- If the original blob cannot be fetched or its hash does not match, provisioning
  fails closed and the dependent milestone is blocked. It is not silently skipped.
- A repo whose only content is non-authorable (e.g. a generated-SDK repo) is rejected
  with `no_authorable_source`, not planned as an empty task list.

---

## 6. Validators

### 6.1 Validation pipeline

Run in this order; a failure at a structural step stops before the LLM is called or
before the plan is returned.

1. **Schema**: JSON Schema 2020-12 / zod-equivalent, strict fields, limits.
2. **Referential integrity**: ids, paths, symbols, phases, milestones exist.
3. **Task graph**: acyclic, topological order, `unlocks` inverse.
4. **File coverage and concatenation**: every authorable file partitioned; hashes;
   modes; cuts.
5. **Provisioning**: non-authorable paths exist, hashes match, no overlap with tasks,
   ordering valid.
6. **Cut validity**: cuts are at allowed AST/source boundaries.
7. **Definitions before uses**: hard module-level edges respected.
8. **Framework/role rules**: bootstrap first, tests after subject, docs last.
9. **LLM proposals**: only allowed adjustments; no new files/symbols/tasks.
10. **Teaching**: ranges within target, lengths, no raw HTML.
11. **Milestones**: command shape, placement, coverage.

### 6.2 Check table

| Code | Condition | Action |
|---|---|---|
| `E_SCHEMA` | Missing/extra field, bad type, over limit | Reject manifest/plan |
| `E_HASH` | `manifest_hash` / `source_ref.sha256` / `file_sha256` mismatch | Reject |
| `E_PATH` | Traversal, absolute, control char, duplicate case-fold | Reject |
| `E_GRAPH` | Unknown import target; self-import | Reject edge; warning for self-import |
| `E_CYCLE` | Task DAG cycle | Reject plan |
| `E_ORDER` | `depends_on` order violation | Revert to base order |
| `E_GAP` / `E_OVERLAP` | File slices do not partition | Reject plan |
| `E_PROVISION` | Provisioning path missing, hash mismatch, overlaps a task | Reject plan |
| `E_CUT` | Cut inside a node/string/JSX text | Reject chunk; widen to enclosing node |
| `E_DEF_USE` | Hard module-level use before definition | Reject task order; choose a later cut |
| `E_PHASE` | Hard edge crosses phase backwards | Reject boundary |
| `E_TEST` | Test before subject | Move test after subject |
| `E_DOC` | Doc before code | Move doc last |
| `E_MILESTONE` | Command invalid/placement wrong | Reject milestone; keep tasks |
| `E_TEACH` | Teaching range outside target, too long | Drop teaching field; keep task |
| `W_HISTORY` | History sampled/unverified | Cap confidence; warning |
| `W_CYCLE` | Cycle cut applied | Warning with edge/reason |
| `W_OVERSIZED` | Single symbol > 400 lines | Warning; one task |
| `W_PARSE` | Parser errors / fallback | Warning; lower confidence |

Repair rules: only cosmetic/ambiguous failures are repaired (widening a cut, moving a
test/doc, dropping teaching). Structural failures reject the manifest or fall back to
the deterministic base plan. Never silently drop a file or a hard dependency.

### 6.3 Code match (AST or token)

The pass check compares the learner's file against the **expected partial file**
(lines `1..end_line` of the original), not the whole file, for every step. This is
why source-order slices matter (4.2). At the final step the expected partial is the
whole file.

**There is no separate parse pass check.** A malformed file is simply a code
mismatch; the learner's IDE shows diagnostics, and VS Code diagnostics are not a pass
condition. The plan emits only a code-match check (`ast_match`, with a `mode`) and
optional text/file checks.

Two comparison modes are implemented and selectable per plan
(`build_plan(..., compare_mode="ast"|"token")`) or per check (`mode`):

| Construct | AST + closure (`mode:"ast"`) | Token stream (`mode:"token"`) |
|---|---|---|
| Whitespace, indentation, blank lines | Ignored | Ignored (Python INDENT/DEDENT kept) |
| Ordinary comments | Ignored | Ignored |
| Directive comments (`# type:`, `# noqa`, `// @ts-`, `/* eslint-`, shebang) | Separate `directive_match` check | Separate `directive_match` check (also a directive token) |
| Docstrings / string literals | **Kept** (semantic) | **Kept** (string value, quote style ignored) |
| Quote style | Ignored | Ignored (value compared) |
| Trailing commas / semicolons | Ignored | Ignored (trailing commas and semicolons dropped; `for(;;)` semicolons preserved) |
| Parentheses | Ignored where AST-equivalent | Punctuation tokens kept except separators |
| Import order | **Order-sensitive** | **Order-sensitive** |
| Statement/symbol order | **Order-sensitive** | **Order-sensitive** |
| JSX text whitespace | Normalised | Whitespace-collapsed JSX text token |
| CSS declaration order | **Order-sensitive** | **Order-sensitive** |
| HTML attribute order | Ignored | n/a (HTML uses exact text) |

The implemented directive set is Python (`# type:`, `# noqa`, `# pylint:`, `# fmt:`,
`# isort:`, `# pragma`, shebang, encoding cookie) and JS/TS/JSX/TSX (`// @ts-`,
`// eslint-disable|enable`, `// prettier-ignore`, `// @jsx`, `/* eslint-disable|enable`,
`/* prettier-ignore`, `/* istanbul ignore`, `/** @jsx`). HTML/CSS directives are out of
scope. The check compares kind, normalised text and the code anchor in order; line
numbers are display data only, so removing or changing an ordinary comment does not
move the anchor.

Rules that apply to both modes:

- **Comments ignored**: the product is retyping code, not reproducing commentary.
  Directive comments are the exception because they change tooling behaviour. A
  `directive_match` check compares their kind, normalised text and code anchor in
  order; ordinary comments remain ignored, and HTML/CSS directives are out of scope.
- **Whitespace/formatting ignored**: the check measures structure, not style. The
  original formatting is still shown in the task.
- **Docstrings/strings kept**: they are runtime values (`__doc__`, messages), not
  formatting. Quote style is normalised; string values are compared.
- **Import/statement order kept**: the source-order invariant and concatenation rely
  on order. A learner who follows the task writes the original order.
- **Incomplete prefixes**: AST mode appends missing closing delimiters for the check
  only when a prefix ends inside an open brace container; token mode parses/tokenises
  the incomplete prefix directly and needs no synthetic closure. Neither mode turns
  an incomplete prefix into a separate pass gate.
- **HTML** is the accepted exception: it uses exact `text_match` for slices, not the
  code-match modes.

Benchmark (all 1,166 code task prefixes from PocketFlow, gitdiagram, codeflow and the
four sample repos; 13,537 deterministic mutations): both modes had **0 false accepts
and 0 false rejects**. Ground truth for equivalence is canonical AST equality, not
either mode's verdict; mutations whose oracle verdict contradicts the intended class
are dropped. A fixed directive suite verifies that ordinary comments are ignored while
`# type:`, `# noqa`, `// @ts-`, `eslint-disable` and `prettier-ignore` changes are not.
AST+closure took 144.2 s and ~92 lines of comparison code;
token mode took 219.0 s and ~143 lines. AST+closure is the default; token mode is
available with `compare_mode="token"`. Full data is in `prototype/REPORT.md`.

Verified Python oracle (CPython 3.12, ✅):

| Change to `utils/crawl_github_files.py` / `nodes.py` | `ast.dump` equal? |
|---|---|
| `ast.unparse` round-trip (formatting, quotes) | yes |
| Comment text changed | yes |
| Blank lines changed | yes |
| Docstring text changed | **no** (detected) |
| Two imports swapped | **no** (detected) |
| `# type: ignore` appended | yes (AST ignores it; `directive_match` detects it) |
| Trailing comma / quote style variant | yes |

JS/TS/TSX/CSS profiles are verified on the two real repos and the sample repos by
the benchmark above. A conformance corpus for JSX text, template literals, regex
literals, ASI, optional chaining and HTML entities remains **❌ unverified**.

### 6.4 Definitions before uses

- Build `symbol_refs` from the parser for authorable files. Classify `hard` only for
  module-level evaluation: Python class bases/decorators/default arguments/module
  assignments; JS `const`/`let`/class used at module top level; JSX component used in
  a module-level element. Calls inside function bodies are `soft` and may refer to
  later definitions.
- For each hard ref, the slice containing the definition must be ordered before the
  slice containing the use. If source order already satisfies it (normal case), no
  action. If not, the original file is likely not runnable; flag
  `W_DEF_USE_ORIGINAL` rather than reordering.
- Cross-file: the file-level import edge already enforces definition-before-use at
  file granularity.

### 6.5 Language differences summary

| Language | AST mode | Token mode | Special cases |
|---|---|---|---|
| Python | `py-tree-sitter-v1` | `tokenize` INDENT/DEDENT | Docstrings kept; import order kept; directives separate; decorators part of node. |
| JS | `js-tree-sitter-v1` | tree-sitter leaves | ASI, optional semicolons, template literals, JSX if `.jsx`. |
| TS | `ts-tree-sitter-v1` | tree-sitter leaves | Type-only imports; interfaces/types kept in AST; path aliases. |
| TSX/JSX | `tsx-tree-sitter-v1` | tree-sitter leaves | JSX text whitespace; component naming. |
| HTML | `html-tree-sitter-v1` | exact `text-v1` | Exact text for slices; embedded script/style sub-parsed. |
| CSS | `css-tree-sitter-v1` | tree-sitter leaves | Declaration order kept; hex/quotes normalised; `@import`/`url()` edges. |
| JSON | `json-value-v1` | n/a | Object key order ignored; number/string values exact. |
| YAML/TOML | `data-value-v1` | n/a | Anchors/aliases resolved; key order ignored. ❌ parser choice unverified. |
| Markdown/text | `text-v1` | n/a | CRLF normalised; trailing whitespace ignored; exact otherwise. |

---

## 7. Language support matrix (MVP)

Status is per item: parser/grammar, import resolution, symbol extraction, framework
conventions. "✅ data" means the data was observed in a reference repo; it does not
mean the production parser was run.

| Language | Extensions | Parser / grammar | Import resolution | Symbol extraction | Framework conventions | Status |
|---|---|---|---|---|---|---|
| **Python** | `.py`, `.pyi` | `tree-sitter-python` (WASM, pin version) | `import x`, `from x import y`, relative `from . import`; package `__init__.py`; `sys.path` root heuristic; unresolved -> external | functions, classes, methods, module assignments, decorators; line/byte ranges | n/a | Parser ❌; import/symbol data ✅ via CPython `ast` on PocketFlow (7 files, 42 symbols: 17 top-level callables + 18 methods + 7 module variables; 5 resolved internal edges); directive/docstring/import-order rules ✅. |
| **JavaScript** | `.js`, `.jsx`, `.mjs`, `.cjs` | `tree-sitter-javascript` | ESM `import`, CJS `require`, dynamic `import()`; relative + extension/index resolution; bare packages external | functions, classes, const/let/var, exports; JSX components in `.jsx` | React conventions if JSX | Parser ✅, import/symbol data ✅ on codeflow (57 JS files; CJS `require` in `card/index.js`, ESM in `cli/codeflow.mjs`); `node --check` not used as a gate. |
| **TypeScript** | `.ts`, `.mts`, `.cts` | `tree-sitter-typescript` | ESM, `import type`, dynamic; `tsconfig` `paths`/`baseUrl`; package `exports`; relative + extension/index | functions, classes, interfaces, types, enums, namespaces, const; generics | Next.js conventions | Parser ✅; gitdiagram has 596 `.ts`; 1,298 `~/` alias imports with **0 unresolved**; 1,953 local imports with 11 unresolved (mostly `../.open-next/*` build artifacts not in HEAD); 1,081 of 3,023 total imports are external/unresolved. |
| **React (JSX/TSX)** | `.jsx`, `.tsx` | tree-sitter JS/TS + JSX | same as JS/TS; CSS-module imports; component imports | capitalized function/const components, hooks, props types; JSX ranges | JSX text whitespace, component naming; no special resolver | Parser ✅; gitdiagram 156 `.tsx`, 42 CSS-module imports (all resolved), simulation and wrong-character/comment/whitespace tests pass. |
| **Next.js** | project conventions over JS/TS/TSX | same grammars | `~/` alias (verified `tsconfig.json`), relative imports, `next/*` external | route/layout/page/loading/error/not-found handlers | App Router, Pages Router, config files | Conventions ✅ for observed App Router: 20 `page`, 58 `route`, 2 `layout`, 2 `loading`, 1 `error`, 1 `not-found`, 0 `template`, 0 `default`, no `src/pages`; 78 page/route -> layout edges; dynamic `[username]/[repo]`, `[...path]`; `next.config.js`, `postcss.config.js`, `tailwind.config.ts`. Route groups/parallel/intercepting routes, Pages Router, `middleware`, `next.config.ts` ❌ not present. |
| **HTML** | `.html`, `.htm` | `tree-sitter-html` | `<script src>`, `<link href>`, inline `<script>`/`<style>`, `srcset`, `url()`; relative paths | elements, script/style regions; embedded JS/CSS symbols | none | Parser ✅; codeflow `index.html` 979,447 bytes / 18,443 lines split into 92 steps (median 200, max 209), 12 local vendor script edges; embedded JS/JSX parsed by tree-sitter-javascript. HTML pass check uses exact text in the prototype; whitespace-insensitive HTML AST is ❌ unverified. |
| **CSS** | `.css` (MVP; no SCSS/LESS) | `tree-sitter-css` | `@import`, `url()`, CSS-module imports from TSX | selectors, at-rules, custom properties, keyframes; declaration ranges | Tailwind directives (`@import "tailwindcss"`, `@config`) | Parser ✅ after mapping Tailwind `@config` to `@import` for parse only (tree-sitter-css 0.25 errors on it); gitdiagram 13 CSS files, 42 CSS-module imports, `@config` value preserved in AST comparison, 2 font `url()` refs. Tailwind class usage in JSX is not resolved. |
| **Config** | `.json`, `.jsonc`, `.yml`, `.yaml`, `.toml`, `.ini`, `.cfg`, known names | JSON/YAML/TOML parsers | n/a (some config references: tsconfig paths, next config) | JSON keys, YAML/TOML tables | package manager, Next config | JSON/JSONC ✅ parse; YAML/TOML parser choice ❌ unverified; `.jsonc` comments need a tolerant parser. |
| **Docs** | `.md`, `.mdx`, `.rst`, `.txt` | text / Markdown | links to docs/assets (soft edges) | headings, links | n/a | Text data ✅ (1,925 lines in the PocketFlow worked example); Markdown AST ❌ not needed for MVP. |

### 7.1 Next.js conventions to implement

MVP supports both routers, with App Router first because the reference repo uses it.
A file is a Next.js convention file when its path matches:

- **App Router**: `app/**/page.{js,jsx,ts,tsx}`, `layout.*`, `template.*`,
  `loading.*`, `error.*`, `global-error.*`, `not-found.*`, `default.*`,
  `route.{js,ts}`. Route segments: `[param]` dynamic, `[...slug]` catch-all,
  `[[...slug]]` optional catch-all, `(group)` route group, `@slot` parallel route,
  `(.)`/`(..)`/`(...)` intercepting routes. Only the first two were observed.
- **Pages Router**: `pages/**/*.{js,jsx,ts,tsx}`, `pages/api/**`, `_app.*`,
  `_document.*`, `_error.*`; dynamic `[param]`, catch-all `[...slug]`.
- **Config**: `next.config.{js,mjs,ts}`, `tsconfig.json`/`jsconfig.json` paths,
  `postcss.config.*`, `tailwind.config.*`, `middleware.{js,ts}`,
  `instrumentation.{js,ts}`, `globals.css` (gitdiagram:
  `src/styles/globals.css`).
- **Ordering**: root `layout` before nested `layout` before `page`; `page` before its
  client component only if the client component is imported at module level (normal
  case); `route.ts` after its imported libs; config before app; `loading`/`error`/
  `not-found` with their segment.
- **Milestone**: the Next app's test command, after the app's source tasks.

Unverified for MVP: route groups, parallel/intercepting routes, middleware,
`next.config.ts`, Pages Router, `default.tsx`/`template.tsx`. Add fixtures before
claiming support.

### 7.2 Parser provenance and fallback

Every parsed file records `parser.mode` and `parser.coverage`. If the tree-sitter
grammar is missing or the parse has errors:

- fall back to a regex/text mode only for classification and coarse symbols;
- set `parser.coverage:"parsed"` or `"text"`, `parse_errors > 0`;
- lower `confidence.ordering`/`splitting`;
- never claim call-level edges.

This mirrors codeflow's `Parser.getParserProvenance` idea
(`repo_reference/codeflow/index.html`), which records `tree-sitter:python-calls`,
`acorn-babel`, `heuristic-regex` or `text` per file. It is the difference between an
honest plan and a confident lie.

Known grammar gap (✅): tree-sitter-css 0.25 errors on Tailwind `@config`. The
prototype replaces `@config` with the same-length `@import` for parsing only, which
preserves offsets, line numbers and the directive value in the AST. Other unknown
at-rules need the same treatment or a real fallback; do not mark the file
`coverage:"parsed"` as trustworthy until its directives parse.

---

## 8. Milestones

### 8.1 Detection

The extension fills `tooling` from the file set; the server validates and places
milestones. Detection is static (no execution).

| Ecosystem | Detect | Command (example) | Verified? |
|---|---|---|---|
| Node (gitdiagram) | `package.json` `scripts.test`, `packageManager`, `vitest.config.ts`, `*.test.ts(x)` | `bun run test` (because `packageManager: bun@1.3.14` and script is `vitest run`) | Files/scripts ✅; execution ❌ |
| Node (codeflow) | `package.json` `scripts.test`, `tests/*.test.mjs`, `tests/*.smoke.js` | `npm test` (script is `node --test tests/*.test.mjs tests/*.smoke.js`) | Files/script ✅; execution ❌ |
| Python | `pytest.ini`, `pyproject.toml [tool.pytest]`, `tox.ini`, `tests/test_*.py`, `*_test.py`, `tests/` with `unittest` | `python -m pytest` when pytest is configured; otherwise `python -m unittest discover -s tests -v` | Sample repo: unittest ✅; pytest itself still unverified here |
| Monorepo | `workspaces`, `pnpm-workspace.yaml`, `turbo.json`, `nx.json`, per-package scripts | per-package command with `cwd` | Not present in the four repos; ❌ |
| Build-only | `scripts.build`, Makefile, Dockerfile | not a milestone in MVP | Per decision: milestones only when tests exist. |

Test detection ignores files under `tests/fixtures/` and `examples/`; fixture code is not a test command.

`tooling` shape:

```json
{
  "package_managers": ["bun"],
  "test_commands": [
    {"cwd": ".", "command": "bun run test", "source": "package.json#scripts.test",
     "confidence_bp": 9500}
  ],
  "build_commands": [
    {"cwd": ".", "command": "bun run build", "source": "package.json#scripts.build"}
  ]
}
```

- `command` is a display string, not a shell fragment executed automatically. The
  extension runs it only after explicit consent, in the learner repo, with the
  learner's toolchain.
- `cwd` must be inside the repo and inside the learner repo.
- Never put secrets, tokens or environment values in `tooling`.

### 8.2 Placement

- **Single package**: one milestone after the last **non-doc** task, before docs.
  The command covers the whole package; placing it earlier would fail because source
  (and, when tests are tasks, the test files) is incomplete. Measured sample: a
  milestone after the first task fails because `tests/` does not exist yet, while the
  real placement after the test task passes (8.5).
- **Monorepo**: per-package milestone after that package's last task; root bootstrap
  first; root test command last. Detect package roots from `package.json`/`pyproject.toml` location.
- **Test files are tasks**: a test file is authored after its subject (role `test`,
  hard edge test -> subject). The milestone runs after the test tasks are complete.
- **Milestone task**: the last non-doc task in the covered set gets
  `pass.tier:"milestone"`, `milestone_id`, and an `exec` check; earlier tasks stay
  `tier:"task"`. `milestones[].after_task_id` must equal that task. The validator
  rejects a milestone before a non-doc task or an `exec` check on a non-milestone task.
- **Docs**: after the milestone, so a passing build is not blocked by prose.

A milestone entry is
`{id, after_task_id, commands:[{kind:"test"|"build", command, cwd, timeout_s}], required, detected_from}`.
It must contain at least one `test` command; `build` commands may be added alongside
it when the repo declares them. A repo with only a build command and no tests gets
no milestone (section 8.3). The extension shows all commands before running any.

### 8.3 Repos without tests, or whose build fails

- **No tests detected**: `tooling.test_commands` empty, `milestones: []`. Every task
  is `tier:"task"`; the final task completes when the code matches. This is the
  PocketFlow/Codebase case (no `tests/`, no `pyproject.toml`, no CI test config) and
  the prototype `notests` variant. ✅
- **Tests detected but the original build is broken**: the extension cannot know
  without running the original repo, which it must not do automatically. The plan
  still places the milestone; if it fails, the learner sees the failure and the next
  task stays locked. Do not silently downgrade to code-only.
- **Missing toolchain**: show the command and the missing executable; do not install
  packages (no dependency installs by the extension). The learner uses their own
  environment.
- **Test command is interactive/watch mode**: reject it as a milestone (e.g.
  `vitest` without `run`, `pytest` with `--watch`); require a non-interactive
  command. Detect `--watch`, `watch`, `dev` and omit with a warning.
- **No build/test but a runnable entry**: do not invent a milestone. The product
  decision is code match only; an optional `python main.py --help` smoke test can be
  shown as a manual suggestion, not a gate.

### 8.4 Execution and security

Running a public repo's tests executes untrusted code. **Decided (human,
2026-11-13):** running the repo's tests requires explicit user consent plus VS Code
Workspace Trust, and never runs on the server. Rules:

1. Require VS Code Workspace Trust for the learner repo.
2. Require an explicit per-milestone confirmation showing the exact commands, `cwd`
   and timeout.
3. Run in a separate process with a minimal environment; do not inherit tokens,
   cloud credentials or the user's shell profile.
4. Timeout (default 600 s), output cap (e.g. 1 MB), no network by default. If the
   test needs network, the user must allow it explicitly.
5. Never run on the server. Never run in the original clone.
6. Record the command, exit code and duration locally; do not upload test output
   unless the user opts in.

**Prototype executor (verified locally, ✅):** `prototype/aicore/milestones.py` runs
one `kind:"test"` command with `cwd` confined to the learner workspace, a minimal
environment (`PATH` contains the selected Python, `HOME` is the workspace, no
inherited tokens), a timeout, `start_new_session=True`, and a process-group kill on
timeout. It refuses with `consent_required`, `workspace_trust_required` or
`server_refused` before it builds the process. It captures exit code, duration and a
2000-character output tail and leaves no child process after a timeout (measured:
1.00 s timeout, zero stray `unittest` processes).

**It is not a sandbox.** It does not restrict filesystem access beyond `cwd`, does
not enforce network isolation, does not drop privileges, and does not use a
container/VM. A malicious test can still read or write anything the learner user can.
Workspace Trust plus per-command consent is the MVP gate; a real sandbox remains
unverified and is required before running untrusted public-repo tests broadly.

### 8.5 Prototype verification (stdlib-only sample)

`prototype/sample_repo/build_sample.py` builds four deterministic git repos with a
tiny Python package, a multi-commit history, and `unittest` tests: `good`, `notests`,
`failing` and `hanging`. `prototype/run_milestones.py` runs all scenarios.

| Scenario | Result |
|---|---|
| (a) good repo | one milestone after the last non-doc task (test file); 8/8 tasks; tests pass; byte-identical |
| (b) wrong character | milestone task fails `ast_match`; executor calls = 0 |
| (c) failing tests | code matches, `exec` fails, next `README.md` task stays locked |
| (d) hanging tests | 1.00 s timeout, process group killed, zero stray `unittest` processes |
| (e) no tests | `milestones: []`; 6/6 tasks complete by code match |
| (f) missing gates | consent/trust/server refuse before process creation; marker file absent |
| (g) placement | a hypothetical early milestone fails; the real after-last-non-doc milestone passes |
| (h) workspace | command `cwd` is the learner workspace, not the source clone |

Verified locally: unittest detection/placement, code-before-exec ordering, milestone
failure locking, timeout cleanup, no-tests fallback, consent/trust/server refusal,
and workspace provenance. Unverified: npm/bun command execution, real sandboxing,
network isolation, a streaming output cap (the prototype keeps only a 2,000-char
tail), and monorepo per-package milestones.

---

## 9. Worked example: PocketFlow-Tutorial-Codebase-Knowledge

All paths, line numbers, commits, hashes and counts below are real, produced from
`repo_reference/PocketFlow-Tutorial-Codebase-Knowledge` at HEAD
`05b24cbbb0fe409c5e23c9791f0342f07524ffdc` (2026-05-30). Teaching prose is
illustrative; it is written here to show the shape, not generated by a model.

### 9.1 Repo facts

- 207 tracked files: 7 source, 9 config, 188 doc (186 `.md` under `docs/`, plus
  `README.md` and `LICENSE`; 165 of the 186 docs `.md` carry the generated marker),
  3 assets. ✅
- 151 commits, 116 non-merge, 14 add commits, 35 merges. ✅
- Source files and first adds:

| File | Lines | Bytes | First add | Add index | Birth lines | Growth |
|---|---:|---:|---|---:|---:|---|
| `requirements.txt` | 8 | 154 | `41ecb66` 2025-04-02 | 1 | 1 | config |
| `utils/__init__.py` | 0 | 0 | `41ecb66` 2025-04-02 | 1 | 0 | empty |
| `utils/call_llm.py` | 185 | 6,366 | `41ecb66` 2025-04-02 | 1 | 14 | incremental (8%) |
| `utils/crawl_github_files.py` | 383 | 17,658 | `dc4d445` 2025-04-04 | 4 | 236 | born whole (62%) |
| `utils/crawl_local_files.py` | 147 | 5,343 | `0d2c29e` 2025-04-09 | 9 | 72 | incremental (49%) |
| `nodes.py` | 880 | 41,523 | `41ecb66` 2025-04-02 | 1 | 26 | incremental (3%) |
| `flow.py` | 33 | 1,074 | `41ecb66` 2025-04-02 | 1 | 14 | incremental |
| `main.py` | 111 | 4,528 | `41ecb66` 2025-04-02 | 1 | 16 | incremental |
| `README.md` | 178 | 9,510 | `41ecb66` 2025-04-02 | 1 | 20 | doc |

- `nodes.py`'s current top-level symbols all first appear in `dc4d445`
  (`get_content_for_indices`, `FetchRepo`, `IdentifyAbstractions`,
  `AnalyzeRelationships`, `OrderChapters`, `WriteChapters`, `CombineTutorial`). ✅
- The day-1 `nodes.py` was a 26-line PocketFlow Q&A template; it is a false start,
  not a phase to teach. Blame still shows 4 lines from `41ecb66` in the current file
  (imports/blank lines), so the file is cumulative even though its symbols are not.
  ✅
- `utils/fix_yaml.py` was added in `98fa9fc` and deleted in `6f4d62f`; it is not at
  HEAD and must not appear in the plan. Default `git log` hides this due to merge
  simplification; `--full-history` shows it. ✅

### 9.2 Scope

Authorable: the 7 source files + `requirements.txt` + `README.md` = 9 files, 1,925
lines. Excluded: the 187 files under `docs/` (186 `.md` + `_config.yml`; 165 of the
186 `.md` contain the exact marker `Generated by [AI Codebase Knowledge Builder]`,
21 do not — 20 chapter `index.md` files and `design.md`), 3 images, and dotfiles
(`.gitignore`, `.env.sample`, etc.) from the condensed plan. A full plan would add
config/doc tasks for the dotfiles and provision the images; the condensed example
keeps the focus on ordering and splitting.

**Scope caveat (prototype finding):** this 9-file set is a deliberate condensed scope
for the worked example, not the default 3.1 rule. The default is source +
run-critical config with docs provisioned (10.3 decision 8). The prototype keeps
`README.md` in this one historical plan through the explicit
`scope.include_docs:["README.md"]` override. Everything else is provisioned; the
plan itself records the scope.

### 9.3 Graph and order

Real internal edges (resolved with CPython `ast`):

```text
main.py -> flow.py
flow.py -> nodes.py
nodes.py -> utils/call_llm.py
nodes.py -> utils/crawl_github_files.py
nodes.py -> utils/crawl_local_files.py
```

Dependency-first order: utilities -> nodes -> flow -> main. History would put
`nodes.py`/`flow.py`/`main.py` first (add index 1) and `crawl_github_files.py` later
(index 4), but two of five edges point from a later-added dependency to an earlier
dependent. The plan uses dependency order; history becomes a note. ✅

File-level first-add evidence for every edge (commands in Verification notes):

| Edge (dependent -> dependency) | Dependent first add | Dependency first add | Conflict? |
|---|---|---|---|
| `main.py -> flow.py` | `41ecb66` (2025-04-02) | `41ecb66` (2025-04-02) | no (same commit) |
| `flow.py -> nodes.py` | `41ecb66` (2025-04-02) | `41ecb66` (2025-04-02) | no (same commit) |
| `nodes.py -> utils/call_llm.py` | `41ecb66` (2025-04-02) | `41ecb66` (2025-04-02) | no (same commit) |
| `nodes.py -> utils/crawl_github_files.py` | `41ecb66` (2025-04-02) | `dc4d445` (2025-04-04) | **yes** (dependency added later) |
| `nodes.py -> utils/crawl_local_files.py` | `41ecb66` (2025-04-02) | `0d2c29e` (2025-04-09) | **yes** (dependency added later) |

That is exactly **2 of 5** conflicting edges at file level. At symbol level, all
current `nodes.py` symbols first appear in `dc4d445`, so the
`nodes -> crawl_github` conflict disappears (same commit), but `nodes -> crawl_local`
remains because `crawl_local_files.py` is from `0d2c29e`. The spec's number is the
file-level one, because file-level first-add is what the manifest stores per path.

### 9.4 Condensed task table

Phase 0 bootstrap, phase 1 utilities, phase 2 core, phase 3 wiring, phase 4 entry,
phase 5 docs. IDs are content-derived; hashes are abbreviated in the table.

| # | id | phase | kind | target | lines | depends_on | history |
|---:|---|---|---|---|---:|---|---|
| 1 | `t_b4b8148ccb` | p0 Bootstrap | file-group | `requirements.txt` 1–8 | 8 | — | add #1 |
| 2 | `t_c47f5ab813` | p0 Bootstrap | file-group | `utils/__init__.py` (empty) | 0 | — | add #1 |
| 3 | `t_b88c39a839` | p1 Utilities | file-group | `utils/call_llm.py` 1–185 | 185 | 1,2 | add #1; 13 commits |
| 4 | `t_321ed8381d` | p1 Utilities | file-group | `utils/crawl_github_files.py` 1–383 | 383 | 1,2 | add #4; born 62% |
| 5 | `t_4510401a80` | p1 Utilities | file-group | `utils/crawl_local_files.py` 1–147 | 147 | 1,2 | add #9; born 49% |
| 6 | `t_a3fd36871d` | p2 Core | chunk | `nodes.py` 1–83 | 83 | 3,4,5 | add #1; template |
| 7 | `t_52e9198a81` | p2 Core | chunk | `nodes.py` 84–239 | 156 | 6 | `dc4d445` |
| 8 | `t_74ce5ecc70` | p2 Core | chunk | `nodes.py` 240–409 | 170 | 7 | `dc4d445` |
| 9 | `t_f5173c9cd8` | p2 Core | chunk | `nodes.py` 410–536 | 127 | 8 | `dc4d445` |
| 10 | `t_67a16f338b` | p2 Core | chunk | `nodes.py` 537–752 | 216 | 9 | `dc4d445` |
| 11 | `t_dd76179aaa` | p2 Core | chunk | `nodes.py` 753–880 | 128 | 10 | `dc4d445` |
| 12 | `t_5600e69820` | p3 Wiring | file-group | `flow.py` 1–33 | 33 | 11 | `dc4d445` |
| 13 | `t_0684c056b9` | p4 Entry | file-group | `main.py` 1–111 | 111 | 12 | `dc4d445` |
| 14 | `t_da35191247` | p5 Docs | file-group | `README.md` 1–178 | 178 | 13 | add #1; 49 commits |

14 tasks, 9 files. No milestones: the repo has no `tests/`, no `pytest`/`tox`
config, no CI test workflow. ✅ T2 (the empty `utils/__init__.py` task, not shown
as JSON) has `depends_on: []` and `unlocks: [T3,T4,T5]`, the inverse of the
`depends_on` lists in the table.

### 9.5 Full task JSON (three representative tasks)

Task 1 (config, whole file, text check):

```json
{
  "id": "t_b4b8148ccb",
  "order": 1,
  "phase": {"id": "p0", "name": "Bootstrap", "goal": "Create the files needed before any Python module imports."},
  "title": "Create requirements.txt",
  "kind": "file-group",
  "depends_on": [],
  "unlocks": ["t_b88c39a839", "t_321ed8381d", "t_4510401a80"],
  "target": {
    "files": [{
      "path": "requirements.txt",
      "mode": "create",
      "source_ref": {
        "commit": "05b24cbbb0fe409c5e23c9791f0342f07524ffdc",
        "path": "requirements.txt",
        "blob_oid": "285df278e3a37b7f6705168db7efd3bffb86282d",
        "start_line": 1, "end_line": 8, "start_byte": 0, "end_byte": 154,
        "sha256": "620c4f90048e916b24b2800f4749943b51b417e791c8b80e3f8edf9b7c9a577a"
      },
      "file_sha256": "620c4f90048e916b24b2800f4749943b51b417e791c8b80e3f8edf9b7c9a577a",
      "expected_prefix_sha256": "620c4f90048e916b24b2800f4749943b51b417e791c8b80e3f8edf9b7c9a577a",
      "container": null,
      "symbols": []
    }]
  },
  "teaching": {
    "goal": "Pin the Python dependencies used by every later task.",
    "why_here": "Without these packages, no Python module can run at the end.",
    "walkthrough": [{"path": "requirements.txt", "start_line": 1, "end_line": 8,
                     "text": "Eight direct dependencies; versions are lower bounds."}],
    "senior_tradeoffs": ["Lower bounds keep the tutorial current but make exact reproduction depend on the resolver."],
    "history_note": "Added at the template commit 41ecb66; changed 7 times, most recently 98fa9fc."
  },
  "confidence": {"overall": 0.95, "ordering": 0.99, "splitting": 0.99, "teaching": 0.7},
  "evidence": {"ordering": [], "history": [{"commit": "41ecb66"}]},
  "pass": {
    "tier": "task",
    "checks": [
      {"type": "file_exists", "path": "requirements.txt"},
      {"type": "text_match", "path": "requirements.txt", "normalizer": "text-v1"}
    ],
    "milestone_id": null
  }
}
```

Task 7 (chunk, append, AST prefix check):

```json
{
  "id": "t_52e9198a81",
  "order": 7,
  "phase": {"id": "p2", "name": "Core pipeline", "goal": "Build the tutorial nodes around the abstractions."},
  "title": "Add IdentifyAbstractions to nodes.py",
  "kind": "chunk",
  "depends_on": ["t_a3fd36871d"],
  "unlocks": ["t_74ce5ecc70"],
  "target": {
    "files": [{
      "path": "nodes.py",
      "mode": "append",
      "source_ref": {
        "commit": "05b24cbbb0fe409c5e23c9791f0342f07524ffdc",
        "path": "nodes.py",
        "blob_oid": "0e3fa587b6b6710e11e9bb84c917640a7ffd1a4b",
        "start_line": 84, "end_line": 239, "start_byte": 3017, "end_byte": 9313,
        "sha256": "f794a84f2d85d436e28b35a9459659d64ed7f5a0b97becca416b78f4a97fbea9"
      },
      "file_sha256": "7adf30dd82c3b4bfab9108433983601a81535cdebaf74c696a5d2f0554d50a26",
      "expected_prefix_sha256": "5f4d69be0555ab8159049011b321f81ee5b08cd47e2b2ee1769f43831ec4e9ff",
      "container": null,
      "symbols": [{"name": "IdentifyAbstractions", "kind": "class",
                   "start_line": 84, "end_line": 237}]
    }]
  },
  "teaching": {
    "goal": "Ask the model for 5-10 abstractions and validate its YAML.",
    "why_here": "The class is the first real pipeline node; FetchRepo is only crawling.",
    "walkthrough": [
      {"path": "nodes.py", "start_line": 84, "end_line": 116,
       "text": "prep builds the numbered file list and the abstraction prompt."},
      {"path": "nodes.py", "start_line": 118, "end_line": 232,
       "text": "exec parses the YAML fence, checks indices and returns the list."}
    ],
    "senior_tradeoffs": ["Whole-repo prompting is simple but does not scale; index validation prevents invented files."],
    "history_note": "All current symbols appear in dc4d445; later commits 711edc7 and 6f4d62f changed the validation."
  },
  "confidence": {"overall": 0.86, "ordering": 0.9, "splitting": 0.8, "teaching": 0.7},
  "evidence": {
    "ordering": [{"type": "import", "from": "nodes.py", "to": "utils/call_llm.py"}],
    "history": [{"commit": "dc4d445"}],
    "splitting": [{"type": "ast_boundary", "after": "FetchRepo"}]
  },
  "pass": {
    "tier": "task",
    "checks": [
      {"type": "ast_match", "path": "nodes.py", "normalizer": "py-tree-sitter-v1",
       "mode": "ast", "expected": "prefix", "prefix_sha256": "5f4d69be0555ab8159049011b321f81ee5b08cd47e2b2ee1769f43831ec4e9ff"}
    ],
    "milestone_id": null
  }
}
```

Task 12 (whole file, after all nodes chunks):

```json
{
  "id": "t_5600e69820",
  "order": 12,
  "phase": {"id": "p3", "name": "Wiring", "goal": "Connect the nodes into one flow."},
  "title": "Wire the nodes in flow.py",
  "kind": "file-group",
  "depends_on": ["t_dd76179aaa"],
  "unlocks": ["t_0684c056b9"],
  "target": {
    "files": [{
      "path": "flow.py",
      "mode": "create",
      "source_ref": {
        "commit": "05b24cbbb0fe409c5e23c9791f0342f07524ffdc",
        "path": "flow.py",
        "blob_oid": "09caa12530c3468e8c2ff7dafaf3ba17396695bc",
        "start_line": 1, "end_line": 33, "start_byte": 0, "end_byte": 1074,
        "sha256": "67af50f8b00126fb2e9e81237335897fcdf390318a4c96908af1110e236f89cf"
      },
      "file_sha256": "67af50f8b00126fb2e9e81237335897fcdf390318a4c96908af1110e236f89cf",
      "expected_prefix_sha256": "67af50f8b00126fb2e9e81237335897fcdf390318a4c96908af1110e236f89cf",
      "container": null,
      "symbols": [{"name": "create_tutorial_flow", "kind": "function",
                   "start_line": 12, "end_line": 33}]
    }]
  },
  "teaching": {
    "goal": "Instantiate six nodes and connect them in sequence.",
    "why_here": "flow.py is the composition root; main.py only parses arguments.",
    "walkthrough": [{"path": "flow.py", "start_line": 1, "end_line": 33,
                     "text": "Imports, node construction with retries, then the >> chain."}],
    "senior_tradeoffs": ["A linear flow is easy to teach; branching would need a different node graph."],
    "history_note": "First added 41ecb66; rewritten in dc4d445; retry counts changed in 0f4152c."
  },
  "confidence": {"overall": 0.93, "ordering": 0.97, "splitting": 0.95, "teaching": 0.75},
  "evidence": {
    "ordering": [{"type": "import", "from": "flow.py", "to": "nodes.py"}],
    "history": [{"commit": "dc4d445"}]
  },
  "pass": {
    "tier": "task",
    "checks": [
      {"type": "ast_match", "path": "flow.py", "normalizer": "py-tree-sitter-v1",
       "mode": "ast", "expected": "prefix", "prefix_sha256": "67af50f8b00126fb2e9e81237335897fcdf390318a4c96908af1110e236f89cf"}
    ],
    "milestone_id": null
  }
}
```

### 9.6 Invariant checks and hash provenance

Verified by slicing the real blobs (✅):

| File | Slices | Concatenation == file | Cut boundaries |
|---|---|---|---|
| `nodes.py` | 1–83, 84–239, 240–409, 410–536, 537–752, 753–880 | yes | top-level symbols |
| `utils/call_llm.py` | 1–185 | yes | file |
| `utils/crawl_github_files.py` | 1–383 | yes | file |
| `utils/crawl_local_files.py` | 1–147 | yes | file |
| `flow.py` | 1–33 | yes | file |
| `main.py` | 1–111 | yes | file |
| `requirements.txt` | 1–8 | yes | file |

Every full source-blob SHA-256 value in this spec appears below. All are SHA-256 of
raw bytes from the **HEAD blob** `05b24cb...`; `source_ref.commit` is always HEAD. The
historical commits in `history` are where the lines originated, not the commit used
to hash them.

Of the 11 values present in the previous revision: four were whole-file hashes
(`requirements.txt`, `nodes.py`, `flow.py`, empty `utils/__init__.py`), six were
`nodes.py` content slices (1–83, 84–239, 240–409, 410–536, 537–752, 753–880), and one
was the `nodes.py` 1–239 expected prefix. None was a wrong value; the defect was that
seven were not labelled as slice/prefix hashes and the whole-file
`utils/call_llm.py` hash was missing. This table fixes both.

| SHA-256 | File | Range | Kind | Used by |
|---|---|---|---|---|
| `620c4f90048e916b24b2800f4749943b51b417e791c8b80e3f8edf9b7c9a577a` | `requirements.txt` | 1–8 (0–154 B) | whole/slice/prefix | T1 `t_b4b8148ccb` |
| `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | `utils/__init__.py` | empty (0 B) | whole | T2 `t_c47f5ab813` |
| `59d11e67d69018dd59d6fc04d82c21fc7f94e6ee265da858763232f8d6469ebd` | `utils/call_llm.py` | 1–185 (0–6366 B) | whole/slice/prefix | T3 `t_b88c39a839` |
| `23c151ade65a4c50f74ad0485b33819723a46bda954c446e5fbff6e0f4e9a920` | `utils/crawl_github_files.py` | 1–383 (0–17,658 B) | whole/slice/prefix | T4 `t_321ed8381d` |
| `90663eb73c9711ce85c986fa4bc781b32fa49cd61076fdae0f4fee336a7c60f2` | `utils/crawl_local_files.py` | 1–147 (0–5,343 B) | whole/slice/prefix | T5 `t_4510401a80` |
| `244b7c8209c1d2d6fc155844021b2d74fb6a126c61cf50a510aae41661e8e56e` | `nodes.py` | 1–83 (0–3017 B) | slice/prefix | T6 `t_a3fd36871d` |
| `f794a84f2d85d436e28b35a9459659d64ed7f5a0b97becca416b78f4a97fbea9` | `nodes.py` | 84–239 (3017–9313 B) | slice | T7 `t_52e9198a81` |
| `31be311dfdbe072b77a639cb21cbf53c3942fd085365850e11bc55f383634e78` | `nodes.py` | 240–409 (9313–17,119 B) | slice | T8 `t_74ce5ecc70` |
| `3e5023a5e00bd36476aa0f45f4caeab0f5f7739ee1c8668097462acd6406350b` | `nodes.py` | 410–536 (17,119–22,368 B) | slice | T9 `t_f5173c9cd8` |
| `96b92e9fa10e5973a3322dbd9cf26fa27ecbde5f57f08450584f72c2b21e375a` | `nodes.py` | 537–752 (22,368–35,235 B) | slice | T10 `t_67a16f338b` |
| `82e044d5e6a0eeab8926c0de12c11ffeaefe76d1281a1899e42d653410ef45d0` | `nodes.py` | 753–880 (35,235–41,523 B) | slice | T11 `t_dd76179aaa` |
| `7adf30dd82c3b4bfab9108433983601a81535cdebaf74c696a5d2f0554d50a26` | `nodes.py` | 1–880 (0–41,523 B) | whole | T6–T11 `file_sha256` |
| `5f4d69be0555ab8159049011b321f81ee5b08cd47e2b2ee1769f43831ec4e9ff` | `nodes.py` | prefix 1–239 (0–9313 B) | prefix | T7 `expected_prefix_sha256` |
| `0cca0f64171952970f9cd165c7a8a98ba9920b4110f037eda63fc79f6729f653` | `nodes.py` | prefix 1–409 (0–17,119 B) | prefix | T8 expected prefix |
| `18a549820e02e900621f3c56f29dd8fcc1fdbfdab0b95dcd683500e895275e33` | `nodes.py` | prefix 1–536 (0–22,368 B) | prefix | T9 expected prefix |
| `cca94a914b41e4b2e804fd21e91eb6eb0b7a2c1dbd0a0a1b5c40c006d4cac351` | `nodes.py` | prefix 1–752 (0–35,235 B) | prefix | T10 expected prefix |
| `67af50f8b00126fb2e9e81237335897fcdf390318a4c96908af1110e236f89cf` | `flow.py` | 1–33 (0–1074 B) | whole/slice/prefix | T12 `t_5600e69820` |
| `2aa7876d4fcf89176f39dcf893f148222c22a59a2784a885f70230c168f1c7df` | `main.py` | 1–111 (0–4528 B) | whole/slice/prefix | T13 `t_0684c056b9` |
| `a27bdf483247a18b39b1ec80434dbbefb2d321d5573aaff3098d25d1b568e083` | `README.md` | 1–178 (0–9510 B) | whole/slice/prefix | T14 `t_da35191247` |

T3 (`t_b88c39a839`) is a whole-file `file-group` task for `utils/call_llm.py`; its
`source_ref.sha256`, `file_sha256` and `expected_prefix_sha256` are all
`59d11e67d69018dd59d6fc04d82c21fc7f94e6ee265da858763232f8d6469ebd`. This value was
missing from the previous revision; it is now the third row and is covered by the
whole-file hash command in the Verification notes.

The three task JSON blocks in 9.5 were re-validated against the real blobs:

| Block | Task | File / range | slice `sha256` | `file_sha256` | `expected_prefix_sha256` |
|---|---|---|---|---|---|
| T1 | `t_b4b8148ccb` | `requirements.txt` 1–8 | `620c…` | `620c…` | `620c…` |
| T7 | `t_52e9198a81` | `nodes.py` 84–239 | `f794…` | `7adf…` | `5f4d…` |
| T12 | `t_5600e69820` | `flow.py` 1–33 | `67af…` | `67af…` | `67af…` |

All nine assertions (three blocks × slice/file/prefix) returned true. The task IDs
also match the formula in 5.2. The other eleven tasks are not shown as full JSON
blocks; their hashes are in the table above.

### 9.7 What is illustrative

- The `teaching` prose and confidence values are illustrative; a real run would
  produce them with the planner and record the model/prompt version.
- The phase names and the choice to exclude dotfiles are design choices; the phase
  boundaries are role-based for this plan, not the historical dates.
- Every path, line range, commit, byte offset and SHA-256 in this section is real and
  reproducible from the clone. The task IDs are deterministic from the tuples shown.

---

## 10. Risks and open questions

### 10.1 Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Squashed/imported history | No intermediate states; false "born whole" phases | Detect (`(#N)`, single parent, GitHub committer, giant import commit); degrade to AST/dependency order; `history_trust:"degraded"`; warn. |
| Monorepos | Multiple graphs, shared packages, ambiguous test commands | Decided: one plan per package, root bootstrap first (10.3). |
| Huge repos | Clone/parse/plan time and cost explode | Decided caps: 20k files, 5k source files, 300k authorable lines; reject with a reason (10.3). |
| LLM hallucination | Invented files/symbols, bad order | Deterministic base plan; schema + path/symbol + topo validators; one repair; fallback. |
| LLM cost/latency | Budget overrun; slow plans | Provisional token/call gate (10.3); batch teaching; cache; estimates below are unverified. |
| Partial clone | Filter ignored, lazy fetch fails offline | Detect actual filter; prefetch authorable blobs; fallback full clone; fail closed. |
| Running tests | Arbitrary code execution on the learner machine | Decided: Workspace Trust + explicit consent; never on server (10.3). |
| Source to LLM | Privacy/licensing/retention risk | Bounded slices at pinned SHA; provider policy; opt-in; do not send vendored/private data; still open (10.4). |
| Prompt injection | Repo text manipulates the model | JSON delimiters, system prompt, schema-only output, no tools, sanitised Markdown. |
| Parser gaps | False edges/symbols; bad cuts | `parser.provenance`; fallback modes; lower confidence; conformance corpus. |
| Platform differences | CRLF/case/encoding/hash mismatch | `core.autocrlf=false`; raw blob hashes; NFC; reject case collisions. |
| Non-authorable files | Final repo does not "run like the original" | Decided: materialise from the clone with hash check, marked `not_retyped` (10.3, 5.8). |
| User cheating | User can copy from the local clone | Accepted limitation (PROJECT_PROFILE); no technical enforcement in MVP. |
| Cache poisoning | Forged manifests consume resources | Content-keyed cache; sample GitHub verification; rate limits. |
| GitHub API limits | Validation/teaching stalls | ETag/tree cache; raw.githubusercontent for content; 60-call cap; backoff. |

### 10.2 Cost and latency (all ❌ unverified; gates provisional)

No provider pricing is assumed here; these are token/latency estimates to gate the
first implementation. Measure on 50 public repos before committing to a budget. The
per-plan gates in 10.3 are provisional implementation guards, not measured product
targets.

| Stage | Calls | Input tokens | Output tokens | Notes |
|---|---:|---:|---:|---|
| Roadmap (phases/titles) | 1 | 10k–20k | 2k–4k | Metadata + commit subjects only. |
| Teaching | ceil(tasks/8) | 40k–200k | 10k–40k | Bounded source slices; 5–10 tasks per call. |
| Repair | <= 1 per failed batch | small | small | Schema errors only. |
| Total for ~50 tasks | 7–10 | 100k–250k | 20k–50k | Cache hit: 0 model calls. |

Provisional gates: 300k input tokens, 50k output tokens, 12 calls, 120 s wall clock
per plan; reject or trim before the call. Estimated latency: 30–120 s uncached,
< 1 s cached.

Live MVP measurements (`google/gemini-2.5-flash` via OpenRouter, 2026-11-21, ✅):
- `sample:good` (7 tasks): 2 calls, 1,555 input tokens, 1,748 output tokens, 11.85 s wall, 0 repairs, `teaching_status: "enriched"`.
- `The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge` (13 tasks, 207 files): 3 calls, 8,064 input tokens, 4,809 output tokens, 26.12 s wall, 0 repairs, `teaching_status: "enriched"`; GitHub partial-clone filter `--filter=blob:limit=1m` honored (`blob:limit=1048576`); GitHub Layer-3 REST tree verification passed (207/207 paths, `history_trust: "verified"`); second request hit SQLite cache (0 LLM calls).

### 10.3 Decisions (accepted by the human, 2026-11-13)

These are now constraints; the rest of this spec has been updated to match.

1. **Non-authorable files are materialised.** Assets, lockfiles, vendored code and
   generated files are copied by the extension from its local clone, verified against
   the manifest SHA-256 and Git blob OID, marked `not_retyped`, and represented as
   plan-level provisioning entries (5.8). They are not retyped, regenerated or
   installed in the MVP.
2. **Monorepos use one plan per package.** The root bootstrap comes first; each
   package gets its own plan/milestone; the root test command runs last. Shared code
   belongs to the package that owns it; cross-package edges are recorded as external
   or materialised dependencies.
3. **Repo caps are 20,000 files, 5,000 source files and 300,000 authorable lines.**
   Above any cap, reject with a machine-readable reason and a clear user message. Do
   not sample or silently truncate. Other limits in 2.9 are internal implementation
   bounds, not product caps.
4. **Running the original tests requires explicit user consent plus VS Code
   Workspace Trust, and never runs on the server.** Milestones execute in the learner
   repo with the learner's toolchain; build commands may accompany a test command,
   but a build-only repo has no milestone.
5. **Per-plan LLM gates are provisional:** 300k input tokens, 50k output tokens, 12
   calls and 120 s. They are unmeasured implementation guards; the human gave no
   number and did not approve them as product limits.
6. **Teaching source is uploaded by the client, not fetched by the server.** The
   extension sends bounded excerpts at the pinned SHA. The server does not fetch
   source from GitHub and does not verify the uploaded excerpts; wrong or tampered
   data is the user's responsibility. Manifest claims are still checked against
   GitHub (2.9 Layer 3). The cache key is unchanged:
   `(repo, commit SHA, manifest_hash, planner_version)`.
7. **Comments are not retyped.** The pass check ignores ordinary comments and
   whitespace (6.3); the learner does not have to reproduce them. Docstrings and
   string literals are kept because they are runtime values. Directive comments are
   checked separately. Comments stay available as teaching material in the plan.
8. **Authorable scope (default).** Source files plus run-critical config are
   retyped. Documentation is provisioned (copied with hash check), not retyped. The
   plan carries an explicit scope flag so this can change later. Section 3.1 is
   aligned with the worked example (9.2).

### 10.4 Decisions on the former open questions (accepted by the human, 2026-11-13)

The human accepted the recommendations for all seven items:

1. **Test command:** declared `packageManager`/lockfile first, then `npm`, then `pnpm`/`yarn`; Python uses the interpreter the user selects, never an auto-install.
2. **Squashed/imported repos:** warn, continue, show `history_trust:"degraded"` prominently.
3. **LLM provider:** OpenRouter (one provider, no-training terms preferred); per-repo licence check; opt-out yields metadata-only teaching. Upload limits for client excerpts are still an implementation detail to be set.
4. **Evaluation metric:** primary = learner can complete and run the repo; secondary = similarity to historical order; measure both on a labelled sample.
5. **Plan changes:** content-derived task IDs; keep a completed task if its target hash is unchanged, otherwise revalidate and lock dependents with an explanation.
6. **Platforms:** local Windows/macOS/Linux first; remote workspaces later.
7. **Submodules/LFS:** detect, exclude from authoring, warn; full support later.

### 10.5 Decisions from the JS/TS run (accepted by the human, 2026-11-13)

1. **Oversized JS/TS functions.** Split above ~600 lines only when the body has
   independent nested declarations, cutting at statement boundaries with the
   `append_in` AST closure for incomplete prefixes; otherwise keep one `symbol` task with
   `W_OVERSIZED`. The 600 threshold is unmeasured.
2. **Source imports of build outputs** (e.g. gitdiagram `../.open-next/*`): warn and
   record them as generated/external dependencies, not as missing source.
3. **HTML pass check:** exact `text_match` is accepted for the MVP, for HTML files
   only. This is a documented exception to the whitespace/comment decision; revisit
   with real user feedback or when an HTML AST profile exists.
4. **Milestones:** a pure-Python `unittest` sample verified detection, placement,
   code-before-exec ordering, failure locking, timeout cleanup, no-tests fallback,
   consent/trust/server refusal and workspace provenance (8.5). npm/bun execution,
   a real sandbox and network isolation remain unverified.
5. **AST-only code matching (decided 2026-11-21):** token mode was dropped because it
   was slower (~1.5x) and redundant with AST+closure. The MVP (`hollowgit/`) enforces
   `mode:"ast"` only, with token-position directive anchors and fixed JS/TS string
   escape and empty-comment-block canonicalisation (0 false accepts / 0 false rejects
   on the 18,282-mutation independent AST oracle).

---

## Verification notes

### Reference repo state

Reference repos were checked with
`git --no-optional-locks status --porcelain` before and after; all four were clean
and remained clean. HEADs: PocketFlow `05b24cb`, Codebase-to-Tutorial `c238dba`,
codeflow `b70af01`, gitdiagram `1f4e195`. Read-only commands used: `log` (with
`--full-history`, `--follow`, `-M`, `--diff-filter`, `--numstat`), `rev-list`,
`ls-tree`, `cat-file`, `blame`, `rev-parse`, `merge-base`. No checkout, reset,
fetch, pull, gc or write.

### Hash provenance commands and outputs

All values are raw-byte SHA-256 at HEAD `05b24cb...`, not historical blobs. The
commands below were run from `repo_reference/PocketFlow-Tutorial-Codebase-Knowledge`.

```bash
for f in requirements.txt utils/__init__.py utils/call_llm.py \
         utils/crawl_github_files.py utils/crawl_local_files.py \
         nodes.py flow.py main.py README.md; do
  printf '%s ' "$f"
  git --no-optional-locks cat-file blob "HEAD:$f" | sha256sum
done
```

Output (abridged to the value; full 64-hex values are in 9.6):

```text
requirements.txt            620c4f90048e916b24b2800f4749943b51b417e791c8b80e3f8edf9b7c9a577a
utils/__init__.py           e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
utils/call_llm.py           59d11e67d69018dd59d6fc04d82c21fc7f94e6ee265da858763232f8d6469ebd
utils/crawl_github_files.py 23c151ade65a4c50f74ad0485b33819723a46bda954c446e5fbff6e0f4e9a920
utils/crawl_local_files.py  90663eb73c9711ce85c986fa4bc781b32fa49cd61076fdae0f4fee336a7c60f2
nodes.py                    7adf30dd82c3b4bfab9108433983601a81535cdebaf74c696a5d2f0554d50a26
flow.py                     67af50f8b00126fb2e9e81237335897fcdf390318a4c96908af1110e236f89cf
main.py                     2aa7876d4fcf89176f39dcf893f148222c22a59a2784a885f70230c168f1c7df
README.md                   a27bdf483247a18b39b1ec80434dbbefb2d321d5573aaff3098d25d1b568e083
```

```bash
for r in 1,83 84,239 240,409 410,536 537,752 753,880 \
         1,239 1,409 1,536 1,752 1,880; do
  printf '%s ' "$r"
  git --no-optional-locks cat-file blob HEAD:nodes.py | sed -n "${r}p" | sha256sum
done
```

Output:

```text
1,83    244b7c8209c1d2d6fc155844021b2d74fb6a126c61cf50a510aae41661e8e56e
84,239  f794a84f2d85d436e28b35a9459659d64ed7f5a0b97becca416b78f4a97fbea9
240,409 31be311dfdbe072b77a639cb21cbf53c3942fd085365850e11bc55f383634e78
410,536 3e5023a5e00bd36476aa0f45f4caeab0f5f7739ee1c8668097462acd6406350b
537,752 96b92e9fa10e5973a3322dbd9cf26fa27ecbde5f57f08450584f72c2b21e375a
753,880 82e044d5e6a0eeab8926c0de12c11ffeaefe76d1281a1899e42d653410ef45d0
1,239   5f4d69be0555ab8159049011b321f81ee5b08cd47e2b2ee1769f43831ec4e9ff
1,409   0cca0f64171952970f9cd165c7a8a98ba9920b4110f037eda63fc79f6729f653
1,536   18a549820e02e900621f3c56f29dd8fcc1fdbfdab0b95dcd683500e895275e33
1,752   cca94a914b41e4b2e804fd21e91eb6eb0b7a2c1dbd0a0a1b5c40c006d4cac351
1,880   7adf30dd82c3b4bfab9108433983601a81535cdebaf74c696a5d2f0554d50a26
```

The three task JSON blocks were re-checked with the same commands:

- `t_b4b8148ccb`: `requirements.txt` 1–8; slice, whole and prefix all `620c…`.
- `t_52e9198a81`: `nodes.py` 84–239; slice `f794…`, whole `7adf…`, prefix
  `5f4d…`.
- `t_5600e69820`: `flow.py` 1–33; slice, whole and prefix all `67af…`.

All nine assertions are true. The other eleven tasks have their hashes in 9.6 but
no full JSON block; T3 (`utils/call_llm.py` 1–185) uses `59d1…` for all three.

### Docs "generated" measurement

Definition used: a file is **generated** when its blob contains the exact literal
marker `Generated by [AI Codebase Knowledge Builder]`. Path alone is not enough.
`docs/` contains 187 files: 186 `.md` plus `_config.yml`.

```bash
git --no-optional-locks ls-tree -r --name-only HEAD -- docs | wc -l
# 187 (186 .md + _config.yml)
git --no-optional-locks ls-tree -r --name-only HEAD -- docs | grep -c '\.md$'
# 186
git --no-optional-locks grep -l --fixed-strings \
  'Generated by [AI Codebase Knowledge Builder]' HEAD -- docs | grep -c '\.md$'
# 165
```

So the correct statement is **165 of 186 Markdown docs under `docs/` (88.7%) are
generated**, and 21 are not (20 chapter `index.md` files and `design.md`). Earlier
text said "165/187 docs files"; 187 counts `_config.yml`, which is not a generated
doc. Corrected in 9.1, 9.2 and 5.1.

### Import-edge measurement

Commands:

```bash
for f in main.py flow.py nodes.py utils/call_llm.py \
         utils/crawl_github_files.py utils/crawl_local_files.py; do
  printf '%s ' "$f"
  git --no-optional-locks log --reverse --no-merges --full-history \
    --diff-filter=A --format='%h|%ad|%s' --date=short -- "$f" | head -1
done
```

Output:

```text
main.py                     41ecb66|2025-04-02|Initial commit
flow.py                     41ecb66|2025-04-02|Initial commit
nodes.py                    41ecb66|2025-04-02|Initial commit
utils/call_llm.py           41ecb66|2025-04-02|Initial commit
utils/crawl_github_files.py dc4d445|2025-04-04|update readme examples
utils/crawl_local_files.py  0d2c29e|2025-04-09|move crawl local to utils
```

The five resolved internal edges and the two conflicts are listed in 9.3. The
number is **2 of 5 at file level**. At symbol level all current `nodes.py` symbols
start in `dc4d445`, which removes the `crawl_github` conflict but not the
`crawl_local` one; the spec uses file-level first-add because that is the manifest
field. No number changed.

### Prototype verification (2026-11-13)

A runnable prototype under `prototype/` implements manifest extraction, planning,
validation, learner replay and negative tests for this worked example. One command:

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_pocketflow.py
```

Observed result:

```text
manifest: 207 files, 9 authorable, sha256:d37cb92b…
plan:     14 tasks, 6 phases, 198 provisioning entries, sha256:7f989605…
validate: 0 issues
simulate: 14/14 tasks, 207/207 files byte-identical to HEAD
negative: wrong character rejected; swapped order rejected; missing chunk rejected;
          task-before-dependency rejected
synthetic JS/TS/TSX append_in: plain prefix parse fails, closure-assisted parse passes
RESULT: PASS
```

The 14 task IDs and dependencies match 9.4; the `nodes.py` cuts match 9.6. The
prototype also found and corrected the spec problems listed in 2.5, 2.6, 5.6, 6.3,
7.1 and 9.2. Full commands, negative-test detail and limitations are in
`prototype/REPORT.md`.

### JS/TS prototype verification (2026-11-13)

Commands (from the repository root):

```bash
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_gitdiagram.py
prototype/.venv-hollowgit-proto/bin/python -I prototype/run_codeflow.py
```

Both printed `RESULT: PASS` and ended with a byte-identical 925-file and 178-file
workspace respectively. Measured data:

| Metric | gitdiagram | codeflow |
|---|---:|---:|
| files / source / authorable | 925 / 789 / 794 | 178 / 90 / 47 |
| authorable lines | 135,033 | 29,069 |
| tasks / provisioning | 1,045 / 131 | 190 / 131 |
| split files / append_in / oversized | 72 / 5 / 4 | 6 / 91 / 0 |
| imports total / external-unresolved | 3,023 / 1,081 | 235 / 186 |
| local imports unresolved | 11 (`.open-next`) | 2 (fixture imports) |
| alias imports unresolved | 0 of 1,298 | 0 |
| CSS-module imports | 42 | 0 |
| Next page+route / layouts / layout edges | 78 / 2 / 78 | 0 |
| SCCs before / cut edges / after | 2 / 5 / 0 | 0 / 0 / 0 |
| manifest / plan / validate / simulate | 25.0 / 0.5 / 0.9 / 7.7 s | 2.7 / 3.5 / 1.4 / 5.5 s |
| peak RSS | 71 MB | 136 MB |

The codeflow `index.html` split (92 tasks, 18,443 lines): min 139, median 200,
p90 204, max 209 lines; 91 `append_in` tasks; concatenation reproduced the file
byte-for-byte. The gitdiagram `workers/presence/src/index.ts` `Presence` class needed
5 mid-class tasks; 4 of 5 prefixes failed a plain parse and all passed with one
synthesized closing brace. Both repos fit the caps with large headroom.

Negative tests: wrong character, swapped order, missing chunk and
before-dependency were rejected; CRLF-only and comment-only were accepted, as
spec 6.3 and 10.3 decision 7 require.

### Cross-check with `PROJECT_PROFILE.md` (Shared)

| Profile statement | Spec status |
|---|---|
| Public repos only; no per-owner cache | Matches: public clone; content-keyed shared cache. |
| VS Code extension, forks, no standalone app | Matches. The profile also has an earlier "commercial desktop app / company only provides an API" bullet; the later confirmed extension and client/server split decisions win. No spec change. |
| Client clones/parses/checks; server graphs/plans/validates/caches; server never clones | Matches. Teaching source is uploaded by the client as bounded excerpts (10.3 decision 6); the server does not fetch or verify it. |
| Cache key `(repo, commit SHA, manifest_hash, planner_version)` | Matches. |
| Output is an ordered task list; retype original code; code match (AST or token); no new code | Matches. |
| Milestones may add the repo's own build/test; no tests -> code match only | Matches; build commands only accompany a test command, and build-only repos get no milestone. This is an interpretation, not a contradiction. |
| No hints/test generation/error explanation; LLM server-side only | Matches. |
| Non-authorable files | Profile now records the materialise/hash/`not_retyped` decision (line 40); spec matches in 4.6, 5.8 and 10.3. |
| Lead spot-check: 4 of 11 SHA-256 values match whole-file HEAD blobs; other 7 likely slices | Confirmed: 4 whole-file, 6 `nodes.py` slices and 1 prefix; none was a wrong value. Added provenance table (9.6) and the missing `utils/call_llm.py` whole-file hash `59d1…`. |
| Profile line 41 says the spec is 1,837 lines and "open decisions are in section 10.3" | Stale after this revision: the spec is now 2,330 lines, 10.3 is the Decisions subsection, 10.4 records the former open-question decisions, and new findings are in 10.5. The profile itself was not edited by this Worker. |
| "Users use their own GitHub account" | Spec uses an anonymous public clone and a server-side GitHub token; consistent for public-only MVP. Private-repo auth is out of scope; not a contradiction. |
| Local clone holds the target code; retyping cannot be enforced; accepted | Matches; no technical enforcement added. |
| MVP languages Python/JS/TS/React/Next/HTML/CSS | Matches section 7. |
| Extension publication (Marketplace/Open VSX), off-main-thread worker, remote workspaces | Not specified here; these are extension-infrastructure items from the profile, outside this core/contract spec. No contradiction. |
| Task schema was a chat draft, not written down | This spec writes it; no contradiction. |

Silently added assumptions retained or fixed:

No behavioral contradiction with the confirmed decisions was found. The earlier
"commercial desktop app" wording and "users use their own GitHub account" are the
two profile statements that could be misread; the later delivery decision and the
public-only scope resolve them.

- **Fixed:** the extra "2,000 authorable files" cap was not in the human decision;
  removed. Product caps are now exactly 20k files / 5k source / 300k lines.
- **Fixed:** non-authorable files moved from recommendation to the 10.3 decision and
  are represented as provisioning entries (5.8).
- **Fixed:** "165/187 generated docs" corrected to 165/186 Markdown docs; 187 is the
  docs path count including `_config.yml`.
- **New open from the JS/TS run:** oversized-function cutting, source imports of
  generated build outputs, the HTML pass-check profile, and milestone execution
  (10.5). The older open items were accepted in 10.4.
- **Implementation assumptions, not product decisions:** `max_tasks`/per-file bounds
  (2.9), minimal environment/no network for milestone execution (8.4), and the
  separate learner repo wording (now "the user's own learner repo"). None conflicts
  with the profile.

### Unverified items

Tree-sitter WASM, the production normalisers, the LLM planner and the extension
were **not** available here. Every claim that depends on them is marked ❌ or ⚠️.
Unverified: partial-clone filter support on GitHub; tree-sitter parse
quality/coverage for every grammar; HTML AST normalisation and a JS/TS conformance
corpus (JS/TS/CSS normalisation is partly verified by the prototype); Next.js Pages
Router/route groups/parallel routes/middleware; YAML/TOML parser choice; milestone
command execution; LLM cost/latency and the provisional gates; the exact first-add
date for repos with rewritten history; and whether aicore can always fetch source at
a pinned SHA within GitHub rate limits. Cost and latency figures remain estimates;
the only measured production figures in this project are gitdiagram's diagram
experiment (≈$0.005 and 8.3 s median per diagram, `aicore_approaches.md` §2.4),
which is a different workload.

