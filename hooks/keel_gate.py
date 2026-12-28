#!/usr/bin/env python3
"""Unified Keel ecosystem shift-left gate for Antigravity hooks & Git pre-commit.

Tier 1 (PostToolUse / single-file, <250ms):
  - ast-grep (shared org rules + repo-local sgconfig.yml)
  - C11 `clang -std=c11 -fsyntax-only` + single-file LG-003 MSVC include/POSIX guards
  - Python `ast.parse()` syntax check
  - JS/MJS `node --check` syntax check
  - Compiler `.keel`: INV-003 LOC, single-file LG-001 layer-rank DAG, LG-012 LLVM IR safety, LG-014 par guard

Tier 2 (Stop / git-pre-commit / project-level, 1-6s):
  - `keel-lang*`: full `scripts/lint_guards.py`
  - `keel-vscode`: `tsc --noEmit` (when `.ts` touched/staged)
  - Pure Keel repos (`keel.toml` at root): `keel check --project <repo>` (when `.keel` touched/staged)

Tier 3 (PreToolUse, 0ms):
  - Frozen TCB/ABI v2 edit guard (`decision: "ask"`)
  - Wrong-CWD `run_command` guard preventing `keel-lang` relative scripts from running in `keel-benchmarks`

Modes:
  --mode agy-pre-tool    Antigravity PreToolUse gate
  --mode agy-post-tool   Antigravity PostToolUse single-file gate
  --mode agy-stop        Antigravity Stop gate on files touched in this conversation
  --mode git-pre-commit  Git pre-commit hook on staged files (covers codex exec & manual commits)
  --mode scan            Manual CLI scan of a repo or explicit file list
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ORG_ROOT = pathlib.Path(__file__).resolve().parents[1]
ORG_SGCONFIG = ORG_ROOT / "ast-grep" / "sgconfig.yml"

AST_GREP_EXTS = frozenset({
    ".c", ".h", ".cc", ".cpp", ".hpp",
    ".py",
    ".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx",
    ".cs", ".java", ".go", ".rs",
    ".yml", ".yaml", ".html", ".css",
})

JS_SYNTAX_EXTS = frozenset({".js", ".mjs", ".cjs"})

FROZEN_TCB_REL_PATHS = frozenset({
    "runtime/native/keel_rt.h",
    "runtime/native/keel_gc_core.h",
    "runtime/native/keel_gc_core.c",
    "runtime/native/keel_cabi_check.h",
    "runtime/native/keel_cabi_check.c",
})

# Mirror keel-lang/.arch-budget.json layer rank for instant single-file LG-001 checks
LAYER_RANK: Dict[str, int] = {
    "support": 0,
    "syntax": 1,
    "pkg": 2,
    "pkg_host": 3,
    "check": 4,
    "ir": 5,
    "eval": 6,
    "wasm": 6,
    "llvm": 6,
    "jvm": 6,
    "clr": 6,
    "build": 7,
    "cli": 8,
    "main": 9,
    "lib": 9,
}

ISO_STDLIB_HEADERS = frozenset({
    "assert.h", "complex.h", "ctype.h", "errno.h", "fenv.h", "float.h",
    "inttypes.h", "iso646.h", "limits.h", "math.h", "setjmp.h", "signal.h",
    "stdalign.h", "stdarg.h", "stdatomic.h", "stdbool.h", "stddef.h", "stdint.h",
    "stdio.h", "stdlib.h", "stdnoreturn.h", "string.h", "tgmath.h", "threads.h",
    "time.h", "uchar.h", "wchar.h", "wctype.h",
})

POSIX_ONLY_HEADERS = frozenset({
    "unistd.h", "pthread.h", "poll.h", "dirent.h", "arpa/inet.h", "dlfcn.h",
    "sys/socket.h", "sys/epoll.h", "sys/event.h", "sys/wait.h", "sys/time.h",
    "sys/resource.h", "sys/mman.h", "sys/uio.h", "sys/ioctl.h", "sys/un.h",
    "netinet/in.h", "netinet/tcp.h", "mach-o/dyld.h",
})

C_FREESTANDING_OR_TEST = frozenset({
    "keel_gc_core.c", "keel_cabi_check.c", "test_abi_v05.c", "test_gc_smoke.c",
})

KEEL_LANG_RELATIVE_SCRIPTS_RE = re.compile(
    r"(?<![A-Za-z0-9_\\/:])(?:\.[/\\])?"
    r"(?:scripts[/\\](?:test_self_hosted|lint_guards|test_extern_ffi|test_phase2_bootstrap|test_lint_guards)\.py"
    r"|bootstrap[/\\]bootstrap\.py"
    r"|tests[/\\]differential[/\\]export_corpus\.py)\b",
    re.IGNORECASE,
)

CWD_SWITCH_RE = re.compile(
    r"\b(?:Set-Location|Push-Location|cd|sl)\b[^\r\n;&|]*keel-lang",
    re.IGNORECASE,
)

INV003_SOFT_LOC = 2250
INV003_HARD_LOC = 2500
MAX_REPORTED_FINDINGS = 10


# ---- Tool & path discovery ----

def _find_tool(names: Sequence[str], fallbacks: Sequence[pathlib.Path] = ()) -> Optional[str]:
    for cand in names:
        found = shutil.which(cand)
        if found:
            return found
    for fb in fallbacks:
        if fb.is_file():
            return str(fb)
    return None


def _find_ast_grep() -> Optional[str]:
    return _find_tool(
        ("ast-grep", "sg"),
        (pathlib.Path.home() / "scoop" / "shims" / "ast-grep.exe",),
    )


def _find_clang() -> Optional[str]:
    return _find_tool(
        ("clang",),
        (pathlib.Path.home() / "scoop" / "apps" / "llvm" / "current" / "bin" / "clang.exe",),
    )


def _find_node() -> Optional[str]:
    return _find_tool(
        ("node",),
        (pathlib.Path.home() / "scoop" / "apps" / "nodejs" / "current" / "node.exe",),
    )


def _find_keel() -> Optional[str]:
    env_bin = os.environ.get("KEEL_BIN")
    if env_bin and pathlib.Path(env_bin).is_file():
        return env_bin
    return _find_tool(
        ("keel", "keel.exe"),
        (
            ORG_ROOT.parent / "keel-lang" / "target" / "bootstrap" / "keel.exe",
            ORG_ROOT.parent / "keel-lang" / "target" / "bootstrap" / "keel",
        ),
    )


def _find_git_root(path: pathlib.Path) -> Optional[pathlib.Path]:
    cur = path if path.is_dir() else path.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _is_keel_repo(repo_root: Optional[pathlib.Path]) -> bool:
    return repo_root is not None and repo_root.name.lower().startswith("keel")


def _rel_posix(repo_root: pathlib.Path, file_path: pathlib.Path) -> str:
    try:
        return file_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return file_path.as_posix()


# ---- Tier 1: Fast single-file shift-left checks ----

def _check_python_syntax(repo_root: pathlib.Path, file_path: pathlib.Path) -> List[str]:
    rel = _rel_posix(repo_root, file_path)
    try:
        src = file_path.read_text(encoding="utf-8")
        ast.parse(src, filename=rel)
    except UnicodeDecodeError as exc:
        return [f"[ERROR] py-utf8 {rel}: invalid UTF-8: {exc}"]
    except SyntaxError as exc:
        ln = exc.lineno or 1
        return [f"[ERROR] py-syntax {rel}:{ln}: {exc.msg}"]
    except OSError:
        return []
    return []


def _check_js_syntax(repo_root: pathlib.Path, file_path: pathlib.Path) -> List[str]:
    node = _find_node()
    if not node:
        return []
    rel = _rel_posix(repo_root, file_path)
    try:
        proc = subprocess.run(
            [node, "--check", str(file_path)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode == 0:
        return []
    lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
    detail = " | ".join(lines[:3]) if lines else f"exit {proc.returncode}"
    return [f"[ERROR] js-syntax {rel}: {detail}"]


def _check_c11_fast(repo_root: pathlib.Path, file_path: pathlib.Path) -> List[str]:
    rel = _rel_posix(repo_root, file_path)
    if not rel.startswith("runtime/native/"):
        return []
    errors: List[str] = []

    # 1. Fast clang -std=c11 -fsyntax-only (~85ms) for .c files
    if file_path.suffix.lower() == ".c":
        clang = _find_clang()
        if clang:
            try:
                proc = subprocess.run(
                    [
                        clang,
                        "-std=c11",
                        "-fsyntax-only",
                        "-I",
                        str(repo_root / "runtime" / "native"),
                        str(file_path),
                    ],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                )
                if proc.returncode != 0:
                    err_lines = [
                        ln.strip()
                        for ln in (proc.stderr or "").splitlines()
                        if ": error:" in ln or ": fatal error:" in ln
                    ]
                    if not err_lines:
                        err_lines = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()][:3]
                    for ln in err_lines[:4]:
                        errors.append(f"[ERROR] c11-syntax {ln}")
            except (OSError, subprocess.TimeoutExpired):
                pass

    # 2. Single-file LG-003: ISO C header before keel_rt_internal.h & unguarded POSIX headers
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return errors
    is_c_checked = file_path.suffix.lower() == ".c" and file_path.name not in C_FREESTANDING_OR_TEST
    seen_internal = False
    pp_conds: List[str] = []
    in_block_comment = False

    for idx, line in enumerate(raw.splitlines(), 1):
        s = line.strip()
        if in_block_comment:
            if "*/" in s:
                in_block_comment = False
            continue
        if s.startswith("/*"):
            if "*/" not in s:
                in_block_comment = True
            continue
        if not s.startswith("#"):
            continue
        if re.match(r"^#\s*(?:if|ifdef|ifndef)\b", s):
            pp_conds.append(s)
            continue
        if re.match(r"^#\s*(?:elif|else)\b", s):
            if pp_conds:
                pp_conds[-1] = s
            continue
        if re.match(r"^#\s*endif\b", s):
            if pp_conds:
                pp_conds.pop()
            continue
        m_inc = re.match(r'^#\s*include\s*([<"])([^>"]+)[>"]', s)
        if not m_inc:
            continue
        delim, hdr = m_inc.group(1), m_inc.group(2)
        if hdr in ("keel_rt_internal.h", "keel_cabi.h"):
            if not pp_conds:
                seen_internal = True
        elif is_c_checked and not seen_internal and delim == "<" and hdr in ISO_STDLIB_HEADERS:
            errors.append(
                f'[ERROR] LG-003 {rel}:{idx}: ISO C header <{hdr}> included before "keel_rt_internal.h" '
                "(breaks MSVC _CRT_SECURE_NO_WARNINGS)"
            )
        if hdr in POSIX_ONLY_HEADERS:
            guarded = any(
                re.search(r"(?:ifndef\s+_WIN32|!\s*defined\s*\(?\s*_WIN32|__linux__|__APPLE__|__unix__|else\b)", c)
                for c in pp_conds
            )
            if not guarded:
                errors.append(
                    f"[ERROR] LG-003 {rel}:{idx}: POSIX-only header <{hdr}> not guarded against _WIN32"
                )
    return errors


def _lex_keel_fast(text: str) -> Tuple[List[Tuple[int, str, str]], List[Tuple[int, str]]]:
    """Minimal iterative Keel lexer returning (imports[(line, layer, mod)], string_literals[(line, text)])."""
    imports: List[Tuple[int, str, str]] = []
    lits: List[Tuple[int, str]] = []
    n = len(text)
    i = 0
    line = 1
    imp_state = 0
    imp_layer = ""
    imp_line = 1

    def emit(tok: str) -> None:
        nonlocal imp_state, imp_layer, imp_line
        if imp_state == 0:
            if tok == "import":
                imp_state = 1
                imp_line = line
        elif imp_state == 1:
            imp_state = 2 if tok == "module" else (1 if tok == "import" else 0)
        elif imp_state == 2:
            if tok and (tok[0].isalpha() or tok[0] == "_"):
                imp_layer = tok
                imp_state = 3
            else:
                imp_state = 1 if tok == "import" else 0
        elif imp_state == 3:
            imp_state = 4 if tok == "." else (1 if tok == "import" else 0)
        elif imp_state == 4:
            if tok and (tok[0].isalpha() or tok[0] == "_"):
                imports.append((imp_line, imp_layer, tok))
            imp_state = 1 if tok == "import" else 0

    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c in " \t\r":
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text[i] == "\n":
                    line += 1
                    i += 1
                elif i + 1 < n and text[i] == "/" and text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif i + 1 < n and text[i] == "*" and text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        if c == '"':
            start_ln = line
            buf: List[str] = []
            i += 1
            while i < n:
                ch = text[i]
                if ch == "\n":
                    line += 1
                    buf.append(ch)
                    i += 1
                    continue
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        line += 1
                    elif nxt == "n":
                        buf.append("\n")
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                buf.append(ch)
                i += 1
            lits.append((start_ln, "".join(buf)))
            emit("<lit>")
            continue
        if c == "'":
            i += 1
            while i < n:
                ch = text[i]
                if ch == "\n":
                    line += 1
                if ch == "\\" and i + 1 < n:
                    if text[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                i += 1
                if ch == "'":
                    break
            emit("<lit>")
            continue
        if c.isalpha() or c == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            emit(text[i:j])
            i = j
            continue
        emit(c)
        i += 1
    return imports, lits


_LLVM_GEP_RE = re.compile(r"(?<![%@A-Za-z0-9_])getelementptr\b(?!\s+inbounds\b)")
_LLVM_PTR_ALIGN8_RE = re.compile(r"\b(?:load|store)\s+(?:atomic\s+|volatile\s+)*ptr\b[^,\n]*,[^\n]*\balign\s+8\b")
_LLVM_LG_SELF_RE = re.compile(r"br\s+i1\s+%lg\.pass\b[^\n]*label\s+%ubb_")
_LLVM_NORETURN_RT_RE = re.compile(r"\bdeclare\s+i32\s+@keel_rt_[^\n]*\bnoreturn\b|\bnoreturn\b[^\n]*@keel_rt_")


def _check_keel_compiler_fast(repo_root: pathlib.Path, file_path: pathlib.Path) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    rel = _rel_posix(repo_root, file_path)
    if not rel.startswith("compiler/") or file_path.suffix.lower() != ".keel" or not file_path.is_file():
        return errors, warnings
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return errors, warnings
    lines = text.splitlines()
    loc = len(lines)

    # 1. INV-003 LOC limit
    if loc > INV003_HARD_LOC:
        errors.append(f"[ERROR] INV-003 {rel}: {loc} > {INV003_HARD_LOC} LOC hard limit (split module before continuing)")
    elif loc > INV003_SOFT_LOC:
        warnings.append(f"[WARN] INV-003 {rel}: {loc}/{INV003_HARD_LOC} LOC ({INV003_HARD_LOC - loc} lines headroom)")

    # 2. Single-file LG-001 layer-rank check + LG-012 LLVM IR safety
    parts = rel.split("/")
    src_layer = parts[1] if len(parts) >= 3 else file_path.stem
    sr = LAYER_RANK.get(src_layer)
    imports, lits = _lex_keel_fast(text)
    if sr is not None:
        for imp_ln, imp_layer, imp_mod in imports:
            dr = LAYER_RANK.get(imp_layer)
            if dr is not None and dr > sr:
                errors.append(
                    f"[ERROR] LG-001 {rel}:{imp_ln}: upper-layer import `{src_layer}` -> `{imp_layer}.{imp_mod}` "
                    "violates .arch-budget.json"
                )

    if rel.startswith("compiler/llvm/"):
        for start_ln, lit in lits:
            for off, sub in enumerate(lit.split("\n")):
                ln = start_ln + off
                if _LLVM_GEP_RE.search(sub):
                    errors.append(f"[ERROR] LG-012 {rel}:{ln}: `getelementptr` missing `inbounds`")
                if _LLVM_PTR_ALIGN8_RE.search(sub):
                    errors.append(f"[ERROR] LG-012 {rel}:{ln}: hardcoded `align 8` on ptr load/store breaks wasm32")
                if _LLVM_LG_SELF_RE.search(sub):
                    errors.append(f"[ERROR] LG-012 {rel}:{ln}: LoopGuard fail edge jumps to `%ubb_` self-loop")
                if _LLVM_NORETURN_RT_RE.search(sub):
                    errors.append(f"[ERROR] LG-012 {rel}:{ln}: `noreturn` forbidden on status-returning @keel_rt_ helper")

    # 3. Single-file LG-014 par.map/par.reduce jobs/workers/lanes guard
    for idx, line in enumerate(lines, 1):
        if line.strip().startswith("//"):
            continue
        if re.search(r"\bpar\.(?:map|reduce)\s*\(", line):
            ctx = "\n".join(lines[max(0, idx - 18):idx + 2])
            if not re.search(r"\b(?:jobs|workers|lanes)\b", ctx):
                errors.append(
                    f"[ERROR] LG-014 {rel}:{idx}: compiler par.map/par.reduce must guard on jobs/workers/lanes (M32)"
                )

    return errors, warnings


# ---- ast-grep execution ----

def _run_ast_grep_config(
    sg_bin: str,
    config_path: pathlib.Path,
    repo_root: pathlib.Path,
    rel_targets: Sequence[str],
) -> List[Dict[str, Any]]:
    if not config_path.is_file() or not rel_targets:
        return []
    cmd = [
        sg_bin,
        "scan",
        "--config",
        str(config_path),
        "--json=compact",
        *rel_targets,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    stdout = (proc.stdout or "").strip()
    if not stdout:
        return []
    try:
        parsed = json.loads(stdout)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _format_sg_finding(item: Dict[str, Any]) -> Tuple[str, str]:
    sev = str(item.get("severity", "error")).lower()
    rule_id = str(item.get("ruleId", "ast-grep"))
    fpath = str(item.get("file", "")).replace("\\", "/")
    rng = item.get("range", {})
    start = rng.get("start", {}) if isinstance(rng, dict) else {}
    line = int(start.get("line", 0)) + 1
    msg = str(item.get("message", "")).strip()
    return sev, f"[{sev.upper()}] {rule_id} {fpath}:{line}: {msg}"


def scan_files_in_repo(
    repo_root: pathlib.Path,
    abs_files: Sequence[pathlib.Path],
    include_warnings: bool = False,
    run_fast_syntax: bool = True,
) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    sg_targets: List[str] = []

    for fpath in abs_files:
        if not fpath.is_file():
            continue
        rel = _rel_posix(repo_root, fpath)
        ext = fpath.suffix.lower()
        if ext == ".keel":
            e, w = _check_keel_compiler_fast(repo_root, fpath)
            errors.extend(e)
            warnings.extend(w)
            continue
        if ext in AST_GREP_EXTS:
            if rel.startswith("ast-grep/"):
                continue
            sg_targets.append(rel)
            if run_fast_syntax:
                if ext == ".py":
                    errors.extend(_check_python_syntax(repo_root, fpath))
                elif ext in JS_SYNTAX_EXTS and not rel.startswith("web/keel_compiler") and not rel.startswith("playground/keel_compiler"):
                    errors.extend(_check_js_syntax(repo_root, fpath))
                elif ext in (".c", ".h"):
                    errors.extend(_check_c11_fast(repo_root, fpath))

    sg_bin = _find_ast_grep()
    if sg_bin and sg_targets:
        configs: List[pathlib.Path] = []
        if ORG_SGCONFIG.is_file():
            configs.append(ORG_SGCONFIG)
        local_cfg = repo_root / "sgconfig.yml"
        if local_cfg.is_file() and local_cfg.resolve() != ORG_SGCONFIG.resolve():
            configs.append(local_cfg)

        seen_keys = set()
        for cfg in configs:
            for item in _run_ast_grep_config(sg_bin, cfg, repo_root, sg_targets):
                sev, text = _format_sg_finding(item)
                if text in seen_keys:
                    continue
                seen_keys.add(text)
                if sev == "error":
                    errors.append(text)
                elif include_warnings:
                    warnings.append(text)

    return errors, warnings


# ---- Tier 2: Project-level checks (Stop & pre-commit only) ----

def _run_lint_guards(repo_root: pathlib.Path) -> List[str]:
    script = repo_root / "scripts" / "lint_guards.py"
    if not script.is_file():
        return []
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--repo", str(repo_root), "--json"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode == 0:
        return []
    stdout = (proc.stdout or "").strip()
    try:
        data = json.loads(stdout)
        return [
            f"[ERROR] {f.get('rule')} {f.get('location')}: {f.get('message')}"
            for f in data.get("findings", [])
            if f.get("severity") == "ERROR"
        ]
    except json.JSONDecodeError:
        err_tail = ((proc.stderr or "") + "\n" + stdout).strip().splitlines()[-5:]
        return [f"[ERROR] lint_guards.py failed: {' | '.join(err_tail)}"]


def _run_tsc_check(repo_root: pathlib.Path) -> List[str]:
    if not (repo_root / "tsconfig.json").is_file():
        return []
    local_tsc = repo_root / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
    if local_tsc.is_file():
        cmd = [str(local_tsc), "--noEmit"]
    else:
        npx = shutil.which("npx")
        if not npx:
            return []
        cmd = [npx, "--no-install", "tsc", "--noEmit"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode == 0:
        return []
    lines = [ln.strip() for ln in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines() if ln.strip()]
    return [f"[ERROR] tsc {ln}" for ln in lines[:6]]


def _run_keel_project_check(repo_root: pathlib.Path) -> List[str]:
    if not (repo_root / "keel.toml").is_file():
        return []
    name = repo_root.name.lower()
    if name.startswith("keel-lang") or name == "keel-benchmarks":
        return []
    keel_bin = _find_keel()
    if not keel_bin:
        return []
    try:
        proc = subprocess.run(
            [keel_bin, "check", "--project", str(repo_root)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode == 0:
        return []
    lines = [ln.strip() for ln in ((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines() if ln.strip()]
    return [f"[ERROR] keel-check {ln}" for ln in lines[:6]]


def _run_tier2_project_checks(repo_root: pathlib.Path, touched_files: Sequence[pathlib.Path]) -> List[str]:
    errors: List[str] = []
    exts = {p.suffix.lower() for p in touched_files}
    if (repo_root / "scripts" / "lint_guards.py").is_file():
        errors.extend(_run_lint_guards(repo_root))
    if ".ts" in exts or ".tsx" in exts:
        errors.extend(_run_tsc_check(repo_root))
    if ".keel" in exts:
        errors.extend(_run_keel_project_check(repo_root))
    return errors


# ---- Touched-file tracking per Antigravity conversation ----

def _touched_state_path(payload: Dict[str, Any]) -> Optional[pathlib.Path]:
    art_dir = payload.get("artifactDirectoryPath")
    conv_id = payload.get("conversationId")
    if not art_dir or not conv_id:
        return None
    scratch = pathlib.Path(str(art_dir)) / "scratch"
    return scratch / f".keel_gate_touched_{conv_id}.json"


def _record_touched_file(payload: Dict[str, Any], file_path: pathlib.Path) -> None:
    state_file = _touched_state_path(payload)
    if state_file is None:
        return
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        existing: List[str] = []
        if state_file.is_file():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                existing = [str(x) for x in data]
        norm = str(file_path.resolve())
        if norm not in existing:
            existing.append(norm)
            state_file.write_text(json.dumps(existing), encoding="utf-8")
    except (OSError, json.JSONDecodeError):
        pass


def _read_touched_files(payload: Dict[str, Any]) -> List[pathlib.Path]:
    state_file = _touched_state_path(payload)
    if state_file is None or not state_file.is_file():
        return []
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [pathlib.Path(str(x)) for x in data if pathlib.Path(str(x)).is_file()]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _extract_edited_path(payload: Dict[str, Any]) -> Optional[pathlib.Path]:
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        return None
    args = tc.get("args")
    if not isinstance(args, dict):
        return None
    raw = args.get("Path") or args.get("TargetFile") or args.get("path")
    if not raw or not isinstance(raw, str):
        return None
    p = pathlib.Path(raw)
    if not p.is_absolute():
        cwd = payload.get("cwd")
        if cwd:
            p = pathlib.Path(str(cwd)) / p
    return p


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def _summarize(errors: Sequence[str], header: str) -> str:
    shown = list(errors[:MAX_REPORTED_FINDINGS])
    extra = len(errors) - len(shown)
    lines = [header, *shown]
    if extra > 0:
        lines.append(f"... (+{extra} more error(s))")
    lines.append("Fix these deterministic gate errors before proceeding.")
    return "\n".join(lines)


# ---- Hook mode handlers ----

def handle_agy_pre_tool() -> int:
    payload = _read_stdin_json()
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        print(json.dumps({"decision": "allow"}))
        return 0
    tool_name = str(tc.get("name", ""))
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

    # Tier 3a: Wrong-CWD guard on run_command
    if tool_name == "run_command":
        cmd_line = str(args.get("CommandLine", ""))
        cwd = str(payload.get("cwd", ""))
        if cwd and pathlib.Path(cwd).name.lower() == "keel-benchmarks":
            if KEEL_LANG_RELATIVE_SCRIPTS_RE.search(cmd_line) and not CWD_SWITCH_RE.search(cmd_line):
                print(json.dumps({
                    "decision": "deny",
                    "reason": (
                        "Wrong CWD: command invokes a keel-lang relative script while cwd is `keel-benchmarks`. "
                        "First `Set-Location D:\\projects\\keel-lang` (or target worktree)."
                    ),
                }))
                return 0
        print(json.dumps({"decision": "allow"}))
        return 0

    # Tier 3b: Frozen TCB/ABI v2 file protection on edit/write tools
    target = _extract_edited_path(payload)
    if target is None:
        print(json.dumps({"decision": "allow"}))
        return 0
    repo_root = _find_git_root(target)
    if not _is_keel_repo(repo_root) or repo_root is None:
        print(json.dumps({"decision": "allow"}))
        return 0
    rel = _rel_posix(repo_root, target)
    if rel in FROZEN_TCB_REL_PATHS and os.environ.get("KEEL_ALLOW_TCB_EDIT") != "1":
        print(json.dumps({
            "decision": "ask",
            "reason": f"Frozen TCB/ABI v2 file `{rel}` in `{repo_root.name}`. Confirm before modifying.",
        }))
        return 0
    print(json.dumps({"decision": "allow"}))
    return 0


def handle_agy_post_tool() -> int:
    payload = _read_stdin_json()
    if payload.get("error"):
        print("{}")
        return 0
    target = _extract_edited_path(payload)
    if target is None or not target.is_file():
        print("{}")
        return 0
    repo_root = _find_git_root(target)
    if not _is_keel_repo(repo_root) or repo_root is None:
        print("{}")
        return 0

    _record_touched_file(payload, target)
    errors, _ = scan_files_in_repo(repo_root, [target], include_warnings=False, run_fast_syntax=True)
    if not errors:
        print("{}")
        return 0

    rel = _rel_posix(repo_root, target)
    msg = _summarize(
        errors,
        f"File `{rel}` was saved, BUT keel-gate failed with {len(errors)} error(s):",
    )
    print(json.dumps({"overwriteResult": msg}))
    return 0


def handle_agy_stop() -> int:
    payload = _read_stdin_json()
    if payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("continuationActive"):
        print(json.dumps({"decision": "allow"}))
        return 0

    touched = _read_touched_files(payload)
    if not touched:
        print(json.dumps({"decision": "allow"}))
        return 0

    by_repo: Dict[pathlib.Path, List[pathlib.Path]] = {}
    for fpath in touched:
        root = _find_git_root(fpath)
        if _is_keel_repo(root) and root is not None:
            by_repo.setdefault(root, []).append(fpath)

    all_errors: List[str] = []
    for repo_root, files in sorted(by_repo.items()):
        errs, _ = scan_files_in_repo(repo_root, files, include_warnings=False, run_fast_syntax=True)
        all_errors.extend(errs)
        all_errors.extend(_run_tier2_project_checks(repo_root, files))

    if not all_errors:
        print(json.dumps({"decision": "allow"}))
        return 0

    reason = _summarize(
        all_errors,
        f"keel-gate Stop check failed ({len(all_errors)} error(s) in files touched during this conversation):",
    )
    print(json.dumps({"decision": "continue", "reason": reason}))
    return 0


def handle_git_pre_commit() -> int:
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 0

    repo_root = pathlib.Path(top).resolve()
    if not _is_keel_repo(repo_root):
        return 0

    try:
        staged_out = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
            cwd=str(repo_root),
            capture_output=True,
            timeout=10,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0

    rel_paths = [p.decode("utf-8", errors="surrogateescape") for p in staged_out.split(b"\0") if p]
    if not rel_paths:
        return 0

    abs_files = [repo_root / r for r in rel_paths]
    errors, warnings = scan_files_in_repo(repo_root, abs_files, include_warnings=True, run_fast_syntax=True)
    errors.extend(_run_tier2_project_checks(repo_root, abs_files))

    for w in warnings[:MAX_REPORTED_FINDINGS]:
        print(w)
    if errors:
        print(_summarize(errors, f"keel-gate pre-commit blocked ({len(errors)} error(s)):"), file=sys.stderr)
        return 1
    return 0


def handle_scan(paths: Sequence[str], include_warnings: bool, fast_syntax: bool) -> int:
    targets = [pathlib.Path(p).resolve() for p in (paths or ["."])]
    total_errors = 0
    for target in targets:
        if target.is_dir():
            repo_root = _find_git_root(target) or target
            try:
                out = subprocess.run(
                    ["git", "ls-files", "-z"],
                    cwd=str(repo_root),
                    capture_output=True,
                    timeout=15,
                    check=True,
                ).stdout
                files = [repo_root / p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p]
            except (OSError, subprocess.SubprocessError):
                files = [p for p in target.rglob("*") if p.is_file()]
            errors, warnings = scan_files_in_repo(
                repo_root, files, include_warnings=include_warnings, run_fast_syntax=fast_syntax
            )
            print(f"=== {repo_root.name} ({len(errors)} errors, {len(warnings)} warnings) ===")
            for e in errors:
                print(e)
            if include_warnings:
                for w in warnings:
                    print(w)
            total_errors += len(errors)
        elif target.is_file():
            repo_root = _find_git_root(target) or target.parent
            errors, warnings = scan_files_in_repo(
                repo_root, [target], include_warnings=include_warnings, run_fast_syntax=fast_syntax
            )
            for e in errors:
                print(e)
            if include_warnings:
                for w in warnings:
                    print(w)
            total_errors += len(errors)
    return 1 if total_errors > 0 else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Keel ecosystem shift-left ast-grep & invariant gate")
    ap.add_argument(
        "--mode",
        required=True,
        choices=("agy-pre-tool", "agy-post-tool", "agy-stop", "git-pre-commit", "scan"),
    )
    ap.add_argument("--warnings", action="store_true", help="Show warnings in scan mode")
    ap.add_argument("--no-syntax", action="store_true", help="Skip clang/node/python syntax checks in scan mode")
    ap.add_argument("paths", nargs="*", help="Repos or files for scan mode")
    args = ap.parse_args(argv)

    if args.mode == "agy-pre-tool":
        return handle_agy_pre_tool()
    if args.mode == "agy-post-tool":
        return handle_agy_post_tool()
    if args.mode == "agy-stop":
        return handle_agy_stop()
    if args.mode == "git-pre-commit":
        return handle_git_pre_commit()
    return handle_scan(args.paths, include_warnings=args.warnings, fast_syntax=not args.no_syntax)


if __name__ == "__main__":
    raise SystemExit(main())
