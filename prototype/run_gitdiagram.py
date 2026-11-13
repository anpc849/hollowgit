#!/usr/bin/env python3
"""Run the aicore prototype on gitdiagram (TypeScript/Next.js/React/CSS).

    prototype/.venv-hollowgit-proto/bin/python -I prototype/run_gitdiagram.py
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from aicore.runner import run_repo  # noqa: E402

DEFAULT = os.path.join(os.path.dirname(HERE), "repo_reference", "gitdiagram")

if __name__ == "__main__":
    repo = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
    raise SystemExit(run_repo("gitdiagram", os.path.abspath(repo)))
