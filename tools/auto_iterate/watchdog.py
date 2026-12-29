"""Wait-lease-aware, single-instance detached watchdog for /iterate tasks."""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .conv_api import call_conv_api, inspect_worker_transcript, newest_watch_mtime
from .engine import (
    CLI_ENTRYPOINT, DEFAULT_THRESHOLDS, TERMINAL_STATUSES, BudgetExceededError, TaskChangedError,
    _archive_workers_at_path, _auto_archive_enabled, _mark_stopped,
    check_budget_exceeded, handoff_worker, load_task_state, pause_for_budget, save_task_state,
)
from .store import (
    file_lock, find_dead_watchdogs, iso_utc, parse_iso, read_json, redact_csrf,
    state_lock, utc_now, verify_frozen_files, watchdog_pid, is_pid_alive,
)

ApiFn = Callable[[str, Dict[str, Any]], Dict[str, Any]]


def _log_wd(log_path: Path, msg: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()


def check_wait_signals(state: Dict[str, Any]) -> Optional[str]:
    signals = state.get("wait_signals") or {}
    pid = signals.get("pid")
    if type(pid) is int and pid > 0 and not is_pid_alive(pid):
        return f"wait_pid_exited({pid})"
    raw = signals.get("done_file")
    if raw:
        p = Path(raw)
        try:
            mtime = p.stat().st_mtime
            baseline = signals.get("done_file_baseline_mtime")
            if baseline is None or mtime > float(baseline) + 1e-6:
                return f"wait_done_file({p.name})"
        except OSError:
            pass
    raw, pattern = signals.get("log_file"), signals.get("log_pattern")
    if raw and pattern:
        try:
            with Path(raw).open("rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                offset = int(signals.get("log_offset") or 0)
                if size < offset:
                    offset = 0
                fh.seek(max(offset, size - 65536, 0))
                text = fh.read(65536).decode("utf-8", errors="replace")
        except OSError:
            return None
        try:
            found = bool(re.search(pattern, text))
        except re.error:
            found = pattern in text
        if found:
            return f"wait_log_matched({pattern})"
    return None


def _notify_windows(title: str, body: str) -> None:
    if os.name != "nt" or os.environ.get("AGY_ITERATE_NO_NOTIFY") == "1":
        return
    script = """
[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] > $null
[Windows.UI.Notifications.ToastNotification,Windows.UI.Notifications,ContentType=WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] > $null
$x=New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast><visual><binding template="ToastGeneric"><text/><text/></binding></visual></toast>')
$t=$x.GetElementsByTagName('text')
$t.Item(0).InnerText=$env:AGY_NOTICE_TITLE
$t.Item(1).InnerText=$env:AGY_NOTICE_BODY
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show(
    [Windows.UI.Notifications.ToastNotification]::new($x))
"""
    runner = (
        "import os,subprocess,sys; "
        "kw={'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0)} if os.name=='nt' else {}; "
        "subprocess.run(sys.argv[1:],timeout=4,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**kw)"
    )
    try:
        env = {**os.environ, "AGY_NOTICE_TITLE": redact_csrf(title), "AGY_NOTICE_BODY": redact_csrf(body)}
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        subprocess.Popen(
            [sys.executable, "-B", "-c", runner, "powershell.exe", "-NoProfile", "-NonInteractive",
             "-WindowStyle", "Hidden", "-Command", script],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def _sweep_archives_safe(
    sp: Path, state: Dict[str, Any], api_fn: ApiFn, log_p: Path, *,
    include_active_on_terminal: bool = False,
) -> int:
    if not _auto_archive_enabled(state):
        return 0
    try:
        result = _archive_workers_at_path(
            sp, state, api_fn=api_fn, respect_toggle=True,
            include_active_on_terminal=include_active_on_terminal,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _log_wd(log_p, f"ARCHIVE_SWEEP_ERROR {redact_csrf(type(exc).__name__)}")
        return 0
    archived = result["archived"]
    if archived:
        ids = ",".join(item["conv_id"] for item in archived)
        _log_wd(log_p, f"ARCHIVED_WORKERS count={len(archived)} ids={ids}")
    return len(archived)


def _stopped_archive_state(sp: Path, state: Dict[str, Any]) -> Dict[str, Any]:
    if state.get("status") in TERMINAL_STATUSES:
        return state
    with state_lock(sp) as locked:
        fresh = read_json(sp) if locked else None
        if not isinstance(fresh, dict):
            return state
        sentinel = fresh.get("stop_sentinel")
        if fresh.get("status") not in TERMINAL_STATUSES and (
            fresh.get("stop_requested") or (sentinel and Path(sentinel).exists())
        ):
            _mark_stopped(fresh, "stop_sentinel")
            save_task_state(sp, fresh)
        return fresh


def watchdog_tick(
    *,
    slug: str,
    workspace: Optional[str] = None,
    api_fn: ApiFn = call_conv_api,
    brain_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run one deterministic watchdog check cycle. Returns {action, stop, note}."""
    sp, state = load_task_state(slug, workspace)
    log_p = Path(state["watchdog_log"])
    stop_p = Path(state["stop_sentinel"])
    th = state.get("thresholds", DEFAULT_THRESHOLDS)

    if stop_p.exists() or state.get("stop_requested"):
        state = _stopped_archive_state(sp, state)
        _sweep_archives_safe(sp, state, api_fn, log_p, include_active_on_terminal=True)
        msg = "STOP sentinel/flag detected -> exiting cleanly."
        _log_wd(log_p, msg)
        return {"action": "exit", "stop": True, "note": msg}

    status = str(state.get("status", "running"))
    if status in TERMINAL_STATUSES:
        _sweep_archives_safe(sp, state, api_fn, log_p, include_active_on_terminal=True)
        msg = f"Terminal status={status} reached -> exiting cleanly."
        _log_wd(log_p, msg)
        return {"action": "exit", "stop": True, "note": msg}

    now = utc_now()
    gen = int(state.get("generation", 0))
    max_gen = int(th.get("max_generations", DEFAULT_THRESHOLDS["max_generations"]))
    reason = check_budget_exceeded(state, now=now)
    # The last generation may still submit its review, but the watchdog stops recovery.
    if not reason and gen == max_gen:
        reason = f"max_generations({gen}/{max_gen})"
    if status == "budget_paused" or reason:
        if status != "budget_paused":
            try:
                pause_for_budget(slug, reason, workspace, expected_state=state, api_fn=api_fn)
            except TaskChangedError as exc:
                return {"action": "race_skip", "stop": False, "note": str(exc)}
        else:
            _sweep_archives_safe(sp, state, api_fn, log_p)
        msg = f"BUDGET_PAUSED: {reason or state.get('budget_reason', '')}"
        _log_wd(log_p, msg)
        return {"action": "budget_paused", "stop": True, "note": msg}

    if status == "pending_review":
        _sweep_archives_safe(sp, state, api_fn, log_p)
        msg = f"WAITING_SUPERVISOR_REVIEW gen={gen} verdict={(state.get('pending_review') or {}).get('verdict')}"
        _log_wd(log_p, msg)
        return {"action": "wait_review", "stop": False, "note": msg}

    conv_id = state.get("active_conv_id")
    if not conv_id:
        _sweep_archives_safe(sp, state, api_fn, log_p)
        msg = "NO_ACTIVE_WORKER -> skipping tick."
        _log_wd(log_p, msg)
        return {"action": "noop", "stop": False, "note": msg}

    lease_t = parse_iso(state.get("wait_lease_until_utc"))
    if lease_t and now < lease_t:
        early = check_wait_signals(state)
        if not early:
            _sweep_archives_safe(sp, state, api_fn, log_p)
            rem = int((lease_t - now).total_seconds())
            msg = f"WAIT_LEASE_ACTIVE gen={gen} conv={conv_id[:8]} rem={rem}s reason={state.get('wait_reason', '')}"
            _log_wd(log_p, msg)
            return {"action": "wait_lease", "stop": False, "note": msg}
        with state_lock(sp) as locked:
            fresh = read_json(sp) if locked else None
            if (
                not isinstance(fresh, dict) or fresh.get("status") != "running"
                or fresh.get("active_conv_id") != conv_id
                or fresh.get("wait_lease_until_utc") != state.get("wait_lease_until_utc")
                or fresh.get("wait_signals") != state.get("wait_signals")
            ):
                return {"action": "race_skip", "stop": False, "note": "Wait lease changed."}
            fresh.update(
                wait_lease_until_utc=None, wait_reason="", wait_signals={},
                wait_early_done_utc=now.isoformat(), wait_early_done_reason=redact_csrf(early),
            )
            save_task_state(sp, fresh, sync_index=False)
            state = fresh
        _log_wd(log_p, f"WAIT_LEASE_EARLY_DONE gen={gen} reason={redact_csrf(early)}")

    conv = api_fn("GetConversation", {"conversationId": conv_id})
    run_state = conv.get("state", {}).get("runState", "UNKNOWN")
    upd_t = parse_iso(conv.get("state", {}).get("updateTime"))
    hb_t = parse_iso(state.get("last_heartbeat_utc"))
    watch_t = newest_watch_mtime(state.get("watch_dirs") or [])
    latest_t = max([t for t in (upd_t, hb_t, watch_t) if t is not None], default=now)
    silent_sec = max(0.0, (now - latest_t).total_seconds())

    stall_lim = float(th.get("stall_timeout_sec", 600))
    hung_lim = float(th.get("hung_timeout_sec", 2400))
    cooldown = float(th.get("cooldown_sec", 900))
    last_rec = parse_iso(state.get("last_recovery_utc"))
    since_rec = (now - last_rec).total_seconds() if last_rec else 1e9

    tr = inspect_worker_transcript(conv_id, brain_root=brain_root)
    tok = int(tr.get("total_tokens", 0))
    flags: list[str] = []
    if tok >= int(th.get("urgent_tokens", DEFAULT_THRESHOLDS["urgent_tokens"])):
        flags.append("RELAY_OVERDUE")
    if state.get("pivot_required"):
        flags.append("PIVOT_REQUIRED")
    if verify_frozen_files(state.get("frozen_files") or {}):
        flags.append("FREEZE_TAMPERED")
    flag_str = (" " + " ".join(flags)) if flags else ""

    _log_wd(
        log_p,
        f"CHECK gen={gen} conv={conv_id[:8]} state={run_state} silent={int(silent_sec)}s/{int(stall_lim)}s "
        f"phase={state.get('phase')} tok={tok}{flag_str}",
    )

    def _safe_spawn(reason: str, next_step: str) -> Dict[str, Any]:
        try:
            res = handoff_worker(
                slug=slug, reason=reason, next_step=next_step, workspace=workspace,
                api_fn=api_fn, brain_root=brain_root, expected_state=state,
            )
        except TaskChangedError as exc:
            _log_wd(log_p, str(exc))
            return {"action": "race_skip", "stop": False, "note": str(exc)}
        except BudgetExceededError as exc:
            _log_wd(log_p, str(exc))
            return {"action": "budget_paused", "stop": True, "note": str(exc)}
        msg = f"RECOVERY_SPAWNED gen={res['gen']} new_id={res['new_id']} state={res['runState']}"
        _log_wd(log_p, msg)
        return {"action": "spawned", "stop": False, "note": msg, "spawned": res}

    def _idle_result(action: str, note: str) -> Dict[str, Any]:
        _sweep_archives_safe(sp, state, api_fn, log_p)
        return {"action": action, "stop": False, "note": note}

    early_done = parse_iso(state.get("wait_early_done_utc"))
    early_idle = early_done is not None and all(t is None or t < early_done for t in (hb_t, upd_t))
    expedited_idle = run_state == "RUN_STATE_IDLE" and (early_idle or tr.get("compact_stalled"))
    if not expedited_idle and "RELAY_OVERDUE" in flags and silent_sec >= min(stall_lim, 300):
        if since_rec < cooldown:
            msg = f"Relay overdue but in cooldown ({int(since_rec)}s < {int(cooldown)}s)."
            _log_wd(log_p, msg)
            return _idle_result("cooldown", msg)
        return _safe_spawn(
            f"watchdog_relay_overdue_{int(silent_sec)}s",
            f"上一棒窗口 {conv_id} 已达上下文硬线且静默 {int(silent_sec)}s。请核对最新交接现场后接续。",
        )

    if run_state == "RUN_STATE_IDLE":
        if early_idle:
            elapsed = (now - early_done).total_seconds()
            if elapsed < float(th.get("early_wake_grace_sec", 90)):
                return _idle_result("early_wake_grace", "Waiting for worker wakeup.")
            reason = f"watchdog_early_done_{int(elapsed)}s"
            next_step = f"等待作业已完成（{state.get('wait_early_done_reason')}），旧工兵仍空闲。请核对磁盘产物后接续。"
        elif tr.get("compact_stalled"):
            compact_age = now.timestamp() - float(tr["last_compact_ts"])
            compact_silence = min(silent_sec, compact_age)
            if compact_silence < float(th.get("compact_stall_timeout_sec", 90)):
                return _idle_result("ok", "Waiting for post-compact response.")
            reason = f"watchdog_compact_stalled_{int(compact_silence)}s"
            next_step = "旧工兵在 /compact 后暂停。请读取交接单并核对磁盘产物与日志后接续。"
        elif silent_sec >= stall_lim:
            reason = f"watchdog_idle_{int(silent_sec)}s"
            next_step = (
                f"上一棒窗口 {conv_id} 在阶段 {state.get('phase')} 无等待租约且静默 {int(silent_sec)}s。"
                "请核对磁盘产物、日志与后台进程现状，从断点续推。"
            )
        else:
            return _idle_result("ok", "healthy")
        if since_rec < cooldown:
            msg = f"Stall detected but in cooldown ({int(since_rec)}s < {int(cooldown)}s)."
            _log_wd(log_p, msg)
            return _idle_result("cooldown", msg)
        return _safe_spawn(reason, next_step)

    if run_state == "RUN_STATE_RUNNING" and silent_sec >= hung_lim:
        if since_rec < cooldown:
            msg = f"Hung detected but in cooldown ({int(since_rec)}s < {int(cooldown)}s)."
            _log_wd(log_p, msg)
            return _idle_result("cooldown", msg)
        next_step = (
            f"上一棒窗口 {conv_id} 在 RUN_STATE_RUNNING 僵死 {int(silent_sec)}s 无进展。"
            "请先排查卡死原因与后台作业状态，再继续推进！"
        )
        return _safe_spawn(f"watchdog_hung_{int(silent_sec)}s", next_step)

    return _idle_result("ok", "healthy")


def record_watchdog_connection(sp: Path, reason: str = "") -> Optional[Dict[str, Any]]:
    with state_lock(sp) as locked:
        state = read_json(sp) if locked else None
        if not isinstance(state, dict) or state.get("status") not in ("running", "pending_review"):
            return None
        state["watchdog_disconnected_utc"] = iso_utc() if reason else ""
        state["watchdog_disconnect_reason"] = redact_csrf(reason)
        save_task_state(sp, state, sync_index=False)
        return state


def revive_dead_watchdogs(workspace: Optional[str] = None, poll_sec: int = 90) -> Dict[str, Any]:
    revived = []
    errors = []
    for dead in find_dead_watchdogs():
        try:
            result = start_watchdog_detached(
                slug=dead["slug"], poll_sec=poll_sec, workspace=dead.get("workspace") or workspace,
            )
            if result.get("started"):
                revived.append(dead["slug"])
        except (OSError, RuntimeError) as exc:
            errors.append({"slug": dead["slug"], "error": type(exc).__name__})
    return {"revived": len(revived), "slugs": revived, "errors": errors}


class _WatchdogAPIError(RuntimeError):
    pass


def run_watchdog_loop(
    *,
    slug: str,
    poll_sec: int = 90,
    workspace: Optional[str] = None,
    api_fn: ApiFn = call_conv_api,
) -> None:
    sp, state = load_task_state(slug, workspace)
    pid_path = Path(state["watchdog_pid_path"])
    log_path = Path(state["watchdog_log"])

    with file_lock(pid_path.with_suffix(".pid.lock")) as locked:
        if not locked:
            return
        pid = watchdog_pid(state)
        if pid and pid != os.getpid():
            _log_wd(log_path, f"WATCHDOG_ALREADY_RUNNING pid={pid} -> exiting duplicate.")
            return
        pid_path.write_text(str(os.getpid()), encoding="utf-8")

    error_limit = max(1, int((state.get("thresholds") or {}).get(
        "watchdog_max_api_errors", DEFAULT_THRESHOLDS["watchdog_max_api_errors"],
    )))
    api_errors = 0
    poll = max(20, int(poll_sec))

    def monitored_api(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if method == "UpdateConversation":
            if api_fn is call_conv_api:
                return call_conv_api(method, payload, timeout=3)
            return api_fn(method, payload)
        try:
            result = api_fn(method, payload)
            if not isinstance(result, dict) or (
                method == "CreateConversation" and not (result.get("conversation") or {}).get("id")
            ):
                raise ValueError("Invalid API response")
            return result
        except Exception as exc:
            raise _WatchdogAPIError(f"{method}: {type(exc).__name__}") from exc

    try:
        record_watchdog_connection(sp)
        _log_wd(log_path, f"WATCHDOG_STARTED pid={os.getpid()} slug={slug} poll_sec={poll}")
        while True:
            try:
                res = watchdog_tick(slug=slug, workspace=workspace, api_fn=monitored_api)
                api_errors = 0
                if res.get("stop"):
                    break
            except _WatchdogAPIError as exc:
                api_errors += 1
                _log_wd(log_path, f"WATCHDOG_API_ERROR {api_errors}/{error_limit}: {exc}")
                if api_errors >= error_limit:
                    _log_wd(log_path, "WATCHDOG_API_DEAD -> exiting to allow clean restart")
                    record_watchdog_connection(sp, str(exc))
                    _notify_windows("Antigravity /iterate 看门狗断开", f"任务 {slug} 看门狗因服务端重启或连接断开退出，保活任务或任意窗操作将提示复活。")
                    break
            except Exception as exc:
                api_errors = 0
                _log_wd(log_path, f"WATCHDOG_ERROR: {type(exc).__name__}: {redact_csrf(str(exc))}")
            time.sleep(poll)
    finally:
        try:
            if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink(missing_ok=True)
        except OSError:
            pass


def start_watchdog_detached(*, slug: str, poll_sec: int = 90, workspace: Optional[str] = None) -> Dict[str, Any]:
    """Launch detached watchdog inheriting in-memory ConversationService env vars (never written to disk)."""
    _, state = load_task_state(slug, workspace)
    pid_path = Path(state["watchdog_pid_path"])
    cmd = [sys.executable, "-B", CLI_ENTRYPOINT]
    if workspace:
        cmd.extend(["--workspace", workspace])
    cmd.extend(["watchdog", "--slug", slug, "--poll-sec", str(poll_sec)])

    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": dict(os.environ),
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True

    with file_lock(pid_path.with_suffix(".pid.lock")) as locked:
        if not locked:
            return {"started": False, "already_running": False, "pid": 0}
        fresh = read_json(Path(state["state_path"]))
        if not isinstance(fresh, dict) or fresh.get("stop_requested") or fresh.get("status") not in ("running", "pending_review"):
            return {"started": False, "already_running": False, "pid": 0}
        pid = watchdog_pid(fresh)
        if pid:
            return {"started": False, "already_running": True, "pid": pid}
        proc = subprocess.Popen(cmd, **kwargs)
        pid_path.write_text(str(proc.pid), encoding="utf-8")
        return {"started": True, "already_running": False, "pid": proc.pid}
