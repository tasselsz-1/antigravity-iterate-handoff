"""Conditional /iterate watchdog recovery for the resident scheduler."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auto_iterate.conv_api import call_conv_api
from auto_iterate.engine import CLI_ENTRYPOINT
from auto_iterate.store import atomic_write_json, file_lock, find_dead_watchdogs, get_index_path, read_json, utc_now
from auto_iterate.watchdog import record_watchdog_connection, start_watchdog_detached


def _agentapi_fallback(slugs: list[str]) -> bool:
    exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or shutil.which("agentapi") or "agentapi"
    prompt = (
        f'请运行 python -B "{CLI_ENTRYPOINT}" revive 复活 /iterate 看门狗，'
        f'并简要报告结果。待检查任务数 {len(slugs)}。'
    )
    try:
        result = subprocess.run(
            [exe, "new-conversation", "--model=flash_lite", "--", prompt], timeout=30,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _fallback_candidates(slugs: list[str], cooldown_sec: int, dry_run: bool) -> list[str]:
    path = get_index_path().parent / "iterate_sidecar_cooldown.json"

    def choose() -> list[str]:
        now = utc_now().timestamp()
        raw = read_json(path, default={})
        entries = raw if isinstance(raw, dict) else {}
        # Drop expired entries to bound the file over time.
        fresh = {slug: stamp for slug, stamp in entries.items()
                 if isinstance(stamp, (int, float)) and now - stamp < cooldown_sec}
        eligible = [slug for slug in slugs if slug not in fresh]
        if eligible and not dry_run:
            fresh.update(dict.fromkeys(eligible, now))
            atomic_write_json(path, fresh)
        return eligible

    if not slugs:
        return []
    if dry_run:
        return choose()
    with file_lock(path.with_suffix(".lock"), timeout_sec=1) as locked:
        return choose() if locked else []


def run_gate(
    dry_run: bool = False, cooldown_sec: int = 900, poll_sec: int = 90,
    api_fn=call_conv_api, start_wd_fn=start_watchdog_detached, fallback_fn=_agentapi_fallback,
) -> dict[str, Any]:
    result = {"action": "idle", "revived_slugs": [], "fallback_slugs": [], "fallback_ok": None}
    dead = find_dead_watchdogs()
    if not dead:
        return result

    remaining = list(dict.fromkeys(d["slug"] for d in dead))
    configured = os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if configured or api_fn is not call_conv_api:
        try:
            probe = api_fn("ListConversations", {"pageSize": 1})
            reachable = isinstance(probe, dict)
        except Exception:
            reachable = False
        if reachable:
            for entry in dead:
                slug = entry["slug"]
                if slug not in remaining:
                    continue
                if not dry_run:
                    try:
                        launched = start_wd_fn(slug=slug, poll_sec=poll_sec, workspace=entry.get("workspace"))
                    except Exception:
                        continue
                    if not (launched.get("started") or launched.get("already_running")):
                        continue
                    if launched.get("started"):
                        try:
                            state = record_watchdog_connection(Path(entry["state_path"]))
                            if state and state.get("watchdog_log"):
                                with Path(state["watchdog_log"]).open("a", encoding="utf-8") as log:
                                    log.write(f"SIDECAR_REVIVED_WATCHDOG pid={int(launched['pid'])} (zero-token)\n")
                        except (OSError, ValueError, KeyError):
                            pass
                remaining.remove(slug)
                result["revived_slugs"].append(slug)

    eligible = _fallback_candidates(remaining, max(0, int(cooldown_sec)), dry_run)
    result["fallback_slugs"] = eligible
    if eligible:
        if not dry_run:
            try:
                result["fallback_ok"] = bool(fallback_fn(eligible))
            except Exception:
                result["fallback_ok"] = False
        result["action"] = "fallback"
    elif result["revived_slugs"]:
        result["action"] = "revived"
    else:
        result["action"] = "cooldown"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--cooldown-sec", type=int, default=900)
    parser.add_argument("--poll-sec", type=int, default=90)
    args = parser.parse_args(argv)
    try:
        result = run_gate(args.dry_run, args.cooldown_sec, args.poll_sec)
    except (OSError, ValueError, RuntimeError):
        result = {"action": "error"}
    if args.dry_run or result["action"] != "idle":
        print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
