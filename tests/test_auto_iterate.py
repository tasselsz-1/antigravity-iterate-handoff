#!/usr/bin/env python3
"""Isolated unit tests for the global resident /iterate self-iteration engine."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from auto_iterate.cli import main as cli_main  # noqa: E402
from auto_iterate.engine import (
    archive_completed_workers,  # noqa: E402
    approve_review,
    check_budget_exceeded,
    clear_pivot,
    format_check_digest,
    handoff_worker,
    init_task,
    load_task_state,
    log_round,
    pause_for_budget,
    record_heartbeat,
    reject_review,
    restore_snapshot,
    save_snapshot,
    save_task_state,
    steer_task,
    stop_task,
    submit_review,
)
from auto_iterate.conv_api import inspect_transcript_path, newest_watch_mtime  # noqa: E402
from auto_iterate.store import (  # noqa: E402
    file_lock, iso_utc, load_index, lookup_conv_binding, lookup_conv_bindings,
    resolve_state_path, save_index, utc_now,
)
from auto_iterate.sidecar_gate import run_gate
from auto_iterate.watchdog import check_wait_signals, revive_dead_watchdogs, run_watchdog_loop, watchdog_tick  # noqa: E402


class _MockConvAPI:
    def __init__(self) -> None:
        self.counter = 0
        self.calls: List[tuple[str, Dict[str, Any]]] = []
        self.states: Dict[str, Dict[str, Any]] = {}

    def __call__(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((method, payload))
        if method == "CreateConversation":
            self.counter += 1
            cid = f"conv-gen-{self.counter:03d}"
            self.states[cid] = {
                "runState": "RUN_STATE_RUNNING",
                "updateTime": iso_utc(),
                "prompt": payload["prompt"][0]["text"],
            }
            return {"conversation": {"id": cid}}
        if method == "GetConversation":
            cid = payload["conversationId"]
            st = self.states.get(cid, {"runState": "RUN_STATE_IDLE", "updateTime": iso_utc()})
            return {"id": cid, "state": {"runState": st["runState"], "updateTime": st["updateTime"]}}
        if method == "UpdateConversation":
            return {"conversation": {"id": payload["conversationId"]}}
        raise AssertionError(f"Unexpected method: {method}")


class TestAutoIterateEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.idx_path = self.root / "index.json"
        self._old_idx = os.environ.get("AGY_AUTO_ITERATE_INDEX")
        self._old_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        os.environ["AGY_AUTO_ITERATE_INDEX"] = str(self.idx_path)
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "sup-conv-000"
        self.api = _MockConvAPI()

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

    def test_01_supervisor_init_freeze_and_tamper_gate(self) -> None:
        frozen = self.ws / "gates.py"
        frozen.write_text("THRESHOLD = 0.99\n", encoding="utf-8")

        res = init_task(
            slug="demo-iter",
            goal="Reach 99% quality",
            acceptance="score >= 0.99",
            freeze_files=[str(frozen)],
            cleanup_items=["release GPU"],
            workspace=str(self.ws),
            api_fn=self.api,
        )
        self.assertEqual(res["mode"], "supervisor")
        self.assertEqual(res["spawned"]["gen"], 1)
        self.assertEqual(res["spawned"]["new_id"], "conv-gen-001")

        # Tampering frozen file must block submit-review
        frozen.write_text("THRESHOLD = 0.50\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            submit_review(
                slug="demo-iter", verdict="candidate_done",
                summary="done", evidence="a.txt", workspace=str(self.ws),
            )

        # Missing freeze file must fail fast on init
        with self.assertRaises(FileNotFoundError):
            init_task(
                slug="missing-freeze", goal="x",
                freeze_files=[str(self.ws / "nope.py")],
                workspace=str(self.ws), spawn_worker=False, api_fn=self.api,
            )

    def test_02_stagnation_detector_and_pivot_clear(self) -> None:
        init_task(slug="stag", goal="g", workspace=str(self.ws), api_fn=self.api)
        st1 = log_round(
            slug="stag", round_id="R1", hypothesis="h1", metric="0.80",
            delta="flat", error_sig="OOM", workspace=str(self.ws),
        )
        self.assertFalse(st1["pivot_required"])

        st2 = log_round(
            slug="stag", round_id="R2", hypothesis="h2", metric="0.80",
            delta="flat", error_sig="OOM", workspace=str(self.ws),
        )
        self.assertTrue(st2["pivot_required"])
        self.assertIn("连续 2 轮", st2["pivot_reason"])

        st3 = clear_pivot(
            slug="stag", new_direction="switch model", consulted="gpt-max", workspace=str(self.ws),
        )
        self.assertFalse(st3["pivot_required"])
        self.assertEqual(st3["stagnation_streak"], 0)

        st4 = log_round(
            slug="stag", round_id="R3", hypothesis="h3", metric="0.96",
            delta="improved", workspace=str(self.ws),
        )
        self.assertEqual(st4["best_metric"], "R3: 0.96")
        self.assertIn("OOM", st4["pivot_reason"])

    def test_03_two_tier_review_blocks_worker_self_approve_and_supports_reject_and_exhausted(self) -> None:
        init_task(
            slug="rev", goal="g", cleanup_items=["disconnect Colab"],
            workspace=str(self.ws), api_fn=self.api,
        )
        # Worker tries to self-approve -> MUST raise PermissionError
        with self.assertRaises(PermissionError):
            approve_review(
                slug="rev", verdict="done", summary="self", cleanup_verified="ok",
                caller_conv_id="conv-gen-001", workspace=str(self.ws),
            )

        st = submit_review(
            slug="rev", verdict="candidate_done", summary="looks good",
            evidence="out.wav", workspace=str(self.ws),
        )
        self.assertEqual(st["status"], "pending_review")

        # Supervisor rejects -> spawns Gen 2 with surgical feedback
        rj = reject_review(
            slug="rev", feedback="timbre still thin", next_step="try S2-Pro",
            caller_conv_id="sup-conv-000", workspace=str(self.ws), api_fn=self.api,
        )
        self.assertEqual(rj["spawned"]["gen"], 2)
        self.assertIn("timbre still thin", self.api.states["conv-gen-002"]["prompt"])

        # Gen 2 submits candidate_exhausted -> Supervisor approves exhausted (requires cleanup_verified)
        submit_review(
            slug="rev", verdict="candidate_exhausted", summary="proven ceiling",
            evidence="report.md", workspace=str(self.ws),
        )
        with self.assertRaises(ValueError):
            approve_review(
                slug="rev", verdict="exhausted", summary="confirmed",
                cleanup_verified="", caller_conv_id="sup-conv-000", workspace=str(self.ws),
            )
        final = approve_review(
            slug="rev", verdict="exhausted", summary="confirmed ceiling",
            cleanup_verified="Colab 0 active sessions", caller_conv_id="sup-conv-000",
            workspace=str(self.ws), api_fn=self.api,
        )
        self.assertEqual(final["status"], "exhausted")
        self.assertTrue(final["path_exhausted"])
        self.assertFalse(final["goal_achieved"])

    def test_04_watchdog_respects_wait_lease_pending_review_and_recovers_stall(self) -> None:
        init_task(
            slug="wd", goal="g",
            thresholds_override={"stall_timeout_sec": 300, "cooldown_sec": 600, "wait_grace_sec": 60},
            workspace=str(self.ws), api_fn=self.api,
        )
        # 1) Active wait lease prevents false-positive recovery even when IDLE > stall_timeout
        record_heartbeat(slug="wd", phase="colab_wait", wait_sec=600, wait_reason="L4 train", workspace=str(self.ws))
        old_ts = iso_utc(utc_now() - dt.timedelta(seconds=900))
        self.api.states["conv-gen-001"] = {"runState": "RUN_STATE_IDLE", "updateTime": old_ts}
        r_lease = watchdog_tick(slug="wd", workspace=str(self.ws), api_fn=self.api)
        self.assertEqual(r_lease["action"], "wait_lease")

        # 2) Clear lease + backdate heartbeat -> watchdog MUST spawn recovery Gen 2
        sp, st = load_task_state("wd", str(self.ws))
        st["wait_lease_until_utc"] = None
        st["last_heartbeat_utc"] = old_ts
        save_task_state(sp, st)
        r_rec = watchdog_tick(slug="wd", workspace=str(self.ws), api_fn=self.api)
        self.assertEqual(r_rec["action"], "spawned")
        self.assertEqual(r_rec["spawned"]["gen"], 2)

        # 3) Pending review -> watchdog must NOT spawn another worker
        submit_review(slug="wd", verdict="candidate_done", summary="s", evidence="e", workspace=str(self.ws))
        r_rev = watchdog_tick(slug="wd", workspace=str(self.ws), api_fn=self.api)
        self.assertEqual(r_rev["action"], "wait_review")

        # 4) Stop sentinel -> watchdog exits cleanly
        stop_task(slug="wd", reason="test_stop", workspace=str(self.ws))
        r_stop = watchdog_tick(slug="wd", workspace=str(self.ws), api_fn=self.api)
        self.assertTrue(r_stop["stop"])

    def test_05_check_digest_bounded_and_steer(self) -> None:
        watch = self.ws / "out"
        watch.mkdir()
        (watch / "sample.log").write_text("ok\n", encoding="utf-8")
        init_task(slug="dig", goal="g", watch_dirs=[str(watch)], workspace=str(self.ws), api_fn=self.api)
        steer = steer_task(
            slug="dig", directive="focus on prosody", handoff_now=True,
            workspace=str(self.ws), api_fn=self.api,
        )
        self.assertEqual(steer["spawned"]["gen"], 2)
        self.assertIn("focus on prosody", self.api.states["conv-gen-002"]["prompt"])

        digest = format_check_digest(slug="dig", workspace=str(self.ws), api_fn=self.api)
        lines = digest.splitlines()
        self.assertLessEqual(len(lines), 12)
        self.assertIn("Gen 2/20", digest)
        self.assertIn("sample.log", digest)


    def _init(self, slug: str, **kwargs: Any) -> Dict[str, Any]:
        return init_task(slug=slug, goal="g", workspace=str(self.ws), api_fn=self.api, **kwargs)

    def _round(self, slug: str, n: int, **kwargs: Any) -> Dict[str, Any]:
        return log_round(
            slug=slug, round_id=f"R{n}", hypothesis="h", metric="quality",
            workspace=str(self.ws), **kwargs,
        )

    def _transcript(self, cid: str, tokens: int) -> None:
        tp = self.root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": tokens}) + "\n", encoding="utf-8")

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.ws), *args], check=True, capture_output=True, encoding="utf-8",
            errors="replace", timeout=15,
        )
        return result.stdout.strip()

    def _git_fixture(self) -> str:
        self._git("init", "-q")
        self._git("config", "core.autocrlf", "false")
        self._git("config", "user.name", "Iterate Test")
        self._git("config", "user.email", "iterate@example.invalid")
        (self.ws / "src.txt").write_bytes(b"baseline\n")
        (self.ws / "locked.txt").write_bytes(b"frozen\n")
        self._git("add", "src.txt", "locked.txt")
        self._git("commit", "-qm", "test fixture")
        return self._git("rev-parse", "HEAD")

    def test_06_schema_upgrade_shared_supervisor_and_worker_tombstone(self) -> None:
        first = self._init("first")
        index = load_index()
        index["schema"] = 1
        index["by_conv"] = {cid: items[0] for cid, items in index["by_conv"].items()}
        save_index(index)
        self.assertEqual(lookup_conv_binding("sup-conv-000")["slug"], "first")
        self.assertEqual(resolve_state_path(), Path(first["state_path"]))

        self._init("second")
        with self.assertRaisesRegex(FileNotFoundError, "--slug"):
            resolve_state_path()
        self.assertEqual(load_index()["schema"], 2)
        handoff_worker(slug="first", reason="manual", next_step="continue", api_fn=self.api)
        shared = lookup_conv_bindings("sup-conv-000")
        self.assertEqual({b["slug"] for b in shared}, {"first", "second"})
        old = lookup_conv_binding("conv-gen-001")
        self.assertEqual((old["role"], old["generation"], old["superseded_by"]), ("superseded", 1, "conv-gen-003"))

        pause_for_budget("first", "deadline_reached")
        self.assertEqual(lookup_conv_binding("conv-gen-001")["role"], "superseded")
        self.assertEqual(lookup_conv_bindings("conv-gen-003"), [])
        self.assertEqual(lookup_conv_bindings("conv-gen-003", include_budget_workers=True)[0]["slug"], "first")
        stop_task(slug="first")
        self.assertEqual(lookup_conv_bindings("conv-gen-001"), [])
        self.assertEqual(lookup_conv_binding("sup-conv-000")["slug"], "second")

    def test_07_cross_process_index_updates_and_lock_cleanup(self) -> None:
        lock = self.root / "fixture.lock"
        with file_lock(lock) as acquired:
            self.assertTrue(acquired)
            with file_lock(lock, timeout_sec=0.01) as duplicate:
                self.assertFalse(duplicate)
        self.assertFalse(lock.exists())
        lock.write_text("0 0\n", encoding="ascii")
        os.utime(lock, (1, 1))
        with file_lock(lock, stale_sec=1) as acquired:
            self.assertTrue(acquired)
        self.assertFalse(lock.exists())

        def launch(slug: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-B", str(TOOLS_DIR / "auto_iterate.py"), "--workspace", str(self.ws),
                 "init", "--slug", slug, "--goal", "parallel", "--no-spawn", "--no-watchdog"],
                capture_output=True, encoding="utf-8", timeout=15,
            )

        slugs = [f"parallel-{n}" for n in range(6)]
        with ThreadPoolExecutor() as pool:
            for result in pool.map(launch, slugs):
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual([b["slug"] for b in lookup_conv_bindings("sup-conv-000")], slugs)
        self.assertFalse(self.idx_path.with_suffix(".lock").exists())
        self.assertFalse(list(self.ws.rglob("iterate_state.lock")))

    def test_08_numeric_best_history_and_same_state_sha(self) -> None:
        self._init("score", goal_dir="higher", thresholds_override={
            "stagnation_limit": 20, "no_new_best_limit": 3,
        })
        rounds = [
            self._round("score", n, score=score, delta="improved" if n > 1 else None)
            for n, score in enumerate((10, 7, 6, 7), 1)
        ]
        state = rounds[-1]
        self.assertEqual([r["delta"] for r in state["rounds"]], ["improved", "regressed", "regressed", "regressed"])
        self.assertEqual(state["best_score"], 10)
        self.assertEqual(state["rounds_since_best"], 3)
        self.assertIn("未刷新历史最佳", state["pivot_reason"])
        state = clear_pivot(slug="score", new_direction="strategy B")
        self.assertEqual(state["rounds_since_best"], 0)
        self._round("score", 5, score=10, state_hash="abc")
        state = self._round("score", 6, score=10 + 1e-10, state_hash="abc")
        self.assertEqual(state["rounds"][-1]["delta"], "flat")
        self.assertIn("Same-SHA", state["pivot_reason"])
        state = self._round("score", 7, score=11, delta="regressed", state_hash="abc")
        self.assertEqual(state["rounds"][-1]["delta"], "improved")
        self.assertEqual(state["best_score"], 11)
        self.assertFalse(state["pivot_required"])

        self._init("lower", goal_dir="lower")
        self._round("lower", 1, score=2)
        self.assertEqual(self._round("lower", 2, score=1)["best_score"], 1)
        self.assertEqual(self._round("lower", 3, score=1.5, delta="error")["rounds"][-1]["delta"], "error")
        with self.assertRaisesRegex(ValueError, "--delta"):
            self._round("lower", 4)

    def test_09_verify_cmd_holds_review_until_success_and_digest_is_bounded(self) -> None:
        frozen = self.ws / "locked.txt"
        frozen.write_text("initial", encoding="utf-8")
        cmd = f'"{sys.executable}" -c "from pathlib import Path; import os; raise SystemExit(0 if Path(\'ready\').is_file() and not os.getenv(\'ANTIGRAVITY_CSRF_TOKEN\') else 7)"'
        self._init("verify", verify_cmd=cmd, freeze_files=[str(frozen)])
        self.assertIn("确定性验收", self.api.states["conv-gen-001"]["prompt"])
        self.assertIn("代码与批处理协同", self.api.states["conv-gen-001"]["prompt"])
        kwargs = dict(slug="verify", verdict="candidate_done", summary="summary\n" * 30, evidence="ready")
        frozen.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Frozen file integrity"):
            submit_review(**kwargs)
        self.assertIsNone(load_task_state("verify")[1]["last_verify"])
        frozen.write_text("initial", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, r"verify_cmd FAILED \(exit=7\)"):
            submit_review(**kwargs)
        state = load_task_state("verify")[1]
        self.assertEqual(state["status"], "running")
        self.assertFalse(state["last_verify"]["passed"])
        self.assertIsNone(state["pending_review"])
        (self.ws / "ready").touch()
        with patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "synthetic-verify-test-token"}):
            state = submit_review(**kwargs)
        self.assertEqual(state["status"], "pending_review")
        self.assertEqual(state["pending_review"]["verify_result"]["exit_code"], 0)
        self.assertNotIn("synthetic-verify-test-token", Path(state["state_path"]).read_text(encoding="utf-8"))
        digest = format_check_digest(slug="verify", api_fn=None)
        self.assertIn("verify=PASS(rc=0)", digest)
        self.assertIn("cum=0", digest)
        self.assertLessEqual(len(digest.splitlines()), 12)
        ledger = Path(state["ledger_path"]).read_text(encoding="utf-8")
        self.assertIn("VERIFY_CMD** FAILED", ledger)
        self.assertIn("VERIFY_CMD** PASS", ledger)

    def test_verify_timeout_persists_failure_and_skips_pending_review(self) -> None:
        cmd = f'"{sys.executable}" -c "import time; time.sleep(0.3)"'
        self._init("verify-timeout", verify_cmd=cmd, thresholds_override={"verify_timeout_sec": 0.05})
        with self.assertRaisesRegex(RuntimeError, r"verify_cmd FAILED \(exit=124\)"):
            submit_review(slug="verify-timeout", verdict="candidate_done", summary="s", evidence="e")
        _, state = load_task_state("verify-timeout")
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state["pending_review"])
        self.assertIn("Timeout after", state["last_verify"]["stderr_tail"])

    def test_10_handoff_token_accounting_budget_seal_and_snapshot_block(self) -> None:
        self._git_fixture()
        self._init("budget", thresholds_override={"max_total_tokens": 100})
        self._transcript("conv-gen-001", 40)
        for i in range(1, 5):
            self._round("budget", i, delta="improved")
        (self.ws / "src.txt").write_bytes(b"latest\n")
        _, state = load_task_state("budget")
        handoff_path = Path(state["handoff_path"])
        with handoff_path.open("a", encoding="utf-8") as fh:
            fh.write("\nMANUAL NOTE\n")
        handoff_worker(
            slug="budget", reason="manual", next_step="next", phase="experiments",
            brain_root=self.root, api_fn=self.api,
        )
        state = load_task_state("budget")[1]
        self.assertEqual(state["history"][0]["tokens"], 40)
        note = handoff_path.read_text(encoding="utf-8")
        self.assertEqual(note.count("<!-- AUTO_SNAPSHOT:BEGIN -->"), 1)
        for expected in ("MANUAL NOTE", "Gen 1", "phase=experiments", "cumulative_tokens=40", "R2:", "R4:", " M src.txt"):
            self.assertIn(expected, note)
        self.assertNotIn("- R1:", note)

        self._transcript("conv-gen-002", 60)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, r"Budget exceeded before handoff: max_total_tokens\(100/100\)"):
                handoff_worker(slug="budget", reason="manual", next_step="next", brain_root=self.root, api_fn=self.api)
        state = load_task_state("budget")[1]
        self.assertEqual(state["status"], "budget_paused")
        self.assertEqual(state["cumulative_tokens"], 100)
        self.assertEqual(state["history"][-1]["tokens"], 60)
        self.assertEqual(self.api.counter, 2)
        self.assertEqual(check_budget_exceeded(state), "max_total_tokens(100/100)")
        self.assertIn("BUDGET! : PAUSED (max_total_tokens(100/100))", format_check_digest(slug="budget", api_fn=None))

    def test_11_watchdog_fresh_artifacts_overdue_recovery_and_budget(self) -> None:
        artifact = self.ws / "job.out"
        artifact.write_text("active", encoding="utf-8")
        self._init("watch", watch_dirs=[str(artifact)], thresholds_override={"max_generations": 2})
        sp, state = load_task_state("watch")
        old = utc_now() - dt.timedelta(seconds=360)
        state["last_heartbeat_utc"] = iso_utc(old)
        save_task_state(sp, state)
        # Missing urgent_tokens in state must fall back to DEFAULT_THRESHOLDS["urgent_tokens"] (460k), not legacy 195k.
        state["thresholds"].pop("urgent_tokens", None)
        save_task_state(sp, state)
        self.api.states["conv-gen-001"].update(runState="RUN_STATE_RUNNING", updateTime=iso_utc(old))
        os.utime(artifact, (old.timestamp(), old.timestamp()))
        self._transcript("conv-gen-001", 250_000)
        self.assertEqual(watchdog_tick(slug="watch", api_fn=self.api, brain_root=self.root)["action"], "ok")

        os.utime(artifact, None)
        self._transcript("conv-gen-001", 470_000)
        self.assertIsNotNone(newest_watch_mtime([str(artifact)]))
        self.assertEqual(watchdog_tick(slug="watch", api_fn=self.api, brain_root=self.root)["action"], "ok")
        os.utime(artifact, (old.timestamp(), old.timestamp()))
        result = watchdog_tick(slug="watch", api_fn=self.api, brain_root=self.root)
        self.assertEqual(result["action"], "spawned")
        state = load_task_state("watch")[1]
        self.assertIn("watchdog_relay_overdue", state["history"][-1]["reason"])
        self.assertEqual(state["cumulative_tokens"], 470_000)
        self.assertIsNone(check_budget_exceeded(state))
        self.assertEqual(check_budget_exceeded(state, for_handoff=True), "max_generations(2/2)")
        self.assertEqual(watchdog_tick(slug="watch", api_fn=self.api)["action"], "budget_paused")
        self.assertEqual(load_task_state("watch")[1]["status"], "budget_paused")

    def test_12_watchdog_api_error_limit_resets_after_success_and_removes_pid(self) -> None:
        self._init("api", thresholds_override={"watchdog_max_api_errors": 2})
        _, state = load_task_state("api")
        good = {"state": {"runState": "RUN_STATE_RUNNING", "updateTime": iso_utc()}}
        failure = OSError("test network unavailable")
        api = Mock(side_effect=[failure, good, failure, failure])
        with patch("auto_iterate.watchdog.time.sleep") as sleep:
            run_watchdog_loop(slug="api", api_fn=api)
        self.assertEqual(api.call_count, 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertFalse(Path(state["watchdog_pid_path"]).exists())
        log = Path(state["watchdog_log"]).read_text(encoding="utf-8")
        self.assertEqual(log.count("WATCHDOG_API_ERROR 1/2"), 2)
        self.assertIn("WATCHDOG_API_DEAD -> exiting to allow clean restart", log)

    def test_13_snapshot_restore_preserves_head_index_and_untracked_and_blocks_freeze(self) -> None:
        head = self._git_fixture()
        frozen = self.ws / "locked.txt"
        self._init("snap", freeze_files=[str(frozen)])
        tracked = self.ws / "src.txt"
        tracked.write_bytes(b"saved work\n")
        added = self.ws / "added.bin"
        added.write_bytes(b"\0saved binary")
        self._git("add", "added.bin")
        stage = self._git("diff", "--cached", "--binary")
        saved = save_snapshot("snap", "good run")
        self.assertEqual(saved["git_head"], head)
        self.assertTrue(Path(saved["patch_path"]).is_file())
        self.assertTrue(Path(saved["patch_path"]).with_suffix(".json").is_file())

        tracked.write_bytes(b"scratch work\n")
        added.write_bytes(b"\0different")
        untracked = self.ws / "user.tmp"
        untracked.write_text("preserve", encoding="utf-8")
        restore_snapshot("snap")
        self.assertEqual(tracked.read_bytes(), b"saved work\n")
        self.assertEqual(added.read_bytes(), b"\0saved binary")
        self.assertEqual(untracked.read_text(encoding="utf-8"), "preserve")
        self.assertEqual(self._git("rev-parse", "HEAD"), head)
        self.assertEqual(self._git("rev-list", "--count", "HEAD"), "1")
        self.assertEqual(self._git("diff", "--cached", "--binary"), stage)

        frozen.write_bytes(b"bad\n")
        unsafe = save_snapshot("snap", "unsafe")
        frozen.write_bytes(b"frozen\n")
        tracked.write_bytes(b"unrestored\n")
        with self.assertRaisesRegex(RuntimeError, "would change frozen file"):
            restore_snapshot("snap", unsafe["id"])
        self.assertEqual(frozen.read_bytes(), b"frozen\n")
        self.assertEqual(tracked.read_bytes(), b"unrestored\n")
        self.assertEqual(self._git("rev-parse", "HEAD"), head)

    def test_14_cli_score_snapshot_and_automatic_git_hash(self) -> None:
        self._git_fixture()

        def cli(*args: str, ok: bool = True) -> subprocess.CompletedProcess:
            result = subprocess.run(
                [sys.executable, "-B", str(TOOLS_DIR / "auto_iterate.py"), "--workspace", str(self.ws), *args],
                capture_output=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(result.returncode == 0, ok, result.stderr)
            return result

        cli("init", "--slug", "cli", "--goal", "g", "--goal-dir", "higher", "--max-total-tokens", "50",
            "--no-new-best-limit", "4", "--verify-cmd", "echo ready", "--no-spawn", "--no-watchdog")
        common = ("log-round", "--slug", "cli", "--hypothesis", "h", "--metric", "quality")
        result = cli(*common, "--round", "R0", ok=False)
        self.assertIn("Pass --delta", result.stderr)
        self.assertIn("delta=improved", cli(*common, "--round", "R1", "--score", "1", "--auto-git-hash").stdout)
        self.assertIn("Same-SHA", cli(*common, "--round", "R2", "--score", "1", "--auto-git-hash").stdout)
        state = load_task_state("cli")[1]
        self.assertEqual(len(state["last_state_hash"]), 12)
        cli(*common, "--round", "R3", "--score", "2", "--state-hash", "explicit-state")
        self.assertEqual(load_task_state("cli")[1]["last_state_hash"], "explicit-state")
        self.assertEqual(state["thresholds"]["max_total_tokens"], 50)
        self.assertEqual(state["thresholds"]["no_new_best_limit"], 4)
        self.assertEqual(state["verify_cmd"], "echo ready")
        self.assertIn("SNAPSHOT_SAVED", cli("snapshot", "--slug", "cli", "--action", "save", "--label", "CLI test").stdout)
        self.assertIn("CLI test", cli("snapshot", "--slug", "cli", "--action", "list").stdout)
        self.assertIn("SNAPSHOT_RESTORED", cli("snapshot", "--slug", "cli", "--action", "restore").stdout)

    def test_15_deadline_budget_pauses_watchdog_before_api_and_non_git_snapshot_is_metadata(self) -> None:
        self._init("deadline")
        sp, state = load_task_state("deadline")
        state["deadline_utc"] = iso_utc(utc_now() - dt.timedelta(seconds=2))
        state["wait_lease_until_utc"] = iso_utc(utc_now() + dt.timedelta(minutes=1))
        save_task_state(sp, state)
        api = Mock(return_value={})
        result = watchdog_tick(slug="deadline", api_fn=api)
        api.assert_called_once_with("UpdateConversation", {
            "conversationId": state["active_conv_id"], "annotations": {"pinned": False},
        })
        self.assertEqual(result["action"], "budget_paused")
        self.assertTrue(result["stop"])
        state = load_task_state("deadline")[1]
        self.assertEqual(state["budget_reason"], "deadline_reached")
        self.assertIsNone(state["wait_lease_until_utc"])
        snap = save_snapshot("deadline")
        self.assertEqual(snap["git_head"], "")
        self.assertEqual(snap["patch_path"], "")
        self.assertTrue((sp.parent / "snapshots" / f"{snap['id']}.json").is_file())


    def test_v21_done_file_releases_wait_and_recovers_after_grace(self) -> None:
        for slug, exists in (("new-done", False), ("old-done", True)):
            self._init(slug, thresholds_override={"early_wake_grace_sec": 1})
            done = self.ws / f"{slug}.json"
            if exists:
                done.touch()
                old = utc_now().timestamp() - 100
                os.utime(done, (old, old))
            state = record_heartbeat(slug=slug, wait_sec=300, wait_done_file=done.name)
            self.assertEqual(check_wait_signals(state), None)
            cid = state["active_conv_id"]
            self.api.states[cid].update(runState="RUN_STATE_IDLE", updateTime=iso_utc(utc_now() - dt.timedelta(minutes=2)))
            done.write_text("finished", encoding="utf-8")
            result = watchdog_tick(slug=slug, api_fn=self.api)
            self.assertEqual(result["action"], "early_wake_grace")
            sp, fresh = load_task_state(slug)
            self.assertIsNone(fresh["wait_lease_until_utc"])
            self.assertEqual(fresh["wait_signals"], {})
            self.assertIn(done.name, fresh["wait_early_done_reason"])
            fresh["last_heartbeat_utc"] = iso_utc(utc_now() - dt.timedelta(minutes=2))
            fresh["wait_early_done_utc"] = iso_utc(utc_now() - dt.timedelta(seconds=10))
            save_task_state(sp, fresh)
            self.assertEqual(watchdog_tick(slug=slug, api_fn=self.api)["action"], "spawned")
            latest = load_task_state(slug)[1]
            self.assertIn("watchdog_early_done_", latest["history"][-1]["reason"])
            self.assertIsNone(latest["wait_early_done_utc"])

    def test_v21_wait_log_offset_rotation_literal_and_dead_pid(self) -> None:
        self._init("signal")
        log = self.ws / "job.log"
        log.write_text("DONE stale\n", encoding="utf-8")
        launcher = TOOLS_DIR / "auto_iterate.py"
        result = subprocess.run(
            [sys.executable, "-B", str(launcher), "heartbeat", "--slug", "signal", "--wait-sec", "300",
             "--wait-log-file", "job.log", "--wait-log-pattern", r"DONE \d+"],
            check=True, capture_output=True, encoding="utf-8",
        )
        self.assertIn("HEARTBEAT_OK", result.stdout)
        state = load_task_state("signal")[1]
        self.assertIsNone(check_wait_signals(state))
        with log.open("a", encoding="utf-8") as fh:
            fh.write("DONE 42\n")
        self.assertEqual(check_wait_signals(state), r"wait_log_matched(DONE \d+)")
        self.assertEqual(watchdog_tick(slug="signal", api_fn=self.api)["action"], "ok")

        log.write_text("historical records" * 20, encoding="utf-8")
        state = record_heartbeat(slug="signal", wait_sec=300, wait_log_file=log.name, wait_log_pattern="[")
        log.write_text("[ new file", encoding="utf-8")
        self.assertEqual(check_wait_signals(state), "wait_log_matched([)")
        state = record_heartbeat(slug="signal", wait_sec=300, wait_pid=42)
        with patch("auto_iterate.watchdog.is_pid_alive", return_value=False):
            self.assertEqual(check_wait_signals(state), "wait_pid_exited(42)")
            watchdog_tick(slug="signal", api_fn=self.api)
        self.assertEqual(load_task_state("signal")[1]["wait_early_done_reason"], "wait_pid_exited(42)")
        self.assertEqual(record_heartbeat(slug="signal")["wait_signals"], {})

    def test_v21_explicit_compact_stall_and_watchdog_recovery(self) -> None:
        self._init("compact")
        sp, state = load_task_state("compact")
        cid = state["active_conv_id"]
        self._transcript(cid, 180000)
        tp = self.root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        old = iso_utc(utc_now() - dt.timedelta(seconds=110))
        planner = {"type": "PLANNER_RESPONSE", "input_tokens": 10000}
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(planner) + "\n")
        self.assertIsNone(inspect_transcript_path(tp)["last_compact_ts"])
        compact = {"type": "USER_INPUT", "created_at": old, "content": "<USER_REQUEST>/compact</USER_REQUEST>"}
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(compact) + "\n")
        self.assertTrue(inspect_transcript_path(tp)["compact_stalled"])
        state["last_heartbeat_utc"] = old
        save_task_state(sp, state)
        self.api.states[cid].update(runState="RUN_STATE_IDLE", updateTime=old)
        self.assertEqual(watchdog_tick(slug="compact", api_fn=self.api, brain_root=self.root)["action"], "spawned")
        self.assertIn("watchdog_compact_stalled_", load_task_state("compact")[1]["history"][-1]["reason"])
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(planner) + "\n")
        self.assertFalse(inspect_transcript_path(tp)["compact_stalled"])

    def test_v21_cleanup_runs_only_on_explicit_task_end_or_budget(self) -> None:
        cmd = f'"{sys.executable}" -c "import sys; print(\'cleanup result\'); sys.exit(8)"'
        for slug, trigger, finish in (
            ("clean-stop", "stop", lambda slug: stop_task(slug=slug)),
            ("clean-budget", "budget_paused", lambda slug: pause_for_budget(slug, "test")),
            ("clean-approve", "approve_done", lambda slug: approve_review(slug=slug, verdict="done", summary="ok")),
        ):
            self._init(slug, on_cleanup_cmds=[cmd])
            state = finish(slug)
            rec = state["last_cleanup_results"][-1]
            self.assertEqual((rec["trigger"], rec["exit_code"], rec["snippet"]), (trigger, 8, "cleanup result"))
            self.assertIn("CLEANUP_CMD", Path(state["ledger_path"]).read_text(encoding="utf-8"))
        self._init("no-clean", on_cleanup_cmds=[cmd], thresholds_override={"watchdog_max_api_errors": 1})
        run_watchdog_loop(slug="no-clean", api_fn=Mock(side_effect=OSError("disconnect")))
        state = load_task_state("no-clean")[1]
        self.assertTrue(state["watchdog_disconnected_utc"])
        self.assertIn("OSError", state["watchdog_disconnect_reason"])
        self.assertEqual(state["last_cleanup_results"], [])
        self.assertIn("WATCHDOG! : DEAD", format_check_digest(slug="no-clean", api_fn=None))

    def test_v21_sidecar_direct_dry_run_disabled_and_fallback_cooldown(self) -> None:
        start, fallback, probe = Mock(return_value={"started": True, "pid": 123}), Mock(return_value=True), Mock(return_value={})
        self.assertEqual(run_gate(api_fn=probe, start_wd_fn=start, fallback_fn=fallback)["action"], "idle")
        gate = subprocess.run([sys.executable, "-B", str(TOOLS_DIR / "auto_iterate" / "sidecar_gate.py")],
                              check=True, capture_output=True, encoding="utf-8")
        self.assertEqual(gate.stdout, "")
        self._init("disabled", watchdog_disabled=True)
        self._init("healthy")
        _, healthy = load_task_state("healthy")
        Path(healthy["watchdog_pid_path"]).write_text(str(os.getpid()), encoding="ascii")
        self.assertEqual(run_gate(api_fn=probe, start_wd_fn=start, fallback_fn=fallback)["action"], "idle")
        probe.assert_not_called()
        start.assert_not_called()
        fallback.assert_not_called()

        self._init("revive")
        sp, state = load_task_state("revive")
        state["watchdog_disconnected_utc"] = iso_utc()
        save_task_state(sp, state)
        dry = run_gate(dry_run=True, api_fn=probe, start_wd_fn=start, fallback_fn=fallback)
        self.assertEqual(dry["revived_slugs"], ["revive"])
        start.assert_not_called()
        self.assertTrue(load_task_state("revive")[1]["watchdog_disconnected_utc"])
        self.assertEqual(run_gate(api_fn=probe, start_wd_fn=start, fallback_fn=fallback)["revived_slugs"], ["revive"])
        self.assertEqual(load_task_state("revive")[1]["watchdog_disconnected_utc"], "")
        self.assertIn("SIDECAR_REVIVED_WATCHDOG", Path(state["watchdog_log"]).read_text(encoding="utf-8"))

        failed = Mock(side_effect=OSError("offline"))
        self.assertEqual(run_gate(api_fn=failed, fallback_fn=fallback)["action"], "fallback")
        self.assertEqual(run_gate(api_fn=failed, fallback_fn=fallback)["action"], "cooldown")
        fallback.assert_called_once_with(["revive"])
        with patch("auto_iterate.watchdog.start_watchdog_detached", start):
            self.assertEqual(revive_dead_watchdogs()["slugs"], ["revive"])


    def _archive_calls(self) -> list[tuple[str, dict]]:
        return [(payload["conversationId"], payload["annotations"]) for method, payload in self.api.calls
                if method == "UpdateConversation" and payload["annotations"].get("archived") is True]

    def _legacy_archive_task(self, slug: str, **kwargs: Any) -> tuple[Path, dict]:
        first = self._init(slug, no_auto_archive=True, **kwargs)
        handoff_worker(slug=slug, reason="legacy", next_step="continue", api_fn=self.api)
        sp, state = load_task_state(slug)
        self.assertEqual(first["state_path"], str(sp))
        state["thresholds"].pop("auto_archive_completed")
        save_task_state(sp, state)
        return sp, state

    def test_v22_handoff_auto_archives_superseded_and_respects_opt_out(self) -> None:
        self._init("archive-handoff")
        sp, state = load_task_state("archive-handoff")
        old_id, sup_id = state["active_conv_id"], state["supervisor_conv_id"]
        state["history"].extend([
            {"conv_id": "legacy-old", "gen": 0, "status": "superseded_earlier"},
            {"conv_id": "legacy-old", "gen": 0, "status": "superseded_duplicate"},
            {"conv_id": sup_id, "gen": 0, "status": "superseded_invalid"},
        ])
        save_task_state(sp, state)
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": old_id}):
            result = handoff_worker(slug="archive-handoff", reason="self", next_step="continue", api_fn=self.api)
        self.assertCountEqual(result["archived_ids"], [old_id, "legacy-old"])
        self.assertIn(("UpdateConversation", {
            "conversationId": result["new_id"],
            "annotations": {"pinned": True, "archived": False, "title": "archive-handoff [Gen 2]"},
        }), self.api.calls)
        self.assertCountEqual(self._archive_calls(), [
            (old_id, {"pinned": False, "archived": True}),
            ("legacy-old", {"pinned": False, "archived": True}),
        ])
        _, fresh = load_task_state("archive-handoff")
        for entry in fresh["history"]:
            if entry["conv_id"] in result["archived_ids"]:
                self.assertTrue(entry["archived"])
                self.assertTrue(entry["archived_utc"])
            else:
                self.assertNotIn("archived", entry)

        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "opt-out-worker"}), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli_main([
                "--workspace", str(self.ws), "init", "--slug", "no-archive", "--goal", "g",
                "--mode", "single", "--no-watchdog", "--no-auto-archive",
            ]), 0)
        _, opt_out = load_task_state("no-archive")
        self.assertFalse(opt_out["thresholds"]["auto_archive_completed"])
        caller = opt_out["active_conv_id"]
        opt_out_result = handoff_worker(slug="no-archive", reason="relay", next_step="continue", api_fn=self.api)
        self.assertEqual(opt_out_result["archived_ids"], [])
        self.assertIn(("UpdateConversation", {"conversationId": caller, "annotations": {"pinned": False}}), self.api.calls)

    def test_v22_approve_and_stop_archive_workers_protect_supervisor_and_single_self(self) -> None:
        for verdict in ("done", "exhausted", "stopped"):
            with self.subTest(verdict=verdict):
                slug = f"archive-{verdict}"
                sp, state = self._legacy_archive_task(slug)
                sup = state["supervisor_conv_id"]
                workers = {h["conv_id"] for h in state["history"]}
                state["history"].append({"conv_id": sup, "status": "completed_invalid"})
                if verdict == "exhausted":
                    state["history"] = [h for h in state["history"] if h["conv_id"] != state["active_conv_id"]]
                save_task_state(sp, state)
                self.api.calls.clear()
                final = (stop_task(slug=slug, api_fn=self.api) if verdict == "stopped" else
                         approve_review(slug=slug, verdict=verdict, summary="ok", api_fn=self.api))
                self.assertEqual(final["status"], verdict)
                self.assertEqual(final["archived_workers"], 2)
                self.assertEqual({cid for cid, _ in self._archive_calls()}, workers)
                self.assertTrue(all(h.get("archived") for h in final["history"] if h["conv_id"] in workers))
                self.assertFalse(any(p.get("conversationId") == sup for _, p in self.api.calls))

        for action in ("approve", "stop"):
            for include_self in (False, True):
                with self.subTest(action=action, include_self=include_self):
                    slug = f"single-{action}-{int(include_self)}"
                    old = f"{slug}-initial"
                    _, state = self._legacy_archive_task(slug, mode="single", supervisor_conv_id=old)
                    caller = state["active_conv_id"]
                    self.api.calls.clear()
                    with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": caller}):
                        if action == "stop":
                            final = stop_task(slug=slug, api_fn=self.api, include_self=include_self)
                        else:
                            final = approve_review(slug=slug, verdict="done", summary="ok", api_fn=self.api,
                                                   include_self=include_self)
                        watchdog_tick(slug=slug, api_fn=self.api)
                    self.assertEqual({cid for cid, _ in self._archive_calls()}, {old, caller} if include_self else {old})
                    self.assertEqual(final["archived_workers"], 2 if include_self else 1)
                    if not include_self:
                        self.assertIn(("UpdateConversation", {
                            "conversationId": caller, "annotations": {"pinned": False},
                        }), self.api.calls)
                        output = io.StringIO()
                        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": caller}), \
                             patch("auto_iterate.cli.call_conv_api", self.api), contextlib.redirect_stdout(output):
                            self.assertEqual(cli_main(["archive", "--slug", slug, "--include-self"]), 0)
                        self.assertIn("ARCHIVE_OK archived=1", output.getvalue())
                        self.assertIn(caller, {cid for cid, _ in self._archive_calls()})

    def test_v22_watchdog_backfills_superseded_and_isolates_archive_errors(self) -> None:
        sp, state = self._legacy_archive_task("backfill", thresholds_override={"watchdog_max_api_errors": 1})
        old = state["history"][0]["conv_id"]
        current = state["active_conv_id"]
        self.api.calls.clear()
        self.assertEqual(watchdog_tick(slug="backfill", api_fn=self.api)["action"], "ok")
        self.assertEqual(self._archive_calls(), [(old, {"pinned": False, "archived": True})])
        self.api.calls.clear()
        self.assertEqual(watchdog_tick(slug="backfill", api_fn=self.api)["action"], "ok")
        self.assertEqual([method for method, _ in self.api.calls], ["GetConversation"])
        self.assertIn("ARCHIVED_WORKERS count=1", Path(state["watchdog_log"]).read_text(encoding="utf-8"))

        _, state = load_task_state("backfill")
        state["history"].extend([
            {"conv_id": "missing-404", "gen": 0, "status": "superseded_old"},
            {"conv_id": "missing-404", "gen": 0, "status": "superseded_duplicate"},
        ])
        save_task_state(sp, state)
        errors = []

        def mock_offline(method: str, payload: dict) -> dict:
            if method == "UpdateConversation" and payload.get("conversationId") == "missing-404":
                errors.append(method)
                raise RuntimeError("404 not found")
            return self.api(method, payload)

        ticks = []

        def finish_after_four_ticks(_: int) -> None:
            ticks.append(1)
            if len(ticks) == 4:
                Path(state["stop_sentinel"]).touch()

        timeout = dt.timedelta(minutes=1)
        self.api.states[current]["updateTime"] = iso_utc(utc_now() + timeout)
        with patch("auto_iterate.watchdog.time.sleep", side_effect=finish_after_four_ticks):
            run_watchdog_loop(slug="backfill", api_fn=mock_offline)
        _, final = load_task_state("backfill")
        self.assertEqual((len(errors), len(ticks)), (3, 4))
        self.assertEqual(final["status"], "stopped")
        self.assertTrue(any(h.get("archived") and h["conv_id"] == current for h in final["history"]))
        self.assertFalse(final["watchdog_disconnected_utc"])
        self.assertNotIn("WATCHDOG_API_DEAD", Path(state["watchdog_log"]).read_text(encoding="utf-8"))
        for entry in (h for h in final["history"] if h["conv_id"] == "missing-404"):
            self.assertEqual(entry.get("archive_attempts"), 3)
            self.assertEqual(entry.get("archive_error"), "RuntimeError")
            self.assertFalse(entry.get("archived"))
        manual = archive_completed_workers(slug="backfill", api_fn=self.api)
        self.assertEqual(manual["archived_count"], 1)
        self.assertTrue(all(h.get("archived") and "archive_error" not in h for h in load_task_state("backfill")[1]["history"]))

        bp, paused = self._legacy_archive_task("budget-archive")
        paused["deadline_utc"] = iso_utc(utc_now() - timeout)
        save_task_state(bp, paused)
        self.api.calls.clear()
        res = watchdog_tick(slug="budget-archive", api_fn=self.api)
        self.assertEqual(res["action"], "budget_paused")
        self.assertEqual([cid for cid, _ in self._archive_calls()], [paused["history"][0]["conv_id"]])
        self.assertIn(("UpdateConversation", {
            "conversationId": paused["active_conv_id"], "annotations": {"pinned": False},
        }), self.api.calls)
        self.assertFalse(load_task_state("budget-archive")[1]["history"][-1].get("archived"))

    def test_v22_archive_cli_discovers_live_and_terminal_tasks_dry_run_and_idempotent(self) -> None:
        live_path, live = self._legacy_archive_task("archive-live")
        terminal_path, _ = self._legacy_archive_task("archive-terminal")
        terminal = stop_task(slug="archive-terminal")
        index = load_index()
        index["by_slug"].pop("archive-terminal")
        index["by_slug"]["damaged"] = {"state_path": 123}
        save_index(index)
        fallback_tasks = self.root / "fallback"
        broken = fallback_tasks / "broken" / "iterate_state.json"
        broken.parent.mkdir(parents=True)
        broken.write_text("{", encoding="utf-8")
        states = {p: p.read_bytes() for p in (live_path, terminal_path)}

        def cli(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli_main(["--workspace", str(self.ws), "archive", *args]), 0)
            return output.getvalue()

        self.api.calls.clear()
        with patch("auto_iterate.engine.DEFAULT_FALLBACK_TASKS_DIR", fallback_tasks), \
             patch("auto_iterate.cli.call_conv_api", self.api):
            preview = archive_completed_workers(all_tasks=True, workspace=str(self.ws), api_fn=self.api, dry_run=True)
            self.assertCountEqual(preview["tasks"], ["archive-live", "archive-terminal"])
            self.assertEqual(sum(len(item["dry_run_candidates"]) for item in preview["items"]), 3)
            self.assertEqual(cli("--all", "--dry-run").count("WOULD_ARCHIVE"), 3)
            self.assertEqual(self.api.calls, [])
            self.assertEqual({p: p.read_bytes() for p in states}, states)

            self.assertIn("ARCHIVE_OK archived=3 skipped=0 failed=0 dry_run=0", cli("--all"))
            expected = {live["history"][0]["conv_id"], *(h["conv_id"] for h in terminal["history"])}
            self.assertEqual({cid for cid, _ in self._archive_calls()}, expected)
            self.assertNotIn(live["active_conv_id"], expected)
            self.assertNotIn(live["supervisor_conv_id"], expected)
            self.assertIn("ARCHIVE_OK archived=0 skipped=3 failed=0 dry_run=0", cli("--all"))
            self.assertEqual(len(self.api.calls), 3)
            self.assertTrue(all(method == "UpdateConversation" for method, _ in self.api.calls))

    def test_v22_archive_protects_active_window_in_another_task(self) -> None:
        _, state = self._legacy_archive_task("old-owner")
        old = state["history"][0]["conv_id"]
        self._init("other-live", mode="single", supervisor_conv_id=old)
        self.api.calls.clear()
        result = archive_completed_workers(slug="old-owner", api_fn=self.api)
        self.assertEqual(result["archived_count"], 0)
        self.assertEqual(result["items"][0]["skipped"][0]["reason"], "other_task")
        self.assertEqual(self.api.calls, [])


if __name__ == "__main__":
    unittest.main()
