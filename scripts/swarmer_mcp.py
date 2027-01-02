#!/usr/bin/env python3
"""Native stdio MCP App server for Swarmer Mission Control (v1.7.0).

Implements newline-delimited JSON-RPC 2.0 over stdin/stdout (UTF-8) using
Python 3.10+ stdlib only. All diagnostics go to stderr; stdout carries ONLY
valid JSON-RPC protocol lines.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from swarmer_chain import (  # noqa: E402
    build_chain_status,
    compute_chain_usage,
    is_task_queued,
    list_chain_records,
)
from swarmer_common import (  # noqa: E402
    DEFAULT_USER_CONFIG,
    atomic_write_json,
    list_active_cooldowns,
    live_conversation_snapshot,
    load_project_config,
    now_iso,
    pin_invariant,
    plugin_root,
    project_key as make_project_key,
    read_json,
    resolve_archive_policy,
    resolve_auto_bootstrap_policy,
    resolve_budget_policy,
    resolve_mode_policy,
    resolve_model_defaults,
    state_root,
    unpin_invariant,
)
from swarmer_git import (  # noqa: E402
    cleanup_worktree,
    collect_worktree_hygiene,
    merge_worktree,
)
from swarmer_ops import (  # noqa: E402
    compute_stats,
    run_doctor,
)
from swarmer_templates import (  # noqa: E402
    list_templates,
    show_template,
)

SERVER_NAME = "swarmer-dashboard"
SERVER_VERSION = "1.7.0"
DASHBOARD_URI = "ui://swarmer/dashboard.html"
DASHBOARD_MIME = "text/html;profile=mcp-app"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

MAX_HTML_BYTES = 10 * 1024 * 1024  # 10 MiB MCP App resource ceiling
MAX_REPORT_CHARS = 32_768
MAX_RULE_CHARS = 500
MAX_REASON_CHARS = 500
MAX_PAYLOAD_BYTES = 650_000  # strict headroom under 700 KB (and 1 MiB trajectory cap)
MAX_TASKS = 50
MAX_CHAINS = 20
MAX_MEMORY_ENTRIES = 20
MAX_INVARIANTS = 200
MAX_LIVE_ENRICH = 10

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HASHED_PKEY_RE = re.compile(r"^dir-[0-9a-f]{12}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_OPEN_DASHBOARD_META: dict[str, Any] = {
    "ui": {"resourceUri": DASHBOARD_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "aux_pane",
                "title": "Swarmer",
                "hideFloatingComposer": True,
            },
            {
                "type": "global",
                "title": "Swarmer",
            },
        ]
    },
}

_APP_ONLY_META: dict[str, Any] = {
    "ui": {"visibility": ["app"]},
}


class _McpProtocolError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _is_safe_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if not value or len(value) > 128 or "\x00" in value:
        return False
    if ".." in value or "/" in value or "\\" in value:
        return False
    return bool(_SAFE_ID_RE.fullmatch(value))


def _sanitize_single_line(text: str, max_len: int) -> str:
    cleaned = _CTRL_CHARS_RE.sub("", text)
    cleaned = " ".join(cleaned.strip().splitlines()).strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def _clip_text(text: Any, max_len: int, suffix: str = "...") -> str:
    s = str(text or "")
    if len(s) <= max_len:
        return s
    keep = max(0, max_len - len(suffix))
    return s[:keep] + suffix


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return 0
    return iv if iv > 0 else 0


def _parse_iso_ts(raw: Any) -> float:
    if raw is None or raw == "" or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _ts_to_iso(ts: float) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tasks_root() -> Path:
    return state_root() / "tasks"


def _projects_root() -> Path:
    return state_root() / "projects"


def _chains_root() -> Path:
    return state_root() / "chains"


def _safe_task_dir(task_id: str) -> Path | None:
    if not _is_safe_id(task_id):
        return None
    troot = _tasks_root().resolve()
    tdir = (troot / task_id).resolve()
    if tdir.parent != troot or not tdir.is_dir():
        return None
    return tdir


def _has_rpc_env() -> bool:
    return bool(
        os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    )


def _known_project_keys() -> set[str]:
    keys: set[str] = set()
    proot = _projects_root()
    if proot.is_dir():
        try:
            for entry in proot.iterdir():
                if entry.is_dir() and not entry.is_symlink() and _is_safe_id(entry.name):
                    keys.add(entry.name)
        except OSError:
            pass
    troot = _tasks_root()
    if troot.is_dir():
        try:
            for entry in troot.iterdir():
                if not entry.is_dir():
                    continue
                meta = read_json(entry / "meta.json")
                if isinstance(meta, dict):
                    pk = str(meta.get("project_key") or "").strip()
                    if _is_safe_id(pk):
                        keys.add(pk)
        except OSError:
            pass
    croot = _chains_root()
    if croot.is_dir():
        try:
            for entry in croot.glob("*.json"):
                data = read_json(entry)
                if isinstance(data, dict):
                    pk = str(data.get("project_key") or "").strip()
                    if _is_safe_id(pk):
                        keys.add(pk)
        except OSError:
            pass
    return keys


def _resolve_target_project_key(
    *,
    project_key_arg: str | None = None,
    project_id: str | None = None,
    cwd: str | None = None,
) -> str:
    """Resolve an explicit project_key, project_id, or cwd without double-hashing known keys."""
    if project_key_arg is not None:
        raw_pk = str(project_key_arg).strip()
        if raw_pk:
            if not _is_safe_id(raw_pk):
                raise ValueError(f"Invalid project_key: {raw_pk!r}")
            return raw_pk

    if project_id is not None:
        raw_pid = str(project_id).strip()
        if raw_pid:
            if _is_safe_id(raw_pid) and (
                _HASHED_PKEY_RE.fullmatch(raw_pid) or raw_pid in _known_project_keys()
            ):
                return raw_pid
            if any(sep in raw_pid for sep in ("/", "\\")) or raw_pid in {".", ".."} or "\x00" in raw_pid:
                raise ValueError(f"Invalid project_id: {raw_pid!r}")
            computed = make_project_key(raw_pid, cwd)
            if not _is_safe_id(computed):
                raise ValueError(f"Invalid project_id: {raw_pid!r}")
            return computed

    if cwd is not None and str(cwd).strip():
        eff_cwd = str(Path(str(cwd)).expanduser().resolve())
        computed = make_project_key(None, eff_cwd)
    else:
        computed = make_project_key(None, os.getcwd())
    if not _is_safe_id(computed):
        raise ValueError(f"Resolved unsafe project_key: {computed!r}")
    return computed


def _read_invariants_readonly(pkey: str) -> list[str]:
    if not _is_safe_id(pkey):
        return []
    proot = _projects_root().resolve()
    ipath = (proot / pkey / "invariants.md").resolve()
    if ipath.parent.parent != proot or ipath.is_symlink() or not ipath.is_file():
        return []
    try:
        items: list[str] = []
        for line in ipath.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("- "):
                items.append(s[2:].strip())
        return items
    except OSError:
        return []


def _read_memory_readonly(pkey: str, limit: int = MAX_MEMORY_ENTRIES) -> list[tuple[float, str]]:
    if not _is_safe_id(pkey) or limit <= 0:
        return []
    proot = _projects_root().resolve()
    mpath = (proot / pkey / "memory.md").resolve()
    if mpath.parent.parent != proot or mpath.is_symlink() or not mpath.is_file():
        return []
    try:
        mtime = mpath.stat().st_mtime
        raw_lines = mpath.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    bullets: list[str] = []
    fallback: list[str] = []
    for line in raw_lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- ") or s.startswith("* "):
            bullets.append(s[2:].strip())
        elif not s.startswith("Compact rolling log of architectural decisions"):
            fallback.append(s)
    entries = bullets if bullets else fallback
    # Preserve order within file (newest appended last -> return with slight index tiebreaker).
    tail = entries[-limit:]
    return [(mtime + (i * 1e-6), text) for i, text in enumerate(tail)]


def _normalize_task_status(
    meta: dict[str, Any],
    done: dict[str, Any] | None,
    stopped: dict[str, Any] | None,
) -> tuple[str, str]:
    """Return `(status, error_class)` normalized for mission control UI."""
    if done is not None:
        raw_st = str(done.get("status") or "ok").strip().lower()
        ec = str(done.get("error_class") or "")
        if raw_st == "ok":
            return "done_ok", ec
        if raw_st == "partial":
            return "done_partial", ec
        if raw_st == "blocked":
            return "done_blocked", ec or "blocked"
        return "done_failed", ec or raw_st
    if stopped is not None:
        ec = str(stopped.get("error_class") or stopped.get("reason") or "stopped").strip()
        if ec.lower() == "cancelled":
            return "cancelled", "cancelled"
        if ec.lower() == "budget_limit":
            return "paused", "budget_limit"
        return "stopped", ec
    if is_task_queued(meta):
        return "queued", ""
    return "running", ""


def _extract_tokens(rec: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(rec, dict):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
            "active_tokens": 0,
            "compactions": 0,
        }
    tok = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
    in_t = _nonneg_int(
        tok["total_input_tokens"] if "total_input_tokens" in tok else rec.get("total_input_tokens")
    )
    out_t = _nonneg_int(
        tok["total_output_tokens"] if "total_output_tokens" in tok else rec.get("total_output_tokens")
    )
    cache_t = _nonneg_int(
        tok["total_cache_read_tokens"]
        if "total_cache_read_tokens" in tok
        else rec.get("total_cache_read_tokens")
    )
    comp = _nonneg_int(
        tok["total_compactions"] if "total_compactions" in tok else rec.get("total_compactions")
    )
    active = in_t + out_t
    if active == 0:
        fallback_total = _nonneg_int(tok["total_tokens"] if "total_tokens" in tok else rec.get("total_tokens"))
        if fallback_total > 0:
            active = fallback_total
    return {
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cache_read_tokens": cache_t,
        "total_tokens": active,
        "active_tokens": active,
        "compactions": comp,
    }


def _extract_duration_s(meta: dict[str, Any], rec: dict[str, Any] | None) -> float | None:
    if isinstance(rec, dict):
        for key in ("duration_seconds", "elapsed_seconds"):
            val = rec.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                return round(float(val), 2)
        created_ts = float(meta.get("created_ts") or 0.0) or _parse_iso_ts(meta.get("created_at"))
        end_ts = (
            _parse_iso_ts(rec.get("completed_ts"))
            or _parse_iso_ts(rec.get("stopped_ts"))
            or _parse_iso_ts(rec.get("completed_at"))
            or _parse_iso_ts(rec.get("stopped_at"))
        )
        if created_ts > 0 and end_ts > created_ts:
            return round(end_ts - created_ts, 2)
    return None


def _can_merge_task(meta: dict[str, Any], done: dict[str, Any] | None) -> bool:
    if done is None or str(done.get("status") or "").strip().lower() != "ok":
        return False
    if not str(meta.get("worktree_branch") or "").strip():
        return False
    if not str(meta.get("git_repo_root") or "").strip():
        return False
    if meta.get("merged_commit") or meta.get("merged_at"):
        return False
    return True


def _serialize_task_row(
    task_id: str,
    meta: dict[str, Any],
    done: dict[str, Any] | None,
    stopped: dict[str, Any] | None,
) -> dict[str, Any]:
    status, error_class = _normalize_task_status(meta, done, stopped)
    rec = done if done is not None else stopped
    tok = _extract_tokens(rec)
    created_ts = float(meta.get("created_ts") or 0.0) or _parse_iso_ts(meta.get("created_at"))
    created_at = str(meta.get("created_at") or "") or _ts_to_iso(created_ts)
    bw = meta.get("budget_warnings")
    if (not isinstance(bw, list) or not bw) and isinstance(rec, dict) and isinstance(rec.get("budget_warnings"), list):
        bw = rec.get("budget_warnings")
    raw_deps = meta.get("depends_on")
    deps = [str(d) for d in raw_deps if str(d).strip()] if isinstance(raw_deps, list) else []
    return {
        "task_id": task_id,
        "title": str(meta.get("title") or task_id),
        "status": status,
        "mode": str(meta.get("mode") or ""),
        "access": str(meta.get("access") or ""),
        "model": str(meta.get("model") or ""),
        "target": str(meta.get("execution_target") or "local"),
        "project_key": str(meta.get("project_key") or ""),
        "duration_s": _extract_duration_s(meta, rec),
        "total_tokens": tok["total_tokens"],
        "active_tokens": tok["active_tokens"],
        "cache_read_tokens": tok["cache_read_tokens"],
        "compactions": tok["compactions"],
        "worktree_branch": str(meta.get("worktree_branch") or "") or None,
        "worktree_path": str(meta.get("worktree_path") or "") or None,
        "merged_commit": str(meta.get("merged_commit") or (done or {}).get("merged_commit") or "") or None,
        "error_class": error_class or None,
        "budget_warnings": list(bw) if isinstance(bw, list) else [],
        "budgets": dict(meta["budgets"]) if isinstance(meta.get("budgets"), dict) else None,
        "conversation_id": str(meta.get("conversation_id") or "") or None,
        "chain_id": str(meta.get("chain_id") or "") or None,
        "depends_on": deps,
        "created_ts": created_ts,
        "created_at": created_at,
        "can_merge": _can_merge_task(meta, done),
        "can_cancel": done is None and stopped is None,
    }


def _compute_template_layers(steps: list[dict[str, Any]]) -> list[list[str]]:
    """Compute left-to-right topological layers for a template's steps."""
    ordered_ids: list[str] = []
    foreach_owner: dict[str, list[str]] = {}
    raw_deps_map: dict[str, list[str]] = {}

    for idx, step in enumerate(steps):
        sid = str(step.get("id") or f"step_{idx}").strip()
        if sid not in ordered_ids:
            ordered_ids.append(sid)
        fp = step.get("foreach_param")
        if isinstance(fp, str) and fp.strip():
            foreach_owner.setdefault(fp.strip(), []).append(sid)
        rdeps = step.get("depends_on")
        if isinstance(rdeps, list):
            raw_deps_map[sid] = [str(d).strip() for d in rdeps if str(d).strip()]
        elif isinstance(rdeps, str) and rdeps.strip():
            raw_deps_map[sid] = [d.strip() for d in rdeps.split(",") if d.strip()]
        else:
            raw_deps_map[sid] = []

    known = set(ordered_ids)
    deps_map: dict[str, set[str]] = {}
    children: dict[str, list[str]] = {sid: [] for sid in ordered_ids}
    for sid in ordered_ids:
        resolved_deps: set[str] = set()
        for tok in raw_deps_map[sid]:
            if tok.startswith("@foreach:"):
                fp_name = tok[len("@foreach:") :].strip()
                for owner in foreach_owner.get(fp_name, []):
                    if owner != sid:
                        resolved_deps.add(owner)
            elif tok in known and tok != sid:
                resolved_deps.add(tok)
        deps_map[sid] = resolved_deps
        for d in resolved_deps:
            children[d].append(sid)

    in_deg = {sid: len(deps_map[sid]) for sid in ordered_ids}
    order_idx = {sid: i for i, sid in enumerate(ordered_ids)}
    layers: list[list[str]] = []
    current = [sid for sid in ordered_ids if in_deg[sid] == 0]
    seen: set[str] = set()
    while current:
        layers.append(list(current))
        seen.update(current)
        nxt: set[str] = set()
        for u in current:
            for v in children[u]:
                in_deg[v] -= 1
                if in_deg[v] == 0:
                    nxt.add(v)
        current = sorted(nxt, key=lambda s: order_idx[s])
    leftover = [sid for sid in ordered_ids if sid not in seen]
    if leftover:
        layers.append(leftover)
    return layers


def _serialize_templates(eff_cwd: Path) -> list[dict[str, Any]]:
    try:
        listing = list_templates(cwd=eff_cwd)
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    for item in listing.get("templates") or []:
        tname = str(item.get("name") or "").strip()
        if not tname:
            continue
        try:
            full = show_template(tname, cwd=eff_cwd)
        except Exception:  # noqa: BLE001
            continue
        params_out: list[dict[str, Any]] = []
        raw_params = full.get("params") if isinstance(full.get("params"), dict) else {}
        example_vars: list[str] = []
        for pname, pspec in raw_params.items():
            if not isinstance(pspec, dict):
                continue
            req = bool(pspec.get("required"))
            default_val = pspec.get("default")
            params_out.append(
                {
                    "name": pname,
                    "description": str(pspec.get("description") or ""),
                    "required": req,
                    "default": default_val,
                }
            )
            if req:
                example_vars.append(f"--var {shlex.quote(f'{pname}=<{pname}>')}")
            elif pname == "tracks":
                val = str(default_val or "part_a,part_b")
                example_vars.append(f"--var {shlex.quote(f'{pname}={val}')}")

        raw_steps = full.get("steps") if isinstance(full.get("steps"), list) else []
        layers = _compute_template_layers(raw_steps)
        steps_out: list[dict[str, Any]] = []
        for idx, step in enumerate(raw_steps):
            if not isinstance(step, dict):
                continue
            sid = str(step.get("id") or f"step_{idx}")
            rdeps = step.get("depends_on")
            dep_list = (
                [str(d) for d in rdeps if str(d).strip()]
                if isinstance(rdeps, list)
                else ([d.strip() for d in str(rdeps).split(",") if d.strip()] if rdeps else [])
            )
            steps_out.append(
                {
                    "name": sid,
                    "title": str(step.get("title") or sid),
                    "mode": str(step.get("mode") or "swarm"),
                    "depends_on": dep_list,
                    "foreach_param": str(step.get("foreach_param")) if step.get("foreach_param") else None,
                }
            )

        example_cmd = f"python3 scripts/swarmer.py chain run --template {shlex.quote(tname)}"
        if example_vars:
            example_cmd += " " + " ".join(example_vars)

        out.append(
            {
                "name": tname,
                "source": str(full.get("source") or item.get("source") or "builtin"),
                "description": str(full.get("description") or ""),
                "params": params_out,
                "layers": layers,
                "steps": steps_out,
                "budgets": dict(full["budgets"]) if isinstance(full.get("budgets"), dict) else None,
                "example_cmd": example_cmd,
            }
        )
    return out


def _normalize_chain_status_str(raw: str) -> str:
    s = str(raw or "unknown").strip()
    if s == "done:ok":
        return "done_ok"
    if s == "done:partial":
        return "done_partial"
    if s == "done:blocked":
        return "done_blocked"
    if s.startswith("done:"):
        return "done_failed"
    if s == "stopped:cancelled":
        return "cancelled"
    if s == "stopped:budget_limit":
        return "paused"
    if s.startswith("stopped:"):
        return "stopped"
    if s.startswith("queued"):
        return "queued"
    return s


def _serialize_chains(
    *,
    pkey: str | None,
    all_projects: bool,
    cutoff_ts: float,
) -> list[dict[str, Any]]:
    records = list_chain_records(limit=MAX_CHAINS * 2, pkey=pkey, all_projects=all_projects)
    out: list[dict[str, Any]] = []
    for rec in records:
        if len(out) >= MAX_CHAINS:
            break
        cid = str(rec.get("chain_id") or "").strip()
        if not _is_safe_id(cid):
            continue
        created_ts = float(rec.get("created_ts") or 0.0) or _parse_iso_ts(rec.get("created_at"))
        if cutoff_ts > 0 and created_ts < cutoff_ts:
            continue
        status_obj = build_chain_status(cid, live_snap_fn=None, include_budget_usage=False)
        if status_obj is None:
            continue
        usage = compute_chain_usage(cid, include_live_transcripts=False)
        per_step_usage = usage.get("per_step") if isinstance(usage.get("per_step"), dict) else {}

        layers = [
            [str(s) for s in layer]
            for layer in (status_obj.get("layers") or [])
            if isinstance(layer, list)
        ]
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, str]] = []
        seen_edges: set[tuple[str, str]] = set()
        step_ids_in_chain: set[str] = set()
        for step in status_obj.get("steps") or []:
            sid = str(step.get("id") or step.get("task_id") or "")
            if sid:
                step_ids_in_chain.add(sid)

        for step in status_obj.get("steps") or []:
            sid = str(step.get("id") or step.get("task_id") or "")
            tid = str(step.get("task_id") or "")
            tdir = _safe_task_dir(tid) if tid else None
            meta = read_json(tdir / "meta.json") if tdir else None
            done = read_json(tdir / "DONE.json") if tdir else None
            stopped = read_json(tdir / "STOPPED.json") if tdir else None
            meta_d = meta if isinstance(meta, dict) else {}
            done_d = done if isinstance(done, dict) else None
            stopped_d = stopped if isinstance(stopped, dict) else None
            step_rec = done_d if done_d is not None else stopped_d

            if meta_d or done_d is not None or stopped_d is not None:
                n_status, n_err = _normalize_task_status(meta_d, done_d, stopped_d)
            else:
                n_status = _normalize_chain_status_str(str(step.get("state") or "unknown"))
                n_err = str(step.get("error_class") or "")

            su = per_step_usage.get(sid) if isinstance(per_step_usage.get(sid), dict) else {}
            tok = _extract_tokens(step_rec)
            active_tok = _nonneg_int(su.get("total_tokens")) or tok["active_tokens"]
            comps = _nonneg_int(su.get("compactions")) or tok["compactions"]
            deps = [str(d) for d in (step.get("depends_on") or []) if str(d).strip()]

            nodes.append(
                {
                    "id": sid,
                    "name": sid,
                    "task_id": tid,
                    "status": n_status,
                    "layer": int(step.get("layer") or 0),
                    "mode": str(meta_d.get("mode") or ""),
                    "model": str(meta_d.get("model") or ""),
                    "title": str(step.get("title") or meta_d.get("title") or sid),
                    "depends_on": deps,
                    "duration_s": _extract_duration_s(meta_d, step_rec),
                    "total_tokens": active_tok,
                    "active_tokens": active_tok,
                    "compactions": comps,
                    "error_class": n_err or None,
                }
            )
            for dep in deps:
                edge_key = (dep, sid)
                if edge_key not in seen_edges:
                    seen_edges.add(edge_key)
                    kind = "depends_on" if dep in step_ids_in_chain else "external"
                    edges.append({"from": dep, "to": sid, "kind": kind})

        active_total = _nonneg_int(usage.get("total_tokens"))
        out.append(
            {
                "chain_id": cid,
                "name": str(status_obj.get("name") or cid),
                "status": _normalize_chain_status_str(str(status_obj.get("state") or "unknown")),
                "created_ts": created_ts,
                "created_at": str(status_obj.get("created_at") or "") or _ts_to_iso(created_ts),
                "project_key": str(status_obj.get("project_key") or ""),
                "budgets": status_obj.get("budgets"),
                "budget_warnings": list(status_obj.get("budget_warnings") or []),
                "layers": layers,
                "nodes": nodes,
                "edges": edges,
                "usage": {
                    "elapsed_s": usage.get("elapsed_s"),
                    "total_tokens": active_total,
                    "active_tokens": active_total,
                    "cache_read_tokens": _nonneg_int(usage.get("cache_read_tokens")),
                    "compactions": _nonneg_int(usage.get("compactions")),
                },
            }
        )
    return out


def _effective_config(eff_cwd: Path) -> dict[str, Any]:
    try:
        cfg, _ = load_project_config(eff_cwd)
    except Exception:  # noqa: BLE001
        cfg = {}
    models = resolve_model_defaults(cfg)
    archive_policy = resolve_archive_policy(cfg)
    auto_bootstrap = resolve_auto_bootstrap_policy(cfg)
    try:
        budgets = resolve_budget_policy(cfg)
    except ValueError:
        budgets = {
            "max_runtime": int(DEFAULT_USER_CONFIG["default_max_runtime"]),
            "max_tokens": int(DEFAULT_USER_CONFIG["default_max_tokens"]),
            "max_compactions": int(DEFAULT_USER_CONFIG["default_max_compactions"]),
            "action": str(DEFAULT_USER_CONFIG["default_budget_action"]),
        }
    try:
        mode_policy = resolve_mode_policy(cfg)
    except ValueError:
        mode_policy = {
            "default_mode": str(DEFAULT_USER_CONFIG["default_mode"]),
            "enforce_swarm": bool(DEFAULT_USER_CONFIG["enforce_swarm"]),
        }
    return {
        "default_mode": mode_policy["default_mode"],
        "enforce_swarm": mode_policy["enforce_swarm"],
        "models": models,
        "archive_policy": archive_policy,
        "auto_bootstrap": auto_bootstrap,
        "budgets": budgets,
    }


def _json_size_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _enforce_payload_cap(snapshot: dict[str, Any], limit_bytes: int = MAX_PAYLOAD_BYTES) -> dict[str, Any]:
    if _json_size_bytes(snapshot) <= limit_bytes:
        return snapshot

    # Stage 1: trim verbose text fields deterministically.
    snapshot["truncated"] = True
    for t in snapshot.get("tasks") or []:
        t["title"] = _clip_text(t.get("title"), 120)
        t["budget_warnings"] = (t.get("budget_warnings") or [])[:3]
    for ch in snapshot.get("chains") or []:
        for n in ch.get("nodes") or []:
            n["title"] = _clip_text(n.get("title"), 100)
        ch["budget_warnings"] = (ch.get("budget_warnings") or [])[:3]
    for inv in snapshot.get("invariants") or []:
        inv["text"] = _clip_text(inv.get("text"), 240)
    for mem in snapshot.get("memory_entries") or []:
        mem["text"] = _clip_text(mem.get("text"), 240)
    for tpl in snapshot.get("templates") or []:
        tpl["description"] = _clip_text(tpl.get("description"), 180)
        for p in tpl.get("params") or []:
            p["description"] = _clip_text(p.get("description"), 100)
    hyg = snapshot.get("worktree_hygiene")
    if isinstance(hyg, dict) and isinstance(hyg.get("items"), list):
        hyg["items"] = hyg["items"][:20]
    if _json_size_bytes(snapshot) <= limit_bytes:
        return snapshot

    # Stage 2: shrink list counts.
    snapshot["tasks"] = (snapshot.get("tasks") or [])[:30]
    snapshot["chains"] = (snapshot.get("chains") or [])[:10]
    snapshot["memory_entries"] = (snapshot.get("memory_entries") or [])[:10]
    snapshot["invariants"] = (snapshot.get("invariants") or [])[:50]
    if isinstance(hyg, dict):
        hyg["items"] = (hyg.get("items") or [])[:5]
    if _json_size_bytes(snapshot) <= limit_bytes:
        return snapshot

    # Stage 3: tighten further and slim templates/items.
    snapshot["tasks"] = (snapshot.get("tasks") or [])[:15]
    snapshot["chains"] = (snapshot.get("chains") or [])[:5]
    snapshot["invariants"] = (snapshot.get("invariants") or [])[:25]
    snapshot["memory_entries"] = (snapshot.get("memory_entries") or [])[:5]
    if isinstance(hyg, dict):
        hyg["items"] = []
    for tpl in snapshot.get("templates") or []:
        tpl["steps"] = []
        tpl["params"] = []
    if _json_size_bytes(snapshot) <= limit_bytes:
        return snapshot

    # Stage 4: aggressive compaction.
    snapshot["tasks"] = (snapshot.get("tasks") or [])[:5]
    snapshot["chains"] = (snapshot.get("chains") or [])[:2]
    snapshot["templates"] = []
    snapshot["invariants"] = (snapshot.get("invariants") or [])[:10]
    snapshot["memory_entries"] = []
    snapshot["cooldowns"] = (snapshot.get("cooldowns") or [])[:10]
    if _json_size_bytes(snapshot) <= limit_bytes:
        return snapshot

    # Stage 5: emergency guaranteed-small snapshot.
    snapshot["tasks"] = []
    snapshot["chains"] = []
    snapshot["invariants"] = []
    snapshot["projects"] = (snapshot.get("projects") or [])[:20]
    snapshot["cooldowns"] = []
    return snapshot


def _build_snapshot(
    *,
    cwd: str | None = None,
    project_id: str | None = None,
    project_key_arg: str | None = None,
    all_projects: bool = True,
    days: float = 0,
    live: bool = False,
) -> dict[str, Any]:
    eff_cwd = Path(cwd).expanduser().resolve() if (cwd and str(cwd).strip()) else Path(os.getcwd()).resolve()
    eff_days = max(0.0, float(days)) if isinstance(days, (int, float)) and not isinstance(days, bool) else 0.0

    selected_pkey: str | None = None
    if not all_projects:
        selected_pkey = _resolve_target_project_key(
            project_key_arg=project_key_arg,
            project_id=project_id,
            cwd=str(eff_cwd),
        )

    # Scan tasks once for projects[] and tasks[].
    proj_map: dict[str, dict[str, Any]] = {}
    task_rows_raw: list[tuple[float, str, dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []
    cutoff_ts = (time.time() - eff_days * 86400.0) if eff_days > 0 else 0.0

    troot = _tasks_root()
    if troot.is_dir():
        try:
            entries = sorted(troot.iterdir(), key=lambda p: p.name, reverse=True)
        except OSError:
            entries = []
        for tdir in entries:
            if not tdir.is_dir() or not _is_safe_id(tdir.name):
                continue
            meta = read_json(tdir / "meta.json")
            if not isinstance(meta, dict):
                continue
            tid = str(meta.get("task_id") or tdir.name).strip()
            if not _is_safe_id(tid):
                tid = tdir.name
            done = read_json(tdir / "DONE.json")
            stopped = read_json(tdir / "STOPPED.json")
            done_d = done if isinstance(done, dict) else None
            stopped_d = stopped if isinstance(stopped, dict) else None
            created_ts = float(meta.get("created_ts") or 0.0) or _parse_iso_ts(meta.get("created_at"))
            pk = str(meta.get("project_key") or "").strip()
            tcwd = str(meta.get("cwd") or "").strip()
            if pk and _is_safe_id(pk):
                pinfo = proj_map.setdefault(
                    pk,
                    {
                        "project_key": pk,
                        "label": Path(tcwd).name or tcwd if tcwd else pk,
                        "cwd": tcwd or None,
                        "task_count": 0,
                        "active_count": 0,
                        "last_ts": 0.0,
                    },
                )
                pinfo["task_count"] += 1
                if done_d is None and stopped_d is None:
                    pinfo["active_count"] += 1
                if created_ts >= pinfo["last_ts"]:
                    pinfo["last_ts"] = created_ts
                    if tcwd:
                        pinfo["cwd"] = tcwd
                        pinfo["label"] = Path(tcwd).name or tcwd

            matches_scope = all_projects or (
                pk == selected_pkey
                or (project_id and str(meta.get("project_id") or "").strip() == str(project_id).strip())
            )
            if not matches_scope:
                continue
            if cutoff_ts > 0 and created_ts < cutoff_ts:
                continue
            task_rows_raw.append((created_ts, tid, meta, done_d, stopped_d))

    # Also include projects discovered via chains or state_root()/projects/.
    croot = _chains_root()
    if croot.is_dir():
        try:
            for cpath in croot.glob("*.json"):
                cdata = read_json(cpath)
                if not isinstance(cdata, dict):
                    continue
                pk = str(cdata.get("project_key") or "").strip()
                ccwd = str(cdata.get("cwd") or "").strip()
                cts = float(cdata.get("created_ts") or 0.0) or _parse_iso_ts(cdata.get("created_at"))
                if pk and _is_safe_id(pk):
                    pinfo = proj_map.setdefault(
                        pk,
                        {
                            "project_key": pk,
                            "label": Path(ccwd).name or ccwd if ccwd else pk,
                            "cwd": ccwd or None,
                            "task_count": 0,
                            "active_count": 0,
                            "last_ts": 0.0,
                        },
                    )
                    if cts >= pinfo["last_ts"]:
                        pinfo["last_ts"] = cts
                        if ccwd and not pinfo["cwd"]:
                            pinfo["cwd"] = ccwd
                            pinfo["label"] = Path(ccwd).name or ccwd
        except OSError:
            pass

    proot = _projects_root()
    if proot.is_dir():
        try:
            for entry in proot.iterdir():
                if entry.is_dir() and not entry.is_symlink() and _is_safe_id(entry.name):
                    proj_map.setdefault(
                        entry.name,
                        {
                            "project_key": entry.name,
                            "label": entry.name,
                            "cwd": None,
                            "task_count": 0,
                            "active_count": 0,
                            "last_ts": 0.0,
                        },
                    )
        except OSError:
            pass

    label_counts: dict[str, int] = {}
    for pinfo in proj_map.values():
        if pinfo.get("cwd"):
            lbl = str(pinfo.get("label") or "")
            label_counts[lbl] = label_counts.get(lbl, 0) + 1
    disambiguated_counts: dict[str, int] = {}
    for pinfo in proj_map.values():
        pcwd = str(pinfo.get("cwd") or "")
        lbl = str(pinfo.get("label") or "")
        if pcwd and label_counts.get(lbl, 0) > 1:
            parent_name = Path(pcwd).parent.name
            if parent_name:
                pinfo["label"] = f"{parent_name}/{lbl}"
        new_lbl = str(pinfo.get("label") or "")
        disambiguated_counts[new_lbl] = disambiguated_counts.get(new_lbl, 0) + 1
    for pinfo in proj_map.values():
        if pinfo.get("cwd") and disambiguated_counts.get(str(pinfo.get("label") or ""), 0) > 1:
            pinfo["label"] = f"{pinfo['label']} ({pinfo['project_key'][:10]})"

    projects = sorted(
        proj_map.values(),
        key=lambda p: (float(p.get("last_ts") or 0.0), int(p.get("task_count") or 0), p["project_key"]),
        reverse=True,
    )

    task_rows_raw.sort(key=lambda row: (row[0], row[1]), reverse=True)
    tasks: list[dict[str, Any]] = []
    live_checked = 0
    rpc_ready = bool(live and _has_rpc_env())
    for _cts, tid, meta, done_d, stopped_d in task_rows_raw[:MAX_TASKS]:
        row = _serialize_task_row(tid, meta, done_d, stopped_d)
        if (
            rpc_ready
            and live_checked < MAX_LIVE_ENRICH
            and row["status"] == "running"
            and row["target"] == "local"
            and row["conversation_id"]
        ):
            live_checked += 1
            try:
                lsnap = live_conversation_snapshot(row["conversation_id"])
                row["live"] = {
                    "coord_state": lsnap.get("coord_state"),
                    "running_workers_count": lsnap.get("running_workers_count", 0),
                    "any_running": bool(lsnap.get("any_running")),
                    "error": lsnap.get("error"),
                }
            except Exception as exc:  # noqa: BLE001
                row["live"] = {"error": _clip_text(exc, 200)}
        tasks.append(row)

    stats = compute_stats(
        cwd=eff_cwd,
        project_id=None if all_projects else selected_pkey,
        days=eff_days,
        all_projects=all_projects,
    )
    active_tok_sum = _nonneg_int(stats.get("total_input_tokens")) + _nonneg_int(
        stats.get("total_output_tokens")
    )
    stats["active_tokens"] = active_tok_sum
    stats["total_tokens"] = active_tok_sum
    stats["cache_read_tokens"] = _nonneg_int(stats.get("total_cache_read_tokens"))
    stats["compactions"] = _nonneg_int(stats.get("total_compactions"))
    stats["active"] = _nonneg_int(stats.get("running"))

    chains = _serialize_chains(
        pkey=None if all_projects else selected_pkey,
        all_projects=all_projects,
        cutoff_ts=cutoff_ts,
    )
    templates = _serialize_templates(eff_cwd)

    inv_keys = [p["project_key"] for p in projects] if all_projects else ([selected_pkey] if selected_pkey else [])
    invariants: list[dict[str, Any]] = []
    mem_candidates: list[tuple[float, str, str]] = []
    for pk in inv_keys:
        if not pk:
            continue
        for idx, text in enumerate(_read_invariants_readonly(pk), start=1):
            if len(invariants) < MAX_INVARIANTS:
                invariants.append({"project_key": pk, "index": idx, "text": text})
        for sort_key, text in _read_memory_readonly(pk, limit=MAX_MEMORY_ENTRIES):
            mem_candidates.append((sort_key, pk, text))

    mem_candidates.sort(key=lambda r: r[0], reverse=True)
    memory_entries = [
        {"project_key": pk, "text": text} for _sk, pk, text in mem_candidates[:MAX_MEMORY_ENTRIES]
    ]

    try:
        cooldowns = list_active_cooldowns()
    except Exception:  # noqa: BLE001
        cooldowns = []

    try:
        hyg = collect_worktree_hygiene(
            project_id=None if all_projects else selected_pkey,
            cwd=eff_cwd,
            all_projects=all_projects,
        )
        worktree_hygiene = {
            "count": int(hyg.get("uncleaned_count") or 0),
            "total_bytes": int(hyg.get("uncleaned_bytes") or 0),
            "total_mb": float(hyg.get("uncleaned_mb") or 0.0),
            "warning": hyg.get("warning"),
            "items": list(hyg.get("worktrees") or [])[:50],
        }
    except Exception as exc:  # noqa: BLE001
        worktree_hygiene = {
            "count": 0,
            "total_bytes": 0,
            "total_mb": 0.0,
            "warning": _clip_text(f"worktree hygiene check unavailable: {exc}", 200),
            "items": [],
        }

    stats["worktrees_uncleaned"] = worktree_hygiene["count"]
    stats["worktrees_mb"] = worktree_hygiene["total_mb"]

    snapshot: dict[str, Any] = {
        "version": SERVER_VERSION,
        "generated_at": now_iso(),
        "scope": {
            "all_projects": bool(all_projects),
            "project_key": None if all_projects else selected_pkey,
            "cwd": str(eff_cwd),
            "days": eff_days,
            "live": bool(live),
        },
        "projects": projects,
        "stats": stats,
        "tasks": tasks,
        "chains": chains,
        "templates": templates,
        "invariants": invariants,
        "memory_entries": memory_entries,
        "cooldowns": cooldowns,
        "worktree_hygiene": worktree_hygiene,
        "effective_config": _effective_config(eff_cwd),
    }
    return _enforce_payload_cap(snapshot)


def _format_dashboard_summary(snapshot: dict[str, Any]) -> str:
    scope = snapshot.get("scope") or {}
    stats = snapshot.get("stats") or {}
    hyg = snapshot.get("worktree_hygiene") or {}
    scope_label = "all projects" if scope.get("all_projects") else str(scope.get("project_key") or "project")
    if float(scope.get("days") or 0) > 0:
        scope_label += f", last {scope['days']:g}d"
    lines = [
        f"**Swarmer Mission Control v{SERVER_VERSION}** (`{scope_label}`)",
        (
            f"- Tasks: {stats.get('total', 0)} total | "
            f"{stats.get('running', 0)} running | "
            f"{stats.get('queued', 0)} queued | "
            f"{stats.get('done_ok', 0)} ok | "
            f"success {stats.get('success_rate_pct', 0.0)}%"
        ),
        (
            f"- Active tokens: {stats.get('active_tokens', 0):,} "
            f"(cache read: {stats.get('cache_read_tokens', 0):,}) | "
            f"compactions: {stats.get('compactions', 0)}"
        ),
        (
            f"- Chains: {len(snapshot.get('chains') or [])} | "
            f"Templates: {len(snapshot.get('templates') or [])} | "
            f"Invariants: {len(snapshot.get('invariants') or [])}"
        ),
        (
            f"- Cooldowns: {len(snapshot.get('cooldowns') or [])} | "
            f"Uncleaned worktrees: {hyg.get('count', 0)} ({float(hyg.get('total_mb') or 0.0):.2f} MB)"
        ),
    ]
    if hyg.get("warning"):
        lines.append(f"- Warning: {_clip_text(hyg['warning'], 160)}")
    return "\n".join(lines[:12])


def _read_report_safe(tdir: Path) -> str:
    rpath = (tdir / "report.md").resolve()
    if rpath.parent != tdir.resolve() or rpath.is_symlink() or not rpath.is_file():
        return ""
    try:
        # Read bounded bytes (+ headroom for multi-byte UTF-8) before char truncation.
        with rpath.open("rb") as fh:
            raw = fh.read((MAX_REPORT_CHARS * 4) + 128)
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) > MAX_REPORT_CHARS:
        marker = "\n\n...(truncated)"
        return text[: MAX_REPORT_CHARS - len(marker)] + marker
    return text


def _tool_result(
    text: str,
    structured: dict[str, Any],
    *,
    is_error: bool = False,
) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
        "isError": bool(is_error),
    }


def _parse_scope_args(args: dict[str, Any], *, default_all: bool) -> dict[str, Any]:
    cwd = args.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise _McpProtocolError(-32602, "Argument 'cwd' must be a string.")
    project_id = args.get("project_id")
    if project_id is not None and not isinstance(project_id, str):
        raise _McpProtocolError(-32602, "Argument 'project_id' must be a string.")
    project_key_arg = args.get("project_key")
    if project_key_arg is not None and not isinstance(project_key_arg, str):
        raise _McpProtocolError(-32602, "Argument 'project_key' must be a string.")
    all_projects_raw = args.get("all_projects")
    if all_projects_raw is None:
        if (project_id and project_id.strip()) or (project_key_arg and project_key_arg.strip()):
            all_projects = False
        elif cwd and cwd.strip() and "all_projects" not in args:
            all_projects = False
        else:
            all_projects = default_all
    elif isinstance(all_projects_raw, bool):
        all_projects = all_projects_raw
    else:
        raise _McpProtocolError(-32602, "Argument 'all_projects' must be a boolean.")
    days_raw = args.get("days", 0)
    if days_raw is None:
        days = 0.0
    elif isinstance(days_raw, bool) or not isinstance(days_raw, (int, float)):
        raise _McpProtocolError(-32602, "Argument 'days' must be a number.")
    elif not math.isfinite(days_raw) or days_raw < 0:
        raise _McpProtocolError(-32602, "Argument 'days' must be a finite number >= 0.")
    else:
        days = float(days_raw)
    live_raw = args.get("live", False)
    if not isinstance(live_raw, bool):
        raise _McpProtocolError(-32602, "Argument 'live' must be a boolean.")
    return {
        "cwd": cwd,
        "project_id": project_id,
        "project_key_arg": project_key_arg,
        "all_projects": all_projects,
        "days": days,
        "live": live_raw,
    }


def _require_task_id_arg(args: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    if "task_id" not in args:
        raise _McpProtocolError(-32602, "Missing required argument 'task_id'.")
    raw = args["task_id"]
    if not isinstance(raw, str):
        raise _McpProtocolError(-32602, "Argument 'task_id' must be a string.")
    if not _is_safe_id(raw):
        msg = "Invalid task_id: rejected unsafe or empty identifier."
        return None, _tool_result(msg, {"ok": False, "error": msg, "task_id": ""}, is_error=True)
    return raw, None


def _handle_open_dashboard(args: dict[str, Any]) -> dict[str, Any]:
    parsed = _parse_scope_args(args, default_all=True)
    try:
        snapshot = _build_snapshot(**parsed)
    except ValueError as exc:
        msg = _clip_text(exc, 300)
        return _tool_result(msg, {"ok": False, "error": msg}, is_error=True)
    return _tool_result(_format_dashboard_summary(snapshot), snapshot, is_error=False)


def _handle_app_refresh(args: dict[str, Any]) -> dict[str, Any]:
    parsed = _parse_scope_args(args, default_all=True)
    try:
        snapshot = _build_snapshot(**parsed)
    except ValueError as exc:
        msg = _clip_text(exc, 300)
        return _tool_result(msg, {"ok": False, "error": msg}, is_error=True)
    return _tool_result(_format_dashboard_summary(snapshot), snapshot, is_error=False)


def _handle_app_inspect_task(args: dict[str, Any]) -> dict[str, Any]:
    task_id, err_res = _require_task_id_arg(args)
    if err_res is not None or task_id is None:
        assert err_res is not None
        return err_res

    tdir = _safe_task_dir(task_id)
    if tdir is None:
        msg = f"Unknown task_id: {task_id}"
        return _tool_result(msg, {"ok": False, "task_id": task_id, "error": msg}, is_error=True)

    meta = read_json(tdir / "meta.json")
    if not isinstance(meta, dict):
        msg = f"Task metadata missing or invalid for {task_id}"
        return _tool_result(msg, {"ok": False, "task_id": task_id, "error": msg}, is_error=True)

    done = read_json(tdir / "DONE.json")
    stopped = read_json(tdir / "STOPPED.json")
    done_d = done if isinstance(done, dict) else None
    stopped_d = stopped if isinstance(stopped, dict) else None
    rec = done_d if done_d is not None else stopped_d
    status, _ec = _normalize_task_status(meta, done_d, stopped_d)
    report_md = _read_report_safe(tdir)
    if not report_md and isinstance(done_d, dict) and done_d.get("summary"):
        report_md = str(done_d.get("summary") or "")[:MAX_REPORT_CHARS]

    attestation = done_d.get("attestation") if (done_d and isinstance(done_d.get("attestation"), dict)) else None
    raw_files = (done_d or {}).get("files_changed")
    if not isinstance(raw_files, list) and isinstance(attestation, dict):
        raw_files = attestation.get("actual_files_changed")
    files_changed = [str(f) for f in raw_files] if isinstance(raw_files, list) else []

    bw = meta.get("budget_warnings")
    if (not isinstance(bw, list) or not bw) and isinstance(rec, dict) and isinstance(rec.get("budget_warnings"), list):
        bw = rec.get("budget_warnings")

    live_info: dict[str, Any] | None = None
    cid = str(meta.get("conversation_id") or "").strip()
    exec_target = str(meta.get("execution_target") or "local")
    if done_d is None and stopped_d is None and exec_target == "local" and cid and _has_rpc_env():
        try:
            live_info = live_conversation_snapshot(cid)
        except Exception as exc:  # noqa: BLE001
            live_info = {"error": _clip_text(exc, 200)}

    payload: dict[str, Any] = {
        "ok": True,
        "task_id": task_id,
        "meta": meta,
        "done": done_d,
        "stopped": stopped_d,
        "status": status,
        "report_md": report_md,
        "files_changed": files_changed,
        "attestation": attestation,
        "budgets": dict(meta["budgets"]) if isinstance(meta.get("budgets"), dict) else None,
        "budget_warnings": list(bw) if isinstance(bw, list) else [],
        "tokens": _extract_tokens(rec),
        "worktree_branch": str(meta.get("worktree_branch") or "") or None,
        "worktree_path": str(meta.get("worktree_path") or "") or None,
        "merged_commit": str(meta.get("merged_commit") or (done_d or {}).get("merged_commit") or "") or None,
        "can_merge": _can_merge_task(meta, done_d),
        "can_cancel": done_d is None and stopped_d is None,
        "live": live_info,
    }
    return _tool_result(f"Inspected task `{task_id}` ({status}).", payload, is_error=False)


def _handle_app_run_doctor(args: dict[str, Any]) -> dict[str, Any]:
    cwd = args.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise _McpProtocolError(-32602, "Argument 'cwd' must be a string.")
    all_targets = args.get("all_targets", False)
    if not isinstance(all_targets, bool):
        raise _McpProtocolError(-32602, "Argument 'all_targets' must be a boolean.")
    eff_cwd = Path(cwd).expanduser().resolve() if (cwd and cwd.strip()) else plugin_root()
    try:
        res = run_doctor(plugin_root(), cwd=eff_cwd, all_targets=all_targets)
    except Exception as exc:  # noqa: BLE001
        msg = _clip_text(f"Doctor failed: {exc}", 300)
        return _tool_result(msg, {"healthy": False, "checks": [], "warnings": [], "errors": [msg]}, is_error=True)
    summary = (
        f"Doctor: {'healthy' if res.get('healthy') else 'unhealthy'} "
        f"({len(res.get('checks') or [])} checks, "
        f"{len(res.get('warnings') or [])} warnings, "
        f"{len(res.get('errors') or [])} errors)."
    )
    return _tool_result(summary, res, is_error=False)


def _handle_app_merge_dry_run(args: dict[str, Any]) -> dict[str, Any]:
    task_id, err_res = _require_task_id_arg(args)
    if err_res is not None or task_id is None:
        assert err_res is not None
        return err_res

    tdir = _safe_task_dir(task_id)
    if tdir is None:
        msg = f"Unknown task_id: {task_id}"
        return _tool_result(msg, {"task_id": task_id, "ok": False, "error": msg}, is_error=True)
    meta = read_json(tdir / "meta.json")
    if not isinstance(meta, dict):
        msg = f"Task metadata missing for {task_id}"
        return _tool_result(msg, {"task_id": task_id, "ok": False, "error": msg}, is_error=True)

    repo_str = str(meta.get("git_repo_root") or meta.get("cwd") or "").strip()
    workspace_root = Path(meta.get("cwd") or repo_str or os.getcwd()).resolve()
    try:
        cfg, _ = load_project_config(workspace_root)
    except Exception:  # noqa: BLE001
        cfg = {}

    res = merge_worktree(meta, cfg, dry_run=True, force=False)
    out: dict[str, Any] = {
        "task_id": task_id,
        "ok": bool(res.get("ok")),
        "would_merge": bool(res.get("would_merge")),
        "already_merged": bool(res.get("already_merged")),
        "commits_ahead": int(res.get("commits_ahead") or 0),
        "fast_forward_possible": bool(res.get("fast_forward_possible")),
        "conflict_detected": res.get("conflict_detected"),
        "diff_stat": str(res.get("diff_stat") or ""),
        "branch": str(res.get("branch") or meta.get("worktree_branch") or ""),
        "target_repo": str(res.get("repo_root") or meta.get("git_repo_root") or ""),
    }
    if res.get("error"):
        out["error"] = str(res["error"])
    if res.get("conflict_output"):
        out["conflict_output"] = _clip_text(res["conflict_output"], 2000)

    if out["ok"]:
        msg = (
            f"Merge dry-run for `{task_id}`: already_merged={out['already_merged']}, "
            f"would_merge={out['would_merge']}, commits_ahead={out['commits_ahead']}."
        )
        return _tool_result(msg, out, is_error=False)
    msg = f"Merge dry-run blocked for `{task_id}`: {out.get('error') or 'unavailable'}"
    return _tool_result(msg, out, is_error=True)


def _handle_app_cancel_task(args: dict[str, Any]) -> dict[str, Any]:
    task_id, err_res = _require_task_id_arg(args)
    if err_res is not None or task_id is None:
        assert err_res is not None
        return err_res

    reason_raw = args.get("reason", "")
    if reason_raw is None:
        reason_raw = ""
    if not isinstance(reason_raw, str):
        raise _McpProtocolError(-32602, "Argument 'reason' must be a string.")
    clean_reason = _sanitize_single_line(reason_raw, MAX_REASON_CHARS)

    script = plugin_root() / "scripts" / "swarmer.py"
    cmd = [sys.executable, str(script), "cancel", task_id]
    if clean_reason:
        # Use `--reason=<value>` so a reason starting with `-` can never parse as a CLI flag.
        cmd.append(f"--reason={clean_reason}")

    try:
        proc = subprocess.run(
            cmd,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        out = {
            "task_id": task_id,
            "ok": False,
            "status": "timeout",
            "exit_code": 124,
            "message": f"Cancel command timed out for `{task_id}`.",
        }
        return _tool_result(out["message"], out, is_error=True)
    except OSError as exc:
        out = {
            "task_id": task_id,
            "ok": False,
            "status": "exec_error",
            "exit_code": 1,
            "message": _clip_text(f"Failed to invoke cancel: {exc}", 300),
        }
        return _tool_result(out["message"], out, is_error=True)

    ok = proc.returncode == 0
    raw_stream = proc.stdout if ok else (proc.stderr or proc.stdout)
    detail: dict[str, Any] = {}
    if raw_stream and raw_stream.strip():
        try:
            parsed = json.loads(raw_stream)
            if isinstance(parsed, dict):
                detail = parsed
        except json.JSONDecodeError:
            detail = {"raw": _clip_text(raw_stream.strip(), 500)}

    if ok:
        status = "cancelled"
        message = f"Cancelled task `{task_id}`."
    else:
        status = str(detail.get("error") or "cancel_refused")
        message = str(detail.get("message") or detail.get("error") or detail.get("raw") or f"Cancel failed (exit {proc.returncode})")

    out = {
        "task_id": task_id,
        "ok": ok,
        "status": status,
        "exit_code": int(proc.returncode),
        "message": _clip_text(message, 400),
    }
    if detail:
        out["detail"] = detail
    return _tool_result(out["message"], out, is_error=not ok)


def _handle_app_cleanup_done(args: dict[str, Any]) -> dict[str, Any]:
    dry_run = args.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise _McpProtocolError(-32602, "Argument 'dry_run' must be a boolean.")
    parsed = _parse_scope_args(args, default_all=True)
    eff_cwd = Path(parsed["cwd"]).expanduser().resolve() if parsed["cwd"] else Path(os.getcwd()).resolve()
    try:
        cfg, _ = load_project_config(eff_cwd)
    except Exception:  # noqa: BLE001
        cfg = {}

    selected_pkey: str | None = None
    if not parsed["all_projects"]:
        try:
            selected_pkey = _resolve_target_project_key(
                project_key_arg=parsed["project_key_arg"],
                project_id=parsed["project_id"],
                cwd=str(eff_cwd),
            )
        except ValueError as exc:
            msg = _clip_text(exc, 300)
            return _tool_result(
                msg,
                {
                    "dry_run": dry_run,
                    "ok": False,
                    "candidates": [],
                    "cleaned": [],
                    "skipped": [],
                    "errors": [{"error": msg}],
                    "reclaimed_bytes": 0,
                },
                is_error=True,
            )

    troot = _tasks_root()
    active_wt_paths: set[str] = set()
    finished: list[tuple[Path, dict[str, Any]]] = []
    if troot.is_dir():
        try:
            entries = sorted(troot.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for tdir in entries:
            if not tdir.is_dir() or not _is_safe_id(tdir.name):
                continue
            meta = read_json(tdir / "meta.json")
            if not isinstance(meta, dict):
                continue
            wt_str = str(meta.get("worktree_path") or "").strip()
            if not wt_str:
                continue
            has_done = (tdir / "DONE.json").exists()
            has_stopped = (tdir / "STOPPED.json").exists()
            if not (has_done or has_stopped):
                try:
                    active_wt_paths.add(os.path.realpath(wt_str))
                except OSError:
                    pass
                continue
            if not parsed["all_projects"]:
                mpk = str(meta.get("project_key") or "").strip()
                mpid = str(meta.get("project_id") or "").strip()
                if mpk != selected_pkey and (not parsed["project_id"] or mpid != parsed["project_id"]):
                    continue
            finished.append((tdir, meta))

    candidates: list[dict[str, Any]] = []
    cleaned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    reclaimed_bytes = 0
    cfg_cache: dict[str, dict[str, Any]] = {str(eff_cwd): cfg}

    for tdir, meta in finished:
        tid = str(meta.get("task_id") or tdir.name)
        wt_str = str(meta.get("worktree_path") or "").strip()
        try:
            real_wt = os.path.realpath(wt_str)
        except OSError:
            real_wt = wt_str
        if real_wt in active_wt_paths:
            entry = {"task_id": tid, "action": "skipped_active_shared", "worktree_path": wt_str}
            skipped.append(entry)
            continue

        task_cwd_str = str(meta.get("cwd") or meta.get("git_repo_root") or eff_cwd).strip()
        if task_cwd_str not in cfg_cache:
            try:
                tcfg, _ = load_project_config(Path(task_cwd_str).expanduser().resolve())
            except Exception:  # noqa: BLE001
                tcfg = cfg
            cfg_cache[task_cwd_str] = tcfg
        task_cfg = cfg_cache[task_cwd_str]

        # Ensure task_id exists for cleanup_worktree.
        safe_meta = dict(meta)
        safe_meta["task_id"] = tid
        res = cleanup_worktree(safe_meta, task_cfg, force=False, dry_run=dry_run)
        action = str(res.get("action") or "")
        if action in {"would_remove", "removed"}:
            candidates.append(res)
        if action == "removed":
            cleaned.append(res)
            reclaimed_bytes += _nonneg_int(res.get("freed_bytes"))
            updated_meta = read_json(tdir / "meta.json")
            if isinstance(updated_meta, dict):
                updated_meta["worktree_cleaned_at"] = now_iso()
                atomic_write_json(tdir / "meta.json", updated_meta)
        elif action == "would_remove":
            reclaimed_bytes += _nonneg_int(res.get("estimated_bytes"))
        elif action == "error":
            errors.append(res)
        elif action != "already_clean":
            skipped.append(res)

    ok = len(errors) == 0
    out = {
        "dry_run": dry_run,
        "ok": ok,
        "candidates": candidates,
        "cleaned": cleaned,
        "skipped": skipped,
        "errors": errors,
        "reclaimed_bytes": reclaimed_bytes,
    }
    if dry_run:
        msg = (
            f"Cleanup dry-run: {len(candidates)} removable, {len(skipped)} skipped, "
            f"{len(errors)} errors (~{reclaimed_bytes / (1024 * 1024):.2f} MB)."
        )
    else:
        msg = (
            f"Cleanup done: {len(cleaned)} removed, {len(skipped)} skipped, "
            f"{len(errors)} errors ({reclaimed_bytes / (1024 * 1024):.2f} MB freed)."
        )
    return _tool_result(msg, out, is_error=not ok)


def _handle_app_pin_invariant(args: dict[str, Any]) -> dict[str, Any]:
    if "rule" not in args:
        raise _McpProtocolError(-32602, "Missing required argument 'rule'.")
    raw_rule = args["rule"]
    if not isinstance(raw_rule, str):
        raise _McpProtocolError(-32602, "Argument 'rule' must be a string.")
    clean_rule = _sanitize_single_line(raw_rule, MAX_RULE_CHARS + 1)
    if not clean_rule:
        msg = "Invariant rule cannot be empty."
        return _tool_result(msg, {"ok": False, "added": False, "error": msg}, is_error=True)
    if len(clean_rule) > MAX_RULE_CHARS:
        msg = f"Invariant rule exceeds maximum length ({MAX_RULE_CHARS} chars)."
        return _tool_result(msg, {"ok": False, "added": False, "error": msg}, is_error=True)

    cwd = args.get("cwd")
    project_id = args.get("project_id")
    project_key_arg = args.get("project_key")
    for field, val in (("cwd", cwd), ("project_id", project_id), ("project_key", project_key_arg)):
        if val is not None and not isinstance(val, str):
            raise _McpProtocolError(-32602, f"Argument '{field}' must be a string.")

    try:
        pkey = _resolve_target_project_key(
            project_key_arg=project_key_arg,
            project_id=project_id,
            cwd=cwd,
        )
        added, _path = pin_invariant(pkey, clean_rule)
    except Exception as exc:  # noqa: BLE001
        msg = _clip_text(exc, 300)
        return _tool_result(msg, {"ok": False, "added": False, "error": msg}, is_error=True)

    invariants = _read_invariants_readonly(pkey)
    msg = (
        f"Pinned invariant for `{pkey}`."
        if added
        else f"Invariant already exists for `{pkey}`."
    )
    return _tool_result(
        msg,
        {"ok": True, "added": bool(added), "project_key": pkey, "invariants": invariants},
        is_error=False,
    )


def _handle_app_unpin_invariant(args: dict[str, Any]) -> dict[str, Any]:
    if "target" not in args:
        raise _McpProtocolError(-32602, "Missing required argument 'target'.")
    raw_target = args["target"]
    if isinstance(raw_target, bool) or not isinstance(raw_target, (str, int)):
        raise _McpProtocolError(-32602, "Argument 'target' must be a string or integer.")
    if isinstance(raw_target, int):
        if raw_target <= 0:
            msg = "Invariant index must be a positive 1-based integer."
            return _tool_result(msg, {"ok": False, "removed": [], "error": msg}, is_error=True)
        selector = str(raw_target)
    else:
        selector = _sanitize_single_line(raw_target, MAX_RULE_CHARS)
        if not selector:
            msg = "Invariant selector cannot be empty."
            return _tool_result(msg, {"ok": False, "removed": [], "error": msg}, is_error=True)

    cwd = args.get("cwd")
    project_id = args.get("project_id")
    project_key_arg = args.get("project_key")
    for field, val in (("cwd", cwd), ("project_id", project_id), ("project_key", project_key_arg)):
        if val is not None and not isinstance(val, str):
            raise _McpProtocolError(-32602, f"Argument '{field}' must be a string.")

    try:
        pkey = _resolve_target_project_key(
            project_key_arg=project_key_arg,
            project_id=project_id,
            cwd=cwd,
        )
        removed = unpin_invariant(pkey, selector)
    except Exception as exc:  # noqa: BLE001
        msg = _clip_text(exc, 300)
        return _tool_result(msg, {"ok": False, "removed": [], "error": msg}, is_error=True)

    invariants = _read_invariants_readonly(pkey)
    msg = (
        f"Removed {len(removed)} invariant(s) from `{pkey}`."
        if removed
        else f"No matching invariant found in `{pkey}`."
    )
    return _tool_result(
        msg,
        {"ok": True, "removed": removed, "project_key": pkey, "invariants": invariants},
        is_error=False,
    )


_SCOPE_PROPERTIES: dict[str, Any] = {
    "cwd": {"type": "string", "description": "Optional workspace path to scope the snapshot."},
    "project_id": {"type": "string", "description": "Optional project ID or known project_key."},
    "project_key": {"type": "string", "description": "Optional exact project_key from projects[]."},
    "all_projects": {"type": "boolean", "description": "Include tasks across all projects."},
    "days": {"type": "number", "minimum": 0, "description": "Time window in days (0 = all time)."},
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "open_dashboard",
        "title": "Swarmer",
        "description": "Open the interactive Swarmer Mission Control dashboard showing tasks, chains, templates, invariants, cooldowns, and worktree hygiene.",
        "inputSchema": {
            "type": "object",
            "properties": dict(_SCOPE_PROPERTIES),
            "additionalProperties": False,
        },
        "_meta": _OPEN_DASHBOARD_META,
    },
    {
        "name": "app_refresh",
        "title": "Refresh Dashboard",
        "description": "Fetch a fresh Mission Control snapshot (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_SCOPE_PROPERTIES,
                "live": {"type": "boolean", "description": "Enrich running local tasks via live RPC when available."},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_inspect_task",
        "title": "Inspect Task",
        "description": "Inspect detailed metadata, report, attestation, files changed, budgets, and token usage for one task (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task identifier."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_run_doctor",
        "title": "Run Doctor",
        "description": "Run Swarmer local and optional remote health diagnostics (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "Optional workspace path."},
                "all_targets": {"type": "boolean", "description": "Probe configured remote SSH targets."},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_merge_dry_run",
        "title": "Merge Dry-Run",
        "description": "Check whether a task worktree branch merges cleanly without modifying the repository (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task identifier."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_cancel_task",
        "title": "Cancel Task",
        "description": "Cancel a queued or running Swarmer task safely without deleting transcripts (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task identifier."},
                "reason": {"type": "string", "description": "Optional cancellation reason."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_cleanup_done",
        "title": "Cleanup Completed Worktrees",
        "description": "Dry-run or safely remove clean, merged worktrees for finished tasks only (never forces) (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True, "description": "Preview cleanup without deleting."},
                "cwd": {"type": "string", "description": "Optional workspace path."},
                "project_id": {"type": "string", "description": "Optional project ID or project_key."},
                "project_key": {"type": "string", "description": "Optional exact project_key."},
                "all_projects": {"type": "boolean", "default": True, "description": "Scan all projects."},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_pin_invariant",
        "title": "Pin Invariant",
        "description": "Pin a non-evictable project invariant rule (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rule": {"type": "string", "description": "Single-line invariant rule (<= 500 chars)."},
                "project_id": {"type": "string", "description": "Optional project ID or project_key."},
                "project_key": {"type": "string", "description": "Optional exact project_key."},
                "cwd": {"type": "string", "description": "Optional workspace path."},
            },
            "required": ["rule"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_unpin_invariant",
        "title": "Unpin Invariant",
        "description": "Remove a pinned invariant by 1-based index or text substring (app-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"description": "1-based index (integer/digit string) or text substring."},
                "project_id": {"type": "string", "description": "Optional project ID or project_key."},
                "project_key": {"type": "string", "description": "Optional exact project_key."},
                "cwd": {"type": "string", "description": "Optional workspace path."},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
]

_TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "open_dashboard": _handle_open_dashboard,
    "app_refresh": _handle_app_refresh,
    "app_inspect_task": _handle_app_inspect_task,
    "app_run_doctor": _handle_app_run_doctor,
    "app_merge_dry_run": _handle_app_merge_dry_run,
    "app_cancel_task": _handle_app_cancel_task,
    "app_cleanup_done": _handle_app_cleanup_done,
    "app_pin_invariant": _handle_app_pin_invariant,
    "app_unpin_invariant": _handle_app_unpin_invariant,
}


def _dashboard_html_path() -> Path:
    override = os.environ.get("SWARMER_DASHBOARD_HTML", "").strip()
    if override:
        return Path(override).expanduser()
    return plugin_root() / "assets" / "dashboard.html"


def _read_dashboard_html() -> str:
    path = _dashboard_html_path()
    try:
        st = path.stat()
    except OSError as exc:
        raise _McpProtocolError(-32002, f"Dashboard resource unavailable: {exc}") from exc
    if not path.is_file():
        raise _McpProtocolError(-32002, "Dashboard resource is not a regular file.")
    if st.st_size <= 0:
        raise _McpProtocolError(-32002, "Dashboard resource is empty.")
    if st.st_size > MAX_HTML_BYTES:
        raise _McpProtocolError(-32603, "Dashboard resource exceeds 10 MiB limit.")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _McpProtocolError(-32603, f"Failed to read dashboard resource: {exc}") from exc
    if not text.strip():
        raise _McpProtocolError(-32002, "Dashboard resource is empty.")
    return text


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _is_valid_req_id(val: Any) -> bool:
    return val is None or isinstance(val, str) or (isinstance(val, int) and not isinstance(val, bool))


class SwarmerMcpServer:
    """Pure stdlib JSON-RPC 2.0 MCP server for Swarmer Mission Control."""

    def __init__(self, *, log_stream: TextIO | None = None) -> None:
        self._log_stream = log_stream if log_stream is not None else sys.stderr

    def _log(self, msg: str) -> None:
        try:
            self._log_stream.write(f"[swarmer-mcp] {msg}\n")
            self._log_stream.flush()
        except OSError:
            pass

    def handle_request(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: expected a JSON object.")
        if req.get("jsonrpc") != "2.0":
            err_id = req.get("id") if _is_valid_req_id(req.get("id")) else None
            return _jsonrpc_error(err_id, -32600, "Invalid Request: jsonrpc must be '2.0'.")
        method = req.get("method")
        if not isinstance(method, str) or not method:
            err_id = req.get("id") if _is_valid_req_id(req.get("id")) else None
            return _jsonrpc_error(err_id, -32600, "Invalid Request: method must be a non-empty string.")

        has_id = "id" in req
        req_id = req.get("id")
        if has_id and not _is_valid_req_id(req_id):
            return _jsonrpc_error(None, -32600, "Invalid Request: invalid id type.")

        # Notifications (missing id or notifications/* prefix) MUST NOT emit a response.
        if not has_id or method.startswith("notifications/"):
            return None

        params = req.get("params")
        if params is None:
            params_dict: dict[str, Any] = {}
        elif isinstance(params, dict):
            params_dict = params
        else:
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected an object.")

        try:
            if method == "initialize":
                requested = params_dict.get("protocolVersion")
                negotiated = (
                    requested
                    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
                    else DEFAULT_PROTOCOL_VERSION
                )
                return _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {}, "resources": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                )

            if method == "ping":
                return _jsonrpc_result(req_id, {})

            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": TOOLS})

            if method == "tools/call":
                name = params_dict.get("name")
                if not isinstance(name, str) or not name:
                    raise _McpProtocolError(-32602, "Invalid params: 'name' must be a non-empty string.")
                raw_args = params_dict.get("arguments")
                if raw_args is None:
                    tool_args: dict[str, Any] = {}
                elif isinstance(raw_args, dict):
                    tool_args = raw_args
                else:
                    raise _McpProtocolError(-32602, "Invalid params: 'arguments' must be an object.")
                handler = _TOOL_HANDLERS.get(name)
                if handler is None:
                    raise _McpProtocolError(-32602, f"Unknown tool: {name}")
                with contextlib.redirect_stdout(self._log_stream):
                    result = handler(tool_args)
                return _jsonrpc_result(req_id, result)

            if method == "resources/list":
                return _jsonrpc_result(
                    req_id,
                    {
                        "resources": [
                            {
                                "uri": DASHBOARD_URI,
                                "name": "Swarmer Mission Control",
                                "description": "Interactive Swarmer Mission Control MCP App dashboard.",
                                "mimeType": DASHBOARD_MIME,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )

            if method == "resources/read":
                uri = params_dict.get("uri")
                if not isinstance(uri, str) or not uri:
                    raise _McpProtocolError(-32602, "Invalid params: 'uri' must be a non-empty string.")
                if uri != DASHBOARD_URI:
                    raise _McpProtocolError(-32002, f"Resource not found: {uri}")
                html = _read_dashboard_html()
                return _jsonrpc_result(
                    req_id,
                    {
                        "contents": [
                            {
                                "uri": DASHBOARD_URI,
                                "mimeType": DASHBOARD_MIME,
                                "text": html,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )

            return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except _McpProtocolError as exc:
            return _jsonrpc_error(req_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            self._log(f"internal error handling {method}: {exc}")
            return _jsonrpc_error(req_id, -32603, "Internal server error.")

    def handle_raw_line(self, line: str) -> str | None:
        stripped = line.strip()
        if not stripped:
            return None
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            err = _jsonrpc_error(None, -32700, f"Parse error: {exc.msg}")
            return json.dumps(err, ensure_ascii=False, separators=(",", ":"))
        response = self.handle_request(payload)
        if response is None:
            return None
        return json.dumps(response, ensure_ascii=False, separators=(",", ":"))

    def serve(self, stdin: TextIO, stdout: TextIO) -> int:
        for line in stdin:
            out_line = self.handle_raw_line(line)
            if out_line is not None:
                stdout.write(out_line + "\n")
                stdout.flush()
        return 0


def _self_test() -> dict[str, Any]:
    server = SwarmerMcpServer(log_stream=io.StringIO())
    init_resp = server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    list_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    res_resp = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
    tools = ((list_resp or {}).get("result") or {}).get("tools") or []
    resources = ((res_resp or {}).get("result") or {}).get("resources") or []
    html_path = _dashboard_html_path()
    return {
        "ok": bool(init_resp and "result" in init_resp and len(tools) == len(TOOLS)),
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "tool_count": len(tools),
        "resource_count": len(resources),
        "dashboard_html_exists": html_path.is_file(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Swarmer Mission Control stdio MCP server.")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run a quick non-blocking protocol self-check and print JSON.",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        res = _self_test()
        sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res.get("ok") else 1

    # Save dedicated protocol stdout and force any accidental prints to stderr.
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    try:
        stdin_utf8 = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        stdout_utf8 = io.TextIOWrapper(proto_out.buffer, encoding="utf-8", write_through=True)
    except AttributeError:
        stdin_utf8 = sys.stdin
        stdout_utf8 = proto_out
    server = SwarmerMcpServer(log_stream=sys.stderr)
    return server.serve(stdin_utf8, stdout_utf8)


if __name__ == "__main__":
    raise SystemExit(main())
