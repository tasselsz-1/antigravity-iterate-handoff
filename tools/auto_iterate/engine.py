"""Core state machine for the universal resident /iterate self-iteration system."""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .conv_api import (
    build_worker_prompt,
    call_conv_api,
    inspect_worker_transcript,
    newest_watch_activity,
)
from .store import (
    DEFAULT_FALLBACK_TASKS_DIR,
    LIVE_TASK_STATUSES,
    append_ledger,
    atomic_write_json,
    watchdog_pid,
    iso_utc,
    load_index,
    parse_iso,
    read_json,
    redact_csrf,
    resolve_state_path,
    resolve_task_dir,
    sha256_file,
    slugify,
    state_lock,
    sync_index_from_state,
    utc_now,
    verify_frozen_files,
)

CLI_ENTRYPOINT = str((Path(__file__).resolve().parent.parent / "auto_iterate.py").resolve())

DEFAULT_THRESHOLDS: Dict[str, Any] = {
    "soft_tokens": 400_000,
    "urgent_tokens": 460_000,
    "cold_tokens": 320_000,
    "cold_idle_sec": 300,
    "soft_calls": 150,
    "urgent_calls": 200,
    "stall_timeout_sec": 600,
    "hung_timeout_sec": 2400,
    "cooldown_sec": 900,
    "wait_grace_sec": 180,
    "stagnation_limit": 2,
    "max_stop_nudges": 2,
    "max_generations": 20,
    "max_hours": 12.0,
    "max_total_tokens": 0,
    "no_new_best_limit": 3,
    "verify_timeout_sec": 300,
    "watchdog_max_api_errors": 5,
    "compact_stall_timeout_sec": 90,
    "early_wake_grace_sec": 90,
    "poll_sec": 90,
    "auto_archive_completed": True,
}

TERMINAL_STATUSES = ("done", "exhausted", "stopped")

ApiFn = Callable[[str, Dict[str, Any]], Dict[str, Any]]


def load_task_state(slug: Optional[str], workspace: Optional[str] = None) -> tuple[Path, Dict[str, Any]]:
    sp = resolve_state_path(slug, workspace=workspace)
    state = read_json(sp)
    if not isinstance(state, dict):
        raise RuntimeError(f"Corrupted state file: {sp}")
    return sp, state


def save_task_state(sp: Path, state: Dict[str, Any], *, sync_index: bool = True) -> None:
    state["updated_utc"] = iso_utc()
    atomic_write_json(sp, state)
    if sync_index:
        sync_index_from_state(state, sp)


class BudgetExceededError(RuntimeError):
    """No budget remains for another worker generation."""


class TaskChangedError(RuntimeError):
    """A recovery decision was made against a state that has since changed."""


@contextmanager
def _task_transaction(slug: Optional[str], workspace: Optional[str], *, allow_superseded: bool = False):
    sp = resolve_state_path(slug, workspace)
    with state_lock(sp) as locked:
        if not locked:
            raise TimeoutError(f"Task state is busy: {sp}")
        state = read_json(sp)
        if not isinstance(state, dict):
            raise RuntimeError(f"Corrupted state file: {sp}")
        caller = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if caller and not allow_superseded and caller not in (
            state.get("active_conv_id"), state.get("supervisor_conv_id"),
        ) and any(
            h.get("conv_id") == caller and str(h.get("status", "")).startswith("superseded_")
            for h in state.get("history") or []
        ):
            raise PermissionError(f"Superseded worker {caller} cannot modify iterate task {state['slug']}.")
        yield sp, state


def _task_workspace(state: Dict[str, Any], workspace: Optional[str]) -> Path:
    if workspace or state.get("workspace"):
        return Path(workspace or state["workspace"]).resolve()
    task_dir = Path(state["task_dir"])
    return task_dir.parent.parent if task_dir.parent.name == ".agent-tasks" else Path.cwd()


def check_budget_exceeded(
    state: Dict[str, Any], now: Optional[dt.datetime] = None, for_handoff: bool = False,
) -> Optional[str]:
    deadline = parse_iso(state.get("deadline_utc"))
    if deadline and (now or utc_now()) >= deadline:
        return "deadline_reached"
    th = state.get("thresholds") or {}
    gen = int(state.get("generation", 0))
    max_gen = int(th.get("max_generations", DEFAULT_THRESHOLDS["max_generations"]))
    if gen > max_gen or (for_handoff and gen == max_gen):
        return f"max_generations({gen}/{max_gen})"
    cum = int(state.get("cumulative_tokens", 0))
    lim = int(th.get("max_total_tokens", 0))
    if lim > 0 and cum >= lim:
        return f"max_total_tokens({cum}/{lim})"
    return None


def _auto_archive_enabled(state: Dict[str, Any]) -> bool:
    return bool((state.get("thresholds") or {}).get("auto_archive_completed", True))


def _caller_id(caller_conv_id: Optional[str]) -> str:
    return (caller_conv_id if caller_conv_id is not None else os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip()


def _collect_archivable_worker_entries(
    state: Dict[str, Any], *, caller_conv_id: str = "", include_self: bool = False,
    force_retry: bool = False, include_active_on_terminal: bool = True,
    superseded_only: bool = False,
) -> tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    terminal = include_active_on_terminal and state.get("status") in TERMINAL_STATUSES
    supervisor, active = state.get("supervisor_conv_id"), state.get("active_conv_id")
    history = state.get("history") or []
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        cid, status = entry.get("conv_id"), str(entry.get("status") or "")
        if not cid or cid == supervisor or (not terminal and cid == active):
            continue
        if terminal or status.startswith("superseded_") or (
            not superseded_only and (status.startswith("completed_") or status == "stopped")
        ):
            groups.setdefault(cid, []).append(entry)
    if terminal and active and active != supervisor and active not in groups:
        groups[active] = [{"conv_id": active, "gen": state.get("generation"), "status": state["status"]}]

    skipped = []
    for cid, entries in list(groups.items()):
        reason = ""
        if any(entry.get("archived") is True for entry in entries):
            reason = "already_archived"
        elif not include_self and cid == caller_conv_id:
            reason = "self"
        elif not force_retry and max(_archive_attempts(entry) for entry in entries) >= 3:
            reason = "retry_limit"
        if reason:
            skipped.append({**_archive_item(entries[-1]), "reason": reason})
            del groups[cid]
    return groups, skipped


def _archive_attempts(entry: Dict[str, Any]) -> int:
    try:
        return int(entry.get("archive_attempts") or 0)
    except (TypeError, ValueError):
        return 0


def _archive_item(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {key: entry.get(key) for key in ("conv_id", "gen", "status")}


def _protected_by_other_task(cid: str, sp: Path) -> bool:
    own_path = os.path.normcase(str(sp.resolve()))
    for item in (load_index().get("by_slug") or {}).values():
        if not isinstance(item, dict) or not isinstance(item.get("state_path"), str) or not item["state_path"]:
            continue
        if cid not in (item.get("active_conv_id"), item.get("supervisor_conv_id")):
            continue
        if os.path.normcase(str(Path(item["state_path"]).resolve())) == own_path:
            continue
        if cid == item.get("supervisor_conv_id") or item.get("status") in LIVE_TASK_STATUSES:
            return True
    return False


def _update_worker_annotations(api_fn: ApiFn, cid: str, annotations: Dict[str, Any]) -> None:
    payload = {"conversationId": cid, "annotations": annotations}
    if api_fn is call_conv_api:
        call_conv_api("UpdateConversation", payload, timeout=3)
    else:
        api_fn("UpdateConversation", payload)


def _unpin_worker(sp: Path, state: Dict[str, Any], cid: Optional[str], api_fn: ApiFn) -> None:
    if cid and cid != state.get("supervisor_conv_id") and not _protected_by_other_task(cid, sp):
        try:
            _update_worker_annotations(api_fn, cid, {"pinned": False})
        except Exception:
            pass


def _archive_workers_at_path(
    sp: Path, state: Dict[str, Any], *, api_fn: ApiFn, dry_run: bool = False,
    include_self: bool = False, force_retry: bool = False, caller_conv_id: str = "",
    respect_toggle: bool = False, include_active_on_terminal: bool = True,
    superseded_only: bool = False,
) -> Dict[str, Any]:
    result = {"slug": state["slug"], "archived": [], "dry_run_candidates": [], "skipped": [], "failed": []}

    def collect(current: Dict[str, Any]):
        if respect_toggle and not _auto_archive_enabled(current):
            return {}, []
        caller = caller_conv_id
        if respect_toggle and not include_self:
            caller = current.get("archive_protected_conv_id") or caller
        return _collect_archivable_worker_entries(
            current, caller_conv_id=caller, include_self=include_self,
            force_retry=force_retry, include_active_on_terminal=include_active_on_terminal,
            superseded_only=superseded_only,
        )

    candidates, skipped = collect(state)
    result["skipped"].extend(skipped)
    for cid, initial in candidates.items():
        item = _archive_item(initial[-1])
        if dry_run:
            key = "skipped" if _protected_by_other_task(cid, sp) else "dry_run_candidates"
            result[key].append({**item, "reason": "other_task"} if key == "skipped" else item)
            continue

        # Hold the state lock for one request so the candidate cannot become the
        # active worker or supervisor between verification and the remote write.
        with state_lock(sp) as locked:
            fresh = read_json(sp) if locked else None
            if not isinstance(fresh, dict) or fresh.get("slug") != state["slug"]:
                result["skipped"].append({**item, "reason": "state_unavailable"})
                continue
            eligible, now_skipped = collect(fresh)
            if cid not in eligible:
                skip = next((it for it in now_skipped if it["conv_id"] == cid), None)
                result["skipped"].append(skip or {**item, "reason": "state_changed"})
                continue
            if _protected_by_other_task(cid, sp):
                result["skipped"].append({**item, "reason": "other_task"})
                continue

            item = _archive_item(eligible[cid][-1])
            history = fresh.get("history") or []
            fresh["history"] = history
            terminal = fresh.get("status") in TERMINAL_STATUSES
            matches = [
                h for h in history
                if isinstance(h, dict) and h.get("conv_id") == cid and (terminal or h.get("status") != "active")
            ]
            if not matches:
                matches = [item.copy()]
                history.extend(matches)
            try:
                _update_worker_annotations(api_fn, cid, {"pinned": False, "archived": True})
            except Exception as exc:
                error = redact_csrf(type(exc).__name__)
                attempts = max(_archive_attempts(h) for h in matches) + 1
                for h in matches:
                    h.update(archive_attempts=attempts, archive_error=error)
                result["failed"].append({**item, "error": error})
            else:
                completed = iso_utc()
                for h in matches:
                    h.update(archived=True, archived_utc=completed)
                    h.pop("archive_error", None)
                result["archived"].append(item)
            save_task_state(sp, fresh, sync_index=False)

    if result["archived"] and state.get("ledger_path"):
        try:
            append_ledger(Path(state["ledger_path"]), f"**ARCHIVE_WORKERS** archived_workers={len(result['archived'])}")
        except OSError:
            pass
    return result


def archive_task_workers(
    *, slug: Optional[str], workspace: Optional[str] = None, api_fn: ApiFn = call_conv_api,
    dry_run: bool = False, include_self: bool = False, force_retry: bool = True,
    caller_conv_id: Optional[str] = None, respect_toggle: bool = False,
) -> Dict[str, Any]:
    sp, state = load_task_state(slug, workspace)
    return _archive_workers_at_path(
        sp, state, api_fn=api_fn, dry_run=dry_run, include_self=include_self, force_retry=force_retry,
        caller_conv_id=_caller_id(caller_conv_id), respect_toggle=respect_toggle,
    )


def archive_completed_workers(
    *, slug: Optional[str] = None, all_tasks: bool = False, workspace: Optional[str] = None,
    api_fn: ApiFn = call_conv_api, dry_run: bool = False, include_self: bool = False,
    caller_conv_id: Optional[str] = None,
) -> Dict[str, Any]:
    options = dict(api_fn=api_fn, dry_run=dry_run, include_self=include_self,
                   caller_conv_id=_caller_id(caller_conv_id), force_retry=True)
    if slug:
        items = [archive_task_workers(slug=slug, workspace=workspace, **options)]
    else:
        resolved = None
        if not all_tasks:
            try:
                resolved = resolve_state_path(None, workspace)
            except (OSError, KeyError, TypeError, ValueError):
                pass
        resolved_state = read_json(resolved) if resolved else None
        if isinstance(resolved_state, dict) and resolved_state.get("slug"):
            items = [_archive_workers_at_path(resolved, resolved_state, **options)]
        else:
            index = load_index().get("by_slug") or {}
            paths = [Path(item["state_path"]) for item in index.values()
                     if isinstance(item, dict) and isinstance(item.get("state_path"), str) and item["state_path"]]
            paths.extend((Path(workspace or Path.cwd()).resolve() / ".agent-tasks").glob("*/iterate_state.json"))
            paths.extend(DEFAULT_FALLBACK_TASKS_DIR.glob("*/iterate_state.json"))
            items = []
            seen = set()
            for sp in paths:
                try:
                    key = os.path.normcase(str(sp.resolve()))
                    if key in seen:
                        continue
                    seen.add(key)
                    state = read_json(sp)
                    if isinstance(state, dict) and isinstance(state.get("slug"), str):
                        items.append(_archive_workers_at_path(sp, state, **options))
                except (OSError, RuntimeError, TypeError, ValueError):
                    continue
    return {
        "tasks": [item["slug"] for item in items],
        "archived_count": sum(len(item["archived"]) for item in items),
        "skipped_count": sum(len(item["skipped"]) for item in items),
        "failed_count": sum(len(item["failed"]) for item in items),
        "dry_run": dry_run,
        "items": items,
    }


def _mark_stopped(state: Dict[str, Any], reason: str) -> None:
    now_s = iso_utc()
    state.update(status="stopped", stop_requested=True, stopped_utc=now_s, stop_reason=reason)
    for entry in state.get("history") or []:
        if entry.get("status") == "active":
            entry.update(status="stopped", ended_utc=now_s)


def _prepare_terminal_archives(
    sp: Path, state: Dict[str, Any], caller: str, include_self: bool,
) -> None:
    state.pop("archive_protected_conv_id", None)
    if not include_self and caller:
        as_caller, _ = _collect_archivable_worker_entries(state, include_self=True, force_retry=True)
        if caller in as_caller:
            state["archive_protected_conv_id"] = caller
    # Persist the caller guard with the terminal state before any remote unpin.
    save_task_state(sp, state)


def _unpin_terminal_worker(sp: Path, state: Dict[str, Any], api_fn: Optional[ApiFn]) -> None:
    if api_fn is not None:
        cid = state.get("archive_protected_conv_id") if _auto_archive_enabled(state) else state.get("active_conv_id")
        _unpin_worker(sp, state, cid, api_fn)


def _finish_terminal_archives(
    sp: Path, state: Dict[str, Any], caller: str, include_self: bool, api_fn: Optional[ApiFn],
) -> Dict[str, Any]:
    if api_fn is None or not _auto_archive_enabled(state):
        return state
    result = _archive_workers_at_path(
        sp, state, api_fn=api_fn, caller_conv_id=caller, include_self=include_self, respect_toggle=True,
    )
    fresh = read_json(sp)
    return {**(fresh if isinstance(fresh, dict) else state), "archived_workers": len(result["archived"])}


def _run_cleanup_cmds(state: Dict[str, Any], trigger: str, workspace: Optional[str] = None) -> List[Dict[str, Any]]:
    results = []
    for cmd in state.get("on_cleanup_cmds") or []:
        env = dict(os.environ)
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        safe_cmd = redact_csrf(str(cmd))
        try:
            if safe_cmd != cmd:
                raise ValueError("Cleanup command contains a credential")
            res = subprocess.run(
                cmd, shell=True, cwd=_task_workspace(state, workspace), capture_output=True,
                text=True, timeout=60, errors="replace", env=env,
            )
            rc, snippet = res.returncode, res.stderr or res.stdout
        except subprocess.TimeoutExpired:
            rc, snippet = 124, "Cleanup command timed out"
        except Exception as exc:
            rc, snippet = 126, type(exc).__name__
        snippet = " ".join(redact_csrf(snippet or "").split())[-240:]
        results.append({"cmd": safe_cmd, "trigger": trigger, "exit_code": rc, "utc": iso_utc(), "snippet": snippet})
        try:
            append_ledger(Path(state["ledger_path"]), f"**CLEANUP_CMD** {trigger} exit={rc} | {snippet}")
        except OSError:
            pass
    if results:
        state["last_cleanup_results"] = (list(state.get("last_cleanup_results") or []) + results)[-20:]
    return results


def _pause_for_budget(
    sp: Path, state: Dict[str, Any], reason: str, *, api_fn: Optional[ApiFn] = None,
) -> Dict[str, Any]:
    if state.get("status") in ("done", "exhausted", "stopped"):
        return state
    already_paused = state.get("status") == "budget_paused" and state.get("budget_reason") == reason
    state.update(status="budget_paused", budget_reason=reason, wait_lease_until_utc=None, wait_reason="")
    if not already_paused:
        _run_cleanup_cmds(state, "budget_paused")
    save_task_state(sp, state)
    if not already_paused:
        append_ledger(Path(state["ledger_path"]), f"**BUDGET_PAUSED**: {reason}")
    if api_fn is not None:
        _unpin_worker(sp, state, state.get("active_conv_id"), api_fn)
    return state


def pause_for_budget(
    slug: Optional[str], reason: str, workspace: Optional[str] = None, *,
    expected_state: Optional[Dict[str, Any]] = None, api_fn: Optional[ApiFn] = None,
) -> Dict[str, Any]:
    with _task_transaction(slug, workspace, allow_superseded=True) as (sp, state):
        if expected_state is not None and state != expected_state:
            raise TaskChangedError("State changed before budget pause.")
        _pause_for_budget(sp, state, reason, api_fn=api_fn)
    if api_fn is not None and state.get("status") == "budget_paused":
        _archive_workers_at_path(sp, state, api_fn=api_fn, respect_toggle=True, superseded_only=True)
        return read_json(sp, default=state)
    return state


def _assert_supervisor_role(state: Dict[str, Any], action: str, caller_conv_id: Optional[str] = None) -> None:
    if state.get("mode") != "supervisor":
        return
    cid = (caller_conv_id if caller_conv_id is not None else os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip()
    active_worker = (state.get("active_conv_id") or "").strip()
    sup = (state.get("supervisor_conv_id") or "").strip()
    if cid and active_worker and cid == active_worker and cid != sup:
        raise PermissionError(
            f"Supervisor-only action '{action}' blocked from active worker conv {cid[:8]}. "
            "Worker must call submit-review instead."
        )


def _write_initial_docs(task_dir: Path, state: Dict[str, Any]) -> None:
    ledger = Path(state["ledger_path"])
    if not ledger.exists():
        lines = [
            f"# 自迭代实验总账（Append-Only）: {state['title']}",
            "",
            f"- **Slug**: `{state['slug']}` | **Mode**: `{state['mode']}` | **Created**: `{state['created_utc']}`",
            f"- **Goal**: {state['goal']}",
            f"- **Acceptance**: {state.get('acceptance_criteria') or '（待补全）'}",
            "",
            "## 迭代记录（假设 → 指标增量 → 结论）",
        ]
        ledger.write_text(redact_csrf("\n".join(lines) + "\n"), encoding="utf-8")

    handoff = Path(state["handoff_path"])
    if not handoff.exists():
        constraints_md = "\n".join(f"- {c}" for c in (state.get("hard_constraints") or ["（无额外硬约束）"]))
        frozen_md = "\n".join(f"- `{p}` (`{h[:12]}`)" for p, h in (state.get("frozen_files") or {}).items()) or "- （无冻结文件）"
        cleanup_md = "\n".join(f"- [ ] {c}" for c in (state.get("cleanup_checklist") or ["确认后台进程/云端算力已释放"]))
        handoff.write_text(
            redact_csrf("\n".join([
                f"# 自迭代交接单: {state['title']}",
                "",
                f"- **Slug**: `{state['slug']}` | **Mode**: `{state['mode']}` | **Status**: `{state['status']}`",
                f"- **Goal**: {state['goal']}",
                f"- **Acceptance Criteria**: {state.get('acceptance_criteria') or '（由用户确认）'}",
                "",
                "## 硬约束（不可违背）",
                constraints_md,
                "",
                "## 冻结防篡改文件（SHA-256）",
                frozen_md,
                "",
                "## 结案前必核清理清单",
                cleanup_md,
                "",
                "## 当前断点与下一步",
                f"- **Phase**: `{state['phase']}`",
                f"- **Next Step**: {state.get('initial_next_step') or '制定首轮假设并执行基线实测'}",
                "",
            ])),
            encoding="utf-8",
        )


def init_task(
    *,
    slug: str,
    goal: str,
    title: Optional[str] = None,
    acceptance: str = "",
    constraints: Optional[List[str]] = None,
    freeze_files: Optional[List[str]] = None,
    watch_dirs: Optional[List[str]] = None,
    cleanup_items: Optional[List[str]] = None,
    mode: str = "supervisor",
    model: str = "pro",
    phase: str = "phase1_baseline",
    next_step: str = "读取交接单，建立首轮基线与可量化假设后开跑",
    workspace: Optional[str] = None,
    project_id: Optional[str] = None,
    supervisor_conv_id: Optional[str] = None,
    thresholds_override: Optional[Dict[str, Any]] = None,
    no_auto_archive: bool = False,
    spawn_worker: bool = True,
    verify_cmd: str = "",
    goal_dir: str = "",
    on_cleanup_cmds: Optional[List[str]] = None,
    watchdog_disabled: bool = False,
    api_fn: ApiFn = call_conv_api,
) -> Dict[str, Any]:
    if goal_dir not in ("", "higher", "lower"):
        raise ValueError("goal_dir must be higher or lower")
    if redact_csrf(verify_cmd) != verify_cmd:
        raise ValueError("verify_cmd contains a credential")
    if any(redact_csrf(cmd) != cmd for cmd in on_cleanup_cmds or []):
        raise ValueError("Cleanup command contains a credential")
    clean_slug = slugify(slug)
    task_dir = resolve_task_dir(clean_slug, workspace=workspace)
    task_dir.mkdir(parents=True, exist_ok=True)
    stop_sentinel = task_dir / "STOP_ITERATE"

    frozen_map: Dict[str, str] = {}
    for raw in freeze_files or []:
        p = (Path(workspace or ".") / raw).resolve()
        full, _ = sha256_file(p)
        if full == "MISSING":
            raise FileNotFoundError(f"Freeze target does not exist: {p}")
        frozen_map[str(p)] = full

    th = dict(DEFAULT_THRESHOLDS)
    for k, v in (thresholds_override or {}).items():
        if v is not None and k in th:
            th[k] = v

    if no_auto_archive:
        th["auto_archive_completed"] = False

    now = utc_now()
    deadline = now + dt.timedelta(hours=float(th["max_hours"]))
    cur_conv = (supervisor_conv_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip() or None
    proj_id = (project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")).strip() or None

    sp = task_dir / "iterate_state.json"
    state: Dict[str, Any] = {
        "schema": 1,
        "slug": clean_slug,
        "title": title or clean_slug,
        "mode": mode,
        "status": "running",
        "goal": goal,
        "workspace": str(Path(workspace).resolve() if workspace else Path.cwd().resolve()),
        "verify_cmd": verify_cmd,
        "goal_dir": goal_dir,
        "best_score": None,
        "rounds_since_best": 0,
        "cumulative_tokens": 0,
        "last_state_hash": "",
        "budget_reason": "",
        "last_verify": None,
        "snapshots": [],
        "acceptance_criteria": acceptance,
        "hard_constraints": list(constraints or []),
        "frozen_files": frozen_map,
        "watch_dirs": [str((Path(workspace or ".") / w).resolve()) for w in (watch_dirs or [])],
        "cleanup_checklist": list(cleanup_items or []),
        "project_id": proj_id,
        "model": model,
        "supervisor_conv_id": cur_conv if mode == "supervisor" else None,
        "active_conv_id": None if mode == "supervisor" else cur_conv,
        "generation": 0 if mode == "supervisor" else 1,
        "phase": phase,
        "iteration": "R1",
        "initial_next_step": next_step,
        "goal_achieved": False,
        "path_exhausted": False,
        "stop_requested": False,
        "created_utc": iso_utc(now),
        "updated_utc": iso_utc(now),
        "deadline_utc": iso_utc(deadline),
        "last_heartbeat_utc": iso_utc(now),
        "last_recovery_utc": None,
        "wait_lease_until_utc": None,
        "wait_signals": {},
        "wait_early_done_utc": None,
        "wait_early_done_reason": "",
        "watchdog_disabled": watchdog_disabled,
        "watchdog_disconnected_utc": "",
        "watchdog_disconnect_reason": "",
        "on_cleanup_cmds": list(on_cleanup_cmds or []),
        "last_cleanup_results": [],
        "wait_reason": "",
        "stop_nudge_count": 0,
        "stagnation_streak": 0,
        "pivot_required": False,
        "pivot_reason": "",
        "best_metric": "",
        "pending_review": None,
        "directives": [],
        "rounds": [],
        "pivots": [],
        "history": [],
        "thresholds": th,
        "task_dir": str(task_dir.resolve()),
        "state_path": str(sp.resolve()),
        "handoff_path": str((task_dir / "handoff.md").resolve()),
        "ledger_path": str((task_dir / "iteration_ledger.md").resolve()),
        "watchdog_log": str((task_dir / "watchdog.log").resolve()),
        "watchdog_pid_path": str((task_dir / "watchdog.pid").resolve()),
        "stop_sentinel": str(stop_sentinel.resolve()),
    }
    if mode == "single" and cur_conv:
        state["history"].append({"gen": 1, "conv_id": cur_conv, "status": "active", "utc": iso_utc(now), "reason": "init_single"})

    with state_lock(sp) as locked:
        if not locked:
            raise TimeoutError(f"Task state is busy: {sp}")
        stop_sentinel.unlink(missing_ok=True)
        _write_initial_docs(task_dir, state)
        save_task_state(sp, state)
        append_ledger(Path(state["ledger_path"]), f"**INIT** mode=`{mode}` model=`{model}` max_h=`{th['max_hours']}` goal=`{goal[:120]}`")

    spawned = None
    if mode == "supervisor" and spawn_worker:
        spawned = handoff_worker(
            slug=clean_slug,
            reason="supervisor_init_gen1",
            next_step=next_step,
            phase=phase,
            workspace=workspace,
            api_fn=api_fn,
        )
    return {"state_path": str(sp), "slug": clean_slug, "mode": mode, "spawned": spawned}


def record_heartbeat(
    *,
    slug: Optional[str],
    phase: Optional[str] = None,
    iteration: Optional[str] = None,
    note: Optional[str] = None,
    wait_sec: Optional[int] = None,
    wait_reason: str = "",
    wait_done_file: Optional[str] = None,
    wait_log_file: Optional[str] = None,
    wait_log_pattern: str = "",
    wait_pid: Optional[int] = None,
    conv_id: Optional[str] = None,
    workspace: Optional[str] = None,
) -> Dict[str, Any]:
    with _task_transaction(slug, workspace) as (sp, state):
        now = utc_now()
        state["last_heartbeat_utc"] = iso_utc(now)
        state["stop_nudge_count"] = 0
        if phase:
            state["phase"] = phase
        if iteration:
            state["iteration"] = iteration
        if conv_id:
            state["active_conv_id"] = conv_id

        state.update(wait_signals={}, wait_early_done_utc=None, wait_early_done_reason="")
        if wait_sec is not None and wait_sec > 0:
            ws = _task_workspace(state, workspace)
            grace = int(state.get("thresholds", {}).get("wait_grace_sec", 180))
            state["wait_lease_until_utc"] = iso_utc(now + dt.timedelta(seconds=int(wait_sec) + grace))
            state["wait_reason"] = wait_reason or state.get("phase", "waiting")
            signals: Dict[str, Any] = {"started_utc": now.isoformat()}
            if wait_done_file:
                p = (ws / wait_done_file).resolve()
                signals["done_file"] = str(p)
                try:
                    signals["done_file_baseline_mtime"] = p.stat().st_mtime
                except FileNotFoundError:
                    pass
            if wait_log_file and wait_log_pattern:
                p = (ws / wait_log_file).resolve()
                signals.update(log_file=str(p), log_pattern=wait_log_pattern, log_offset=p.stat().st_size if p.is_file() else 0)
            if wait_pid is not None and int(wait_pid) > 0:
                signals["pid"] = int(wait_pid)
            state["wait_signals"] = signals
        else:
            state.update(wait_lease_until_utc=None, wait_reason="")

        save_task_state(sp, state)
        if note:
            lease_tag = f" [wait_lease={wait_sec}s]" if (wait_sec and wait_sec > 0) else ""
            append_ledger(Path(state["ledger_path"]), f"heartbeat ({state['phase']}){lease_tag}: {note}")
        return state


def _git(workspace: Path, *args: str, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    git_env = dict(os.environ if env is None else env)
    git_env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
    git_env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(
        ["git", "-C", str(workspace), *args], capture_output=True, timeout=30, env=git_env,
    )


def _git_head(workspace: Path) -> str:
    try:
        result = _git(workspace, "rev-parse", "--verify", "HEAD")
    except FileNotFoundError:
        return ""
    return result.stdout.decode("ascii").strip() if result.returncode == 0 else ""


def _compute_workspace_state_hash(workspace: Path) -> str:
    head = _git_head(workspace)
    if not head:
        return ""
    status = _git(workspace, "status", "--porcelain")
    return hashlib.sha256(head.encode("ascii") + b"\n" + status.stdout).hexdigest()[:12] if status.returncode == 0 else ""


def log_round(
    *,
    slug: Optional[str],
    round_id: str,
    hypothesis: str,
    metric: str,
    delta: Optional[str] = None,
    evidence: str = "",
    next_action: str = "",
    error_sig: str = "",
    workspace: Optional[str] = None,
    score: Optional[float] = None,
    goal_dir: Optional[str] = None,
    state_hash: str = "",
    auto_git_hash: bool = False,
) -> Dict[str, Any]:
    if delta is not None and delta not in ("improved", "flat", "regressed", "error"):
        raise ValueError(f"Invalid delta={delta!r}; expected improved|flat|regressed|error")
    if score is not None and not math.isfinite(score):
        raise ValueError("--score must be finite")
    if goal_dir not in (None, "", "higher", "lower"):
        raise ValueError("goal_dir must be higher or lower")

    with _task_transaction(slug, workspace) as (sp, state):
        rounds = state.setdefault("rounds", [])
        direction = goal_dir or state.get("goal_dir") or ""
        best = state.get("best_score")
        refreshed = False
        eff_delta = delta
        if score is not None and direction in ("higher", "lower"):
            gain = (score - best) if best is not None else 0.0
            refreshed = best is None or (gain if direction == "higher" else -gain) > 1e-9
            if refreshed:
                eff_delta = "improved" if best is not None else delta or "improved"
                state.update(best_score=score, best_metric=f"{round_id}: {metric} ({score})")
            elif delta != "error":
                previous = rounds[-1].get("score") if rounds else None
                tied = abs(gain) <= 1e-9 or (previous is not None and abs(score - previous) <= 1e-9)
                eff_delta = "flat" if tied else "regressed"
        else:
            if delta is None:
                raise ValueError("Pass --delta or pass --score with --goal-dir (on init or log-round).")
            refreshed = delta == "improved"
            if refreshed:
                state["best_metric"] = f"{round_id}: {metric}"

        if auto_git_hash and not state_hash:
            state_hash = _compute_workspace_state_hash(_task_workspace(state, workspace))
        previous_hash = state.get("last_state_hash") or ""
        now_s = iso_utc()
        entry = {
            "round": round_id,
            "utc": now_s,
            "generation": int(state.get("generation", 1)),
            "phase": state.get("phase", ""),
            "hypothesis": hypothesis,
            "metric": metric,
            "delta": eff_delta,
            "score": score,
            "state_hash": state_hash,
            "evidence": evidence,
            "next_action": next_action,
            "error_sig": error_sig.strip(),
        }
        rounds.append(entry)
        state.update(iteration=round_id, last_heartbeat_utc=now_s, stop_nudge_count=0,
                     last_state_hash=state_hash)
        if refreshed:
            state.update(stagnation_streak=0, rounds_since_best=0, pivot_required=False, pivot_reason="")
        else:
            streak = int(state.get("stagnation_streak", 0)) + 1
            since_best = int(state.get("rounds_since_best", state.get("stagnation_streak", 0))) + 1
            state.update(stagnation_streak=streak, rounds_since_best=since_best)

        th = state.get("thresholds") or {}
        limit = int(th.get("stagnation_limit", DEFAULT_THRESHOLDS["stagnation_limit"]))
        best_limit = int(th.get("no_new_best_limit", DEFAULT_THRESHOLDS["no_new_best_limit"]))
        reasons: List[str] = []
        if state["stagnation_streak"] >= limit:
            reasons.append(f"连续 {state['stagnation_streak']} 轮无实质提升（阈值 {limit}）")
        if state["rounds_since_best"] >= best_limit:
            reasons.append(f"连续 {state['rounds_since_best']} 轮未刷新历史最佳（阈值 {best_limit}）")
        recent_sigs = [r["error_sig"] for r in rounds[-3:] if r.get("error_sig")]
        repeated = next((sig for sig in recent_sigs if recent_sigs.count(sig) >= 2), None)
        if repeated:
            reasons.append(f"重复命中同类报错 `{repeated}`")
        if state_hash and state_hash == previous_hash and not refreshed:
            reasons.append(f"Same-SHA 原地踏步（{state_hash}）")
        if reasons:
            state.update(pivot_required=True, pivot_reason="；".join(reasons))

        save_task_state(sp, state)
        piv_tag = " **[PIVOT_REQUIRED]**" if state["pivot_required"] else ""
        append_ledger(
            Path(state["ledger_path"]),
            f"**Round {round_id}** (`{eff_delta}`){piv_tag} | 假设: {hypothesis[:90]} | 指标: {metric[:90]} | 证据: {evidence[:80]} | 下步: {next_action[:80]}",
        )
        return state


def clear_pivot(
    *,
    slug: Optional[str],
    new_direction: str,
    consulted: str = "",
    workspace: Optional[str] = None,
) -> Dict[str, Any]:
    with _task_transaction(slug, workspace) as (sp, state):
        state["pivot_required"] = False
        state["pivot_reason"] = ""
        state["stagnation_streak"] = 0
        state["rounds_since_best"] = 0
        state["last_heartbeat_utc"] = iso_utc()
        state.setdefault("pivots", []).append({
            "utc": iso_utc(),
            "generation": int(state.get("generation", 1)),
            "new_direction": new_direction,
            "consulted": consulted,
        })
        save_task_state(sp, state)
        append_ledger(
            Path(state["ledger_path"]),
            f"**PIVOT_CLEARED** | 新路线: {new_direction[:120]} | 智囊/依据: {consulted[:80]}",
        )
        return state


def _update_handoff_snapshot(state: Dict[str, Any], workspace: Path, now_s: str) -> None:
    try:
        status = _git(workspace, "status", "--short")
        status_lines = status.stdout.decode("utf-8", errors="replace").splitlines()[:15]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        status_lines = []
    begin = "<!-- AUTO_SNAPSHOT:BEGIN -->"
    end = "<!-- AUTO_SNAPSHOT:END -->"
    lines = [
        begin, f"## 交棒现场（{now_s}）",
        f"- Gen {state.get('generation', 0)} | phase={state.get('phase', '')} | cumulative_tokens={state.get('cumulative_tokens', 0)}",
        f"- best_metric={state.get('best_metric') or 'n/a'} | best_score={state.get('best_score')}",
    ]
    for r in (state.get("rounds") or [])[-3:]:
        lines.append(f"- {r.get('round')}: {r.get('delta')} | {r.get('metric', '')} | 下一步 {r.get('next_action', '')}")
    lines.extend(["", "```text", *status_lines, "```", end])
    handoff = Path(state["handoff_path"])
    original = handoff.read_text(encoding="utf-8") if handoff.is_file() else ""
    block = redact_csrf("\n".join(lines))
    pattern = re.escape(begin) + r".*?" + re.escape(end)
    if re.search(pattern, original, flags=re.DOTALL):
        updated = re.sub(pattern, lambda _: block, original, count=1, flags=re.DOTALL)
    else:
        updated = "\n\n".join(part for part in (original.rstrip(), block) if part) + "\n"
    handoff.write_text(updated, encoding="utf-8")


def handoff_worker(
    *,
    slug: Optional[str],
    reason: str,
    next_step: str,
    phase: Optional[str] = None,
    iteration: Optional[str] = None,
    feedback: Optional[str] = None,
    workspace: Optional[str] = None,
    api_fn: ApiFn = call_conv_api,
    brain_root: Optional[Path] = None,
    expected_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    try:
        with _task_transaction(slug, workspace, allow_superseded=expected_state is not None) as (sp, state):
            if expected_state is not None and state != expected_state:
                raise TaskChangedError("State changed before recovery spawn.")
            if state.get("status") in ("done", "exhausted", "stopped"):
                raise RuntimeError(f"Cannot handoff task in terminal status={state['status']!r}")

            cur_gen = int(state.get("generation", 0))
            old_id = state.get("active_conv_id")
            sup_id = state.get("supervisor_conv_id")
            history = state.setdefault("history", [])
            if old_id:
                old = next((h for h in reversed(history) if h.get("conv_id") == old_id and h.get("status") == "active"), None)
                if old is None:
                    old = {"gen": cur_gen, "conv_id": old_id, "status": "active"}
                    history.append(old)
                accounted = int(old.get("tokens", 0))
                measured = int(inspect_worker_transcript(old_id, brain_root=brain_root).get("total_tokens", 0))
                old["tokens"] = max(accounted, measured)
                state["cumulative_tokens"] = int(state.get("cumulative_tokens", 0)) + old["tokens"] - accounted

            breason = check_budget_exceeded(state, for_handoff=True)
            if breason or state.get("status") == "budget_paused":
                breason = breason or state.get("budget_reason") or "budget_paused"
                _pause_for_budget(sp, state, breason, api_fn=api_fn)
                raise BudgetExceededError(f"Budget exceeded before handoff: {breason}")

            if phase:
                state["phase"] = phase
            if iteration:
                state["iteration"] = iteration
            now_s = iso_utc()
            _update_handoff_snapshot(state, _task_workspace(state, workspace), now_s)
            next_gen = cur_gen + 1
            prompt = build_worker_prompt(state, next_gen, reason, next_step, CLI_ENTRYPOINT, feedback=feedback)
            payload: Dict[str, Any] = {
                "title": f"{state['title']} [Gen {next_gen}]",
                "model": state.get("model", "pro"),
                "tags": ["auto-iterate", state["slug"], f"gen-{next_gen}"],
                "prompt": [{"text": prompt}],
            }
            if state.get("project_id"):
                payload["projectId"] = state["project_id"]
            created = api_fn("CreateConversation", payload)
            new_id = created["conversation"]["id"]
            if not new_id or new_id in (old_id, sup_id) or any(h.get("conv_id") == new_id for h in history):
                raise RuntimeError("CreateConversation did not return a fresh worker ID.")

            if old_id:
                old.update(status=f"superseded_{reason}", ended_utc=now_s)
            history.append({
                "gen": next_gen, "conv_id": new_id, "status": "active",
                "utc": now_s, "reason": reason,
            })
            state.update(
                active_conv_id=new_id, generation=next_gen, status="running", budget_reason="",
                last_heartbeat_utc=now_s, wait_lease_until_utc=None, wait_reason="", stop_nudge_count=0,
                wait_signals={}, wait_early_done_utc=None, wait_early_done_reason="",
            )
            if reason.startswith("watchdog"):
                state["last_recovery_utc"] = now_s
            save_task_state(sp, state)
            append_ledger(
                Path(state["ledger_path"]),
                f"**Gen {cur_gen} -> Gen {next_gen} (`{new_id}`)** | reason=`{reason}` | next=`{next_step[:140]}`",
            )

            if new_id != sup_id:
                try:
                    _update_worker_annotations(api_fn, new_id, {
                        "pinned": True, "archived": False, "title": payload["title"],
                    })
                except Exception:
                    pass
            if old_id and old_id != new_id and not _auto_archive_enabled(state):
                _unpin_worker(sp, state, old_id, api_fn)

    except BudgetExceededError:
        if state.get("status") == "budget_paused":
            _archive_workers_at_path(sp, state, api_fn=api_fn, respect_toggle=True, superseded_only=True)
        raise

    archives = _archive_workers_at_path(
        sp, state, api_fn=api_fn, include_self=True, respect_toggle=True, superseded_only=True,
    )
    run_state = "UNKNOWN"
    try:
        chk = api_fn("GetConversation", {"conversationId": new_id})
        run_state = chk.get("state", {}).get("runState", "UNKNOWN")
    except Exception:
        pass
    return {"new_id": new_id, "gen": next_gen, "runState": run_state,
            "archived_ids": [item["conv_id"] for item in archives["archived"]]}


def _run_verify(cmd: str, workspace: Path, timeout: float) -> Dict[str, Any]:
    env = dict(os.environ)
    env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
    try:
        result = subprocess.run(
            cmd, shell=True, cwd=workspace, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
        rc, stdout, stderr = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as exc:
        rc, stdout = 124, exc.stdout
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        stderr = f"{stderr or ''}\nTimeout after {timeout:g}s"
    except OSError as exc:
        rc, stdout, stderr = 126, "", str(exc)

    def tail(value: Any) -> str:
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
        return redact_csrf(text)[-2000:]

    return {
        "cmd": redact_csrf(cmd), "exit_code": rc, "passed": rc == 0,
        "stdout_tail": tail(stdout), "stderr_tail": tail(stderr), "utc": iso_utc(),
    }


def submit_review(
    *,
    slug: Optional[str],
    verdict: str,
    summary: str,
    evidence: str,
    workspace: Optional[str] = None,
) -> Dict[str, Any]:
    if verdict not in ("candidate_done", "candidate_exhausted"):
        raise ValueError("verdict must be candidate_done or candidate_exhausted")
    with _task_transaction(slug, workspace) as (sp, state):
        if state.get("status") in ("done", "exhausted", "stopped"):
            raise RuntimeError(f"Cannot submit review in terminal status={state['status']!r}")
        frozen = state.get("frozen_files") or {}
        drifts = verify_frozen_files(frozen)
        if drifts:
            raise RuntimeError(f"Frozen file integrity check FAILED: {drifts}")

        verify = None
        cmd = state.get("verify_cmd")
        if verdict == "candidate_done" and cmd:
            if redact_csrf(cmd) != cmd:
                raise ValueError("verify_cmd contains a credential")
            th = state.get("thresholds") or {}
            timeout = float(th.get("verify_timeout_sec", DEFAULT_THRESHOLDS["verify_timeout_sec"]))
            verify = _run_verify(cmd, _task_workspace(state, workspace), timeout)
            state["last_verify"] = verify
            append_ledger(
                Path(state["ledger_path"]),
                f"**VERIFY_CMD** {'PASS' if verify['passed'] else 'FAILED'} (exit={verify['exit_code']})",
            )
            if not verify["passed"]:
                if state.get("status") == "pending_review":
                    state.update(status="budget_paused" if state.get("budget_reason") else "running",
                                 pending_review=None)
                save_task_state(sp, state)
                detail = (verify["stderr_tail"] or verify["stdout_tail"]).strip()
                raise RuntimeError(f"Deterministic verify_cmd FAILED (exit={verify['exit_code']}): {detail}")
            drifts = verify_frozen_files(frozen)
            if drifts:
                save_task_state(sp, state)
                raise RuntimeError(f"Frozen file integrity check FAILED after verify_cmd: {drifts}")

        now = utc_now()
        now_s = iso_utc(now)
        state.update(
            status="pending_review", wait_lease_until_utc=None, wait_reason="",
            stop_nudge_count=0, last_heartbeat_utc=now_s,
            pending_review={
                "verdict": verdict, "summary": summary, "evidence": evidence, "submitted_utc": now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "submitted_gen": int(state.get("generation", 1)),
                "submitted_conv_id": state.get("active_conv_id"),
            },
        )
        if verify:
            state["pending_review"]["verify_result"] = verify
        save_task_state(sp, state)
        append_ledger(
            Path(state["ledger_path"]),
            f"**SUBMIT_REVIEW** (`{verdict}`, Gen {state['generation']}) | 摘要: {summary[:120]} | 证据: {evidence[:100]}",
        )
        return state


def approve_review(
    *,
    slug: Optional[str],
    verdict: str,
    summary: str,
    cleanup_verified: str = "",
    caller_conv_id: Optional[str] = None,
    workspace: Optional[str] = None,
    api_fn: Optional[ApiFn] = None,
    include_self: bool = False,
) -> Dict[str, Any]:
    if verdict not in ("done", "exhausted"):
        raise ValueError("verdict must be done or exhausted")
    caller = _caller_id(caller_conv_id)
    with _task_transaction(slug, workspace) as (sp, state):
        _assert_supervisor_role(state, "approve", caller_conv_id=caller_conv_id)

        drifts = verify_frozen_files(state.get("frozen_files") or {})
        if drifts:
            raise RuntimeError(f"Cannot approve: frozen file tampered: {drifts}")
        if state.get("cleanup_checklist") and not cleanup_verified.strip():
            raise ValueError("cleanup_checklist is non-empty; pass --cleanup-verified confirming resource cleanup.")

        now_s = iso_utc()
        state["status"] = verdict
        state["goal_achieved"] = verdict == "done"
        state["path_exhausted"] = verdict == "exhausted"
        state["completed_utc"] = now_s
        state["final_summary"] = summary
        state["cleanup_verified"] = cleanup_verified
        state["pending_review"] = None
        for h in state.get("history", []):
            if h.get("status") == "active":
                h["status"] = f"completed_{verdict}"
                h["ended_utc"] = now_s

        _prepare_terminal_archives(sp, state, caller, include_self)
        if _run_cleanup_cmds(state, f"approve_{verdict}", workspace):
            save_task_state(sp, state, sync_index=False)
        _unpin_terminal_worker(sp, state, api_fn)
        tag = "GOAL_ACHIEVED" if verdict == "done" else "PATH_EXHAUSTED_APPROVED"
        append_ledger(
            Path(state["ledger_path"]),
            f"**{tag}**: {summary} | cleanup=`{cleanup_verified or 'n/a'}`",
        )
    return _finish_terminal_archives(sp, state, caller, include_self, api_fn)


def reject_review(
    *,
    slug: Optional[str],
    feedback: str,
    next_step: str,
    spawn_next: bool = True,
    reset_stagnation: bool = False,
    caller_conv_id: Optional[str] = None,
    workspace: Optional[str] = None,
    api_fn: ApiFn = call_conv_api,
) -> Dict[str, Any]:
    with _task_transaction(slug, workspace) as (sp, state):
        _assert_supervisor_role(state, "reject", caller_conv_id=caller_conv_id)

        state["pending_review"] = None
        budget_reason = state.get("budget_reason") or check_budget_exceeded(state)
        if budget_reason:
            state.update(status="budget_paused", budget_reason=budget_reason, wait_lease_until_utc=None, wait_reason="")
        else:
            state["status"] = "running"
        if reset_stagnation:
            state["stagnation_streak"] = 0
            state["rounds_since_best"] = 0
            state["pivot_required"] = False
            state["pivot_reason"] = ""
        save_task_state(sp, state)

        handoff_p = Path(state["handoff_path"])
        with handoff_p.open("a", encoding="utf-8") as fh:
            fh.write(redact_csrf(f"\n## 总管打回返修意见 ({iso_utc()})\n- 缺口与要求：{feedback}\n- 下一步：{next_step}\n"))
        append_ledger(Path(state["ledger_path"]), f"**SUPERVISOR_REJECTED** | 意见: {feedback[:130]} | 下步: {next_step[:100]}")

    spawned = None
    if spawn_next:
        spawned = handoff_worker(
            slug=state["slug"],
            reason="supervisor_review_rejected",
            next_step=next_step,
            feedback=feedback,
            workspace=workspace,
            api_fn=api_fn,
        )
    return {"state": state, "spawned": spawned}


def steer_task(
    *,
    slug: Optional[str],
    directive: str,
    handoff_now: bool = False,
    next_step: Optional[str] = None,
    workspace: Optional[str] = None,
    api_fn: ApiFn = call_conv_api,
) -> Dict[str, Any]:
    with _task_transaction(slug, workspace) as (sp, state):
        now_s = iso_utc()
        state.setdefault("directives", []).append({"utc": now_s, "text": directive})
        save_task_state(sp, state)

        with Path(state["handoff_path"]).open("a", encoding="utf-8") as fh:
            fh.write(redact_csrf(f"\n## 中途纠偏指令 ({now_s})\n- {directive}\n"))
        append_ledger(Path(state["ledger_path"]), f"**STEER**: {directive[:160]}")

    spawned = None
    if handoff_now and state.get("status") in ("running", "pending_review"):
        spawned = handoff_worker(
            slug=state["slug"],
            reason="supervisor_steer",
            next_step=next_step or f"立即按最新纠偏指令执行：{directive}",
            workspace=workspace,
            api_fn=api_fn,
        )
    return {"state": state, "spawned": spawned}


def stop_task(
    *, slug: Optional[str], reason: str = "user_requested", workspace: Optional[str] = None,
    api_fn: Optional[ApiFn] = None, caller_conv_id: Optional[str] = None, include_self: bool = False,
) -> Dict[str, Any]:
    caller = _caller_id(caller_conv_id)
    with _task_transaction(slug, workspace, allow_superseded=True) as (sp, state):
        Path(state["stop_sentinel"]).write_text(redact_csrf(f"stopped_utc={iso_utc()}\nreason={reason}\n"), encoding="utf-8")
        _mark_stopped(state, reason)
        _prepare_terminal_archives(sp, state, caller, include_self)
        if _run_cleanup_cmds(state, "stop", workspace):
            save_task_state(sp, state, sync_index=False)
        _unpin_terminal_worker(sp, state, api_fn)
        append_ledger(Path(state["ledger_path"]), f"**STOPPED**: {reason}")
    return _finish_terminal_archives(sp, state, caller, include_self, api_fn)


def _git_checked(workspace: Path, *args: str, env: Optional[Dict[str, str]] = None) -> bytes:
    result = _git(workspace, *args, env=env)
    if result.returncode:
        detail = redact_csrf(result.stderr.decode("utf-8", errors="replace")).strip()
        raise RuntimeError(f"git {args[0]} failed: {detail}")
    return result.stdout


def _workspace_patch(workspace: Path) -> bytes:
    return _git_checked(workspace, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "HEAD", "--", ".")


def _check_patch_credential(patch: bytes) -> None:
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip().encode("utf-8")
    if token and token in patch:
        raise RuntimeError("Snapshot patch contains a credential.")


def save_snapshot(slug: Optional[str], label: str = "manual", workspace: Optional[str] = None) -> Dict[str, Any]:
    with _task_transaction(slug, workspace) as (sp, state):
        ws = _task_workspace(state, workspace)
        head = _git_head(ws)
        now = utc_now()
        label = redact_csrf(label)
        snapshot_id = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}_{slugify(label)}"
        folder = Path(state["task_dir"]) / "snapshots"
        patch_path = folder / f"{snapshot_id}.patch"
        status_lines = []
        if head:
            patch = _workspace_patch(ws)
            _check_patch_credential(patch)
            status_lines = redact_csrf(_git_checked(ws, "status", "--short").decode("utf-8", errors="replace")).splitlines()
            folder.mkdir(parents=True, exist_ok=True)
            patch_path.write_bytes(patch)
        meta = {
            "id": snapshot_id, "label": redact_csrf(label), "utc": iso_utc(now), "git_head": head,
            "status_lines": status_lines, "patch_path": str(patch_path) if head else "",
            "best_metric": state.get("best_metric", ""), "best_score": state.get("best_score"),
        }
        atomic_write_json(folder / f"{snapshot_id}.json", meta)
        state.setdefault("snapshots", []).append(meta)
        save_task_state(sp, state)
        append_ledger(Path(state["ledger_path"]), f"**SNAPSHOT_SAVED**: {snapshot_id}")
        return meta


def restore_snapshot(
    slug: Optional[str], snapshot_id: Optional[str] = None, workspace: Optional[str] = None,
) -> Dict[str, Any]:
    with _task_transaction(slug, workspace) as (_, state):
        snapshots = state.get("snapshots") or []
        snap = next((it for it in reversed(snapshots) if snapshot_id is None or it["id"] == snapshot_id), None)
        if not snap:
            raise FileNotFoundError(f"Snapshot not found: {snapshot_id or 'latest'}")
        if not snap["git_head"]:
            raise RuntimeError("This snapshot contains metadata only and has no Git patch to restore.")
        ws = _task_workspace(state, workspace)
        head = _git_head(ws)
        if head != snap["git_head"]:
            raise RuntimeError("Snapshot HEAD differs from workspace HEAD.")
        saved_patch = Path(snap["patch_path"])
        if not saved_patch.is_file():
            raise FileNotFoundError(f"Snapshot patch not found: {saved_patch}")
        _check_patch_credential(saved_patch.read_bytes())

        repo_root = Path(os.fsdecode(_git_checked(ws, "rev-parse", "--show-toplevel").rstrip(b"\r\n")))
        # Build both trees in an alternate index. Apply one checked transition to
        # the worktree, preserving the real index and avoiding a destructive reset.
        with tempfile.TemporaryDirectory(prefix="iterate-restore-") as temp:
            temp_dir = Path(temp)
            source_objects = os.fsdecode(_git_checked(
                repo_root, "rev-parse", "--path-format=absolute", "--git-path", "objects",
            ).rstrip(b"\r\n"))
            objects = temp_dir / "objects"
            objects.mkdir()
            env = {
                **os.environ, "GIT_INDEX_FILE": str(temp_dir / "index"),
                "GIT_OBJECT_DIRECTORY": str(objects), "GIT_ALTERNATE_OBJECT_DIRECTORIES": source_objects,
            }
            current_patch = temp_dir / "current.patch"
            current = _workspace_patch(ws)
            _check_patch_credential(current)
            current_patch.write_bytes(current)

            def patch_tree(patch_file: Path) -> str:
                _git_checked(repo_root, "read-tree", head, env=env)
                if patch_file.stat().st_size:
                    _git_checked(repo_root, "apply", "--cached", "--check", "--", str(patch_file), env=env)
                    _git_checked(repo_root, "apply", "--cached", "--", str(patch_file), env=env)
                return _git_checked(repo_root, "write-tree", env=env).decode("ascii").strip()

            before, after = patch_tree(current_patch), patch_tree(saved_patch)
            changed = _git_checked(
                repo_root, "diff", "--no-renames", "--name-only", "-z", before, after, "--", env=env,
            )
            frozen = {os.path.normcase(str(Path(p).resolve())) for p in (state.get("frozen_files") or {})}
            for name in changed.split(b"\0"):
                target = (repo_root / os.fsdecode(name)).resolve()
                if name and os.path.normcase(str(target)) in frozen:
                    raise RuntimeError(f"Snapshot restore would change frozen file: {target}")
                if name and not target.is_relative_to(ws):
                    raise RuntimeError(f"Snapshot restore target is outside workspace: {target}")
            if changed:
                transition = temp_dir / "restore.patch"
                transition_data = _git_checked(
                    repo_root, "diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff",
                    "--no-textconv", before, after, "--", env=env,
                )
                _check_patch_credential(transition_data)
                transition.write_bytes(transition_data)
                _git_checked(repo_root, "apply", "--check", "--", str(transition))
                _git_checked(repo_root, "apply", "--", str(transition))

        append_ledger(Path(state["ledger_path"]), f"**SNAPSHOT_RESTORED**: {snap['id']}")
        return snap


def format_check_digest(
    *,
    slug: Optional[str],
    workspace: Optional[str] = None,
    api_fn: Optional[ApiFn] = call_conv_api,
    brain_root: Optional[Path] = None,
) -> str:
    """Strictly bounded <= 12-line ultra-compact digest for lightweight Supervisor windows."""
    sp, state = load_task_state(slug, workspace)
    now = utc_now()
    conv_id = state.get("active_conv_id") or ""
    gen = int(state.get("generation", 0))
    th = {**DEFAULT_THRESHOLDS, **(state.get("thresholds") or {})}

    run_state = "NO_WORKER"
    upd_t = None
    if conv_id and api_fn:
        try:
            conv = api_fn("GetConversation", {"conversationId": conv_id})
            run_state = conv.get("state", {}).get("runState", "UNKNOWN")
            upd_t = parse_iso(conv.get("state", {}).get("updateTime"))
        except Exception as exc:
            run_state = f"API_ERR:{type(exc).__name__}"

    hb_t = parse_iso(state.get("last_heartbeat_utc"))
    latest_t = max([t for t in (upd_t, hb_t) if t is not None], default=now)
    silent_sec = max(0, int((now - latest_t).total_seconds()))
    hb_age_min = round((now - hb_t).total_seconds() / 60.0, 1) if hb_t else -1.0

    lease_t = parse_iso(state.get("wait_lease_until_utc"))
    lease_str = "NONE"
    if lease_t and lease_t > now:
        lease_str = f"{int((lease_t - now).total_seconds())}s({state.get('wait_reason', '')[:24]})"

    tr = inspect_worker_transcript(conv_id, brain_root=brain_root) if conv_id else {"steps": 0, "cycle_calls": 0, "total_tokens": 0, "alerts": []}
    tok = int(tr.get("total_tokens", 0))
    calls = int(tr.get("cycle_calls", 0))
    ctx_flag = "OK"
    if tok >= int(th["urgent_tokens"]) or calls >= int(th["urgent_calls"]):
        ctx_flag = "RELAY_OVERDUE"
    elif tok >= int(th["soft_tokens"]) or calls >= int(th["soft_calls"]):
        ctx_flag = "SOFT_RELAY_ZONE"

    drifts = verify_frozen_files(state.get("frozen_files") or {})
    freeze_str = "OK" if not drifts else f"TAMPERED({len(drifts)}:{drifts[0]['path']})"
    watch_rel, watch_age = newest_watch_activity(state.get("watch_dirs") or [])

    wd_pid = watchdog_pid(state)
    wd_state = f"ALIVE(pid={wd_pid})" if wd_pid else "STOPPED"
    wd_log_p = Path(state["watchdog_log"])
    wd_tail = wd_log_p.read_text(encoding="utf-8", errors="replace").splitlines()[-1][:110] if wd_log_p.is_file() and wd_log_p.stat().st_size > 0 else "NO_LOG"

    led_p = Path(state["ledger_path"])
    led_tail = [l for l in led_p.read_text(encoding="utf-8", errors="replace").splitlines() if l.startswith("- ")][-2:] if led_p.is_file() else []

    lines = [
        f"=== ITERATE CHECK [{state['slug']}] status={state['status']} mode={state['mode']} ===",
        f"WORKER  : Gen {gen}/{th['max_generations']} conv={conv_id[:8] or 'none'} state={run_state} silent={silent_sec}s hb={hb_age_min}m lease={lease_str}",
        f"CONTEXT : tok={tok} calls={calls} cum={state.get('cumulative_tokens', 0)} steps={tr['steps']} [{ctx_flag}] alerts={','.join(tr['alerts']) or 'NONE'}",
        f"PROGRESS: phase={state.get('phase')} rounds={len(state.get('rounds', []))} streak={state.get('stagnation_streak', 0)}/{th['stagnation_limit']} pivot={state.get('pivot_required')} best={state.get('best_metric') or 'n/a'}",
        f"REDLINE : freeze={freeze_str} | watch={watch_rel}({watch_age}m) | stop={Path(state['stop_sentinel']).exists() or state.get('stop_requested')}",
        f"WATCHDOG: {wd_state} | {wd_tail}",
    ]
    disconnected = state.get("watchdog_disconnected_utc")
    if state["status"] == "running" and not state.get("watchdog_disabled") and (not wd_pid or disconnected):
        detail = state.get("watchdog_disconnect_reason") or "PID inactive"
        lines.append(f"WATCHDOG! : DEAD ({detail[:100]}) — run: auto_iterate.py revive")
    if state["status"] == "budget_paused":
        lines.append(f"BUDGET! : PAUSED ({state.get('budget_reason', '')})")
    if state.get("pending_review"):
        pr = state["pending_review"]
        verify = pr.get("verify_result")
        verify_note = f" | verify=PASS(rc={verify['exit_code']})" if verify and verify.get("passed") else ""
        lines.append(f"REVIEW! : PENDING {pr['verdict']} (Gen {pr['submitted_gen']}) | {pr['summary'][:90]} | ev={pr['evidence'][:60]}{verify_note}")
    for i, item in enumerate(led_tail, 1):
        lines.append(f"LEDGER{i} : {item[:145]}")
    return "\n".join(" ".join(line.splitlines()) for line in lines[:12])


def list_tasks_summary() -> str:
    idx = load_index()
    items = list((idx.get("by_slug") or {}).values())
    if not items:
        return "NO_ITERATE_TASKS"
    items.sort(key=lambda x: str(x.get("updated_utc", "")), reverse=True)
    lines = ["slug | status | mode | gen | phase | updated_utc"]
    for it in items[:20]:
        lines.append(
            f"{it.get('slug')} | {it.get('status')} | {it.get('mode')} | Gen {it.get('generation')} | {it.get('phase')} | {it.get('updated_utc')}"
        )
    return "\n".join(lines)
