"""State storage, atomic JSON I/O, O(1) active-session index, and integrity helpers."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

GLOBAL_CONFIG_ROOT = Path(
    os.environ.get("AGY_GLOBAL_CONFIG_ROOT", "")
    or Path(__file__).resolve().parents[2]
).resolve()
DEFAULT_INDEX_PATH = GLOBAL_CONFIG_ROOT / "hooks" / ".state" / "auto_iterate_index.json"
DEFAULT_FALLBACK_TASKS_DIR = GLOBAL_CONFIG_ROOT / "hooks" / ".state" / "iterate_tasks"
BRAIN_ROOT = Path(
    os.environ.get("AGY_BRAIN_ROOT", "")
    or (Path.home() / ".gemini" / "antigravity" / "brain")
)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(t: Optional[dt.datetime] = None) -> str:
    return (t or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_ts() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M CST")


def parse_iso(val: Optional[str]) -> Optional[dt.datetime]:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if "." in s:
        head, tail = s.split(".", 1)
        tz_idx = max(tail.find("+"), tail.find("-"))
        if tz_idx != -1:
            s = f"{head}.{tail[:tz_idx][:6]}{tail[tz_idx:]}"
        else:
            s = f"{head}.{tail[:6]}"
    try:
        parsed = dt.datetime.fromisoformat(s)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def slugify(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    if not s:
        s = f"iter-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
    return s[:48]


def get_index_path() -> Path:
    override = os.environ.get("AGY_AUTO_ITERATE_INDEX", "").strip()
    return Path(override).resolve() if override else DEFAULT_INDEX_PATH


@contextmanager
def file_lock(
    lock_path: Path, timeout_sec: float = 5.0, stale_sec: float = 60.0,
) -> Iterator[bool]:
    """Yield whether the exclusive lock was acquired within the wait budget."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_sec
    delay = 0.01
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
        except FileExistsError:
            try:
                stamp = lock_path.stat()
                if time.time() - stamp.st_mtime > stale_sec:
                    owner = lock_path.read_text(encoding="ascii", errors="replace").split()
                    pid = int(owner[0]) if owner and owner[0].isdigit() else 0
                    if not is_pid_alive(pid) and os.path.samestat(stamp, lock_path.stat()):
                        lock_path.unlink()
                        continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield False
                return
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.1)
        else:
            break

    identity = os.fstat(fd)
    try:
        os.write(fd, f"{os.getpid()} {time.time()}\n".encode("ascii"))
        yield True
    finally:
        os.close(fd)
        try:
            if os.path.samestat(identity, lock_path.stat()):
                lock_path.unlink()
        except OSError:
            pass


def state_lock(state_path: Path, timeout_sec: float = 5.0):
    return file_lock(state_path.with_suffix(".lock"), timeout_sec=timeout_sec)


def redact_csrf(text: str) -> str:
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    return text.replace(token, "[REDACTED]") if token else text


def atomic_write_json(path: Path, data: Any) -> None:
    import tempfile

    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if token and json.dumps(token, ensure_ascii=False)[1:-1] in payload:
        raise ValueError("Refusing to persist a credential in JSON")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return default


LIVE_TASK_STATUSES = ("running", "pending_review", "budget_paused")


def load_index() -> Dict[str, Any]:
    idx = read_json(get_index_path(), default=None)
    if not isinstance(idx, dict):
        return {"schema": 2, "by_conv": {}, "by_slug": {}}
    idx.setdefault("schema", 1)
    for key in ("by_conv", "by_slug"):
        if not isinstance(idx.get(key), dict):
            idx[key] = {}
    return idx


def save_index(idx: Dict[str, Any]) -> None:
    atomic_write_json(get_index_path(), idx)


def _binding_list(entry: Any) -> List[Dict[str, Any]]:
    if isinstance(entry, dict):
        return [entry]
    if isinstance(entry, list):
        return [item for item in entry if isinstance(item, dict)]
    return []


def sync_index_from_state(state: Dict[str, Any], state_path: Path) -> None:
    with file_lock(get_index_path().with_suffix(".lock")) as locked:
        if not locked:
            return
        idx = load_index()
        slug = state["slug"]
        status = str(state.get("status", "running"))
        active_conv = state.get("active_conv_id")
        sup_conv = state.get("supervisor_conv_id")
        base = {
            "slug": slug,
            "task_dir": str(state_path.parent.resolve()),
            "state_path": str(state_path.resolve()),
            "generation": int(state.get("generation", 1)),
            "updated_utc": iso_utc(),
        }
        idx["schema"] = 2
        # Paused workers receive the budget notice, but have no active tool binding.
        for key in ("by_conv", "by_budget_worker"):
            bindings = idx.get(key) or {}
            idx[key] = {}
            for cid, entry in bindings.items():
                remaining = [it for it in _binding_list(entry) if it.get("slug") != slug]
                if remaining:
                    idx[key][cid] = remaining
        by_conv = idx["by_conv"]
        if status == "running" and active_conv:
            by_conv.setdefault(active_conv, []).append({**base, "role": "worker"})
        if status == "budget_paused" and active_conv:
            idx["by_budget_worker"].setdefault(active_conv, []).append({**base, "role": "worker"})
        if status in LIVE_TASK_STATUSES:
            if sup_conv and sup_conv != active_conv:
                by_conv.setdefault(sup_conv, []).append({**base, "role": "supervisor"})
            seen = {None, "", active_conv, sup_conv}
            for h in reversed(state.get("history") or []):
                old_cid = h.get("conv_id")
                if old_cid not in seen and str(h.get("status") or "").startswith("superseded_"):
                    by_conv.setdefault(old_cid, []).append({
                        **base, "role": "superseded", "superseded_by": active_conv or "",
                        "generation": int(h.get("gen", 0)),
                    })
                    seen.add(old_cid)
        idx["by_slug"][slug] = {
            **base,
            "title": state.get("title", slug),
            "mode": state.get("mode", "supervisor"),
            "status": status,
            "phase": state.get("phase", ""),
            "active_conv_id": active_conv,
            "supervisor_conv_id": sup_conv,
        }
        idx["running_count"] = sum(
            1 for entry in idx["by_slug"].values() if isinstance(entry, dict) and entry.get("status") == "running"
        )
        save_index(idx)


def lookup_conv_bindings(
    conv_id: str, *, include_budget_workers: bool = False, index: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    if not conv_id:
        return []
    idx = load_index() if index is None else index
    bindings = _binding_list(idx["by_conv"].get(conv_id))
    if include_budget_workers:
        bindings += _binding_list((idx.get("by_budget_worker") or {}).get(conv_id))
    return bindings


def lookup_conv_binding(conv_id: str) -> Optional[Dict[str, Any]]:
    bindings = lookup_conv_bindings(conv_id)
    return next((it for it in bindings if it.get("role") != "superseded"), bindings[0] if bindings else None)


def watchdog_pid(state: Dict[str, Any]) -> int:
    raw_path = state.get("watchdog_pid_path")
    try:
        pid = int(Path(raw_path).read_text(encoding="utf-8").strip()) if raw_path else 0
        return pid if is_pid_alive(pid) else 0
    except (OSError, ValueError):
        return 0


def find_dead_watchdogs(*, index: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    if index is None:
        if not get_index_path().is_file():
            return []
        index = load_index()
    if index.get("running_count") == 0:
        return []
    dead = []
    seen = set()
    for item in (index.get("by_slug") or {}).values():
        if not isinstance(item, dict) or item.get("status") not in (None, "running") or not item.get("state_path"):
            continue
        sp = Path(item["state_path"])
        key = os.path.normcase(str(sp.resolve()))
        if key in seen:
            continue
        seen.add(key)
        state = read_json(sp)
        if not isinstance(state, dict) or state.get("status") != "running":
            continue
        sentinel = state.get("stop_sentinel")
        if state.get("stop_requested") or state.get("watchdog_disabled") or (sentinel and Path(sentinel).exists()):
            continue
        if watchdog_pid(state) or not state.get("slug"):
            continue
        dead.append({
            "slug": state["slug"], "state_path": str(sp), "workspace": state.get("workspace"),
            "poll_sec": int((state.get("thresholds") or {}).get("poll_sec", 90)),
            "disconnected_utc": state.get("watchdog_disconnected_utc") or "",
            "disconnect_reason": state.get("watchdog_disconnect_reason") or "",
            "active_conv_id": state.get("active_conv_id"),
        })
    return dead


def resolve_task_dir(slug: str, workspace: Optional[str] = None) -> Path:
    idx = load_index()
    existing = idx.get("by_slug", {}).get(slug)
    if isinstance(existing, dict) and existing.get("task_dir"):
        p = Path(existing["task_dir"])
        if p.exists():
            return p
    if workspace:
        return Path(workspace).resolve() / ".agent-tasks" / slug
    cwd = Path.cwd().resolve()
    if (cwd / ".git").exists() or (cwd / ".agent-tasks").exists():
        return cwd / ".agent-tasks" / slug
    return DEFAULT_FALLBACK_TASKS_DIR / slug


def resolve_state_path(slug: Optional[str] = None, workspace: Optional[str] = None) -> Path:
    idx = load_index()
    if slug:
        entry = idx.get("by_slug", {}).get(slug)
        if isinstance(entry, dict) and entry.get("state_path"):
            sp = Path(entry["state_path"])
            if sp.is_file():
                return sp
        candidate = resolve_task_dir(slug, workspace) / "iterate_state.json"
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"Iterate task not found for slug={slug!r}")

    # Auto-resolve from current conversation binding or single active task.
    cur_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if cur_conv:
        bindings = [
            it for it in _binding_list(idx["by_conv"].get(cur_conv))
            if it.get("role") != "superseded" and it.get("state_path")
        ]
        if len(bindings) > 1:
            raise FileNotFoundError("Multiple iterate tasks for this conversation; pass --slug <slug>.")
        if bindings:
            sp = Path(bindings[0]["state_path"])
            if sp.is_file():
                return sp
    active = [
        v for v in idx.get("by_slug", {}).values()
        if isinstance(v, dict) and v.get("status") in LIVE_TASK_STATUSES
    ]
    if len(active) == 1:
        sp = Path(active[0]["state_path"])
        if sp.is_file():
            return sp
    raise FileNotFoundError("Cannot auto-resolve iterate task; pass --slug <slug>.")


def sha256_file(path: Path) -> Tuple[str, str]:
    import hashlib

    if not path.is_file():
        return ("MISSING", "MISSING")
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    digest = h.hexdigest()
    return (digest, digest[:12])


def verify_frozen_files(frozen_map: Dict[str, str]) -> List[Dict[str, str]]:
    drifts: List[Dict[str, str]] = []
    for raw_path, expected in (frozen_map or {}).items():
        full, short = sha256_file(Path(raw_path))
        exp = str(expected).strip()
        if full == "MISSING" or (len(exp) == 12 and short != exp) or (len(exp) != 12 and full != exp):
            drifts.append({"path": raw_path, "expected": exp[:12], "actual": short, "actual_hash": full})
    return drifts


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok and code.value == STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def append_ledger(ledger_path: Path, line: str) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(f"- `{local_ts()}` | {redact_csrf(line)}\n")
        fh.flush()
