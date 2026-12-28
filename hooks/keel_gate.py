#!/usr/bin/env python3
"""Unified Keel ecosystem shift-left gate for Antigravity hooks & Git pre-commit.

Tier 1 (PostToolUse / single-file, <300ms):
  - ast-grep (shared org rules + repo-local sgconfig.yml, fail-closed on config/exec errors)
  - C11 `clang -std=c11 -fsyntax-only` + branch-aware single-file LG-003 MSVC include/POSIX guards
  - Python `ast.parse()` syntax check (UTF-8-BOM safe)
  - JS/MJS `node --check` syntax check
  - Compiler `.keel`: INV-003 LOC, single-file LG-001 layer-rank DAG, LG-012 LLVM IR safety,
    LG-014 par guard (on comment/literal-stripped code with full raw/byte/interpolation lexer)

Tier 2 (Stop / git-pre-commit / project-level, 1-6s):
  - `keel-lang*` (or worktree with scripts/lint_guards.py): full `scripts/lint_guards.py`
  - `keel-vscode`: `tsc --noEmit` (when `.ts`/`.tsx` touched/staged/deleted)
  - Pure Keel repos (`keel.toml` at root): `keel check --project <repo>` (when `.keel` touched/staged/deleted)

Tier 3 (PreToolUse, 0ms):
  - Frozen TCB/ABI v2 edit guard (`decision: "ask"`)
  - Wrong-CWD `run_command` guard preventing `keel-lang` relative script execution from `keel-benchmarks`

Modes:
  --mode agy-pre-tool    Antigravity PreToolUse gate
  --mode agy-post-tool   Antigravity PostToolUse single-file gate
  --mode agy-stop        Antigravity Stop gate on files touched in this conversation
  --mode git-pre-commit  Git pre-commit hook on staged files (index-accurate; covers codex exec & manual commits)
  --mode scan            Manual CLI scan of a repo, subdirectory, or explicit file list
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
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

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

# Only match keel-lang relative scripts in actual command/python invocation positions
KEEL_LANG_SCRIPT_INVOKE_RE = re.compile(
    r"(?:^|[;&|]\s*|&&\s*|\bpython(?:3)?(?:\.exe)?\s+|\bpy(?:\.exe)?\s+(?:-\d(?:\.\d+)?\s+)?)"
    r"[\"']?(?:\.[/\\])?"
    r"(?:scripts[/\\](?:test_self_hosted|lint_guards|test_extern_ffi|test_phase2_bootstrap|test_lint_guards)\.py"
    r"|bootstrap[/\\]bootstrap\.py"
    r"|tests[/\\]differential[/\\]export_corpus\.py)\b",
    re.IGNORECASE,
)

CWD_SWITCH_AWAY_RE = re.compile(
    r"\b(?:Set-Location|Push-Location|cd|sl)\s+[\"']?(?!keel-benchmarks\b)[^\r\n;&|]+",
    re.IGNORECASE,
)

DASH_C_RE = re.compile(r"(?:^|\s)-C\s+\S+")

INV003_SOFT_LOC = 2250
INV003_HARD_LOC = 2500
MAX_KEEL_LEX_DEPTH = 128
MAX_REPORTED_FINDINGS = 10


# ---- Tool & repository discovery ----

def _find_tool(names: Sequence[str], fallbacks: Sequence[pathlib.Path] = ()) -> Optional[str]:
    for cand in names:
        found = shutil.which(cand)
        if found:
            return found
    for fb in fallbacks:
        if fb.is_file():
            return str(fb)
    return None


def _is_ast_grep_binary(path_str: str) -> bool:
    try:
        proc = subprocess.run(
            [path_str, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        return proc.returncode == 0 and "ast-grep" in (proc.stdout or "").lower()
    except (OSError, subprocess.TimeoutExpired):
        return False


def _find_ast_grep() -> Optional[str]:
    direct = _find_tool(
        ("ast-grep",),
        (pathlib.Path.home() / "scoop" / "shims" / "ast-grep.exe",),
    )
    if direct:
        return direct
    sg = shutil.which("sg")
    if sg and _is_ast_grep_binary(sg):
        return sg
    return None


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


def _find_keel() -> Tuple[Optional[str], bool]:
    """Return (keel_bin_path, is_dev_bootstrap_fallback)."""
    env_bin = os.environ.get("KEEL_BIN")
    if env_bin and pathlib.Path(env_bin).is_file():
        return env_bin, False
    on_path = _find_tool(("keel", "keel.exe"))
    if on_path:
        return on_path, False
    for fb in (
        ORG_ROOT.parent / "keel-lang" / "target" / "bootstrap" / "keel.exe",
        ORG_ROOT.parent / "keel-lang" / "target" / "bootstrap" / "keel",
    ):
        if fb.is_file():
            return str(fb), True
    return None, False


def _find_git_root(path: pathlib.Path) -> Optional[pathlib.Path]:
    cur = path if path.is_dir() else path.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _resolve_common_git_dir(repo_root: pathlib.Path) -> Optional[pathlib.Path]:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if first.lower().startswith("gitdir:"):
                gd = pathlib.Path(first.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (repo_root / gd).resolve()
                commondir = gd / "commondir"
                if commondir.is_file():
                    rel_common = commondir.read_text(encoding="utf-8", errors="replace").strip()
                    return (gd / rel_common).resolve()
                return gd
        except OSError:
            return None
    return None


def _is_keel_repo(repo_root: Optional[pathlib.Path]) -> bool:
    if repo_root is None:
        return False
    resolved = repo_root.resolve()
    if resolved == ORG_ROOT.resolve():
        return True
    # Explicitly exclude legacy pre-org repo `D:\projects\keel`
    if resolved.name.lower() == "keel":
        return False
    common_git = _resolve_common_git_dir(resolved)
    if common_git is not None:
        # Check origin remote URL for keellang org (handles worktrees named feature-123 or .github clones)
        cfg = common_git / "config"
        if cfg.is_file():
            try:
                cfg_txt = cfg.read_text(encoding="utf-8", errors="replace")
                if re.search(r"github\.com[:/]keellang/", cfg_txt, re.IGNORECASE):
                    return True
            except OSError:
                pass
        # Fallback: common repo parent dir name (e.g. keel-lang/.git for worktree D:\projects\keel-wt\feat-skeg)
        common_parent = common_git.parent.name.lower()
        if common_parent != "keel" and common_parent.startswith("keel"):
            return True
    return resolved.name.lower().startswith("keel")


def _rel_posix(repo_root: pathlib.Path, file_path: pathlib.Path) -> str:
    try:
        return file_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return file_path.as_posix()


# ---- Tier 1: Fast single-file shift-left checks ----

def _check_python_syntax(repo_root: pathlib.Path, file_path: pathlib.Path, rel_override: Optional[str] = None) -> List[str]:
    rel = rel_override or _rel_posix(repo_root, file_path)
    try:
        src = file_path.read_text(encoding="utf-8-sig")
        ast.parse(src, filename=rel)
    except UnicodeDecodeError as exc:
        return [f"[ERROR] py-utf8 {rel}: invalid UTF-8: {exc}"]
    except SyntaxError as exc:
        ln = exc.lineno or 1
        return [f"[ERROR] py-syntax {rel}:{ln}: {exc.msg}"]
    except OSError:
        return []
    return []


def _check_js_syntax(repo_root: pathlib.Path, file_path: pathlib.Path, rel_override: Optional[str] = None) -> List[str]:
    node = _find_node()
    if not node:
        return []
    rel = rel_override or _rel_posix(repo_root, file_path)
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
    except subprocess.TimeoutExpired:
        return [f"[ERROR] js-syntax {rel}: node --check timed out"]
    except OSError:
        return []
    if proc.returncode == 0:
        return []
    lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
    detail = " | ".join(lines[:3]) if lines else f"exit {proc.returncode}"
    return [f"[ERROR] js-syntax {rel}: {detail}"]


def _pp_cond_matches_win32_only(cond: str) -> bool:
    """True when a preprocessor condition is specifically positive on _WIN32 (e.g. `#ifdef _WIN32`, `#if defined(_WIN32)`)."""
    c = cond.strip()
    if re.match(r"^#\s*ifdef\s+_WIN32\b", c):
        return True
    m = re.match(r"^#\s*(?:if|elif)\s+(.*)$", c)
    if not m:
        return False
    expr = m.group(1)
    # Positive defined(_WIN32) not negated and not OR'd with non-Windows
    if re.search(r"!\s*defined\s*\(?\s*_WIN32\b", expr):
        return False
    if "||" in expr:
        return False
    return bool(re.search(r"\bdefined\s*\(?\s*_WIN32\b", expr))


def _pp_cond_excludes_win32(cond: str) -> bool:
    """True when a preprocessor condition itself cannot hold under _WIN32."""
    c = cond.strip()
    if re.match(r"^#\s*ifndef\s+_WIN32\b", c):
        return True
    m = re.match(r"^#\s*(?:if|elif)\s+(.*)$", c)
    if not m:
        return False
    expr = m.group(1)
    if re.search(r"!\s*defined\s*\(?\s*_WIN32\b", expr):
        if "||" not in expr:
            return True
    if "||" not in expr and re.search(r"\bdefined\s*\(?\s*(?:__linux__|__APPLE__|__unix__|__FreeBSD__)\b", expr):
        if not re.search(r"!\s*defined\s*\(?\s*(?:__linux__|__APPLE__|__unix__|__FreeBSD__)\b", expr):
            return True
    return False


def _pp_stack_excludes_win32(pp_stack: Sequence[Tuple[List[str], Optional[str]]]) -> bool:
    """True iff the active branch in pp_stack cannot be compiled when _WIN32 is defined."""
    for prior_conds, active_cond in pp_stack:
        if any(_pp_cond_matches_win32_only(pc) for pc in prior_conds):
            return True
        if active_cond is not None and _pp_cond_excludes_win32(active_cond):
            return True
    return False


def _check_c11_fast(
    repo_root: pathlib.Path,
    file_path: pathlib.Path,
    rel_override: Optional[str] = None,
    include_dir: Optional[pathlib.Path] = None,
) -> List[str]:
    rel = rel_override or _rel_posix(repo_root, file_path)
    if not rel.startswith("runtime/native/"):
        return []
    errors: List[str] = []

    if file_path.suffix.lower() == ".c":
        clang = _find_clang()
        if clang:
            inc = include_dir or (repo_root / "runtime" / "native")
            try:
                proc = subprocess.run(
                    [clang, "-std=c11", "-fsyntax-only", "-I", str(inc), str(file_path)],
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
            except subprocess.TimeoutExpired:
                errors.append(f"[ERROR] c11-syntax {rel}: clang -fsyntax-only timed out")
            except OSError:
                pass

    # Branch-aware single-file LG-003
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return errors
    is_c_checked = file_path.suffix.lower() == ".c" and file_path.name not in C_FREESTANDING_OR_TEST
    seen_internal = False
    # Each frame: (prior_branch_directives, active_directive_or_None_for_else)
    pp_stack: List[Tuple[List[str], Optional[str]]] = []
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
            pp_stack.append(([], s))
            continue
        if re.match(r"^#\s*elif\b", s):
            if pp_stack:
                priors, cur = pp_stack[-1]
                if cur is not None:
                    priors.append(cur)
                pp_stack[-1] = (priors, s)
            continue
        if re.match(r"^#\s*else\b", s):
            if pp_stack:
                priors, cur = pp_stack[-1]
                if cur is not None:
                    priors.append(cur)
                pp_stack[-1] = (priors, None)
            continue
        if re.match(r"^#\s*endif\b", s):
            if pp_stack:
                pp_stack.pop()
            continue
        m_inc = re.match(r'^#\s*include\s*([<"])([^>"]+)[>"]', s)
        if not m_inc:
            continue
        delim, hdr = m_inc.group(1), m_inc.group(2)
        if hdr in ("keel_rt_internal.h", "keel_cabi.h"):
            if not pp_stack:
                seen_internal = True
        elif is_c_checked and not seen_internal and delim == "<" and hdr in ISO_STDLIB_HEADERS:
            errors.append(
                f'[ERROR] LG-003 {rel}:{idx}: ISO C header <{hdr}> included before "keel_rt_internal.h" '
                "(breaks MSVC _CRT_SECURE_NO_WARNINGS)"
            )
        if hdr in POSIX_ONLY_HEADERS and not _pp_stack_excludes_win32(pp_stack):
            errors.append(
                f"[ERROR] LG-003 {rel}:{idx}: POSIX-only header <{hdr}> not guarded against _WIN32"
            )
    return errors


def _lex_keel_full(text: str) -> Tuple[List[Tuple[int, str, str]], List[Tuple[int, str]], List[str]]:
    """Iterative Keel lexer handling raw strings, byte strings, nested comments, and ${...} interpolation.

    Returns (imports[(line, layer, mod)], string_literals[(line, text)], code_only_lines).
    """
    imports: List[Tuple[int, str, str]] = []
    lits: List[Tuple[int, str]] = []
    code_chars: List[str] = []
    n = len(text)
    i = 0
    line = 1
    ctx: List[tuple] = []  # ("interp", brace_depth) | ("str", quote, start_line, buf)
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
        if ctx and ctx[-1][0] == "str":
            _, quote, start_ln, buf = ctx[-1]
            c = text[i]
            if c == "\n":
                line += 1
                buf.append(c)
                code_chars.append("\n")
                i += 1
                continue
            if c == "\\":
                if i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "\n":
                        line += 1
                        code_chars.append("\n")
                    elif nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt == "r":
                        buf.append("\r")
                    else:
                        buf.append(nxt)
                    i += 2
                else:
                    i += 1
                continue
            if quote == '"' and c == "$" and i + 1 < n and text[i + 1] == "{":
                if len(ctx) >= MAX_KEEL_LEX_DEPTH:
                    break
                lits.append((start_ln, "".join(buf)))
                buf.clear()
                ctx.append(("interp", 1))
                imp_state = 0
                code_chars.append(" ")
                i += 2
                continue
            if c == quote:
                lits.append((start_ln, "".join(buf)))
                ctx.pop()
                emit("<lit>")
                code_chars.append(" ")
                i += 1
                continue
            buf.append(c)
            i += 1
            continue

        c = text[i]
        if c == "\n":
            line += 1
            code_chars.append("\n")
            i += 1
            continue
        if c in " \t\r":
            code_chars.append(c)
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
                    code_chars.append("\n")
                    i += 1
                elif i + 1 < n and text[i] == "/" and text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif i + 1 < n and text[i] == "*" and text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            code_chars.append(" ")
            continue
        if c == "b" and i + 1 < n and text[i + 1] == '"':
            i += 2
            while i < n:
                ch = text[i]
                if ch == "\n":
                    line += 1
                    code_chars.append("\n")
                if ch == "\\" and i + 1 < n:
                    if text[i + 1] == "\n":
                        line += 1
                        code_chars.append("\n")
                    i += 2
                    continue
                i += 1
                if ch == '"':
                    break
            emit("<lit>")
            code_chars.append(" ")
            continue
        if c == "r":
            j = i + 1
            while j < n and text[j] == "#":
                j += 1
            if j < n and text[j] == '"':
                hashes = j - i - 1
                start_ln = line
                buf = []
                i = j + 1
                while i < n:
                    ch = text[i]
                    if ch == "\n":
                        line += 1
                        code_chars.append("\n")
                    if ch == '"':
                        k = i + 1
                        while k < n and text[k] == "#":
                            k += 1
                        if k - i - 1 >= hashes:
                            i += 1 + hashes
                            break
                    buf.append(ch)
                    i += 1
                lits.append((start_ln, "".join(buf)))
                emit("<lit>")
                code_chars.append(" ")
                continue
        if c == '"':
            ctx.append(("str", '"', line, []))
            i += 1
            continue
        if c == "'":
            i += 1
            while i < n:
                ch = text[i]
                if ch == "\n":
                    line += 1
                    code_chars.append("\n")
                if ch == "\\" and i + 1 < n:
                    if text[i + 1] == "\n":
                        line += 1
                        code_chars.append("\n")
                    i += 2
                    continue
                i += 1
                if ch == "'":
                    break
            emit("<lit>")
            code_chars.append(" ")
            continue
        if ctx and ctx[-1][0] == "interp":
            if c == "{":
                ctx[-1] = ("interp", ctx[-1][1] + 1)
                emit("{")
                code_chars.append("{")
                i += 1
                continue
            if c == "}":
                bdepth = ctx[-1][1] - 1
                if bdepth == 0:
                    ctx.pop()
                    if ctx and ctx[-1][0] == "str":
                        _, q, _, old_buf = ctx[-1]
                        ctx[-1] = ("str", q, line, old_buf)
                    imp_state = 0
                else:
                    ctx[-1] = ("interp", bdepth)
                    emit("}")
                    code_chars.append("}")
                i += 1
                continue
        if c.isalpha() or c == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            tok = text[i:j]
            emit(tok)
            code_chars.append(tok)
            i = j
            continue
        emit(c)
        code_chars.append(c)
        i += 1
    return imports, lits, "".join(code_chars).splitlines()


_LLVM_GEP_RE = re.compile(r"(?<![%@A-Za-z0-9_])getelementptr\b(?!\s+inbounds\b)")
_LLVM_PTR_ALIGN8_RE = re.compile(r"\b(?:load|store)\s+(?:atomic\s+|volatile\s+)*ptr\b[^,\n]*,[^\n]*\balign\s+8\b")
_LLVM_LG_SELF_RE = re.compile(r"br\s+i1\s+%lg\.pass\b[^\n]*label\s+%ubb_")
_LLVM_NORETURN_RT_RE = re.compile(r"\bdeclare\s+i32\s+@keel_rt_[^\n]*\bnoreturn\b|\bnoreturn\b[^\n]*@keel_rt_")


def _check_keel_compiler_fast(
    repo_root: pathlib.Path,
    file_path: pathlib.Path,
    rel_override: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    rel = rel_override or _rel_posix(repo_root, file_path)
    if not rel.startswith("compiler/") or file_path.suffix.lower() != ".keel" or not file_path.is_file():
        return errors, warnings
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return errors, warnings
    loc = len(text.splitlines())

    if loc > INV003_HARD_LOC:
        errors.append(f"[ERROR] INV-003 {rel}: {loc} > {INV003_HARD_LOC} LOC hard limit (split module before continuing)")
    elif loc > INV003_SOFT_LOC:
        warnings.append(f"[WARN] INV-003 {rel}: {loc}/{INV003_HARD_LOC} LOC ({INV003_HARD_LOC - loc} lines headroom)")

    parts = rel.split("/")
    src_layer = parts[1] if len(parts) >= 3 else file_path.stem
    sr = LAYER_RANK.get(src_layer)
    imports, lits, code_lines = _lex_keel_full(text)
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

    # Single-file LG-014 on comment- and literal-stripped code
    for idx, line in enumerate(code_lines, 1):
        if re.search(r"\bpar\.(?:map|reduce)\s*\(", line):
            ctx = "\n".join(code_lines[max(0, idx - 18):idx + 2])
            if not re.search(r"\b(?:jobs|workers|lanes)\b", ctx):
                errors.append(
                    f"[ERROR] LG-014 {rel}:{idx}: compiler par.map/par.reduce must guard on jobs/workers/lanes (M32)"
                )

    return errors, warnings


# ---- ast-grep execution (fail-closed) ----

def _run_ast_grep_config(
    sg_bin: str,
    config_path: pathlib.Path,
    scan_cwd: pathlib.Path,
    rel_targets: Sequence[str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    if not config_path.is_file() or not rel_targets:
        return [], []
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
            cwd=str(scan_cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return [], [f"[ERROR] ast-grep-timeout {config_path.name}: ast-grep scan timed out"]
    except OSError as exc:
        return [], [f"[ERROR] ast-grep-exec {config_path.name}: failed to execute ast-grep: {exc}"]

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if not stdout:
        if proc.returncode != 0:
            tail = " | ".join(ln.strip() for ln in stderr.splitlines()[:3] if ln.strip())
            return [], [f"[ERROR] ast-grep-config {config_path.name}: exit {proc.returncode}: {tail or 'no output'}"]
        return [], []
    try:
        parsed = json.loads(stdout)
        if not isinstance(parsed, list):
            return [], [f"[ERROR] ast-grep-json {config_path.name}: expected JSON list output"]
        return parsed, []
    except json.JSONDecodeError as exc:
        tail = " | ".join(ln.strip() for ln in stderr.splitlines()[:2] if ln.strip())
        return [], [f"[ERROR] ast-grep-json {config_path.name}: invalid JSON ({exc}) {tail}".strip()]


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
    scan_cwd_override: Optional[pathlib.Path] = None,
    rel_map: Optional[Dict[pathlib.Path, str]] = None,
) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    sg_targets: List[str] = []
    scan_cwd = scan_cwd_override or repo_root

    for fpath in abs_files:
        if not fpath.is_file():
            continue
        rel = rel_map[fpath] if (rel_map and fpath in rel_map) else _rel_posix(scan_cwd, fpath)
        ext = fpath.suffix.lower()
        if ext == ".keel":
            e, w = _check_keel_compiler_fast(repo_root, fpath, rel_override=rel)
            errors.extend(e)
            warnings.extend(w)
            continue
        if ext in AST_GREP_EXTS:
            if rel.startswith("ast-grep/"):
                continue
            sg_targets.append(rel)
            if run_fast_syntax:
                if ext == ".py":
                    errors.extend(_check_python_syntax(repo_root, fpath, rel_override=rel))
                elif ext in JS_SYNTAX_EXTS and not rel.startswith("web/keel_compiler") and not rel.startswith("playground/keel_compiler"):
                    errors.extend(_check_js_syntax(repo_root, fpath, rel_override=rel))
                elif ext in (".c", ".h"):
                    inc_dir = (scan_cwd / "runtime" / "native") if (scan_cwd / "runtime" / "native").is_dir() else (repo_root / "runtime" / "native")
                    errors.extend(_check_c11_fast(repo_root, fpath, rel_override=rel, include_dir=inc_dir))

    sg_bin = _find_ast_grep()
    if sg_targets and not sg_bin:
        errors.append("[ERROR] ast-grep-missing: ast-grep binary not found on PATH")
    elif sg_bin and sg_targets:
        configs: List[pathlib.Path] = []
        if ORG_SGCONFIG.is_file():
            configs.append(ORG_SGCONFIG)
        local_cfg = repo_root / "sgconfig.yml"
        if local_cfg.is_file() and local_cfg.resolve() != ORG_SGCONFIG.resolve():
            configs.append(local_cfg)

        seen_keys: Set[str] = set()
        for cfg in configs:
            items, cfg_errs = _run_ast_grep_config(sg_bin, cfg, scan_cwd, sg_targets)
            errors.extend(cfg_errs)
            for item in items:
                sev, text = _format_sg_finding(item)
                if text in seen_keys:
                    continue
                seen_keys.add(text)
                if sev == "error":
                    errors.append(text)
                elif include_warnings:
                    warnings.append(text)

    return errors, warnings


# ---- Tier 2: Project-level checks (Stop & pre-commit only, fail-closed on timeout) ----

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
    except subprocess.TimeoutExpired:
        return ["[ERROR] lint_guards.py timed out after 30s"]
    except OSError as exc:
        return [f"[ERROR] lint_guards.py execution failed: {exc}"]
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
    except subprocess.TimeoutExpired:
        return [f"[ERROR] tsc --noEmit timed out after 30s in {repo_root.name}"]
    except OSError as exc:
        return [f"[ERROR] tsc --noEmit execution failed: {exc}"]
    if proc.returncode == 0:
        return []
    lines = [ln.strip() for ln in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines() if ln.strip()]
    return [f"[ERROR] tsc {ln}" for ln in lines[:6]]


def _run_keel_project_check(repo_root: pathlib.Path) -> List[str]:
    if not (repo_root / "keel.toml").is_file():
        return []
    # Skip core compiler repos (covered by lint_guards.py) and benchmarks
    if (repo_root / "scripts" / "lint_guards.py").is_file() or repo_root.name.lower() == "keel-benchmarks":
        return []
    keel_bin, is_dev_fallback = _find_keel()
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
    except subprocess.TimeoutExpired:
        return [f"[ERROR] keel check timed out after 30s in {repo_root.name}"]
    except OSError as exc:
        return [f"[ERROR] keel check execution failed: {exc}"]
    if proc.returncode == 0:
        return []
    combined = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    # Ignore E_LOCK_STALE caused purely by dev bootstrap std version skew against keel.lock
    if is_dev_fallback and "E_LOCK_STALE" in combined and "std" in combined:
        return []
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    return [f"[ERROR] keel-check {ln}" for ln in lines[:6]]


def _run_tier2_project_checks(repo_root: pathlib.Path, touched_rel_paths: Sequence[str]) -> List[str]:
    errors: List[str] = []
    exts = {pathlib.Path(r).suffix.lower() for r in touched_rel_paths}
    if (repo_root / "scripts" / "lint_guards.py").is_file():
        errors.extend(_run_lint_guards(repo_root))
    if ".ts" in exts or ".tsx" in exts:
        errors.extend(_run_tsc_check(repo_root))
    if ".keel" in exts:
        errors.extend(_run_keel_project_check(repo_root))
    return errors


# ---- Concurrency-safe touched-file tracking (append-only JSONL) ----

def _touched_state_path(payload: Dict[str, Any]) -> Optional[pathlib.Path]:
    art_dir = payload.get("artifactDirectoryPath")
    conv_id = payload.get("conversationId")
    if not art_dir or not conv_id:
        return None
    scratch = pathlib.Path(str(art_dir)) / "scratch"
    return scratch / f".keel_gate_touched_{conv_id}.jsonl"


def _record_touched_file(payload: Dict[str, Any], file_path: pathlib.Path) -> None:
    state_file = _touched_state_path(payload)
    if state_file is None:
        return
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps(str(file_path.resolve())) + "\n"
        with open(state_file, "a", encoding="utf-8") as fh:
            fh.write(entry)
    except OSError:
        pass


def _read_touched_files(payload: Dict[str, Any]) -> List[pathlib.Path]:
    state_file = _touched_state_path(payload)
    if state_file is None or not state_file.is_file():
        return []
    seen: Set[str] = set()
    out: List[pathlib.Path] = []
    try:
        for line in state_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                raw = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(raw, str) and raw not in seen:
                seen.add(raw)
                p = pathlib.Path(raw)
                if p.is_file():
                    out.append(p)
    except OSError:
        return []
    return out


def _clear_touched_files(payload: Dict[str, Any]) -> None:
    state_file = _touched_state_path(payload)
    if state_file is not None:
        try:
            state_file.unlink(missing_ok=True)
        except OSError:
            pass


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
        effective_cwd = str(args.get("Cwd") or args.get("cwd") or payload.get("cwd") or "")
        if effective_cwd and pathlib.Path(effective_cwd).name.lower() == "keel-benchmarks":
            if (
                KEEL_LANG_SCRIPT_INVOKE_RE.search(cmd_line)
                and not CWD_SWITCH_AWAY_RE.search(cmd_line)
                and not DASH_C_RE.search(cmd_line)
            ):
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
        rels = [_rel_posix(repo_root, f) for f in files]
        all_errors.extend(_run_tier2_project_checks(repo_root, rels))

    if not all_errors:
        _clear_touched_files(payload)
        print(json.dumps({"decision": "allow"}))
        return 0

    reason = _summarize(
        all_errors,
        f"keel-gate Stop check failed ({len(all_errors)} error(s) in files touched during this conversation):",
    )
    print(json.dumps({"decision": "continue", "reason": reason}))
    return 0


def _git_z_paths(repo_root: pathlib.Path, args: Sequence[str]) -> List[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        timeout=10,
        check=True,
    )
    return [p.decode("utf-8", errors="surrogateescape") for p in proc.stdout.split(b"\0") if p]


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
        # Include D (deletions) so Tier 2 checks run even when only deleting an imported .ts/.keel file
        all_staged = _git_z_paths(repo_root, ["diff", "--cached", "--name-only", "--diff-filter=ACMRD", "-z"])
        present_staged = _git_z_paths(repo_root, ["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"])
        unstaged_dirty = set(_git_z_paths(repo_root, ["diff", "--name-only", "-z"]))
    except (OSError, subprocess.SubprocessError):
        return 0

    if not all_staged:
        return 0

    partially_staged = [r for r in present_staged if r in unstaged_dirty]
    clean_staged = [r for r in present_staged if r not in unstaged_dirty]

    errors: List[str] = []
    warnings: List[str] = []

    if clean_staged:
        abs_files = [repo_root / r for r in clean_staged]
        e1, w1 = scan_files_in_repo(repo_root, abs_files, include_warnings=True, run_fast_syntax=True)
        errors.extend(e1)
        warnings.extend(w1)

    # For partially-staged files, materialize exact index blobs so unstaged fixes cannot mask bad staged code
    if partially_staged:
        with tempfile.TemporaryDirectory(prefix="keel-idx-") as td:
            snap_root = pathlib.Path(td)
            # Copy native headers into snapshot if any C/H file is partially staged
            if any(r.startswith("runtime/native/") for r in partially_staged):
                rt_src = repo_root / "runtime" / "native"
                rt_dst = snap_root / "runtime" / "native"
                if rt_src.is_dir():
                    rt_dst.mkdir(parents=True, exist_ok=True)
                    for hdr in rt_src.glob("*.h"):
                        shutil.copy2(hdr, rt_dst / hdr.name)
            snap_files: List[pathlib.Path] = []
            rel_map: Dict[pathlib.Path, str] = {}
            for rel in partially_staged:
                try:
                    blob = subprocess.run(
                        ["git", "show", f":{rel}"],
                        cwd=str(repo_root),
                        capture_output=True,
                        timeout=10,
                        check=True,
                    ).stdout
                except (OSError, subprocess.SubprocessError):
                    continue
                dst = snap_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(blob)
                snap_files.append(dst)
                rel_map[dst] = rel
            if snap_files:
                e2, w2 = scan_files_in_repo(
                    repo_root,
                    snap_files,
                    include_warnings=True,
                    run_fast_syntax=True,
                    scan_cwd_override=snap_root,
                    rel_map=rel_map,
                )
                errors.extend(e2)
                warnings.extend(w2)

    errors.extend(_run_tier2_project_checks(repo_root, all_staged))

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
                ls_args = ["git", "ls-files", "-z"]
                if target != repo_root.resolve():
                    ls_args.extend(["--", str(target)])
                out = subprocess.run(
                    ls_args,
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
            label = repo_root.name if target == repo_root.resolve() else f"{repo_root.name}/{_rel_posix(repo_root, target)}"
            print(f"=== {label} ({len(errors)} errors, {len(warnings)} warnings) ===")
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
