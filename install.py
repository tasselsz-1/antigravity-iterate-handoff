#!/usr/bin/env python3
"""
Cross-platform installer / uninstaller for antigravity-iterate-handoff.

Installs:
  - tools/auto_iterate.py + tools/auto_iterate/
  - hooks/context_budget_guard.py + hooks/iterate_guard.py
  - skills/{iterate, handoff, resume, long-task-continuity}
  - sidecars/iterate-watchdog-keepalive/sidecar.json (rendered for local Python & config dir)
  - Safely merges `context-budget-guard` and `iterate-guard` into hooks.json (backing up first)

Zero external dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent
MANAGED_HOOK_KEYS = ("context-budget-guard", "iterate-guard")
MANAGED_SKILLS = ("iterate", "handoff", "resume", "long-task-continuity")
MANAGED_HOOK_FILES = ("context_budget_guard.py", "iterate_guard.py")
SIDECAR_NAME = "iterate-watchdog-keepalive"


def _quote_cmd_exe(exe: str) -> str:
    return f'"{exe}"' if " " in exe and not (exe.startswith('"') and exe.endswith('"')) else exe


def _posix(path: Path) -> str:
    return path.resolve().as_posix()


def _copy_tree_clean(src: Path, dst: Path, dry_run: bool) -> None:
    if dry_run:
        return
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
    )


def _render_hooks_entries(python_exe: str) -> Dict[str, Any]:
    tpl = (REPO_ROOT / "config" / "hooks.example.json").read_text(encoding="utf-8")
    rendered = tpl.replace("{{PYTHON_EXE}}", _quote_cmd_exe(python_exe).replace("\\", "/"))
    data = json.loads(rendered)
    return {k: data[k] for k in MANAGED_HOOK_KEYS if k in data}


def _render_sidecar(config_dir: Path, python_exe: str, cron_tz: str) -> Dict[str, Any]:
    tpl = (REPO_ROOT / "config" / "sidecar.template.json").read_text(encoding="utf-8")
    cfg = _posix(config_dir)
    py = python_exe.replace("\\", "/")
    rendered = (
        tpl.replace("{{PYTHON_EXE}}", py)
        .replace("{{GEMINI_CONFIG_DIR}}", cfg)
        .replace("{{CRON_TZ}}", cron_tz)
    )
    return json.loads(rendered)


def _backup_file(path: Path, dry_run: bool) -> Path | None:
    if not path.exists():
        return None
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = path.with_name(f"{path.name}.{stamp}.bak")
    if not dry_run:
        shutil.copy2(path, bak)
    return bak


def install(
    config_dir: Path,
    python_exe: str,
    cron_tz: str = "Asia/Shanghai",
    skip_hooks: bool = False,
    no_sidecar: bool = False,
    dry_run: bool = False,
) -> List[str]:
    actions: List[str] = []
    config_dir = config_dir.expanduser().resolve()

    # 1. Tools
    tools_dst = config_dir / "tools"
    if not dry_run:
        tools_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "tools" / "auto_iterate.py", tools_dst / "auto_iterate.py")
    actions.append(f"copy tools/auto_iterate.py -> {tools_dst / 'auto_iterate.py'}")
    _copy_tree_clean(REPO_ROOT / "tools" / "auto_iterate", tools_dst / "auto_iterate", dry_run)
    actions.append(f"copy tools/auto_iterate/ -> {tools_dst / 'auto_iterate'}")

    # 2. Hooks scripts
    hooks_dst = config_dir / "hooks"
    if not dry_run:
        hooks_dst.mkdir(parents=True, exist_ok=True)
    for fname in MANAGED_HOOK_FILES:
        if not dry_run:
            shutil.copy2(REPO_ROOT / "hooks" / fname, hooks_dst / fname)
        actions.append(f"copy hooks/{fname} -> {hooks_dst / fname}")

    # 3. Skills
    skills_dst = config_dir / "skills"
    if not dry_run:
        skills_dst.mkdir(parents=True, exist_ok=True)
    for skill in MANAGED_SKILLS:
        _copy_tree_clean(REPO_ROOT / "skills" / skill, skills_dst / skill, dry_run)
        actions.append(f"copy skills/{skill}/ -> {skills_dst / skill}")

    # 4. Sidecar keepalive
    if not no_sidecar:
        sidecar_dir = config_dir / "sidecars" / SIDECAR_NAME
        sidecar_path = sidecar_dir / "sidecar.json"
        rendered_sidecar = _render_sidecar(config_dir, python_exe, cron_tz)
        if not dry_run:
            sidecar_dir.mkdir(parents=True, exist_ok=True)
            sidecar_path.write_text(
                json.dumps(rendered_sidecar, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        actions.append(f"write sidecar -> {sidecar_path}")

    # 5. Merge hooks.json safely
    if not skip_hooks:
        hooks_json_path = config_dir / "hooks.json"
        existing: Dict[str, Any] = {}
        if hooks_json_path.exists():
            raw = hooks_json_path.read_text(encoding="utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if not isinstance(loaded, dict):
                    raise ValueError(f"Expected JSON object in {hooks_json_path}")
                existing = loaded
            bak = _backup_file(hooks_json_path, dry_run)
            if bak:
                actions.append(f"backup hooks.json -> {bak}")
        merged = dict(existing)
        merged.update(_render_hooks_entries(python_exe))
        if not dry_run:
            hooks_json_path.write_text(
                json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        actions.append(f"merge hooks.json ({', '.join(MANAGED_HOOK_KEYS)}) -> {hooks_json_path}")

    return actions


def uninstall(config_dir: Path, dry_run: bool = False) -> List[str]:
    actions: List[str] = []
    config_dir = config_dir.expanduser().resolve()

    targets = [
        config_dir / "tools" / "auto_iterate.py",
        config_dir / "tools" / "auto_iterate",
        config_dir / "sidecars" / SIDECAR_NAME,
    ]
    targets.extend(config_dir / "hooks" / f for f in MANAGED_HOOK_FILES)
    targets.extend(config_dir / "skills" / s for s in MANAGED_SKILLS)

    for t in targets:
        if t.exists():
            if not dry_run:
                if t.is_dir():
                    shutil.rmtree(t)
                else:
                    t.unlink()
            actions.append(f"remove {t}")

    hooks_json_path = config_dir / "hooks.json"
    if hooks_json_path.exists():
        raw = hooks_json_path.read_text(encoding="utf-8").strip()
        if raw:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                removed = [k for k in MANAGED_HOOK_KEYS if k in loaded]
                if removed:
                    bak = _backup_file(hooks_json_path, dry_run)
                    if bak:
                        actions.append(f"backup hooks.json -> {bak}")
                    for k in removed:
                        loaded.pop(k, None)
                    if not dry_run:
                        hooks_json_path.write_text(
                            json.dumps(loaded, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )
                    actions.append(f"remove hooks.json keys ({', '.join(removed)})")
    return actions


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall antigravity-iterate-handoff.")
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path.home() / ".gemini" / "config",
        help="Target Antigravity global config directory (default: ~/.gemini/config)",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python executable written into hooks.json and sidecar.json (default: current Python)",
    )
    parser.add_argument(
        "--tz",
        default="Asia/Shanghai",
        help="IANA timezone for sidecar cron schedule (default: Asia/Shanghai)",
    )
    parser.add_argument("--skip-hooks", action="store_true", help="Do not modify hooks.json")
    parser.add_argument("--no-sidecar", action="store_true", help="Do not install watchdog keepalive sidecar")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed components safely")
    parser.add_argument("--dry-run", action="store_true", help="Print planned actions without writing files")
    args = parser.parse_args(argv)

    if args.uninstall:
        actions = uninstall(args.config_dir, dry_run=args.dry_run)
    else:
        actions = install(
            config_dir=args.config_dir,
            python_exe=args.python,
            cron_tz=args.tz,
            skip_hooks=args.skip_hooks,
            no_sidecar=args.no_sidecar,
            dry_run=args.dry_run,
        )

    prefix = "[DRY-RUN] " if args.dry_run else "[OK] "
    for line in actions:
        print(f"{prefix}{line}")
    if not actions:
        print("[OK] Nothing to do.")
    elif not args.uninstall and not args.dry_run:
        print("\nDone! Restart Antigravity (or open a new conversation) to activate hooks and sidecar.")
        print("Optional: append config/GEMINI.snippet.md to your ~/.gemini/config/GEMINI.md.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
