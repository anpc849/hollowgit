# HollowGit for VS Code

Rebuild open-source repositories by hand with a task roadmap, inline Ghost Code, and save-time verification. HollowGit plans projects locally by default.

## Setup

1. Install HollowGit from the [source repository and Quickstart](https://github.com/anpc849/hollowgit#quickstart).
2. From the repository root, run `npm --prefix extension ci` and `npm --prefix extension run package`. Install the resulting file with `code --install-extension extension/hollowgit-0.1.0.vsix --force`.
3. Set `hollowgit.pythonPath` in VS Code User Settings to the absolute path of the HollowGit virtual environment interpreter. Use `.venv\Scripts\python.exe` on native Windows or `.venv/bin/python` on Ubuntu and WSL. Build and install inside WSL for Remote-WSL.
4. Run **Developer: Reload Window**, open the HollowGit sidebar, and use **HollowGit: Open Repository**. Choose a provider in **Settings → Mentor Guide** if needed.

Run the packaging command again after editing the extension to update the VSIX. Use **Settings → System → File completion sound** to control the completion sound.

## Mentor Guide

Open **HollowGit → Settings → Mentor Guide** to choose a provider, model, and **Thinking Effort**. HollowGit requests **Medium** by default when that level is supported. A model can also expose its own levels or an **On** and **Off** toggle. VS Code language models that do not expose an effort option to extensions use **Provider default**. Use **Cancel** in the HollowGit sidebar to stop a running Mentor Guide job.

For the Custom provider, HollowGit recognizes the official OpenAI, Gemini, and OpenRouter API hosts and default local ports for Ollama and LM Studio. For another compatible endpoint, set `hollowgit.llmCustomReasoningFormat` in VS Code User Settings to the format supported by your server. In a self-hosted HollowGit server, set `HOLLOWGIT_LLM_REASONING_EFFORT` and, for a custom endpoint, `HOLLOWGIT_LLM_CUSTOM_REASONING_FORMAT` in the server process environment.

When a supported source file passes, choose **Create & Explore** to generate and open an editable playground or **Next File** to continue. Use **Finish** after the final file. Playgrounds are available for Python, C, C++, HTML, CSS, JavaScript, JSX, TypeScript, and TSX. Open them from the sidebar and review the file before running it with your project's tools. HollowGit stores them in the workspace under `.hollowgit/practice/` and uses your configured Mentor Guide provider.

## License

[GNU Affero General Public License v3.0 only](https://github.com/anpc849/hollowgit/blob/main/LICENSE).
