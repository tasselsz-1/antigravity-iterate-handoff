"""CLI entrypoint for the universal resident /iterate self-iteration engine."""

from __future__ import annotations

import argparse
import os
import sys

from .conv_api import call_conv_api
from .engine import (
    archive_completed_workers,
    approve_review,
    clear_pivot,
    format_check_digest,
    handoff_worker,
    init_task,
    list_tasks_summary,
    load_task_state,
    log_round,
    record_heartbeat,
    reject_review,
    restore_snapshot,
    save_snapshot,
    steer_task,
    stop_task,
    submit_review,
)
from .watchdog import revive_dead_watchdogs, run_watchdog_loop, start_watchdog_detached

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="auto_iterate", description="Universal resident /iterate engine")
    ap.add_argument("--workspace", default=None, help="Target workspace root for .agent-tasks/<slug>/")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize a self-iteration task (default: supervisor + Gen 1 + watchdog)")
    p_init.add_argument("--slug", required=True)
    p_init.add_argument("--goal", required=True)
    p_init.add_argument("--title", default=None)
    p_init.add_argument("--acceptance", default="")
    p_init.add_argument("--constraint", action="append", default=[])
    p_init.add_argument("--freeze", action="append", default=[], help="File path to SHA-256 lock")
    p_init.add_argument("--watch-dir", action="append", default=[], help="Directory/file watched for freshness")
    p_init.add_argument("--cleanup", action="append", default=[], help="Mandatory cleanup check before approve")
    p_init.add_argument("--mode", choices=["supervisor", "single"], default="supervisor")
    p_init.add_argument("--model", default="pro")
    p_init.add_argument("--phase", default="phase1_baseline")
    p_init.add_argument("--next-step", default="读取交接单，建立首轮基线与可量化假设后开跑")
    p_init.add_argument("--max-hours", type=float, default=None)
    p_init.add_argument("--max-gen", type=int, default=None)
    p_init.add_argument("--stall-sec", type=int, default=None)
    p_init.add_argument("--soft-tokens", type=int, default=None)
    p_init.add_argument("--urgent-tokens", type=int, default=None)
    p_init.add_argument("--soft-calls", type=int, default=None)
    p_init.add_argument("--urgent-calls", type=int, default=None)
    p_init.add_argument("--stagnation-limit", type=int, default=None)
    p_init.add_argument("--verify-cmd", default="")
    p_init.add_argument("--goal-dir", choices=["higher", "lower"], default="")
    p_init.add_argument("--max-total-tokens", type=int, default=None)
    p_init.add_argument("--no-new-best-limit", type=int, default=None)
    p_init.add_argument("--no-spawn", action="store_true", help="Do not immediately spawn Gen 1 worker")
    p_init.add_argument("--on-cleanup-cmd", action="append", default=[])
    p_init.add_argument("--no-auto-archive", action="store_true")
    p_init.add_argument("--no-watchdog", action="store_true", help="Do not launch background watchdog")
    p_init.add_argument("--poll-sec", type=int, default=90)

    p_hb = sub.add_parser("heartbeat", help="Update phase heartbeat and optional wait lease")
    p_hb.add_argument("--slug", default=None)
    p_hb.add_argument("--phase", default=None)
    p_hb.add_argument("--iteration", default=None)
    p_hb.add_argument("--note", default=None)
    p_hb.add_argument("--wait-sec", type=int, default=None, help="Declare planned sleep duration (0 clears lease)")
    p_hb.add_argument("--wait-reason", default="")
    p_hb.add_argument("--wait-done-file")
    p_hb.add_argument("--wait-log-file")
    p_hb.add_argument("--wait-log-pattern", default="")
    p_hb.add_argument("--wait-pid", type=int)
    p_hb.add_argument("--conv-id", default=None)

    p_rd = sub.add_parser("log-round", help="Log a structured hypothesis-metric-delta iteration round")
    p_rd.add_argument("--slug", default=None)
    p_rd.add_argument("--round", required=True, dest="round_id")
    p_rd.add_argument("--hypothesis", required=True)
    p_rd.add_argument("--metric", required=True)
    p_rd.add_argument("--delta", choices=["improved", "flat", "regressed", "error"])
    p_rd.add_argument("--score", type=float)
    p_rd.add_argument("--goal-dir", choices=["higher", "lower"])
    p_rd.add_argument("--state-hash", default="")
    p_rd.add_argument("--auto-git-hash", action="store_true")
    p_rd.add_argument("--evidence", default="")
    p_rd.add_argument("--next-action", default="")
    p_rd.add_argument("--error-sig", default="")

    p_cp = sub.add_parser("clear-pivot", help="Clear PIVOT_REQUIRED after diagnosis / direction shift")
    p_cp.add_argument("--slug", default=None)
    p_cp.add_argument("--new-direction", required=True)
    p_cp.add_argument("--consulted", default="")

    p_ho = sub.add_parser("handoff", help="Spawn fresh Gen N+1 worker and pass baton")
    p_ho.add_argument("--slug", default=None)
    p_ho.add_argument("--phase", default=None)
    p_ho.add_argument("--iteration", default=None)
    p_ho.add_argument("--reason", default="proactive_context_relay")
    p_ho.add_argument("--next-step", required=True)
    p_ho.add_argument("--feedback", default=None)

    p_sr = sub.add_parser("submit-review", help="Worker submits candidate_done or candidate_exhausted for Supervisor review")
    p_sr.add_argument("--slug", default=None)
    p_sr.add_argument("--verdict", choices=["candidate_done", "candidate_exhausted"], required=True)
    p_sr.add_argument("--summary", required=True)
    p_sr.add_argument("--evidence", required=True)

    p_ap = sub.add_parser("approve", help="Supervisor approves final done or exhausted")
    p_ap.add_argument("--slug", default=None)
    p_ap.add_argument("--verdict", choices=["done", "exhausted"], required=True)
    p_ap.add_argument("--summary", required=True)
    p_ap.add_argument("--cleanup-verified", default="")
    p_ap.add_argument("--include-self", action="store_true")

    p_rj = sub.add_parser("reject", help="Supervisor rejects pending review and spawns surgical next Gen")
    p_rj.add_argument("--slug", default=None)
    p_rj.add_argument("--feedback", required=True)
    p_rj.add_argument("--next-step", required=True)
    p_rj.add_argument("--no-spawn", action="store_true")
    p_rj.add_argument("--reset-stagnation", action="store_true")

    p_st = sub.add_parser("steer", help="Inject mid-flight user/supervisor course correction")
    p_st.add_argument("--slug", default=None)
    p_st.add_argument("--directive", required=True)
    p_st.add_argument("--handoff-now", action="store_true")
    p_st.add_argument("--next-step", default=None)

    p_ck = sub.add_parser("check", help="Print <= 12-line ultra-compact Supervisor check digest")
    p_ck.add_argument("--slug", default=None)
    p_ck.add_argument("--offline", action="store_true", help="Skip live GetConversation API call")

    p_stop = sub.add_parser("stop", help="Emergency stop task and exit watchdog cleanly")
    p_stop.add_argument("--slug", default=None)
    p_stop.add_argument("--reason", default="user_requested")
    p_stop.add_argument("--include-self", action="store_true")

    p_archive = sub.add_parser("archive", help="Archive completed iterate worker conversations")
    p_archive.add_argument("--slug")
    p_archive.add_argument("--all", action="store_true")
    p_archive.add_argument("--dry-run", action="store_true")
    p_archive.add_argument("--include-self", action="store_true")

    p_revive = sub.add_parser("revive", help="Restart dead watchdogs with the current environment")
    p_revive.add_argument("--poll-sec", type=int, default=90)

    p_wd = sub.add_parser("watchdog", help="Run watchdog loop (foreground) or launch detached")
    p_wd.add_argument("--slug", default=None)
    p_wd.add_argument("--poll-sec", type=int, default=90)
    p_wd.add_argument("--detached", action="store_true")

    p_snapshot = sub.add_parser("snapshot", help="Save, restore or list worktree snapshots")
    p_snapshot.add_argument("--slug", required=True)
    p_snapshot.add_argument("--action", required=True, choices=["save", "restore", "list"])
    p_snapshot.add_argument("--label", default="manual")
    p_snapshot.add_argument("--id", default=None)

    sub.add_parser("list", help="List all tracked /iterate tasks")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ws = args.workspace

    if args.cmd == "init":
        th = {
            "max_hours": args.max_hours,
            "poll_sec": args.poll_sec,
            "max_generations": args.max_gen,
            "stall_timeout_sec": args.stall_sec,
            "soft_tokens": args.soft_tokens,
            "urgent_tokens": args.urgent_tokens,
            "soft_calls": args.soft_calls,
            "urgent_calls": args.urgent_calls,
            "stagnation_limit": args.stagnation_limit,
            "max_total_tokens": args.max_total_tokens,
            "no_new_best_limit": args.no_new_best_limit,
        }
        if args.no_auto_archive:
            th["auto_archive_completed"] = False
        res = init_task(
            slug=args.slug,
            goal=args.goal,
            title=args.title,
            acceptance=args.acceptance,
            constraints=args.constraint,
            freeze_files=args.freeze,
            watch_dirs=args.watch_dir,
            cleanup_items=args.cleanup,
            mode=args.mode,
            model=args.model,
            phase=args.phase,
            next_step=args.next_step,
            workspace=ws,
            thresholds_override=th,
            verify_cmd=args.verify_cmd,
            on_cleanup_cmds=args.on_cleanup_cmd,
            watchdog_disabled=args.no_watchdog,
            goal_dir=args.goal_dir,
            spawn_worker=not args.no_spawn,
        )
        wd_info = None
        if not args.no_watchdog:
            wd_info = start_watchdog_detached(slug=res["slug"], poll_sec=args.poll_sec, workspace=ws)
        sp_txt = f" gen1={res['spawned']['new_id']}({res['spawned']['runState']})" if res.get("spawned") else ""
        wd_txt = f" watchdog_pid={wd_info['pid']}" if wd_info else " watchdog=off"
        print(f"INIT_OK slug={res['slug']} mode={res['mode']}{sp_txt}{wd_txt} state={res['state_path']}")
        return 0

    if args.cmd == "heartbeat":
        st = record_heartbeat(
            slug=args.slug, phase=args.phase, iteration=args.iteration, note=args.note,
            wait_sec=args.wait_sec, wait_reason=args.wait_reason, conv_id=args.conv_id, workspace=ws,
            wait_done_file=args.wait_done_file, wait_log_file=args.wait_log_file,
            wait_log_pattern=args.wait_log_pattern, wait_pid=args.wait_pid,
        )
        print(f"HEARTBEAT_OK slug={st['slug']} gen={st['generation']} phase={st['phase']} lease={st.get('wait_lease_until_utc') or 'NONE'}")
        return 0

    if args.cmd == "log-round":
        st = log_round(
            slug=args.slug, round_id=args.round_id, hypothesis=args.hypothesis, metric=args.metric,
            delta=args.delta, evidence=args.evidence, next_action=args.next_action,
            error_sig=args.error_sig, workspace=ws, score=args.score, goal_dir=args.goal_dir,
            state_hash=args.state_hash, auto_git_hash=args.auto_git_hash,
        )
        piv = f" PIVOT_REQUIRED({st['pivot_reason']})" if st["pivot_required"] else ""
        print(f"ROUND_OK slug={st['slug']} round={args.round_id} delta={st['rounds'][-1]['delta']} streak={st['stagnation_streak']}{piv}")
        return 0

    if args.cmd == "clear-pivot":
        st = clear_pivot(slug=args.slug, new_direction=args.new_direction, consulted=args.consulted, workspace=ws)
        print(f"PIVOT_CLEARED slug={st['slug']}")
        return 0

    if args.cmd == "handoff":
        res = handoff_worker(
            slug=args.slug, reason=args.reason, next_step=args.next_step,
            phase=args.phase, iteration=args.iteration, feedback=args.feedback, workspace=ws,
        )
        archived = len(res.get("archived_ids") or [])
        suffix = f" archived={archived}" if archived else ""
        print(f"HANDOFF_OK gen={res['gen']} new_id={res['new_id']} state={res['runState']}{suffix}")
        return 0

    if args.cmd == "submit-review":
        st = submit_review(slug=args.slug, verdict=args.verdict, summary=args.summary, evidence=args.evidence, workspace=ws)
        print(f"SUBMIT_REVIEW_OK slug={st['slug']} status={st['status']} verdict={args.verdict}")
        return 0

    if args.cmd == "approve":
        st = approve_review(
            slug=args.slug, verdict=args.verdict, summary=args.summary,
            cleanup_verified=args.cleanup_verified, workspace=ws, api_fn=call_conv_api,
            include_self=args.include_self,
        )
        print(f"APPROVE_OK slug={st['slug']} status={st['status']}")
        return 0

    if args.cmd == "reject":
        res = reject_review(
            slug=args.slug, feedback=args.feedback, next_step=args.next_step,
            spawn_next=not args.no_spawn, reset_stagnation=args.reset_stagnation, workspace=ws,
        )
        sp_txt = f" gen={res['spawned']['gen']} new_id={res['spawned']['new_id']}" if res.get("spawned") else ""
        print(f"REJECT_OK slug={res['state']['slug']}{sp_txt}")
        return 0

    if args.cmd == "steer":
        res = steer_task(slug=args.slug, directive=args.directive, handoff_now=args.handoff_now, next_step=args.next_step, workspace=ws)
        sp_txt = f" gen={res['spawned']['gen']} new_id={res['spawned']['new_id']}" if res.get("spawned") else ""
        print(f"STEER_OK slug={res['state']['slug']}{sp_txt}")
        return 0

    if args.cmd == "check":
        print(format_check_digest(slug=args.slug, workspace=ws, api_fn=None if args.offline else call_conv_api))
        return 0

    if args.cmd == "stop":
        online = os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        st = stop_task(slug=args.slug, reason=args.reason, workspace=ws,
                       api_fn=call_conv_api if online else None, include_self=args.include_self)
        print(f"STOP_OK slug={st['slug']} sentinel={st['stop_sentinel']}")
        return 0

    if args.cmd == "archive":
        result = archive_completed_workers(
            slug=args.slug, all_tasks=args.all, workspace=ws, api_fn=call_conv_api,
            dry_run=args.dry_run, include_self=args.include_self,
        )
        for task in result["items"]:
            for group, label in (("archived", "ARCHIVED"), ("dry_run_candidates", "WOULD_ARCHIVE"),
                                 ("failed", "ARCHIVE_FAILED")):
                for item in task[group]:
                    detail = f" error={item['error']}" if item.get("error") else ""
                    print(f"{label} slug={task['slug']} conv={item['conv_id']} gen={item['gen']} status={item['status']}{detail}")
        print(
            f"ARCHIVE_OK archived={result['archived_count']} skipped={result['skipped_count']} "
            f"failed={result['failed_count']} dry_run={int(result['dry_run'])}"
        )
        return 0

    if args.cmd == "revive":
        result = revive_dead_watchdogs(workspace=ws, poll_sec=args.poll_sec)
        suffix = " slugs=" + ",".join(result["slugs"]) if result["slugs"] else ""
        print(f"REVIVE_OK revived={result['revived']}{suffix}")
        return 0

    if args.cmd == "watchdog":
        from .store import resolve_state_path
        import json
        slug = args.slug or json.loads(resolve_state_path(None, ws).read_text(encoding="utf-8"))["slug"]
        if args.detached:
            info = start_watchdog_detached(slug=slug, poll_sec=args.poll_sec, workspace=ws)
            print(f"WATCHDOG_DETACHED slug={slug} started={info['started']} pid={info['pid']}")
        else:
            run_watchdog_loop(slug=slug, poll_sec=args.poll_sec, workspace=ws)
        return 0

    if args.cmd == "snapshot":
        if args.action == "save":
            snap = save_snapshot(args.slug, args.label, workspace=ws)
            print(f"SNAPSHOT_SAVED id={snap['id']}")
        elif args.action == "restore":
            print("Applying snapshot to tracked workspace content after Git and freeze checks.", flush=True)
            snap = restore_snapshot(args.slug, args.id, workspace=ws)
            print(f"SNAPSHOT_RESTORED id={snap['id']}")
        else:
            _, state = load_task_state(args.slug, workspace=ws)
            for snap in state.get("snapshots") or []:
                print(f"{snap['id']} | {snap['utc']} | {snap['label']}")
        return 0

    if args.cmd == "list":
        print(list_tasks_summary())
        return 0

    return 2
