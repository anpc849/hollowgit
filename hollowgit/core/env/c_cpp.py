"""C and C++ standard/build requirement detection and local toolchain probing."""

from __future__ import annotations

import os
import re
import shutil
import sys

from .common import _probe_cmd, _read_repo_file_text, evaluate_version_spec, parse_version_tuple


C_CPP_BUILD_FILES = (
    "CMakeLists.txt",
    "Makefile",
    "GNUmakefile",
    "meson.build",
    "vcpkg.json",
    "conanfile.txt",
    "conanfile.py",
)

# Minimum compiler versions for full support of each C/C++ language standard.
_MIN_CXX_COMPILER_FOR_STD: dict[str, dict[str, str]] = {
    "C++11": {"gcc": ">=4.8.1", "clang": ">=3.3"},
    "C++14": {"gcc": ">=5.0", "clang": ">=3.4"},
    "C++17": {"gcc": ">=7.0", "clang": ">=5.0"},
    "C++20": {"gcc": ">=10.0", "clang": ">=10.0"},
    "C++23": {"gcc": ">=12.0", "clang": ">=16.0"},
    "C++26": {"gcc": ">=14.0", "clang": ">=18.0"},
}

_MIN_C_COMPILER_FOR_STD: dict[str, dict[str, str]] = {
    "C99": {"gcc": ">=4.5", "clang": ">=3.0"},
    "C11": {"gcc": ">=4.9", "clang": ">=3.1"},
    "C17": {"gcc": ">=8.0", "clang": ">=6.0"},
    "C23": {"gcc": ">=14.0", "clang": ">=18.0"},
}


def _compiler_family(compiler_info: dict | None) -> str | None:
    if not compiler_info:
        return None
    name = str(compiler_info.get("name") or "").lower()
    detail = str(compiler_info.get("detail") or "").lower()
    if "clang" in name or "clang" in detail:
        return "clang"
    if any(tok in name for tok in ("gcc", "g++")) or "gcc" in detail or "free software foundation" in detail:
        return "gcc"
    return None


def check_compiler_standard_compat(
    compiler_info: dict | None,
    standard: str | None,
    *,
    is_cpp: bool,
) -> tuple[bool, str | None]:
    """Return ``(compatible, required_spec)`` for a detected compiler and C/C++ standard."""
    if not compiler_info or not standard:
        return True, None
    family = _compiler_family(compiler_info)
    if not family:
        return True, None
    table = _MIN_CXX_COMPILER_FOR_STD if is_cpp else _MIN_C_COMPILER_FOR_STD
    req_spec = (table.get(standard.upper()) or {}).get(family)
    if not req_spec:
        return True, None
    ver = compiler_info.get("version")
    if not ver:
        return True, req_spec
    return evaluate_version_spec(ver, req_spec), req_spec


def build_c_cpp_install_hint(
    missing_tools: list[str],
    *,
    build_system: str,
    platform_name: str | None = None,
) -> str | None:
    """Return a safe, OS-appropriate install command suggestion (never executed automatically)."""
    if not missing_tools:
        return None
    plat = (platform_name or sys.platform).lower()
    joined = " ".join(missing_tools).lower()
    need_compiler = "compiler" in joined or "gcc" in joined or "g++" in joined
    need_cmake = "cmake" in joined or build_system == "cmake"
    need_make = "make" in joined
    need_meson = "meson" in joined
    need_ninja = "ninja" in joined

    if plat.startswith("linux"):
        pkgs: list[str] = []
        if need_compiler or need_make:
            pkgs.append("build-essential")
        if need_cmake:
            pkgs.append("cmake")
        if need_meson:
            pkgs.append("meson")
        if need_ninja:
            pkgs.append("ninja-build")
        if not pkgs:
            pkgs.append("build-essential")
        return f"sudo apt update && sudo apt install -y {' '.join(pkgs)}"

    if plat == "darwin":
        cmds: list[str] = []
        if need_compiler or need_make:
            cmds.append("xcode-select --install")
        brew_pkgs = [p for p, needed in (("cmake", need_cmake), ("meson", need_meson), ("ninja", need_ninja)) if needed]
        if brew_pkgs:
            cmds.append(f"brew install {' '.join(brew_pkgs)}")
        return " && ".join(cmds) if cmds else "xcode-select --install"

    if plat.startswith("win"):
        cmds = []
        if need_compiler or need_make:
            cmds.append("winget install -e --id MSYS2.MSYS2")
        if need_cmake:
            cmds.append("winget install -e --id Kitware.CMake")
        if need_ninja:
            cmds.append("winget install -e --id Ninja-build.Ninja")
        return " ; ".join(cmds) if cmds else "winget install -e --id MSYS2.MSYS2"

    return None

_CMAKE_MIN_RE = re.compile(r"cmake_minimum_required\s*\(\s*VERSION\s+([0-9]+(?:\.[0-9]+){1,2})", re.I)
_CMAKE_CXX_STD_RE = re.compile(r"CMAKE_CXX_STANDARD\s+(\d{2})\b|\bcxx_std_(\d{2})\b", re.I)
_CMAKE_C_STD_RE = re.compile(r"CMAKE_C_STANDARD\s+(\d{2})\b|\bc_std_(\d{2})\b", re.I)
_FLAG_CXX_STD_RE = re.compile(r"-std=(?:c\+\+|gnu\+\+)(\d\w*)", re.I)
_FLAG_C_STD_RE = re.compile(r"-std=(?:c|gnu)(\d{2})\b", re.I)
_MESON_CXX_STD_RE = re.compile(r"cpp_std\s*=\s*(?:c\+\+|gnu\+\+)(\d\w*)", re.I)
_MESON_C_STD_RE = re.compile(r"c_std\s*=\s*(?:c|gnu)(\d{2})\b", re.I)
_README_CXX_STD_RE = re.compile(r"\bC\+\+(11|14|17|20|23|26)\b", re.I)
_README_C_STD_RE = re.compile(r"\bC(89|90|99|11|17|23)\b")
_README_CMAKE_RE = re.compile(r"\bcmake\s*(?:>=|version\s+)?([0-9]+\.[0-9]+(?:\.[0-9]+)?)", re.I)


def _extract_version_str(output: str) -> str | None:
    tup = parse_version_tuple(output)
    if tup is None:
        return None
    return f"{tup[0]}.{tup[1]}.{tup[2]}"


def _probe_tool(candidates: tuple[tuple[str, list[str]], ...]) -> dict | None:
    for name, version_args in candidates:
        found = shutil.which(name)
        if not found:
            continue
        ok, first_line = _probe_cmd([found, *version_args])
        if not ok and not first_line:
            continue
        version = _extract_version_str(first_line)
        return {
            "name": name,
            "path": found,
            "version": version,
            "detail": first_line or name,
        }
    return None


def detect_c_cpp_dep_files(workspace_dir: str, manifest: dict | None = None) -> list[str]:
    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    found: list[str] = []
    for rel in C_CPP_BUILD_FILES:
        if rel in manifest_paths or os.path.isfile(os.path.join(workspace_dir, rel)):
            found.append(rel)
    return found


def detect_c_cpp_requirements(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
) -> dict:
    """Detect C/C++ languages, standards, build system, and minimum CMake version."""
    uses_c = False
    uses_cpp = False
    if manifest:
        for entry in manifest.get("files", []):
            if entry.get("excluded_reason") is not None or entry.get("is_binary"):
                continue
            if entry.get("role") in {"fixture", "example", "agent-instruction"}:
                continue
            lang = entry.get("language")
            if lang == "c":
                uses_c = True
            elif lang == "cpp":
                uses_cpp = True

    dep_files = detect_c_cpp_dep_files(workspace_dir, manifest)
    if "CMakeLists.txt" in dep_files:
        build_system = "cmake"
    elif "meson.build" in dep_files:
        build_system = "meson"
    elif "Makefile" in dep_files or "GNUmakefile" in dep_files:
        build_system = "make"
    else:
        build_system = "compiler"

    c_standard: str | None = None
    cpp_standard: str | None = None
    standard_source: str | None = None
    required_cmake: str | None = None
    cmake_source: str | None = None

    cmake_txt = _read_repo_file_text(workspace_dir, "CMakeLists.txt", clone_blobs)
    if cmake_txt:
        m_ver = _CMAKE_MIN_RE.search(cmake_txt)
        if m_ver:
            required_cmake = f">={m_ver.group(1)}"
            cmake_source = "CMakeLists.txt"
        m_cxx = _CMAKE_CXX_STD_RE.search(cmake_txt) or _FLAG_CXX_STD_RE.search(cmake_txt)
        if m_cxx:
            std_val = next((g for g in m_cxx.groups() if g), None)
            if std_val:
                cpp_standard = f"C++{std_val}"
                standard_source = "CMakeLists.txt"
        m_c = _CMAKE_C_STD_RE.search(cmake_txt) or _FLAG_C_STD_RE.search(cmake_txt)
        if m_c:
            std_val = next((g for g in m_c.groups() if g), None)
            if std_val:
                c_standard = f"C{std_val}"
                standard_source = standard_source or "CMakeLists.txt"

    for mk_name in ("Makefile", "GNUmakefile"):
        mk_txt = _read_repo_file_text(workspace_dir, mk_name, clone_blobs)
        if not mk_txt:
            continue
        if not cpp_standard:
            m_cxx = _FLAG_CXX_STD_RE.search(mk_txt)
            if m_cxx:
                cpp_standard = f"C++{m_cxx.group(1)}"
                standard_source = standard_source or mk_name
        if not c_standard:
            m_c = _FLAG_C_STD_RE.search(mk_txt)
            if m_c:
                c_standard = f"C{m_c.group(1)}"
                standard_source = standard_source or mk_name

    meson_txt = _read_repo_file_text(workspace_dir, "meson.build", clone_blobs)
    if meson_txt:
        if not cpp_standard:
            m_cxx = _MESON_CXX_STD_RE.search(meson_txt)
            if m_cxx:
                cpp_standard = f"C++{m_cxx.group(1)}"
                standard_source = standard_source or "meson.build"
        if not c_standard:
            m_c = _MESON_C_STD_RE.search(meson_txt)
            if m_c:
                c_standard = f"C{m_c.group(1)}"
                standard_source = standard_source or "meson.build"

    if isinstance(readme_context, dict):
        corpus_parts = [str(readme_context.get("summary") or "")]
        for key in ("prerequisites", "architecture_notes", "setup_commands"):
            vals = readme_context.get(key)
            if isinstance(vals, list):
                corpus_parts.extend(str(v) for v in vals)
        corpus = "\n".join(corpus_parts)
        src_path = readme_context.get("source_path") or "README.md"
        if not cpp_standard:
            m_cxx = _README_CXX_STD_RE.search(corpus)
            if m_cxx:
                cpp_standard = f"C++{m_cxx.group(1)}"
                standard_source = standard_source or src_path
        if not c_standard and uses_c:
            m_c = _README_C_STD_RE.search(corpus)
            if m_c:
                c_standard = f"C{m_c.group(1)}"
                standard_source = standard_source or src_path
        if not required_cmake and build_system == "cmake":
            m_cm = _README_CMAKE_RE.search(corpus)
            if m_cm:
                required_cmake = f">={m_cm.group(1)}"
                cmake_source = src_path

    languages: list[str] = []
    if uses_c:
        languages.append("c")
    if uses_cpp:
        languages.append("cpp")
    if not languages:
        languages = ["cpp"] if cpp_standard else ["c"]

    return {
        "languages": languages,
        "uses_c": "c" in languages,
        "uses_cpp": "cpp" in languages,
        "build_system": build_system,
        "dep_files": dep_files,
        "c_standard": c_standard,
        "cpp_standard": cpp_standard,
        "standard_source": standard_source,
        "required_cmake": required_cmake,
        "cmake_source": cmake_source,
    }


def ensure_c_cpp_env(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
) -> dict:
    """Inspect local C/C++ compilers and build tools needed for this repository."""
    req = detect_c_cpp_requirements(
        workspace_dir,
        manifest=manifest,
        clone_blobs=clone_blobs,
        readme_context=readme_context,
    )
    checks: list[dict] = []
    missing_tools: list[str] = []

    c_compiler = None
    cpp_compiler = None
    build_tool = None
    cmake_version_match = True
    compiler_standard_match = True

    if req["uses_c"]:
        c_compiler = _probe_tool((
            ("gcc", ["--version"]),
            ("clang", ["--version"]),
            ("cc", ["--version"]),
            ("cl", []),
        ))
        c_std_ok, c_min_spec = check_compiler_standard_compat(c_compiler, req["c_standard"], is_cpp=False)
        if not c_std_ok:
            compiler_standard_match = False
        if c_compiler is None:
            c_detail = "gcc or clang not found on PATH"
            missing_tools.append("C compiler (gcc/clang)")
        elif not c_std_ok:
            c_detail = f"{c_compiler['name']} {c_compiler['version']} (needs {c_min_spec} for {req['c_standard']})"
            missing_tools.append(f"{c_compiler['name']} {c_min_spec} ({req['c_standard']})")
        else:
            c_detail = f"{c_compiler['name']} {c_compiler['version'] or ''}".strip()
        checks.append({
            "id": "c_compiler",
            "label": "C compiler",
            "required": True,
            "ok": c_compiler is not None and c_std_ok,
            "version": c_compiler["version"] if c_compiler else None,
            "detail": c_detail,
        })

    if req["uses_cpp"]:
        cpp_compiler = _probe_tool((
            ("g++", ["--version"]),
            ("clang++", ["--version"]),
            ("c++", ["--version"]),
            ("cl", []),
        ))
        cpp_std_ok, cpp_min_spec = check_compiler_standard_compat(cpp_compiler, req["cpp_standard"], is_cpp=True)
        if not cpp_std_ok:
            compiler_standard_match = False
        if cpp_compiler is None:
            cpp_detail = "g++ or clang++ not found on PATH"
            missing_tools.append("C++ compiler (g++/clang++)")
        elif not cpp_std_ok:
            cpp_detail = f"{cpp_compiler['name']} {cpp_compiler['version']} (needs {cpp_min_spec} for {req['cpp_standard']})"
            missing_tools.append(f"{cpp_compiler['name']} {cpp_min_spec} ({req['cpp_standard']})")
        else:
            cpp_detail = f"{cpp_compiler['name']} {cpp_compiler['version'] or ''}".strip()
        checks.append({
            "id": "cpp_compiler",
            "label": "C++ compiler",
            "required": True,
            "ok": cpp_compiler is not None and cpp_std_ok,
            "version": cpp_compiler["version"] if cpp_compiler else None,
            "detail": cpp_detail,
        })

    build_system = req["build_system"]
    if build_system == "cmake":
        build_tool = _probe_tool((("cmake", ["--version"]),))
        cmake_ver = build_tool["version"] if build_tool else None
        req_cmake = req["required_cmake"]
        cmake_version_match = (
            evaluate_version_spec(cmake_ver, req_cmake)
            if (build_tool and req_cmake)
            else (build_tool is not None)
        )
        req_suffix = f" (requires {req_cmake})" if req_cmake else ""
        if build_tool:
            cmake_detail = f"cmake {cmake_ver or ''}".strip() + (req_suffix if not cmake_version_match else "")
        else:
            cmake_detail = f"cmake not found on PATH{req_suffix}"
        checks.append({
            "id": "cmake",
            "label": "CMake",
            "required": True,
            "ok": build_tool is not None and cmake_version_match,
            "version": cmake_ver,
            "detail": cmake_detail,
        })
        if build_tool is None:
            missing_tools.append("cmake")
        elif not cmake_version_match:
            missing_tools.append(f"cmake {req_cmake}")

        gen_tool = _probe_tool((("ninja", ["--version"]), ("make", ["--version"])))
        checks.append({
            "id": "cmake_generator",
            "label": "Build backend (ninja / make)",
            "required": False,
            "ok": gen_tool is not None,
            "version": gen_tool["version"] if gen_tool else None,
            "detail": f"{gen_tool['name']} {gen_tool['version'] or ''}".strip() if gen_tool else "optional (ninja or make recommended)",
        })
    elif build_system == "make":
        build_tool = _probe_tool((("make", ["--version"]), ("gmake", ["--version"])))
        checks.append({
            "id": "make",
            "label": "Make",
            "required": True,
            "ok": build_tool is not None,
            "version": build_tool["version"] if build_tool else None,
            "detail": f"{build_tool['name']} {build_tool['version'] or ''}".strip() if build_tool else "make not found on PATH",
        })
        if build_tool is None:
            missing_tools.append("make")
    elif build_system == "meson":
        build_tool = _probe_tool((("meson", ["--version"]),))
        ninja_tool = _probe_tool((("ninja", ["--version"]),))
        checks.append({
            "id": "meson",
            "label": "Meson",
            "required": True,
            "ok": build_tool is not None,
            "version": build_tool["version"] if build_tool else None,
            "detail": f"meson {build_tool['version'] or ''}".strip() if build_tool else "meson not found on PATH",
        })
        checks.append({
            "id": "ninja",
            "label": "Ninja",
            "required": True,
            "ok": ninja_tool is not None,
            "version": ninja_tool["version"] if ninja_tool else None,
            "detail": f"ninja {ninja_tool['version'] or ''}".strip() if ninja_tool else "ninja not found on PATH",
        })
        if build_tool is None:
            missing_tools.append("meson")
        if ninja_tool is None:
            missing_tools.append("ninja")

    ready = all(c["ok"] for c in checks if c["required"])
    summary_parts: list[str] = []
    primary_comp = cpp_compiler or c_compiler
    if primary_comp:
        summary_parts.append(f"{primary_comp['name']} {primary_comp['version'] or ''}".strip())
    if build_tool:
        summary_parts.append(f"{build_tool['name']} {build_tool['version'] or ''}".strip())
    summary = " · ".join(summary_parts) if summary_parts else "toolchain missing"

    warning = None
    install_hint = None
    if missing_tools:
        warning = f"Missing or outdated C/C++ toolchain tool(s): {', '.join(missing_tools)}."
        install_hint = build_c_cpp_install_hint(missing_tools, build_system=build_system)

    return {
        "kind": "c_cpp",
        "label": "C/C++ Toolchain",
        "ready": ready,
        "languages": req["languages"],
        "c_standard": req["c_standard"],
        "cpp_standard": req["cpp_standard"],
        "standard_source": req["standard_source"],
        "compiler_standard_match": compiler_standard_match,
        "build_system": build_system,
        "dep_files": req["dep_files"],
        "required_cmake": req["required_cmake"],
        "cmake_source": req["cmake_source"],
        "cmake_version_match": cmake_version_match,
        "c_compiler": c_compiler,
        "cpp_compiler": cpp_compiler,
        "build_tool": build_tool,
        "summary": summary,
        "checks": checks,
        "missing_tools": missing_tools,
        "warning": warning,
        "install_hint": install_hint,
        "can_install_deps": False,
        "deps_installed": False,
    }
