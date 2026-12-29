"""Official Antigravity ConversationService client, transcript telemetry, and worker prompts."""

from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .store import BRAIN_ROOT, parse_iso

DEFAULT_ALERT_PATTERNS = (
    "SOFT_BRAKE",
    "RELAY_URGENT",
    "RuntimeError",
    "Traceback",
    "CUDA out of memory",
    "429",
    "BLOCKED",
    "会话太多",
)

SKIP_WATCH_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    "extracted", "f0", "f0nsf", "sliced_audios", "sliced_audios_16k",
    "0_gt_wavs", "1_16k_wavs", "2a_f0", "2b-f0nsf", "3_feature768",
}

COMPACT_DROP_RATIO = 0.65
COMPACT_DROP_MIN_TOKENS = 20_000


def call_conv_api(method: str, payload: Dict[str, Any], timeout: int = 30) -> Dict[str, Any]:
    """Call local Antigravity ConversationService via in-memory env vars only."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        raise RuntimeError(
            "Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN in environment."
        )
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def inspect_transcript_path(
    transcript_path: Path,
    alert_patterns: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "exists": False,
        "steps": 0,
        "cycle_calls": 0,
        "planner_calls_in_turn": 0,
        "total_tokens": 0,
        "cache_tokens": 0,
        "last_ts": None,
        "prev_turn_ts": None,
        "last_user_ts": None,
        "last_type": None,
        "last_compact_ts": None,
        "compact_stalled": False,
        "alerts": [],
    }
    if not transcript_path or not transcript_path.is_file():
        return empty

    records: List[Dict[str, Any]] = []
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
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

    # Detect most recent /compact reset boundary.
    cycle_start = 0
    last_compact_ts = None
    prev_tokens = 0
    for idx, rec in enumerate(records):
        stype = str(rec.get("type") or "").upper()
        if any(k in stype for k in ("COMPACT", "COMPRESS", "CHECKPOINT", "SUMMARY", "TRUNCATE")):
            ts = parse_iso(rec.get("created_at"))
            last_compact_ts = ts.timestamp() if ts else None
            cycle_start = idx + 1
            prev_tokens = 0
            continue
        if stype == "USER_INPUT":
            raw = str(rec.get("content") or "")
            body = raw
            if "<USER_REQUEST>" in raw and "</USER_REQUEST>" in raw:
                body = raw.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0].strip()
            if body.lower().startswith("/compact"):
                ts = parse_iso(rec.get("created_at"))
                last_compact_ts = ts.timestamp() if ts else None
                cycle_start = idx + 1
                prev_tokens = 0
                continue
        if stype == "PLANNER_RESPONSE":
            cur = _safe_int(rec.get("input_tokens")) + _safe_int(rec.get("cache_read_tokens"))
            if cur > 0:
                if (
                    prev_tokens > 0
                    and cur < int(prev_tokens * COMPACT_DROP_RATIO)
                    and (prev_tokens - cur) >= COMPACT_DROP_MIN_TOKENS
                ):
                    cycle_start = idx
                prev_tokens = cur

    cycle_records = records[cycle_start:]
    cycle_calls = 0
    total_tokens = 0
    cache_tokens = 0
    last_user_idx = -1
    last_user_ts = None
    last_ts = None
    last_type = None

    for idx, rec in enumerate(cycle_records):
        stype = str(rec.get("type") or "").upper()
        last_ts = rec.get("created_at") or last_ts
        last_type = rec.get("type") or last_type
        if stype == "USER_INPUT":
            last_user_idx = idx
            ts = parse_iso(rec.get("created_at"))
            if ts is not None:
                last_user_ts = ts.timestamp()
        elif stype == "PLANNER_RESPONSE":
            cycle_calls += 1
            in_tok = _safe_int(rec.get("input_tokens"))
            c_tok = _safe_int(rec.get("cache_read_tokens"))
            if in_tok + c_tok > 0:
                total_tokens = in_tok + c_tok
                cache_tokens = c_tok

    prev_turn_ts = None
    if last_user_idx > 0:
        for rec in reversed(cycle_records[:last_user_idx]):
            if str(rec.get("type") or "").upper() == "PLANNER_RESPONSE":
                ts = parse_iso(rec.get("created_at"))
                if ts is not None:
                    prev_turn_ts = ts.timestamp()
                    break

    turn_records = cycle_records[last_user_idx + 1 :] if last_user_idx >= 0 else cycle_records
    planner_calls_in_turn = sum(
        1 for rec in turn_records if str(rec.get("type") or "").upper() == "PLANNER_RESPONSE"
    )

    pats = tuple(alert_patterns or DEFAULT_ALERT_PATTERNS)
    alerts: List[str] = []
    for rec in records[-20:]:
        blob = f"{rec.get('content', '')} {rec.get('thinking', '')}"
        for pat in pats:
            if pat in blob and pat not in alerts:
                alerts.append(pat)

    return {
        "exists": True,
        "steps": len(records),
        "cycle_calls": cycle_calls,
        "planner_calls_in_turn": planner_calls_in_turn,
        "total_tokens": total_tokens,
        "cache_tokens": cache_tokens,
        "last_ts": last_ts,
        "prev_turn_ts": prev_turn_ts,
        "last_user_ts": last_user_ts,
        "last_type": last_type,
        "last_compact_ts": last_compact_ts,
        "compact_stalled": last_compact_ts is not None and cycle_calls == 0,
        "alerts": alerts,
    }


def inspect_worker_transcript(
    conv_id: str,
    brain_root: Optional[Path] = None,
    alert_patterns: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    root = brain_root or BRAIN_ROOT
    tp = root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    return inspect_transcript_path(tp, alert_patterns=alert_patterns)


def _newest_watch_file(watch_dirs: List[str]) -> Tuple[Optional[Path], Optional[Path], float]:
    newest_path: Optional[Path] = None
    newest_base: Optional[Path] = None
    newest_mtime = float("-inf")
    for raw in watch_dirs or []:
        base = Path(raw)
        if not base.exists():
            continue
        if base.is_file():
            try:
                mt = base.stat().st_mtime
            except OSError:
                continue
            if mt > newest_mtime:
                newest_mtime = mt
                newest_path = base
                newest_base = base.parent
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.casefold() not in SKIP_WATCH_DIRS]
            for fn in files:
                fp = Path(root) / fn
                try:
                    mt = fp.stat().st_mtime
                except OSError:
                    continue
                if mt > newest_mtime:
                    newest_mtime = mt
                    newest_path = fp
                    newest_base = base
    return newest_path, newest_base, newest_mtime


def newest_watch_mtime(watch_dirs: List[str]) -> Optional[dt.datetime]:
    newest_path, _, mtime = _newest_watch_file(watch_dirs)
    return dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc) if newest_path else None


def newest_watch_activity(watch_dirs: List[str]) -> Tuple[str, float]:
    newest_path, newest_base, newest_mtime = _newest_watch_file(watch_dirs)
    if not newest_path or not newest_base:
        return ("NONE", -1.0)
    age_min = round((time.time() - newest_mtime) / 60.0, 1)
    try:
        rel = str(newest_path.relative_to(newest_base))
    except ValueError:
        rel = newest_path.name
    return (rel, age_min)


def build_worker_prompt(
    state: Dict[str, Any],
    gen: int,
    reason: str,
    next_step: str,
    cli_path: str,
    feedback: Optional[str] = None,
) -> str:
    slug = state["slug"]
    mode = state.get("mode", "supervisor")
    phase = state.get("phase", "init")
    goal = state.get("goal", "")
    criteria = state.get("acceptance_criteria", "")
    constraints = state.get("hard_constraints", [])
    frozen = list((state.get("frozen_files") or {}).keys())
    directives = state.get("directives") or []
    cleanup = state.get("cleanup_checklist") or []

    lines = [
        f"/goal [第 {gen} 棒自主迭代 · {slug} · {phase}]（触发原因：{reason}）",
        "",
        f"总目标：{goal}",
    ]
    if criteria:
        lines.append(f"验收标准（达到或实证路径无解前严禁降标）：{criteria}")
    if constraints:
        lines.append("不可违背硬约束：")
        for c in constraints:
            lines.append(f"- {c}")
    if frozen:
        lines.append("SHA-256 冻结防篡改文件（严禁修改或弱化）：")
        for fpath in frozen:
            lines.append(f"- {fpath}")
    if directives:
        lines.append("总管/用户最新纠偏指令（最高优先级）：")
        for d in directives[-3:]:
            lines.append(f"- [{d.get('utc', '')}] {d.get('text', '')}")
    if feedback:
        lines.append("")
        lines.append(f"【总管打回返修意见（必先解决）】\n{feedback}")

    lines.extend([
        "",
        "请第一时间按顺序执行：",
        f"1. 读取交接档案：{state['handoff_path']}、{state['ledger_path']}、{state['state_path']}",
        f"2. 立即刷新心跳：python -B \"{cli_path}\" heartbeat --slug {slug} --phase \"{phase}\" --note \"Gen {gen} took over\"",
        f"3. 立即推进首步：{next_step}",
        "",
        "常驻自迭代五条铁律（钩子自动监管）：",
        f"- 【假设驱动 + 停滞强制换思路】每轮结束必跑 log-round（记录假设/指标/delta/证据）；连续 {state.get('thresholds', {}).get('stagnation_limit', 2)} 轮无提升自动触发 PIVOT_REQUIRED，必须先跨智囊诊断或换架构（再跑 clear-pivot），严禁原地微调空烧额度。",
        f"- 【等待租约防看门狗误杀】若调用 schedule 等待长作业（如 Colab/训练/构建），休眠前必跑 heartbeat --slug {slug} --wait-sec <秒数> --wait-reason \"...\"，并登记 --wait-done-file、--wait-log-file + --wait-log-pattern 或 --wait-pid 以提前唤醒。远程云算力/后台长作业优先脱离会话运行并配置自动资源释放，避免换棒或断连时算力空烧。",
        f"- 【阶段边界主动换棒】活动工兵窗口严禁运行 /compact，上下文压缩一律用 handoff 换棒。收到 [AGY_ITERATE:RELAY_AT_BOUNDARY] 在当前原子步骤收尾、后台任务稳妥后主动交棒；收到 [AGY_ITERATE:RELAY_URGENT] 立刻更新 handoff.md 与账本、取消本窗定时器并运行：",
        f"  python -B \"{cli_path}\" handoff --slug {slug} --phase \"<下阶段>\" --reason proactive_context_relay --next-step \"<下棒精确首步>\"",
        "  确认新棒 RUN_STATE_RUNNING 后本窗立刻体面停止。",
        "- 【代码与批处理协同】大型代码重构、批量修补、单测或机械批处理优先借助外部编码代理或带断点续跑的本地脚本协同执行；涉及隐私/敏感内容严禁外发，主窗专注架构定界、门禁复核与迭代决策。",
    ])
    if mode == "supervisor":
        lines.append(
            f"- 【双层验收红线（禁自判结案）】工兵无权单方面标 DONE/EXHAUSTED！当你确信已达标或已实证当前路线无解时，先核验并清理资源，再执行："
            f" python -B \"{cli_path}\" submit-review --slug {slug} --verdict <candidate_done|candidate_exhausted> --summary \"...\" --evidence \"<产物与指标路径>\" 交由总管独立盲审拍板。"
        )
    else:
        lines.append(
            f"- 【结案】达标或实证无解时执行 python -B \"{cli_path}\" approve --slug {slug} --verdict <done|exhausted> --summary \"...\" --cleanup-verified \"...\"。"
        )
    if state.get("verify_cmd"):
        lines.append(f"- 【确定性验收】submit-review 提交 candidate_done 时会在工作区强制执行验收命令：{state['verify_cmd']}。命令通过后才能提交。")
    if cleanup:
        lines.append("结案前必须核验的资源清理项：" + "；".join(cleanup))
    return "\n".join(lines)
