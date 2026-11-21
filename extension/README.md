# HollowGit VS Code Extension (MVP)

Reconstruct public GitHub repositories task by task in VS Code using AST+closure matching, directive checks, hash-verified provisioning, and consent-gated local milestones.

## Setup

1. Start the HollowGit `aicore` server:
   ```bash
   prototype/.venv-hollowgit-proto/bin/python -m hollowgit server --port 8787
   ```
2. Install this `.vsix` package (or launch via `--extensionDevelopmentPath=./extension`).
3. Configure `hollowgit.pythonPath` to point to the Python environment containing `hollowgit` and `tree-sitter`.
4. Open an empty learner folder and run **HollowGit: Open Repository**.
