#!/usr/bin/env python3
"""Fail-open Antigravity guards for the three /iterate hook stages."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")

_CONFIG_DIR = Path(
    os.environ.get("AGY_GLOBAL_CONFIG_ROOT", "") or Path(__file__).resolve().parent.parent
).resolve()
_TOOLS_DIR = str(_CONFIG_DIR / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

_ALLOW = {"decision": "allow"}
_WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
_WRITE_COMMAND = re.compile(
    r">|\b(?:set-content|out-file|add-content|remove-item|move-item|rename-item|copy-item|new-item"
    r"|del|erase|rm|mv|cp|truncate|tee)\s|"
    r"\bsed\s+-i\b|(?<!\w)-replace\b|\b(?:write_text|write_bytes|open)\s*\(|"
    r"\bgit\s+(?:checkout\s+--|restore\b)",
    re.IGNORECASE,
)
_COMMAND_WORD = re.compile(r'''\s*(?:"([^"]*)"|'([^']*)'|([^\s"']+))''')
_UNSAFE_SHELL_SYNTAX = re.compile(r"[><|;&\r\n\x60$()!%^]")


def _readonly_command(command: str) -> bool:
    command = command.strip()
    if command.startswith("& "):
        command = command[2:].lstrip()
    if not command or _UNSAFE_SHELL_SYNTAX.search(command):
        return False
    words = []
    pos = 0
    while pos < len(command):
        match = _COMMAND_WORD.match(command, pos)
        if not match or (match.end() < len(command) and not command[match.end()].isspace()):
            return False
        words.append(next(part for part in match.groups() if part is not None).casefold())
        pos = match.end()

    program = words.pop(0).replace("\\", "/").rsplit("/", 1)[-1]
    if program in ("git", "git.exe"):
        if words and words[0] == "--no-pager":
            words.pop(0)
        return bool(words and words[0] in ("status", "diff", "log") and not any(
            arg.startswith(("--output", "--ext-diff", "--textconv")) for arg in words[1:]
        ))
    if program in ("python", "python.exe", "python3", "python3.exe", "py", "py.exe"):
        while words and words[0] in ("-b", "-s", "-e", "-u", "-3", "-3.11"):
            words.pop(0)
        if not words:
            return False
        program = words.pop(0).replace("\\", "/").rsplit("/", 1)[-1]
    return program == "auto_iterate.py" and bool(words and words[0] in ("check", "list", "stop"))


def _stop_requested(state: Dict[str, Any]) -> bool:
    sentinel = state.get("stop_sentinel")
    return bool(state.get("stop_requested") or (sentinel and Path(sentinel).exists()))


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _references_file(command: str, target: str, cwd: Path) -> bool:
    aliases = {target, Path(target).name}
    try:
        aliases.add(os.path.relpath(target, cwd))
    except ValueError:
        pass
    for alias in aliases:
        normalized = alias.replace("\\", "/").casefold()
        # Match complete file names, including those occurring inside absolute paths.
        if re.search(r"(?<![\w.-])" + re.escape(normalized) + r"(?![\w./-])", command):
            return True
    return False


def _handle_pre_tool_use(payload: Dict[str, Any], bindings: List[Dict[str, Any]]) -> Dict[str, Any]:
    from auto_iterate.store import LIVE_TASK_STATUSES, read_json

    tool = payload.get("toolCall") or {}
    name = str(tool.get("name") or tool.get("toolName") or "").lower()
    if name not in _WRITE_TOOLS and name != "run_command":
        return _ALLOW
    args = tool.get("args") or {}
    command = str(args.get("CommandLine") or args.get("command") or "")
    raw_cwd = args.get("Cwd") or args.get("cwd") or payload.get("cwd")
    cwd = Path(raw_cwd or os.getcwd())
    roots = {cwd}
    conv_id = payload.get("conversationId")
    frozen = set()

    for binding in bindings:
        role = binding.get("role")
        if role not in ("worker", "superseded") or not binding.get("state_path"):
            continue
        state = read_json(Path(binding["state_path"]))
        if not isinstance(state, dict):
            continue
        status = state.get("status")
        active_id = state.get("active_conv_id")
        if status in LIVE_TASK_STATUSES and conv_id != active_id and conv_id != state.get("supervisor_conv_id"):
            # State can advance while an atomic index replacement is still pending.
            last = binding if role == "superseded" else next((
                h for h in reversed(state.get("history") or [])
                if h.get("conv_id") == conv_id and str(h.get("status") or "").startswith("superseded_")
            ), None)
            if last and (name in _WRITE_TOOLS or not _readonly_command(command)):
                return {
                    "decision": "deny",
                    "reason": (
                        f"任务 {binding['slug']} 本棒 Gen {last.get('gen', last.get('generation'))} 已由新棒 "
                        f"{active_id or binding.get('superseded_by') or '接棒窗口'} 接管。为防止双脑写冲突，请立即停止。"
                    ),
                }
        if role == "worker" and status == "running" and conv_id == state.get("active_conv_id"):
            frozen.update(_path_key(Path(p)) for p in (state.get("frozen_files") or {}))
            if not raw_cwd and state.get("workspace"):
                roots.add(Path(state["workspace"]))

    if frozen and name in _WRITE_TOOLS:
        for key in ("Path", "AbsolutePath", "TargetFile", "path"):
            if args.get(key):
                raw_target = str(args[key]).strip().strip("\"'")
                for folder in roots:
                    target = _path_key(folder / raw_target)
                    if target in frozen:
                        return _deny_frozen(target)
    elif frozen and _WRITE_COMMAND.search(command):
        normalized = command.replace("\\", "/").casefold()
        for target in sorted(frozen):
            if _references_file(normalized, target, cwd):
                return _deny_frozen(target)
    return _ALLOW


def _deny_frozen(target: str) -> Dict[str, Any]:
    return {
        "decision": "deny",
        "reason": f"文件 {target} 已通过 --freeze 按 SHA-256 锁定。严禁改写评测基准。",
    }


def _hook_debounce_path(conv_id: str) -> Path:
    override = os.environ.get("AGY_AUTO_ITERATE_INDEX", "").strip()
    base = Path(override).resolve().parent if override else _CONFIG_DIR / "hooks" / ".state"
    return base / f"iterate_hook_{conv_id}.json"


def _advance_debounce(path: Path, turn_key: str, alerts: Dict[str, str]) -> List[str]:
    from auto_iterate.store import atomic_write_json, file_lock, read_json

    if not alerts:
        return []
    with file_lock(path.with_suffix(".lock"), timeout_sec=0.05) as locked:
        if not locked:
            return list(alerts.values())
        data = read_json(path)
        fired = data.get("fired") if isinstance(data, dict) and data.get("turn_key") == turn_key else []
        fired = fired if isinstance(fired, list) else []
        unseen = {key: msg for key, msg in alerts.items() if key not in fired}
        if unseen:
            atomic_write_json(path, {"turn_key": turn_key, "fired": fired + list(unseen)})
        return list(unseen.values())


def _fmt_tok(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _drift_signature(drifts: List[Dict[str, str]]) -> str:
    return "|".join(f"{d['path']}={d.get('actual_hash', d['actual'])}" for d in drifts)


def _supervisor_alerts(state: Dict[str, Any]) -> Dict[str, str]:
    from auto_iterate.engine import CLI_ENTRYPOINT
    from auto_iterate.store import verify_frozen_files

    slug, status = state["slug"], state.get("status")
    alerts = {}
    if status == "pending_review":
        pr = state.get("pending_review") or {}
        alerts[f"sup:{slug}:review:{pr.get('submitted_utc')}"] = (
            f"[AGY_ITERATE:REVIEW_PENDING] 任务 {slug} 的 Gen {pr.get('submitted_gen')} 已提交 "
            f"{pr.get('verdict')}。运行 python -B \"{CLI_ENTRYPOINT}\" check --slug {slug}，"
            "独立核验产物与硬红线后执行 approve 或 reject。"
        )
    if status == "budget_paused":
        reason = state.get("budget_reason") or ""
        alerts[f"sup:{slug}:budget:{reason}"] = (
            f"[AGY_ITERATE:BUDGET_PAUSED] 任务 {slug} 已暂停，预算原因 {reason}。请核对进度并决定收尾。"
        )
    drifts = verify_frozen_files(state.get("frozen_files") or {})
    if drifts:
        alerts[f"sup:{slug}:freeze:{_drift_signature(drifts)}"] = (
            f"[AGY_ITERATE:FREEZE_TAMPERED] 任务 {slug} 冻结文件哈希漂移："
            + ", ".join(f"{d['path']}({d['expected']}->{d['actual']})" for d in drifts[:3])
        )
    return alerts


def _worker_alerts(state: Dict[str, Any], tr: Dict[str, Any]) -> Dict[str, str]:
    from auto_iterate.engine import CLI_ENTRYPOINT, DEFAULT_THRESHOLDS, check_budget_exceeded
    from auto_iterate.store import verify_frozen_files

    slug = state["slug"]
    gen = state.get("generation", 0)
    alerts = {}
    reason = check_budget_exceeded(state)
    if state.get("status") == "budget_paused" or reason:
        reason = state.get("budget_reason") or reason or "budget_paused"
        alerts[f"budget:{slug}:{reason}"] = (
            f"[AGY_ITERATE:BUDGET_LIMIT] 任务 {slug} 已达到预算上限（{reason}）。"
            "停止开启新实验，保全产物并执行 submit-review 交卷。"
        )

    drifts = verify_frozen_files(state.get("frozen_files") or {})
    if drifts:
        alerts[f"{slug}:freeze:{_drift_signature(drifts)}"] = (
            "[AGY_ITERATE:FREEZE_TAMPERED] 冻结文件已被改动（"
            + ", ".join(f"{d['path']} {d['expected']}!={d['actual']}" for d in drifts[:3])
            + "）。必须先恢复冻结文件，否则 submit-review / approve 将被门禁拒绝。"
        )
    if state.get("pivot_required"):
        pivot_reason = state.get("pivot_reason") or ""
        count = len(state.get("pivots") or [])
        alerts[f"{slug}:pivot:{count}:{pivot_reason}"] = (
            f"[AGY_ITERATE:PIVOT_REQUIRED] 停滞熔断触发（{pivot_reason or '连续无提升'}）。"
            "停止原路微调，先完成跨智囊会诊或架构排查。"
            f"确认新方向后运行 python -B \"{CLI_ENTRYPOINT}\" clear-pivot --slug {slug} "
            "--new-direction \"...\" --consulted \"...\"。实证无解时提交 candidate_exhausted。"
        )
    if reason:
        return alerts

    th = {**DEFAULT_THRESHOLDS, **(state.get("thresholds") or {})}
    total_tok = int(tr.get("total_tokens", 0))
    calls = int(tr.get("cycle_calls", 0))
    soft_tok, urgent_tok = int(th["soft_tokens"]), int(th["urgent_tokens"])
    soft_calls, urgent_calls = int(th["soft_calls"]), int(th["urgent_calls"])
    prev_ts = tr.get("prev_turn_ts")
    now_ts = tr.get("last_user_ts") if tr.get("last_user_ts") is not None else time.time()
    idle_sec = max(0.0, float(now_ts) - float(prev_ts)) if prev_ts is not None else 0.0
    is_cold = (
        int(tr.get("planner_calls_in_turn", 0)) == 0
        and total_tok >= int(th["cold_tokens"])
        and idle_sec >= int(th["cold_idle_sec"])
    )
    if total_tok >= urgent_tok or calls >= urgent_calls:
        alerts[f"{slug}:relay_urgent:g{gen}:b{calls // 3}"] = (
            f"[AGY_ITERATE:RELAY_URGENT] 硬止损换棒（当前 {_fmt_tok(total_tok)} tokens / {calls} 步，"
            f"硬线 {_fmt_tok(urgent_tok)} / {urgent_calls} 步）。停止新实验，在 2–3 步内更新 handoff.md 与账本，"
            f"取消本窗定时器并运行 python -B \"{CLI_ENTRYPOINT}\" handoff --slug {slug} "
            "--phase \"<下阶段>\" --reason urgent_context_relay --next-step \"<下棒精确首步>\"。"
            "确认新棒 RUN_STATE_RUNNING 后立刻停止本窗。"
        )
        # Mark the softer reminder as superseded by the urgent message.
        alerts[f"{slug}:relay_soft:g{gen}"] = ""
    elif total_tok >= soft_tok or calls >= soft_calls or is_cold:
        alerts[f"{slug}:relay_soft:g{gen}"] = (
            f"[AGY_ITERATE:RELAY_AT_BOUNDARY] 阶段边界换棒（{_fmt_tok(total_tok)} tokens / {calls} 步，"
            f"空闲 {idle_sec / 60:.1f}m）。完成当前原子步骤，置稳远程作业，更新 handoff.md 与账本后运行 "
            f"python -B \"{CLI_ENTRYPOINT}\" handoff --slug {slug} --phase \"<下阶段>\" "
            "--reason proactive_context_relay --next-step \"<下棒精确首步>\"。"
        )
    return alerts


def _handle_pre_invocation(
    payload: Dict[str, Any], bindings: List[Dict[str, Any]], index: Dict[str, Any],
) -> Dict[str, Any]:
    from auto_iterate.store import LIVE_TASK_STATUSES, read_json

    if not bindings and not index.get("by_slug"):
        return {}

    def transcript() -> Dict[str, Any]:
        from auto_iterate.conv_api import inspect_transcript_path

        raw_path = payload.get("transcriptPath")
        return inspect_transcript_path(Path(raw_path)) if raw_path else {}

    inv_num = int(payload.get("invocationNum") or 0)
    conv_id = str(payload["conversationId"])
    alerts: Dict[str, str] = {}
    tr = None
    for binding in bindings:
        role = binding.get("role")
        if (role != "worker" and (role != "supervisor" or inv_num != 0)) or not binding.get("state_path"):
            continue
        state = read_json(Path(binding["state_path"]))
        if not isinstance(state, dict) or _stop_requested(state):
            continue
        status = state.get("status")
        if role == "supervisor" and status in LIVE_TASK_STATUSES and state.get("supervisor_conv_id") == conv_id:
            alerts.update(_supervisor_alerts(state))
        if role == "worker" and status in ("running", "budget_paused") and state.get("active_conv_id") == conv_id:
            if tr is None:
                tr = transcript()
            alerts.update(_worker_alerts(state, tr))

    if inv_num == 0:
        from auto_iterate.store import find_dead_watchdogs

        dead = find_dead_watchdogs(index=index)
        if dead:
            from auto_iterate.engine import CLI_ENTRYPOINT

            for d in dead:
                slug = d["slug"]
                event = d.get("disconnected_utc") or "dead"
                alerts[f"wd_dead:{slug}:{event}"] = (
                    f"[AGY_ITERATE:WATCHDOG_DEAD] 活跃 /iterate 任务 {slug} 的看门狗已离线（可能是服务端重启导致）。"
                    f"请先运行 python -B \"{CLI_ENTRYPOINT}\" revive 复活看门狗，再视情况 check --slug {slug}。"
                )

    if not alerts:
        return {}
    if tr is None:
        tr = transcript()
    messages = _advance_debounce(_hook_debounce_path(conv_id), str(tr.get("last_user_ts") or "t0"), alerts)
    messages = [msg for msg in messages if msg]
    if not messages:
        return {}
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": "\n\n".join(messages)}}],
        "terminationBehavior": "",
    }


def _handle_stop(payload: Dict[str, Any], bindings: List[Dict[str, Any]]) -> Dict[str, Any]:
    from auto_iterate.engine import DEFAULT_THRESHOLDS, check_budget_exceeded, save_task_state
    from auto_iterate.store import parse_iso, read_json, state_lock, utc_now

    if (
        payload.get("fullyIdle") is False
        or payload.get("continuationActive") is True
        or payload.get("terminationReason") != "NO_TOOL_CALL"
    ):
        return {}
    for binding in bindings:
        if binding.get("role") != "worker" or not binding.get("state_path"):
            continue
        state_path = Path(binding["state_path"])
        with state_lock(state_path, timeout_sec=0.05) as locked:
            if not locked:
                continue
            state = read_json(state_path)
            if not isinstance(state, dict) or state.get("status") != "running":
                continue
            if state.get("active_conv_id") != payload["conversationId"] or _stop_requested(state):
                continue
            now = utc_now()
            lease = parse_iso(state.get("wait_lease_until_utc"))
            th = state.get("thresholds") or {}
            max_nudges = int(th.get("max_stop_nudges", DEFAULT_THRESHOLDS["max_stop_nudges"]))
            nudges = int(state.get("stop_nudge_count", 0))
            if check_budget_exceeded(state, now) or (lease and now < lease) or nudges >= max_nudges:
                continue
            state["stop_nudge_count"] = nudges + 1
            save_task_state(state_path, state, sync_index=False)
            return {
                "decision": "continue",
                "reason": (
                    f"[AGY_ITERATE:ANTI_STALL {nudges + 1}/{max_nudges}] 任务 {state['slug']} 仍在运行。"
                    "继续下一轮迭代，或在长作业前用 heartbeat 登记等待租约并设置定时器。"
                    f"上下文偏重时用 handoff 交棒 Gen {int(state.get('generation', 1)) + 1}，"
                    "达标或实证无解时用 submit-review 交总管验收。"
                ),
            }
    return {}


def main() -> None:
    event = ""
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        event = str(payload.get("hookEventName") or "").strip()
        result = _ALLOW if event == "PreToolUse" else {}
        conv_id = str(payload.get("conversationId") or "").strip()
        if conv_id and event in ("PreToolUse", "PreInvocation", "Stop"):
            from auto_iterate.store import load_index, lookup_conv_bindings

            payload = {**payload, "conversationId": conv_id}
            if event == "PreInvocation":
                index = load_index()
                bindings = lookup_conv_bindings(conv_id, include_budget_workers=True, index=index)
                result = _handle_pre_invocation(payload, bindings, index)
            else:
                bindings = lookup_conv_bindings(conv_id)
            if bindings and event != "PreInvocation":
                handlers = {
                    "PreToolUse": _handle_pre_tool_use,
                    "Stop": _handle_stop,
                }
                result = handlers[event](payload, bindings)
    except Exception:
        result = _ALLOW if event == "PreToolUse" else {}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
