# Attribution & Adaptation Notes

## Upstream Source

- **Project**: [OthmanAdi/planning-with-files](https://github.com/OthmanAdi/planning-with-files)
- **License**: MIT License
- **Core Concepts Retained**:
  - Manus-style persistent file-based working memory (`task_plan.md`, `findings.md`, `progress.md`)
  - 7 operational protocols: Create Plan First, The 2-Action Rule, Read Before Decide, Update After Act, Log ALL Errors & 3-Strike Error Protocol, Deterministic Completion Gate, and Anti-Patterns
  - 5-Question Reboot Test for crash / compaction recovery

## Adaptations for Google Antigravity (AGY)

1. **Scoped Task Directory (`.agent-tasks/<task-slug>/`)**: Moved state files out of the project root into a dedicated per-task subfolder so multiple long tasks can coexist cleanly without cluttering the repository root.
2. **Proactive Handoff (`handoff.md`)**: Added a concise `≤ 60`-line one-page handoff protocol inspired by session-continuity workflows, allowing smooth `/compact` or fresh-session transitions before hitting stream timeouts.
3. **AGY Anti-Disconnect Guardrails**: Added explicit rules for batch scriptification (`≥ 8` items), stdout log redirection (`logs/`), chunked read/write, lightweight subagent isolation for multimodal/heavy search, and concurrency capping (`≤ 2`).
4. **Cross-Platform & Sandbox Friendly Tooling**: Replaced shell-specific helper scripts with a zero-dependency cross-platform Python 3 script (`scripts/pwf_guard.py`, UTF-8 + atomic write + disk artifact verification) while keeping native file-tool editing as the default zero-friction path.
5. **Dedicated Workflow Boundary**: Added an explicit non-interference rule so project-specific state-machine skills remain the single source of truth when active.

## License Notice (MIT)

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files, to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, subject to the standard MIT License terms.
