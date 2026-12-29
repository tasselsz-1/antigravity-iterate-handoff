# Antigravity Auto-Iterate & Lossless Handoff Kit (`antigravity-iterate-handoff`)

[中文文档](./README.md) | [English Documentation](./README_EN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/Dependencies-Pure%20Stdlib-brightgreen.svg)](#installation--uninstall)

A global long-task continuity and autonomous self-iteration toolkit for **Google Antigravity (AGY)**, combining two modular systems that work independently or together:

1. **`/iterate` Global Resident Self-Iteration Engine (V2.2)**: Built for long-running unattended optimization, debugging, research, and engineering loops that must run until acceptance criteria are met or proven infeasible — featuring a **two-tier Supervisor + `Gen 1..N` Worker lossless baton relay**, event-driven watchdog, zero-token server-restart keepalive sidecar, anti-oscillation/stagnation breaker, SHA-256 frozen baselines, deterministic `--verify-cmd`, automatic lossless worker archiving, and 3-stage hooks with **O(1) zero overhead on regular conversations**.
2. **`/handoff` + `/resume` + `long-task-continuity` Lossless Session Continuity**: Built for everyday multi-phase tasks — externalizing volatile conversation context into `.agent-tasks/<slug>/` (`task_plan.md`, `findings.md`, `progress.md`, `handoff.md`), paired with a `PreInvocation` context-budget & cold-cache advisory hook for **1–2 step clean wrap-up, disk-verified fresh-window resume, and 5-Question zero-amnesia recovery**.

---

## Why This Toolkit?

Relying solely on in-place `/compact` across long agent sessions hits four recurring failure modes:

| Failure Mode | Plain Single-Window `/compact` | How This Toolkit Solves It |
| :--- | :--- | :--- |
| **Context Drift & Stream Drops** | After 3–4 compactions hard constraints blur; `380k–450k+` contexts or >5m idle cold resumes frequently trigger `unexpected EOF` | `context_budget_guard.py` gives tiered advisories (`300k` / `380k` / `240k+5m`); `/handoff` snapshots a ≤60-line handoff sheet; `/iterate` bans `/compact` on workers and relays cleanly to fresh `Gen N+1` at phase boundaries |
| **Unattended Stalls & Restarts** | Workers stall, pause after accidental `/compact`, get killed during long remote jobs, or lose monitoring after a server restart | `watchdog.py` handles event-driven `wait_lease` early wake, 90s accidental-compact rescue, and stall recovery; `sidecar_gate.py` revives dead watchdogs every 5m at zero tokens |
| **Oscillation & Benchmark Hacking** | Agents bounce A→B→A without progress, edit evaluation scripts to pass, or self-declare success | `log-round` tracks metric deltas & git SHAs to trigger `PIVOT_REQUIRED`; `--freeze` enforces SHA-256 + `PreToolUse` write blocking; `submit-review` runs `--verify-cmd`, and only the Supervisor can `approve` |
| **Sidebar Window Explosion** | Multi-generation relays pile up dozens of completed worker chats | Lossless auto-archive (`UpdateConversation(pinned=False, archived=True)`) tidies finished workers automatically without ever deleting history, strictly protecting supervisor, active, and cross-task windows |

---

## Architecture Overview

```mermaid
flowchart TB
    User["User Command<br/>/iterate · /handoff · /resume"] --> Mode{"Workflow Mode"}

    Mode -- "Interactive Multi-Phase Task" --> Handoff["/handoff Fast Flush<br/>(≤60-line handoff.md + 3-file state)"]
    Handoff --> Disk[".agent-tasks/&lt;slug&gt;/<br/>Disk Source of Truth"]
    Disk --> Resume["/resume Fresh Window<br/>(Read-Only Verification + 5-Question)"]
    CBG["hooks/context_budget_guard.py<br/>PreInvocation Budget &amp; Cold-Cache Guard"] -. "300k / 380k / 240k+5m" .-> Handoff

    Mode -- "Unattended Autonomous Loop" --> Sup["Supervisor Window<br/>init / check(≤12 lines) / steer / approve / reject"]
    Sup --> Engine["tools/auto_iterate/<br/>State Machine · Locks · Pivot · Auto-Archive"]
    Engine --> Worker["Worker Gen 1..N<br/>heartbeat · log-round · handoff · submit-review"]
    Worker <--> Disk
    IG["hooks/iterate_guard.py<br/>PreToolUse · PreInvocation · Stop"] -. "Freeze Lock · Split-Brain Guard · Relay" .-> Worker
    WD["watchdog.py<br/>Event-Driven Background Watchdog"] -. "Early Wake · Rescue · Backfill Archive" .-> Worker
    SC["sidecars/iterate-watchdog-keepalive<br/>5-Min Zero-Token Restart Keepalive"] -. "Direct Revive / Cooldown Fallback" .-> WD
```

---

## Core Components

### 1. `/iterate` Global Resident Self-Iteration Engine (`tools/auto_iterate/`)

- **Two-Tier Supervisor Mode (Default)** & **Single-Window Mode (`--mode single`)**: Keeps the initiating chat lightweight as a Supervisor while fresh `Gen 1..N` worker conversations execute iterative experiments and pass batons cleanly.
- **7 Slash Commands**: `/iterate`, `/iterate status`, `/iterate handoff`, `/iterate review`, `/iterate steer`, `/iterate archive`, `/iterate stop`.
- **16 CLI Subcommands** (`tools/auto_iterate.py`): `init`, `heartbeat`, `log-round`, `clear-pivot`, `handoff`, `submit-review`, `approve`, `reject`, `steer`, `check`, `stop`, `archive`, `revive`, `watchdog`, `snapshot`, `list`.
- **Anti-Oscillation & Pivot Breaker**: `log-round --score <val> --auto-git-hash` automatically scores progress (`higher`/`lower`), detects A→B→A oscillation and same-SHA spinning, and locks the worker into `PIVOT_REQUIRED` until an architectural change is diagnosed (`clear-pivot`). Worktree `snapshot save|restore|list` avoids polluting git commits.
- **Frozen Baselines & Deterministic Verification**: `--freeze` hashes immutable benchmarks/tests and enforces `PreToolUse` write blocking; `submit-review` re-verifies hashes and runs `--verify-cmd` in a token-redacted subprocess before allowing `PENDING_REVIEW`.
- **Event-Driven Wait Leases**: Before sleeping on long jobs (training, builds, remote GPUs), workers call `heartbeat --wait-sec <N> --wait-done-file <path> [--wait-log-file <path> --wait-log-pattern <regex>] [--wait-pid <pid>]`. The watchdog wakes the task early as soon as completion signals arrive.
- **Zero-Token Restart Keepalive (`sidecar_gate.py`)**: Runs every 5 minutes as pure Python; exits silently in milliseconds when idle or healthy (0 conversations, 0 tokens). After a server restart, revives dead watchdogs directly at 0 tokens when local RPC is available, or falls back to cooldown-bounded `flash_lite` revival.
- **Lossless Auto-Archive**: Automatically unpins and archives superseded/completed worker conversations (`archived=True`, never deleted), with strict safety guards protecting supervisors, active workers, cross-task windows, and the calling window in single mode.
- **Default Relay & Budget Thresholds**:
  - Soft relay: `400k tokens` or `150` calls · Urgent relay: `460k tokens` or `200` calls · Cold resume: `≥ 320k tokens` after `> 5m` idle
  - Budget defaults: `--max-hours 12`, `--max-gen 20`, optional `--max-total-tokens` (triggers `budget_paused` + `--on-cleanup-cmd` when exceeded)

### 2. `/handoff` + `/resume` + `long-task-continuity`

> Adapted from [OthmanAdi/planning-with-files](https://github.com/OthmanAdi/planning-with-files) (MIT) with Antigravity-specific session handoff, subagent verification, and disconnect resilience.

- **4-File External Working Memory** under `.agent-tasks/<slug>/`: `task_plan.md`, `findings.md`, `progress.md`, `handoff.md` (≤60-line one-page baton), plus `logs/` for verbose command output.
- **`/handoff [slug]`**: Immediately halts new work, flushes all 4 files in one parallel turn preserving hard constraints verbatim, and outputs a copy-paste `/resume <slug>` command.
- **`/resume [slug | handoff.md | legacy-id]`**: Loads minimal disk state, dispatches a read-only `research` subagent to verify files and detect partial edits with raw evidence, passes the **5-Question Reboot Test**, and resumes cleanly from the exact checkpoint.
- **Zero-Dependency Helper CLI (`pwf_guard.py`)**: `init`, `status`, `handoff`, and deterministic `check-complete` artifact verification.
- **Included Playbooks & Templates**: `references/agy-disconnect-playbook.md` (proxy/stream timeout diagnostics + idempotent JSONL checkpoint template) and `scripts/rolling_search_workflow.py` (bounded multi-batch retrieval template).

### 3. Global Dual Hooks (`hooks/`)

Pure Python standard library, `5s` timeout, **fail-open** by design (`{}` / `{"decision": "allow"}` on unexpected errors):

| Hook | Events | Default Behavior | Env Overrides |
| :--- | :--- | :--- | :--- |
| `hooks/context_budget_guard.py` | `PreInvocation` | Advisory reminders at `≥ 300k` (soft), `≥ 380k` (urgent), `≥ 240k & > 5m idle` (cold cache), `≥ 40` turn calls, `≥ 120` cycle calls; **never blocks tools by default**; automatically yields on active `/iterate` workers | `AGY_GUARD_TOKEN_LIMIT`, `AGY_GUARD_URGENT_LIMIT`, `AGY_GUARD_IDLE_CACHE_TOKENS`, `AGY_GUARD_IDLE_TTL_SEC`, `AGY_GUARD_TURN_LIMIT`, `AGY_GUARD_CYCLE_CALLS`, `AGY_GUARD_HARD_FUSE=1` |
| `hooks/iterate_guard.py` | `PreToolUse`, `PreInvocation`, `Stop` | **O(1) instant pass-through** on non-iterate chats; enforces `--freeze` & anti-split-brain writes on superseded workers, emits tiered relay/pivot/dead-watchdog alerts, and provides bounded stop anti-stall nudges (max 2) | `AGY_GLOBAL_CONFIG_ROOT`, `AGY_AUTO_ITERATE_INDEX` |

---

## Installation & Uninstall

**Requirements**: Python 3.10+ (zero external packages) and Google Antigravity.

```bash
git clone https://github.com/tasselsz-1/antigravity-iterate-handoff.git
cd antigravity-iterate-handoff

# Preview all planned operations without modifying anything
python install.py --dry-run

# Install into ~/.gemini/config (backs up and safely merges hooks.json, preserving your existing hooks)
python install.py
```

Useful installer flags:
- `--config-dir <path>` — target Antigravity config root (default: `~/.gemini/config`)
- `--python <path>` — Python binary written into `hooks.json` and `sidecar.json` (default: current `sys.executable`)
- `--tz <IANA_TZ>` — cron timezone for the watchdog keepalive sidecar (default: `Asia/Shanghai`, e.g. `UTC`)
- `--no-sidecar` / `--skip-hooks` — skip sidecar installation or `hooks.json` merge
- `--uninstall` — cleanly remove only managed files and managed keys from `hooks.json` (with automatic backup)

Optionally append [`config/GEMINI.snippet.md`](./config/GEMINI.snippet.md) to `~/.gemini/config/GEMINI.md`, then restart Antigravity (or open a new chat).

---

## Running Tests

```bash
python -B -m unittest discover -s tests -v
```

---

## Privacy, Security & License

- **100% Local & Zero Telemetry**: Pure Python stdlib; only talks to Antigravity's local loopback `ConversationService` RPC. Zero external servers or third-party uploads.
- **Credential Redaction**: Automatically strips runtime tokens such as `ANTIGRAVITY_CSRF_TOKEN` before writing state/logs or launching `--verify-cmd`.
- **Clean Open-Source Package**: Zero hardcoded user paths, credentials, private workspace rules, or runtime `.state`/`.agent-tasks` files.
- **License**: Released under the **[MIT License](./LICENSE)**, with third-party attribution to [OthmanAdi/planning-with-files](https://github.com/OthmanAdi/planning-with-files) (MIT).
