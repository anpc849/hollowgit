# HollowGit VS Code Extension

Open-source VS Code extension (licensed under **GNU AGPL v3.0**) for reconstructing public GitHub repositories by hand — task by task — with inline Ghost Code, AST+closure verification, isolated per-repo virtual environments, rolling 10-task LLM enrichment, and consent-gated local milestones.

Compatible with VS Code, Cursor, Windsurf, VSCodium, and Remote-WSL (`"extensionKind": ["workspace"]`).

## Setup (Local-First — Zero Server Required)

1. Install the `hollowgit` Python package in a local virtual environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e .
   ```
2. Package and install this `.vsix` extension (or launch via `--extensionDevelopmentPath=./extension`):
   ```bash
   npm --prefix extension install
   npm --prefix extension run package
   code --install-extension extension/hollowgit-0.1.0.vsix --force
   ```
3. In VS Code **User Settings**, set `hollowgit.pythonPath` to your virtualenv Python interpreter (Linux/macOS: `<path-to-hollowgit>/.venv/bin/python`; Windows: `<path-to-hollowgit>\.venv\Scripts\python.exe`).
4. Click the **HollowGit** icon in the Activity Bar and run **HollowGit: Open Repository** with any public GitHub URL (or `/tree/<branch>/<subfolder>`) — no background server required!
5. Open the gear icon (**Settings**) inside the HollowGit panel to pick **VS Code Built-in AI (`vscode.lm` / GitHub Copilot — default)**, **Ollama / LM Studio** (free local models, no API key needed), or any BYOK provider (**OpenRouter**, **OpenAI**, **Google Gemini**, **Custom** — API keys are stored securely in VS Code `SecretStorage`).

## License

GNU Affero General Public License v3.0 (`AGPL-3.0-only`). See the `LICENSE` file in the repository root.
