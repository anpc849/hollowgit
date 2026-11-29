"""Built-in deterministic sample git repository generator for instant offline testing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT_CONTENTS = {
    "pyproject.toml": """[project]
name = "sampletool"
version = "0.1.0"
description = "Tiny deterministic sample tool for HollowGit MVP testing"
requires-python = ">=3.10"
""",
    "README.md": """# sampletool

A tiny deterministic sample project built into HollowGit so you can test the
full learning loop (AST checks, directive checks, provisioning, and milestones)
offline in seconds.
""",
    "sampletool/__init__.py": """\"\"\"Tiny sample package.\"\"\"
""",
    "sampletool/util.py": """# type: ignore
# noqa: E501


def add(left, right):
    \"\"\"Return the sum of two numbers.\"\"\"
    return left + right


def slugify(value):
    \"\"\"Lowercase words and join them with dashes.\"\"\"
    return "-".join(value.strip().lower().split())


def clamp(value, low, high):
    \"\"\"Keep value inside the inclusive range.\"\"\"
    if value < low:
        return low
    if value > high:
        return high
    return value
""",
}

CORE_V1 = """def make_greeting(name):
    \"\"\"Build the first line of the greeting.\"\"\"
    return f"Hello {name}"
"""

CORE_V2 = """def make_greeting(name):
    \"\"\"Build the first line of the greeting.\"\"\"
    return f"Hello {name}"


class Runner:
    \"\"\"Small stateful runner used by the CLI.\"\"\"

    def __init__(self, name):
        self.name = name
        self.lines = []

    def say(self, text):
        self.lines.append(text)
        return text

    def finish(self):
        self.say(make_greeting(self.name))
        return "\\n".join(self.lines)
"""

CLI = """import argparse

from sampletool.core import Runner


def build_parser():
    parser = argparse.ArgumentParser(prog="sampletool")
    parser.add_argument("name", nargs="?", default="world")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return Runner(args.name).finish()


if __name__ == "__main__":
    print(main())
"""

TEST_GOOD = """import unittest

from sampletool.core import Runner, make_greeting
from sampletool.util import add, clamp, slugify


class UtilTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)

    def test_slugify(self):
        self.assertEqual(slugify("  Hello World  "), "hello-world")

    def test_clamp(self):
        self.assertEqual(clamp(12, 0, 10), 10)


class CoreTests(unittest.TestCase):
    def test_greeting(self):
        self.assertEqual(make_greeting("Ada"), "Hello Ada")

    def test_runner(self):
        self.assertEqual(Runner("Ada").finish(), "Hello Ada")


if __name__ == "__main__":
    unittest.main()
"""

TEST_FAILING = TEST_GOOD.replace(
    'self.assertEqual(make_greeting("Ada"), "Hello Ada")',
    'self.assertEqual(make_greeting("Ada"), "Hi Ada")',
)

TEST_HANGING = TEST_GOOD.replace(
    "import unittest\n",
    "import time\nimport unittest\n",
).replace(
    '    def test_runner(self):\n        self.assertEqual(Runner("Ada").finish(), "Hello Ada")',
    '    def test_runner(self):\n        time.sleep(60)\n        self.assertEqual(Runner("Ada").finish(), "Hello Ada")',
)


def _git(repo: Path, *args: str, env: dict | None = None) -> None:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")


def _commit(repo: Path, message: str, date: str, paths: list[str]) -> None:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Sample Author",
        "GIT_AUTHOR_EMAIL": "sample@example.invalid",
        "GIT_COMMITTER_NAME": "Sample Author",
        "GIT_COMMITTER_EMAIL": "sample@example.invalid",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    })
    _git(repo, "add", "--", *paths, env=env)
    _git(repo, "commit", "-q", "-m", message, env=env)


def _write(repo: Path, relative: str, content: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def build_sample_repo(root: str | Path, variant: str = "good") -> str:
    if variant not in {"good", "notests", "failing", "hanging"}:
        raise ValueError(f"unknown sample variant: {variant}")
    root_path = Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    repo = root_path / f"sample-{variant}"
    if repo.exists():
        from .gitio import rmtree_force
        rmtree_force(str(repo))
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sample Author")
    _git(repo, "config", "user.email", "sample@example.invalid")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "commit.gpgsign", "false")

    for relative, content in ROOT_CONTENTS.items():
        _write(repo, relative, content)
    _commit(repo, "Initial project skeleton", "2026-01-01T00:00:00Z", list(ROOT_CONTENTS))

    _write(repo, "sampletool/core.py", CORE_V1)
    _commit(repo, "Add greeting core", "2026-01-02T00:00:00Z", ["sampletool/core.py"])

    _write(repo, "sampletool/core.py", CORE_V2)
    _commit(repo, "Add Runner to core", "2026-01-03T00:00:00Z", ["sampletool/core.py"])

    _write(repo, "sampletool/cli.py", CLI)
    _commit(repo, "Add CLI entry point", "2026-01-04T00:00:00Z", ["sampletool/cli.py"])

    if variant != "notests":
        test_body = {"good": TEST_GOOD, "failing": TEST_FAILING, "hanging": TEST_HANGING}[variant]
        _write(repo, "tests/__init__.py", "")
        _write(repo, "tests/test_core.py", test_body)
        _commit(repo, "Add unittest suite", "2026-01-05T00:00:00Z", ["tests/__init__.py", "tests/test_core.py"])

    return str(repo)
