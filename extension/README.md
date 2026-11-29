# HollowGit for VS Code

Rebuild open-source repositories by hand with a task roadmap, inline Ghost Code, and save-time verification. HollowGit plans projects locally by default.

## Setup

1. Install HollowGit from the [source repository and Quickstart](https://github.com/anpc849/hollowgit#quickstart).
2. From the repository root, run `npm --prefix extension ci` and `npm --prefix extension run package`. Install the resulting file with `code --install-extension extension/hollowgit-0.1.0.vsix --force`.
3. Set `hollowgit.pythonPath` in VS Code User Settings to the absolute path of the HollowGit virtual environment interpreter. Use `.venv\Scripts\python.exe` on native Windows or `.venv/bin/python` on Ubuntu and WSL. Build and install inside WSL for Remote-WSL.
4. Run **Developer: Reload Window**, open the HollowGit sidebar, and use **HollowGit: Open Repository**. Choose an AI teaching provider in **Settings → AI** if needed.

Run the packaging command again after editing the extension to update the VSIX. Use **Settings → System → File completion sound** to control the completion sound.

## License

[GNU Affero General Public License v3.0 only](https://github.com/anpc849/hollowgit/blob/main/LICENSE).
