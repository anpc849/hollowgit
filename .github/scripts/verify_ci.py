"""Run the release checks shared by CI and local development."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parents[2]
EXTENSION = ROOT / "extension"
LOCAL_DIRECTORIES = {
    ".git", ".hollowgit", ".hollowgit-server", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".venv", "__pycache__", "node_modules", "repo_reference", "venv",
}


def is_local_file(path: PurePosixPath) -> bool:
    name = path.name.lower()
    env_file = name.endswith(".env") or name.startswith(".env")
    env_template = name in {".env.example", ".env.sample", ".env.template"}
    return (
        any(part.lower() in LOCAL_DIRECTORIES or part.lower().endswith(".egg-info") for part in path.parts)
        or (env_file and not env_template)
        or name.endswith((".pyc", ".pyo", ".vsix", ".pem", ".p12", ".pfx", ".key"))
        or name == "agents.md"
        or (name.startswith(("agents.", "project_profile")) and name.endswith(".md"))
    )


def check_tracked_files() -> None:
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    forbidden = []
    for name in names.decode("utf-8", "surrogateescape").split("\0"):
        if not name:
            continue
        path = PurePosixPath(name)
        if is_local_file(path) or tuple(part.lower() for part in path.parts[:2]) == ("extension", "media"):
            forbidden.append(repr(name))
    if forbidden:
        raise ValueError("Remove local or generated files from Git: " + ", ".join(forbidden))
    print("Tracked-file hygiene passed.")


def check_vsix() -> None:
    package = json.loads((EXTENSION / "package.json").read_text(encoding="utf-8"))
    archive = EXTENSION / f"{package['name']}-{package['version']}.vsix"
    with ZipFile(archive) as vsix:
        files = [item.filename for item in vsix.infolist() if not item.is_dir()]
        if len(files) != len(set(files)):
            raise ValueError("VSIX contains duplicate filenames.")
        for name in files:
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name or is_local_file(path):
                raise ValueError(f"Unexpected filename in VSIX: {name!r}")
            if name == "extension/media/sidebar-ssr.cjs" or path.parts[:2] in {
                ("extension", "test"), ("extension", "webview"),
            }:
                raise ValueError(f"Development-only file in VSIX: {name!r}")

        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        bundled_license = vsix.read("extension/LICENSE.txt").decode("utf-8")
        if bundled_license.splitlines() != license_text.splitlines():
            raise ValueError("Bundled VSIX license differs from the repository license.")

        manifest = ElementTree.fromstring(vsix.read("extension.vsixmanifest"))
        identity = manifest.find(".//{*}Identity")
        if identity is None or identity.attrib.get("Version") != package["version"]:
            raise ValueError("VSIX identity version differs from package.json.")

        paths = [
            EXTENSION / "package.json",
            EXTENSION / package["main"],
            EXTENSION / "media/sidebar.js",
            EXTENSION / "media/sidebar.css",
            EXTENSION / "sounds/file-complete.wav",
            *sorted((EXTENSION / "src").glob("*.js")),
        ]
        for source in dict.fromkeys(paths):
            if not source.resolve().is_relative_to(EXTENSION):
                raise ValueError(f"Build input escapes the extension directory: {source.name!r}")
            name = source.relative_to(ROOT).as_posix()
            content = source.read_bytes()
            if not content or vsix.read(name) != content:
                raise ValueError(f"VSIX entry differs from the current build: {name!r}")
    print(f"{archive.name} matches the current build.")


def check_quickstart() -> None:
    with TemporaryDirectory(prefix="hollowgit-quickstart-") as tmp:
        workspace = Path(tmp) / "practice"
        cli = [sys.executable, "-m", "hollowgit"]
        subprocess.run(
            [
                *cli, "start", "sample:good", "--workspace", str(workspace),
                "--storage-dir", str(Path(tmp) / "cache"), "--teaching-mode", "deterministic",
            ],
            cwd=tmp,
            check=True,
        )
        status = subprocess.check_output([*cli, "status", "--workspace", str(workspace)], cwd=tmp, text=True)
        if "0/7" not in status:
            raise ValueError(f"The sample roadmap did not have seven pending tasks.\n{status}")
    print("Deterministic quickstart passed.")


def main() -> None:
    checks = {"quickstart": check_quickstart, "tracked-files": check_tracked_files, "vsix": check_vsix}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=checks)
    args = parser.parse_args()
    try:
        checks[args.check]()
    except (OSError, ValueError, KeyError, BadZipFile, ElementTree.ParseError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{args.check} failed: {error}\n")


if __name__ == "__main__":
    main()
