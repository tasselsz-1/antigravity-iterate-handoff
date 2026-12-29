#!/usr/bin/env python3
"""End-to-end tests for install.py and skills/long-task-continuity/scripts/pwf_guard.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "install.py"
PWF_SCRIPT = REPO_ROOT / "skills" / "long-task-continuity" / "scripts" / "pwf_guard.py"


class TestInstallerAndPwfGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_installer_install_merge_preserve_and_uninstall(self) -> None:
        cfg = self.tmp / "fake_gemini_config"
        cfg.mkdir()
        hooks_path = cfg / "hooks.json"
        hooks_path.write_text(
            json.dumps({"my-custom-hook": {"PreToolUse": [{"matcher": "*", "hooks": []}]}}),
            encoding="utf-8",
        )

        # Dry run touches nothing
        dry = subprocess.run(
            [sys.executable, "-B", str(INSTALL_SCRIPT), "--config-dir", str(cfg), "--dry-run"],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        self.assertIn("[DRY-RUN]", dry.stdout)
        self.assertFalse((cfg / "tools" / "auto_iterate.py").exists())

        # Real install
        subprocess.run(
            [
                sys.executable, "-B", str(INSTALL_SCRIPT),
                "--config-dir", str(cfg),
                "--python", "/usr/bin/python3",
                "--tz", "UTC",
            ],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        self.assertTrue((cfg / "tools" / "auto_iterate.py").is_file())
        self.assertTrue((cfg / "tools" / "auto_iterate" / "engine.py").is_file())
        self.assertTrue((cfg / "hooks" / "context_budget_guard.py").is_file())
        self.assertTrue((cfg / "hooks" / "iterate_guard.py").is_file())
        for skill in ("iterate", "handoff", "resume", "long-task-continuity"):
            self.assertTrue((cfg / "skills" / skill / "SKILL.md").is_file())

        sidecar = json.loads((cfg / "sidecars" / "iterate-watchdog-keepalive" / "sidecar.json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["args"][0], "CRON_TZ=UTC */5 * * * *")
        self.assertEqual(sidecar["args"][1], "/usr/bin/python3")
        self.assertNotIn("{{", json.dumps(sidecar))

        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("my-custom-hook", hooks)
        self.assertIn("context-budget-guard", hooks)
        self.assertIn("iterate-guard", hooks)
        self.assertTrue(any(cfg.glob("hooks.json.*.bak")))

        # Uninstall preserves custom hook and removes managed components
        subprocess.run(
            [sys.executable, "-B", str(INSTALL_SCRIPT), "--config-dir", str(cfg), "--uninstall"],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        self.assertFalse((cfg / "tools" / "auto_iterate.py").exists())
        self.assertFalse((cfg / "hooks" / "iterate_guard.py").exists())
        self.assertFalse((cfg / "sidecars" / "iterate-watchdog-keepalive").exists())
        hooks_after = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("my-custom-hook", hooks_after)
        self.assertNotIn("context-budget-guard", hooks_after)
        self.assertNotIn("iterate-guard", hooks_after)

    def test_pwf_guard_lifecycle(self) -> None:
        ws = self.tmp / "demo_ws"
        ws.mkdir()

        def run_pwf(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-B", str(PWF_SCRIPT), *args],
                cwd=str(ws),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )

        r_init = run_pwf("init", "demo-task", "--title", "Demo Task", "--goal", "Ship cleanly")
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        tdir = ws / ".agent-tasks" / "demo-task"
        for name in ("task_plan.md", "findings.md", "progress.md"):
            self.assertTrue((tdir / name).is_file())

        r_status = run_pwf("status")
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        self.assertIn("demo-task", r_status.stdout)

        # Incomplete plan fails check-complete
        r_fail = run_pwf("check-complete", "demo-task")
        self.assertNotEqual(r_fail.returncode, 0)

        # Generate handoff.md
        r_handoff = run_pwf("handoff", "demo-task", "--next", "Finish Phase 2")
        self.assertEqual(r_handoff.returncode, 0, r_handoff.stderr)
        handoff_text = (tdir / "handoff.md").read_text(encoding="utf-8")
        self.assertIn("Finish Phase 2", handoff_text)

        # Mark complete + create real artifact -> check-complete passes
        out_file = ws / "output.txt"
        out_file.write_text("verified", encoding="utf-8")
        (tdir / "task_plan.md").write_text(
            "# Task Plan: Demo Task\n\n"
            "## Goal\nShip cleanly\n\n"
            "## Phases\n\n"
            "### Phase 1: Done\n"
            "- [x] Complete everything\n"
            "- **Status:** `complete`\n\n"
            "## Verified Artifacts\n\n"
            "| Artifact Path | Phase | Verification Note |\n"
            "| :--- | :--- | :--- |\n"
            "| `output.txt` | Phase 1 | ok |\n",
            encoding="utf-8",
        )
        r_pass = run_pwf("check-complete", "demo-task")
        self.assertEqual(r_pass.returncode, 0, r_pass.stdout + r_pass.stderr)


if __name__ == "__main__":
    unittest.main()
