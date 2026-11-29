# Contributing to HollowGit

Start with the [Quickstart](README.md#quickstart). Use an existing issue or open one to discuss substantial changes to behavior, dependencies, or supported platforms. For a bug, include the smallest public reproduction you can share, your operating system, and the relevant Python and VS Code versions.

## Where to work

| Change | Location |
| --- | --- |
| Repository analysis, task ordering, AST checks, or milestone execution | `hollowgit/core/` |
| Practice session state, save-time verification, or the editor bridge | `hollowgit/client/` |
| Planning, caching, or teaching providers | `hollowgit/server/` |
| VS Code commands, the sidebar, or inline editor feedback | `extension/` |

When adding language support, cover parser behavior, dependency extraction, and full-file or sliced verification with small fixtures. Keep workspace and execution checks in the Python and extension test suites when a change crosses their boundary.

## Local verification

Fork the repository, create a topic branch from the current `main`, and keep the PR focused on one change. Use an isolated Python 3.11 or 3.12 environment and Node.js 26 LTS. The commands below use the virtual environment's `python`. On Windows PowerShell you can invoke it as `.\.venv\Scripts\python.exe`, and on Ubuntu or WSL as `.venv/bin/python`.

```sh
python -m pip install -e ".[dev]"
python -m ruff check hollowgit tests .github/scripts
python -m pytest -q
npm --prefix extension ci
npm --prefix extension test
npm --prefix extension run package
python .github/scripts/verify_ci.py vsix
python .github/scripts/verify_ci.py quickstart
```

The quickstart check uses a generated sample and temporary directories. The tests use fixtures and local HTTP mocks. Install and run the packaged extension in VS Code for changes to editor UI or operating-system behavior. Report the platforms tested and the observed behavior in the PR.

Keep dependencies, local settings, practice sessions, generated bundles, and VSIX files out of commits. Use synthetic fixtures and placeholder values for credentials. For security issues involving sensitive details, contact the maintainer privately. [GitHub @anpc849](https://github.com/anpc849)

## Pull requests

Describe what changed, why, and which checks you ran. Include reproduction steps and coverage for a bug fix. Follow the [PR template](.github/PULL_REQUEST_TEMPLATE.md) and respond to requested changes before asking for another review.

GitHub Actions checks Python 3.11 and 3.12 and the Node.js 26 extension on Ubuntu and Windows. It builds and inspects the VSIX on both operating systems, runs the deterministic quickstart, and checks PR file hygiene and secrets. A maintainer merges once the checks and required approvals pass. Changes covered by [CODEOWNERS](.github/CODEOWNERS), including the root README, require approval from the named owner.

## Maintainer setup

On GitHub, protect `main` with **Require a pull request before merging** and **Require review from Code Owners**. When the first workflow run is available, add **CI passed** as a required status check. Keep write access limited to the maintainers responsible for merging. Decide how to handle owner-authored PRs for protected files before enabling the rule, since GitHub prevents authors from approving their own PRs. Verify the rules with a PR that changes a CODEOWNERS path and check the Windows and Ubuntu results. [GitHub Rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)
