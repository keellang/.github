#!/usr/bin/env python3
"""Unified Keel ecosystem ast-grep + invariant gate for Antigravity hooks & Git pre-commit.

Modes:
  --mode agy-pre-tool    Antigravity PreToolUse gate (frozen TCB/ABI protection)
  --mode agy-post-tool   Antigravity PostToolUse fast single-file ast-grep + INV-003 check
  --mode agy-stop        Antigravity Stop gate on files touched in this conversation
  --mode git-pre-commit  Git pre-commit hook on staged files (covers codex exec & manual commits)
  --mode scan            Manual CLI scan of a repo or explicit file list
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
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

FROZEN_TCB_REL_PATHS = frozenset({
    "runtime/native/keel_rt.h",
    "runtime/native/keel_gc_core.h",
    "runtime/native/keel_gc_core.c",
    "runtime/native/keel_cabi_check.h",
    "runtime/native/keel_cabi_check.c",
})

INV003_SOFT_LOC = 2250
INV003_HARD_LOC = 2500
MAX_REPORTED_FINDINGS = 10


def _find_ast_grep() -> Optional[str]:
    for cand in ("ast-grep", "sg"):
        found = shutil.which(cand)
        if found:
            return found
    scoop_exe = pathlib.Path.home() / "scoop" / "shims" / "ast-grep.exe"
    if scoop_exe.is_file():
        return str(scoop_exe)
    return None


def _find_git_root(path: pathlib.Path) -> Optional[pathlib.Path]:
    cur = path if path.is_dir() else path.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _is_keel_repo(repo_root: Optional[pathlib.Path]) -> bool:
    if repo_root is None:
        return False
    name = repo_root.name.lower()
    return name.startswith("keel")


def _rel_posix(repo_root: pathlib.Path, file_path: pathlib.Path) -> str:
    try:
        return file_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return file_path.as_posix()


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


def _check_keel_file_loc(repo_root: pathlib.Path, file_path: pathlib.Path) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    rel = _rel_posix(repo_root, file_path)
    if not rel.startswith("compiler/") or file_path.suffix.lower() != ".keel" or not file_path.is_file():
        return errors, warnings
    try:
        loc = len(file_path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return errors, warnings
    if loc > INV003_HARD_LOC:
        errors.append(f"[ERROR] INV-003 {rel}: {loc} > {INV003_HARD_LOC} LOC hard limit (split module before continuing)")
    elif loc > INV003_SOFT_LOC:
        warnings.append(f"[WARN] INV-003 {rel}: {loc}/{INV003_HARD_LOC} LOC ({INV003_HARD_LOC - loc} lines headroom)")
    return errors, warnings


def scan_files_in_repo(
    repo_root: pathlib.Path,
    abs_files: Sequence[pathlib.Path],
    include_warnings: bool = False,
) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    sg_targets: List[str] = []

    for fpath in abs_files:
        if not fpath.is_file():
            continue
        rel = _rel_posix(repo_root, fpath)
        if fpath.suffix.lower() == ".keel":
            e, w = _check_keel_file_loc(repo_root, fpath)
            errors.extend(e)
            warnings.extend(w)
        elif fpath.suffix.lower() in AST_GREP_EXTS:
            # Skip ast-grep rule/test YAML files themselves
            if rel.startswith("ast-grep/"):
                continue
            sg_targets.append(rel)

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
        out: List[str] = []
        for f in data.get("findings", []):
            if f.get("severity") == "ERROR":
                out.append(f"[ERROR] {f.get('rule')} {f.get('location')}: {f.get('message')}")
        return out
    except json.JSONDecodeError:
        err_tail = ((proc.stderr or "") + "\n" + stdout).strip().splitlines()[-5:]
        return [f"[ERROR] lint_guards.py failed: {' | '.join(err_tail)}"]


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
    errors, warnings = scan_files_in_repo(repo_root, [target], include_warnings=False)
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
        errs, _ = scan_files_in_repo(repo_root, files, include_warnings=False)
        all_errors.extend(errs)
        if (repo_root / "scripts" / "lint_guards.py").is_file():
            # Only report lint_guards errors that are inside repos touched in this conversation
            all_errors.extend(_run_lint_guards(repo_root))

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
    errors, warnings = scan_files_in_repo(repo_root, abs_files, include_warnings=True)
    if (repo_root / "scripts" / "lint_guards.py").is_file():
        errors.extend(_run_lint_guards(repo_root))

    for w in warnings[:MAX_REPORTED_FINDINGS]:
        print(w)
    if errors:
        print(_summarize(errors, f"keel-gate pre-commit blocked ({len(errors)} error(s)):"), file=sys.stderr)
        return 1
    return 0


def handle_scan(paths: Sequence[str], include_warnings: bool) -> int:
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
            errors, warnings = scan_files_in_repo(repo_root, files, include_warnings=include_warnings)
            print(f"=== {repo_root.name} ({len(errors)} errors, {len(warnings)} warnings) ===")
            for e in errors:
                print(e)
            if include_warnings:
                for w in warnings:
                    print(w)
            total_errors += len(errors)
        elif target.is_file():
            repo_root = _find_git_root(target) or target.parent
            errors, warnings = scan_files_in_repo(repo_root, [target], include_warnings=include_warnings)
            for e in errors:
                print(e)
            if include_warnings:
                for w in warnings:
                    print(w)
            total_errors += len(errors)
    return 1 if total_errors > 0 else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Keel ecosystem ast-grep & invariant gate")
    ap.add_argument(
        "--mode",
        required=True,
        choices=("agy-pre-tool", "agy-post-tool", "agy-stop", "git-pre-commit", "scan"),
    )
    ap.add_argument("--warnings", action="store_true", help="Show warnings in scan mode")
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
    return handle_scan(args.paths, include_warnings=args.warnings)


if __name__ == "__main__":
    raise SystemExit(main())
