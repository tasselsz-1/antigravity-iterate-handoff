#!/usr/bin/env python3
"""Standalone unit tests for hooks/context_budget_guard.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUDGET_SCRIPT = REPO_ROOT / "hooks" / "context_budget_guard.py"


def _run_hook(payload: dict | str, env_extra: dict | None = None) -> tuple[int, dict]:
    env = os.environ.copy()
    for key in (
        "AGY_GUARD_TOKEN_LIMIT",
        "AGY_GUARD_URGENT_LIMIT",
        "AGY_GUARD_IDLE_CACHE_TOKENS",
        "AGY_GUARD_IDLE_TTL_SEC",
        "AGY_GUARD_TURN_LIMIT",
        "AGY_GUARD_CYCLE_CALLS",
        "AGY_GUARD_GRACE_CALLS",
        "AGY_GUARD_HARD_FUSE",
        "AGY_AUTO_ITERATE_INDEX",
    ):
        env.pop(key, None)
    if env_extra:
        env.update(env_extra)
    stdin_str = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    proc = subprocess.run(
        [sys.executable, "-B", str(BUDGET_SCRIPT)],
        input=stdin_str,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    data = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
    return proc.returncode, data


def _write_transcript(tmp: Path, records: list[dict], name: str = "transcript.jsonl") -> str:
    p = tmp / name
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    return str(p)


class TestContextBudgetGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.base_env = {"AGY_AUTO_ITERATE_INDEX": str(self.tmp / "empty_index.json")}

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_empty_stdin_fail_open(self) -> None:
        rc, data = _run_hook("", self.base_env)
        self.assertEqual(rc, 0)
        self.assertEqual(data, {})

    def test_default_thresholds_and_copy(self) -> None:
        # 1) Below soft limits (250k tokens, 39 turn invocations, 100 cycle calls) -> silent
        tp_ok = _write_transcript(
            self.tmp,
            [{"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"}]
            + [{"type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 0}] * 99
            + [{"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 245000}],
            "budget_ok.jsonl",
        )
        rc, data = _run_hook(
            {"conversationId": "c-ok", "invocationNum": 39, "transcriptPath": tp_ok},
            self.base_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data, {})

        # 2) Soft token limit (305k >= 300k, < 380k) -> SOFT_BRAKE only
        tp_soft = _write_transcript(
            self.tmp,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 300000},
            ],
            "budget_soft.jsonl",
        )
        rc, data = _run_hook(
            {"conversationId": "c-soft", "invocationNum": 1, "transcriptPath": tp_soft},
            self.base_env,
        )
        self.assertEqual(rc, 0)
        msg_soft = data["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[AGY_CONTEXT_GUARD:SOFT_BRAKE]", msg_soft)
        self.assertNotIn("[AGY_CONTEXT_GUARD:URGENT_HANDOFF]", msg_soft)
        self.assertIn("300.0k", msg_soft)

        # 3) Urgent token limit (385k >= 380k) -> URGENT_HANDOFF
        tp_urg = _write_transcript(
            self.tmp,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 380000},
            ],
            "budget_urg.jsonl",
        )
        rc, data = _run_hook(
            {"conversationId": "c-urg", "invocationNum": 1, "transcriptPath": tp_urg},
            self.base_env,
        )
        self.assertEqual(rc, 0)
        msg_urg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[AGY_CONTEXT_GUARD:URGENT_HANDOFF]", msg_urg)
        self.assertIn("380.0k", msg_urg)
        self.assertIn("450k+", msg_urg)

        # 4) Same-turn escalation from soft to urgent
        tp_esc = _write_transcript(
            self.tmp,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "[AGY_CONTEXT_GUARD:SOFT_BRAKE] reminded"},
                {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 380000},
            ],
            "budget_esc.jsonl",
        )
        rc, data = _run_hook(
            {"conversationId": "c-esc", "invocationNum": 2, "transcriptPath": tp_esc},
            self.base_env,
        )
        self.assertEqual(rc, 0)
        msg_esc = data["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[AGY_CONTEXT_GUARD:URGENT_HANDOFF]", msg_esc)
        self.assertIn("380.0k", msg_esc)

        # 5) Idle cache warning: 230k + 6m idle -> silent; 245k + 6m idle -> IDLE_CACHE_WARN
        tp_idle_low = _write_transcript(
            self.tmp,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>a</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-29T08:01:00Z", "input_tokens": 5000, "cache_read_tokens": 225000},
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:08:00Z", "content": "<USER_REQUEST>b</USER_REQUEST>"},
            ],
            "budget_idle_low.jsonl",
        )
        _, data_low = _run_hook(
            {"conversationId": "c-idle-low", "invocationNum": 0, "transcriptPath": tp_idle_low},
            self.base_env,
        )
        self.assertEqual(data_low, {})

        tp_idle_hit = _write_transcript(
            self.tmp,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>a</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-29T08:01:00Z", "input_tokens": 5000, "cache_read_tokens": 240000},
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:08:00Z", "content": "<USER_REQUEST>b</USER_REQUEST>"},
            ],
            "budget_idle_hit.jsonl",
        )
        _, data_hit = _run_hook(
            {"conversationId": "c-idle-hit", "invocationNum": 0, "transcriptPath": tp_idle_hit},
            self.base_env,
        )
        msg_idle = data_hit["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[AGY_CONTEXT_GUARD:IDLE_CACHE_WARN]", msg_idle)
        self.assertIn("240.0k", msg_idle)

        # 6) Turn limit (40) & cycle planner calls limit (120)
        _, data_turn = _run_hook(
            {"conversationId": "c-turn", "invocationNum": 40, "transcriptPath": tp_ok},
            self.base_env,
        )
        self.assertIn("40 次", data_turn["injectSteps"][0]["systemMessage"]["systemMessage"])

        tp_cycle = _write_transcript(
            self.tmp,
            [{"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"}]
            + [{"type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 0}] * 120,
            "budget_cycle.jsonl",
        )
        _, data_cycle = _run_hook(
            {"conversationId": "c-cycle", "invocationNum": 1, "transcriptPath": tp_cycle},
            self.base_env,
        )
        self.assertIn("120 次", data_cycle["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_optional_hard_fuse_opt_in(self) -> None:
        tp = _write_transcript(
            self.tmp,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "[AGY_CONTEXT_GUARD:SOFT_BRAKE] brake"},
                {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 310000},
                {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 311000},
                {"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 312000},
            ],
            "budget_fuse.jsonl",
        )
        env = dict(self.base_env, AGY_GUARD_HARD_FUSE="1")
        rc, data = _run_hook({"conversationId": "c-fuse", "invocationNum": 4, "transcriptPath": tp}, env)
        self.assertEqual(rc, 0)
        self.assertEqual(data.get("terminationBehavior"), "terminate")


if __name__ == "__main__":
    unittest.main()
