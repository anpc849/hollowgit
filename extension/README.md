# HollowGit VS Code Extension

Open-source VS Code extension (licensed under **GNU AGPL v3.0**) for reconstructing public GitHub repositories by hand — task by task — with inline Ghost Code, AST+closure verification, isolated per-repo virtual environments, and consent-gated local milestones.

Compatible with VS Code, Cursor, Windsurf, VSCodium, and Remote-WSL (`"extensionKind": ["workspace"]`).

## Setup

1. Install the `hollowgit` Python package in a local virtual environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e .
   ```
2. Start the local HollowGit `aicore` server:
   ```bash
   hollowgit server --port 8787
   ```
   *(Optional: export `OPENROUTER_API_KEY` beforehand to enable multi-language AI teaching walkthroughs.)*
3. Package and install this `.vsix` extension (or launch via `--extensionDevelopmentPath=./extension`):
   ```bash
   npm --prefix extension install
   npm --prefix extension run package
   code --install-extension extension/hollowgit-0.1.0.vsix --force
   ```
4. In VS Code Settings, set `hollowgit.pythonPath` to your virtualenv Python interpreter (e.g. `<path-to-hollowgit>/.venv/bin/python`).
5. Click the **HollowGit** icon in the Activity Bar and run **HollowGit: Open Repository** with any public GitHub URL.

## License

GNU Affero General Public License v3.0 (`AGPL-3.0-only`). See [../LICENSE](../LICENSE).
