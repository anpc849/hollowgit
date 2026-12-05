"""Practice file formats and paths shared by the learner and Mentor Guide."""

from __future__ import annotations

from pathlib import PurePosixPath

PRACTICE_FORMATS = {
    "python": (".py",),
    "javascript": (".js", ".mjs", ".cjs"),
    "jsx": (".jsx",),
    "typescript": (".ts", ".mts", ".cts"),
    "tsx": (".tsx",),
    "c": (".c",),
    "cpp": (".cpp",),
    "html": (".html",),
    "css": (".html",),
}


def practice_path(source: str, language: str) -> str | None:
    formats = PRACTICE_FORMATS.get(language)
    if formats is None:
        return None
    path = PurePosixPath(source)
    ext = path.suffix.lower()
    output_ext = ext if ext in formats else formats[0]
    # Retain the original extension when the playground changes it (e.g. CSS → HTML).
    stem = path.stem if ext == output_ext else path.name
    return str(PurePosixPath(".hollowgit/practice") / path.parent / f"{stem}_playground{output_ext}")
