# HollowGit

<div align="center">

**For those who still want to write code in the age of vibe coding.**

[![CI](https://github.com/anpc849/hollowgit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/anpc849/hollowgit/actions/workflows/ci.yml)
[![License AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-blue)](LICENSE)

[Demo](#demo) · [Quickstart](#quickstart) · [Using HollowGit](#using-hollowgit) · [Contributing](CONTRIBUTING.md) · [Support](#support)

</div>

## For Agents

Copy this prompt and paste it into your AI coding agent.

```text
Help me get started with HollowGit from https://github.com/anpc849/hollowgit.

Clone the repo and follow the README to install HollowGit for my system, run the quickstart, and show me how to start practicing in VS Code.

If I ask to contribute, follow CONTRIBUTING.md.
```

---

## Demo

https://github.com/user-attachments/assets/db8bb61f-650b-48eb-8d50-966a1cb41f35

## Overview

In the age of vibe coding, you can go from an idea to a working codebase with over 1,000 lines of code in minutes. I’m not a vibe coding hater. To be honest, I built most of HollowGit with AI coding agents.

Maybe you still want to write code yourself because you think that skill will matter in the future. Or maybe you just want to understand what happens under the hood and get a little better at writing code with each project. Whatever your reason, you’re in the right place.

HollowGit helps you do that by guiding you through rebuilding an open-source project in VS Code, one verified task at a time.

- **Verified practice.** Syntax-tree checks tolerate formatting and ordinary comments while checking executable code and directives. Earlier sections of a split file are verified against their own prefixes.
- **Guided editing.** The sidebar roadmap, inline hints, and editor diagnostics help you find the next task or see where your code differs from the target.
- **Isolated milestones.** Python practice projects get their own virtual environment. Running project tests or installing dependencies requires Workspace Trust and your explicit approval.
- **Free-Edit Mode.** Completing the roadmap pauses strict checks so you can extend the project. A circular reveal and an optional sound mark the completion of an individual file.

## Supported Languages

| Language | File extensions | Syntax-tree verification |
| --- | --- | --- |
| C | `.c`, `.h` | ✅ |
| C++ | `.cpp`, `.cc`, `.cxx`, `.c++`, `.hpp`, `.hh`, `.hxx`, `.h++`, `.inl`, `.ipp`, `.tpp`, `.h` | ✅ |
| Python | `.py`, `.pyi` | ✅ |
| HTML | `.html`, `.htm` | ✅ |
| CSS | `.css` | ✅ |
| JavaScript | `.js`, `.mjs`, `.cjs` | ✅ |
| JSX | `.jsx` | ✅ |
| TypeScript | `.ts`, `.mts`, `.cts` | ✅ |
| TSX | `.tsx` | ✅ |

## Quickstart

You need Git and Python 3.11 or newer. To build the extension, use Node.js 26 LTS and VS Code with the `code` command available. Run the Ubuntu commands inside WSL if you use VS Code Remote-WSL.

```sh
git clone https://github.com/anpc849/hollowgit.git
cd hollowgit
```

### Ubuntu or WSL

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m hollowgit start sample:good --workspace ../hollowgit-demo --teaching-mode deterministic
.venv/bin/python -m hollowgit status --workspace ../hollowgit-demo
```

### Windows PowerShell

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m hollowgit start sample:good --workspace ..\hollowgit-demo --teaching-mode deterministic
.\.venv\Scripts\python.exe -m hollowgit status --workspace ..\hollowgit-demo
```

The built-in sample creates a seven-task roadmap in a new practice directory. This quickstart uses local planning and deterministic teaching, so it runs without an API key.

### Install the VS Code extension

From the repository root, run these commands in either shell:

```sh
npm --prefix extension ci
npm --prefix extension run package
code --install-extension extension/hollowgit-0.1.0.vsix --force
```

1. Set `hollowgit.pythonPath` in VS Code **User Settings** to the absolute path of `.venv/bin/python` on Ubuntu or WSL, or `.venv\Scripts\python.exe` on native Windows.
2. Run **Developer: Reload Window** and open the HollowGit sidebar. In Remote-WSL, install and configure the extension in the WSL environment.
3. Use the path printed by the packaging command if the VSIX filename changes. Run `npm --prefix extension run package` again after source changes to refresh the installable file.

## Using HollowGit

Create a dedicated folder such as `hollowgit-repos` and select it when opening a repository. HollowGit creates a separate subfolder there for each practice repo.

1. Run **HollowGit: Open Repository**, choose a practice folder, and enter a public GitHub repository URL or a link to a subfolder.
2. Open an unlocked task from the roadmap. Type the code yourself, use the inline hints when needed, and save to check your work.
3. When a milestone is ready, review the command before approving it. HollowGit runs it in the learner workspace with a timeout and an output limit.
4. To mute completion sounds, open **HollowGit → Settings → System → File completion sound**.

The extension uses local planning by default. Choose a provider in **Settings → Mentor Guide**. HollowGit supports VS Code Built-in AI, the Antigravity, Codex, and OpenCode CLIs, and Custom OpenAI-compatible endpoints such as OpenRouter, Ollama, and LM Studio. Optional API keys entered in VS Code are stored in SecretStorage. After completing a supported source file, choose **Create & Explore** to open a generated playground or **Next File** to keep working.

**Thinking Effort** defaults to **Medium** when the provider and model support that level. **Provider default** lets the model use its own setting. Select an explicit model in OpenCode to use a thinking variant. HollowGit sends up to eight teaching tasks in a model request and retries missing walkthroughs in smaller groups when needed.

The CLI also supports `show` and `check` for a practice workspace. Run `python -m hollowgit --help` with the installed interpreter for the full command list. An optional self-hosted planner is available through `python -m hollowgit server --port 8787`.

## Architecture

| Area | Responsibility |
| --- | --- |
| [`hollowgit/core/`](hollowgit/core/) | Git manifests, syntax trees, task ordering, plan validation, isolated environments, and milestone execution. |
| [`hollowgit/client/`](hollowgit/client/) | Repository ingestion, local session state, file verification, and the JSON CLI bridge. |
| [`hollowgit/server/`](hollowgit/server/) | Planning service, SQLite cache, and Mentor Guide. |
| [`extension/`](extension/) | VS Code commands, the React/Astryx sidebar, inline hints, and editor feedback. |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, local verification, and the pull request process. GitHub Actions runs tests and checks the packaged extension on Ubuntu and Windows.

## Star History

<a href="https://www.star-history.com/?repos=anpc849%2Fhollowgit">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=anpc849/hollowgit&amp;type=date&amp;theme=dark">
    <img src="https://api.star-history.com/chart?repos=anpc849/hollowgit&amp;type=date" alt="HollowGit GitHub stars over time">
  </picture>
</a>

## Support

**If you find this project helpful and would like to support its development, consider buying me a coffee!** ☕

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/huangan)

You can also support the project via MoMo.

<img src="assets/momo-qr.jpg" alt="MoMo QR code" width="240">

## Acknowledgments

HollowGit draws on ideas from [PocketFlow-Tutorial-Codebase-Knowledge](https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge) and [Codebase-to-Tutorial](https://github.com/subhadeeproy3902/Codebase-to-Tutorial) for teaching and repository analysis, [codeflow](https://github.com/braedonsaunders/codeflow) for deterministic static analysis, and [gitdiagram](https://github.com/ahmedkhaleel2004/gitdiagram) for bounded, evidence-grounded repository context.

## License

HollowGit is available under the [GNU Affero General Public License v3.0 only](LICENSE).
