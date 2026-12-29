#!/usr/bin/env python3
"""
Global Antigravity PreInvocation hook: context_budget_guard.py

Provides context-budget soft-brake reminders for long tasks (both phased tasks
and continuous rolling tasks such as video searching / web scraping):
  1. Soft Brake (default, advisory only): when token usage, per-cycle planner
     calls, or per-turn consecutive invocations reaches the threshold, injects
     a single non-blocking reminder (`[AGY_CONTEXT_GUARD:SOFT_BRAKE]`) per turn
     without locking business tools or terminating the run. The user decides
     whether to `/compact`, `/handoff`, or continue.
  2. Optional Hard Fuse (disabled by default; opt in with AGY_GUARD_HARD_FUSE=1):
     if explicitly enabled and the agent keeps looping for >= GRACE_CALLS_AFTER_BRAKE
     additional model invocations after soft brake, terminates the loop cleanly.

Fail-open by design: any unexpected error exits 0 with `{}` so normal usage is
never broken.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ---------------- Configurable Limits (overridable via env) ----------------
# 2026-12-29 tuned for large-context workflow: 300k Tier-1 soft reminder,
# 380k Tier-2 urgent handoff alert (stops 450k+ tail drops), and >=240k + >300s idle warning.
TOKEN_SOFT_LIMIT = int(os.environ.get("AGY_GUARD_TOKEN_LIMIT", "300000"))
TOKEN_URGENT_LIMIT = int(os.environ.get("AGY_GUARD_URGENT_LIMIT", "380000"))
IDLE_CACHE_TOKEN_LIMIT = int(os.environ.get("AGY_GUARD_IDLE_CACHE_TOKENS", "240000"))
IDLE_CACHE_TTL_SECONDS = int(os.environ.get("AGY_GUARD_IDLE_TTL_SEC", "300"))
TURN_INVOCATION_SOFT_LIMIT = int(os.environ.get("AGY_GUARD_TURN_LIMIT", "40"))
CYCLE_PLANNER_CALLS_LIMIT = int(os.environ.get("AGY_GUARD_CYCLE_CALLS", "120"))
GRACE_CALLS_AFTER_BRAKE = int(os.environ.get("AGY_GUARD_GRACE_CALLS", "3"))
HARD_FUSE_ENABLED = os.environ.get("AGY_GUARD_HARD_FUSE", "0").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

COMPACT_DROP_RATIO = 0.65
COMPACT_DROP_MIN_TOKENS = 20_000
BRAKE_MARKER = "[AGY_CONTEXT_GUARD:SOFT_BRAKE]"
URGENT_MARKER = "[AGY_CONTEXT_GUARD:URGENT_HANDOFF]"
IDLE_WARN_MARKER = "[AGY_CONTEXT_GUARD:IDLE_CACHE_WARN]"


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_iso_utc(ts_val: Any) -> Optional[float]:
    if not ts_val:
        return None
    s = str(ts_val).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _has_real_marker(content: str, marker: str) -> bool:
    """Match only genuine hook-injected messages, never [Message] payloads."""
    if marker not in content:
        return False
    if "\n[Message] timestamp=" in content or content.lstrip().startswith("[Message] timestamp="):
        return False
    text = content.lstrip()
    if text.startswith(marker):
        return True
    for line in text.splitlines():
        s = line.strip()
        if (
            not s
            or s.startswith("The following is a <SYSTEM_MESSAGE>")
            or s.startswith("The following system message was injected by a ")
            or s in ("<SYSTEM_MESSAGE>", "</SYSTEM_MESSAGE>")
        ):
            continue
        return s.startswith(marker) or (marker in s and s.startswith("[AGY_CONTEXT_GUARD:"))
    return False


def _is_real_brake_message(content: str) -> bool:
    return _has_real_marker(content, BRAKE_MARKER) or _has_real_marker(content, URGENT_MARKER)


def _parse_transcript(transcript_path: str) -> Dict[str, Any]:
    """
    Parse transcript.jsonl and return current cycle/turn context telemetry.
    """
    empty: Dict[str, Any] = {
        "is_main_session": True,
        "cycle_planner_calls": 0,
        "latest_total_tokens": 0,
        "brake_active_in_turn": False,
        "urgent_active_in_turn": False,
        "idle_warn_active_in_turn": False,
        "planner_calls_since_brake": 0,
        "planner_calls_in_turn": 0,
        "prev_turn_last_planner_ts": None,
        "last_user_ts": None,
    }
    if not transcript_path:
        return empty

    path = Path(transcript_path)
    if not path.is_file():
        return empty

    records: List[Dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return empty

    if not records:
        return empty

    # Determine whether this is a main user conversation or a subagent.
    is_main_session = False
    for rec in records[:10]:
        if rec.get("type") == "USER_INPUT":
            content = str(rec.get("content") or "")
            if "<USER_REQUEST>" in content:
                is_main_session = True
            break

    # Detect most recent /compact reset boundary.
    cycle_start = 0
    prev_tokens = 0
    for idx, rec in enumerate(records):
        step_type = str(rec.get("type") or "").upper()
        if any(
            k in step_type
            for k in ("COMPACT", "COMPRESS", "CHECKPOINT", "SUMMARY", "TRUNCATE")
        ):
            cycle_start = idx + 1
            prev_tokens = 0
            continue

        if step_type == "USER_INPUT":
            raw_content = str(rec.get("content") or "").strip()
            req_body = raw_content
            if "<USER_REQUEST>" in raw_content and "</USER_REQUEST>" in raw_content:
                req_body = (
                    raw_content.split("<USER_REQUEST>", 1)[1]
                    .split("</USER_REQUEST>", 1)[0]
                    .strip()
                )
            if req_body.lower().startswith("/compact"):
                cycle_start = idx + 1
                prev_tokens = 0
                continue

        if step_type == "PLANNER_RESPONSE":
            in_tok = _safe_int(rec.get("input_tokens"))
            cache_tok = _safe_int(rec.get("cache_read_tokens"))
            curr_tokens = in_tok + cache_tok
            if curr_tokens > 0:
                if (
                    prev_tokens > 0
                    and curr_tokens < int(prev_tokens * COMPACT_DROP_RATIO)
                    and (prev_tokens - curr_tokens) >= COMPACT_DROP_MIN_TOKENS
                ):
                    cycle_start = idx
                prev_tokens = curr_tokens

    cycle_records = records[cycle_start:]
    cycle_planner_calls = 0
    latest_total_tokens = 0
    last_user_idx = -1
    last_user_ts: Optional[float] = None
    last_brake_idx = -1
    last_urgent_idx = -1
    last_idle_warn_idx = -1

    for idx, rec in enumerate(cycle_records):
        step_type = str(rec.get("type") or "").upper()
        source = str(rec.get("source") or "SYSTEM").upper()
        content = str(rec.get("content") or "")

        if step_type == "USER_INPUT":
            last_user_idx = idx
            last_user_ts = _parse_iso_utc(rec.get("created_at") or rec.get("timestamp"))
        elif step_type == "SYSTEM_MESSAGE" and source in ("SYSTEM", "SYSTEM_SDK"):
            if _is_real_brake_message(content):
                last_brake_idx = idx
            if _has_real_marker(content, URGENT_MARKER):
                last_urgent_idx = idx
            if _has_real_marker(content, IDLE_WARN_MARKER):
                last_idle_warn_idx = idx
        elif step_type == "PLANNER_RESPONSE":
            cycle_planner_calls += 1
            curr_tokens = _safe_int(rec.get("input_tokens")) + _safe_int(
                rec.get("cache_read_tokens")
            )
            if curr_tokens > 0:
                latest_total_tokens = curr_tokens

    brake_active_in_turn = last_brake_idx >= 0 and last_brake_idx > last_user_idx
    urgent_active_in_turn = last_urgent_idx >= 0 and last_urgent_idx > last_user_idx
    idle_warn_active_in_turn = last_idle_warn_idx >= 0 and last_idle_warn_idx > last_user_idx

    planner_calls_since_brake = 0
    if brake_active_in_turn:
        for rec in cycle_records[last_brake_idx + 1 :]:
            if str(rec.get("type") or "").upper() == "PLANNER_RESPONSE":
                planner_calls_since_brake += 1

    planner_calls_in_turn = 0
    prev_turn_last_planner_ts: Optional[float] = None
    for idx, rec in enumerate(cycle_records):
        if str(rec.get("type") or "").upper() != "PLANNER_RESPONSE":
            continue
        if idx > last_user_idx:
            planner_calls_in_turn += 1
        else:
            ts = _parse_iso_utc(rec.get("created_at") or rec.get("timestamp"))
            if ts is not None:
                prev_turn_last_planner_ts = ts

    return {
        "is_main_session": is_main_session,
        "cycle_planner_calls": cycle_planner_calls,
        "latest_total_tokens": latest_total_tokens,
        "brake_active_in_turn": brake_active_in_turn,
        "urgent_active_in_turn": urgent_active_in_turn,
        "idle_warn_active_in_turn": idle_warn_active_in_turn,
        "planner_calls_since_brake": planner_calls_since_brake,
        "planner_calls_in_turn": planner_calls_in_turn,
        "prev_turn_last_planner_ts": prev_turn_last_planner_ts,
        "last_user_ts": last_user_ts,
    }


def _format_tokens(n: int) -> str:
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _emit_system_msg(sys_msg: str) -> None:
    # Note: omit systemMessage.metadata (e.g. user_markdown) because Antigravity's
    # Go utils.scrubMessage panics on map<string, string> ("cannot convert string to message").
    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": sys_msg,
                }
            }
        ],
        "terminationBehavior": "",
    }
    print(json.dumps(out, ensure_ascii=False))


def main() -> None:
    raw = sys.stdin.read().strip()
    if not raw:
        print("{}")
        return

    payload = json.loads(raw)
    last_user_input = str(payload.get("lastUserInput") or "").strip()
    if last_user_input.lower().startswith("/compact"):
        print("{}")
        return

    # Yield context-relay reminders to iterate_guard.py for active /iterate worker windows.
    conv_id = str(payload.get("conversationId") or "").strip()
    if conv_id:
        idx_override = os.environ.get("AGY_AUTO_ITERATE_INDEX", "").strip()
        idx_path = (
            Path(idx_override)
            if idx_override
            else Path(__file__).resolve().parent / ".state" / "auto_iterate_index.json"
        )
        if idx_path.is_file():
            try:
                idx_data = json.loads(idx_path.read_text(encoding="utf-8", errors="replace"))
                entry = (idx_data.get("by_conv") or {}).get(conv_id)
                bindings = entry if isinstance(entry, list) else [entry]
                if any(isinstance(it, dict) and it.get("role") == "worker" for it in bindings):
                    print("{}")
                    return
            except Exception:
                pass

    invocation_num = _safe_int(payload.get("invocationNum"), 0)
    transcript_path = str(payload.get("transcriptPath") or "")

    info = _parse_transcript(transcript_path)
    is_main_session = info["is_main_session"]
    cycle_planner_calls = info["cycle_planner_calls"]
    latest_total_tokens = info["latest_total_tokens"]
    brake_active_in_turn = info["brake_active_in_turn"]
    urgent_active_in_turn = info["urgent_active_in_turn"]
    idle_warn_active_in_turn = info["idle_warn_active_in_turn"]
    planner_calls_since_brake = info["planner_calls_since_brake"]
    planner_calls_in_turn = info["planner_calls_in_turn"]
    prev_turn_last_planner_ts = info["prev_turn_last_planner_ts"]
    last_user_ts = info["last_user_ts"]

    is_urgent = latest_total_tokens >= TOKEN_URGENT_LIMIT

    # Already reminded once in this turn.
    if brake_active_in_turn:
        # Optional Hard Fuse only when explicitly enabled via AGY_GUARD_HARD_FUSE=1.
        if HARD_FUSE_ENABLED and planner_calls_since_brake >= GRACE_CALLS_AFTER_BRAKE:
            tok_str = _format_tokens(latest_total_tokens)
            if is_main_session:
                msg = (
                    f"🛑 上下文守卫已自动停机（当前上下文约 {tok_str} tokens，"
                    f"单轮已触发上限且超过落盘宽限步数）。为防止带着超大上下文上传导致断流，"
                    f"已强制暂停本轮执行。请确认 `.agent-tasks/` 进度后执行 `/compact`，再回复「继续」。"
                )
            else:
                msg = (
                    f"🛑 子代理班次已达硬上限（当前约 {tok_str} tokens），"
                    f"已强制中止以防断流。请主控读取磁盘账本后开启下一班子代理接力。"
                )
            out = {
                "injectSteps": [{"errorMessage": {"userMessage": msg}}],
                "terminationBehavior": "terminate",
            }
            print(json.dumps(out, ensure_ascii=False))
            return

        # Allow one Tier-2 escalation if tokens crossed TOKEN_URGENT_LIMIT later in the same turn.
        if is_main_session and is_urgent and not urgent_active_in_turn:
            tok_str = _format_tokens(latest_total_tokens)
            sys_msg = (
                f"{BRAKE_MARKER} {URGENT_MARKER} 高危上下文止损提醒（仅提醒，不锁工具）："
                f"当前上下文已攀升至 {tok_str} tokens（高危换窗线 {_format_tokens(TOKEN_URGENT_LIMIT)}）。\n"
                f"实测 >{_format_tokens(TOKEN_URGENT_LIMIT)} 会话遇缓存掉零单步即损失数十万未缓存 tokens：请收尾当前原子步骤（若已建 `.agent-tasks/` 账本则同步落盘），"
                f"回复时强烈建议用户立刻执行 `/handoff` 开新窗 `/resume`（或 `/compact`），避免继续拖入 450k+ 高危区。"
            )
            _emit_system_msg(sys_msg)
            return

        # Default reminder-only mode (or inside grace window): do not spam or block.
        print("{}")
        return

    # Check 5-minute idle cache-TTL expiry on fresh turn resume (main session only).
    idle_seconds = 0.0
    if prev_turn_last_planner_ts is not None:
        now_ts = last_user_ts if last_user_ts is not None else time.time()
        idle_seconds = max(0.0, now_ts - prev_turn_last_planner_ts)
    idle_expired = (
        is_main_session
        and planner_calls_in_turn == 0
        and not idle_warn_active_in_turn
        and latest_total_tokens >= IDLE_CACHE_TOKEN_LIMIT
        and idle_seconds >= IDLE_CACHE_TTL_SECONDS
    )

    # Evaluate Tier-1 (300k) / Tier-2 (380k) soft brake triggers.
    reasons: List[str] = []
    if is_urgent:
        reasons.append(
            f"上下文已达高危线 {_format_tokens(latest_total_tokens)} tokens（高危换窗线 {_format_tokens(TOKEN_URGENT_LIMIT)}）"
        )
    elif latest_total_tokens >= TOKEN_SOFT_LIMIT:
        reasons.append(
            f"上下文体积已达 {_format_tokens(latest_total_tokens)} tokens（提醒线 {_format_tokens(TOKEN_SOFT_LIMIT)}）"
        )
    if invocation_num >= TURN_INVOCATION_SOFT_LIMIT:
        reasons.append(
            f"本轮连续模型调用已达 {invocation_num} 次（提醒线 {TURN_INVOCATION_SOFT_LIMIT} 次）"
        )
    if cycle_planner_calls >= CYCLE_PLANNER_CALLS_LIMIT:
        reasons.append(
            f"自上次压缩以来累计调用已达 {cycle_planner_calls} 次（提醒线 {CYCLE_PLANNER_CALLS_LIMIT} 次）"
        )

    if not reasons:
        if idle_expired:
            mins = idle_seconds / 60.0
            tok_str = _format_tokens(latest_total_tokens)
            sys_msg = (
                f"{IDLE_WARN_MARKER} 空闲冷续预警（仅提醒，不锁工具）：距上次模型调用已间隔约 {mins:.1f} 分钟，"
                f"当前上下文约 {tok_str} tokens（≥ {_format_tokens(IDLE_CACHE_TOKEN_LIMIT)}），"
                f"超过 5 分钟隐式缓存窗口、本轮大概率经历全价冷重算。\n"
                f"建议答复完本轮后在回复末尾提醒用户：若后续还要多步深挖，建议先 `/compact` 或 `/handoff` 换新窗，避免大上下文反复冷续。"
            )
            _emit_system_msg(sys_msg)
            return
        print("{}")
        return

    reason_text = "；".join(reasons)
    idle_suffix = ""
    if idle_expired:
        idle_suffix = (
            f"\n{IDLE_WARN_MARKER} 另注：距上次调用已间隔约 {idle_seconds / 60.0:.1f} 分钟（>5 分钟缓存 TTL），本轮刚触发大上下文冷重算。"
        )

    if is_main_session:
        if HARD_FUSE_ENABLED:
            sys_msg = (
                f"{BRAKE_MARKER} 触发上下文上限刹车：{reason_text}。\n"
                f"已开启硬熔断模式（剩余最多 {GRACE_CALLS_AFTER_BRAKE} 次宽限调用，超限将被系统硬熔断）：\n"
                f"1. 立即把当前进展与去重账本写入 `.agent-tasks/<task-slug>/handoff.md` 与 `task_plan.md`；\n"
                f"2. 落盘后结束本轮回复，提示用户执行 `/compact` 后再继续。{idle_suffix}"
            )
        elif is_urgent:
            sys_msg = (
                f"{BRAKE_MARKER} {URGENT_MARKER} 高危上下文止损提醒（仅提醒，不锁工具、不强制熔断）：{reason_text}。\n"
                f"实测 >{_format_tokens(TOKEN_URGENT_LIMIT)} 会话遇缓存掉零单步损失极大，建议：\n"
                f"1. 尽快收尾当前原子步骤（若已建 `.agent-tasks/` 账本则同步更新进度与 `handoff.md`）；\n"
                f"2. 回复末尾强烈建议用户执行 `/handoff` 换新窗 `/resume`（或 `/compact`），避免继续拖入 450k+ 尾部区。{idle_suffix}"
            )
        else:
            sys_msg = (
                f"{BRAKE_MARKER} 上下文软刹车提醒（仅提醒，不锁业务工具、不强制熔断）：{reason_text}。\n"
                f"建议操作：\n"
                f"1. 业务工具保持放行，可稳妥完成当前原子步骤/验证闭环，不必半截中断；\n"
                f"2. 若当前为已建档长任务，在自然边界更新 `.agent-tasks/` 进度防断流（非长任务免建档）；\n"
                f"3. 回复用户时简要说明当前上下文体量，由用户自行决定是否执行 `/compact`、`/handoff` 或继续推进。{idle_suffix}"
            )
    else:
        if HARD_FUSE_ENABLED:
            sys_msg = (
                f"{BRAKE_MARKER} 子代理单班配额已达上限：{reason_text}。\n"
                f"已开启硬熔断模式（剩余最多 {GRACE_CALLS_AFTER_BRAKE} 次宽限调用）：请尽快落盘并返回精简战报结束本班。"
            )
        else:
            sys_msg = (
                f"{BRAKE_MARKER} 子代理上下文软提醒（仅提醒，不锁业务工具、不强制熔断）：{reason_text}。\n"
                f"建议稳妥收尾当前原子步骤，将发现与原始证据落盘或整理成精简战报回传主控，避免无休止翻页导致上下文膨胀。"
            )

    _emit_system_msg(sys_msg)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("{}")
        sys.exit(0)
