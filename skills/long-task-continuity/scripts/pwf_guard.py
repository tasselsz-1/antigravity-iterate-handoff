#!/usr/bin/env python3
"""
pwf_guard.py - Zero-dependency cross-platform checkpoint, completion gate, and handoff helper.

Adapted for Google Antigravity (AGY) from OthmanAdi/planning-with-files (MIT).
Usage:
    python pwf_guard.py init <task-slug> [--root .] [--title "..."] [--goal "..."] [--force]
    python pwf_guard.py status [--root .] [--task <task-slug>]
    python pwf_guard.py check-complete <task-slug> [--root .] [--strict-artifacts]
    python pwf_guard.py handoff <task-slug> [--root .] [--next "..."]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

TASKS_DIR_NAME = ".agent-tasks"
SKILL_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = SKILL_ROOT / "templates"

PLACEHOLDER_ARTIFACTS = {
    "",
    "path/to/output.ext",
    "file1",
    "file2",
    "n/a",
    "none",
    "-",
}

FALLBACK_TASK_PLAN = """# Task Plan: {title}

- **Task Slug:** `{slug}`
- **Created:** `{now}`
- **Updated:** `{now}`
- **Current Phase:** `Phase 1`

## Goal
{goal}

## Hard Constraints (不可违背红线 — 防 `/compact` 失忆)
- 待补充关键约束

## Phases

### Phase 1: Requirements & Discovery
- [ ] 对齐目标、范围与约束
- [ ] 摸排关键文件/资料，沉淀至 `findings.md`
- **Status:** `in_progress`

### Phase 2: Implementation / Batch Execution
- [ ] 拆分子步骤（每步可独立验证、可幂等重试）
- [ ] 执行微批改动并实时登记产物
- **Status:** `pending`

### Phase 3: Verification & Delivery
- [ ] 运行测试/核验脚本（完整日志落 `logs/`）
- [ ] 核对全部产物真实非空并完成收口
- **Status:** `pending`

## Verified Artifacts (已验证落盘产物)
| Artifact Path | Phase | Verification Note |
| :--- | :--- | :--- |
| `path/to/output.ext` | Phase 2 | 已生成并核验 |

## Decisions Made
| Decision | Rationale |
| :--- | :--- |
| [已拍板方案] | [决策依据] |

## Errors Encountered (3-Strike Tracking)
| Error | Attempt | Resolution / Next Strategy |
| :--- | :--- | :--- |
| [报错摘要] | 1 | [已采取的修复或切换方案] |
"""

FALLBACK_FINDINGS = """# Findings & Decisions: {title}

## Requirements & Scope
- {goal}

## Key Discoveries (代码 / 资料 / 多模态结论)
- 待补充

## Subagent Summaries (子代理落盘摘要)
- 待补充

## Pitfalls & Do-Not-Repeat (踩坑避雷)
- 待补充

## Open Questions
- 待补充
"""

FALLBACK_PROGRESS = """# Progress Log: {title}

## Session: {now}

### Phase 1: Requirements & Discovery
- **Status:** `in_progress`
- **Actions Taken:**
  - 初始化任务状态目录 `.agent-tasks/{slug}/`
- **Files Modified / Created:**
  - `.agent-tasks/{slug}/task_plan.md`

## Test & Verification Results
| Check / Command | Log File | Expected | Actual | Status |
| :--- | :--- | :--- | :--- | :--- |

## 5-Question Reboot Snapshot (断流重启自检快照)
1. **Where am I?** Phase 1
2. **Where am I going?** 完成需求确认与关键摸排
3. **What's the goal?** {goal}
4. **What have I learned?** 见 `findings.md`
5. **What have I done?** 完成初始化建档
"""


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".md", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-")
    if not slug:
        raise ValueError("Task slug cannot be empty.")
    return slug


def load_template(name: str, fallback: str, replacements: Dict[str, str]) -> str:
    tpl_path = TEMPLATES_DIR / name
    if tpl_path.exists():
        text = tpl_path.read_text(encoding="utf-8")
        text = text.replace("<任务名称>", replacements["title"])
        text = text.replace("<task-slug>", replacements["slug"])
        text = text.replace("YYYY-MM-DD HH:MM", replacements["now"])
        if replacements.get("goal") and name == "task_plan.md":
            text = text.replace(
                "用 1–3 句话写清最终交付目标与可验证的验收标准。",
                replacements["goal"],
            )
        return text
    return fallback.format(**replacements)


def extract_section(text: str, heading_prefix: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading_prefix)}[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    m = pattern.search(text)
    return m.group(1).strip() if m else ""


def parse_phases(plan_text: str) -> List[Dict[str, object]]:
    phases: List[Dict[str, object]] = []
    pattern = re.compile(
        r"^###\s+(Phase[^\n]*)\n(.*?)(?=^###\s+Phase|^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    for m in pattern.finditer(plan_text):
        title = m.group(1).strip()
        body = m.group(2)
        status_match = re.search(
            r"\*\*Status:\*\*\s*`?([a-zA-Z_-]+)`?", body, re.IGNORECASE
        )
        status = status_match.group(1).lower() if status_match else "unknown"
        unchecked = re.findall(r"^\s*-\s+\[\s\]\s+(.+)$", body, re.MULTILINE)
        checked = re.findall(r"^\s*-\s+\[[xX]\]\s+(.+)$", body, re.MULTILINE)
        phases.append(
            {
                "title": title,
                "status": status,
                "checked": checked,
                "unchecked": unchecked,
            }
        )
    return phases


def parse_markdown_table_first_col(section_text: str) -> List[Tuple[str, str]]:
    rows: List[Tuple[str, str]] = []
    for line in section_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 2:
            continue
        first = cells[0].strip("` ").strip()
        second = cells[1].strip("` ").strip()
        if not first or first.startswith(":") or set(first) <= {"-", ":"}:
            continue
        if first.lower() in {"artifact path", "decision", "error"}:
            continue
        rows.append((first, second))
    return rows


def is_placeholder_artifact(path_str: str) -> bool:
    low = path_str.strip().lower()
    if low in PLACEHOLDER_ARTIFACTS:
        return True
    if low.startswith("<") and low.endswith(">"):
        return True
    if low.startswith("[") and low.endswith("]"):
        return True
    return False


def verify_artifact_path(workspace_root: Path, artifact_str: str) -> Tuple[bool, str]:
    p = Path(artifact_str)
    resolved = p if p.is_absolute() else (workspace_root / p)
    if not resolved.exists():
        return False, f"missing: {resolved}"
    if resolved.is_file():
        size = resolved.stat().st_size
        if size <= 0:
            return False, f"empty file (0 bytes): {resolved}"
        return True, f"ok ({size} bytes)"
    if resolved.is_dir():
        has_children = any(resolved.iterdir())
        if not has_children:
            return False, f"empty dir: {resolved}"
        return True, "ok (non-empty dir)"
    return True, "ok"


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    slug = sanitize_slug(args.slug)
    task_dir = root / TASKS_DIR_NAME / slug
    logs_dir = task_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    repl = {
        "slug": slug,
        "title": args.title or slug,
        "goal": args.goal or "用 1–3 句话写清最终交付目标与可验证的验收标准。",
        "now": now_str(),
    }

    files = [
        ("task_plan.md", FALLBACK_TASK_PLAN),
        ("findings.md", FALLBACK_FINDINGS),
        ("progress.md", FALLBACK_PROGRESS),
    ]
    created: List[str] = []
    skipped: List[str] = []
    for fname, fb in files:
        dest = task_dir / fname
        if dest.exists() and not args.force:
            skipped.append(fname)
            continue
        atomic_write_text(dest, load_template(fname, fb, repl))
        created.append(fname)

    print(f"[INIT] Task dir: {task_dir}")
    if created:
        print(f"  Created: {', '.join(created)}")
    if skipped:
        print(f"  Skipped (exists, use --force to overwrite): {', '.join(skipped)}")
    return 0


def summarize_task(task_dir: Path) -> str:
    plan_file = task_dir / "task_plan.md"
    if not plan_file.exists():
        return f"- {task_dir.name}: [WARN] missing task_plan.md"
    text = plan_file.read_text(encoding="utf-8")
    phases = parse_phases(text)
    counts = {"complete": 0, "in_progress": 0, "pending": 0, "blocked": 0, "other": 0}
    active: List[str] = []
    checked_total = 0
    item_total = 0
    for ph in phases:
        st = str(ph["status"])
        if st in counts:
            counts[st] += 1
        else:
            counts["other"] += 1
        if st in {"in_progress", "blocked"}:
            active.append(f"{ph['title']} ({st})")
        checked_total += len(ph["checked"])  # type: ignore[arg-type]
        item_total += len(ph["checked"]) + len(ph["unchecked"])  # type: ignore[arg-type]
    mtime = datetime.fromtimestamp(plan_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    has_handoff = "yes" if (task_dir / "handoff.md").exists() else "no"
    active_str = ", ".join(active) if active else ("ALL COMPLETE" if phases and counts["complete"] == len(phases) else "none")
    return (
        f"- {task_dir.name} | phases: {counts['complete']}/{len(phases)} complete "
        f"| items: {checked_total}/{item_total} | active: {active_str} "
        f"| handoff: {has_handoff} | updated: {mtime}"
    )


def cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    base = root / TASKS_DIR_NAME
    if not base.exists():
        print(f"[STATUS] No {TASKS_DIR_NAME}/ directory under {root}")
        return 0
    if args.task:
        tdir = base / sanitize_slug(args.task)
        if not tdir.exists():
            print(f"[ERROR] Task not found: {tdir}", file=sys.stderr)
            return 1
        print(summarize_task(tdir))
        return 0

    dirs = sorted(
        [d for d in base.iterdir() if d.is_dir()],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not dirs:
        print(f"[STATUS] No tasks inside {base}")
        return 0
    print(f"[STATUS] Workspace: {root} ({len(dirs)} task(s))")
    for d in dirs:
        print(summarize_task(d))
    return 0


def cmd_check_complete(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    slug = sanitize_slug(args.slug)
    task_dir = root / TASKS_DIR_NAME / slug
    plan_file = task_dir / "task_plan.md"
    if not plan_file.exists():
        print(f"[FAIL] Missing task plan: {plan_file}", file=sys.stderr)
        return 1

    text = plan_file.read_text(encoding="utf-8")
    phases = parse_phases(text)
    failures: List[str] = []

    if not phases:
        failures.append("No '### Phase ...' sections found in task_plan.md.")
    else:
        for ph in phases:
            if ph["status"] != "complete":
                failures.append(f"Phase not complete: {ph['title']} (status={ph['status']})")
            for item in ph["unchecked"]:  # type: ignore[union-attr]
                failures.append(f"Unchecked item in {ph['title']}: {item}")

    art_section = extract_section(text, "Verified Artifacts")
    art_rows = parse_markdown_table_first_col(art_section)
    real_artifacts = [a for a, _ in art_rows if not is_placeholder_artifact(a)]

    if args.strict_artifacts and not real_artifacts:
        failures.append("No real artifact paths registered in 'Verified Artifacts' table.")

    verified_count = 0
    for art in real_artifacts:
        ok, msg = verify_artifact_path(root, art)
        if ok:
            verified_count += 1
        else:
            failures.append(f"Artifact check failed ({art}): {msg}")

    if failures:
        print(f"[FAIL] Completion gate blocked for '{slug}' ({len(failures)} issue(s)):")
        for f in failures:
            print(f"  - {f}")
        return 1

    print(
        f"[PASS] Completion gate passed for '{slug}': "
        f"{len(phases)}/{len(phases)} phases complete, "
        f"{verified_count} artifact(s) verified on disk."
    )
    return 0


def clean_bullet_lines(section_text: str, limit: int = 5) -> List[str]:
    out: List[str] = []
    for line in section_text.splitlines():
        s = line.strip()
        if not s or s.startswith(">"):
            continue
        if s.startswith("- "):
            item = s[2:].strip()
            if item and not (item.startswith("[") and item.endswith("]")) and item != "待补充":
                out.append(item)
        if len(out) >= limit:
            break
    return out


def cmd_handoff(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    slug = sanitize_slug(args.slug)
    task_dir = root / TASKS_DIR_NAME / slug
    plan_file = task_dir / "task_plan.md"
    findings_file = task_dir / "findings.md"

    if not plan_file.exists():
        print(f"[ERROR] Missing task plan: {plan_file}", file=sys.stderr)
        return 1

    plan_text = plan_file.read_text(encoding="utf-8")
    findings_text = findings_file.read_text(encoding="utf-8") if findings_file.exists() else ""

    title_m = re.search(r"^#\s+Task Plan:\s*(.+)$", plan_text, re.MULTILINE)
    title = title_m.group(1).strip() if title_m else slug
    goal = extract_section(plan_text, "Goal") or "(未填写)"
    goal_one_line = " ".join(line.strip() for line in goal.splitlines() if line.strip())

    constraints = clean_bullet_lines(extract_section(plan_text, "Hard Constraints"), limit=5)
    phases = parse_phases(plan_text)
    completed_phases = [ph for ph in phases if ph["status"] == "complete"]
    active_phase: Optional[Dict[str, object]] = next(
        (ph for ph in phases if ph["status"] in {"in_progress", "blocked"}), None
    )
    if active_phase is None:
        active_phase = next((ph for ph in phases if ph["status"] != "complete"), None)

    art_rows = parse_markdown_table_first_col(extract_section(plan_text, "Verified Artifacts"))
    real_artifacts = [a for a, _ in art_rows if not is_placeholder_artifact(a)]

    dec_rows = parse_markdown_table_first_col(extract_section(plan_text, "Decisions Made"))
    real_decisions = [
        f"{d} ({r})" for d, r in dec_rows if not (d.startswith("[") and d.endswith("]"))
    ][:4]

    pitfalls = clean_bullet_lines(extract_section(findings_text, "Pitfalls"), limit=4)

    next_action = args.next
    if not next_action:
        if active_phase and active_phase["unchecked"]:
            next_action = f"{active_phase['title']} -> {active_phase['unchecked'][0]}"  # type: ignore[index]
        elif active_phase:
            next_action = f"核验并收口 {active_phase['title']}"
        else:
            next_action = "运行 pwf_guard.py check-complete 做最终验收"

    current_label = (
        f"`{active_phase['title']}` (`{active_phase['status']}`)"
        if active_phase
        else "`ALL COMPLETE`"
    )

    lines: List[str] = [
        f"# Session Handoff: {title}",
        "",
        f"- **Task Dir:** `.agent-tasks/{slug}/`",
        f"- **Updated:** `{now_str()}`",
        f"- **Current Phase:** {current_label}",
        "",
        "## 1. Goal & Hard Constraints",
        f"- **Goal:** {goal_one_line}",
    ]
    if constraints:
        lines.append("- **Must Not Break:**")
        for c in constraints:
            lines.append(f"  - {c}")
    else:
        lines.append("- **Must Not Break:** (见 `task_plan.md`)")

    lines.extend(["", "## 2. Completed & Verified (跳过勿重做)"])
    if completed_phases:
        for ph in completed_phases:
            lines.append(f"- [x] `{ph['title']}`")
    else:
        lines.append("- (尚无已完结 Phase)")

    if real_artifacts:
        lines.append(f"- **Key Artifacts:** {', '.join(f'`{a}`' for a in real_artifacts[:8])}")

    lines.extend(["", "## 3. Active Decisions & Pitfalls"])
    if real_decisions:
        for d in real_decisions:
            lines.append(f"- **Decision:** {d}")
    if pitfalls:
        for p in pitfalls:
            lines.append(f"- **Avoid:** {p}")
    if not real_decisions and not pitfalls:
        lines.append("- (暂无特殊记录，详见 `findings.md`)")

    resume_prompt = (
        f"读取 `.agent-tasks/{slug}/handoff.md` 和 `task_plan.md`，"
        f"核验已落盘产物后，跳过已完成项，直接从上述 Next Action 继续。"
    )
    lines.extend(
        [
            "",
            "## 4. Exact Next Action (断点第一刀)",
            "1. 先核验磁盘状态（`git status` 与最近产物非空，确认中断前未留半成品）。",
            f"2. 立即执行：{next_action}",
            "",
            "## 5. Resume Prompt (复制给新会话或 `/compact` 后使用)",
            f"> {resume_prompt}",
            "",
        ]
    )

    handoff_file = task_dir / "handoff.md"
    atomic_write_text(handoff_file, "\n".join(lines))
    print(f"[HANDOFF] Written: {handoff_file}")
    print(f"[RESUME PROMPT] {resume_prompt}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-dependency checkpoint, completion gate, and handoff helper for AGY."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .agent-tasks/<slug>/ files")
    p_init.add_argument("slug", help="Task slug (e.g. 20261123-auth-refactor)")
    p_init.add_argument("--root", default=".", help="Workspace root directory")
    p_init.add_argument("--title", default="", help="Human-readable task title")
    p_init.add_argument("--goal", default="", help="Goal statement")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing files")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="Show summary of tasks under .agent-tasks/")
    p_status.add_argument("--root", default=".", help="Workspace root directory")
    p_status.add_argument("--task", default="", help="Optional single task slug")
    p_status.set_defaults(func=cmd_status)

    p_check = sub.add_parser("check-complete", help="Verify all phases and artifacts before finishing")
    p_check.add_argument("slug", help="Task slug")
    p_check.add_argument("--root", default=".", help="Workspace root directory")
    p_check.add_argument(
        "--strict-artifacts",
        action="store_true",
        help="Fail if no real artifact path is registered",
    )
    p_check.set_defaults(func=cmd_check_complete)

    p_handoff = sub.add_parser("handoff", help="Generate concise one-page handoff.md")
    p_handoff.add_argument("slug", help="Task slug")
    p_handoff.add_argument("--root", default=".", help="Workspace root directory")
    p_handoff.add_argument("--next", default="", help="Explicit next action override")
    p_handoff.set_defaults(func=cmd_handoff)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
