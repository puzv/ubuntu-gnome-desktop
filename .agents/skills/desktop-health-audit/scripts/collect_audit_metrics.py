#!/usr/bin/env python3
"""Read-only deterministic metrics collector for desktop-health-audit."""
import sys; sys.dont_write_bytecode = True  # noqa: E702

import argparse
import ast
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
HEX_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
DEPLOY_ROOTS = ("configs", "scripts", "extensions", "themes", "dconf", "assets")
EXTRA_DEPLOY_FILES = (
    "dconf/gnome-desktop.dconf.in", "assets/cursors/AnyaCursor.tar.xz",
    "assets/cursors/AnyaCursor.tar.xz.sha256", "themes/custom-overrides.css",
)
UNINDEXED_EXECS = ("bin/desktopctl", "scripts/bin/smart-shot", "scripts/bin/wechat-smart-launch")
JOURNAL_SHELL_KWS = (
    "topbar-liquid-crystal", "smart-screenshot", "smart-shot", "kimpanel",
    "blur-my-shell", "marble-capsule-glass", "ignoring excess values in shadow", "st-warning", "js error",
)
GJS_PATTERNS = tuple((k, re.compile(p)) for k, p in (
    ("enable", r"\benable\s*\("), ("disable", r"\bdisable\s*\("), ("connect", r"\.connect\s*\("),
    ("connectObject", r"\.connectObject\s*\("), ("disconnect", r"\.disconnect\b"),
    ("timers_or_laters", r"timeout_add|idle_add|\bLater\b|laters\b"),
    ("source_remove", r"Source\.remove"), ("actor_or_layout", r"\badd_child\b|\blayoutManager\b"),
    ("blur_my_shell", r"global\.blur_my_shell"),
))
GTK_SYMS = ("RoundedRect", "CssProvider", "get_style_context", "append_scaled_texture", "append_cairo", "PangoCairo")
DEPRECATION_RE = re.compile(r"(?:^|\s)([^\s:]+):(\d+):\s*(\w*DeprecationWarning):\s*(.+)")
PITFALL_KEY_RE = re.compile(r"^\s*-\s+\*\*\[([^\]]+)\]\*\*")
DECL_SUFFIXES = {".ini", ".conf", ".xml", ".json", ".desktop", ".in", ".service"}


def _home_prefixes() -> tuple[str, ...]:
    candidates: list[str] = []
    env_home = os.environ.get("HOME", "")
    if env_home:
        candidates.append(env_home)
        try:
            candidates.append(str(Path(env_home).resolve()))
        except OSError:
            pass
    try:
        hp = Path.home()
        candidates.append(str(hp))
        candidates.append(str(hp.resolve()))
    except RuntimeError:
        pass
    cleaned = {c.rstrip("/") for c in candidates if c and c.rstrip("/") not in ("", "/")}
    return tuple(sorted(cleaned, key=len, reverse=True))


def scrub_home(text: str) -> str:
    for prefix in _home_prefixes():
        text = text.replace(prefix, "$HOME")
    return text


def scrub_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return scrub_home(obj)
    if isinstance(obj, list):
        return [scrub_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {scrub_home(str(k)): scrub_obj(v) for k, v in obj.items()}
    return obj


def run_cmd(
    cmd: list[str],
    *,
    timeout: int = 30,
    py_env: bool = False,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[int, str, str]:
    env = None
    if py_env or extra_env:
        env = dict(os.environ)
        if py_env:
            env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_env:
            env.update(extra_env)
    try:
        res = subprocess.run(
            cmd, cwd=str(cwd or REPO_ROOT), text=True, capture_output=True, env=env, timeout=timeout
        )
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def run_git(args: list[str], *, cwd: Path | None = None, timeout: int = 30) -> tuple[int, str, str]:
    return run_cmd(
        ["git", "--no-optional-locks", *args],
        timeout=timeout,
        extra_env={"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"},
        cwd=cwd,
    )


def resolve_commit_oid(ref: str, *, cwd: Path | None = None) -> str:
    if not ref or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ref):
        raise ValueError(f"Invalid --since revision: {ref!r}")
    rc, out, err = run_git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"], cwd=cwd)
    oid = out.strip()
    if rc != 0 or not HEX_OID_RE.fullmatch(oid):
        detail = err.strip() or f"could not resolve commit {ref!r}"
        raise ValueError(f"Invalid --since revision ({ref!r}): {detail}")
    return oid


def load_desktopctl() -> Any:
    loader = importlib.machinery.SourceFileLoader("desktopctl_audit", str(REPO_ROOT / "bin/desktopctl"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    loader.exec_module(mod)
    return mod


def count_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8", errors="replace").splitlines())


def walk_regular_files(root: Path, mod: Any) -> set[str]:
    out: set[str] = set()
    if not root.is_dir():
        return out
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in sorted(dns) if d != "__pycache__"]
        for fn in sorted(fns):
            fp = Path(dp) / fn
            if fp.suffix != ".pyc" and not mod.is_forbidden_name(fp) and fp.is_file():
                out.add(fp.relative_to(REPO_ROOT).as_posix())
    return out


def collect_git_baseline(since: str | None, recent_commits: int, *, cwd: Path | None = None) -> dict[str, Any]:
    git_errors: list[str] = []
    rc_br, branch, err_br = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
    if rc_br != 0:
        git_errors.append(f"branch: {(err_br or f'exit {rc_br}').strip()}")
    rc_hd, head, err_hd = run_git(["rev-parse", "--short", "HEAD"], cwd=cwd)
    if rc_hd != 0:
        git_errors.append(f"head: {(err_hd or f'exit {rc_hd}').strip()}")
    rc_st, status_out, err_st = run_git(["status", "--porcelain"], cwd=cwd)
    if rc_st != 0:
        git_errors.append(f"status: {(err_st or f'exit {rc_st}').strip()}")
        dirty_count: int | None = None
        dirty_entries: list[str] = []
    else:
        dirty = [ln for ln in status_out.splitlines() if ln.strip()]
        dirty_count = len(dirty)
        dirty_entries = dirty[:30]

    window_err = None
    if since is not None:
        since_oid = resolve_commit_oid(since, cwd=cwd)
        rev_range = f"{since_oid}..HEAD"
        window = f"{since} ({since_oid[:12]})..HEAD"
        rc_l, log_out, log_err = run_git(["log", "--oneline", "-n", "25", rev_range, "--"], cwd=cwd)
        rc_d, diff_out, diff_err = run_git(["diff", "--name-only", rev_range, "--"], cwd=cwd)
        if rc_l != 0 or rc_d != 0:
            window_err = (log_err or diff_err or f"git exit log={rc_l} diff={rc_d}").strip()
            git_errors.append(f"window: {window_err}")
        changed = [ln.strip() for ln in diff_out.splitlines() if ln.strip()] if rc_d == 0 else []
    else:
        n = max(1, recent_commits)
        window = f"last {n} commits"
        rc_l, log_out, log_err = run_git(["log", "--oneline", "-n", str(min(n, 25))], cwd=cwd)
        rc_f, files_out, files_err = run_git(["log", "--name-only", "--pretty=format:", "-n", str(n)], cwd=cwd)
        if rc_l != 0 or rc_f != 0:
            window_err = (log_err or files_err or f"git exit log={rc_l} files={rc_f}").strip()
            git_errors.append(f"window: {window_err}")
        changed = (
            list(dict.fromkeys(ln.strip() for ln in files_out.splitlines() if ln.strip()))
            if rc_f == 0
            else []
        )

    res: dict[str, Any] = {
        "status": "ERROR" if git_errors else "OK",
        "branch": branch.strip() if rc_br == 0 else None,
        "head": head.strip() if rc_hd == 0 else None,
        "dirty_count": dirty_count,
        "dirty_entries": dirty_entries,
        "window_desc": window,
        "commits": [ln.strip() for ln in log_out.splitlines() if ln.strip()][:25] if rc_l == 0 else [],
        "changed_files": changed[:60],
    }
    if window_err:
        res["window_error"] = window_err
    if git_errors:
        res["git_errors"] = git_errors
    return res


def collect_d1(mod: Any) -> dict[str, Any]:
    mapped = {fm.repo_rel for fm in mod.TRACKED_FILES} | set(EXTRA_DEPLOY_FILES) | {mod.MONITORS_REPO_REL}
    for repo_dir, _ in mod.TRACKED_DIRS:
        df = walk_regular_files(REPO_ROOT / repo_dir, mod)
        mapped.update(df or {repo_dir})
    for uuid, rfs in mod.LOCAL_EXTENSIONS:
        mapped.update(f"extensions/local/{uuid}/{rf}" for rf in rfs)
    mapped.update(f"extensions/overlays/{mod.KIMPANEL_UUID}/{fn}" for fn in mod.KIMPANEL_OVERLAY_FILES)
    on_disk = set().union(*(walk_regular_files(REPO_ROOT / r, mod) for r in DEPLOY_ROOTS))

    exts = json.loads((REPO_ROOT / "manifest/components.json").read_text(encoding="utf-8")).get("extensions", [])
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8") if (REPO_ROOT / "README.md").is_file() else ""
    svc_dir, apps_dir, bin_dir = REPO_ROOT / "configs/systemd/user", REPO_ROOT / "configs/applications", REPO_ROOT / "scripts/bin"
    systemd_refs = {
        s.relative_to(REPO_ROOT).as_posix(): [
            ln.split("=", 1)[1].strip() for ln in s.read_text(encoding="utf-8").splitlines() if ln.startswith("ExecStart=")
        ]
        for s in (sorted(svc_dir.glob("*.service")) if svc_dir.is_dir() else [])
    }
    desktop_refs = {
        p.relative_to(REPO_ROOT).as_posix(): {
            ln.split("=", 1)[0]: ln.split("=", 1)[1].strip()
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.startswith(("Exec=", "TryExec="))
        }
        for p in (sorted(x for x in apps_dir.iterdir() if x.is_file()) if apps_dir.is_dir() else [])
    }
    scripts_bin = sorted(p.name for p in bin_dir.iterdir() if p.is_file()) if bin_dir.is_dir() else []
    return {
        "deploy_roots_checked": list(DEPLOY_ROOTS), "mapped_repo_files_count": len(mapped),
        "unmapped_deploy_root_files": sorted(on_disk - mapped),
        "missing_mapped_repo_files": sorted(p for p in mapped if not (REPO_ROOT / p).is_file()),
        "manifest_summary": {
            "extension_count": len(exts),
            "local_extensions_in_manifest": sorted(e["uuid"] for e in exts if e.get("source") == "local"),
            "desktopctl_local_extensions": sorted(u for u, _ in mod.LOCAL_EXTENSIONS),
            "overlay_extensions_in_manifest": sorted(e["uuid"] for e in exts if e.get("has_overlay")),
            "kimpanel_uuid": mod.KIMPANEL_UUID,
            "allowed_dconf_prefixes": list(mod.ALLOWED_EXTENSION_DCONF_PREFIXES),
        },
        "entrypoint_references": {
            "systemd_exec_start": systemd_refs, "desktop_entries": desktop_refs,
            "readme_mentions": {
                "local_extensions": {u: (u in readme) for u, _ in mod.LOCAL_EXTENSIONS},
                "scripts_bin": {n: (n in readme) for n in scripts_bin},
            },
        },
    }


def collect_d2(journal_shell: dict[str, Any]) -> dict[str, Any]:
    exts = []
    for sub in ("extensions/local", "extensions/overlays"):
        if not (REPO_ROOT / sub).is_dir():
            continue
        for js in sorted((REPO_ROOT / sub).rglob("*.js")):
            lines = js.read_text(encoding="utf-8", errors="replace").splitlines()
            meta = js.parent / "metadata.json"
            vers = json.loads(meta.read_text(encoding="utf-8")).get("shell-version") if meta.is_file() else None
            lm = {k: [i for i, ln in enumerate(lines, 1) if pat.search(ln)] for k, pat in GJS_PATTERNS}
            exts.append({"path": js.relative_to(REPO_ROOT).as_posix(), "lines": len(lines),
                         "metadata_shell_versions": vers, "landmarks": lm})
    return {
        "note": "Navigation landmarks only; registration/teardown counts do NOT prove absence of leaks — trace ownership semantically.",
        "extensions": exts, "journal": journal_shell,
    }


def collect_d3(deprecations: dict[str, Any], shot_journal: dict[str, Any]) -> dict[str, Any]:
    paths = [REPO_ROOT / p for p in UNINDEXED_EXECS if (REPO_ROOT / p).is_file()] + sorted((REPO_ROOT / "scripts/lib/smart_shot").glob("*.py"))
    targets = []
    for p in paths:
        rel, src = p.relative_to(REPO_ROOT).as_posix(), p.read_text(encoding="utf-8")
        lm: dict[str, list[int]] = {s: [] for s in GTK_SYMS}
        try:
            tree = ast.parse(src, filename=rel)
            ok, err = True, None
            for node in ast.walk(tree):
                ln = getattr(node, "lineno", None)
                if ln is None:
                    continue
                if isinstance(node, ast.Attribute) and node.attr in lm:
                    lm[node.attr].append(ln)
                elif isinstance(node, ast.Name) and node.id in lm:
                    lm[node.id].append(ln)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        if alias.name in lm:
                            lm[alias.name].append(ln)
            lm = {k: sorted(set(v)) for k, v in lm.items()}
        except SyntaxError as exc:
            ok, err = False, f"{exc.msg} (line {exc.lineno})"
        targets.append({"path": rel, "lines": len(src.splitlines()), "syntax_ok": ok, "error": err, "landmarks": lm})
    return {"python_targets": targets, "deprecations": deprecations, "smart_shot_service_journal": shot_journal}


def collect_d4(mod: Any) -> dict[str, Any]:
    cats: dict[str, list[dict[str, Any]]] = {
        k: [] for k in ("python_code", "gjs_extension", "st_css_theme", "declarative_config", "shell_or_lua", "tests")
    }
    for dp, dns, fns in os.walk(REPO_ROOT):
        dns[:] = [d for d in sorted(dns) if d not in (".git", "__pycache__", ".codegraph")]
        for fn in sorted(fns):
            fp = Path(dp) / fn
            if fp.suffix == ".pyc" or mod.is_forbidden_name(fp) or not fp.is_file():
                continue
            rel, sfx = fp.relative_to(REPO_ROOT).as_posix(), fp.suffix.lower()
            cat = (
                "tests" if rel.startswith("tests/") and sfx == ".py" else
                "python_code" if rel in UNINDEXED_EXECS or (rel.startswith("scripts/") and sfx == ".py") else
                "gjs_extension" if rel.startswith("extensions/") and sfx == ".js" else
                "st_css_theme" if sfx == ".css" and rel.startswith(("themes/", "extensions/")) else
                "shell_or_lua" if sfx in (".sh", ".lua") else
                "declarative_config" if (rel.startswith(("configs/", "dconf/", "manifest/", "extensions/")) and sfx in DECL_SUFFIXES)
                or rel in ("configs/fcitx5/config", "configs/fcitx5/profile") else None
            )
            if cat:
                cats[cat].append({"path": rel, "lines": count_lines(fp)})
    for items in cats.values():
        items.sort(key=lambda x: (-x["lines"], x["path"]))

    syms: list[dict[str, Any]] = []
    for fp in [REPO_ROOT / "bin/desktopctl"] + sorted((REPO_ROOT / "scripts/lib/smart_shot").glob("*.py")):
        rel = fp.relative_to(REPO_ROOT).as_posix()
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue
        stack: list[tuple[list[ast.stmt], str]] = [(tree.body, "")]
        while stack:
            nodes, pref = stack.pop()
            for nd in nodes:
                if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    end = nd.end_lineno or nd.lineno
                    span = end - nd.lineno + 1
                    qual = f"{pref}.{nd.name}" if pref else nd.name
                    if span >= 80:
                        syms.append({"path": rel, "name": qual, "kind": "class" if isinstance(nd, ast.ClassDef) else "def",
                                     "start_line": nd.lineno, "end_line": end, "lines": span})
                    if isinstance(nd, ast.ClassDef):
                        stack.append((nd.body, qual))
    syms.sort(key=lambda x: (-x["lines"], x["path"], x["start_line"]))

    pf = REPO_ROOT / ".agents/wiki/PITFALLS.md"
    keys = [m.group(1) for ln in (pf.read_text(encoding="utf-8").splitlines() if pf.is_file() else []) if (m := PITFALL_KEY_RE.match(ln))]
    return {
        "files_by_category": cats,
        "codegraph_unindexed_executables": [{"path": p, "lines": count_lines(REPO_ROOT / p)} for p in UNINDEXED_EXECS if (REPO_ROOT / p).is_file()],
        "largest_python_symbols": syms[:12],
        "pitfalls_status": {
            "active_count": len(keys), "prune_trigger_gt": 20, "hard_cap": 30,
            "near_or_above_threshold": len(keys) >= 20,
            "duplicate_keys": sorted(k for k, c in Counter(keys).items() if c > 1), "keys": keys,
        },
    }


def dedup_journal(lines: list[str], limit: int) -> list[str]:
    if limit <= 0:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in reversed(lines):
        ln = scrub_home(raw.strip())
        if not ln or ln.startswith("-- "):
            continue
        key = ln.split("]: ", 1)[1] if "]: " in ln else ln
        if key not in seen:
            seen.add(key)
            out.append(ln)
            if len(out) >= limit:
                break
    out.reverse()
    return out


def classify_desktopctl_status(rc: int, non_ok_lines: list[str]) -> str:
    if (
        rc != 0
        or any("[MISS]" in ln for ln in non_ok_lines)
        or any(ln.lstrip().startswith("[WARN] Could not inspect live dconf") for ln in non_ok_lines)
    ):
        return "FAIL"
    if any("[DIFF]" in ln or "[WARN]" in ln for ln in non_ok_lines):
        return "DRIFT"
    return "PASS"


def parse_deprecations(combined_output: str, repo_root: Path | None = None) -> tuple[list[str], list[str]]:
    root = repo_root or REPO_ROOT
    root_resolved = root.resolve()
    proj: list[str] = []
    ext: list[str] = []
    for ln in combined_output.splitlines():
        m = DEPRECATION_RE.search(ln)
        if not m:
            continue
        raw_fp, lno, kind, msg = m.groups()
        rel_owned: str | None = None
        cand = Path(raw_fp)
        try:
            resolved_cand = cand.resolve() if cand.is_absolute() else (root_resolved / cand).resolve()
            rel_owned = resolved_cand.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            rel_owned = None
        if rel_owned is not None:
            bucket, entry = proj, f"{rel_owned}:{lno}: {kind}: {msg.strip()}"
        else:
            bucket, entry = ext, f"{scrub_home(raw_fp)}:{lno}: {kind}: {msg.strip()}"
        if entry not in bucket:
            bucket.append(entry)
    return proj, ext


def run_opt_in_tests() -> tuple[dict[str, Any], dict[str, Any]]:
    rc, out, err = run_cmd([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"], timeout=60, py_env=True)
    comb = f"{out}\n{err}"
    ran = re.search(r"Ran \d+ tests? in [0-9.]+s", comb)
    proj, ext = parse_deprecations(comb)
    summary = ran.group(0) if ran else (err.strip().splitlines()[-1] if err.strip() else "")
    return (
        {"status": "PASS" if rc == 0 else "FAIL", "returncode": rc, "summary": summary,
         "project_owned_deprecations_count": len(proj), "external_gi_deprecations_count": len(ext)},
        {"status": "COLLECTED", "project_owned_deprecations": proj, "external_gi_deprecations": ext},
    )


def run_opt_in_live_status() -> tuple[dict[str, Any], dict[str, Any]]:
    dctl = str(REPO_ROOT / "bin/desktopctl")
    rc_s, out_s, err_s = run_cmd([sys.executable, "-B", dctl, "status"], timeout=30, py_env=True)
    non_ok = [ln.strip() for ln in out_s.splitlines() if any(t in ln for t in ("[WARN]", "[MISS]", "[DIFF]"))]
    st = classify_desktopctl_status(rc_s, non_ok)
    rc_d, out_d, err_d = run_cmd([sys.executable, "-B", dctl, "diff", "--exit-code"], timeout=30, py_env=True)
    labels = [ln[4:].strip() for ln in out_d.splitlines() if ln.startswith("--- ")] + [
        ln.strip() for ln in out_d.splitlines() if ln.startswith("Binary files ")
    ]
    return (
        {"status": st, "returncode": rc_s, "non_ok_lines": non_ok[:25], "stderr": err_s.strip()[:300]},
        {"status": "PASS" if rc_d == 0 else ("DRIFT" if rc_d == 1 else "FAIL"), "returncode": rc_d,
         "drifted_count": len(labels), "drifted_labels": labels[:30], "stderr": err_d.strip()[:300]},
    )


def run_opt_in_journal() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    if not shutil.which("journalctl"):
        unav = {"status": "UNAVAILABLE"}
        return unav, unav, unav
    rc_ss, out_ss, err_ss = run_cmd(["journalctl", "--user", "-u", "smart-shot.service", "-b", "--no-pager", "-n", "30"], timeout=15)
    ss_lines = dedup_journal(out_ss.splitlines(), 15)
    rc_gs, out_gs, err_gs = run_cmd(["journalctl", "--user", "-b", "--no-pager", "-n", "250"], timeout=15)
    gs_lines = dedup_journal([ln for ln in out_gs.splitlines() if any(k in ln.lower() for k in JOURNAL_SHELL_KWS)], 20)
    return (
        {"status": "PASS" if (rc_ss == 0 and rc_gs == 0) else "FAIL", "smart_shot_lines": len(ss_lines), "gnome_shell_matched_lines": len(gs_lines)},
        {"status": "PASS" if rc_gs == 0 else "FAIL", "returncode": rc_gs, "lines": gs_lines, "stderr": err_gs.strip()[:200]},
        {"status": "PASS" if rc_ss == 0 else "FAIL", "returncode": rc_ss, "lines": ss_lines, "stderr": err_ss.strip()[:200]},
    )


def run_verifications(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    verif: dict[str, Any] = {}
    if shutil.which("bash"):
        rc, _, err = run_cmd(["bash", "-n", str(REPO_ROOT / "scripts/bin/restore-gnome-default.sh")], timeout=15)
        verif["bash_syntax"] = {"status": "PASS" if rc == 0 else "FAIL", "returncode": rc, "detail": err.strip() or "ok"}
    else:
        verif["bash_syntax"] = {"status": "UNAVAILABLE"}

    if shutil.which("glib-compile-schemas"):
        local_ext_root = REPO_ROOT / "extensions/local"
        sdirs = sorted(p for p in local_ext_root.rglob("schemas") if p.is_dir()) if local_ext_root.is_dir() else []
        if not sdirs:
            verif["gschema_compile"] = {
                "status": "FAIL",
                "checked": [],
                "errors": ["No schemas directories found under extensions/local"],
            }
        else:
            errs: list[str] = []
            for d in sdirs:
                rel_d = d.relative_to(REPO_ROOT).as_posix()
                xmls = sorted(d.glob("*.gschema.xml"))
                if not xmls:
                    errs.append(f"{rel_d}: no *.gschema.xml files found")
                    continue
                rc, _, err = run_cmd(["glib-compile-schemas", "--strict", "--dry-run", str(d)], timeout=15)
                if rc != 0:
                    errs.append(f"{rel_d}: {err.strip()}")
            verif["gschema_compile"] = {
                "status": "PASS" if not errs else "FAIL",
                "checked": [d.relative_to(REPO_ROOT).as_posix() for d in sdirs],
                "errors": errs,
            }
    else:
        verif["gschema_compile"] = {"status": "UNAVAILABLE"}

    not_run = {"status": "NOT_RUN"}
    verif["unittest"], deprecations = run_opt_in_tests() if args.run_tests else (not_run, not_run)
    verif["desktopctl_status"], verif["desktopctl_diff"] = run_opt_in_live_status() if args.run_live_status else (not_run, not_run)
    verif["journal"], shell_j, shot_j = run_opt_in_journal() if args.with_journal else (not_run, not_run, not_run)
    return verif, deprecations, shell_j, shot_j


def main() -> int:
    if not (REPO_ROOT / "bin/desktopctl").is_file() or not (REPO_ROOT / "manifest/components.json").is_file():
        print("Error: script must reside under a valid ubuntu-gnome-desktop repository.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Collect read-only audit metrics for ubuntu-gnome-desktop.")
    parser.add_argument("--since", default=None, help="Optional git ref for <since>..HEAD window.")
    parser.add_argument("--recent-commits", type=int, default=10, help="Commit window when --since is omitted.")
    parser.add_argument("--run-tests", action="store_true", help="Opt-in unittest discovery & deprecation extraction.")
    parser.add_argument("--run-live-status", action="store_true", help="Opt-in read-only desktopctl status & diff.")
    parser.add_argument("--with-journal", action="store_true", help="Opt-in bounded current-boot user journal scan.")
    args = parser.parse_args()

    try:
        git_baseline = collect_git_baseline(args.since, args.recent_commits)
    except ValueError as exc:
        print(f"Error: {scrub_home(str(exc))}", file=sys.stderr)
        return 2

    mod = load_desktopctl()
    verif, deprecations, shell_j, shot_j = run_verifications(args)
    payload = {
        "git_baseline": git_baseline,
        "d1_deployment_coherence": collect_d1(mod),
        "d2_gnome_shell_gjs": collect_d2(shell_j),
        "d3_gtk4_wayland_daemon": collect_d3(deprecations, shot_j),
        "d4_maintainability_and_pitfalls": collect_d4(mod),
        "verification": verif,
    }
    print(json.dumps(scrub_obj(payload), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
