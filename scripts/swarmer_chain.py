#!/usr/bin/env python3
"""Task dependency chains and DAG pipeline engine for Swarmer v1.4.

Provides:
- Chain record persistence (`state_root()/chains/<chain_id>.json`)
- Dependency parsing, cycle detection, and pre-queue validation
- Atomic file locks (non-stealable `.launch.lock` + stale-recoverable per-repo merge locks)
- Upstream dependency markdown context builder
- Detached chain watcher spawning and single-tick `step_queued_task` evaluator
  (wait -> auto-merge with per-repo lock -> cancel re-check -> context inject ->
  launch with 429 cooldown wait + single retry)
- DAG spec validation (Kahn's topo sort, parallel layers, external task IDs)
- End-to-end `execute_chain_run`, `build_chain_status`, `format_chain_wait_report`,
  and `cancel_chain_tasks` (queued-first cancellation)
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from swarmer_common import (
    DEFAULT_MODEL,
    SCHEMA_VERSION,
    append_budget_warnings,
    atomic_write_json,
    atomic_write_text,
    collect_total_tokens,
    collect_total_tokens_cached,
    evaluate_budget,
    get_active_cooldown,
    load_project_config,
    normalize_budgets_override,
    now_iso,
    read_json,
    resolve_budget_policy,
    resolve_mode_policy,
    resolve_model,
    resolve_project_identity,
    state_root,
    tasks_dir,
)
from swarmer_git import merge_worktree

VALID_MERGE_STRATEGIES = ("default", "ff-only", "squash")
VALID_ON_DEP_FAILURE = ("cancel", "run")
MAX_COOLDOWN_WAIT_SECONDS = 600.0
MERGE_LOCK_STALE_SECONDS = 300.0
MERGE_LOCK_WAIT_SECONDS = 120.0

_STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_RE_ENOSPC = re.compile(
    r"\benospc\b|no\s+space\s+left\s+on\s+device|disk\s+full",
    re.IGNORECASE,
)


def _is_safe_id(value: str) -> bool:
    return bool(value) and ".." not in value and bool(_SAFE_ID_RE.match(value))


def _make_task_id(title: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:24] or "task"
    short = uuid.uuid4().hex[:6]
    return f"{ts}-{slug}-{short}"


def chains_dir() -> Path:
    d = state_root() / "chains"
    d.mkdir(parents=True, exist_ok=True)
    return d


def chain_path(chain_id: str) -> Path:
    return state_root() / "chains" / f"{chain_id}.json"


def make_chain_id(name: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:24] or "chain"
    short = uuid.uuid4().hex[:6]
    return f"{ts}-{slug}-{short}"


def save_chain_record(record: dict[str, Any]) -> Path:
    cid = str(record.get("chain_id") or "").strip()
    if not _is_safe_id(cid):
        raise ValueError(f"Invalid chain_id: {cid!r}")
    p = chain_path(cid)
    atomic_write_json(p, record)
    return p


def load_chain_record(chain_id: str) -> dict[str, Any] | None:
    cid = str(chain_id or "").strip()
    if not _is_safe_id(cid):
        return None
    p = chain_path(cid)
    if not p.exists():
        return None
    data = read_json(p)
    return data if isinstance(data, dict) else None


def list_chain_records(
    limit: int = 15,
    pkey: str | None = None,
    all_projects: bool = False,
) -> list[dict[str, Any]]:
    d = state_root() / "chains"
    if not d.exists():
        return []
    records: list[dict[str, Any]] = []
    for p in d.glob("*.json"):
        data = read_json(p)
        if not isinstance(data, dict):
            continue
        if not all_projects and pkey and data.get("project_key") != pkey:
            continue
        records.append(data)
    records.sort(
        key=lambda rec: (
            float(rec.get("created_ts") or 0.0),
            str(rec.get("created_at") or ""),
            str(rec.get("chain_id") or ""),
        ),
        reverse=True,
    )
    if limit > 0:
        return records[:limit]
    return records


def parse_depends_on(raw_values: list[str] | None) -> list[str]:
    if not raw_values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        if item is None:
            continue
        for part in str(item).split(","):
            dep = part.strip()
            if dep and dep not in seen:
                seen.add(dep)
                out.append(dep)
    return out


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False

    if Path("/proc").is_dir():
        stat_path = Path(f"/proc/{pid}/stat")
        try:
            stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            # On Linux, if /proc/<pid>/stat disappeared immediately after kill(0), process exited.
            return False
        except OSError:
            return True

        rparen = stat_text.rfind(")")
        if rparen != -1:
            rest = stat_text[rparen + 1 :].lstrip()
            if rest and rest[0] in ("Z", "X"):
                return False
    return True


def is_task_queued(meta: dict[str, Any] | None) -> bool:
    return (
        bool(meta)
        and bool(meta.get("queued"))
        and not bool(meta.get("launched"))
        and not str(meta.get("conversation_id") or "").strip()
    )


def format_queued_state(meta: dict[str, Any]) -> str:
    deps = parse_depends_on(list(meta.get("depends_on") or []))
    if deps:
        return f"queued (waiting on: {', '.join(deps)})"
    return "queued"


def _tasks_root_no_mkdir() -> Path:
    return state_root() / "tasks"


def _load_task_meta_readonly(task_id: str) -> dict[str, Any] | None:
    if not _is_safe_id(task_id):
        return None
    p = _tasks_root_no_mkdir() / task_id / "meta.json"
    if not p.is_file():
        return None
    data = read_json(p)
    return data if isinstance(data, dict) else None


def detect_dependency_cycle(
    dep_ids: list[str],
    self_task_id: str | None = None,
) -> list[str] | None:
    graph: dict[str, list[str]] = {}
    troot = _tasks_root_no_mkdir()
    if troot.exists():
        for entry in troot.iterdir():
            if not entry.is_dir():
                continue
            meta = read_json(entry / "meta.json")
            if not isinstance(meta, dict):
                continue
            tid = str(meta.get("task_id") or entry.name).strip()
            raw_deps = meta.get("depends_on")
            if isinstance(raw_deps, list):
                graph[tid] = parse_depends_on([str(d) for d in raw_deps])
            elif isinstance(raw_deps, str):
                graph[tid] = parse_depends_on([raw_deps])
            else:
                graph[tid] = []

    if self_task_id:
        graph[self_task_id] = parse_depends_on(dep_ids)

    color: dict[str, int] = {}
    stack: list[str] = []
    pos: dict[str, int] = {}

    def _dfs(node: str) -> list[str] | None:
        color[node] = 1
        pos[node] = len(stack)
        stack.append(node)
        for nxt in graph.get(node, []):
            st = color.get(nxt, 0)
            if st == 1:
                return stack[pos[nxt] :] + [nxt]
            if st == 0:
                found = _dfs(nxt)
                if found is not None:
                    return found
        stack.pop()
        pos.pop(node, None)
        color[node] = 2
        return None

    starts: list[str] = []
    if self_task_id:
        starts.append(self_task_id)
    for d in parse_depends_on(dep_ids):
        if d not in starts:
            starts.append(d)

    for start in starts:
        if color.get(start, 0) == 0:
            found = _dfs(start)
            if found is not None:
                return found
    return None


def validate_dependencies(
    dep_ids: list[str],
    on_dep_failure: str = "cancel",
    self_task_id: str | None = None,
) -> dict[str, Any]:
    if on_dep_failure not in VALID_ON_DEP_FAILURE:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_on_dep_failure",
            "message": f"Invalid on_dep_failure `{on_dep_failure}`; expected one of {list(VALID_ON_DEP_FAILURE)}.",
            "on_dep_failure": on_dep_failure,
        }

    deps = parse_depends_on(dep_ids)
    unknown: list[str] = []
    for d in deps:
        if _load_task_meta_readonly(d) is None:
            unknown.append(d)
    if unknown:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "unknown_dependency",
            "message": f"Unknown dependency task ID(s): {', '.join(unknown)}",
            "unknown_dependencies": unknown,
        }

    cycle = detect_dependency_cycle(deps, self_task_id=self_task_id)
    if cycle is not None:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "dependency_cycle",
            "message": f"Dependency cycle detected: {' -> '.join(cycle)}",
            "cycle": cycle,
        }

    if on_dep_failure == "cancel":
        failed: list[dict[str, Any]] = []
        troot = _tasks_root_no_mkdir()
        for d in deps:
            ddir = troot / d
            stopped = read_json(ddir / "STOPPED.json")
            done = read_json(ddir / "DONE.json")
            if isinstance(stopped, dict):
                failed.append(
                    {
                        "task_id": d,
                        "status": "stopped",
                        "error_class": str(stopped.get("error_class") or "stopped"),
                        "reason": str(stopped.get("reason") or stopped.get("error") or "stopped")[:300],
                    }
                )
            elif isinstance(done, dict) and done.get("status") != "ok":
                st = str(done.get("status") or "unknown")
                failed.append(
                    {
                        "task_id": d,
                        "status": f"done:{st}",
                        "error_class": st,
                        "reason": str(done.get("summary") or f"done status {st}")[:300],
                    }
                )
        if failed:
            names = ", ".join(item["task_id"] for item in failed)
            return {
                "ok": False,
                "exit_code": 4,
                "error": "dependency_already_failed",
                "message": f"Dependency already failed under on_dep_failure=cancel: {names}",
                "failed_dependencies": failed,
            }

    return {"ok": True}


def _try_remove_stale_lock(lock_path: Path, stale_seconds: float) -> bool:
    """Safely remove a lock file if its holder PID is dead or lock age > stale_seconds."""
    try:
        st_before = lock_path.stat()
    except OSError:
        return False

    now = time.time()
    is_stale = False
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False

    if not raw:
        # Guard against racing a creator between open(O_EXCL) and write().
        is_stale = (now - st_before.st_mtime) > max(stale_seconds, 2.0)
    else:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            is_stale = (now - st_before.st_mtime) > max(stale_seconds, 2.0)
        else:
            if not isinstance(data, dict):
                is_stale = (now - st_before.st_mtime) > max(stale_seconds, 2.0)
            else:
                raw_pid = data.get("pid")
                pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else 0
                raw_ts = data.get("created_ts")
                created_ts = float(raw_ts) if isinstance(raw_ts, (int, float)) else 0.0
                age = (now - created_ts) if created_ts > 0 else (now - st_before.st_mtime)
                if (pid > 0 and not is_pid_alive(pid)) or (age > stale_seconds):
                    is_stale = True

    if not is_stale:
        return False

    # Re-check inode before unlink to minimize TOCTOU against a fresh lock creator.
    try:
        st_check = lock_path.stat()
        if st_check.st_ino != st_before.st_ino or st_check.st_dev != st_before.st_dev:
            return False
        lock_path.unlink()
        return True
    except OSError:
        return False


def acquire_file_lock(
    lock_path: Path,
    *,
    stale_seconds: float = 0.0,
    wait_seconds: float = 0.0,
    poll: float = 0.1,
) -> bool:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))

    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if stale_seconds > 0 and _try_remove_stale_lock(lock_path, stale_seconds):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(max(0.01, float(poll)), remaining))
            continue

        payload = json.dumps({"pid": os.getpid(), "created_ts": time.time()}).encode("utf-8")
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return True


def release_file_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _release_lock_if_owned(lock_path: Path) -> None:
    try:
        data = read_json(lock_path)
        if isinstance(data, dict) and data.get("pid") not in (None, os.getpid()):
            return
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def merge_lock_path(repo_root: Path) -> Path:
    resolved = str(Path(repo_root).resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    d = state_root() / "locks"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"merge-{digest}.lock"


def _clip(text: str, max_chars: int) -> str:
    clean = " ".join((text or "").strip().split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 3].rstrip() + "..."


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return 0
    return iv if iv > 0 else 0


def _has_budget_limit(budgets: Any) -> bool:
    if not isinstance(budgets, dict):
        return False
    for key in ("max_runtime", "max_tokens", "max_compactions"):
        v = budgets.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return True
    return False


def _parse_iso_ts(raw: Any) -> float:
    if raw is None or raw == "" or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _compute_elapsed_s(record: dict[str, Any], *, now_ts: float | None = None) -> float | None:
    start_ts = 0.0
    raw_ts = record.get("created_ts")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and float(raw_ts) > 0:
        start_ts = float(raw_ts)
    else:
        start_ts = _parse_iso_ts(record.get("created_at"))
    if start_ts <= 0:
        return None
    cur = time.time() if now_ts is None else float(now_ts)
    return max(0.0, round(cur - start_ts, 3))


def _chain_lock_path(chain_id: str) -> Path:
    d = state_root() / "locks"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"chain-{chain_id}.lock"


def _extract_budget_override_subset(
    raw: dict[str, Any],
    normalized: dict[str, Any],
) -> dict[str, Any]:
    subset: dict[str, Any] = {}
    for key in ("max_runtime", "max_tokens", "max_compactions"):
        if key in raw and raw[key] is not None:
            subset[key] = normalized[key]
    if "action" in raw and raw["action"] is not None:
        subset["action"] = normalized["action"]
    elif "budget_action" in raw and raw["budget_action"] is not None:
        subset["action"] = normalized["action"]
    return subset


def _extract_recorded_telemetry(rec: dict[str, Any]) -> tuple[int, int, int, int, bool]:
    """Return `(active_tokens, cache_read_tokens, compactions, _, has_telemetry)`."""
    tok = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
    keys = (
        "total_input_tokens",
        "total_output_tokens",
        "total_tokens",
        "total_cache_read_tokens",
        "total_compactions",
    )
    has_tel = any(k in tok for k in keys) or any(k in rec for k in keys)
    if not has_tel:
        return 0, 0, 0, 0, False

    has_in = "total_input_tokens" in tok or "total_input_tokens" in rec
    has_out = "total_output_tokens" in tok or "total_output_tokens" in rec
    in_t = _nonneg_int(tok["total_input_tokens"] if "total_input_tokens" in tok else rec.get("total_input_tokens"))
    out_t = _nonneg_int(tok["total_output_tokens"] if "total_output_tokens" in tok else rec.get("total_output_tokens"))
    cache_t = _nonneg_int(
        tok["total_cache_read_tokens"] if "total_cache_read_tokens" in tok else rec.get("total_cache_read_tokens")
    )
    comp = _nonneg_int(tok["total_compactions"] if "total_compactions" in tok else rec.get("total_compactions"))
    if has_in or has_out:
        active_tokens = in_t + out_t
    else:
        active_tokens = _nonneg_int(tok["total_tokens"] if "total_tokens" in tok else rec.get("total_tokens"))
    return active_tokens, cache_t, comp, 0, True


def _collect_tokens_for_task(
    cid: str,
    meta_d: dict[str, Any],
    *,
    cache: dict[str, Any] | None,
    workers_by_conv: dict[str, list[dict[str, Any]]] | None,
) -> tuple[int, int, int]:
    """Return `(active_tokens, cache_read_tokens, compactions)` without RPC."""
    workers: list[dict[str, Any]] = []
    if workers_by_conv and isinstance(workers_by_conv.get(cid), list):
        workers = list(workers_by_conv[cid])
    elif isinstance(meta_d.get("workers"), list):
        workers = [w for w in meta_d["workers"] if isinstance(w, dict)]

    if cache is not None:
        tok = collect_total_tokens_cached(cid, workers, cache=cache)
    else:
        tok = collect_total_tokens(cid, workers)
    if not isinstance(tok, dict):
        return 0, 0, 0
    in_t = _nonneg_int(tok.get("total_input_tokens"))
    out_t = _nonneg_int(tok.get("total_output_tokens"))
    if "total_input_tokens" in tok or "total_output_tokens" in tok:
        active_tokens = in_t + out_t
    else:
        active_tokens = _nonneg_int(tok.get("total_tokens"))
    cache_t = _nonneg_int(
        tok["total_cache_read_tokens"]
        if "total_cache_read_tokens" in tok
        else tok.get("cache_read_tokens")
    )
    comp = _nonneg_int(
        tok["total_compactions"]
        if "total_compactions" in tok
        else tok.get("compactions")
    )
    return active_tokens, cache_t, comp


def compute_chain_usage(
    chain_id: str,
    cache: dict[str, Any] | None = None,
    *,
    include_live_transcripts: bool = True,
    workers_by_conv: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Compute cumulative elapsed runtime, active tokens, compactions, and cache reads for a chain.

    Finalized tasks are counted once (DONE.json takes precedence over STOPPED.json)
    using recorded telemetry (or live transcript fallback if telemetry is absent).
    Active (non-finalized, non-queued) tasks read transcripts only when
    `include_live_transcripts=True` and a local `conversation_id` is present.
    """
    record = load_chain_record(chain_id)
    if record is None:
        return {
            "elapsed_s": None,
            "total_tokens": 0,
            "compactions": 0,
            "cache_read_tokens": 0,
            "per_step": {},
        }

    elapsed_s = _compute_elapsed_s(record)
    troot = _tasks_root_no_mkdir()
    total_tokens = 0
    total_compactions = 0
    total_cache_read = 0
    per_step: dict[str, dict[str, Any]] = {}

    for rec_step in record.get("steps") or []:
        tid = str(rec_step.get("task_id") or "").strip()
        sid = str(rec_step.get("id") or tid)
        if not tid or not _is_safe_id(tid):
            continue
        tdir = troot / tid
        meta = read_json(tdir / "meta.json")
        done = read_json(tdir / "DONE.json")
        stopped = read_json(tdir / "STOPPED.json")
        meta_d = meta if isinstance(meta, dict) else {}
        done_d = done if isinstance(done, dict) else None
        stopped_d = stopped if isinstance(stopped, dict) else None

        cid = str(
            meta_d.get("conversation_id")
            or (done_d or {}).get("conversation_id")
            or (stopped_d or {}).get("conversation_id")
            or ""
        ).strip()
        step_tokens = 0
        step_cache = 0
        step_comp = 0
        source = "none"
        status = "unknown"

        if done_d is not None:
            status = f"done:{done_d.get('status') or 'unknown'}"
            tel_tok, tel_cache, tel_comp, _, has_tel = _extract_recorded_telemetry(done_d)
            if has_tel:
                step_tokens, step_cache, step_comp = tel_tok, tel_cache, tel_comp
                source = "done_json"
            elif include_live_transcripts and cid and not cid.startswith("remote:"):
                step_tokens, step_cache, step_comp = _collect_tokens_for_task(
                    cid, meta_d, cache=cache, workers_by_conv=workers_by_conv
                )
                source = "transcript_fallback"
        elif stopped_d is not None:
            status = f"stopped:{stopped_d.get('error_class') or 'stopped'}"
            tel_tok, tel_cache, tel_comp, _, has_tel = _extract_recorded_telemetry(stopped_d)
            if has_tel:
                step_tokens, step_cache, step_comp = tel_tok, tel_cache, tel_comp
                source = "stopped_json"
            elif include_live_transcripts and cid and not cid.startswith("remote:"):
                step_tokens, step_cache, step_comp = _collect_tokens_for_task(
                    cid, meta_d, cache=cache, workers_by_conv=workers_by_conv
                )
                source = "transcript_fallback"
        elif is_task_queued(meta_d):
            status = "queued"
            source = "queued"
        elif meta_d:
            status = str(meta_d.get("state") or "active")
            if include_live_transcripts and cid and not cid.startswith("remote:"):
                step_tokens, step_cache, step_comp = _collect_tokens_for_task(
                    cid, meta_d, cache=cache, workers_by_conv=workers_by_conv
                )
                source = "live_transcript"

        total_tokens += step_tokens
        total_compactions += step_comp
        total_cache_read += step_cache
        per_step[sid] = {
            "task_id": tid,
            "status": status,
            "source": source,
            "total_tokens": step_tokens,
            "compactions": step_comp,
            "cache_read_tokens": step_cache,
        }

    return {
        "elapsed_s": elapsed_s,
        "total_tokens": total_tokens,
        "compactions": total_compactions,
        "cache_read_tokens": total_cache_read,
        "per_step": per_step,
    }


def update_chain_budget_warnings(
    chain_id: str,
    eval_result: dict[str, Any],
    scope: str = "chain",
) -> list[dict[str, Any]]:
    """Atomically append deduplicated budget warnings to `chains/<chain_id>.json`."""
    cid = str(chain_id or "").strip()
    if not _is_safe_id(cid):
        return []
    lock_path = _chain_lock_path(cid)
    if not acquire_file_lock(lock_path, stale_seconds=30.0, wait_seconds=10.0, poll=0.05):
        print(
            f"[swarmer] warning: could not acquire chain lock for budget warnings ({cid})",
            file=sys.stderr,
        )
        return []
    try:
        record = load_chain_record(cid)
        if record is None:
            return []
        existing = record.get("budget_warnings")
        updated, newly_added = append_budget_warnings(existing, eval_result, scope=scope)
        if newly_added or not isinstance(existing, list):
            record["budget_warnings"] = updated
            record["updated_at"] = now_iso()
            save_chain_record(record)
        return newly_added
    finally:
        _release_lock_if_owned(lock_path)


def _append_task_budget_warnings(
    tdir: Path,
    eval_result: dict[str, Any],
    scope: str = "chain",
) -> list[dict[str, Any]]:
    meta_path = tdir / "meta.json"
    meta = read_json(meta_path)
    if not isinstance(meta, dict):
        return []
    existing = meta.get("budget_warnings")
    updated, newly_added = append_budget_warnings(existing, eval_result, scope=scope)
    if newly_added or not isinstance(existing, list):
        meta["budget_warnings"] = updated
        atomic_write_json(meta_path, meta)
    return newly_added


def build_upstream_context(dep_ids: list[str]) -> str:
    deps = parse_depends_on(dep_ids)
    if not deps:
        return ""
    troot = _tasks_root_no_mkdir()
    lines = ["## Upstream Dependency Results", ""]
    for dep_id in deps:
        ddir = troot / dep_id
        meta = read_json(ddir / "meta.json") if _is_safe_id(dep_id) else None
        done = read_json(ddir / "DONE.json") if _is_safe_id(dep_id) else None
        stopped = read_json(ddir / "STOPPED.json") if _is_safe_id(dep_id) else None
        meta_d = meta if isinstance(meta, dict) else {}
        done_d = done if isinstance(done, dict) else None
        stopped_d = stopped if isinstance(stopped, dict) else None

        title = str((done_d or meta_d).get("title") or dep_id)
        if done_d is not None:
            dep_status = f"done:{done_d.get('status') or 'unknown'}"
            failed = done_d.get("status") != "ok"
        elif stopped_d is not None:
            ec = str(stopped_d.get("error_class") or stopped_d.get("reason") or "stopped")
            dep_status = f"stopped:{ec}"
            failed = True
        else:
            dep_status = str(meta_d.get("state") or "unknown")
            failed = False

        lines.append(f"### `{dep_id}` — {title} (`{dep_status}`)")

        att = (done_d or {}).get("attestation") if isinstance((done_d or {}).get("attestation"), dict) else {}
        base_sha = str(att.get("base_sha") or meta_d.get("base_sha") or "")
        head_sha = str(att.get("head_sha") or "")
        merged_commit = str(meta_d.get("merged_commit") or (done_d or {}).get("merged_commit") or "")
        if base_sha or head_sha:
            lines.append(f"- **Commits**: `{base_sha[:12] or 'unborn'}..{head_sha[:12] or 'unborn'}`")
        if merged_commit:
            lines.append(f"- **Merged Commit**: `{merged_commit[:12]}`")

        raw_files = (done_d or {}).get("files_changed") or att.get("actual_files_changed") or []
        if isinstance(raw_files, list) and raw_files:
            files = [str(f) for f in raw_files if str(f).strip()]
            shown = files[:25]
            extra = len(files) - len(shown)
            suffix = f" (+{extra} more)" if extra > 0 else ""
            lines.append(f"- **Files Changed ({len(files)})**: {', '.join(f'`{f}`' for f in shown)}{suffix}")

        if done_d is not None:
            summary = _clip(str(done_d.get("summary") or ""), 800)
            if summary:
                lines.append(f"- **Summary**: {summary}")
            decisions = _clip(str(done_d.get("decisions") or ""), 600)
            if decisions:
                lines.append(f"- **Decisions**: {decisions}")

        if failed:
            if stopped_d is not None:
                ec = str(stopped_d.get("error_class") or "unknown")
                rsn = str(stopped_d.get("reason") or "")
                err = _clip(str(stopped_d.get("error") or ""), 400)
                parts = [f"error_class=`{ec}`"]
                if rsn:
                    parts.append(f"reason=`{rsn}`")
                lines.append(f"- **Failure**: {', '.join(parts)}")
                if err:
                    lines.append(f"- **Failure Detail**: {err}")
            elif done_d is not None:
                lines.append(f"- **Failure**: task completed with status `{done_d.get('status')}`")

        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def spawn_chain_watcher(task_id: str, script_path: Path | None = None) -> int:
    sp = (
        Path(script_path).resolve()
        if script_path is not None
        else (Path(__file__).resolve().parent / "swarmer.py")
    )
    tdir = tasks_dir() / task_id
    tdir.mkdir(parents=True, exist_ok=True)
    log_path = tdir / "chain_watcher.log"

    env = os.environ.copy()
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)

    with log_path.open("ab") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, str(sp), "_chain-runner", task_id],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=env,
            close_fds=True,
            start_new_session=True,
        )

    meta_path = tdir / "meta.json"
    meta = read_json(meta_path)
    if isinstance(meta, dict):
        meta["watcher_pid"] = proc.pid
        atomic_write_json(meta_path, meta)
    return proc.pid


def _resolve_display_model(spawn_spec: dict[str, Any], cwd_str: str) -> str:
    raw = spawn_spec.get("raw_model")
    if isinstance(raw, str) and raw.strip():
        return resolve_model(raw)
    try:
        cfg, _ = load_project_config(Path(cwd_str))
    except RuntimeError:
        cfg = {}
    proj_default = cfg.get("default_model") if isinstance(cfg, dict) else None
    if isinstance(proj_default, str) and proj_default.strip():
        return resolve_model(proj_default)
    return resolve_model(DEFAULT_MODEL)


def queue_dependent_task(
    *,
    task_id: str,
    title: str,
    brief_text: str,
    depends_on: list[str],
    auto_merge_deps: bool,
    merge_strategy: str,
    on_dep_failure: str,
    spawn_spec: dict[str, Any],
    chain_id: str = "",
    budgets: dict[str, Any] | None = None,
    start_watcher: bool = True,
    script_path: Path | None = None,
) -> dict[str, Any]:
    if merge_strategy not in VALID_MERGE_STRATEGIES:
        raise ValueError(f"Invalid merge_strategy: {merge_strategy!r}")
    if on_dep_failure not in VALID_ON_DEP_FAILURE:
        raise ValueError(f"Invalid on_dep_failure: {on_dep_failure!r}")

    sp = (
        Path(script_path).resolve()
        if script_path is not None
        else (Path(__file__).resolve().parent / "swarmer.py")
    )
    deps = parse_depends_on(depends_on)
    tdir = tasks_dir() / task_id
    tdir.mkdir(parents=True, exist_ok=True)

    brief_raw_path = tdir / "brief_raw.md"
    brief_path = tdir / "brief.md"
    atomic_write_text(brief_raw_path, brief_text)
    atomic_write_text(brief_path, brief_text)

    spec_copy = dict(spawn_spec)
    eff_budgets: dict[str, Any] | None = None
    if isinstance(budgets, dict):
        eff_budgets = dict(budgets)
        spec_copy["budgets"] = dict(eff_budgets)
    elif isinstance(spec_copy.get("budgets"), dict):
        eff_budgets = dict(spec_copy["budgets"])
    cwd_str = str(Path(str(spec_copy.get("cwd") or os.getcwd())).resolve())
    raw_spec_pid = str(spec_copy.get("project_id") or "").strip() or None
    eff_pid, eff_pkey = resolve_project_identity(raw_spec_pid, cwd_str)
    proj_id = eff_pid
    pkey = str(spec_copy.get("project_key") or eff_pkey)
    exec_target = str(spec_copy.get("execution_target") or "local").strip() or "local"
    mode = str(spec_copy.get("mode") or "swarm")
    allow_single = bool(spec_copy.get("allow_single", False))
    access = str(spec_copy.get("access") or "rw")
    model = _resolve_display_model(spec_copy, cwd_str)

    ts = now_iso()
    meta = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "title": title,
        "state": "queued",
        "queued": True,
        "launched": False,
        "queued_at": ts,
        "created_at": ts,
        "created_ts": time.time(),
        "conversation_id": "",
        "execution_target": exec_target,
        "project_id": proj_id,
        "project_key": pkey,
        "cwd": cwd_str,
        "mode": mode,
        "allow_single": allow_single,
        "access": access,
        "model": model,
        "depends_on": deps,
        "auto_merge_deps": bool(auto_merge_deps),
        "merge_strategy": merge_strategy,
        "on_dep_failure": on_dep_failure,
        "chain_id": chain_id or "",
        "watcher_pid": 0,
        "spawn_spec": spec_copy,
        "brief_path": str(brief_path),
        "brief_raw_path": str(brief_raw_path),
    }
    if "enforce_swarm" in spec_copy and spec_copy["enforce_swarm"] is not None:
        meta["enforce_swarm"] = bool(spec_copy["enforce_swarm"])
    if "mode_upgraded_from" in spec_copy:
        meta["mode_upgraded_from"] = spec_copy["mode_upgraded_from"]
    if eff_budgets is not None:
        meta["budgets"] = eff_budgets
        meta["budget_warnings"] = []
    atomic_write_json(tdir / "meta.json", meta)

    watcher_pid = 0
    if start_watcher and os.environ.get("SWARMER_NO_DETACH") != "1":
        watcher_pid = spawn_chain_watcher(task_id, script_path=sp)

    out = {
        "status": "queued",
        "task_id": task_id,
        "mode": mode,
        "allow_single": allow_single,
        "depends_on": deps,
        "auto_merge_deps": bool(auto_merge_deps),
        "merge_strategy": merge_strategy,
        "on_dep_failure": on_dep_failure,
        "chain_id": chain_id or None,
        "watcher_pid": watcher_pid or None,
        "wait_command": f'python3 "{sp}" wait {task_id}',
    }
    if "enforce_swarm" in spec_copy and spec_copy["enforce_swarm"] is not None:
        out["enforce_swarm"] = bool(spec_copy["enforce_swarm"])
    if "mode_upgraded_from" in spec_copy:
        out["mode_upgraded_from"] = spec_copy["mode_upgraded_from"]
    return out


def _record_stopped(tdir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    stopped = dict(payload)
    stopped.setdefault("schema_version", SCHEMA_VERSION)
    stopped.setdefault("stopped_at", now_iso())
    atomic_write_json(tdir / "STOPPED.json", stopped)
    meta_path = tdir / "meta.json"
    meta = read_json(meta_path)
    if isinstance(meta, dict):
        meta["state"] = "stopped"
        atomic_write_json(meta_path, meta)
    return stopped


def _map_spawn_error_class(rc: int, stderr_text: str) -> str:
    if rc == 8:
        return "quota_429"
    if rc == 6:
        if _RE_ENOSPC.search(stderr_text or ""):
            return "enospc"
        return "preflight_failed"
    if rc == 3:
        return "workspace_write_lock"
    return "runtime_error"


def _extract_cooldown_wait_seconds(err_text: str, meta: dict[str, Any], spawn_spec: dict[str, Any]) -> float:
    candidates: list[float] = []
    raw = (err_text or "").strip()
    if raw:
        parsed: dict[str, Any] | None = None
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            idx = raw.find("{")
            while idx != -1:
                try:
                    obj, _end = json.JSONDecoder().raw_decode(raw[idx:])
                    if isinstance(obj, dict):
                        parsed = obj
                        break
                except json.JSONDecodeError:
                    pass
                idx = raw.find("{", idx + 1)
        if parsed:
            for key in ("cooldown", "fallback_cooldown"):
                cd = parsed.get(key)
                if isinstance(cd, dict):
                    rem = cd.get("remaining_seconds")
                    if isinstance(rem, (int, float)) and rem > 0:
                        candidates.append(float(rem))

    if not candidates:
        for raw_m in (spawn_spec.get("raw_model") or meta.get("model"), spawn_spec.get("fallback_model_raw")):
            if isinstance(raw_m, str) and raw_m.strip() and raw_m.strip().lower() != "none":
                cd = get_active_cooldown(resolve_model(raw_m))
                if isinstance(cd, dict):
                    rem = cd.get("remaining_seconds")
                    if isinstance(rem, (int, float)) and rem > 0:
                        candidates.append(float(rem))

    return min(candidates) if candidates else 0.0


def _inspect_dependency_state(dep_id: str) -> tuple[str, dict[str, Any] | None]:
    """Return `(state, failure_info)` where state is 'ok', 'failed', or 'pending'."""
    troot = _tasks_root_no_mkdir()
    ddir = troot / dep_id
    done = read_json(ddir / "DONE.json")
    stopped = read_json(ddir / "STOPPED.json")
    meta = read_json(ddir / "meta.json")

    if isinstance(done, dict):
        if done.get("status") == "ok":
            return "ok", None
        st = str(done.get("status") or "unknown")
        return "failed", {
            "task_id": dep_id,
            "status": f"done:{st}",
            "error_class": st,
            "reason": str(done.get("summary") or f"done status {st}")[:300],
        }
    if isinstance(stopped, dict):
        return "failed", {
            "task_id": dep_id,
            "status": "stopped",
            "error_class": str(stopped.get("error_class") or "stopped"),
            "reason": str(stopped.get("reason") or stopped.get("error") or "stopped")[:300],
        }
    if not isinstance(meta, dict):
        return "failed", {
            "task_id": dep_id,
            "status": "missing",
            "error_class": "runtime_error",
            "reason": "dependency_missing",
        }
    if is_task_queued(meta):
        wpid = int(meta.get("watcher_pid") or 0)
        if wpid > 0 and not is_pid_alive(wpid):
            # Re-read once to avoid racing a watcher that exited immediately after launch/stop.
            done2 = read_json(ddir / "DONE.json")
            stopped2 = read_json(ddir / "STOPPED.json")
            meta2 = read_json(ddir / "meta.json")
            if isinstance(done2, dict):
                if done2.get("status") == "ok":
                    return "ok", None
                st = str(done2.get("status") or "unknown")
                return "failed", {
                    "task_id": dep_id,
                    "status": f"done:{st}",
                    "error_class": st,
                    "reason": str(done2.get("summary") or f"done status {st}")[:300],
                }
            if isinstance(stopped2, dict):
                return "failed", {
                    "task_id": dep_id,
                    "status": "stopped",
                    "error_class": str(stopped2.get("error_class") or "stopped"),
                    "reason": str(stopped2.get("reason") or stopped2.get("error") or "stopped")[:300],
                }
            if isinstance(meta2, dict) and is_task_queued(meta2):
                return "failed", {
                    "task_id": dep_id,
                    "status": "stopped",
                    "error_class": "runtime_error",
                    "reason": "chain_runner_exited",
                }
    return "pending", None


def step_queued_task(
    task_id: str,
    *,
    spawn_fn: Callable[..., int],
    merge_fn: Callable[..., dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_cooldown_wait: float = MAX_COOLDOWN_WAIT_SECONDS,
) -> dict[str, Any]:
    effective_merge_fn = merge_fn if merge_fn is not None else merge_worktree
    tdir = _tasks_root_no_mkdir() / task_id
    meta = read_json(tdir / "meta.json")
    if not isinstance(meta, dict):
        return {"state": "missing", "task_id": task_id}

    stopped_existing = read_json(tdir / "STOPPED.json")
    if isinstance(stopped_existing, dict):
        return {"state": "cancelled", "task_id": task_id, "stopped": stopped_existing}
    if (tdir / "DONE.json").exists() or not is_task_queued(meta):
        return {"state": "already_launched", "task_id": task_id}

    depends_on = parse_depends_on(list(meta.get("depends_on") or []))
    on_dep_failure = str(meta.get("on_dep_failure") or "cancel")
    auto_merge_deps = bool(meta.get("auto_merge_deps"))
    merge_strategy = str(meta.get("merge_strategy") or "default")
    chain_id = str(meta.get("chain_id") or "")

    pending_deps: list[str] = []
    failed_deps: list[dict[str, Any]] = []
    for dep_id in depends_on:
        dst, finfo = _inspect_dependency_state(dep_id)
        if dst == "failed" and finfo is not None:
            failed_deps.append(finfo)
        elif dst == "pending":
            pending_deps.append(dep_id)

    if failed_deps and on_dep_failure == "cancel":
        stopped_now = read_json(tdir / "STOPPED.json")
        if isinstance(stopped_now, dict):
            return {"state": "cancelled", "task_id": task_id, "stopped": stopped_now}
        failed_names = ", ".join(item["task_id"] for item in failed_deps)
        _record_stopped(
            tdir,
            {
                "task_id": task_id,
                "reason": "dependency_failed",
                "error_class": "dependency_failed",
                "error": f"Upstream dependency failed: {failed_names}",
                "failed_dependencies": failed_deps,
            },
        )
        return {
            "state": "stopped",
            "task_id": task_id,
            "reason": "dependency_failed",
            "error_class": "dependency_failed",
            "failed_dependencies": failed_deps,
        }

    if pending_deps:
        return {
            "state": "waiting",
            "task_id": task_id,
            "pending_dependencies": pending_deps,
            "failed_dependencies": failed_deps,
        }

    lock_path = tdir / ".launch.lock"
    if not acquire_file_lock(lock_path, stale_seconds=0.0, wait_seconds=0.0):
        return {"state": "lock_busy", "task_id": task_id}

    keep_lock = False
    try:
        # Re-check STOPPED.json and queued state under .launch.lock (prevents cancel-vs-launch race).
        stopped_locked = read_json(tdir / "STOPPED.json")
        if isinstance(stopped_locked, dict):
            return {"state": "cancelled", "task_id": task_id, "stopped": stopped_locked}
        meta = read_json(tdir / "meta.json")
        if not isinstance(meta, dict):
            return {"state": "missing", "task_id": task_id}
        if (tdir / "DONE.json").exists() or not is_task_queued(meta):
            return {"state": "already_launched", "task_id": task_id}

        # Check chain-level budget BEFORE auto-merging deps or calling spawn_fn (zero RPC when blocked).
        if chain_id:
            chain_rec = load_chain_record(chain_id)
            chain_budgets = chain_rec.get("budgets") if isinstance(chain_rec, dict) else None
            if _has_budget_limit(chain_budgets):
                assert isinstance(chain_budgets, dict)
                need_tokens = (
                    _nonneg_int(chain_budgets.get("max_tokens")) > 0
                    or _nonneg_int(chain_budgets.get("max_compactions")) > 0
                )
                usage = compute_chain_usage(chain_id, include_live_transcripts=need_tokens)
                eval_res = evaluate_budget(
                    chain_budgets,
                    usage["elapsed_s"],
                    usage["total_tokens"],
                    usage["compactions"],
                    cache_read_tokens=usage["cache_read_tokens"],
                )
                if eval_res.get("exceeded"):
                    action = str(eval_res.get("action") or "pause")
                    breached = ",".join(str(m) for m in (eval_res.get("breached_metrics") or []))
                    newly_chain = update_chain_budget_warnings(chain_id, eval_res, scope="chain")
                    newly_task = _append_task_budget_warnings(tdir, eval_res, scope="chain")
                    meta_refreshed = read_json(tdir / "meta.json")
                    if isinstance(meta_refreshed, dict):
                        meta = meta_refreshed
                    if action == "warn":
                        for w in (newly_chain or newly_task):
                            print(
                                f"[swarmer] chain budget warning ({chain_id}): {w.get('message') or breached}",
                                file=sys.stderr,
                            )
                    else:
                        stopped_now = read_json(tdir / "STOPPED.json")
                        if isinstance(stopped_now, dict):
                            return {"state": "cancelled", "task_id": task_id, "stopped": stopped_now}
                        reason = f"chain_budget_exceeded:{breached}"
                        _record_stopped(
                            tdir,
                            {
                                "task_id": task_id,
                                "status": "stopped",
                                "error_class": "budget_limit",
                                "reason": reason,
                                "error": f"Chain `{chain_id}` exceeded budget ({breached}); action={action}",
                                "budget_status": eval_res,
                                "stopped_at": now_iso(),
                            },
                        )
                        return {
                            "state": "stopped",
                            "task_id": task_id,
                            "status": "stopped",
                            "reason": reason,
                            "error_class": "budget_limit",
                            "budget_status": eval_res,
                        }

        merged_deps: list[dict[str, Any]] = []
        if auto_merge_deps:
            for dep_id in depends_on:
                dep_dir = _tasks_root_no_mkdir() / dep_id
                dep_done = read_json(dep_dir / "DONE.json")
                dep_meta = read_json(dep_dir / "meta.json")
                if not isinstance(dep_done, dict) or dep_done.get("status") != "ok":
                    continue
                if not isinstance(dep_meta, dict):
                    continue
                if not str(dep_meta.get("worktree_branch") or "").strip():
                    continue
                if dep_meta.get("merged_commit") or dep_meta.get("merged_at"):
                    merged_deps.append(
                        {
                            "task_id": dep_id,
                            "merged": False,
                            "already_merged": True,
                            "merged_commit": str(dep_meta.get("merged_commit") or ""),
                        }
                    )
                    continue

                repo_str = str(dep_meta.get("git_repo_root") or "").strip()
                if not repo_str:
                    _record_stopped(
                        tdir,
                        {
                            "task_id": task_id,
                            "reason": "dependency_merge_failed",
                            "error_class": "dependency_merge_failed",
                            "failed_dependency": dep_id,
                            "merge_error": "missing git_repo_root",
                            "error": f"Cannot auto-merge `{dep_id}`: missing git_repo_root",
                        },
                    )
                    return {
                        "state": "stopped",
                        "task_id": task_id,
                        "reason": "dependency_merge_failed",
                        "error_class": "dependency_merge_failed",
                        "failed_dependency": dep_id,
                        "merge_error": "missing git_repo_root",
                    }

                stopped_before_mlock = read_json(tdir / "STOPPED.json")
                if isinstance(stopped_before_mlock, dict):
                    return {"state": "cancelled", "task_id": task_id, "stopped": stopped_before_mlock}

                mlock = merge_lock_path(Path(repo_str))
                if not acquire_file_lock(
                    mlock,
                    stale_seconds=MERGE_LOCK_STALE_SECONDS,
                    wait_seconds=MERGE_LOCK_WAIT_SECONDS,
                ):
                    _record_stopped(
                        tdir,
                        {
                            "task_id": task_id,
                            "reason": "dependency_merge_failed",
                            "error_class": "dependency_merge_failed",
                            "failed_dependency": dep_id,
                            "merge_error": "merge_lock_timeout",
                            "error": f"Timed out waiting for merge lock on `{repo_str}` while merging `{dep_id}`",
                        },
                    )
                    return {
                        "state": "stopped",
                        "task_id": task_id,
                        "reason": "dependency_merge_failed",
                        "error_class": "dependency_merge_failed",
                        "failed_dependency": dep_id,
                        "merge_error": "merge_lock_timeout",
                    }

                try:
                    # Re-check cancellation immediately after acquiring merge lock.
                    stopped_in_mlock = read_json(tdir / "STOPPED.json")
                    if isinstance(stopped_in_mlock, dict):
                        return {"state": "cancelled", "task_id": task_id, "stopped": stopped_in_mlock}

                    # Re-read dep_meta under per-repo merge lock to prevent duplicate merges on fan-out.
                    dep_meta = read_json(dep_dir / "meta.json")
                    dep_done = read_json(dep_dir / "DONE.json")
                    if not isinstance(dep_meta, dict):
                        continue
                    if dep_meta.get("merged_commit") or dep_meta.get("merged_at"):
                        merged_deps.append(
                            {
                                "task_id": dep_id,
                                "merged": False,
                                "already_merged": True,
                                "merged_commit": str(dep_meta.get("merged_commit") or ""),
                            }
                        )
                        continue

                    dep_ws = Path(str(dep_meta.get("cwd") or repo_str)).resolve()
                    dep_cfg, _ = load_project_config(dep_ws)
                    res = effective_merge_fn(
                        dep_meta,
                        dep_cfg,
                        ff_only=(merge_strategy == "ff-only"),
                        squash=(merge_strategy == "squash"),
                        no_cleanup=False,
                        dry_run=False,
                        force=False,
                    )
                    if res.get("ok"):
                        mc = str(res.get("merged_commit") or "")
                        is_newly_merged = bool(res.get("merged"))
                        meta_dirty = False
                        if mc:
                            dep_meta["merged_commit"] = mc
                            meta_dirty = True
                        if is_newly_merged:
                            ma = str(res.get("merged_at") or now_iso())
                            dep_meta["merged_at"] = ma
                            dep_meta["merged_strategy"] = merge_strategy
                            meta_dirty = True
                            if isinstance(dep_done, dict):
                                dep_done["merged_at"] = ma
                                dep_done["merged_commit"] = mc
                                atomic_write_json(dep_dir / "DONE.json", dep_done)
                        cleanup_res = res.get("cleanup_result")
                        cleaned = bool(
                            res.get("cleaned_up")
                            or res.get("worktree_cleaned")
                            or (isinstance(cleanup_res, dict) and cleanup_res.get("action") == "removed")
                        )
                        if cleaned:
                            dep_meta["worktree_cleaned_at"] = now_iso()
                            meta_dirty = True
                        if meta_dirty:
                            atomic_write_json(dep_dir / "meta.json", dep_meta)
                        merged_deps.append(
                            {
                                "task_id": dep_id,
                                "merged": is_newly_merged,
                                "already_merged": not is_newly_merged,
                                "merged_commit": mc,
                                "action": str(res.get("action") or ""),
                            }
                        )
                    else:
                        merge_err = str(res.get("error") or res.get("action") or "merge_failed")[:500]
                        _record_stopped(
                            tdir,
                            {
                                "task_id": task_id,
                                "reason": "dependency_merge_failed",
                                "error_class": "dependency_merge_failed",
                                "failed_dependency": dep_id,
                                "merge_error": merge_err,
                                "error": f"Auto-merge of `{dep_id}` failed: {merge_err}",
                            },
                        )
                        return {
                            "state": "stopped",
                            "task_id": task_id,
                            "reason": "dependency_merge_failed",
                            "error_class": "dependency_merge_failed",
                            "failed_dependency": dep_id,
                            "merge_error": merge_err,
                        }
                finally:
                    _release_lock_if_owned(mlock)

        # Re-check cancellation right before spawning (in case cancel ran during auto_merge_deps).
        stopped_pre_spawn = read_json(tdir / "STOPPED.json")
        if isinstance(stopped_pre_spawn, dict):
            return {"state": "cancelled", "task_id": task_id, "stopped": stopped_pre_spawn}

        raw_brief_path = tdir / "brief_raw.md"
        if not raw_brief_path.exists():
            raw_brief_path = tdir / "brief.md"
        raw_brief = raw_brief_path.read_text(encoding="utf-8") if raw_brief_path.exists() else ""
        upstream_ctx = build_upstream_context(depends_on)
        enriched_brief = f"{upstream_ctx.rstrip()}\n\n---\n\n{raw_brief.lstrip()}" if upstream_ctx else raw_brief

        spawn_spec = dict(meta.get("spawn_spec") or {})
        eff_allow_single = bool(
            spawn_spec["allow_single"]
            if "allow_single" in spawn_spec and spawn_spec["allow_single"] is not None
            else meta.get("allow_single", False)
        )
        raw_step_mode_val = (
            spawn_spec.get("mode")
            if spawn_spec.get("mode") is not None
            else meta.get("mode")
        )
        step_cwd_str = str(Path(str(spawn_spec.get("cwd") or meta.get("cwd") or os.getcwd())).resolve())
        try:
            step_project_cfg, _ = load_project_config(Path(step_cwd_str))
        except RuntimeError:
            step_project_cfg = {}
        try:
            mode_policy = resolve_mode_policy(
                step_project_cfg,
                cli_mode=str(raw_step_mode_val) if raw_step_mode_val is not None else None,
                allow_single=eff_allow_single,
            )
        except ValueError as exc:
            err_msg = str(exc)
            _record_stopped(
                tdir,
                {
                    "task_id": task_id,
                    "reason": "chain_launch_failed",
                    "error_class": "runtime_error",
                    "exit_code": 2,
                    "error": err_msg,
                },
            )
            return {
                "state": "stopped",
                "task_id": task_id,
                "reason": "chain_launch_failed",
                "error_class": "runtime_error",
                "exit_code": 2,
                "error": err_msg,
            }
        eff_mode_upgraded_from = (
            spawn_spec.get("mode_upgraded_from")
            if spawn_spec.get("mode_upgraded_from") is not None
            else (
                meta.get("mode_upgraded_from")
                if meta.get("mode_upgraded_from") is not None
                else mode_policy["mode_upgraded_from"]
            )
        )
        eff_enforce_swarm = bool(mode_policy["enforce_swarm"])
        extra_meta = {
            "depends_on": depends_on,
            "auto_merge_deps": auto_merge_deps,
            "merge_strategy": merge_strategy,
            "on_dep_failure": on_dep_failure,
            "chain_id": chain_id,
            "queued_at": str(meta.get("queued_at") or ""),
            "queued": False,
            "launched": True,
            "launched_at": now_iso(),
            "state": "active",
            "watcher_pid": int(meta.get("watcher_pid") or 0),
            "merged_dependencies": merged_deps,
            "allow_single": eff_allow_single,
            "enforce_swarm": eff_enforce_swarm,
            "mode_upgraded_from": eff_mode_upgraded_from,
        }
        if isinstance(meta.get("budgets"), dict):
            extra_meta["budgets"] = dict(meta["budgets"])
        if isinstance(meta.get("budget_warnings"), list):
            extra_meta["budget_warnings"] = list(meta["budget_warnings"])
        spawn_kwargs: dict[str, Any] = {
            "title": str(spawn_spec.get("title") or meta.get("title") or task_id),
            "brief_text": enriched_brief,
            "mode": str(mode_policy["mode"]),
            "allow_single": eff_allow_single,
            "access": str(spawn_spec.get("access") or meta.get("access") or "rw"),
            "raw_model": spawn_spec.get("raw_model"),
            "raw_verifier_model": spawn_spec.get("raw_verifier_model"),
            "cross_verify": spawn_spec.get("cross_verify"),
            "fallback_model_raw": spawn_spec.get("fallback_model_raw"),
            "no_fallback": bool(spawn_spec.get("no_fallback", False)),
            "worktree": bool(spawn_spec.get("worktree", False)),
            "compute_target": spawn_spec.get("compute_target"),
            "execution_target": spawn_spec.get("execution_target"),
            "auto_archive_override": spawn_spec.get("auto_archive_override"),
            "strict_sync": bool(spawn_spec.get("strict_sync", False)),
            "skip_preflight": bool(spawn_spec.get("skip_preflight", False)),
            "force": bool(spawn_spec.get("force", False)),
            "allow_nested": bool(spawn_spec.get("allow_nested", False)),
            "parent_coordinator_id_override": str(spawn_spec.get("parent_coordinator_id") or ""),
            "project_id_override": spawn_spec.get("project_id") or meta.get("project_id") or None,
            "project_key_override": str(spawn_spec.get("project_key") or meta.get("project_key") or "").strip() or None,
            "cwd_override": spawn_spec.get("cwd") or meta.get("cwd") or None,
            "existing_task_id": task_id,
            "extra_meta": extra_meta,
        }

        def _invoke_spawn() -> tuple[int, str, str]:
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc_val = int(spawn_fn(**spawn_kwargs))
            return rc_val, out_buf.getvalue(), err_buf.getvalue()

        rc, _out_text, err_text = _invoke_spawn()
        if rc == 8:
            wait_s = _extract_cooldown_wait_seconds(err_text, meta, spawn_spec)
            remaining_wait = min(max(0.0, float(max_cooldown_wait)), max(0.0, wait_s))
            while remaining_wait > 0:
                stopped_cd = read_json(tdir / "STOPPED.json")
                if isinstance(stopped_cd, dict):
                    return {"state": "cancelled", "task_id": task_id, "stopped": stopped_cd}
                chunk = min(2.0, remaining_wait)
                sleep_fn(chunk)
                remaining_wait -= chunk
            stopped_post_cd = read_json(tdir / "STOPPED.json")
            if isinstance(stopped_post_cd, dict):
                return {"state": "cancelled", "task_id": task_id, "stopped": stopped_post_cd}
            extra_meta["launched_at"] = now_iso()
            rc, _out_text, err_text = _invoke_spawn()

        if rc != 0:
            error_class = _map_spawn_error_class(rc, err_text)
            stderr_tail = err_text.strip()[-1000:]
            _record_stopped(
                tdir,
                {
                    "task_id": task_id,
                    "reason": "chain_launch_failed",
                    "error_class": error_class,
                    "exit_code": rc,
                    "error": stderr_tail,
                },
            )
            return {
                "state": "stopped",
                "task_id": task_id,
                "reason": "chain_launch_failed",
                "error_class": error_class,
                "exit_code": rc,
                "error": stderr_tail,
            }

        return {
            "state": "launched",
            "task_id": task_id,
            "merged_dependencies": merged_deps,
        }
    except Exception:
        keep_lock = True
        raise
    finally:
        if not keep_lock:
            release_file_lock(lock_path)


def run_chain_watcher(
    task_id: str,
    *,
    poll: float = 2.0,
    max_wait: float = 86400.0,
    spawn_fn: Callable[..., int],
    merge_fn: Callable[..., dict[str, Any]] | None = None,
) -> int:
    deadline = time.monotonic() + max(0.0, float(max_wait))
    while True:
        res = step_queued_task(task_id, spawn_fn=spawn_fn, merge_fn=merge_fn)
        st = res.get("state")
        if st in ("launched", "already_launched", "cancelled"):
            return 0
        if st in ("stopped", "missing"):
            return 4
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            tdir = _tasks_root_no_mkdir() / task_id
            if (tdir / "meta.json").exists() and not (tdir / "STOPPED.json").exists():
                _record_stopped(
                    tdir,
                    {
                        "task_id": task_id,
                        "reason": "chain_watcher_timeout",
                        "error_class": "timeout",
                        "error": f"Chain watcher exceeded max_wait={max_wait}s",
                    },
                )
            return 5
        time.sleep(min(max(0.1, float(poll)), remaining))


def _bool_from_layers(*values: Any, default: bool = False) -> bool:
    for v in values:
        if v is not None:
            return bool(v)
    return default


def validate_chain_spec(
    spec: dict[str, Any],
    base_dir: Path | None = None,
) -> dict[str, Any]:
    if not isinstance(spec, dict):
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_spec",
            "message": "Chain spec must be a JSON object.",
        }

    name = str(spec.get("name") or "chain").strip() or "chain"
    defaults = spec.get("defaults") if isinstance(spec.get("defaults"), dict) else {}
    steps_raw = spec.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_spec",
            "message": "Chain spec must include a non-empty `steps` array.",
        }

    chain_auto_merge = _bool_from_layers(
        defaults.get("auto_merge_deps"),
        defaults.get("auto_merge"),
        spec.get("auto_merge_deps"),
        spec.get("auto_merge"),
        default=False,
    )
    chain_merge_strategy = str(
        defaults.get("merge_strategy") or spec.get("merge_strategy") or "default"
    ).strip()
    if chain_merge_strategy not in VALID_MERGE_STRATEGIES:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_merge_strategy",
            "message": f"Invalid merge_strategy `{chain_merge_strategy}`; expected one of {list(VALID_MERGE_STRATEGIES)}.",
        }
    chain_on_dep_failure = str(
        defaults.get("on_dep_failure") or spec.get("on_dep_failure") or "cancel"
    ).strip()
    if chain_on_dep_failure not in VALID_ON_DEP_FAILURE:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_on_dep_failure",
            "message": f"Invalid on_dep_failure `{chain_on_dep_failure}`; expected one of {list(VALID_ON_DEP_FAILURE)}.",
        }

    if "allow_single" in spec and spec["allow_single"] is not None and not isinstance(spec["allow_single"], bool):
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_allow_single",
            "message": f"Invalid `allow_single` ({spec['allow_single']!r}); expected a boolean.",
        }
    if (
        "allow_single" in defaults
        and defaults["allow_single"] is not None
        and not isinstance(defaults["allow_single"], bool)
    ):
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_allow_single",
            "message": f"Invalid `defaults.allow_single` ({defaults['allow_single']!r}); expected a boolean.",
        }

    chain_budgets_overrides: dict[str, Any] = {}
    chain_budgets_norm: dict[str, Any] | None = None
    for budget_src_label, raw_budgets in (
        ("defaults.budgets", defaults.get("budgets")),
        ("budgets", spec.get("budgets")),
    ):
        if raw_budgets is None:
            continue
        if not isinstance(raw_budgets, dict):
            raise ValueError(f"Invalid `{budget_src_label}`: expected a JSON object.")
        norm_b = normalize_budgets_override(raw_budgets)
        chain_budgets_overrides.update(_extract_budget_override_subset(raw_budgets, norm_b))
    if "budgets" in spec and spec["budgets"] is not None or (
        "budgets" in defaults and defaults["budgets"] is not None
    ):
        chain_budgets_norm = normalize_budgets_override(chain_budgets_overrides)

    ordered_ids: list[str] = []
    seen_ids: set[str] = set()
    for idx, step in enumerate(steps_raw):
        if not isinstance(step, dict):
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_step",
                "message": f"Step at index {idx} must be a JSON object.",
            }
        sid = str(step.get("id") or "").strip()
        if not sid or not _STEP_ID_RE.match(sid):
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_step_id",
                "message": f"Invalid step id {sid!r} at index {idx}; must match ^[A-Za-z0-9][A-Za-z0-9_-]*$.",
            }
        if sid in seen_ids:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "duplicate_step_id",
                "message": f"Duplicate step id `{sid}`.",
            }
        seen_ids.add(sid)
        ordered_ids.append(sid)

    def _pick(step: dict[str, Any], *keys: str, default: Any = None) -> Any:
        for src in (step, defaults, spec):
            for k in keys:
                if k in src and src[k] is not None:
                    return src[k]
        return default

    normalized_steps: list[dict[str, Any]] = []
    internal_deps_map: dict[str, list[str]] = {}
    children_map: dict[str, list[str]] = {sid: [] for sid in ordered_ids}

    for step in steps_raw:
        sid = str(step["id"]).strip()
        title = str(step.get("title") or "").strip()
        if not title:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "missing_title",
                "message": f"Step `{sid}` requires a non-empty `title`.",
            }

        brief_file = step.get("brief_file")
        if brief_file is not None and str(brief_file).strip():
            bf_path = Path(str(brief_file).strip())
            if not bf_path.is_absolute() and base_dir is not None:
                bf_path = (base_dir / bf_path).resolve()
            if not bf_path.is_file():
                return {
                    "ok": False,
                    "exit_code": 2,
                    "error": "missing_brief_file",
                    "message": f"Step `{sid}` brief_file not found: {bf_path}",
                }
            try:
                brief_text = bf_path.read_text(encoding="utf-8")
            except OSError as exc:
                return {
                    "ok": False,
                    "exit_code": 2,
                    "error": "unreadable_brief_file",
                    "message": f"Step `{sid}` brief_file unreadable ({bf_path}): {exc}",
                }
        elif step.get("brief") is not None:
            brief_text = str(step.get("brief"))
        else:
            brief_text = ""

        if not brief_text.strip():
            return {
                "ok": False,
                "exit_code": 2,
                "error": "missing_brief",
                "message": f"Step `{sid}` requires non-empty `brief` or `brief_file`.",
            }

        if (
            "allow_single" in step
            and step["allow_single"] is not None
            and not isinstance(step["allow_single"], bool)
        ):
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_allow_single",
                "message": f"Step `{sid}` has invalid `allow_single` ({step['allow_single']!r}); expected a boolean.",
            }
        step_allow_single = bool(_pick(step, "allow_single", default=False))

        raw_mode_val = _pick(step, "mode", default=None)
        if raw_mode_val is not None:
            if not isinstance(raw_mode_val, str):
                return {
                    "ok": False,
                    "exit_code": 2,
                    "error": "invalid_mode",
                    "message": f"Step `{sid}` has invalid mode {raw_mode_val!r}; expected 'swarm' or 'single'.",
                }
            raw_mode_spec: str | None = raw_mode_val.strip().lower()
            if raw_mode_spec not in ("swarm", "single"):
                return {
                    "ok": False,
                    "exit_code": 2,
                    "error": "invalid_mode",
                    "message": f"Step `{sid}` has invalid mode `{raw_mode_spec}`; expected 'swarm' or 'single'.",
                }
            mode = raw_mode_spec
        else:
            raw_mode_spec = None
            mode = "swarm"
        access = str(_pick(step, "access", default="rw")).strip()
        if access not in ("rw", "ro"):
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_access",
                "message": f"Step `{sid}` has invalid access `{access}`; expected 'rw' or 'ro'.",
            }
        step_strategy = str(_pick(step, "merge_strategy", default=chain_merge_strategy)).strip()
        if step_strategy not in VALID_MERGE_STRATEGIES:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_merge_strategy",
                "message": f"Step `{sid}` has invalid merge_strategy `{step_strategy}`.",
            }
        step_on_fail = str(_pick(step, "on_dep_failure", default=chain_on_dep_failure)).strip()
        if step_on_fail not in VALID_ON_DEP_FAILURE:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_on_dep_failure",
                "message": f"Step `{sid}` has invalid on_dep_failure `{step_on_fail}`.",
            }

        raw_deps = step.get("depends_on")
        if isinstance(raw_deps, list):
            deps = parse_depends_on([str(d) for d in raw_deps])
        elif isinstance(raw_deps, str):
            deps = parse_depends_on([raw_deps])
        elif raw_deps is None:
            deps = []
        else:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_depends_on",
                "message": f"Step `{sid}` has invalid `depends_on`; expected list or comma-separated string.",
            }

        internal_deps: list[str] = []
        external_deps: list[str] = []
        unknown_deps: list[str] = []
        for d in deps:
            if d in seen_ids:
                internal_deps.append(d)
            elif _load_task_meta_readonly(d) is not None:
                external_deps.append(d)
            else:
                unknown_deps.append(d)
        if unknown_deps:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "unknown_dependency",
                "message": f"Step `{sid}` references unknown dependency(ies): {', '.join(unknown_deps)}",
                "step_id": sid,
                "unknown_dependencies": unknown_deps,
            }

        internal_deps_map[sid] = internal_deps
        for u in internal_deps:
            children_map[u].append(sid)

        step_auto_merge = _bool_from_layers(
            step.get("auto_merge_deps"),
            step.get("auto_merge"),
            default=chain_auto_merge,
        )
        keep_open = bool(_pick(step, "keep_open", default=False))
        raw_auto_archive = _pick(step, "auto_archive", default=None)
        auto_archive_override = "off" if keep_open else raw_auto_archive

        raw_step_budgets = step.get("budgets")
        step_budgets_norm: dict[str, Any] | None = None
        step_budgets_overrides: dict[str, Any] = {}
        if raw_step_budgets is not None:
            if not isinstance(raw_step_budgets, dict):
                raise ValueError(f"Step `{sid}` has invalid `budgets`: expected a JSON object.")
            step_budgets_norm = normalize_budgets_override(
                raw_step_budgets,
                base=chain_budgets_norm,
            )
            step_budgets_overrides = _extract_budget_override_subset(
                raw_step_budgets,
                normalize_budgets_override(raw_step_budgets),
            )

        normalized_steps.append(
            {
                "id": sid,
                "title": title,
                "brief": brief_text,
                "mode": mode,
                "raw_mode_spec": raw_mode_spec,
                "allow_single": step_allow_single,
                "access": access,
                "raw_model": _pick(step, "model", "raw_model", default=None),
                "raw_verifier_model": _pick(step, "verifier_model", "raw_verifier_model", default=None),
                "cross_verify": _pick(step, "cross_verify", default=None),
                "fallback_model_raw": _pick(step, "fallback_model", "fallback_model_raw", default=None),
                "no_fallback": bool(_pick(step, "no_fallback", default=False)),
                "worktree": bool(_pick(step, "worktree", default=False)),
                "compute_target": _pick(step, "compute_target", default=None),
                "execution_target": _pick(step, "execution_target", "target", default=None),
                "auto_archive_override": auto_archive_override,
                "strict_sync": bool(_pick(step, "strict_sync", default=False)),
                "skip_preflight": bool(_pick(step, "skip_preflight", default=False)),
                "force": bool(_pick(step, "force", default=False)),
                "budgets": step_budgets_norm,
                "budgets_overrides": step_budgets_overrides,
                "depends_on": deps,
                "internal_depends_on": internal_deps,
                "external_depends_on": external_deps,
                "auto_merge_deps": step_auto_merge,
                "merge_strategy": step_strategy,
                "on_dep_failure": step_on_fail,
            }
        )

    # Kahn's topological sort with parallel layer computation.
    in_degree = {sid: len(internal_deps_map[sid]) for sid in ordered_ids}
    order_index = {sid: i for i, sid in enumerate(ordered_ids)}
    layers: list[list[str]] = []
    current = [sid for sid in ordered_ids if in_degree[sid] == 0]
    while current:
        layers.append(list(current))
        next_set: set[str] = set()
        for u in current:
            for v in children_map[u]:
                in_degree[v] -= 1
                if in_degree[v] == 0:
                    next_set.add(v)
        current = sorted(next_set, key=lambda sid: order_index[sid])

    if sum(len(layer) for layer in layers) != len(ordered_ids):
        remaining = [sid for sid in ordered_ids if in_degree[sid] > 0]
        return {
            "ok": False,
            "exit_code": 2,
            "error": "dependency_cycle",
            "message": f"Dependency cycle detected involving steps: {', '.join(remaining)}",
            "cycle_steps": remaining,
        }

    step_layer: dict[str, int] = {}
    for li, layer in enumerate(layers):
        for sid in layer:
            step_layer[sid] = li
    for s in normalized_steps:
        s["layer"] = step_layer[s["id"]]

    return {
        "ok": True,
        "valid": True,
        "name": name,
        "auto_merge": chain_auto_merge,
        "merge_strategy": chain_merge_strategy,
        "on_dep_failure": chain_on_dep_failure,
        "budgets": chain_budgets_norm,
        "budgets_overrides": chain_budgets_overrides,
        "layers": layers,
        "steps": normalized_steps,
        "step_map": {s["id"]: s for s in normalized_steps},
    }


def execute_chain_run(
    spec: dict[str, Any],
    *,
    base_dir: Path | None = None,
    auto_merge: bool | None = None,
    merge_strategy: str | None = None,
    on_dep_failure: str | None = None,
    cli_mode: str | None = None,
    allow_single: bool = False,
    cli_max_runtime: int | None = None,
    cli_max_tokens: int | None = None,
    cli_max_compactions: int | None = None,
    cli_budget_action: str | None = None,
    cwd: str | None = None,
    project_id: str | None = None,
    parent_coordinator_id: str = "",
    allow_nested: bool = False,
    start_watcher: bool = True,
    script_path: Path | None = None,
    spawn_fn: Callable[..., int],
) -> tuple[dict[str, Any], int]:
    spec_eff = dict(spec) if isinstance(spec, dict) else spec
    if isinstance(spec_eff, dict):
        defaults_eff = dict(spec_eff["defaults"]) if isinstance(spec_eff.get("defaults"), dict) else {}
        if auto_merge is not None:
            spec_eff["auto_merge"] = bool(auto_merge)
            defaults_eff["auto_merge_deps"] = bool(auto_merge)
            defaults_eff["auto_merge"] = bool(auto_merge)
        if merge_strategy is not None:
            spec_eff["merge_strategy"] = merge_strategy
            defaults_eff["merge_strategy"] = merge_strategy
        if on_dep_failure is not None:
            spec_eff["on_dep_failure"] = on_dep_failure
            defaults_eff["on_dep_failure"] = on_dep_failure
        if defaults_eff:
            spec_eff["defaults"] = defaults_eff

    try:
        validated = validate_chain_spec(spec_eff, base_dir=base_dir)
    except ValueError as exc:
        return (
            {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_budgets",
                "message": str(exc),
            },
            2,
        )
    if not validated.get("ok"):
        return validated, int(validated.get("exit_code", 2))

    sp = (
        Path(script_path).resolve()
        if script_path is not None
        else (Path(__file__).resolve().parent / "swarmer.py")
    )
    cwd_str = str(Path(cwd or os.getcwd()).resolve())
    proj_id, pkey = resolve_project_identity(project_id, cwd_str)

    try:
        project_cfg, _ = load_project_config(Path(cwd_str))
    except RuntimeError:
        project_cfg = {}

    try:
        # Precedence for chain-level budgets: CLI > spec.budgets > .swarmer.json > user config > defaults.
        base_budgets = resolve_budget_policy(project_cfg)
        chain_budgets = normalize_budgets_override(
            validated.get("budgets_overrides") or None,
            base=base_budgets,
        )
        cli_override: dict[str, Any] = {}
        if cli_max_runtime is not None:
            cli_override["max_runtime"] = cli_max_runtime
        if cli_max_tokens is not None:
            cli_override["max_tokens"] = cli_max_tokens
        if cli_max_compactions is not None:
            cli_override["max_compactions"] = cli_max_compactions
        if cli_budget_action is not None:
            cli_override["action"] = cli_budget_action
        if cli_override:
            chain_budgets = normalize_budgets_override(cli_override, base=chain_budgets)

        step_budgets_map: dict[str, dict[str, Any]] = {}
        for step in validated["steps"]:
            ov = step.get("budgets_overrides") or None
            step_budgets_map[step["id"]] = normalize_budgets_override(ov, base=chain_budgets)
    except ValueError as exc:
        return (
            {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_budgets",
                "message": str(exc),
            },
            2,
        )

    try:
        if not isinstance(allow_single, bool):
            raise ValueError(f"Invalid allow_single ({allow_single!r}); expected a boolean.")
        step_mode_policies: dict[str, dict[str, Any]] = {}
        for step in validated["steps"]:
            eff_mode = cli_mode if cli_mode is not None else step.get("raw_mode_spec")
            eff_allow_single = bool(allow_single or step.get("allow_single", False))
            step_mode_policies[step["id"]] = resolve_mode_policy(
                project_cfg,
                cli_mode=eff_mode,
                allow_single=eff_allow_single,
            )
    except ValueError as exc:
        return (
            {
                "ok": False,
                "exit_code": 2,
                "error": "invalid_mode",
                "message": str(exc),
            },
            2,
        )

    chain_id = make_chain_id(validated["name"])
    id_to_task_id: dict[str, str] = {}
    for step in validated["steps"]:
        id_to_task_id[step["id"]] = _make_task_id(f"{step['id']}-{step['title']}")

    ts = now_iso()
    record_steps: list[dict[str, Any]] = []
    for step in validated["steps"]:
        sid = step["id"]
        step_mp = step_mode_policies[sid]
        mapped_deps = [id_to_task_id.get(d, d) for d in step["depends_on"]]
        launch_mode = "immediate" if not mapped_deps else "queued"
        record_steps.append(
            {
                "id": sid,
                "task_id": id_to_task_id[sid],
                "title": step["title"],
                "layer": step["layer"],
                "mode": step_mp["mode"],
                "allow_single": step_mp["allow_single"],
                "enforce_swarm": step_mp["enforce_swarm"],
                "mode_upgraded_from": step_mp["mode_upgraded_from"],
                "depends_on": list(step["depends_on"]),
                "depends_on_tasks": mapped_deps,
                "auto_merge_deps": step["auto_merge_deps"],
                "merge_strategy": step["merge_strategy"],
                "on_dep_failure": step["on_dep_failure"],
                "launch_mode": launch_mode,
                "budgets": dict(step_budgets_map[sid]),
            }
        )

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "chain_id": chain_id,
        "name": validated["name"],
        "project_key": pkey,
        "project_id": proj_id,
        "cwd": cwd_str,
        "auto_merge": validated["auto_merge"],
        "merge_strategy": validated["merge_strategy"],
        "on_dep_failure": validated["on_dep_failure"],
        "budgets": dict(chain_budgets),
        "budget_warnings": [],
        "layers": validated["layers"],
        "steps": record_steps,
        "created_at": ts,
        "created_ts": time.time(),
        "updated_at": ts,
        "cancelled_at": None,
        "cancel_reason": "",
        "launch_errors": [],
    }
    save_chain_record(record)

    step_map = validated["step_map"]
    launch_errors: list[dict[str, Any]] = []
    launched_immediate: list[str] = []
    queued_steps: list[str] = []

    for layer in validated["layers"]:
        for sid in layer:
            step = step_map[sid]
            step_mp = step_mode_policies[sid]
            step_task_id = id_to_task_id[sid]
            mapped_deps = [id_to_task_id.get(d, d) for d in step["depends_on"]]
            step_budgets = dict(step_budgets_map[sid])

            spawn_spec = {
                "title": step["title"],
                "mode": step_mp["mode"],
                "allow_single": step_mp["allow_single"],
                "enforce_swarm": step_mp["enforce_swarm"],
                "mode_upgraded_from": step_mp["mode_upgraded_from"],
                "access": step["access"],
                "raw_model": step["raw_model"],
                "raw_verifier_model": step["raw_verifier_model"],
                "cross_verify": step["cross_verify"],
                "fallback_model_raw": step["fallback_model_raw"],
                "no_fallback": step["no_fallback"],
                "worktree": step["worktree"],
                "compute_target": step["compute_target"],
                "execution_target": step["execution_target"],
                "auto_archive_override": step["auto_archive_override"],
                "strict_sync": step["strict_sync"],
                "skip_preflight": step["skip_preflight"],
                "force": step["force"],
                "budgets": dict(step_budgets),
                "allow_nested": allow_nested,
                "parent_coordinator_id": parent_coordinator_id,
                "project_id": proj_id,
                "project_key": pkey,
                "cwd": cwd_str,
            }

            if not mapped_deps:
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = int(
                        spawn_fn(
                            title=step["title"],
                            brief_text=step["brief"],
                            mode=step_mp["mode"],
                            allow_single=step_mp["allow_single"],
                            access=step["access"],
                            raw_model=step["raw_model"],
                            raw_verifier_model=step["raw_verifier_model"],
                            cross_verify=step["cross_verify"],
                            fallback_model_raw=step["fallback_model_raw"],
                            no_fallback=step["no_fallback"],
                            worktree=step["worktree"],
                            compute_target=step["compute_target"],
                            execution_target=step["execution_target"],
                            auto_archive_override=step["auto_archive_override"],
                            strict_sync=step["strict_sync"],
                            skip_preflight=step["skip_preflight"],
                            force=step["force"],
                            allow_nested=allow_nested,
                            parent_coordinator_id_override=parent_coordinator_id,
                            project_id_override=proj_id or None,
                            project_key_override=pkey,
                            cwd_override=cwd_str,
                            existing_task_id=step_task_id,
                            extra_meta={
                                "chain_id": chain_id,
                                "chain_step_id": sid,
                                "depends_on": [],
                                "auto_merge_deps": step["auto_merge_deps"],
                                "merge_strategy": step["merge_strategy"],
                                "on_dep_failure": step["on_dep_failure"],
                                "allow_single": step_mp["allow_single"],
                                "enforce_swarm": step_mp["enforce_swarm"],
                                "mode_upgraded_from": step_mp["mode_upgraded_from"],
                                "budgets": dict(step_budgets),
                                "budget_warnings": [],
                                "queued": False,
                                "launched": True,
                                "launched_at": now_iso(),
                                "state": "active",
                            },
                        )
                    )
                if rc == 0:
                    launched_immediate.append(step_task_id)
                else:
                    err_tail = err_buf.getvalue().strip()[-1000:]
                    ec = _map_spawn_error_class(rc, err_tail)
                    tdir = tasks_dir() / step_task_id
                    tdir.mkdir(parents=True, exist_ok=True)
                    if not (tdir / "meta.json").exists():
                        atomic_write_json(
                            tdir / "meta.json",
                            {
                                "schema_version": SCHEMA_VERSION,
                                "task_id": step_task_id,
                                "title": step["title"],
                                "state": "stopped",
                                "queued": False,
                                "launched": False,
                                "created_at": now_iso(),
                                "created_ts": time.time(),
                                "conversation_id": "",
                                "execution_target": str(step["execution_target"] or "local"),
                                "project_id": proj_id,
                                "project_key": pkey,
                                "cwd": cwd_str,
                                "mode": step_mp["mode"],
                                "allow_single": step_mp["allow_single"],
                                "enforce_swarm": step_mp["enforce_swarm"],
                                "mode_upgraded_from": step_mp["mode_upgraded_from"],
                                "access": step["access"],
                                "model": _resolve_display_model(spawn_spec, cwd_str),
                                "chain_id": chain_id,
                                "chain_step_id": sid,
                                "depends_on": [],
                                "budgets": dict(step_budgets),
                                "budget_warnings": [],
                            },
                        )
                    if not (tdir / "STOPPED.json").exists():
                        _record_stopped(
                            tdir,
                            {
                                "task_id": step_task_id,
                                "reason": "chain_launch_failed",
                                "error_class": ec,
                                "exit_code": rc,
                                "error": err_tail,
                            },
                        )
                    launch_errors.append(
                        {
                            "step_id": sid,
                            "task_id": step_task_id,
                            "exit_code": rc,
                            "error_class": ec,
                            "error": err_tail,
                        }
                    )
            else:
                queue_dependent_task(
                    task_id=step_task_id,
                    title=step["title"],
                    brief_text=step["brief"],
                    depends_on=mapped_deps,
                    auto_merge_deps=step["auto_merge_deps"],
                    merge_strategy=step["merge_strategy"],
                    on_dep_failure=step["on_dep_failure"],
                    spawn_spec=spawn_spec,
                    chain_id=chain_id,
                    budgets=step_budgets,
                    start_watcher=start_watcher,
                    script_path=sp,
                )
                queued_steps.append(step_task_id)

    lock_path = _chain_lock_path(chain_id)
    got_lock = acquire_file_lock(lock_path, stale_seconds=30.0, wait_seconds=10.0, poll=0.05)
    try:
        latest = load_chain_record(chain_id) if got_lock else None
        target_rec = latest if isinstance(latest, dict) else record
        target_rec["launch_errors"] = launch_errors
        target_rec["updated_at"] = now_iso()
        save_chain_record(target_rec)
    finally:
        if got_lock:
            _release_lock_if_owned(lock_path)

    result = {
        "ok": not launch_errors,
        "status": "partial_launch_failure" if launch_errors else "started",
        "chain_id": chain_id,
        "name": validated["name"],
        "budgets": dict(chain_budgets),
        "layers": validated["layers"],
        "tasks": id_to_task_id,
        "steps": record_steps,
        "launched": launched_immediate,
        "queued": queued_steps,
        "launch_errors": launch_errors,
        "wait_command": f'python3 "{sp}" chain wait {chain_id}',
        "status_command": f'python3 "{sp}" chain status {chain_id}',
    }
    return result, (4 if launch_errors else 0)


def build_chain_status(
    chain_id: str,
    live_snap_fn: Callable[[str], dict[str, Any]] | None = None,
    *,
    include_budget_usage: bool = True,
    token_cache: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    record = load_chain_record(chain_id)
    if record is None:
        return None

    budgets = record.get("budgets") if isinstance(record.get("budgets"), dict) else None
    budget_warnings = (
        list(record.get("budget_warnings") or [])
        if isinstance(record.get("budget_warnings"), list)
        else []
    )

    troot = _tasks_root_no_mkdir()
    step_statuses: list[dict[str, Any]] = []
    counts = {
        "total": 0,
        "done_ok": 0,
        "failed": 0,
        "cancelled": 0,
        "queued": 0,
        "running": 0,
    }

    for rec_step in record.get("steps") or []:
        tid = str(rec_step.get("task_id") or "")
        counts["total"] += 1
        tdir = troot / tid
        meta = read_json(tdir / "meta.json") if _is_safe_id(tid) else None
        done = read_json(tdir / "DONE.json") if _is_safe_id(tid) else None
        stopped = read_json(tdir / "STOPPED.json") if _is_safe_id(tid) else None
        meta_d = meta if isinstance(meta, dict) else {}
        done_d = done if isinstance(done, dict) else None
        stopped_d = stopped if isinstance(stopped, dict) else None

        queued = False
        terminal = False
        ok = False
        watcher_pid = int(meta_d.get("watcher_pid") or 0)
        watcher_alive: bool | None = None
        error_class = ""
        reason = ""
        summary = ""
        cid = str(meta_d.get("conversation_id") or "")

        if done_d is not None:
            terminal = True
            st = str(done_d.get("status") or "unknown")
            state = f"done:{st}"
            summary = _clip(str(done_d.get("summary") or ""), 300)
            if st == "ok":
                ok = True
                counts["done_ok"] += 1
            else:
                error_class = st
                counts["failed"] += 1
        elif stopped_d is not None:
            terminal = True
            error_class = str(stopped_d.get("error_class") or "stopped")
            reason = str(stopped_d.get("reason") or stopped_d.get("error") or "")[:300]
            state = f"stopped:{error_class}"
            if error_class == "cancelled":
                counts["cancelled"] += 1
            else:
                counts["failed"] += 1
        elif is_task_queued(meta_d):
            queued = True
            state = format_queued_state(meta_d)
            if watcher_pid > 0:
                watcher_alive = is_pid_alive(watcher_pid)
            counts["queued"] += 1
        elif meta_d:
            if live_snap_fn is not None and cid and not cid.startswith("remote:"):
                try:
                    snap = live_snap_fn(cid)
                    if isinstance(snap, dict):
                        if snap.get("any_running"):
                            state = "running"
                        else:
                            state = str(snap.get("coord_state") or meta_d.get("state") or "active")
                    else:
                        state = str(meta_d.get("state") or "active")
                except Exception:  # noqa: BLE001
                    state = str(meta_d.get("state") or "active")
            else:
                state = str(meta_d.get("state") or "active")
            counts["running"] += 1
        else:
            state = "unknown"
            counts["running"] += 1

        step_entry: dict[str, Any] = {
            "id": str(rec_step.get("id") or tid),
            "task_id": tid,
            "title": str(rec_step.get("title") or meta_d.get("title") or tid),
            "layer": int(rec_step.get("layer") or 0),
            "depends_on": list(rec_step.get("depends_on") or []),
            "depends_on_tasks": list(rec_step.get("depends_on_tasks") or []),
            "state": state,
            "queued": queued,
            "terminal": terminal,
            "ok": ok,
            "conversation_id": cid,
            "watcher_pid": watcher_pid or None,
            "watcher_alive": watcher_alive,
            "merged_commit": str(meta_d.get("merged_commit") or (done_d or {}).get("merged_commit") or ""),
            "error_class": error_class,
            "reason": reason,
            "summary": summary,
            "completed_at": (done_d or {}).get("completed_at") if done_d else None,
            "stopped_at": (stopped_d or {}).get("stopped_at") if stopped_d else None,
        }
        step_budgets = meta_d.get("budgets") if isinstance(meta_d.get("budgets"), dict) else rec_step.get("budgets")
        if isinstance(step_budgets, dict):
            step_entry["budgets"] = dict(step_budgets)
        if isinstance(meta_d.get("budget_warnings"), list):
            step_entry["budget_warnings"] = list(meta_d["budget_warnings"])
        step_statuses.append(step_entry)

    total = counts["total"]
    all_terminal = total > 0 and (counts["done_ok"] + counts["failed"] + counts["cancelled"] == total)
    if all_terminal:
        if counts["done_ok"] == total:
            chain_state = "done:ok"
        elif record.get("cancelled_at") and counts["cancelled"] > 0 and counts["failed"] == 0:
            chain_state = "cancelled"
        elif counts["failed"] > 0:
            chain_state = "failed"
        else:
            chain_state = "cancelled" if counts["cancelled"] > 0 else "unknown"
    elif counts["running"] > 0:
        chain_state = "running"
    elif counts["queued"] > 0:
        chain_state = "queued"
    else:
        chain_state = "unknown"

    out: dict[str, Any] = {
        "chain_id": str(record.get("chain_id") or chain_id),
        "name": str(record.get("name") or chain_id),
        "state": chain_state,
        "project_key": str(record.get("project_key") or ""),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "cancelled_at": record.get("cancelled_at"),
        "cancel_reason": str(record.get("cancel_reason") or ""),
        "budgets": dict(budgets) if budgets is not None else None,
        "budget_warnings": budget_warnings,
        "layers": list(record.get("layers") or []),
        "counts": counts,
        "steps": step_statuses,
    }
    if include_budget_usage and _has_budget_limit(budgets):
        out["budget_usage"] = compute_chain_usage(chain_id, cache=token_cache)
    return out


def format_chain_wait_report(status_obj: dict[str, Any]) -> str:
    counts = status_obj.get("counts") or {}
    lines = [
        f"## Chain Result: {status_obj.get('name') or status_obj.get('chain_id')} (`{status_obj.get('chain_id')}`)",
        (
            f"- **State**: `{status_obj.get('state')}` | "
            f"**Steps**: {counts.get('total', 0)} "
            f"(ok={counts.get('done_ok', 0)}, failed={counts.get('failed', 0)}, "
            f"cancelled={counts.get('cancelled', 0)}, running={counts.get('running', 0)}, "
            f"queued={counts.get('queued', 0)})"
        ),
    ]

    budgets = status_obj.get("budgets")
    if _has_budget_limit(budgets):
        assert isinstance(budgets, dict)
        b_runtime = int(budgets.get("max_runtime") or 0)
        b_tokens = int(budgets.get("max_tokens") or 0)
        b_comp = int(budgets.get("max_compactions") or 0)
        b_action = str(budgets.get("action") or "pause")
        lines.append(
            f"- **Budgets**: runtime={f'{b_runtime}s' if b_runtime > 0 else 'off'}, "
            f"tokens={f'{b_tokens:,}' if b_tokens > 0 else 'off'}, "
            f"compactions={b_comp if b_comp > 0 else 'off'}, "
            f"action=`{b_action}`"
        )

    usage = status_obj.get("budget_usage")
    if isinstance(usage, dict):
        el = usage.get("elapsed_s")
        el_str = f"{el:.1f}s" if isinstance(el, (int, float)) else "n/a"
        lines.append(
            f"- **Budget Usage**: elapsed={el_str}, "
            f"active_tokens={_nonneg_int(usage.get('total_tokens')):,} "
            f"(cache_read={_nonneg_int(usage.get('cache_read_tokens')):,}), "
            f"compactions={_nonneg_int(usage.get('compactions'))}"
        )

    lines.append("")

    warnings = status_obj.get("budget_warnings")
    if isinstance(warnings, list) and warnings:
        lines.append("### Budget Warnings")
        for w in warnings:
            if isinstance(w, dict):
                metric = str(w.get("metric") or "budget")
                act = str(w.get("action") or "")
                msg = str(w.get("message") or f"limit={w.get('limit')} observed={w.get('observed')}")
                act_tag = f" (`{act}`)" if act else ""
                lines.append(f"- `{metric}`{act_tag}: {msg}")
            else:
                lines.append(f"- {w}")
        lines.append("")

    steps = list(status_obj.get("steps") or [])
    steps_by_layer: dict[int, list[dict[str, Any]]] = {}
    for s in steps:
        li = int(s.get("layer") or 0)
        steps_by_layer.setdefault(li, []).append(s)

    for li in sorted(steps_by_layer):
        lines.append(f"### Layer {li}")
        for s in steps_by_layer[li]:
            extras: list[str] = []
            if s.get("merged_commit"):
                extras.append(f"merged=`{str(s['merged_commit'])[:12]}`")
            if s.get("error_class"):
                extras.append(f"error_class=`{s['error_class']}`")
            extra_str = f" ({', '.join(extras)})" if extras else ""
            lines.append(f"- `{s.get('id')}` (`{s.get('task_id')}`): **{s.get('state')}**{extra_str}")
            if s.get("summary"):
                lines.append(f"  - {s['summary']}")
            elif s.get("reason"):
                lines.append(f"  - {s['reason']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def cancel_chain_tasks(
    chain_id: str,
    cancel_task_fn: Callable[[str, str], int],
    reason: str = "",
) -> dict[str, Any]:
    record = load_chain_record(chain_id)
    if record is None:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "unknown_chain_id",
            "message": f"unknown chain_id `{chain_id}`",
        }

    eff_reason = reason.strip() or f"chain {chain_id} cancelled"
    troot = _tasks_root_no_mkdir()

    queued_steps: list[dict[str, Any]] = []
    running_steps: list[dict[str, Any]] = []
    skipped: list[str] = []

    for rec_step in record.get("steps") or []:
        tid = str(rec_step.get("task_id") or "")
        if not tid or not _is_safe_id(tid):
            continue
        tdir = troot / tid
        if (tdir / "DONE.json").exists() or (tdir / "STOPPED.json").exists():
            skipped.append(tid)
            continue
        meta = read_json(tdir / "meta.json")
        if isinstance(meta, dict) and is_task_queued(meta):
            queued_steps.append(rec_step)
        else:
            running_steps.append(rec_step)

    cancelled_queued: list[str] = []
    cancelled_running: list[str] = []
    failed: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []

    # Cancel ALL queued steps FIRST so upstream cancellation cannot race a downstream launch.
    for rec_step in queued_steps:
        tid = str(rec_step["task_id"])
        rc = int(cancel_task_fn(tid, eff_reason))
        results.append({"step_id": rec_step.get("id"), "task_id": tid, "phase": "queued", "exit_code": rc})
        if rc == 0:
            cancelled_queued.append(tid)
        elif rc == 7:
            skipped.append(tid)
        else:
            failed.append({"step_id": rec_step.get("id"), "task_id": tid, "phase": "queued", "exit_code": rc})

    for rec_step in running_steps:
        tid = str(rec_step["task_id"])
        rc = int(cancel_task_fn(tid, eff_reason))
        results.append({"step_id": rec_step.get("id"), "task_id": tid, "phase": "running", "exit_code": rc})
        if rc == 0:
            cancelled_running.append(tid)
        elif rc == 7:
            skipped.append(tid)
        else:
            failed.append({"step_id": rec_step.get("id"), "task_id": tid, "phase": "running", "exit_code": rc})

    ts = now_iso()
    lock_path = _chain_lock_path(chain_id)
    got_lock = acquire_file_lock(lock_path, stale_seconds=30.0, wait_seconds=10.0, poll=0.05)
    try:
        latest = load_chain_record(chain_id) if got_lock else None
        target_rec = latest if isinstance(latest, dict) else record
        target_rec["cancelled_at"] = ts
        target_rec["cancel_reason"] = eff_reason
        target_rec["updated_at"] = ts
        save_chain_record(target_rec)
    finally:
        if got_lock:
            _release_lock_if_owned(lock_path)

    ok = len(failed) == 0
    return {
        "ok": ok,
        "exit_code": 0 if ok else 1,
        "chain_id": chain_id,
        "cancelled_at": ts,
        "reason": eff_reason,
        "cancelled_queued": cancelled_queued,
        "cancelled_running": cancelled_running,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    }
