#!/usr/bin/env python3
"""Subprocess regression tests for iterate_guard.py (PreInvocation & Stop) and context_budget_guard dedup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List

CONFIG_DIR = Path(__file__).resolve().parent.parent
HOOKS_DIR = CONFIG_DIR / "hooks"
TOOLS_DIR = CONFIG_DIR / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from auto_iterate.engine import (  # noqa: E402
    clear_pivot,
    handoff_worker,
    init_task,
    load_task_state,
    log_round,
    pause_for_budget,
    record_heartbeat,
    save_task_state,
    stop_task,
    submit_review,
)

from auto_iterate.store import load_index, save_index  # noqa: E402

ITERATE_HOOK = HOOKS_DIR / "iterate_guard.py"
BUDGET_HOOK = HOOKS_DIR / "context_budget_guard.py"


def _write_transcript(tmp: Path, records: List[Dict[str, Any]], name: str = "tp.jsonl") -> str:
    p = tmp / name
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    return str(p)


def _run_hook(script: Path, payload: Any, env_extra: Dict[str, str]) -> tuple[int, str, Dict[str, Any]]:
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    env = dict(os.environ)
    env.update(env_extra)
    p = subprocess.run(
        [sys.executable, "-B", str(script)],
        input=raw,
        text=True,
        capture_output=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    if p.returncode or not p.stdout.isascii() or len(p.stdout.splitlines()) != 1:
        raise AssertionError(f"Invalid hook exit={p.returncode} stdout={p.stdout!r} stderr={p.stderr!r}")
    out = p.stdout.strip()
    return p.returncode, out, json.loads(out)


class TestIterateGuardHooks(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.idx_path = self.root / "state" / "auto_iterate_index.json"
        self._old_idx = os.environ.get("AGY_AUTO_ITERATE_INDEX")
        self._old_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        os.environ["AGY_AUTO_ITERATE_INDEX"] = str(self.idx_path)
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "sup-001"
        self.env_extra = {"AGY_AUTO_ITERATE_INDEX": str(self.idx_path)}

    def tearDown(self) -> None:
        if self._old_idx is None:
            os.environ.pop("AGY_AUTO_ITERATE_INDEX", None)
        else:
            os.environ["AGY_AUTO_ITERATE_INDEX"] = self._old_idx
        if self._old_cid is None:
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        else:
            os.environ["ANTIGRAVITY_CONVERSATION_ID"] = self._old_cid
        self._td.cleanup()

    def _mock_api(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if method == "CreateConversation":
            return {"conversation": {"id": "worker-gen-1"}}
        if method == "GetConversation":
            return {"id": payload["conversationId"], "state": {"runState": "RUN_STATE_RUNNING"}}
        return {}

    def test_01_normal_conversation_zero_impact_and_pure_ascii_json(self) -> None:
        for ev in ("PreInvocation", "Stop"):
            rc, raw, data = _run_hook(
                ITERATE_HOOK,
                {"hookEventName": ev, "conversationId": "unrelated-conv", "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
                self.env_extra,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(raw.isascii())
            self.assertEqual(data, {})

    def test_02_pre_invocation_tiered_relay_debounce_pivot_freeze_and_budget_dedup(self) -> None:
        frozen = self.ws / "lock.txt"
        frozen.write_text("v1\n", encoding="utf-8")
        init_task(
            slug="hk", goal="g", freeze_files=[str(frozen)],
            workspace=str(self.ws), api_fn=self._mock_api,
        )
        # 0) Below new soft boundary (300k) remains silent
        tp_ok = _write_transcript(self.root, [
            {"type": "USER_INPUT", "created_at": "2026-12-28T05:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "input_tokens": 6000, "cache_read_tokens": 294000},
        ], "ok.jsonl")
        payload = {
            "hookEventName": "PreInvocation",
            "conversationId": "worker-gen-1",
            "invocationNum": 1,
            "transcriptPath": tp_ok,
        }
        rc0, _, d0 = _run_hook(ITERATE_HOOK, payload, self.env_extra)
        self.assertEqual(rc0, 0)
        self.assertEqual(d0, {})

        # 1) Soft boundary (406k) fires once, then debounces on 2nd invocation in same turn
        tp_soft = _write_transcript(self.root, [
            {"type": "USER_INPUT", "created_at": "2026-12-28T05:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "input_tokens": 6000, "cache_read_tokens": 400000},
        ], "soft.jsonl")
        payload = {**payload, "transcriptPath": tp_soft}
        rc1, raw1, d1 = _run_hook(ITERATE_HOOK, payload, self.env_extra)
        self.assertEqual(rc1, 0)
        self.assertTrue(raw1.isascii())
        msg1 = d1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("RELAY_AT_BOUNDARY", msg1)

        _, _, d2 = _run_hook(ITERATE_HOOK, {**payload, "invocationNum": 2}, self.env_extra)
        self.assertEqual(d2, {})

        # 2) Escalate to Urgent (466k) + Pivot + Freeze Tamper in same turn
        log_round(slug="hk", round_id="R1", hypothesis="h1", metric="m", delta="flat", workspace=str(self.ws))
        log_round(slug="hk", round_id="R2", hypothesis="h2", metric="m", delta="flat", workspace=str(self.ws))
        frozen.write_text("tampered\n", encoding="utf-8")
        tp_urg = _write_transcript(self.root, [
            {"type": "USER_INPUT", "created_at": "2026-12-28T05:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "input_tokens": 6000, "cache_read_tokens": 460000},
        ], "urg.jsonl")
        _, _, d3 = _run_hook(ITERATE_HOOK, {**payload, "invocationNum": 3, "transcriptPath": tp_urg}, self.env_extra)
        msg3 = d3["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("FREEZE_TAMPERED", msg3)
        self.assertIn("PIVOT_REQUIRED", msg3)
        self.assertIn("RELAY_URGENT", msg3)

        # Worker lookup must skip unrelated entries within the conversation list.
        index = load_index()
        index["by_conv"]["worker-gen-1"].insert(0, {"role": "supervisor", "slug": "other"})
        save_index(index)
        rc_bg, _, d_bg = _run_hook(BUDGET_HOOK, {**payload, "transcriptPath": tp_urg}, self.env_extra)
        self.assertEqual(rc_bg, 0)
        self.assertEqual(d_bg, {})

    def test_03_stop_hook_bailouts_bounded_nudges_and_supervisor_review_alert(self) -> None:
        init_task(slug="st", goal="g", workspace=str(self.ws), api_fn=self._mock_api)
        base_stop = {
            "hookEventName": "Stop",
            "conversationId": "worker-gen-1",
            "fullyIdle": True,
            "continuationActive": False,
            "terminationReason": "NO_TOOL_CALL",
        }
        # Bailouts: active timer (fullyIdle=False), USER_CANCELED, continuationActive=True
        for override in (
            {"fullyIdle": False},
            {"terminationReason": "USER_CANCELED"},
            {"terminationReason": "ERROR"},
            {"continuationActive": True},
        ):
            _, _, d = _run_hook(ITERATE_HOOK, {**base_stop, **override}, self.env_extra)
            self.assertEqual(d, {}, f"Expected bailout for {override}: {d}")

        # Bailout: active wait lease
        record_heartbeat(slug="st", wait_sec=300, wait_reason="waiting", workspace=str(self.ws))
        _, _, d_lease = _run_hook(ITERATE_HOOK, base_stop, self.env_extra)
        self.assertEqual(d_lease, {})

        # Clear wait lease -> bounded nudges (1st & 2nd continue, 3rd stops cleanly)
        record_heartbeat(slug="st", wait_sec=0, workspace=str(self.ws))
        _, raw1, d1 = _run_hook(ITERATE_HOOK, base_stop, self.env_extra)
        self.assertTrue(raw1.isascii())
        self.assertEqual(d1.get("decision"), "continue")
        _, _, d2 = _run_hook(ITERATE_HOOK, base_stop, self.env_extra)
        self.assertEqual(d2.get("decision"), "continue")
        _, _, d3 = _run_hook(ITERATE_HOOK, base_stop, self.env_extra)
        self.assertEqual(d3, {})

        # Submit review -> worker stops cleanly AND supervisor receives REVIEW_PENDING alert
        submit_review(slug="st", verdict="candidate_done", summary="ok", evidence="e", workspace=str(self.ws))
        _, _, d_after = _run_hook(ITERATE_HOOK, base_stop, self.env_extra)
        self.assertEqual(d_after, {})

        _, _, d_sup = _run_hook(
            ITERATE_HOOK,
            {"hookEventName": "PreInvocation", "conversationId": "sup-001", "invocationNum": 0},
            self.env_extra,
        )
        self.assertIn("REVIEW_PENDING", d_sup["injectSteps"][0]["systemMessage"]["systemMessage"])


    def _pre_tool(self, name: str, args: Dict[str, Any], conv: str = "worker-gen-1") -> Dict[str, Any]:
        return _run_hook(ITERATE_HOOK, {
            "hookEventName": "PreToolUse", "conversationId": conv, "cwd": str(self.ws),
            "toolCall": {"name": name, "args": args},
        }, self.env_extra)[2]

    def _worker_reminder(self, transcript: str, inv: int = 1) -> str:
        data = _run_hook(ITERATE_HOOK, {
            "hookEventName": "PreInvocation", "conversationId": "worker-gen-1",
            "transcriptPath": transcript, "invocationNum": inv,
        }, self.env_extra)[2]
        return data["injectSteps"][0]["systemMessage"]["systemMessage"] if data else ""

    def test_04_pretool_blocks_frozen_file_from_multiple_worker_bindings(self) -> None:
        for slug, filename in (("first", "gate.py"), ("second", "评测 Baseline.txt")):
            frozen = self.ws / filename
            frozen.write_text("frozen", encoding="utf-8")
            init_task(slug=slug, goal="g", freeze_files=[str(frozen)], workspace=str(self.ws), api_fn=self._mock_api)
        case_variant = "评测 BASELINE.TXT" if os.name == "nt" else "评测 Baseline.txt"
        for tool, key, target in (
            ("write_file", "Path", "gate.py"),
            ("edit_file", "AbsolutePath", str(self.ws / case_variant)),
            ("replace_file_content", "TargetFile", "./gate.py"),
            ("multi_replace_file_content", "path", case_variant),
        ):
            with self.subTest(tool=tool):
                denial = self._pre_tool(tool, {key: target})
                self.assertEqual(denial["decision"], "deny")
                self.assertIn("--freeze", denial["reason"])
                self.assertIn("SHA-256", denial["reason"])

        for cmd in (
            'Set-Content -LiteralPath "评测 Baseline.txt" -Value altered',
            f'echo altered >> "{self.ws / "gate.py"}"',
            'python -c "open(\'gate.py\', \'w\').write(\'tampered\')"',
            'git restore -- gate.py',
            'rm ./GATE.PY',
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._pre_tool("run_command", {"CommandLine": cmd})["decision"], "deny")
        for cmd in (
            "python -m pytest gate.py", "Get-FileHash gate.py", "git diff -- gate.py",
            "Remove-Item unrelated-gate.py",
        ):
            self.assertEqual(self._pre_tool("run_command", {"command": cmd}), {"decision": "allow"})
        self.assertEqual(self._pre_tool("write_file", {"Path": "other.txt"}), {"decision": "allow"})

    def test_05_pretool_blocks_superseded_worker_until_terminal_and_allows_readonly(self) -> None:
        init_task(slug="superseded", goal="g", workspace=str(self.ws), api_fn=self._mock_api)

        def next_api(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            if method == "CreateConversation":
                return {"conversation": {"id": "worker-gen-2"}}
            return self._mock_api(method, payload)

        before_handoff = load_index()
        handoff_worker(slug="superseded", reason="relay", next_step="continue", api_fn=next_api)
        after_handoff = load_index()
        save_index(before_handoff)
        self.assertEqual(self._pre_tool("write_file", {"Path": "file.txt"})["decision"], "deny")
        save_index(after_handoff)
        denial = self._pre_tool("write_to_file", {"TargetFile": "file.txt"})
        self.assertEqual(denial["decision"], "deny")
        self.assertIn("Gen 1", denial["reason"])
        self.assertIn("worker-gen-2", denial["reason"])

        for cmd in (
            "git status --short", "git diff -- file.txt", "git --no-pager log -3 --oneline",
            'python -B "C:/some path/auto_iterate.py" check --slug superseded',
            "python auto_iterate.py list", "python auto_iterate.py stop --slug superseded",
        ):
            self.assertEqual(self._pre_tool("run_command", {"command": cmd}), {"decision": "allow"})
        for cmd in (
            "git checkout -- file.txt", "git status; Remove-Item file.txt",
            "git diff --output=file.txt", "git status > file.txt",
            'git log --oneline "$(Remove-Item file.txt)"', "python auto_iterate.py handoff",
        ):
            self.assertEqual(self._pre_tool("run_command", {"command": cmd})["decision"], "deny")

        pause_for_budget("superseded", "deadline_reached")
        self.assertEqual(self._pre_tool("write_file", {"Path": "file.txt"})["decision"], "deny")
        stop_task(slug="superseded")
        self.assertEqual(self._pre_tool("write_file", {"Path": "file.txt"}), {"decision": "allow"})

    def test_06_same_turn_pivot_can_fire_twice_and_urgent_escalates_every_three_calls(self) -> None:
        init_task(slug="again", goal="g", workspace=str(self.ws), api_fn=self._mock_api,
                  thresholds_override={"stagnation_limit": 1, "urgent_calls": 3})
        user = {"type": "USER_INPUT", "created_at": "2026-12-28T05:00:00Z", "content": "/iterate"}
        planner = {"type": "PLANNER_RESPONSE", "input_tokens": 50}
        log_round(slug="again", round_id="R1", hypothesis="h", metric="m", delta="flat")
        tp = _write_transcript(self.root, [user] + [planner] * 3, "escalate.jsonl")
        first = self._worker_reminder(tp)
        self.assertIn("PIVOT_REQUIRED", first)
        self.assertIn("RELAY_URGENT", first)

        clear_pivot(slug="again", new_direction="new")
        log_round(slug="again", round_id="R2", hypothesis="h", metric="m", delta="flat")
        tp = _write_transcript(self.root, [user] + [planner] * 5, "escalate.jsonl")
        second = self._worker_reminder(tp, 2)
        self.assertIn("PIVOT_REQUIRED", second)
        self.assertNotIn("RELAY_URGENT", second)
        self.assertEqual(self._worker_reminder(tp, 3), "")

        tp = _write_transcript(self.root, [user] + [planner] * 6, "escalate.jsonl")
        third = self._worker_reminder(tp, 4)
        self.assertIn("RELAY_URGENT", third)
        self.assertIn("6 步", third)
        self.assertNotIn("PIVOT_REQUIRED", third)

    def test_07_supervisor_aggregates_distinct_task_notices_and_deduplicates(self) -> None:
        frozen = self.ws / "baseline.txt"
        frozen.write_text("initial", encoding="utf-8")
        for slug in ("one", "two", "three"):
            init_task(slug=slug, goal="g", workspace=str(self.ws), spawn_worker=False,
                      freeze_files=[str(frozen)] if slug == "three" else [])
        for slug in ("one", "two"):
            submit_review(slug=slug, verdict="candidate_done", summary=f"review {slug}", evidence="e")
        pause_for_budget("three", "max_total_tokens(10/10)")
        frozen.write_text("tampered", encoding="utf-8")
        payload = {"hookEventName": "PreInvocation", "conversationId": "sup-001", "invocationNum": 0}

        self.assertEqual(_run_hook(ITERATE_HOOK, {**payload, "invocationNum": 1}, self.env_extra)[2], {})
        data = _run_hook(ITERATE_HOOK, payload, self.env_extra)[2]
        msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertEqual(msg.count("REVIEW_PENDING"), 2)
        for label in ("任务 one", "任务 two", "任务 three", "BUDGET_PAUSED", "FREEZE_TAMPERED"):
            self.assertIn(label, msg)
        self.assertEqual(_run_hook(ITERATE_HOOK, payload, self.env_extra)[2], {})

        frozen.write_text("tampered again", encoding="utf-8")
        msg = _run_hook(ITERATE_HOOK, payload, self.env_extra)[2]["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("FREEZE_TAMPERED", msg)
        self.assertNotIn("REVIEW_PENDING", msg)

    def test_08_stop_halts_at_budget_and_worker_is_notified_before_and_after_pause(self) -> None:
        init_task(slug="limit", goal="g", workspace=str(self.ws), api_fn=self._mock_api,
                  thresholds_override={"max_total_tokens": 10})
        sp, state = load_task_state("limit")
        state["cumulative_tokens"] = 10
        save_task_state(sp, state)
        stop = {
            "hookEventName": "Stop", "conversationId": "worker-gen-1",
            "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
        }
        self.assertEqual(_run_hook(ITERATE_HOOK, stop, self.env_extra)[2], {})
        self.assertEqual(load_task_state("limit")[1]["stop_nudge_count"], 0)
        tp = _write_transcript(self.root, [{"type": "USER_INPUT", "created_at": "2026-12-28T05:00:00Z"}])
        self.assertIn("BUDGET_LIMIT", self._worker_reminder(tp))
        self.assertEqual(self._worker_reminder(tp, 2), "")
        pause_for_budget("limit", "max_total_tokens(10/10)")
        self.assertEqual(_run_hook(ITERATE_HOOK, stop, self.env_extra)[2], {})
        tp = _write_transcript(self.root, [{"type": "USER_INPUT", "created_at": "2026-12-28T05:01:00Z"}])
        self.assertIn("BUDGET_LIMIT", self._worker_reminder(tp))

    def test_09_stop_concurrent_processes_share_nudge_limit(self) -> None:
        init_task(slug="parallel-stop", goal="g", workspace=str(self.ws), api_fn=self._mock_api)
        payload = {"hookEventName": "Stop", "conversationId": "worker-gen-1",
                   "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}

        def stop(_: int) -> Dict[str, Any]:
            return _run_hook(ITERATE_HOOK, payload, self.env_extra)[2]

        with ThreadPoolExecutor() as pool:
            results = list(pool.map(stop, range(6)))
        self.assertEqual(sum(r.get("decision") == "continue" for r in results), 2)
        self.assertEqual(load_task_state("parallel-stop")[1]["stop_nudge_count"], 2)

    def test_10_pretool_fail_open_returns_allow_and_bad_input_remains_json(self) -> None:
        self.assertEqual(self._pre_tool("run_command", {"command": "unknown"}, conv="normal"), {"decision": "allow"})
        init_task(slug="bad", goal="g", workspace=str(self.ws), api_fn=self._mock_api)
        payload = {
            "hookEventName": "PreToolUse", "conversationId": "worker-gen-1",
            "toolCall": {"name": "write_file", "args": ["malformed"]},
        }
        self.assertEqual(_run_hook(ITERATE_HOOK, payload, self.env_extra)[2], {"decision": "allow"})
        self.assertEqual(_run_hook(ITERATE_HOOK, "{not json", self.env_extra)[2], {})
        self.assertEqual(_run_hook(ITERATE_HOOK, {"hookEventName": "Stop", "conversationId": "worker-gen-1",
                                               "terminationReason": "NO_TOOL_CALL", "fullyIdle": False}, self.env_extra)[2], {})


    def test_v21_preinvocation_reports_dead_watchdog_once_even_from_unbound_window(self) -> None:
        init_task(slug="orphan", goal="g", workspace=str(self.ws), api_fn=self._mock_api)
        payload = {"hookEventName": "PreInvocation", "conversationId": "unbound", "invocationNum": 0}
        self.assertEqual(_run_hook(ITERATE_HOOK, {**payload, "invocationNum": 1}, self.env_extra)[2], {})
        rc, raw, data = _run_hook(ITERATE_HOOK, payload, self.env_extra)
        self.assertEqual(rc, 0)
        self.assertTrue(raw.isascii())
        msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[AGY_ITERATE:WATCHDOG_DEAD]", msg)
        self.assertIn("orphan", msg)
        self.assertIn("revive", msg)
        self.assertEqual(_run_hook(ITERATE_HOOK, payload, self.env_extra)[2], {})

    def test_v21_preinvocation_ignores_disabled_and_stopped_watchdogs(self) -> None:
        init_task(slug="disabled", goal="g", workspace=str(self.ws), watchdog_disabled=True, spawn_worker=False)
        init_task(slug="stopped", goal="g", workspace=str(self.ws), spawn_worker=False)
        stop_task(slug="stopped")
        payload = {"hookEventName": "PreInvocation", "conversationId": "unbound", "invocationNum": 0}
        self.assertEqual(_run_hook(ITERATE_HOOK, payload, self.env_extra)[2], {})


if __name__ == "__main__":
    unittest.main()
