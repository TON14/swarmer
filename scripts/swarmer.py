#!/usr/bin/env python3
"""Swarmer CLI v1.5 — Mega-Coordinator orchestrator for Google Antigravity.

Features:
- Fresh isolated Antigravity sessions (Swarm or single-agent) on exact models
- Project-aware `.swarmer.json` config (nested git_repo, custom worktree/cleanup
  hooks, local & remote resource pre-flight, custom pulse_cmd, complete_gate_cmd)
- Verifiable SHA-bound completion attestation (base_sha..head_sha, dirty-tree &
  read-only mutation guards, cross-verify worker model verification)
- Failure taxonomy (`quota_429`, `enospc`, `timeout`, `permission_wait`,
  `budget_limit`, ...), shared model 429 cooldowns + `--fallback-model`, child
  compaction telemetry, and first-class `resume [--reuse-worktree]`
- Non-evictable pinned invariants (`memory pin`) + rolling `memory.md` +
  freshness-stamped `pulse.md` injected at spawn
- Stall watchdog, safe `cancel`, safe `merge`, multi-task `wait`, configurable
  model defaults, and safe post-idle auto-archiving
- Hybrid local + remote SSH target parity (`targets`, `targets sync`,
  `pull_artifacts`/`--no-pull`, remote git attestation, live remote `inspect`,
  `status --all-targets`, `--compute-target`, `--target`)
- Operational DX: `bootstrap` post-`/compact` digest, `init` auto-config,
  `doctor` health checks, `stats` telemetry, and worktree hygiene warnings
- Task chains, reusable DAG templates (`template list|show|render`,
  `chain run --template`), and task/chain budget guardrails
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from swarmer_chain import (  # noqa: E402
    MAX_COOLDOWN_WAIT_SECONDS,
    VALID_MERGE_STRATEGIES,
    VALID_ON_DEP_FAILURE,
    build_chain_status,
    cancel_chain_tasks,
    chains_dir,
    compute_chain_usage,
    execute_chain_run,
    format_chain_wait_report,
    format_queued_state,
    is_pid_alive,
    is_task_queued,
    list_chain_records,
    load_chain_record,
    parse_depends_on,
    queue_dependent_task,
    run_chain_watcher,
    update_chain_budget_warnings,
    validate_chain_spec,
    validate_dependencies,
)
from swarmer_common import (  # noqa: E402
    CONTEXT_WARN_TOKENS,
    CROSS_VERIFIER_MODEL,
    DEFAULT_MODEL,
    DEFAULT_USER_CONFIG,
    DEFAULT_VERIFIER_MODEL,
    MODEL_ALIASES,
    SCHEMA_VERSION,
    VALID_AUTO_ARCHIVE_MODES,
    VALID_BUDGET_ACTIONS,
    VALID_MODES,
    append_budget_warnings,
    append_memory_entry,
    atomic_write_json,
    atomic_write_text,
    by_conv_dir,
    classify_failure,
    clear_model_cooldown,
    collect_total_tokens,
    collect_total_tokens_cached,
    conversation_rpc,
    evaluate_budget,
    get_active_cooldown,
    invariants_path,
    list_active_cooldowns,
    live_conversation_snapshot as _live_snapshot_impl,
    load_project_config,
    load_user_config,
    memory_path,
    normalize_budget_action,
    normalize_budget_int,
    normalize_budgets_override,
    now_iso,
    pin_invariant,
    plugin_root,
    project_key,
    read_invariants,
    read_json,
    record_model_cooldown,
    register_coordinator_session,
    resolve_archive_policy,
    resolve_auto_bootstrap_policy,
    resolve_budget_policy,
    resolve_mode_policy,
    resolve_model,
    resolve_model_defaults,
    resolve_project_identity,
    save_user_config,
    should_auto_archive,
    state_root,
    summarize_transcript,
    tasks_dir,
    unpin_invariant,
    user_config_path,
)
from swarmer_templates import (  # noqa: E402
    list_templates,
    parse_var_assignments,
    render_template,
    show_template,
)
from swarmer_git import (  # noqa: E402
    check_local_preflight,
    cleanup_worktree,
    collect_worktree_hygiene,
    create_worktree,
    generate_workspace_pulse,
    git_branch,
    git_changed_files_since,
    git_commits_since,
    git_diff_stat,
    git_dirty_files,
    git_head_sha,
    is_git_repo,
    merge_worktree,
    resolve_git_repo,
    run_complete_gate,
)
from swarmer_ops import (  # noqa: E402
    build_bootstrap_digest,
    compute_stats,
    detect_init_config,
    run_doctor,
)
from swarmer_remote import (  # noqa: E402
    cancel_remote_task,
    finalize_remote_done,
    get_target_config,
    poll_remote_task,
    probe_all_targets,
    probe_target,
    spawn_remote_task,
    sync_target_files,
    wait_remote_task,
)


def live_conversation_snapshot(conversation_id: str) -> dict[str, Any]:
    return _live_snapshot_impl(conversation_id, rpc_fn=conversation_rpc)


def _maybe_register_coordinator(pkey: str, cwd: str, project_id: str = "") -> None:
    cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if not cid or not pkey:
        return
    try:
        register_coordinator_session(cid, pkey, cwd, project_id=project_id)
    except Exception:  # noqa: BLE001
        pass


def safe_archive_task(
    tdir: Path,
    meta: dict[str, Any],
    *,
    wait_idle_seconds: float = 0.0,
    poll: float = 0.5,
    force: bool = False,
) -> dict[str, Any]:
    """Archive a completed/stopped local Swarmer session ONLY after it is idle.

    Antigravity cancels active turns (`RUN_STATE_CANCELLING`) if `archived: true`
    is set while `RUN_STATE_RUNNING`. This helper guarantees we wait for idle
    (or defer) and NEVER cancel a live turn or archive the caller's own session.
    """
    task_id = str(meta.get("task_id") or tdir.name)
    if meta.get("execution_target", "local") != "local":
        return {"task_id": task_id, "archived": False, "reason": "remote_task"}

    cid = str(meta.get("conversation_id") or "").strip()
    if not cid:
        return {"task_id": task_id, "archived": False, "reason": "missing_conversation_id"}

    if meta.get("archived_at") and not force:
        return {"task_id": task_id, "conversation_id": cid, "archived": True, "already": True}

    my_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if my_cid and cid == my_cid and not force:
        return {"task_id": task_id, "conversation_id": cid, "archived": False, "reason": "caller_self"}

    t0 = time.time()
    snap = live_conversation_snapshot(cid)
    while snap.get("any_running") and wait_idle_seconds > 0 and (time.time() - t0) < wait_idle_seconds:
        time.sleep(max(0.1, poll))
        snap = live_conversation_snapshot(cid)

    if snap.get("error"):
        return {"task_id": task_id, "conversation_id": cid, "archived": False, "reason": f"rpc_error:{snap['error']}"}

    if snap.get("any_running") and not force:
        return {"task_id": task_id, "conversation_id": cid, "archived": False, "reason": "still_running"}

    try:
        conversation_rpc(
            "UpdateConversation",
            {"conversationId": cid, "annotations": {"archived": True}},
        )
    except Exception as exc:  # noqa: BLE001
        return {"task_id": task_id, "conversation_id": cid, "archived": False, "reason": str(exc)}

    ts = now_iso()
    meta["archived_at"] = ts
    meta["archive_pending"] = False
    atomic_write_json(tdir / "meta.json", meta)
    done_path = tdir / "DONE.json"
    done = read_json(done_path)
    if done is not None:
        done["archived"] = True
        done["archived_at"] = ts
        done["archive_pending"] = False
        atomic_write_json(done_path, done)
    return {"task_id": task_id, "conversation_id": cid, "archived": True, "already": False}


def apply_keep_last_archive(
    pkey: str,
    keep_last: int,
    *,
    policy_mode: str = "ok",
    wait_idle_seconds: float = 0.0,
) -> list[str]:
    """Keep the newest `keep_last` finished archive-eligible local tasks visible
    in the sidebar and safely archive older idle ones."""
    eff_policy = (policy_mode or "off").strip().lower()
    if eff_policy == "off":
        return []
    eligible: list[tuple[float, Path, dict[str, Any]]] = []
    for tdir in tasks_dir().iterdir():
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not meta:
            continue
        if meta.get("project_key") != pkey or meta.get("execution_target", "local") != "local":
            continue
        if meta.get("archived_at"):
            continue
        if not str(meta.get("conversation_id") or "").strip():
            continue
        task_policy = str(meta.get("auto_archive") or eff_policy).strip().lower()
        if task_policy == "off":
            continue
        done = read_json(tdir / "DONE.json")
        stopped = read_json(tdir / "STOPPED.json")
        if done is not None:
            effective_mode = "all" if eff_policy == "all" else task_policy
            if not (
                done.get("archive_pending") is True
                or meta.get("archive_pending") is True
                or should_auto_archive(effective_mode, str(done.get("status") or ""))
            ):
                continue
        elif stopped is not None:
            if not (eff_policy == "all" or task_policy == "all"):
                continue
        else:
            continue
        eligible.append((float(meta.get("created_ts") or 0.0), tdir, meta))

    eligible.sort(key=lambda item: item[0], reverse=True)
    to_archive = eligible[max(0, keep_last) :]
    archived_ids: list[str] = []
    for _, tdir, meta in to_archive:
        res = safe_archive_task(tdir, meta, wait_idle_seconds=wait_idle_seconds)
        if res.get("archived") and not res.get("already"):
            archived_ids.append(meta["task_id"])
    return archived_ids


def sweep_pending_archives(pkey: str, cfg: dict[str, Any]) -> list[str]:
    """Opportunistically archive any finished tasks whose `archive_pending` is set and are now idle."""
    policy = resolve_archive_policy(cfg)
    mode = policy["auto_archive"]
    if mode == "off":
        return []
    keep_last = int(policy.get("auto_archive_keep_last") or 0)
    if keep_last > 0:
        return apply_keep_last_archive(pkey, keep_last, policy_mode=mode, wait_idle_seconds=0.0)
    archived_ids: list[str] = []
    for tdir in sorted(tasks_dir().iterdir()):
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not meta or meta.get("project_key") != pkey:
            continue
        if meta.get("archived_at") or not meta.get("archive_pending"):
            continue
        if not ((tdir / "DONE.json").exists() or (tdir / "STOPPED.json").exists()):
            continue
        res = safe_archive_task(tdir, meta, wait_idle_seconds=0.0)
        if res.get("archived") and not res.get("already"):
            archived_ids.append(meta["task_id"])
    return archived_ids


def _spawn_detached_idle_archiver(task_id: str, max_wait: float = 30.0) -> bool:
    """Launch a short-lived detached helper that archives `task_id` once it hits RUN_STATE_IDLE."""
    if os.environ.get("SWARMER_NO_DETACH") == "1":
        return False
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS") or not os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        return False
    env = os.environ.copy()
    # Clear ANTIGRAVITY_CONVERSATION_ID in the helper so it isn't blocked by caller_self check
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
    try:
        subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_archive-when-idle",
                task_id,
                "--max-wait",
                str(max_wait),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


def make_task_id(title: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:24] or "task"
    short = uuid.uuid4().hex[:6]
    return f"{ts}-{slug}-{short}"


def list_active_sibling_tasks(pkey: str, exclude_task_id: str = "") -> list[dict[str, Any]]:
    """Return metadata of currently active local Swarmer tasks in `pkey`."""
    active: list[dict[str, Any]] = []
    for tdir in sorted(tasks_dir().iterdir()):
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not meta or meta.get("project_key") != pkey:
            continue
        if exclude_task_id and meta.get("task_id") == exclude_task_id:
            continue
        if (tdir / "DONE.json").exists() or (tdir / "STOPPED.json").exists():
            continue
        if is_task_queued(meta):
            continue
        if meta.get("execution_target", "local") != "local":
            active.append(meta)
            continue
        cid = meta.get("conversation_id")
        if not cid:
            continue
        snap = live_conversation_snapshot(cid)
        if snap["any_running"]:
            active.append(meta)
    return active


def find_active_rw_conflict(pkey: str) -> dict[str, Any] | None:
    """Return meta of an active local rw non-worktree task in the same project, if any."""
    for meta in list_active_sibling_tasks(pkey):
        if meta.get("execution_target", "local") != "local":
            continue
        if meta.get("access") == "rw" and not meta.get("worktree_path"):
            return meta
    return None


def find_active_worktree_owner(worktree_path: str, exclude_task_id: str = "") -> dict[str, Any] | None:
    """Check if any running task already owns `worktree_path`."""
    target = str(Path(worktree_path).resolve())
    for tdir in sorted(tasks_dir().iterdir()):
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not meta or meta.get("task_id") == exclude_task_id:
            continue
        wt = str(meta.get("worktree_path") or "").strip()
        if not wt or str(Path(wt).resolve()) != target:
            continue
        if (tdir / "DONE.json").exists() or (tdir / "STOPPED.json").exists():
            continue
        cid = meta.get("conversation_id")
        if cid and live_conversation_snapshot(cid)["any_running"]:
            return meta
    return None


def build_child_prompt(
    task_id: str,
    title: str,
    mode: str,
    access: str,
    brief_path: Path,
    pulse_path: Path,
    inv_path: Path,
    mem_path: Path,
    script_path: Path,
    runner_skill_path: Path,
    verifier_model: str,
    cross_verify: bool,
    worktree_path: Path | None,
    worktree_branch: str | None,
    require_clean_tree: bool,
    workspace_path: Path | None = None,
) -> str:
    lines: list[str] = []
    if mode == "swarm":
        lines.append(f"/swarm [SWARMER_TASK_ID={task_id}] {title}")
    else:
        lines.append(f"[SWARMER_TASK_ID={task_id}] {title}")
    lines.append("")
    lines.append("You are a fresh, isolated execution session spawned by the Swarmer Mega-Coordinator.")
    lines.append("Follow these mandatory steps in order:")
    step_n = 1
    lines.append(
        f"{step_n}. Read the execution playbook skill at `{runner_skill_path}` "
        "(skill name: `swarmer-runner`) before doing any work."
    )
    step_n += 1
    lines.append(f"{step_n}. Read your complete task brief at `{brief_path}`.")
    step_n += 1
    lines.append(
        f"{step_n}. Read the live freshness-stamped workspace pulse at `{pulse_path}` "
        "(check any STALE/DRIFT/resource warnings and active sibling tasks)."
    )
    if inv_path.exists():
        step_n += 1
        lines.append(
            f"{step_n}. Read **pinned non-evictable project invariants** at `{inv_path}` "
            "(hard rules you MUST obey)."
        )
    if mem_path.exists():
        step_n += 1
        lines.append(f"{step_n}. Read shared project rolling memory at `{mem_path}`.")
    if worktree_path:
        lines.append(
            f"- **ISOLATED GIT WORKTREE**: Do ALL file reads, edits, builds, and git commits "
            f"strictly inside `{worktree_path}` (branch `{worktree_branch}`). "
            "Do NOT modify files in the main working tree. Commit all intended changes cleanly before calling `complete`."
        )
    elif workspace_path is not None:
        lines.append(
            f"- **TARGET WORKSPACE**: Operate inside `{workspace_path}`."
        )
        if require_clean_tree and access == "rw":
            lines.append(
                "- **CLEAN TREE CONTRACT**: This project enforces clean git state on `complete --status ok`."
            )
    elif require_clean_tree and access == "rw":
        lines.append(
            "- **CLEAN TREE CONTRACT**: This project enforces clean git state on `complete --status ok`."
        )
    if access == "ro":
        lines.append(
            "- **READ-ONLY TASK**: Do NOT modify, create, or delete any project files "
            "(enforced mechanically on `complete`)."
        )
    if mode == "swarm":
        cv_note = (
            f" Cross-model verification is REQUIRED: `@verifier` MUST run on `{verifier_model}` "
            "(verified mechanically from worker transcripts on `complete`)."
            if cross_verify
            else ""
        )
        lines.append(
            f"- **EXECUTION MODE**: `swarm` (explicitly authorized by `swarmer-runner`). "
            f"Set swarm title, load `swarm_pane` if available, split into clean non-overlapping workers, "
            f"and include a `@verifier` worker (model: `{verifier_model}`).{cv_note} "
            "Completion (`complete --status ok`) mechanically checks `workers_count >= 1` "
            "(fails with exit 7 `swarm_no_workers_observed` if 0 workers were observed). "
            "Land/merge all worker changes BEFORE calling `swarm(action='kill')`."
        )
    else:
        lines.append(
            "- **EXECUTION MODE**: `single` (focused direct execution without spawning a swarm)."
        )
    lines.append(
        "- **MANDATORY COMPLETION HANDOFF**: Only AFTER all work and verification have finished "
        "(and all swarm workers are done/killed), run:"
    )
    lines.append(
        f'  `python3 "{script_path}" complete {task_id} --status ok '
        '--summary "<concise 2-5 sentence summary>" '
        '--verification "<exact checks/tests run and pass/fail>" '
        '--files "<comma-separated changed files>" '
        '--decisions "<key decisions to remember, if any>"`'
    )
    lines.append(
        "  (Use `--status blocked` or `--status failed` with `--open-questions` if you cannot finish.)"
    )
    lines.append("  Do NOT spawn another swarmer session (recursion is forbidden).")
    return "\n".join(lines)


_PRESERVED_CHAIN_META_KEYS = (
    "depends_on",
    "auto_merge_deps",
    "merge_strategy",
    "on_dep_failure",
    "chain_id",
    "queued_at",
    "watcher_pid",
    "merged_dependencies",
    "budgets",
    "budget_warnings",
)

_TERMINAL_STOPPED_CLASSES = frozenset({"cancelled", "budget_limit"})


def _has_budget_limit(budgets: dict[str, Any] | None) -> bool:
    if not isinstance(budgets, dict):
        return False
    for key in ("max_runtime", "max_tokens", "max_compactions"):
        val = budgets.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return True
    return False


def _build_cli_budget_override(
    *,
    max_runtime: int | None = None,
    max_tokens: int | None = None,
    max_compactions: int | None = None,
    budget_action: str | None = None,
) -> dict[str, Any] | None:
    raw: dict[str, Any] = {}
    if max_runtime is not None:
        raw["max_runtime"] = normalize_budget_int(max_runtime, field_name="max_runtime")
    if max_tokens is not None:
        raw["max_tokens"] = normalize_budget_int(max_tokens, field_name="max_tokens")
    if max_compactions is not None:
        raw["max_compactions"] = normalize_budget_int(max_compactions, field_name="max_compactions")
    if budget_action is not None:
        raw["action"] = normalize_budget_action(budget_action)
    return raw or None


def _resolve_task_budgets_for_wait(
    meta: dict[str, Any],
    budget_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
    try:
        project_cfg, _ = load_project_config(workspace_root)
    except RuntimeError:
        project_cfg = {}
    base = resolve_budget_policy(project_cfg)
    raw_task_budgets = meta.get("budgets")
    if isinstance(raw_task_budgets, dict):
        base = normalize_budgets_override(raw_task_budgets, base=base)
    if budget_overrides:
        base = normalize_budgets_override(budget_overrides, base=base)
    return base


def _compute_task_elapsed_s(meta: dict[str, Any]) -> float | None:
    if is_task_queued(meta):
        return None
    start_ts = _parse_iso_ts(meta.get("launched_at"))
    if start_ts <= 0.0:
        raw_created_ts = meta.get("created_ts")
        if isinstance(raw_created_ts, (int, float)) and not isinstance(raw_created_ts, bool):
            start_ts = float(raw_created_ts)
    if start_ts <= 0.0:
        start_ts = _parse_iso_ts(meta.get("created_at"))
    if start_ts <= 0.0:
        return None
    return max(0.0, time.time() - start_ts)


def _merge_budget_warnings(existing: Any, incoming: Any) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for src in (existing, incoming):
        if not isinstance(src, list):
            continue
        for item in src:
            if not isinstance(item, dict):
                continue
            key = (str(item.get("scope") or "task"), str(item.get("metric") or ""))
            if key in seen:
                continue
            seen.add(key)
            merged.append(dict(item))
    return merged


def _persist_task_budget_warnings(
    tdir: Path,
    eval_res: dict[str, Any],
    *,
    scope: str = "task",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    meta_path = tdir / "meta.json"
    latest_meta = read_json(meta_path) or {}
    existing = latest_meta.get("budget_warnings")
    updated, newly = append_budget_warnings(existing if isinstance(existing, list) else [], eval_res, scope=scope)
    if newly or not isinstance(latest_meta.get("budget_warnings"), list):
        latest_meta["budget_warnings"] = updated
        if latest_meta.get("task_id"):
            atomic_write_json(meta_path, latest_meta)
    return updated, newly


def _format_budget_report_lines(warnings: Any) -> list[str]:
    if not isinstance(warnings, list) or not warnings:
        return []
    lines = ["", "### Budget Warnings"]
    for warn in warnings:
        if isinstance(warn, dict):
            msg = str(warn.get("message") or "").strip()
            if not msg:
                metric = str(warn.get("metric") or "budget")
                action = str(warn.get("action") or "warn")
                limit = warn.get("limit")
                observed = warn.get("observed")
                msg = f"{metric} breached ({observed} >= {limit}, action={action})"
            scope = str(warn.get("scope") or "task")
            at = str(warn.get("at") or "").strip()
            suffix = f" ({at})" if at else ""
            lines.append(f"- [{scope}] {msg}{suffix}")
        else:
            lines.append(f"- {warn}")
    return lines


def _extract_remote_telemetry(polled: dict[str, Any]) -> tuple[int, int, int]:
    """Extract (active_tokens, compactions, cache_read_tokens) from a remote poll dict."""
    src: dict[str, Any] = polled
    for key in ("telemetry", "tokens"):
        nested = polled.get(key)
        if isinstance(nested, dict):
            src = nested
            break

    def _int_val(*keys: str) -> int:
        for k in keys:
            v = src.get(k)
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, int):
                return max(0, v)
            if isinstance(v, float):
                return max(0, int(v))
        return 0

    inp = _int_val("total_input_tokens", "input_tokens")
    out = _int_val("total_output_tokens", "output_tokens")
    if inp > 0 or out > 0:
        active_tokens = inp + out
    else:
        active_tokens = _int_val("total_tokens", "active_tokens")
    compactions = _int_val("total_compactions", "compactions", "compaction_count")
    cache_read = _int_val("total_cache_read_tokens", "cache_read_tokens")
    return active_tokens, compactions, cache_read


def _format_budget_limit_msg(
    meta: dict[str, Any],
    eval_res: dict[str, Any],
    *,
    action: str,
    stopped: bool,
    reason: str,
    snap: dict[str, Any] | None = None,
    cancel_error: str = "",
) -> str:
    task_id = str(meta.get("task_id") or "")
    title = str(meta.get("title") or task_id)
    cid = str(meta.get("conversation_id") or "").strip()
    exec_target = str(meta.get("execution_target") or "local")
    link = (
        f"[[Swarmer] {title}](conversation://{cid})"
        if exec_target == "local" and cid
        else None
    )
    verb = "Paused" if action == "pause" else "Cancelled"
    lines = [
        f"## Task Budget Limit {verb}: {title} (`{task_id}`)",
        f"- **Status**: `{'stopped' if stopped else 'paused'}` | **Error Class**: `budget_limit` | **Reason**: `{reason}`",
    ]
    if link:
        lines.append(f"- **Session**: {link}")
    elif exec_target != "local":
        lines.append(f"- **Target**: `{exec_target}`")
    if snap:
        lines.append(
            f"- **Coordinator**: `{snap.get('coord_state', 'UNKNOWN')}` | "
            f"**Workers**: {snap.get('running_workers_count', 0)}/{len(snap.get('workers') or [])}"
        )
    if action == "pause":
        lines.append(
            "- **Action**: Session is still running (NOT cancelled or archived; no STOPPED.json written)."
        )
    else:
        lines.append(
            "- **Action**: Task cancelled due to budget limit (transcripts preserved)."
        )
    if cancel_error:
        lines.append(f"- **Cancel Error**: `{cancel_error}`")
    payload = {
        "error_class": "budget_limit",
        "reason": reason,
        "task_id": task_id,
        "action": action,
        "paused": action == "pause",
        "stopped": stopped,
        "link": f"conversation://{cid}" if (exec_target == "local" and cid) else None,
        "budget_status": eval_res,
    }
    lines.extend(["", "```json", json.dumps(payload, indent=2, ensure_ascii=False), "```"])
    return "\n".join(lines)


def _check_recursion_guard(allow_nested: bool = False) -> bool:
    current_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if current_cid and (by_conv_dir() / f"{current_cid}.json").exists() and not allow_nested:
        print(
            json.dumps(
                {
                    "error": "recursion_blocked",
                    "message": (
                        "Current conversation is already a Swarmer child session. "
                        "Use native `swarm` workers or `invoke_subagent` instead of spawning nested Swarmer sessions."
                    ),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return False
    return True


def _apply_chain_meta(
    meta: dict[str, Any],
    existing_meta: dict[str, Any] | None,
    extra_meta: dict[str, Any] | None,
) -> None:
    if isinstance(existing_meta, dict):
        for k in _PRESERVED_CHAIN_META_KEYS:
            if k in existing_meta and k not in meta:
                meta[k] = existing_meta[k]
    if extra_meta:
        for k, v in extra_meta.items():
            meta[k] = v
    if isinstance(existing_meta, dict) or extra_meta:
        meta["state"] = "active"
        meta["queued"] = False
        meta["launched"] = True
        if not meta.get("launched_at"):
            meta["launched_at"] = now_iso()


def _execute_spawn(
    *,
    title: str,
    brief_text: str,
    mode: str | None = None,
    allow_single: bool = False,
    access: str,
    raw_model: str | None,
    raw_verifier_model: str | None,
    cross_verify: bool | None = None,
    fallback_model_raw: str | None = None,
    no_fallback: bool = False,
    worktree: bool = False,
    reuse_worktree_path: Path | None = None,
    reuse_worktree_branch: str | None = None,
    inherited_base_sha: str | None = None,
    resumed_from: str = "",
    compute_target: str | None = None,
    execution_target: str | None = None,
    auto_archive_override: str | None = None,
    strict_sync: bool = False,
    skip_preflight: bool = False,
    force: bool = False,
    allow_nested: bool = False,
    project_id_override: str | None = None,
    project_key_override: str | None = None,
    cwd_override: str | None = None,
    existing_task_id: str | None = None,
    extra_meta: dict[str, Any] | None = None,
    parent_coordinator_id_override: str | None = None,
    cli_max_runtime: int | None = None,
    cli_max_tokens: int | None = None,
    cli_max_compactions: int | None = None,
    cli_budget_action: str | None = None,
) -> int:
    # 1. Hard recursion guard
    current_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    parent_cid = current_cid if parent_coordinator_id_override is None else parent_coordinator_id_override
    if not _check_recursion_guard(allow_nested=allow_nested):
        return 2

    if not brief_text.strip():
        print("Error: brief cannot be empty.", file=sys.stderr)
        return 2

    repo_root = Path(cwd_override or os.getcwd()).resolve()
    cfg, cfg_dir = load_project_config(repo_root)
    existing_meta_pre = (
        read_json(tasks_dir() / existing_task_id / "meta.json")
        if existing_task_id
        else None
    )
    if project_key_override and str(project_key_override).strip():
        pkey = str(project_key_override).strip()
        proj_id = (project_id_override or "").strip()
    elif isinstance(existing_meta_pre, dict) and str(existing_meta_pre.get("project_key") or "").strip():
        pkey = str(existing_meta_pre["project_key"]).strip()
        proj_id = (
            project_id_override.strip()
            if project_id_override is not None and project_id_override.strip()
            else str(existing_meta_pre.get("project_id") or "").strip()
        )
    else:
        proj_id, pkey = resolve_project_identity(project_id_override, str(repo_root))
    _maybe_register_coordinator(pkey, str(repo_root), proj_id)
    archive_policy = resolve_archive_policy(cfg, cli_auto_archive=auto_archive_override)
    # Opportunistically sweep any previously completed pending-archive tasks that are now idle
    try:
        sweep_pending_archives(pkey, cfg)
    except Exception:  # noqa: BLE001
        pass

    # 2. Resolve mode/swarm-enforcement, model/verification + budget defaults + check shared 429 cooldown
    try:
        mode_policy = resolve_mode_policy(
            cfg,
            cli_mode=mode,
            allow_single=bool(allow_single),
        )
    except ValueError as exc:
        print(
            json.dumps(
                {"error": "invalid_mode_policy", "message": str(exc)},
                indent=2,
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    mode = mode_policy["mode"]
    enforce_swarm = bool(mode_policy["enforce_swarm"])
    mode_upgraded_from = mode_policy["mode_upgraded_from"]
    if mode_upgraded_from is None and mode == "swarm":
        inherited_upgrade = (
            extra_meta.get("mode_upgraded_from")
            if isinstance(extra_meta, dict) and extra_meta.get("mode_upgraded_from")
            else (
                existing_meta_pre.get("mode_upgraded_from")
                if isinstance(existing_meta_pre, dict) and existing_meta_pre.get("mode_upgraded_from")
                else None
            )
        )
        if inherited_upgrade:
            mode_upgraded_from = str(inherited_upgrade)
    if mode_upgraded_from == "single":
        print(
            "[Swarmer] enforce_swarm=true: auto-upgraded mode from 'single' to 'swarm' "
            "(pass --allow-single to override).",
            file=sys.stderr,
        )

    try:
        effective_budgets = resolve_budget_policy(cfg)
        if isinstance(existing_meta_pre, dict) and isinstance(existing_meta_pre.get("budgets"), dict):
            effective_budgets = normalize_budgets_override(
                existing_meta_pre["budgets"], base=effective_budgets
            )
        if isinstance(extra_meta, dict) and isinstance(extra_meta.get("budgets"), dict):
            effective_budgets = normalize_budgets_override(
                extra_meta["budgets"], base=effective_budgets
            )
        cli_budget_override = _build_cli_budget_override(
            max_runtime=cli_max_runtime,
            max_tokens=cli_max_tokens,
            max_compactions=cli_max_compactions,
            budget_action=cli_budget_action,
        )
        if cli_budget_override:
            effective_budgets = normalize_budgets_override(
                cli_budget_override, base=effective_budgets
            )
    except ValueError as exc:
        print(
            json.dumps(
                {"error": "invalid_budgets", "message": str(exc)},
                indent=2,
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    model_defaults = resolve_model_defaults(
        cfg,
        cli_model=raw_model,
        cli_fallback_model=fallback_model_raw,
        no_fallback=no_fallback,
        cli_verifier_model=raw_verifier_model,
        cli_cross_verify=cross_verify,
    )
    requested_model = model_defaults["model"]
    effective_fallback = model_defaults["fallback_model"]
    effective_cross_verify = bool(model_defaults["cross_verify"]) and mode == "swarm"
    verifier_model = model_defaults["verifier_model"]
    model = requested_model
    fallback_from = ""
    cd = get_active_cooldown(model)
    if cd:
        if effective_fallback and effective_fallback != model:
            fb = effective_fallback
            fb_cd = get_active_cooldown(fb)
            if fb_cd and not force:
                print(
                    json.dumps(
                        {
                            "error": "model_in_cooldown",
                            "message": (
                                f"Both primary `{model}` ({cd['remaining_seconds']}s left) and "
                                f"fallback `{fb}` ({fb_cd['remaining_seconds']}s left) are in 429 cooldown."
                            ),
                            "cooldown": cd,
                            "fallback_cooldown": fb_cd,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 8
            fallback_from = model
            model = fb
        elif not force:
            fb_hint = (
                "Fallback disabled or matches primary model; "
                if not effective_fallback or effective_fallback == model
                else ""
            )
            print(
                json.dumps(
                    {
                        "error": "model_in_cooldown",
                        "message": (
                            f"Model `{model}` is in shared 429 cooldown for {cd['remaining_seconds']}s "
                            f"(until {cd['until_iso']}). {fb_hint}Pass --fallback-model <model>, wait, "
                            "clear with `swarmer.py cooldown clear`, or pass --force."
                        ),
                        "cooldown": cd,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 8

    if fallback_from and not model_defaults["raw_verifier_model"] and not effective_cross_verify:
        verifier_model = model

    # 3. Local resource pre-flight
    preflight = check_local_preflight(repo_root, cfg)
    if not skip_preflight and not execution_target:
        if access == "rw" and not preflight["ok"] and not force:
            print(
                json.dumps(
                    {
                        "error": "preflight_failed",
                        "message": "Local resource pre-flight failed. Free resources, run `swarmer.py cleanup --done`, or pass --force.",
                        "failures": preflight["failures"],
                        "metrics": preflight["metrics"],
                        "thresholds": preflight["thresholds"],
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 6

    # 4. Remote target probe (if --compute-target or --target)
    target_name = execution_target or compute_target
    target_cfg: dict[str, Any] | None = None
    remote_probe: dict[str, Any] | None = None
    if target_name:
        target_cfg = get_target_config(cfg, target_name)
        remote_probe = probe_target(target_name, target_cfg, repo_root)
        if not skip_preflight and not force:
            if not remote_probe.get("reachable") or not remote_probe.get("preflight_ok"):
                print(
                    json.dumps(
                        {
                            "error": "remote_preflight_failed",
                            "target": target_name,
                            "failures": remote_probe.get("preflight_failures") or [],
                            "probe": remote_probe,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 6
            if execution_target:
                agy_srv = remote_probe.get("agy_server") or {}
                if agy_srv.get("status") != "running" or agy_srv.get("auth") != "ok":
                    print(
                        json.dumps(
                            {
                                "error": "remote_agy_server_not_ready",
                                "target": target_name,
                                "message": (
                                    f"Remote target `{target_name}` requires running `agy server` with Auth: ok "
                                    f"(got status={agy_srv.get('status')}, auth={agy_srv.get('auth')})."
                                ),
                                "agy_server": agy_srv,
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=sys.stderr,
                    )
                    return 6
            if strict_sync and remote_probe.get("drifted_files"):
                print(
                    json.dumps(
                        {
                            "error": "remote_sync_drift",
                            "target": target_name,
                            "drifted_files": remote_probe["drifted_files"],
                            "sync_files": remote_probe.get("sync_files") or [],
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 6

    # 5. Concurrent write-lock check for local rw non-worktree tasks
    using_worktree = bool(worktree or reuse_worktree_path)
    if not execution_target and access == "rw" and not using_worktree and not force:
        conflict = find_active_rw_conflict(pkey)
        if conflict:
            print(
                json.dumps(
                    {
                        "error": "workspace_write_lock",
                        "message": (
                            f"Another active read-write task ({conflict['task_id']}: "
                            f"{conflict['title']}) is currently running in this project. "
                            "Wait for it to finish, pass --worktree for isolated parallel git execution, "
                            "pass --access ro for read-only work, or --force to override."
                        ),
                        "blocking_task_id": conflict["task_id"],
                        "blocking_conversation_id": conflict["conversation_id"],
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 3

    # 6. Resolve nested git repo + worktree setup
    git_repo_root = resolve_git_repo(repo_root, cfg, cfg_dir)
    task_id = existing_task_id or make_task_id(title)
    tdir = tasks_dir() / task_id
    created_tdir = not tdir.exists()
    existing_meta = read_json(tdir / "meta.json") if existing_task_id and tdir.exists() else None
    tdir.mkdir(parents=True, exist_ok=True)

    wt_path: Path | None = None
    wt_branch: str | None = None
    if reuse_worktree_path is not None:
        if not reuse_worktree_path.is_dir():
            if created_tdir:
                shutil.rmtree(tdir, ignore_errors=True)
            print(
                json.dumps(
                    {
                        "error": "worktree_missing",
                        "message": f"Cannot reuse missing worktree `{reuse_worktree_path}`.",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        wt_path = reuse_worktree_path
        wt_branch = reuse_worktree_branch or git_branch(wt_path)
    elif worktree and not execution_target:
        if git_repo_root is None:
            if created_tdir:
                shutil.rmtree(tdir, ignore_errors=True)
            print(
                json.dumps(
                    {
                        "error": "not_a_git_repo",
                        "message": f"--worktree requested, but `{repo_root}` is not a git repository (and no .swarmer.json `git_repo` set).",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        try:
            wt_path, wt_branch = create_worktree(repo_root, git_repo_root, task_id, cfg)
        except Exception:
            if created_tdir:
                shutil.rmtree(tdir, ignore_errors=True)
            raise

    effective_repo = wt_path if wt_path is not None else git_repo_root
    base_sha = inherited_base_sha or (git_head_sha(effective_repo) if effective_repo else "")
    base_branch = git_branch(effective_repo) if effective_repo else ""
    base_dirty_files = git_dirty_files(effective_repo) if effective_repo else []

    # 7. Write brief.md + live freshness-stamped pulse.md
    brief_path = tdir / "brief.md"
    brief_doc = (
        f"# Task Brief: {title}\n\n"
        f"- **Task ID**: `{task_id}`\n"
        f"- **Mode**: `{mode}`"
        + (f" (upgraded from `{mode_upgraded_from}` by `enforce_swarm`)" if mode_upgraded_from else "")
        + "\n"
        f"- **Access**: `{access}`\n"
        f"- **Coordinator Model**: `{model}`"
        + (f" (fallback from `{fallback_from}` due to 429 cooldown)" if fallback_from else "")
        + "\n"
        + (f"- **Verifier Model**: `{verifier_model}`" + (" (cross-verify enforced)" if effective_cross_verify else "") + "\n" if mode == "swarm" else "")
        + (f"- **Git Worktree**: `{wt_path}` (branch `{wt_branch}`)\n" if wt_path else "")
        + (f"- **Base SHA**: `{base_sha}`\n" if base_sha else "")
        + (f"- **Resumed From**: `{resumed_from}`\n" if resumed_from else "")
        + (f"- **Compute Target**: `{compute_target}`\n" if compute_target else "")
        + (f"- **Execution Target**: `{execution_target}`\n" if execution_target else "")
        + f"- **Created**: {now_iso()}\n\n"
        f"---\n\n{brief_text.strip()}\n"
    )
    atomic_write_text(brief_path, brief_doc)

    siblings = list_active_sibling_tasks(pkey, exclude_task_id=task_id)
    pulse_doc = generate_workspace_pulse(
        workspace_root=repo_root,
        git_repo_root=git_repo_root,
        effective_repo=effective_repo,
        config=cfg,
        sibling_tasks=siblings,
        preflight=preflight,
        remote_probe=remote_probe,
    )
    pulse_path = tdir / "pulse.md"
    atomic_write_text(pulse_path, pulse_doc)

    inv_path = invariants_path(pkey)
    mem_path = memory_path(pkey)
    script_path = Path(__file__).resolve()
    runner_skill_path = plugin_root() / "skills" / "swarmer-runner" / "SKILL.md"

    # 8A. Remote execution branch (--target <name>)
    if execution_target and target_cfg is not None:
        inv_text = inv_path.read_text(encoding="utf-8") if inv_path.exists() else ""
        mem_text = mem_path.read_text(encoding="utf-8") if mem_path.exists() else ""
        rinfo = spawn_remote_task(
            task_id=task_id,
            title=title,
            mode=mode,
            access=access,
            model=model,
            target_name=execution_target,
            target_cfg=target_cfg,
            brief_doc=brief_doc,
            pulse_doc=pulse_doc,
            invariants_doc=inv_text,
            memory_doc=mem_text,
            verifier_model=verifier_model if mode == "swarm" else "",
            cross_verify=effective_cross_verify,
            mode_upgraded_from=mode_upgraded_from,
        )
        remote_cid = f"remote:{execution_target}:{task_id}"
        meta = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "title": title,
            "conversation_id": remote_cid,
            "execution_target": execution_target,
            "remote_ssh": rinfo["ssh"],
            "remote_pid": rinfo["remote_pid"],
            "remote_task_dir": rinfo["remote_task_dir"],
            "compute_target": execution_target,
            "parent_coordinator_id": parent_cid,
            "project_id": proj_id,
            "project_key": pkey,
            "cwd": str(repo_root),
            "git_repo_root": str(git_repo_root) if git_repo_root else "",
            "mode": mode,
            "enforce_swarm": enforce_swarm,
            "mode_upgraded_from": mode_upgraded_from,
            "allow_single": bool(allow_single),
            "access": access,
            "model": rinfo["remote_model"],
            "fallback_from": fallback_from,
            "verifier_model": verifier_model if mode == "swarm" else "",
            "cross_verify": effective_cross_verify,
            "worktree_path": "",
            "worktree_branch": "",
            "base_sha": base_sha,
            "base_branch": base_branch,
            "base_dirty_files": base_dirty_files,
            "resumed_from": resumed_from,
            "created_at": now_iso(),
            "created_ts": time.time(),
            "brief_path": str(brief_path),
            "pulse_path": str(pulse_path),
        }
        _apply_chain_meta(meta, existing_meta, extra_meta)
        meta["budgets"] = effective_budgets
        if not isinstance(meta.get("budget_warnings"), list):
            meta["budget_warnings"] = []
        atomic_write_json(tdir / "meta.json", meta)
        result = {
            "status": "spawned_remote",
            "task_id": task_id,
            "execution_target": execution_target,
            "remote_pid": rinfo["remote_pid"],
            "remote_task_dir": rinfo["remote_task_dir"],
            "mode": mode,
            "enforce_swarm": enforce_swarm,
            "mode_upgraded_from": mode_upgraded_from,
            "access": access,
            "model": rinfo["remote_model"],
            "fallback_from": fallback_from or None,
            "verifier_model": verifier_model if mode == "swarm" else None,
            "cross_verify": effective_cross_verify,
            "budgets": effective_budgets,
            "pulse_path": str(pulse_path),
            "drifted_files": (remote_probe or {}).get("drifted_files") or [],
            "wait_command": f'python3 "{script_path}" wait {task_id}',
        }
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    # 8B. Local execution branch (ConversationService/CreateConversation)
    prompt = build_child_prompt(
        task_id=task_id,
        title=title,
        mode=mode,
        access=access,
        brief_path=brief_path,
        pulse_path=pulse_path,
        inv_path=inv_path,
        mem_path=mem_path,
        script_path=script_path,
        runner_skill_path=runner_skill_path,
        verifier_model=verifier_model,
        cross_verify=effective_cross_verify,
        worktree_path=wt_path,
        worktree_branch=wt_branch,
        require_clean_tree=bool(cfg.get("require_clean_tree", False)),
        workspace_path=repo_root,
    )

    conv_title = f"[Swarmer] {title}"
    if mode == "swarm":
        tags = ["swarmer", "swarm", "swarmer-swarm", f"swarmer-{access}"]
    else:
        tags = ["swarmer", "swarmer-single", f"swarmer-{access}"]
    if resumed_from:
        tags.append("swarmer-resumed")
    req_body: dict[str, Any] = {
        "title": conv_title,
        "tags": tags,
        "model": model,
        "prompt": [{"text": prompt}],
    }
    # Keep CreateConversation attached to the active Antigravity workspace project
    # while meta.json stores the isolated project_id / project_key for state scoping.
    conv_proj_id = (project_id_override or os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    if conv_proj_id:
        req_body["projectId"] = conv_proj_id

    resp = conversation_rpc("CreateConversation", req_body)
    conv = resp.get("conversation") or {}
    cid = conv.get("id", "")
    if not cid:
        print(f"Error: CreateConversation returned no conversation id: {resp}", file=sys.stderr)
        return 1

    meta = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "title": title,
        "conversation_id": cid,
        "execution_target": "local",
        "compute_target": compute_target or "",
        "parent_coordinator_id": parent_cid,
        "project_id": proj_id,
        "project_key": pkey,
        "cwd": str(repo_root),
        "git_repo_root": str(git_repo_root) if git_repo_root else "",
        "mode": mode,
        "enforce_swarm": enforce_swarm,
        "mode_upgraded_from": mode_upgraded_from,
        "allow_single": bool(allow_single),
        "access": access,
        "model": model,
        "fallback_from": fallback_from,
        "verifier_model": verifier_model if mode == "swarm" else "",
        "cross_verify": effective_cross_verify,
        "worktree_path": str(wt_path) if wt_path else "",
        "worktree_branch": wt_branch or "",
        "base_sha": base_sha,
        "base_branch": base_branch,
        "base_dirty_files": base_dirty_files,
        "resumed_from": resumed_from,
        "auto_archive": archive_policy["auto_archive"],
        "auto_archive_keep_last": archive_policy["auto_archive_keep_last"],
        "created_at": now_iso(),
        "created_ts": time.time(),
        "brief_path": str(brief_path),
        "pulse_path": str(pulse_path),
    }
    _apply_chain_meta(meta, existing_meta, extra_meta)
    meta["budgets"] = effective_budgets
    if not isinstance(meta.get("budget_warnings"), list):
        meta["budget_warnings"] = []
    atomic_write_json(tdir / "meta.json", meta)
    atomic_write_json(by_conv_dir() / f"{cid}.json", {"task_id": task_id, "task_dir": str(tdir)})

    result = {
        "status": "spawned",
        "task_id": task_id,
        "conversation_id": cid,
        "link": f"[{conv_title}](conversation://{cid})",
        "mode": mode,
        "enforce_swarm": enforce_swarm,
        "mode_upgraded_from": mode_upgraded_from,
        "access": access,
        "model": model,
        "fallback_from": fallback_from or None,
        "verifier_model": verifier_model if mode == "swarm" else None,
        "cross_verify": effective_cross_verify,
        "auto_archive": archive_policy["auto_archive"],
        "budgets": effective_budgets,
        "git_repo_root": str(git_repo_root) if git_repo_root else None,
        "base_sha": base_sha or None,
        "worktree_path": str(wt_path) if wt_path else None,
        "worktree_branch": wt_branch,
        "resumed_from": resumed_from or None,
        "compute_target": compute_target or None,
        "drifted_files": (remote_probe or {}).get("drifted_files") or [],
        "pulse_path": str(pulse_path),
        "preflight_warnings": preflight.get("warnings") or [],
        "wait_command": f'python3 "{script_path}" wait {task_id}',
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_spawn(args: argparse.Namespace) -> int:
    if args.brief_file:
        brief_text = Path(args.brief_file).read_text(encoding="utf-8")
    elif args.brief is not None:
        brief_text = args.brief
    elif not sys.stdin.isatty():
        brief_text = sys.stdin.read()
    else:
        print("Error: provide --brief, --brief-file, or stdin.", file=sys.stderr)
        return 2

    auto_archive_override = "off" if args.keep_open else args.auto_archive
    dep_ids = parse_depends_on(args.depends_on)
    if dep_ids:
        if not _check_recursion_guard(allow_nested=bool(args.allow_nested)):
            return 2
        if not brief_text.strip():
            print("Error: brief cannot be empty.", file=sys.stderr)
            return 2
        val = validate_dependencies(dep_ids, on_dep_failure=args.on_dep_failure)
        if not val.get("ok"):
            print(json.dumps(val, indent=2, ensure_ascii=False), file=sys.stderr)
            return int(val.get("exit_code", 2))
        repo_root = Path(args.cwd or os.getcwd()).resolve()
        cfg, _ = load_project_config(repo_root)
        try:
            queued_mode_policy = resolve_mode_policy(
                cfg,
                cli_mode=args.mode,
                allow_single=bool(args.allow_single),
            )
        except ValueError as exc:
            print(
                json.dumps(
                    {"error": "invalid_mode_policy", "message": str(exc)},
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        if queued_mode_policy["mode_upgraded_from"] == "single":
            print(
                "[Swarmer] enforce_swarm=true: auto-upgraded mode from 'single' to 'swarm' "
                "(pass --allow-single to override).",
                file=sys.stderr,
            )
        try:
            queued_budgets = resolve_budget_policy(
                cfg,
                cli_max_runtime=args.max_runtime,
                cli_max_tokens=args.max_tokens,
                cli_max_compactions=args.max_compactions,
                cli_budget_action=args.budget_action,
            )
        except ValueError as exc:
            print(
                json.dumps(
                    {"error": "invalid_budgets", "message": str(exc)},
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        proj_id, pkey = resolve_project_identity(args.project_id, str(repo_root))
        _maybe_register_coordinator(pkey, str(repo_root), proj_id)
        current_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        task_id = make_task_id(args.title)
        spawn_spec = {
            "title": args.title,
            "mode": queued_mode_policy["mode"],
            "allow_single": bool(args.allow_single),
            "enforce_swarm": bool(queued_mode_policy["enforce_swarm"]),
            "mode_upgraded_from": queued_mode_policy["mode_upgraded_from"],
            "access": args.access,
            "raw_model": args.model,
            "raw_verifier_model": args.verifier_model,
            "cross_verify": args.cross_verify,
            "fallback_model_raw": args.fallback_model,
            "no_fallback": bool(args.no_fallback),
            "worktree": bool(args.worktree),
            "compute_target": args.compute_target,
            "execution_target": args.target,
            "auto_archive_override": auto_archive_override,
            "strict_sync": bool(args.strict_sync),
            "skip_preflight": bool(args.skip_preflight),
            "force": bool(args.force),
            "allow_nested": bool(args.allow_nested),
            "project_id": proj_id or None,
            "project_key": pkey,
            "cwd": str(repo_root),
            "parent_coordinator_id": current_cid,
            "budgets": queued_budgets,
        }
        res = queue_dependent_task(
            task_id=task_id,
            title=args.title,
            brief_text=brief_text,
            depends_on=dep_ids,
            auto_merge_deps=bool(args.auto_merge_deps),
            merge_strategy=args.merge_strategy,
            on_dep_failure=args.on_dep_failure,
            spawn_spec=spawn_spec,
            budgets=queued_budgets,
            start_watcher=True,
            script_path=Path(__file__).resolve(),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return _execute_spawn(
        title=args.title,
        brief_text=brief_text,
        mode=args.mode,
        allow_single=bool(args.allow_single),
        access=args.access,
        raw_model=args.model,
        raw_verifier_model=args.verifier_model,
        cross_verify=args.cross_verify,
        fallback_model_raw=args.fallback_model,
        no_fallback=bool(args.no_fallback),
        worktree=bool(args.worktree),
        compute_target=args.compute_target,
        execution_target=args.target,
        auto_archive_override=auto_archive_override,
        strict_sync=bool(args.strict_sync),
        skip_preflight=bool(args.skip_preflight),
        force=bool(args.force),
        allow_nested=bool(args.allow_nested),
        project_id_override=args.project_id,
        cwd_override=args.cwd,
        cli_max_runtime=args.max_runtime,
        cli_max_tokens=args.max_tokens,
        cli_max_compactions=args.max_compactions,
        cli_budget_action=args.budget_action,
    )


def cmd_resume(args: argparse.Namespace) -> int:
    old_tdir = tasks_dir() / args.task_id
    old_meta = read_json(old_tdir / "meta.json")
    if not old_meta:
        print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
        return 2

    old_cid = old_meta.get("conversation_id", "")
    if old_meta.get("execution_target", "local") == "local" and old_cid and not args.force:
        if not (old_tdir / "DONE.json").exists() and not (old_tdir / "STOPPED.json").exists():
            snap = live_conversation_snapshot(old_cid)
            if snap["any_running"]:
                print(
                    json.dumps(
                        {
                            "error": "task_still_running",
                            "message": f"Task `{args.task_id}` is still running. Wait for it or pass --force.",
                        },
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 3

    reuse_wt_path: Path | None = None
    reuse_wt_branch: str | None = None
    inherited_base_sha: str | None = None
    if args.reuse_worktree and old_meta.get("worktree_path"):
        wt_str = str(old_meta["worktree_path"])
        owner = find_active_worktree_owner(wt_str, exclude_task_id=args.task_id)
        if owner and not args.force:
            print(
                json.dumps(
                    {
                        "error": "worktree_in_use",
                        "message": f"Worktree `{wt_str}` is already in use by running task `{owner['task_id']}`.",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 3
        reuse_wt_path = Path(wt_str)
        reuse_wt_branch = str(old_meta.get("worktree_branch") or "")
        inherited_base_sha = str(old_meta.get("base_sha") or "") or None

    orig_brief_path = Path(old_meta.get("brief_path") or (old_tdir / "brief.md"))
    orig_brief = orig_brief_path.read_text(encoding="utf-8") if orig_brief_path.exists() else ""
    # Strip the auto-generated header above the first `---` if present
    if "\n---\n" in orig_brief:
        orig_brief = orig_brief.split("\n---\n", 1)[1].strip()

    stopped = read_json(old_tdir / "STOPPED.json") or {}
    done = read_json(old_tdir / "DONE.json") or {}
    tr = summarize_transcript(old_cid) if old_meta.get("execution_target", "local") == "local" else {}

    prior_lines = [
        f"## Previous Attempt Context (`{args.task_id}`)",
        f"- **Prior Status**: `{done.get('status') or stopped.get('error_class') or stopped.get('reason') or 'interrupted'}`",
    ]
    if stopped.get("error"):
        prior_lines.append(f"- **Prior Error**: `{stopped['error'][:500]}`")
    if done.get("open_questions"):
        prior_lines.append(f"- **Prior Open Questions / Blockers**: {done['open_questions']}")
    if done.get("summary"):
        prior_lines.append(f"- **Prior Summary**: {done['summary']}")
    elif stopped.get("last_assistant_text") or tr.get("last_assistant_text"):
        excerpt = (stopped.get("last_assistant_text") or tr.get("last_assistant_text") or "")[:900]
        prior_lines.append(f"- **Last Message Before Stop**:\n  > {excerpt.replace(chr(10), chr(10) + '  > ')}")
    if tr.get("compaction_count"):
        prior_lines.append(
            f"- **Prior Telemetry**: compactions={tr['compaction_count']}, "
            f"peak_context={tr.get('max_context_tokens', 0):,} tokens"
        )

    eff_repo_str = str(reuse_wt_path or old_meta.get("worktree_path") or old_meta.get("git_repo_root") or old_meta.get("cwd") or "")
    if eff_repo_str and is_git_repo(Path(eff_repo_str)):
        diff_stat = git_diff_stat(Path(eff_repo_str), str(old_meta.get("base_sha") or ""))
        if diff_stat:
            prior_lines.extend(["", "### Current Git State From Previous Attempt", "```text", diff_stat, "```"])

    if args.note:
        prior_lines.extend(["", "### Additional Steering Note", args.note.strip()])

    combined_brief = (
        "\n".join(prior_lines)
        + "\n\n---\n\n## Original Task Brief\n\n"
        + (orig_brief or "(original brief unavailable)")
    )

    if args.cross_verify is not None:
        resume_cross_verify: bool | None = args.cross_verify
    elif "cross_verify" in old_meta:
        resume_cross_verify = bool(old_meta["cross_verify"])
    else:
        resume_cross_verify = None
    old_model = str(old_meta.get("model") or "")
    old_verifier = str(old_meta.get("verifier_model") or "")
    old_cross = bool(old_meta.get("cross_verify"))
    model_changed = args.model is not None and (
        not old_model or resolve_model(args.model) != resolve_model(old_model)
    )
    if args.verifier_model is not None:
        resume_verifier_model: str | None = args.verifier_model
    elif (
        args.cross_verify is False
        or (args.cross_verify is True and not old_cross)
        or model_changed
    ):
        resume_verifier_model = None
    elif old_verifier and old_verifier != old_model and not (old_cross and old_verifier == CROSS_VERIFIER_MODEL):
        resume_verifier_model = old_verifier
    else:
        resume_verifier_model = None

    auto_archive_override = "off" if args.keep_open else args.auto_archive
    rc = _execute_spawn(
        title=args.title or f"Resume: {old_meta['title']}",
        brief_text=combined_brief,
        mode=args.mode if args.mode is not None else old_meta.get("mode"),
        allow_single=bool(args.allow_single),
        access=old_meta.get("access", "rw"),
        raw_model=args.model if args.model is not None else (old_meta.get("model") or None),
        raw_verifier_model=resume_verifier_model,
        cross_verify=resume_cross_verify,
        fallback_model_raw=args.fallback_model,
        no_fallback=bool(args.no_fallback),
        worktree=False,
        reuse_worktree_path=reuse_wt_path,
        reuse_worktree_branch=reuse_wt_branch,
        inherited_base_sha=inherited_base_sha,
        resumed_from=args.task_id,
        compute_target=args.compute_target or old_meta.get("compute_target") or None,
        execution_target=args.target or (
            old_meta.get("execution_target") if old_meta.get("execution_target", "local") != "local" else None
        ),
        auto_archive_override=auto_archive_override,
        skip_preflight=bool(args.skip_preflight),
        force=bool(args.force),
        project_id_override=old_meta.get("project_id") or None,
        project_key_override=str(old_meta.get("project_key") or "").strip() or None,
        cwd_override=old_meta.get("cwd") or None,
    )
    if rc == 0 and not args.keep_old and old_meta.get("execution_target", "local") == "local":
        old_cwd = Path(old_meta.get("cwd") or os.getcwd()).resolve()
        old_cfg, _ = load_project_config(old_cwd)
        pol = resolve_archive_policy(old_cfg)
        if pol["auto_archive_on_resume"] and pol["auto_archive"] != "off":
            safe_archive_task(old_tdir, old_meta, wait_idle_seconds=0.0)
    return rc


def cmd_complete(args: argparse.Namespace) -> int:
    tdir = tasks_dir() / args.task_id
    meta = read_json(tdir / "meta.json")
    if not meta:
        print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
        return 2

    workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
    cfg, _ = load_project_config(workspace_root)
    wt_str = str(meta.get("worktree_path") or "").strip()
    repo_str = str(meta.get("git_repo_root") or "").strip()
    effective_repo = Path(wt_str) if wt_str else (Path(repo_str) if repo_str else None)
    in_git = bool(effective_repo and is_git_repo(effective_repo))

    base_sha = str(meta.get("base_sha") or "")
    base_dirty_set = set(meta.get("base_dirty_files") or [])
    head_sha = git_head_sha(effective_repo) if in_git and effective_repo else ""
    commits_added = git_commits_since(effective_repo, base_sha, head_sha) if (in_git and effective_repo and base_sha and head_sha) else 0
    dirty_files = git_dirty_files(effective_repo) if in_git and effective_repo else []
    new_dirty_files = sorted(set(dirty_files) - base_dirty_set)
    raw_actual_files = git_changed_files_since(effective_repo, base_sha) if in_git and effective_repo else []
    actual_files_changed = (
        sorted(set(raw_actual_files) - base_dirty_set) if meta.get("access") == "ro" else raw_actual_files
    )
    claimed_files = [f.strip() for f in (args.files or "").split(",") if f.strip()]

    cid = meta["conversation_id"]
    snap = live_conversation_snapshot(cid)
    tokens = collect_total_tokens(cid, snap["workers"])

    workers_count = int(tokens.get("workers_count") or 0)
    swarm_workers_req = meta.get("mode") == "swarm"
    swarm_workers_verified = (not swarm_workers_req) or (workers_count >= 1)

    cross_req = bool(meta.get("cross_verify"))
    expected_verifier = str(meta.get("verifier_model") or "")
    observed_worker_models = list(tokens.get("observed_worker_models") or [])
    cross_verified = (not cross_req) or (expected_verifier in observed_worker_models)

    contract_failures: list[dict[str, Any]] = []
    gate_result: dict[str, Any] = {"configured": False, "passed": True, "cmd": "", "duration_s": 0.0, "output": ""}

    if args.status == "ok":
        # 1. Read-only mutation guard
        if meta.get("access") == "ro" and in_git and not args.allow_dirty:
            if new_dirty_files or (base_sha and head_sha and head_sha != base_sha):
                contract_failures.append(
                    {
                        "code": "ro_mutation_violation",
                        "message": "Read-only task mutated files or git HEAD.",
                        "new_dirty_files": new_dirty_files[:20],
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                    }
                )

        # 2. Fail-closed dirty-tree guard (enforced in worktrees, or when require_clean_tree / --require-clean)
        enforce_clean = bool(wt_str) or bool(cfg.get("require_clean_tree")) or bool(args.require_clean)
        if meta.get("access") == "rw" and in_git and enforce_clean and not args.allow_dirty and dirty_files:
            contract_failures.append(
                {
                    "code": "dirty_working_tree",
                    "message": (
                        "Uncommitted changes remain in git tree. Commit your changes cleanly "
                        "before calling `complete --status ok` (or pass --allow-dirty if intentional)."
                    ),
                    "dirty_files": dirty_files[:20],
                }
            )

        # 3. Swarm workers observed attestation (mode=swarm requires >= 1 worker)
        if (
            swarm_workers_req
            and not args.allow_no_workers
            and not args.allow_unverified
            and not swarm_workers_verified
        ):
            contract_failures.append(
                {
                    "check": "swarm_no_workers_observed",
                    "code": "swarm_no_workers_observed",
                    "message": (
                        "Task ran in mode=swarm but 0 swarm workers were observed. "
                        "Spawn Swarm workers (and @verifier) before completing, or pass "
                        "--allow-no-workers if genuinely unavoidable."
                    ),
                }
            )

        # 4. Cross-verify worker model attestation
        if cross_req and meta.get("mode") == "swarm" and not args.allow_unverified and not cross_verified:
            contract_failures.append(
                {
                    "code": "cross_verify_not_observed",
                    "message": (
                        f"Task required --cross-verify on `{expected_verifier}`, but no worker transcript "
                        f"recorded turns on `{expected_verifier}` (observed worker models: {observed_worker_models}). "
                        "Run `@verifier` on the requested verifier model before completing."
                    ),
                    "expected_verifier_model": expected_verifier,
                    "observed_worker_models": observed_worker_models,
                }
            )

        # 4. Pluggable project complete_gate_cmd
        if not args.skip_gate and not contract_failures:
            gate_result = run_complete_gate(
                workspace_root=workspace_root,
                effective_repo=effective_repo or workspace_root,
                meta=meta,
                config=cfg,
                head_sha=head_sha,
                changed_files=actual_files_changed or claimed_files,
                status=args.status,
            )
            if gate_result["configured"] and not gate_result["passed"]:
                contract_failures.append(
                    {
                        "code": "complete_gate_failed",
                        "message": f"Project complete_gate_cmd failed (exit {gate_result.get('returncode')}).",
                        "cmd": gate_result["cmd"],
                        "output": gate_result["output"],
                    }
                )

    if contract_failures:
        print(
            json.dumps(
                {
                    "error": "complete_contract_failed",
                    "task_id": args.task_id,
                    "failures": contract_failures,
                },
                indent=2,
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 7

    if args.report_file:
        extra_report = Path(args.report_file).read_text(encoding="utf-8").strip()
    else:
        extra_report = ""

    elapsed = round(time.time() - float(meta.get("created_ts", time.time())), 1)

    attestation = {
        "in_git": in_git,
        "git_repo": str(effective_repo) if effective_repo else "",
        "base_sha": base_sha,
        "head_sha": head_sha,
        "commits_added": commits_added,
        "dirty_tree": bool(dirty_files),
        "dirty_files": dirty_files[:50],
        "actual_files_changed": actual_files_changed[:100],
        "claimed_files_changed": claimed_files,
        "workers_count": workers_count,
        "swarm_workers_verified": swarm_workers_verified,
        "cross_verify_requested": cross_req,
        "expected_verifier_model": expected_verifier if cross_req else "",
        "observed_worker_models": observed_worker_models,
        "cross_verify_verified": cross_verified,
        "gate_configured": gate_result["configured"],
        "gate_passed": gate_result["passed"],
        "gate_cmd": gate_result["cmd"],
        "gate_duration_s": gate_result["duration_s"],
    }

    latest_meta_pre = read_json(tdir / "meta.json")
    if isinstance(latest_meta_pre, dict):
        merged_bw = _merge_budget_warnings(meta.get("budget_warnings"), latest_meta_pre.get("budget_warnings"))
        meta = latest_meta_pre
        if merged_bw or isinstance(latest_meta_pre.get("budget_warnings"), list):
            meta["budget_warnings"] = merged_bw

    done_payload = {
        "schema_version": SCHEMA_VERSION,
        "task_id": args.task_id,
        "title": meta["title"],
        "conversation_id": cid,
        "status": args.status,
        "summary": args.summary.strip(),
        "verification": (args.verification or "").strip(),
        "files_changed": actual_files_changed or claimed_files,
        "claimed_files": claimed_files,
        "decisions": (args.decisions or "").strip(),
        "open_questions": (args.open_questions or "").strip(),
        "worktree_branch": meta.get("worktree_branch") or "",
        "worktree_path": meta.get("worktree_path") or "",
        "resumed_from": meta.get("resumed_from") or "",
        "elapsed_seconds": elapsed,
        "completed_at": now_iso(),
        "tokens": tokens,
        "attestation": attestation,
    }
    if isinstance(meta.get("budgets"), dict):
        done_payload["budgets"] = dict(meta["budgets"])
    existing_budget_warnings = meta.get("budget_warnings")
    if isinstance(existing_budget_warnings, list) and existing_budget_warnings:
        done_payload["budget_warnings"] = list(existing_budget_warnings)

    report_lines = [
        f"## Task Result: {meta['title']} (`{args.task_id}`)",
        f"- **Status**: `{args.status}` | **Mode**: `{meta['mode']}` | **Duration**: {elapsed}s",
        f"- **Session**: [[Swarmer] {meta['title']}](conversation://{cid})",
    ]
    if meta.get("worktree_branch"):
        report_lines.append(
            f"- **Worktree**: `{meta['worktree_path']}` (branch `{meta['worktree_branch']}`)"
        )
    if meta.get("resumed_from"):
        report_lines.append(f"- **Resumed From**: `{meta['resumed_from']}`")
    report_lines.append(
        f"- **Models**: {', '.join(tokens['models_used']) or meta['model']} "
        f"(workers: {tokens['workers_count']}, tokens: "
        f"in={tokens['total_input_tokens']:,}, cache={tokens['total_cache_read_tokens']:,}, "
        f"out={tokens['total_output_tokens']:,}, "
        f"compactions={tokens['total_compactions']}, peak_ctx={tokens['max_context_tokens']:,})"
    )

    att_bits: list[str] = []
    if in_git:
        sha_span = f"`{base_sha[:9] or 'unborn'}..{head_sha[:9] or 'unborn'}` ({commits_added} commits)"
        att_bits.append(f"git={sha_span}")
        att_bits.append(f"dirty={len(dirty_files)}")
    if swarm_workers_req:
        att_bits.append(
            f"swarm_workers={'PASS' if swarm_workers_verified else 'BYPASSED'} ({workers_count})"
        )
    if cross_req:
        att_bits.append(
            f"cross_verify={'PASS' if cross_verified else 'BYPASSED'} ({expected_verifier})"
        )
    if gate_result["configured"]:
        att_bits.append(f"gate=PASS ({gate_result['duration_s']}s)")
    if att_bits:
        report_lines.append(f"- **Attestation**: {' | '.join(att_bits)}")

    report_lines.extend(["", "### Summary", args.summary.strip()])
    if args.verification:
        report_lines.extend(["", "### Verification", args.verification.strip()])

    shown_files = actual_files_changed or claimed_files
    if shown_files:
        label = "### Files Changed (git-verified)" if actual_files_changed else "### Files Changed"
        report_lines.extend(["", label, *[f"- `{fp}`" for fp in shown_files[:50]]])
    if args.decisions:
        report_lines.extend(["", "### Decisions Recorded", args.decisions.strip()])
    if args.open_questions:
        report_lines.extend(["", "### Open Questions / Blockers", args.open_questions.strip()])
    report_lines.extend(_format_budget_report_lines(existing_budget_warnings))
    if extra_report:
        report_lines.extend(["", "### Details", extra_report])

    archive_policy = resolve_archive_policy(cfg, cli_auto_archive=meta.get("auto_archive") or None)
    if args.no_archive:
        want_archive = False
        meta["auto_archive"] = "off"
    elif args.archive:
        want_archive = True
    else:
        want_archive = should_auto_archive(archive_policy["auto_archive"], args.status)
    keep_last = int(archive_policy["auto_archive_keep_last"] or 0)

    done_payload["archive_pending"] = want_archive
    done_payload["archived"] = False

    report_text = "\n".join(report_lines) + "\n"
    atomic_write_text(tdir / "report.md", report_text)
    atomic_write_json(tdir / "DONE.json", done_payload)

    latest_meta_post = read_json(tdir / "meta.json")
    if isinstance(latest_meta_post, dict):
        merged_post = _merge_budget_warnings(
            existing_budget_warnings, latest_meta_post.get("budget_warnings")
        )
        meta = latest_meta_post
        if merged_post or isinstance(latest_meta_post.get("budget_warnings"), list):
            meta["budget_warnings"] = merged_post
        if merged_post and merged_post != (existing_budget_warnings or []):
            done_payload["budget_warnings"] = list(merged_post)
            report_lines.extend(
                _format_budget_report_lines(
                    [w for w in merged_post if w not in (existing_budget_warnings or [])]
                )
            )
            report_text = "\n".join(report_lines) + "\n"
            atomic_write_text(tdir / "report.md", report_text)
            atomic_write_json(done_path := tdir / "DONE.json", done_payload)
            del done_path
    if args.no_archive:
        meta["auto_archive"] = "off"
    meta["archive_pending"] = want_archive
    atomic_write_json(tdir / "meta.json", meta)

    pkey = meta.get("project_key")
    if pkey and (args.decisions or args.status == "ok"):
        append_memory_entry(
            pkey,
            f"- [{now_iso()[:10]}] **{meta['title']}** (`{args.status}`): "
            + (args.decisions.strip() if args.decisions else args.summary.strip()[:200]),
        )

    archived_now = False
    archive_deferred = False
    archived_older: list[str] = []
    if want_archive and meta.get("execution_target", "local") == "local":
        if keep_last > 0 and pkey and not args.archive:
            archived_older = apply_keep_last_archive(
                pkey,
                keep_last,
                policy_mode=archive_policy["auto_archive"],
                wait_idle_seconds=0.0,
            )
            if archived_older:
                done_payload["auto_archived_older"] = archived_older
                atomic_write_json(tdir / "DONE.json", done_payload)
            archive_deferred = True
        else:
            current_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
            # NEVER archive synchronously while running inside the child conversation itself
            # (Antigravity sets RUN_STATE_CANCELLING on active turns).
            if current_cid == cid or snap.get("any_running"):
                _spawn_detached_idle_archiver(args.task_id, max_wait=30.0)
                archive_deferred = True
            else:
                ares = safe_archive_task(tdir, meta, wait_idle_seconds=0.0)
                archived_now = bool(ares.get("archived"))
                archive_deferred = not archived_now

    print(
        json.dumps(
            {
                "recorded": True,
                "schema_version": SCHEMA_VERSION,
                "task_id": args.task_id,
                "status": args.status,
                "archived": archived_now,
                "archive_deferred": archive_deferred,
                "archived_older": archived_older,
                "attestation": attestation,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _summarize_with_optional_path(conv_id: str, item: dict[str, Any] | None = None) -> dict[str, Any]:
    explicit_raw = None
    if isinstance(item, dict):
        explicit_raw = item.get("transcript_path") or item.get("explicit_path")
    explicit_path = Path(str(explicit_raw)) if explicit_raw else None
    return summarize_transcript(conv_id, explicit_path=explicit_path)


def _collect_active_background_info(
    cid: str,
    workers: list[dict[str, Any]],
) -> dict[str, Any]:
    all_tasks: set[str] = set()
    latest_log_mtime = 0.0
    if cid:
        ctr = summarize_transcript(cid)
        for tid in ctr.get("active_background_tasks") or []:
            all_tasks.add(str(tid))
        latest_log_mtime = max(latest_log_mtime, float(ctr.get("active_background_log_mtime") or 0.0))
    for w in workers or []:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("id") or "")
        if not wid:
            continue
        wtr = _summarize_with_optional_path(wid, w)
        for tid in wtr.get("active_background_tasks") or []:
            all_tasks.add(str(tid))
        latest_log_mtime = max(latest_log_mtime, float(wtr.get("active_background_log_mtime") or 0.0))
    return {"tasks": sorted(all_tasks), "latest_log_mtime": latest_log_mtime}


def _compute_last_activity_ts(
    meta: dict[str, Any],
    snap: dict[str, Any],
    cid: str,
) -> tuple[float, float]:
    """Return `(last_activity_ts, latest_transcript_mtime)` without clamping to wait start."""
    latest_mtime = 0.0
    bg_log_mtime = 0.0
    if cid:
        ctr = summarize_transcript(cid)
        latest_mtime = float(ctr.get("mtime") or 0.0)
        bg_log_mtime = max(bg_log_mtime, float(ctr.get("active_background_log_mtime") or 0.0))
    candidates: list[float] = [
        float(meta.get("created_ts") or 0.0),
        _parse_iso_ts(snap.get("coord_updated")),
        latest_mtime,
    ]
    for w in snap.get("workers") or []:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("id") or "")
        wm = 0.0
        if wid:
            wtr = _summarize_with_optional_path(wid, w)
            wm = float(wtr.get("mtime") or 0.0)
            bg_log_mtime = max(bg_log_mtime, float(wtr.get("active_background_log_mtime") or 0.0))
        if wm > latest_mtime:
            latest_mtime = wm
        candidates.append(wm)
        candidates.append(_parse_iso_ts(w.get("updateTime")))
    if bg_log_mtime > 0.0:
        candidates.append(bg_log_mtime)
        if bg_log_mtime > latest_mtime:
            latest_mtime = bg_log_mtime
    return (max(candidates) if candidates else 0.0), latest_mtime


def _finalize_done_local(
    tdir: Path,
    meta: dict[str, Any],
    *,
    no_archive: bool,
    archive_wait: float,
) -> str:
    done_path = tdir / "DONE.json"
    meta = read_json(tdir / "meta.json") or meta
    done_obj = read_json(done_path) or {}
    archived_note = ""
    if not no_archive:
        workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
        cfg, _ = load_project_config(workspace_root)
        pol = resolve_archive_policy(cfg, cli_auto_archive=meta.get("auto_archive") or None)
        keep_last = int(pol["auto_archive_keep_last"] or 0)
        if str(meta.get("auto_archive") or "").lower() == "off":
            want = False
        elif "archive_pending" in done_obj:
            want = bool(done_obj["archive_pending"])
        elif "archive_pending" in meta:
            want = bool(meta["archive_pending"])
        else:
            want = should_auto_archive(pol["auto_archive"], str(done_obj.get("status") or "ok"))
        if want:
            if keep_last > 0 and meta.get("project_key"):
                archived_old = apply_keep_last_archive(
                    meta["project_key"],
                    keep_last,
                    policy_mode=pol["auto_archive"],
                    wait_idle_seconds=0.0,
                )
                combined_archived = list(
                    dict.fromkeys(list(done_obj.get("auto_archived_older") or []) + archived_old)
                )
                if combined_archived:
                    archived_note = (
                        f"\n> [Swarmer Sidebar] Auto-archived {len(combined_archived)} older "
                        f"session(s) (keeping newest {keep_last} visible)."
                    )
            elif not meta.get("archived_at"):
                ares = safe_archive_task(
                    tdir,
                    meta,
                    wait_idle_seconds=float(archive_wait),
                    poll=0.5,
                )
                if ares.get("archived"):
                    archived_note = (
                        "\n> [Swarmer Sidebar] Session auto-archived after finishing "
                        "(still openable anytime via the session link above)."
                    )
    report_path = tdir / "report.md"
    body = (
        report_path.read_text(encoding="utf-8").strip()
        if report_path.exists()
        else done_path.read_text(encoding="utf-8").strip()
    )
    return f"{body}{archived_note}" if archived_note else body


def _format_remote_stopped_msg(meta: dict[str, Any], stopped: dict[str, Any]) -> str:
    task_id = meta["task_id"]
    target_name = meta.get("execution_target", "remote")
    err_class = stopped.get("error_class") or "idle_no_report"
    reason = stopped.get("reason") or "remote_stopped"
    err = str(stopped.get("error") or "").strip()
    summary = str(stopped.get("last_assistant_text") or "").strip()
    lines = [
        f"## Remote Task Needs Attention: {meta['title']} (`{task_id}`)",
        f"- **Status**: `needs_attention` (`{err_class}`, `{reason}`) | **Target**: `{target_name}`",
    ]
    if err:
        lines.append(f"- **Error**: `{err[:400]}`")
    if summary:
        lines.extend(["", "### Remote Output", summary[:1200]])
    return "\n".join(lines)


def _poll_remote_once(
    tdir: Path,
    meta: dict[str, Any],
    target_cfg: dict[str, Any],
    *,
    pull_artifacts: bool = True,
    budget_overrides: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> tuple[int | None, str]:
    """Single non-blocking poll step for a remote task; mirrors DONE/STOPPED locally."""
    task_id = meta["task_id"]
    target_name = meta.get("execution_target", "remote")
    done_path = tdir / "DONE.json"
    if done_path.exists():
        rep = tdir / "report.md"
        text = rep.read_text(encoding="utf-8").strip() if rep.exists() else done_path.read_text(encoding="utf-8").strip()
        return 0, text

    stopped_path = tdir / "STOPPED.json"
    if stopped_path.exists():
        stopped = read_json(stopped_path) or {}
        return 4, _format_remote_stopped_msg(meta, stopped)

    try:
        polled = poll_remote_task(meta, target_cfg)
    except Exception as exc:  # noqa: BLE001
        stopped_now = read_json(stopped_path) if stopped_path.exists() else None
        if stopped_now and stopped_now.get("error_class") in _TERMINAL_STOPPED_CLASSES:
            return 4, _format_remote_stopped_msg(meta, stopped_now)
        return None, f"SSH poll error: {exc}"

    stopped_now = read_json(stopped_path) if stopped_path.exists() else None
    if stopped_now and stopped_now.get("error_class") in _TERMINAL_STOPPED_CLASSES:
        return 4, _format_remote_stopped_msg(meta, stopped_now)

    if polled.get("done"):
        rd = polled.get("remote_done") or {}
        rc = int(rd.get("returncode", 1))
        summary = str(rd.get("summary") or "").strip()
        stderr = str(rd.get("stderr") or rd.get("error") or "").strip()

        if rc == 0:
            latest_meta = read_json(tdir / "meta.json") or meta
            done_payload, report_text = finalize_remote_done(
                latest_meta, target_cfg, rd, pull_artifacts=pull_artifacts
            )
            stopped_after = read_json(stopped_path) if stopped_path.exists() else None
            if stopped_after and stopped_after.get("error_class") in _TERMINAL_STOPPED_CLASSES:
                return 4, _format_remote_stopped_msg(latest_meta, stopped_after)
            atomic_write_text(tdir / "report.md", report_text)
            atomic_write_json(done_path, done_payload)
            return 0, report_text.strip()

        stopped_after = read_json(stopped_path) if stopped_path.exists() else None
        if stopped_after and stopped_after.get("error_class") in _TERMINAL_STOPPED_CLASSES:
            return 4, _format_remote_stopped_msg(meta, stopped_after)
        err_class, retry_s = classify_failure("ERROR", stderr, summary)
        if err_class == "quota_429" and retry_s:
            record_model_cooldown(meta.get("model", ""), retry_s, reason="quota_429", task_id=task_id)
        stopped_payload = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "reason": f"remote_exit_{rc}",
            "error_class": err_class,
            "error": stderr[:1000],
            "last_assistant_text": summary[:1500],
            "stopped_at": rd.get("completed_at") or now_iso(),
        }
        atomic_write_json(stopped_path, stopped_payload)
        msg = (
            f"## Remote Task Needs Attention: {meta['title']} (`{task_id}`)\n"
            f"- **Status**: `needs_attention` (`{err_class}`, remote exit `{rc}`) | **Target**: `{target_name}`\n"
            f"- **Error**: `{stderr[:400] or 'see remote wrapper.log'}`\n"
            + (f"\n### Remote Output\n{summary[:1200]}" if summary else "")
        )
        return 4, msg

    if not polled.get("running"):
        stopped_after = read_json(stopped_path) if stopped_path.exists() else None
        if stopped_after and stopped_after.get("error_class") in _TERMINAL_STOPPED_CLASSES:
            return 4, _format_remote_stopped_msg(meta, stopped_after)
        tail = str(polled.get("log_tail") or "")
        err_class, retry_s = classify_failure("ERROR", tail, "")
        if err_class == "quota_429" and retry_s:
            record_model_cooldown(meta.get("model", ""), retry_s, reason="quota_429", task_id=task_id)
        stopped_payload = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "reason": "remote_process_exited_without_done",
            "error_class": err_class,
            "error": tail[:1000],
            "last_assistant_text": "",
            "stopped_at": now_iso(),
        }
        atomic_write_json(stopped_path, stopped_payload)
        return (
            4,
            f"## Remote Task Needs Attention: {meta['title']} (`{task_id}`)\n"
            f"- **Status**: `needs_attention` (`{err_class}`, remote process exited without result) | **Target**: `{target_name}`\n"
            f"- **Remote Log Tail**:\n```\n{tail[:1000]}\n```",
        )

    latest_meta = read_json(tdir / "meta.json") or meta
    try:
        budgets = _resolve_task_budgets_for_wait(latest_meta, budget_overrides=budget_overrides)
    except ValueError as exc:
        return (
            2,
            json.dumps(
                {"error": "invalid_budgets", "task_id": task_id, "message": str(exc)},
                indent=2,
                ensure_ascii=False,
            ),
        )
    if _has_budget_limit(budgets):
        elapsed_s = _compute_task_elapsed_s(latest_meta)
        rem_tokens, rem_compactions, rem_cache = (0, 0, 0)
        if budgets["max_tokens"] > 0 or budgets["max_compactions"] > 0:
            rem_tokens, rem_compactions, rem_cache = _extract_remote_telemetry(polled)
        eval_res = evaluate_budget(
            budgets,
            elapsed_s,
            rem_tokens,
            rem_compactions,
            cache_read_tokens=rem_cache,
        )
        if eval_res["exceeded"]:
            action = eval_res["action"]
            reason = f"budget_exceeded:{','.join(eval_res['breached_metrics'])}"
            _, newly = _persist_task_budget_warnings(tdir, eval_res, scope="task")
            refreshed = read_json(tdir / "meta.json") or latest_meta
            if state is not None:
                state["meta"] = refreshed
            if action == "warn":
                for w in newly:
                    print(f"[Swarmer Budget Warning] {task_id}: {w['message']}", file=sys.stderr)
            elif action == "pause":
                return (
                    4,
                    _format_budget_limit_msg(
                        refreshed,
                        eval_res,
                        action="pause",
                        stopped=False,
                        reason=reason,
                    ),
                )
            elif action == "cancel":
                crc, cpayload = _cancel_task_impl(
                    task_id,
                    reason=reason,
                    error_class="budget_limit",
                    extra_stopped={"reason": reason, "budget_status": eval_res},
                )
                if crc == 7 and done_path.exists():
                    rep = tdir / "report.md"
                    text = (
                        rep.read_text(encoding="utf-8").strip()
                        if rep.exists()
                        else done_path.read_text(encoding="utf-8").strip()
                    )
                    return 0, text
                cancel_err = "" if crc == 0 else str(cpayload.get("error") or cpayload.get("message") or f"exit {crc}")
                return (
                    4,
                    _format_budget_limit_msg(
                        refreshed,
                        eval_res,
                        action="cancel",
                        stopped=crc == 0,
                        reason=reason,
                        cancel_error=cancel_err,
                    ),
                )

    return None, ""


def _format_queued_stopped_msg(meta: dict[str, Any], stopped: dict[str, Any]) -> str:
    task_id = str(meta.get("task_id") or stopped.get("task_id") or "")
    title = str(meta.get("title") or task_id)
    err_class = str(stopped.get("error_class") or "runtime_error")
    reason = str(stopped.get("reason") or "stopped")
    err = str(stopped.get("error") or "").strip()
    deps = [str(d) for d in (meta.get("depends_on") or []) if str(d).strip()]
    lines = [
        f"## Queued Task Stopped: {title} (`{task_id}`)",
        f"- **Status**: `needs_attention` | **Error Class**: `{err_class}` (`{reason}`)",
    ]
    if meta.get("chain_id"):
        lines.append(f"- **Chain ID**: `{meta['chain_id']}`")
    if deps:
        lines.append(f"- **Depends On**: {', '.join(f'`{d}`' for d in deps)}")
    failed_deps = stopped.get("failed_dependencies") or []
    if failed_deps:
        if isinstance(failed_deps, list):
            parts = []
            for item in failed_deps:
                if isinstance(item, dict):
                    fid = item.get("task_id") or item.get("id") or "?"
                    fec = item.get("error_class") or item.get("status") or item.get("reason") or "failed"
                    parts.append(f"`{fid}` ({fec})")
                else:
                    parts.append(f"`{item}`")
            lines.append(f"- **Failed Dependencies**: {', '.join(parts)}")
        else:
            lines.append(f"- **Failed Dependencies**: `{failed_deps}`")
    if stopped.get("failed_dependency"):
        lines.append(f"- **Failed Dependency**: `{stopped['failed_dependency']}`")
    if stopped.get("merge_error"):
        lines.append(f"- **Merge Error**: `{str(stopped['merge_error'])[:500]}`")
    if err:
        lines.append(f"- **Error**: `{err[:500]}`")
    return "\n".join(lines)


def _refresh_wait_state_from_meta(state: dict[str, Any], meta: dict[str, Any]) -> None:
    exec_target = str(meta.get("execution_target") or "local")
    is_remote = exec_target != "local"
    state["meta"] = meta
    state["cid"] = str(meta.get("conversation_id") or "")
    state["exec_target"] = exec_target
    state["is_remote"] = is_remote
    if is_remote and state["cid"] and state.get("target_cfg") is None:
        workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
        cfg, _ = load_project_config(workspace_root)
        state["target_cfg"] = get_target_config(cfg, exec_target)
    override = state.get("idle_grace_override")
    if override is None:
        state["idle_grace"] = 90.0 if meta.get("mode") == "swarm" else 30.0
    else:
        state["idle_grace"] = float(override)


def _check_queued_task_step(state: dict[str, Any]) -> tuple[int | None, str]:
    """Single non-blocking poll step for a queued dependent task."""
    tdir: Path = state["tdir"]
    meta = read_json(tdir / "meta.json") or state["meta"]
    state["meta"] = meta

    done_path = tdir / "DONE.json"
    if done_path.exists():
        _refresh_wait_state_from_meta(state, meta)
        return None, "transitioned"

    stopped_path = tdir / "STOPPED.json"
    if stopped_path.exists():
        stopped = read_json(stopped_path) or {}
        return 4, _format_queued_stopped_msg(meta, stopped)

    if not is_task_queued(meta):
        _refresh_wait_state_from_meta(state, meta)
        return None, "transitioned"

    watcher_pid = int(meta.get("watcher_pid") or 0)
    if watcher_pid > 0 and not is_pid_alive(watcher_pid):
        # Re-read once more to avoid racing a watcher that exited right after launching or stopping.
        meta2 = read_json(tdir / "meta.json") or meta
        state["meta"] = meta2
        if done_path.exists():
            _refresh_wait_state_from_meta(state, meta2)
            return None, "transitioned"
        if stopped_path.exists():
            stopped2 = read_json(stopped_path) or {}
            return 4, _format_queued_stopped_msg(meta2, stopped2)
        if not is_task_queued(meta2):
            _refresh_wait_state_from_meta(state, meta2)
            return None, "transitioned"
        stopped_payload = {
            "schema_version": SCHEMA_VERSION,
            "task_id": state["task_id"],
            "reason": "chain_runner_exited",
            "error_class": "runtime_error",
            "error": f"chain watcher pid {watcher_pid} exited before launching task",
            "stopped_at": now_iso(),
        }
        atomic_write_json(stopped_path, stopped_payload)
        meta2["state"] = "stopped"
        atomic_write_json(tdir / "meta.json", meta2)
        return 4, _format_queued_stopped_msg(meta2, stopped_payload)

    return None, ""


def _check_local_task_step(
    state: dict[str, Any],
    *,
    stall_timeout: float,
    no_archive: bool,
    archive_wait: float,
    budget_overrides: dict[str, Any] | None = None,
    pre_snap: dict[str, Any] | None = None,
) -> tuple[int | None, str]:
    tdir: Path = state["tdir"]
    meta: dict[str, Any] = state["meta"]
    cid: str = state["cid"]
    task_id: str = state["task_id"]
    idle_grace: float = state["idle_grace"]

    done_path = tdir / "DONE.json"
    if done_path.exists():
        return 0, _finalize_done_local(tdir, meta, no_archive=no_archive, archive_wait=archive_wait)

    stopped_path = tdir / "STOPPED.json"
    if not cid and stopped_path.exists():
        return 4, _format_queued_stopped_msg(meta, read_json(stopped_path) or {})

    snap = pre_snap if pre_snap is not None else live_conversation_snapshot(cid)
    state["last_snap"] = snap
    existing_stopped = read_json(stopped_path) if stopped_path.exists() else None
    if existing_stopped and existing_stopped.get("error_class") in _TERMINAL_STOPPED_CLASSES:
        return 4, _format_needs_attention(meta, snap, existing_stopped)

    # Task-level budget enforcement (runtime, active tokens excluding cache_read_tokens, compactions).
    latest_meta = read_json(tdir / "meta.json") or meta
    state["meta"] = latest_meta
    try:
        budgets = _resolve_task_budgets_for_wait(latest_meta, budget_overrides=budget_overrides)
    except ValueError as exc:
        return (
            2,
            json.dumps(
                {"error": "invalid_budgets", "task_id": task_id, "message": str(exc)},
                indent=2,
                ensure_ascii=False,
            ),
        )
    if _has_budget_limit(budgets):
        elapsed_s = _compute_task_elapsed_s(latest_meta)
        total_tokens = 0
        compactions = 0
        cache_read_tokens = 0
        if budgets["max_tokens"] > 0 or budgets["max_compactions"] > 0:
            token_cache = state.setdefault("token_cache", {})
            tok = collect_total_tokens_cached(cid, snap.get("workers"), cache=token_cache)
            total_tokens = int(tok.get("total_tokens") or 0)
            compactions = int(tok.get("compactions") or 0)
            cache_read_tokens = int(tok.get("cache_read_tokens") or 0)
        eval_res = evaluate_budget(
            budgets,
            elapsed_s,
            total_tokens,
            compactions,
            cache_read_tokens=cache_read_tokens,
        )
        if eval_res["exceeded"]:
            action = eval_res["action"]
            reason = f"budget_exceeded:{','.join(eval_res['breached_metrics'])}"
            _, newly = _persist_task_budget_warnings(tdir, eval_res, scope="task")
            refreshed = read_json(tdir / "meta.json") or latest_meta
            state["meta"] = refreshed
            if action == "warn":
                for w in newly:
                    print(f"[Swarmer Budget Warning] {task_id}: {w['message']}", file=sys.stderr)
            elif action == "pause":
                # Non-destructive pause: do NOT cancel/archive or write STOPPED.json.
                return (
                    4,
                    _format_budget_limit_msg(
                        refreshed,
                        eval_res,
                        action="pause",
                        stopped=False,
                        reason=reason,
                        snap=snap,
                    ),
                )
            elif action == "cancel":
                crc, cpayload = _cancel_task_impl(
                    task_id,
                    reason=reason,
                    error_class="budget_limit",
                    extra_stopped={"reason": reason, "budget_status": eval_res},
                )
                if crc == 7 and done_path.exists():
                    return 0, _finalize_done_local(
                        tdir, refreshed, no_archive=no_archive, archive_wait=archive_wait
                    )
                cancel_err = "" if crc == 0 else str(cpayload.get("error") or cpayload.get("message") or f"exit {crc}")
                return (
                    4,
                    _format_budget_limit_msg(
                        refreshed,
                        eval_res,
                        action="cancel",
                        stopped=crc == 0,
                        reason=reason,
                        snap=snap,
                        cancel_error=cancel_err,
                    ),
                )

    if snap["any_running"]:
        state["all_idle_since"] = None
        if stopped_path.exists():
            stopped_path.unlink(missing_ok=True)
        if stall_timeout > 0:
            last_activity_ts, _ = _compute_last_activity_ts(state["meta"], snap, cid)
            if last_activity_ts > 0.0:
                age_s = max(0.0, time.time() - last_activity_ts)
                if age_s >= stall_timeout:
                    # Do NOT kill/cancel/archive or write a permanent STOPPED.json.
                    stalled_info = {
                        "reason": "running_stalled_no_progress",
                        "error_class": "stalled_or_permission_wait",
                        "last_activity_age_s": round(age_s, 1),
                        "stall_timeout_s": stall_timeout,
                    }
                    return 4, _format_needs_attention(state["meta"], snap, stalled_info)
        return None, ""

    if stopped_path.exists():
        stopped = read_json(stopped_path) or {}
        return 4, _format_needs_attention(state["meta"], snap, stopped)

    bg_info = _collect_active_background_info(cid, snap.get("workers") or [])
    if bg_info["tasks"]:
        state["all_idle_since"] = None
        if stall_timeout > 0:
            last_activity_ts, _ = _compute_last_activity_ts(state["meta"], snap, cid)
            if last_activity_ts > 0.0:
                age_s = max(0.0, time.time() - last_activity_ts)
                if age_s >= stall_timeout:
                    stalled_info = {
                        "reason": "running_stalled_no_progress",
                        "error_class": "stalled_or_permission_wait",
                        "last_activity_age_s": round(age_s, 1),
                        "stall_timeout_s": stall_timeout,
                        "active_background_tasks": bg_info["tasks"],
                    }
                    return 4, _format_needs_attention(state["meta"], snap, stalled_info)
        return None, ""

    _, latest_mtime = _compute_last_activity_ts(state["meta"], snap, cid)
    recent_activity = (
        (time.time() - latest_mtime) < min(20.0, idle_grace) if latest_mtime else False
    )
    if recent_activity:
        state["all_idle_since"] = None
    elif state["all_idle_since"] is None:
        state["all_idle_since"] = time.time()
    elif (time.time() - state["all_idle_since"]) >= idle_grace:
        if done_path.exists():
            return 0, _finalize_done_local(tdir, state["meta"], no_archive=no_archive, archive_wait=archive_wait)
        tr = summarize_transcript(cid)
        err_class, retry_s = classify_failure(
            "", "", tr.get("last_assistant_text", ""), tr.get("recent_errors")
        )
        if err_class == "quota_429" and retry_s and state["meta"].get("model"):
            record_model_cooldown(state["meta"]["model"], retry_s, reason="quota_429", task_id=task_id)
        synth_stopped = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "reason": "all_agents_idle_without_complete",
            "error_class": err_class,
            "retry_after_seconds": retry_s,
            "last_assistant_text": tr.get("last_assistant_text", "")[:1500],
            "stopped_at": now_iso(),
        }
        atomic_write_json(stopped_path, synth_stopped)
        return 4, _format_needs_attention(state["meta"], snap, synth_stopped)
    return None, ""


def _format_timeout_local(meta: dict[str, Any], snap: dict[str, Any]) -> str:
    if is_task_queued(meta):
        return (
            f"## Task Wait Timed Out (Queued): {meta['title']} (`{meta['task_id']}`)\n"
            f"- **State**: `{format_queued_state(meta)}` | **Watcher PID**: `{meta.get('watcher_pid') or 0}`\n"
            f"- Task is still waiting on upstream dependencies. Re-run `wait` or `inspect` to check progress."
        )
    cid = meta["conversation_id"]
    return (
        f"## Task Wait Timed Out: {meta['title']} (`{meta['task_id']}`)\n"
        f"- **Session**: [[Swarmer] {meta['title']}](conversation://{cid})\n"
        f"- **Coordinator**: `{snap.get('coord_state', 'UNKNOWN')}` | "
        f"**Active workers**: {snap.get('running_workers_count', 0)}/{len(snap.get('workers') or [])}\n"
        f"- Task is still running. Re-run `wait` or open the session link to inspect."
    )


def _pending_task_summary(state: dict[str, Any]) -> str:
    tid = state["task_id"]
    if state.get("sib_state"):
        return f"`{tid}` (`{state['sib_state']}`)"
    if is_task_queued(state["meta"]):
        return f"`{tid}` (`{format_queued_state(state['meta'])}`)"
    if state["is_remote"]:
        err = state.get("last_error")
        suffix = f", err={err}" if err else ""
        return f"`{tid}` (`remote:{state['exec_target']}` pid={state['meta'].get('remote_pid')}{suffix})"
    snap = state.get("last_snap") or {}
    return (
        f"`{tid}` (`{snap.get('coord_state', 'UNKNOWN')}`, "
        f"workers={snap.get('running_workers_count', 0)}/{len(snap.get('workers') or [])})"
    )


def _task_outcome_label(state: dict[str, Any], res: tuple[int, str] | None) -> tuple[str, str]:
    if res is None:
        if is_task_queued(state["meta"]):
            return "queued", format_queued_state(state["meta"])
        if state["is_remote"]:
            return "running", f"remote:{state['exec_target']} pid={state['meta'].get('remote_pid')}"
        snap = state.get("last_snap") or {}
        return (
            "running",
            f"coord={snap.get('coord_state', 'UNKNOWN')}, "
            f"workers={snap.get('running_workers_count', 0)}/{len(snap.get('workers') or [])}",
        )
    rc, text = res
    if rc == 0:
        done = read_json(state["tdir"] / "DONE.json") or {}
        return "done", str(done.get("status") or "ok")
    if "stalled_or_permission_wait" in text:
        return "stalled", "stalled_or_permission_wait"
    if '"error_class": "budget_limit"' in text or "Error Class**: `budget_limit`" in text:
        return "budget_limit", "budget_limit"
    stopped = read_json(state["tdir"] / "STOPPED.json") or {}
    err_class = str(stopped.get("error_class") or "needs_attention")
    return "needs_attention", err_class


def _format_multi_wait_summary(
    task_ids: list[str],
    states: dict[str, dict[str, Any]],
    results: dict[str, tuple[int, str]],
    *,
    timed_out: bool = False,
) -> str:
    ok_count = sum(1 for rc, _ in results.values() if rc == 0)
    if timed_out:
        heading = f"## Multi-Task Wait Timed Out ({len(results)}/{len(task_ids)} finished, {ok_count} ok)"
    else:
        heading = f"## Multi-Task Wait Summary ({ok_count}/{len(task_ids)} ok)"
    lines = [
        heading,
        "",
        "| Task ID | Title | Target | Outcome | Detail |",
        "| --- | --- | --- | --- | --- |",
    ]
    for tid in task_ids:
        st = states[tid]
        meta = st["meta"]
        outcome, detail = _task_outcome_label(st, results.get(tid))
        safe_title = str(meta.get("title") or "").replace("|", "\\|")
        lines.append(
            f"| `{tid}` | {safe_title} | `{st['exec_target']}` | `{outcome}` | `{detail}` |"
        )
    for tid in task_ids:
        lines.extend(["", "---", ""])
        if tid in results:
            lines.append(results[tid][1])
        else:
            st = states[tid]
            if st["is_remote"]:
                err = st.get("last_error")
                extra = f"\n- Last SSH poll error: {err}" if err else ""
                lines.append(
                    f"## Remote Task Wait Timed Out: {st['meta']['title']} (`{tid}`)\n"
                    f"- **Target**: `{st['exec_target']}` | Remote PID `{st['meta'].get('remote_pid')}` is still running.{extra}\n"
                    f"- Re-run `wait {tid}` to keep watching."
                )
            else:
                lines.append(_format_timeout_local(st["meta"], st.get("last_snap") or {}))
    return "\n".join(lines)


def cmd_wait(args: argparse.Namespace) -> int:
    task_ids = list(dict.fromkeys(args.task_ids))
    poll = max(1.0, float(args.poll))
    timeout = float(args.timeout)
    stall_timeout = float(args.stall_timeout)

    try:
        budget_overrides = _build_cli_budget_override(
            max_runtime=args.max_runtime,
            max_tokens=args.max_tokens,
            max_compactions=args.max_compactions,
            budget_action=args.budget_action,
        )
    except ValueError as exc:
        print(
            json.dumps({"error": "invalid_budgets", "message": str(exc)}, indent=2, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2

    # Validate all requested tasks and their budgets up front
    loaded: list[tuple[str, Path, dict[str, Any]]] = []
    loaded_budgets: dict[str, dict[str, Any]] = {}
    for tid in task_ids:
        tdir = tasks_dir() / tid
        meta = read_json(tdir / "meta.json")
        if not meta:
            print(f"Error: unknown task_id `{tid}`", file=sys.stderr)
            return 2
        try:
            loaded_budgets[tid] = _resolve_task_budgets_for_wait(
                meta, budget_overrides=budget_overrides
            )
        except ValueError as exc:
            print(
                json.dumps(
                    {"error": "invalid_budgets", "task_id": tid, "message": str(exc)},
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        loaded.append((tid, tdir, meta))

    first_meta = loaded[0][2]
    _maybe_register_coordinator(
        str(first_meta.get("project_key") or ""),
        str(first_meta.get("cwd") or os.getcwd()),
        str(first_meta.get("project_id") or ""),
    )

    # Single-task path: 100% backward-compatible behavior & output
    if len(loaded) == 1:
        tid, tdir, meta = loaded[0]
        exec_target = str(meta.get("execution_target") or "local")
        meta_cid = str(meta.get("conversation_id") or "").strip()
        queued_start = is_task_queued(meta)
        single_budgets = loaded_budgets[tid]
        if not queued_start and exec_target != "local" and not _has_budget_limit(single_budgets):
            stopped_existing = read_json(tdir / "STOPPED.json")
            if not meta_cid and stopped_existing is not None:
                print(_format_queued_stopped_msg(meta, stopped_existing))
                _print_coordinator_health_hint()
                return 4
            if stopped_existing and stopped_existing.get("error_class") in _TERMINAL_STOPPED_CLASSES:
                print(_format_remote_stopped_msg(meta, stopped_existing))
                _print_coordinator_health_hint()
                return 4
            workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
            cfg, _ = load_project_config(workspace_root)
            target_cfg = get_target_config(cfg, exec_target)
            rc, text = wait_remote_task(
                meta,
                target_cfg,
                tdir,
                poll=poll,
                timeout=timeout,
                pull_artifacts=not bool(args.no_pull),
            )
            print(text)
            _print_coordinator_health_hint()
            return rc

        target_cfg_single = None
        if not queued_start and exec_target != "local" and meta_cid:
            stopped_existing = read_json(tdir / "STOPPED.json")
            if stopped_existing and stopped_existing.get("error_class") in _TERMINAL_STOPPED_CLASSES:
                print(_format_remote_stopped_msg(meta, stopped_existing))
                _print_coordinator_health_hint()
                return 4
            workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
            cfg, _ = load_project_config(workspace_root)
            target_cfg_single = get_target_config(cfg, exec_target)

        idle_grace = (
            float(args.idle_grace)
            if args.idle_grace is not None
            else (90.0 if meta.get("mode") == "swarm" else 30.0)
        )
        state: dict[str, Any] = {
            "task_id": tid,
            "tdir": tdir,
            "meta": meta,
            "cid": str(meta.get("conversation_id") or ""),
            "is_remote": exec_target != "local",
            "exec_target": exec_target,
            "target_cfg": target_cfg_single,
            "idle_grace": idle_grace,
            "idle_grace_override": args.idle_grace,
            "all_idle_since": None,
            "last_snap": {},
            "next_poll_ts": 0.0,
            "last_error": "",
            "token_cache": {},
        }
        t_start = time.time()
        while True:
            if is_task_queued(state["meta"]):
                qrc, qtext = _check_queued_task_step(state)
                if qrc is not None:
                    print(qtext)
                    _print_coordinator_health_hint()
                    return qrc
                if qtext != "transitioned":
                    if (time.time() - t_start) >= timeout:
                        print(_format_timeout_local(state["meta"], state.get("last_snap") or {}))
                        return 5
                    time.sleep(poll)
                    continue
            if state["is_remote"]:
                if not state["cid"] and (state["tdir"] / "STOPPED.json").exists():
                    print(_format_queued_stopped_msg(state["meta"], read_json(state["tdir"] / "STOPPED.json") or {}))
                    _print_coordinator_health_hint()
                    return 4
                now = time.time()
                if now >= state["next_poll_ts"]:
                    rc, text = _poll_remote_once(
                        state["tdir"],
                        state["meta"],
                        state["target_cfg"],
                        pull_artifacts=not bool(args.no_pull),
                        budget_overrides=budget_overrides,
                        state=state,
                    )
                    state["next_poll_ts"] = now + max(3.0, poll)
                    if rc is not None:
                        stream = sys.stderr if rc == 2 else sys.stdout
                        print(text, file=stream)
                        if rc != 2:
                            _print_coordinator_health_hint()
                        return rc
                    state["last_error"] = text
            else:
                rc, text = _check_local_task_step(
                    state,
                    stall_timeout=stall_timeout,
                    no_archive=bool(args.no_archive),
                    archive_wait=float(args.archive_wait),
                    budget_overrides=budget_overrides,
                )
                if rc is not None:
                    stream = sys.stderr if rc == 2 else sys.stdout
                    print(text, file=stream)
                    if rc != 2:
                        _print_coordinator_health_hint()
                    return rc
            if (time.time() - t_start) >= timeout:
                if state["is_remote"]:
                    err = state.get("last_error")
                    extra = f"\n- Last SSH poll error: {err}" if err else ""
                    print(
                        f"## Remote Task Wait Timed Out: {state['meta']['title']} (`{tid}`)\n"
                        f"- **Target**: `{state['exec_target']}` | Remote PID `{state['meta'].get('remote_pid')}` is still running.{extra}\n"
                        f"- Re-run `wait {tid}` to keep watching."
                    )
                else:
                    print(_format_timeout_local(state["meta"], state.get("last_snap") or {}))
                return 5
            time.sleep(poll)

    # Multi-task wait loop (unified across local and remote tasks)
    states: dict[str, dict[str, Any]] = {}
    for tid, tdir, meta in loaded:
        exec_target = str(meta.get("execution_target") or "local")
        meta_cid = str(meta.get("conversation_id") or "").strip()
        is_remote = exec_target != "local"
        target_cfg = None
        if is_remote and not is_task_queued(meta) and meta_cid:
            workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
            cfg, _ = load_project_config(workspace_root)
            target_cfg = get_target_config(cfg, exec_target)
        idle_grace = (
            float(args.idle_grace)
            if args.idle_grace is not None
            else (90.0 if meta.get("mode") == "swarm" else 30.0)
        )
        states[tid] = {
            "task_id": tid,
            "tdir": tdir,
            "meta": meta,
            "cid": meta_cid,
            "is_remote": is_remote,
            "exec_target": exec_target,
            "target_cfg": target_cfg,
            "idle_grace": idle_grace,
            "idle_grace_override": args.idle_grace,
            "all_idle_since": None,
            "last_snap": {},
            "next_poll_ts": 0.0,
            "last_error": "",
            "token_cache": {},
        }

    results: dict[str, tuple[int, str]] = {}
    t_start = time.time()
    while True:
        now = time.time()
        for tid in task_ids:
            if tid in results:
                continue
            st = states[tid]
            if is_task_queued(st["meta"]):
                qrc, qtext = _check_queued_task_step(st)
                if qrc is not None:
                    rc, text = qrc, qtext
                elif qtext != "transitioned":
                    continue
                else:
                    if st["is_remote"]:
                        rc, text = _poll_remote_once(
                            st["tdir"],
                            st["meta"],
                            st["target_cfg"],
                            pull_artifacts=not bool(args.no_pull),
                            budget_overrides=budget_overrides,
                            state=st,
                        )
                        st["next_poll_ts"] = now + max(3.0, poll)
                        if rc is None:
                            st["last_error"] = text
                            continue
                        st["last_error"] = ""
                    else:
                        rc, text = _check_local_task_step(
                            st,
                            stall_timeout=stall_timeout,
                            no_archive=bool(args.no_archive),
                            archive_wait=float(args.archive_wait),
                            budget_overrides=budget_overrides,
                        )
                        if rc is None:
                            continue
            elif st["is_remote"]:
                if not st["cid"] and (st["tdir"] / "STOPPED.json").exists():
                    rc, text = 4, _format_queued_stopped_msg(st["meta"], read_json(st["tdir"] / "STOPPED.json") or {})
                else:
                    if now < st["next_poll_ts"]:
                        continue
                    rc, text = _poll_remote_once(
                        st["tdir"],
                        st["meta"],
                        st["target_cfg"],
                        pull_artifacts=not bool(args.no_pull),
                        budget_overrides=budget_overrides,
                        state=st,
                    )
                    st["next_poll_ts"] = now + max(3.0, poll)
                    if rc is None:
                        st["last_error"] = text
                        continue
                    st["last_error"] = ""
            else:
                rc, text = _check_local_task_step(
                    st,
                    stall_timeout=stall_timeout,
                    no_archive=bool(args.no_archive),
                    archive_wait=float(args.archive_wait),
                    budget_overrides=budget_overrides,
                )
                if rc is None:
                    continue

            if rc == 2:
                print(text, file=sys.stderr)
                return 2
            results[tid] = (rc, text)
            if args.any:
                print(text)
                pending = [t for t in task_ids if t not in results]
                if pending:
                    for pt in pending:
                        pst = states[pt]
                        if pst["is_remote"] or pst.get("last_snap"):
                            continue
                        if (pst["tdir"] / "DONE.json").exists():
                            done_sib = read_json(pst["tdir"] / "DONE.json") or {}
                            pst["sib_state"] = f"done:{done_sib.get('status') or 'ok'}"
                        elif (pst["tdir"] / "STOPPED.json").exists():
                            stop_sib = read_json(pst["tdir"] / "STOPPED.json") or {}
                            pst["sib_state"] = f"stopped:{stop_sib.get('error_class') or 'stopped'}"
                        elif is_task_queued(pst["meta"]):
                            pst["sib_state"] = format_queued_state(pst["meta"])
                        elif pst["cid"]:
                            pst["last_snap"] = live_conversation_snapshot(pst["cid"])
                    sibling_line = ", ".join(_pending_task_summary(states[t]) for t in pending)
                    print(f"\n> [Swarmer Multi-Wait --any] Still running ({len(pending)}): {sibling_line}")
                _print_coordinator_health_hint()
                return rc

        if len(results) == len(task_ids):
            print(_format_multi_wait_summary(task_ids, states, results, timed_out=False))
            _print_coordinator_health_hint()
            return 0 if all(rc == 0 for rc, _ in results.values()) else 4

        if (time.time() - t_start) >= timeout:
            print(_format_multi_wait_summary(task_ids, states, results, timed_out=True))
            return 5

        time.sleep(poll)


def _format_needs_attention(
    meta: dict[str, Any], snap: dict[str, Any], stopped: dict[str, Any] | None
) -> str:
    cid = str(meta.get("conversation_id") or "").strip()
    workers = snap.get("workers") or []
    tr = summarize_transcript(cid) if cid else {}
    tokens = collect_total_tokens(cid, workers) if cid else {}
    elapsed = round(time.time() - float(meta.get("created_ts", time.time())), 1)
    reason = (stopped or {}).get("reason") or "all_agents_idle_without_complete"
    err_class = (stopped or {}).get("error_class") or classify_failure(
        reason,
        (stopped or {}).get("error", ""),
        (stopped or {}).get("last_assistant_text") or tr.get("last_assistant_text", ""),
        tr.get("recent_errors"),
    )[0]
    if err_class in {"dependency_failed", "dependency_merge_failed"} or not cid:
        return _format_queued_stopped_msg(meta, stopped or {"reason": reason, "error_class": err_class})
    last_msg = (stopped or {}).get("last_assistant_text") or tr.get("last_assistant_text") or ""
    if len(last_msg) > 1200:
        last_msg = last_msg[:1200] + "\n...[truncated]"
    script_path = Path(__file__).resolve()
    resume_flag = " --reuse-worktree" if meta.get("worktree_path") else ""
    lines = [
        f"## Task Needs Attention: {meta['title']} (`{meta['task_id']}`)",
        f"- **Status**: `needs_attention` | **Error Class**: `{err_class}` (`{reason}`) | **Duration**: {elapsed}s",
        f"- **Session**: [[Swarmer] {meta['title']}](conversation://{cid})",
        f"- **Coordinator**: `{snap['coord_state']}` | **Workers**: {len(workers)}",
        f"- **Tokens**: in={tokens['total_input_tokens']:,}, "
        f"cache={tokens['total_cache_read_tokens']:,}, out={tokens['total_output_tokens']:,}, "
        f"compactions={tokens['total_compactions']}, peak_ctx={tokens['max_context_tokens']:,}",
    ]
    if err_class == "stalled_or_permission_wait":
        age_s = (stopped or {}).get("last_activity_age_s")
        thresh_s = (stopped or {}).get("stall_timeout_s")
        if age_s is not None and thresh_s is not None:
            lines.append(
                f"- **Last Activity**: {float(age_s):.1f}s ago (stall threshold: {float(thresh_s):g}s)"
            )
        lines.append(
            f'- **Action**: Session is still running (NOT cancelled or archived). '
            f'Open the session link to inspect/approve any pending prompt, or run '
            f'`python3 "{script_path}" cancel {meta["task_id"]}`.'
        )
    lines.append(f'- **Clean Resume**: `python3 "{script_path}" resume {meta["task_id"]}{resume_flag}`')
    if (stopped or {}).get("error"):
        lines.append(f"- **Error**: `{stopped['error']}`")
    if err_class == "quota_429":
        lines.append(
            f"- **Cooldown**: Shared 429 cooldown recorded for `{meta.get('model')}`. "
            "Resume with `--fallback-model neon-xhigh` or wait for cooldown expiry."
        )
    if last_msg:
        lines.extend(["", "### Last Message From Child Session", last_msg])
    elif err_class == "stalled_or_permission_wait":
        lines.append(
            "\nSession is still running with no recent activity or transcript progress. "
            "It may be stalled or waiting for permission/input — inspect via the session link above."
        )
    else:
        lines.append(
            "\nChild session went idle before calling `complete`. "
            "It may be waiting for user permission/input — open the session link to inspect."
        )
    return "\n".join(lines)


def _print_needs_attention(
    meta: dict[str, Any], snap: dict[str, Any], stopped: dict[str, Any] | None
) -> None:
    print(_format_needs_attention(meta, snap, stopped))


def _cancel_task_impl(
    task_id: str,
    *,
    reason: str = "",
    keep_open: bool = False,
    force: bool = False,
    error_class: str = "cancelled",
    extra_stopped: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    tdir = tasks_dir() / task_id
    meta = read_json(tdir / "meta.json")
    if not meta:
        return 2, {
            "ok": False,
            "error": "unknown_task_id",
            "message": f"unknown task_id `{task_id}`",
        }

    eff_reason = (reason or "").strip() or "cancelled via swarmer.py cancel"
    stopped_reason = "user_cancelled" if error_class == "cancelled" else eff_reason

    def _build_stopped(ts: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "reason": stopped_reason,
            "error_class": error_class,
            "error": eff_reason,
            "stopped_at": ts,
        }
        if extra_stopped:
            payload.update(extra_stopped)
        return payload

    exec_target = str(meta.get("execution_target") or "local")
    my_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    done_path = tdir / "DONE.json"
    cid = str(meta.get("conversation_id") or "").strip()

    if is_task_queued(meta) or not cid:
        if done_path.exists() and not force:
            return 7, {
                "ok": False,
                "error": "task_already_done",
                "message": f"Task `{task_id}` already has DONE.json. Pass --force to cancel anyway.",
            }
        was_queued = is_task_queued(meta)
        ts = now_iso()
        # Write STOPPED.json FIRST so any racing watcher sees it before launching.
        atomic_write_json(tdir / "STOPPED.json", _build_stopped(ts))
        latest_meta = read_json(tdir / "meta.json") or meta
        latest_cid = str(latest_meta.get("conversation_id") or "").strip()
        if latest_cid:
            # Watcher launched the session right before STOPPED.json landed; fall through to cancel it.
            meta = latest_meta
            cid = latest_cid
            exec_target = str(latest_meta.get("execution_target") or exec_target)
        else:
            watcher_pid = int(latest_meta.get("watcher_pid") or meta.get("watcher_pid") or 0)
            watcher_signaled = False
            if watcher_pid > 0 and is_pid_alive(watcher_pid):
                try:
                    os.kill(watcher_pid, signal.SIGTERM)
                    watcher_signaled = True
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            latest_meta["state"] = "cancelled" if error_class == "cancelled" else "stopped"
            latest_meta["cancelled_at"] = ts
            latest_meta["cancel_reason"] = eff_reason
            latest_meta["archive_pending"] = False
            atomic_write_json(tdir / "meta.json", latest_meta)
            return 0, {
                "ok": True,
                "task_id": task_id,
                "execution_target": exec_target,
                "queued": was_queued,
                "conversation_id": "",
                "watcher_pid": watcher_pid or None,
                "watcher_signaled": watcher_signaled,
                "cancelled_at": ts,
                "reason": eff_reason,
                "archived_targets": [],
                "coordinator_archived": False,
                "coordinator_unarchived": False,
                "rpc_errors": [],
            }

    if exec_target != "local":
        if done_path.exists() and not force:
            return 7, {
                "ok": False,
                "error": "task_already_done",
                "message": f"Task `{task_id}` already has DONE.json. Pass --force to cancel anyway.",
            }
        workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
        _maybe_register_coordinator(
            str(meta.get("project_key") or project_key(meta.get("project_id"), str(workspace_root))),
            str(workspace_root),
            str(meta.get("project_id") or ""),
        )
        cfg, _ = load_project_config(workspace_root)
        target_cfg = get_target_config(cfg, exec_target)
        rres = cancel_remote_task(meta, target_cfg, reason=eff_reason)
        if not rres.get("ok"):
            return 7, {
                "ok": False,
                "task_id": task_id,
                "execution_target": exec_target,
                "error": rres.get("error") or "remote_cancel_failed",
                "remote": rres,
            }
        ts = now_iso()
        latest_meta = read_json(tdir / "meta.json") or meta
        merged_bw = _merge_budget_warnings(
            meta.get("budget_warnings"), latest_meta.get("budget_warnings")
        )
        if merged_bw or isinstance(latest_meta.get("budget_warnings"), list):
            latest_meta["budget_warnings"] = merged_bw
        latest_meta["cancelled_at"] = ts
        latest_meta["cancel_reason"] = eff_reason
        atomic_write_json(tdir / "meta.json", latest_meta)
        atomic_write_json(tdir / "STOPPED.json", _build_stopped(ts))
        return 0, {
            "ok": True,
            "task_id": task_id,
            "execution_target": exec_target,
            "cancelled_at": ts,
            "reason": eff_reason,
            "remote": rres,
        }

    if my_cid and cid and my_cid == cid and not force:
        return 2, {
            "ok": False,
            "error": "caller_self_cancel_blocked",
            "message": (
                f"Refusing to cancel caller's own session (`{my_cid}`). Pass --force to override."
            ),
        }

    if done_path.exists() and not force:
        return 7, {
            "ok": False,
            "error": "task_already_done",
            "message": f"Task `{task_id}` already has DONE.json. Pass --force to cancel anyway.",
        }

    snap = (
        live_conversation_snapshot(cid)
        if cid
        else {
            "coord_state": "UNKNOWN",
            "workers": [],
            "running_workers_count": 0,
            "any_running": False,
            "error": "missing_conversation_id",
        }
    )
    if snap.get("error"):
        err_msg = str(snap["error"])
        return 1, {
            "ok": False,
            "task_id": task_id,
            "execution_target": "local",
            "conversation_id": cid,
            "error": f"rpc_error:{err_msg}",
            "rpc_errors": [{"conversation_id": cid, "action": "snapshot", "error": err_msg}],
        }

    workers = snap.get("workers") or []
    worker_ids = [str(w.get("id") or "").strip() for w in workers if w.get("id")]

    if my_cid and my_cid in worker_ids and not force:
        return 2, {
            "ok": False,
            "error": "caller_self_cancel_blocked",
            "message": (
                f"Refusing to cancel caller's own session (`{my_cid}`). Pass --force to override."
            ),
        }

    cancel_cwd = Path(meta.get("cwd") or os.getcwd()).resolve()
    _maybe_register_coordinator(
        str(meta.get("project_key") or project_key(meta.get("project_id"), str(cancel_cwd))),
        str(cancel_cwd),
        str(meta.get("project_id") or ""),
    )

    targets: list[str] = [
        str(w["id"])
        for w in workers
        if w.get("id") and w.get("runState") == "RUN_STATE_RUNNING"
    ]
    coord_is_running = snap.get("coord_state") == "RUN_STATE_RUNNING"
    if cid and (coord_is_running or not keep_open) and cid not in targets:
        targets.append(cid)

    archived_targets: list[str] = []
    rpc_errors: list[dict[str, Any]] = []
    for tid in targets:
        try:
            conversation_rpc(
                "UpdateConversation",
                {"conversationId": tid, "annotations": {"archived": True}},
            )
            archived_targets.append(tid)
        except Exception as exc:  # noqa: BLE001
            rpc_errors.append({"conversation_id": tid, "action": "archive", "error": str(exc)})

    coord_archived = cid in archived_targets
    coord_unarchived = False
    if keep_open and coord_archived:
        t0 = time.time()
        coord_state = snap.get("coord_state")
        check_err: str | None = None
        while True:
            check = live_conversation_snapshot(cid)
            check_err = check.get("error")
            coord_state = check.get("coord_state")
            if check_err or coord_state != "RUN_STATE_RUNNING":
                break
            if (time.time() - t0) >= 5.0:
                break
            time.sleep(0.5)
        if not check_err and coord_state != "RUN_STATE_RUNNING":
            try:
                conversation_rpc(
                    "UpdateConversation",
                    {"conversationId": cid, "annotations": {"archived": False}},
                )
                coord_unarchived = True
                coord_archived = False
            except Exception as exc:  # noqa: BLE001
                rpc_errors.append({"conversation_id": cid, "action": "unarchive", "error": str(exc)})

    archive_errors = [e for e in rpc_errors if e.get("action") == "archive"]
    if archive_errors:
        return 1, {
            "ok": False,
            "task_id": task_id,
            "execution_target": "local",
            "conversation_id": cid,
            "error": "archive_rpc_failed",
            "archived_targets": archived_targets,
            "coordinator_archived": coord_archived,
            "coordinator_unarchived": coord_unarchived,
            "rpc_errors": rpc_errors,
        }

    ts = now_iso()
    latest_meta = read_json(tdir / "meta.json") or meta
    merged_bw = _merge_budget_warnings(
        meta.get("budget_warnings"), latest_meta.get("budget_warnings")
    )
    if merged_bw or isinstance(latest_meta.get("budget_warnings"), list):
        latest_meta["budget_warnings"] = merged_bw
    latest_meta["cancelled_at"] = ts
    latest_meta["cancel_reason"] = eff_reason
    latest_meta["archive_pending"] = False
    if coord_archived:
        latest_meta["archived_at"] = ts
    elif coord_unarchived:
        latest_meta.pop("archived_at", None)
    atomic_write_json(tdir / "meta.json", latest_meta)
    atomic_write_json(tdir / "STOPPED.json", _build_stopped(ts))

    out = {
        "ok": len(rpc_errors) == 0,
        "task_id": task_id,
        "execution_target": "local",
        "conversation_id": cid,
        "cancelled_at": ts,
        "reason": eff_reason,
        "archived_targets": archived_targets,
        "coordinator_archived": coord_archived,
        "coordinator_unarchived": coord_unarchived,
        "rpc_errors": rpc_errors,
    }
    return (0 if not rpc_errors else 1), out


def cmd_cancel(args: argparse.Namespace) -> int:
    rc, payload = _cancel_task_impl(
        args.task_id,
        reason=args.reason or "",
        keep_open=bool(args.keep_open),
        force=bool(args.force),
    )
    stream = sys.stdout if rc == 0 else sys.stderr
    print(json.dumps(payload, indent=2, ensure_ascii=False), file=stream)
    return rc


def cmd_merge(args: argparse.Namespace) -> int:
    tdir = tasks_dir() / args.task_id
    meta = read_json(tdir / "meta.json")
    if not meta:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 2,
                    "error": "unknown_task_id",
                    "message": f"unknown task_id `{args.task_id}`",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    if not meta.get("worktree_branch") or not meta.get("git_repo_root"):
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 2,
                    "error": "missing_worktree_metadata",
                    "message": f"Task `{args.task_id}` is missing `worktree_branch` or `git_repo_root`.",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    done_path = tdir / "DONE.json"
    done_obj = read_json(done_path)
    if not args.force and (done_obj is None or done_obj.get("status") != "ok"):
        status_desc = done_obj.get("status") if isinstance(done_obj, dict) else "missing"
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 7,
                    "error": "task_not_completed_ok",
                    "message": (
                        f"Task `{args.task_id}` requires DONE.json with status=\"ok\" before merge "
                        f"(got: {status_desc}). Pass --force to override."
                    ),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 7

    workspace_root = Path(meta.get("cwd") or meta.get("git_repo_root") or os.getcwd()).resolve()
    _maybe_register_coordinator(
        str(meta.get("project_key") or project_key(meta.get("project_id"), str(workspace_root))),
        str(workspace_root),
        str(meta.get("project_id") or ""),
    )
    cfg, _ = load_project_config(workspace_root)
    res = merge_worktree(
        meta,
        cfg,
        ff_only=bool(args.ff_only),
        squash=bool(args.squash),
        no_cleanup=bool(args.no_cleanup),
        dry_run=bool(args.dry_run),
        force=bool(args.force),
    )

    if res.get("ok") and not args.dry_run:
        meta_dirty = False
        if res.get("merged"):
            merged_at = res.get("merged_at") or now_iso()
            merged_commit = res.get("merged_commit") or ""
            meta["merged_at"] = merged_at
            meta["merged_commit"] = merged_commit
            meta_dirty = True
            if done_obj is not None:
                done_obj["merged_at"] = merged_at
                done_obj["merged_commit"] = merged_commit
                atomic_write_json(done_path, done_obj)
        if (res.get("cleanup_result") or {}).get("action") == "removed":
            meta["worktree_cleaned_at"] = now_iso()
            meta_dirty = True
        if meta_dirty:
            atomic_write_json(tdir / "meta.json", meta)

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return int(res.get("exit_code", 0 if res.get("ok") else 7))


def _print_coordinator_health_hint() -> None:
    my_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if not my_cid:
        return
    tr = summarize_transcript(my_cid)
    ctx = tr.get("last_context_tokens", 0)
    if ctx >= CONTEXT_WARN_TOKENS:
        print(
            f"\n> [Swarmer Context Health] Mega-Coordinator context is at ~{ctx:,} tokens "
            f"(threshold {CONTEXT_WARN_TOKENS:,}, compactions={tr.get('compaction_count', 0)}). "
            "Consider suggesting `/compact` to the user soon."
        )


def cmd_cleanup(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    cfg, _ = load_project_config(repo_root)
    pkey = project_key(args.project_id, str(repo_root))

    candidates: list[tuple[Path, dict[str, Any]]] = []
    if args.task_id:
        tdir = tasks_dir() / args.task_id
        meta = read_json(tdir / "meta.json")
        if not meta:
            print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
            return 2
        candidates.append((tdir, meta))
    elif args.done:
        for tdir in sorted(tasks_dir().iterdir()):
            if not tdir.is_dir():
                continue
            if not ((tdir / "DONE.json").exists() or (tdir / "STOPPED.json").exists()):
                continue
            meta = read_json(tdir / "meta.json")
            if not meta or not meta.get("worktree_path"):
                continue
            if args.all_projects or meta.get("project_key") == pkey:
                candidates.append((tdir, meta))
    else:
        print("Error: pass <task_id> or --done.", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    removed_count = 0
    skipped_count = 0
    freed_bytes = 0

    for tdir, meta in candidates:
        # Never clean up a task that is still actively running
        cid = meta.get("conversation_id", "")
        if (
            meta.get("execution_target", "local") == "local"
            and cid
            and not (tdir / "DONE.json").exists()
            and not (tdir / "STOPPED.json").exists()
        ):
            snap = live_conversation_snapshot(cid)
            if snap["any_running"]:
                results.append({"task_id": meta["task_id"], "action": "skipped_running"})
                skipped_count += 1
                continue

        res = cleanup_worktree(meta, cfg, force=bool(args.force), dry_run=bool(args.dry_run))
        results.append(res)
        if res.get("action") == "removed":
            removed_count += 1
            freed_bytes += int(res.get("freed_bytes") or 0)
            meta["worktree_cleaned_at"] = now_iso()
            atomic_write_json(tdir / "meta.json", meta)
        elif res.get("action") != "already_clean":
            skipped_count += 1

    print(
        json.dumps(
            {
                "dry_run": bool(args.dry_run),
                "removed_count": removed_count,
                "skipped_count": skipped_count,
                "freed_bytes": freed_bytes,
                "freed_mb": round(freed_bytes / (1024 * 1024), 2),
                "results": results,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    cfg, _ = load_project_config(repo_root)
    proj_id, pkey = resolve_project_identity(args.project_id, str(repo_root))
    _maybe_register_coordinator(pkey, str(repo_root), proj_id)
    archive_policy = resolve_archive_policy(cfg)
    try:
        sweep_pending_archives(pkey, cfg)
    except Exception:  # noqa: BLE001
        pass
    items: list[dict[str, Any]] = []
    for tdir in sorted(tasks_dir().iterdir(), reverse=True):
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not meta:
            continue
        if not args.all_projects and meta.get("project_key") != pkey:
            continue
        done = read_json(tdir / "DONE.json")
        stopped = read_json(tdir / "STOPPED.json")
        exec_target = meta.get("execution_target", "local")
        error_class = None
        compactions = None
        max_ctx = None
        queued = is_task_queued(meta)
        if done:
            state = f"done:{done.get('status', 'ok')}"
            tok = done.get("tokens") or {}
            compactions = tok.get("total_compactions")
            max_ctx = tok.get("max_context_tokens")
        elif stopped:
            error_class = stopped.get("error_class") or stopped.get("reason", "unknown")
            state = f"stopped:{error_class}"
        elif queued:
            state = format_queued_state(meta)
        elif exec_target != "local":
            state = f"running_remote:{exec_target}"
        else:
            cid = str(meta.get("conversation_id") or "").strip()
            if not cid:
                state = str(meta.get("state") or "unknown")
            else:
                snap = live_conversation_snapshot(cid)
                if snap["any_running"]:
                    state = (
                        f"running (coord={snap['coord_state']}, "
                        f"workers={snap['running_workers_count']}/{len(snap['workers'])})"
                    )
                else:
                    state = f"idle_no_report (workers={len(snap['workers'])})"
        items.append(
            {
                "task_id": meta["task_id"],
                "title": meta["title"],
                "mode": meta["mode"],
                "access": meta["access"],
                "model": meta.get("model", ""),
                "execution_target": exec_target,
                "state": state,
                "error_class": error_class,
                "compactions": compactions,
                "max_context_tokens": max_ctx,
                "conversation_id": meta["conversation_id"],
                "link": (
                    f"[[Swarmer] {meta['title']}](conversation://{meta['conversation_id']})"
                    if exec_target == "local" and not queued and meta.get("conversation_id")
                    else None
                ),
                "worktree_branch": meta.get("worktree_branch") or None,
                "worktree_cleaned": bool(meta.get("worktree_cleaned_at")),
                "archived": bool(meta.get("archived_at")),
                "budgets": meta.get("budgets"),
                "budget_warnings": meta.get("budget_warnings") if isinstance(meta.get("budget_warnings"), list) else [],
                "created_at": meta.get("created_at"),
            }
        )
        if len(items) >= args.limit:
            break

    my_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    my_tr = summarize_transcript(my_cid) if my_cid else {}
    my_ctx = my_tr.get("last_context_tokens", 0)
    invs = read_invariants(pkey)
    hygiene_full = collect_worktree_hygiene(
        project_id=args.project_id,
        cwd=repo_root,
        all_projects=bool(args.all_projects),
    )
    worktree_hygiene = {
        "uncleaned_count": hygiene_full["uncleaned_count"],
        "uncleaned_mb": hygiene_full["uncleaned_mb"],
        "warning": hygiene_full["warning"],
    }
    out: dict[str, Any] = {
        "project_key": pkey,
        "coordinator_context_tokens": my_ctx,
        "coordinator_compactions": my_tr.get("compaction_count", 0),
        "coordinator_context_warning": my_ctx >= CONTEXT_WARN_TOKENS,
        "auto_archive_policy": archive_policy,
        "invariants_file": str(invariants_path(pkey)),
        "invariants_count": len(invs),
        "memory_file": str(memory_path(pkey)),
        "memory_exists": memory_path(pkey).exists(),
        "active_cooldowns": list_active_cooldowns(),
        "worktree_hygiene": worktree_hygiene,
        "tasks": items,
    }
    if args.all_targets:
        out["targets"] = probe_all_targets(cfg, repo_root)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_targets(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    cfg, cfg_dir = load_project_config(repo_root)
    if args.target:
        tcfg = get_target_config(cfg, args.target)
        res = [probe_target(args.target, tcfg, repo_root)]
    else:
        res = probe_all_targets(cfg, repo_root)
    print(
        json.dumps(
            {
                "config_dir": str(cfg_dir) if cfg_dir else None,
                "targets_count": len(res),
                "targets": res,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_targets_sync(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    cfg, _ = load_project_config(repo_root)
    tcfg = get_target_config(cfg, args.target_name)
    files: list[str] | None = None
    if args.files is not None:
        files = [f.strip() for f in args.files.split(",") if f.strip()]
    result = sync_target_files(
        tcfg,
        repo_root,
        files=files,
        dry_run=bool(args.dry_run),
        target_name=args.target_name,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def cmd_inspect(args: argparse.Namespace) -> int:
    tdir = tasks_dir() / args.task_id
    meta = read_json(tdir / "meta.json")
    if not meta:
        print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
        return 2
    cid = str(meta.get("conversation_id") or "")
    exec_target = meta.get("execution_target", "local")
    done = read_json(tdir / "DONE.json")
    stopped = read_json(tdir / "STOPPED.json")
    if is_task_queued(meta) and not done and not stopped:
        wpid = int(meta.get("watcher_pid") or 0)
        snap = {
            "state": "queued",
            "depends_on": list(meta.get("depends_on") or []),
            "watcher_pid": wpid,
            "watcher_alive": is_pid_alive(wpid) if wpid > 0 else False,
        }
        tr = {"last_assistant_text": ""}
        tokens = {}
        link = None
    elif exec_target == "local" and cid:
        snap = live_conversation_snapshot(cid)
        bg_info = _collect_active_background_info(cid, snap["workers"])
        if bg_info["tasks"]:
            snap["active_background_tasks"] = bg_info["tasks"]
        tr = summarize_transcript(cid)
        tokens = collect_total_tokens(cid, snap["workers"])
        link = f"[[Swarmer] {meta['title']}](conversation://{cid})"
    elif not cid:
        fallback_state = (
            "stopped"
            if stopped
            else ("done" if done else str(meta.get("state") or "unknown"))
        )
        snap = {
            "state": fallback_state,
            "execution_target": exec_target,
            "depends_on": list(meta.get("depends_on") or []),
        }
        tr = {"last_assistant_text": ""}
        tokens = {}
        link = None
    else:
        snap = {
            "execution_target": exec_target,
            "remote_pid": meta.get("remote_pid"),
            "remote_task_dir": meta.get("remote_task_dir"),
        }
        if done is None and stopped is None:
            try:
                workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
                cfg, _ = load_project_config(workspace_root)
                target_cfg = get_target_config(cfg, exec_target)
                polled = poll_remote_task(meta, target_cfg)
                snap["running"] = bool(polled.get("running"))
                snap["done"] = bool(polled.get("done"))
                snap["log_tail"] = str(polled.get("log_tail") or "")
                if polled.get("remote_done") is not None:
                    snap["remote_done"] = polled.get("remote_done")
            except Exception as exc:  # noqa: BLE001
                snap["error"] = str(exc)
        tr = {"last_assistant_text": ""}
        tokens = {}
        link = None
    out = {
        "meta": meta,
        "link": link,
        "live": snap,
        "tokens": tokens,
        "budgets": meta.get("budgets"),
        "budget_warnings": meta.get("budget_warnings") if isinstance(meta.get("budget_warnings"), list) else [],
        "done": done,
        "stopped": stopped,
        "last_assistant_text": tr["last_assistant_text"][:1500],
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    digest = build_bootstrap_digest(
        cwd=args.cwd,
        project_id=args.project_id,
        limit=args.limit,
        as_json=bool(args.json),
    )
    proj_id, _ = resolve_project_identity(args.project_id, str(digest.get("cwd") or os.getcwd()))
    _maybe_register_coordinator(
        str(digest.get("project_key") or ""),
        str(digest.get("cwd") or ""),
        proj_id,
    )
    if args.json:
        print(json.dumps(digest, indent=2, ensure_ascii=False))
    else:
        print(digest["markdown"], end="")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    result = detect_init_config(
        cwd=args.cwd,
        with_gate=bool(args.with_gate),
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(result.get("exit_code", 0 if result.get("ok") else 1))


def cmd_doctor(args: argparse.Namespace) -> int:
    def _rpc_check() -> dict[str, Any]:
        return conversation_rpc("ListConversations", {"pageSize": 1}, timeout=10)

    result = run_doctor(
        plugin_root(),
        cwd=args.cwd,
        all_targets=bool(args.all_targets),
        probe_target_fn=probe_target,
        rpc_check_fn=_rpc_check,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("healthy") else 1


def cmd_stats(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    proj_id, pkey = resolve_project_identity(args.project_id, str(repo_root))
    _maybe_register_coordinator(pkey, str(repo_root), proj_id)
    result = compute_stats(
        cwd=args.cwd,
        project_id=args.project_id,
        days=args.days,
        all_projects=bool(args.all_projects),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    proj_id, pkey = resolve_project_identity(args.project_id, str(repo_root))
    _maybe_register_coordinator(pkey, str(repo_root), proj_id)
    mpath = memory_path(pkey)
    ipath = invariants_path(pkey)
    if args.mem_action == "show":
        sections: list[str] = []
        if ipath.exists():
            sections.append(ipath.read_text(encoding="utf-8").strip())
        if mpath.exists():
            sections.append(mpath.read_text(encoding="utf-8").strip())
        if not sections:
            print("(no pinned invariants or rolling project memory recorded yet)")
        else:
            print("\n\n---\n\n".join(sections))
        return 0
    if args.mem_action == "add":
        if not args.note.strip():
            print("Error: provide a note to add.", file=sys.stderr)
            return 2
        append_memory_entry(pkey, f"- [{now_iso()[:10]}] {args.note.strip()}")
        print(json.dumps({"updated": str(mpath)}))
        return 0
    if args.mem_action == "pin":
        added, path = pin_invariant(pkey, args.note)
        print(
            json.dumps(
                {
                    "pinned": added,
                    "duplicate": not added,
                    "invariants_file": str(path),
                    "total_invariants": len(read_invariants(pkey)),
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.mem_action == "unpin":
        removed = unpin_invariant(pkey, args.note)
        print(
            json.dumps(
                {
                    "removed_count": len(removed),
                    "removed": removed,
                    "remaining_invariants": len(read_invariants(pkey)),
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.mem_action == "clear":
        if mpath.exists():
            mpath.unlink()
        cleared_inv = False
        if args.include_invariants and ipath.exists():
            ipath.unlink()
            cleared_inv = True
        print(json.dumps({"cleared_memory": str(mpath), "cleared_invariants": cleared_inv}))
        return 0
    return 2


def cmd_cooldown(args: argparse.Namespace) -> int:
    if args.cd_action == "show":
        print(json.dumps({"active_cooldowns": list_active_cooldowns()}, indent=2))
        return 0
    if args.cd_action == "clear":
        model = resolve_model(args.model) if args.model else None
        cnt = clear_model_cooldown(model)
        print(json.dumps({"cleared_count": cnt, "model": model or "all"}))
        return 0
    return 2


def cmd_config(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    cfg, cfg_dir = load_project_config(repo_root)
    if args.cfg_action == "show":
        pol = resolve_archive_policy(cfg)
        mdef = resolve_model_defaults(cfg)
        bpol = resolve_auto_bootstrap_policy(cfg)
        ucfg = load_user_config()
        try:
            mode_pol = resolve_mode_policy(cfg)
        except ValueError as exc:
            print(
                json.dumps({"error": "invalid_mode_policy", "message": str(exc)}, indent=2, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
        try:
            bud = resolve_budget_policy(cfg, user_cfg=ucfg)
        except ValueError as exc:
            print(
                json.dumps({"error": "invalid_budgets", "message": str(exc)}, indent=2, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2

        proj_budgets = cfg.get("budgets") if isinstance(cfg.get("budgets"), dict) else {}

        def _budget_src(top_key: str, *budget_keys: str) -> str:
            for bk in budget_keys:
                if bk in proj_budgets and proj_budgets[bk] is not None:
                    return "project"
            if top_key in cfg and cfg[top_key] is not None:
                return "project"
            if top_key in ucfg and ucfg[top_key] is not None:
                return "user"
            return "default"

        print(
            json.dumps(
                {
                    "user_config_file": str(user_config_path()),
                    "project_config_file": str(cfg_dir / ".swarmer.json") if cfg_dir else None,
                    "effective": {
                        "auto_archive": pol["auto_archive"],
                        "auto_archive_on_resume": pol["auto_archive_on_resume"],
                        "auto_archive_keep_last": pol["auto_archive_keep_last"],
                        "auto_bootstrap_after_compact": bpol["auto_bootstrap_after_compact"],
                        "default_mode": mode_pol["default_mode"],
                        "enforce_swarm": mode_pol["enforce_swarm"],
                        "default_model": mdef["model"],
                        "default_fallback_model": mdef["fallback_model"],
                        "default_verifier_model": mdef["raw_verifier_model"],
                        "effective_verifier_model": mdef["verifier_model"],
                        "default_cross_verify": mdef["cross_verify"],
                        "default_max_runtime": bud["max_runtime"],
                        "default_max_tokens": bud["max_tokens"],
                        "default_max_compactions": bud["max_compactions"],
                        "default_budget_action": bud["action"],
                    },
                    "sources": {
                        **pol["sources"],
                        "auto_bootstrap_after_compact": bpol["source"],
                        "default_mode": mode_pol["sources"]["mode"],
                        "enforce_swarm": mode_pol["sources"]["enforce_swarm"],
                        "default_model": mdef["sources"]["model"],
                        "default_fallback_model": mdef["sources"]["fallback_model"],
                        "default_verifier_model": mdef["sources"]["verifier_model"],
                        "default_cross_verify": mdef["sources"]["cross_verify"],
                        "default_max_runtime": _budget_src("default_max_runtime", "max_runtime"),
                        "default_max_tokens": _budget_src("default_max_tokens", "max_tokens"),
                        "default_max_compactions": _budget_src("default_max_compactions", "max_compactions"),
                        "default_budget_action": _budget_src("default_budget_action", "action", "budget_action"),
                    },
                    "defaults": DEFAULT_USER_CONFIG,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    if args.cfg_action == "reset":
        p = user_config_path()
        p.unlink(missing_ok=True)
        print(json.dumps({"reset": True, "user_config_file": str(p)}))
        return 0
    if args.cfg_action == "set":
        key = (args.key or "").strip()
        raw_val = (args.value or "").strip()
        ucfg = load_user_config()
        if key == "auto_archive":
            val_low = raw_val.lower()
            if val_low not in VALID_AUTO_ARCHIVE_MODES:
                print(
                    f"Error: auto_archive must be one of {', '.join(VALID_AUTO_ARCHIVE_MODES)}.",
                    file=sys.stderr,
                )
                return 2
            ucfg["auto_archive"] = val_low
        elif key == "auto_archive_on_resume":
            low = raw_val.lower()
            if low in {"true", "1", "yes", "on"}:
                ucfg["auto_archive_on_resume"] = True
            elif low in {"false", "0", "no", "off"}:
                ucfg["auto_archive_on_resume"] = False
            else:
                print("Error: auto_archive_on_resume must be true or false.", file=sys.stderr)
                return 2
        elif key == "auto_archive_keep_last":
            if not raw_val.isdigit():
                print("Error: auto_archive_keep_last must be a non-negative integer.", file=sys.stderr)
                return 2
            ucfg["auto_archive_keep_last"] = int(raw_val)
        elif key == "auto_bootstrap_after_compact":
            low = raw_val.lower()
            if low in {"true", "1", "yes", "on"}:
                ucfg["auto_bootstrap_after_compact"] = True
            elif low in {"false", "0", "no", "off"}:
                ucfg["auto_bootstrap_after_compact"] = False
            else:
                print(
                    "Error: auto_bootstrap_after_compact must be a boolean (true/false/1/0/yes/no/on/off).",
                    file=sys.stderr,
                )
                return 2
        elif key == "default_mode":
            val_low = raw_val.lower()
            if val_low not in VALID_MODES:
                print(
                    f"Error: default_mode must be one of {', '.join(VALID_MODES)}.",
                    file=sys.stderr,
                )
                return 2
            ucfg["default_mode"] = val_low
        elif key == "enforce_swarm":
            low = raw_val.lower()
            if low in {"true", "1", "yes", "on"}:
                ucfg["enforce_swarm"] = True
            elif low in {"false", "0", "no", "off"}:
                ucfg["enforce_swarm"] = False
            else:
                print(
                    "Error: enforce_swarm must be a boolean (true/false/1/0/yes/no/on/off).",
                    file=sys.stderr,
                )
                return 2
        elif key == "default_model":
            if not raw_val:
                print("Error: default_model cannot be empty.", file=sys.stderr)
                return 2
            ucfg["default_model"] = resolve_model(raw_val)
        elif key in {"default_fallback_model", "default_verifier_model"}:
            if not raw_val or raw_val.lower() == "none":
                ucfg[key] = ""
            else:
                ucfg[key] = resolve_model(raw_val)
        elif key == "default_cross_verify":
            low = raw_val.lower()
            if low in {"true", "1", "yes", "on"}:
                ucfg["default_cross_verify"] = True
            elif low in {"false", "0", "no", "off"}:
                ucfg["default_cross_verify"] = False
            else:
                print("Error: default_cross_verify must be a boolean (true/false/1/0/yes/no/on/off).", file=sys.stderr)
                return 2
        elif key in {"default_max_runtime", "default_max_tokens", "default_max_compactions"}:
            if not re.fullmatch(r"[0-9]+", raw_val):
                print(f"Error: {key} must be a non-negative integer.", file=sys.stderr)
                return 2
            try:
                ucfg[key] = normalize_budget_int(raw_val, field_name=key)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
        elif key == "default_budget_action":
            try:
                ucfg[key] = normalize_budget_action(raw_val)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
        else:
            print(
                "Error: unknown config key. Supported keys: auto_archive, auto_archive_on_resume, "
                "auto_archive_keep_last, auto_bootstrap_after_compact, default_mode, enforce_swarm, "
                "default_model, default_fallback_model, default_verifier_model, default_cross_verify, "
                "default_max_runtime, default_max_tokens, default_max_compactions, "
                "default_budget_action.",
                file=sys.stderr,
            )
            return 2
        saved = save_user_config(ucfg)
        print(json.dumps({"updated": str(saved), "key": key, "value": ucfg[key]}, ensure_ascii=False))
        return 0
    return 2


def cmd_archive_when_idle(args: argparse.Namespace) -> int:
    tdir = tasks_dir() / args.task_id
    meta = read_json(tdir / "meta.json")
    if not meta:
        return 0
    safe_archive_task(tdir, meta, wait_idle_seconds=float(args.max_wait), poll=0.5)
    return 0


def cmd_chain_runner(args: argparse.Namespace) -> int:
    return int(
        run_chain_watcher(
            args.task_id,
            poll=float(args.poll),
            max_wait=float(args.max_wait),
            spawn_fn=_execute_spawn,
        )
    )


def _format_chain_budget_limit_output(
    chain_id: str,
    status_obj: dict[str, Any],
    eval_res: dict[str, Any],
    *,
    action: str,
    reason: str,
    cancelled_queued: list[str] | None = None,
    cancelled_running: list[str] | None = None,
) -> str:
    verb = "Paused" if action == "pause" else "Cancelled"
    payload: dict[str, Any] = {
        "error_class": "budget_limit",
        "reason": reason,
        "chain_id": chain_id,
        "action": action,
        "paused": action == "pause",
        "stopped": action == "cancel",
        "budget_status": eval_res,
    }
    if cancelled_queued is not None:
        payload["cancelled_queued"] = cancelled_queued
    if cancelled_running is not None:
        payload["cancelled_running"] = cancelled_running
    note = (
        "Running tasks were NOT cancelled or archived."
        if action == "pause"
        else "Queued steps were cancelled first, then running steps (transcripts preserved)."
    )
    return "\n".join(
        [
            format_chain_wait_report(status_obj),
            "",
            f"## Chain Budget Limit {verb}: `{chain_id}`",
            f"- **Error Class**: `budget_limit` | **Reason**: `{reason}`",
            f"- **Action**: {note}",
            "",
            "```json",
            json.dumps(payload, indent=2, ensure_ascii=False),
            "```",
        ]
    )


def _wait_for_chain_tasks(
    chain_id: str,
    *,
    poll: float = 2.0,
    timeout: float = 3600.0,
    stall_timeout: float = 600.0,
    no_archive: bool = False,
    no_pull: bool = False,
    archive_wait: float = 20.0,
    idle_grace: float | None = None,
) -> int:
    record = load_chain_record(chain_id)
    if not record:
        print(
            json.dumps(
                {"error": "unknown_chain_id", "message": f"unknown chain_id `{chain_id}`"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    poll_s = max(1.0, float(poll))
    timeout_s = float(timeout)
    stall_s = float(stall_timeout)

    step_task_ids: list[str] = []
    for step in record.get("steps") or []:
        if isinstance(step, dict) and step.get("task_id"):
            step_task_ids.append(str(step["task_id"]))
    task_ids = list(dict.fromkeys(step_task_ids))

    states: dict[str, dict[str, Any]] = {}
    results: dict[str, tuple[int, str]] = {}
    for tid in task_ids:
        tdir = tasks_dir() / tid
        meta = read_json(tdir / "meta.json")
        if not meta:
            results[tid] = (4, f"## Missing Task Metadata (`{tid}`)")
            continue
        exec_target = str(meta.get("execution_target") or "local")
        meta_cid = str(meta.get("conversation_id") or "").strip()
        is_remote = exec_target != "local"
        if not meta_cid and (tdir / "STOPPED.json").exists():
            results[tid] = (4, _format_queued_stopped_msg(meta, read_json(tdir / "STOPPED.json") or {}))
            continue
        target_cfg = None
        if is_remote and not is_task_queued(meta) and meta_cid:
            workspace_root = Path(meta.get("cwd") or os.getcwd()).resolve()
            cfg, _ = load_project_config(workspace_root)
            target_cfg = get_target_config(cfg, exec_target)
        eff_grace = (
            float(idle_grace)
            if idle_grace is not None
            else (90.0 if meta.get("mode") == "swarm" else 30.0)
        )
        states[tid] = {
            "task_id": tid,
            "tdir": tdir,
            "meta": meta,
            "cid": meta_cid,
            "is_remote": is_remote,
            "exec_target": exec_target,
            "target_cfg": target_cfg,
            "idle_grace": eff_grace,
            "idle_grace_override": idle_grace,
            "all_idle_since": None,
            "last_snap": {},
            "next_poll_ts": 0.0,
            "last_error": "",
            "token_cache": {},
        }

    chain_token_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
    t_start = time.time()
    while True:
        now = time.time()
        # Phase (a): collect already-terminal steps (DONE/STOPPED) and queued transitions first,
        # so finished chains never false-trigger budgets.
        for tid in task_ids:
            if tid in results:
                continue
            st = states[tid]
            if is_task_queued(st["meta"]):
                qrc, qtext = _check_queued_task_step(st)
                if qrc is not None:
                    results[tid] = (qrc, qtext)
                    continue
                if qtext != "transitioned":
                    continue
            tdir = st["tdir"]
            if (tdir / "DONE.json").exists():
                if st["is_remote"]:
                    rep = tdir / "report.md"
                    text = (
                        rep.read_text(encoding="utf-8").strip()
                        if rep.exists()
                        else (tdir / "DONE.json").read_text(encoding="utf-8").strip()
                    )
                else:
                    text = _finalize_done_local(
                        tdir, st["meta"], no_archive=bool(no_archive), archive_wait=float(archive_wait)
                    )
                results[tid] = (0, text)
            elif (tdir / "STOPPED.json").exists():
                stopped_obj = read_json(tdir / "STOPPED.json") or {}
                if not st["cid"]:
                    results[tid] = (4, _format_queued_stopped_msg(st["meta"], stopped_obj))
                elif st["is_remote"]:
                    results[tid] = (4, _format_remote_stopped_msg(st["meta"], stopped_obj))
                elif stopped_obj.get("error_class") in _TERMINAL_STOPPED_CLASSES:
                    snap_t = live_conversation_snapshot(st["cid"])
                    st["last_snap"] = snap_t
                    results[tid] = (4, _format_needs_attention(st["meta"], snap_t, stopped_obj))

        if len(results) == len(task_ids):
            status_obj = (
                build_chain_status(
                    chain_id,
                    live_snap_fn=live_conversation_snapshot,
                    token_cache=chain_token_cache,
                )
                or {}
            )
            print(format_chain_wait_report(status_obj))
            _print_coordinator_health_hint()
            all_ok = True
            for tid in task_ids:
                rc, _ = results[tid]
                if rc != 0:
                    all_ok = False
                    break
                done_obj = read_json(tasks_dir() / tid / "DONE.json") or {}
                if done_obj.get("status") != "ok":
                    all_ok = False
                    break
            return 0 if all_ok else 4

        # Phase (b): snapshot active local tasks once (reused in Phase c to avoid double RPC),
        # then enforce chain-level budgets BEFORE per-task checks so queued steps are cancelled
        # before running steps when a chain cancel budget is breached.
        tick_snaps: dict[str, dict[str, Any]] = {}
        workers_by_conv: dict[str, list[dict[str, Any]]] = {}
        for tid in task_ids:
            if tid in results:
                continue
            st = states[tid]
            if is_task_queued(st["meta"]) or st["is_remote"] or not st["cid"]:
                continue
            snap = live_conversation_snapshot(st["cid"])
            st["last_snap"] = snap
            tick_snaps[tid] = snap
            workers = snap.get("workers")
            if isinstance(workers, list):
                workers_by_conv[st["cid"]] = workers

        cur_record = load_chain_record(chain_id) or record
        chain_budgets = cur_record.get("budgets")
        if _has_budget_limit(chain_budgets):
            need_tokens = (
                int(chain_budgets.get("max_tokens") or 0) > 0
                or int(chain_budgets.get("max_compactions") or 0) > 0
            )
            usage = compute_chain_usage(
                chain_id,
                cache=chain_token_cache,
                include_live_transcripts=need_tokens,
                workers_by_conv=workers_by_conv or None,
            )
            eval_res = evaluate_budget(
                chain_budgets,
                usage.get("elapsed_s"),
                int(usage.get("total_tokens") or 0),
                int(usage.get("compactions") or 0),
                cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
            )
            if eval_res["exceeded"]:
                action = eval_res["action"]
                reason = f"chain_budget_exceeded:{','.join(eval_res['breached_metrics'])}"
                newly = update_chain_budget_warnings(chain_id, eval_res, scope="chain")
                if action == "warn":
                    for w in newly:
                        print(f"[Swarmer Chain Budget Warning] {chain_id}: {w['message']}", file=sys.stderr)
                elif action == "pause":
                    status_obj = (
                        build_chain_status(
                            chain_id,
                            live_snap_fn=live_conversation_snapshot,
                            token_cache=chain_token_cache,
                        )
                        or {}
                    )
                    print(
                        _format_chain_budget_limit_output(
                            chain_id,
                            status_obj,
                            eval_res,
                            action="pause",
                            reason=reason,
                        )
                    )
                    _print_coordinator_health_hint()
                    return 4
                elif action == "cancel":
                    # Cancel queued steps FIRST so upstream cancel cannot race downstream launch.
                    queued_tids: list[str] = []
                    running_tids: list[str] = []
                    for tid in task_ids:
                        tdir = tasks_dir() / tid
                        if (tdir / "DONE.json").exists() or (tdir / "STOPPED.json").exists():
                            continue
                        cur_meta = read_json(tdir / "meta.json")
                        if isinstance(cur_meta, dict) and is_task_queued(cur_meta):
                            queued_tids.append(tid)
                        else:
                            running_tids.append(tid)
                    cancelled_queued: list[str] = []
                    cancelled_running: list[str] = []
                    extra_stop = {"reason": reason, "budget_status": eval_res}
                    for tid in queued_tids:
                        crc, _ = _cancel_task_impl(
                            tid,
                            reason=reason,
                            error_class="budget_limit",
                            extra_stopped=extra_stop,
                        )
                        if crc == 0:
                            cancelled_queued.append(tid)
                    for tid in running_tids:
                        crc, _ = _cancel_task_impl(
                            tid,
                            reason=reason,
                            error_class="budget_limit",
                            extra_stopped=extra_stop,
                        )
                        if crc == 0:
                            cancelled_running.append(tid)
                    status_obj = (
                        build_chain_status(
                            chain_id,
                            live_snap_fn=live_conversation_snapshot,
                            token_cache=chain_token_cache,
                        )
                        or {}
                    )
                    print(
                        _format_chain_budget_limit_output(
                            chain_id,
                            status_obj,
                            eval_res,
                            action="cancel",
                            reason=reason,
                            cancelled_queued=cancelled_queued,
                            cancelled_running=cancelled_running,
                        )
                    )
                    _print_coordinator_health_hint()
                    return 4

        # Phase (c): run per-task checks for active non-terminal steps.
        for tid in task_ids:
            if tid in results:
                continue
            st = states[tid]
            if is_task_queued(st["meta"]):
                continue
            if st["is_remote"]:
                if not st["cid"] and (st["tdir"] / "STOPPED.json").exists():
                    results[tid] = (4, _format_queued_stopped_msg(st["meta"], read_json(st["tdir"] / "STOPPED.json") or {}))
                    continue
                if now < st["next_poll_ts"]:
                    continue
                rc, text = _poll_remote_once(
                    st["tdir"],
                    st["meta"],
                    st["target_cfg"],
                    pull_artifacts=not bool(no_pull),
                    state=st,
                )
                st["next_poll_ts"] = now + max(3.0, poll_s)
                if rc is None:
                    st["last_error"] = text
                    continue
                st["last_error"] = ""
            else:
                rc, text = _check_local_task_step(
                    st,
                    stall_timeout=stall_s,
                    no_archive=bool(no_archive),
                    archive_wait=float(archive_wait),
                    pre_snap=tick_snaps.get(tid),
                )
                if rc is None:
                    continue
            if rc == 2:
                print(text, file=sys.stderr)
                return 2
            # Non-destructive per-task budget pause (no DONE.json / STOPPED.json):
            # return exit 4 immediately instead of hanging waiting for queued downstream steps.
            if (
                rc == 4
                and not (st["tdir"] / "DONE.json").exists()
                and not (st["tdir"] / "STOPPED.json").exists()
                and '"paused": true' in text
                and '"error_class": "budget_limit"' in text
            ):
                status_obj = (
                    build_chain_status(
                        chain_id,
                        live_snap_fn=live_conversation_snapshot,
                        token_cache=chain_token_cache,
                    )
                    or {}
                )
                print(format_chain_wait_report(status_obj))
                print("")
                print(text)
                _print_coordinator_health_hint()
                return 4
            results[tid] = (rc, text)

        if len(results) == len(task_ids):
            status_obj = (
                build_chain_status(
                    chain_id,
                    live_snap_fn=live_conversation_snapshot,
                    token_cache=chain_token_cache,
                )
                or {}
            )
            print(format_chain_wait_report(status_obj))
            _print_coordinator_health_hint()
            all_ok = True
            for tid in task_ids:
                rc, _ = results[tid]
                if rc != 0:
                    all_ok = False
                    break
                done_obj = read_json(tasks_dir() / tid / "DONE.json") or {}
                if done_obj.get("status") != "ok":
                    all_ok = False
                    break
            return 0 if all_ok else 4

        if (time.time() - t_start) >= timeout_s:
            status_obj = (
                build_chain_status(
                    chain_id,
                    live_snap_fn=live_conversation_snapshot,
                    token_cache=chain_token_cache,
                )
                or {}
            )
            print(format_chain_wait_report(status_obj))
            print(f"\n> [Swarmer Chain Wait] Timed out after {timeout_s:g}s waiting for chain `{chain_id}`.")
            return 5

        time.sleep(poll_s)


def cmd_template_list(args: argparse.Namespace) -> int:
    res = list_templates(cwd=args.cwd)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_template_show(args: argparse.Namespace) -> int:
    try:
        tpl = show_template(args.name, cwd=args.cwd)
    except ValueError as exc:
        print(
            json.dumps({"error": "invalid_template", "message": str(exc)}, indent=2, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(tpl, indent=2, ensure_ascii=False))
    return 0


def cmd_template_render(args: argparse.Namespace) -> int:
    try:
        variables = parse_var_assignments(args.var)
        rendered = render_template(args.name, variables=variables, cwd=args.cwd)
    except ValueError as exc:
        print(
            json.dumps({"error": "template_render_error", "message": str(exc)}, indent=2, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    rendered_text = json.dumps(rendered, indent=2, ensure_ascii=False)
    if args.output is not None:
        if not args.output.strip():
            print(
                json.dumps({"error": "invalid_output_path", "message": "--output path cannot be empty."}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
        try:
            out_path = Path(args.output).expanduser().resolve()
            atomic_write_text(out_path, rendered_text + "\n")
        except OSError as exc:
            print(
                json.dumps({"error": "output_write_error", "message": f"Cannot write `{args.output}`: {exc}"}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
    print(rendered_text)
    return 0


def cmd_chain_run(args: argparse.Namespace) -> int:
    has_spec = args.spec_file is not None
    has_tpl = args.template is not None
    if has_spec and has_tpl:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 2,
                    "error": "conflicting_chain_source",
                    "message": "Provide either a positional spec_file or --template, not both.",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    if not has_spec and not has_tpl:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 2,
                    "error": "missing_chain_source",
                    "message": "Provide either a positional spec_file (or `-` for stdin) or --template <name>.",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    if args.var and not has_tpl:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": 2,
                    "error": "var_requires_template",
                    "message": "--var can only be used together with --template.",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    try:
        cli_budget_override = _build_cli_budget_override(
            max_runtime=args.max_runtime,
            max_tokens=args.max_tokens,
            max_compactions=args.max_compactions,
            budget_action=args.budget_action,
        )
    except ValueError as exc:
        print(
            json.dumps(
                {"ok": False, "exit_code": 2, "error": "invalid_budgets", "message": str(exc)},
                indent=2,
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    if has_tpl:
        try:
            variables = parse_var_assignments(args.var)
            spec = render_template(args.template, variables=variables, cwd=args.cwd, base_dir=args.cwd)
        except ValueError as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "exit_code": 2,
                        "error": "template_render_error",
                        "message": str(exc),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        base_dir: Path | None = Path(args.cwd).resolve() if args.cwd else Path.cwd()
    elif args.spec_file == "-":
        raw_text = sys.stdin.read()
        base_dir = Path(args.cwd).resolve() if args.cwd else Path.cwd()
        try:
            spec = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "exit_code": 2,
                        "error": "invalid_spec_json",
                        "message": f"Invalid JSON in chain spec: {exc}",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
    else:
        spec_path = Path(args.spec_file).expanduser().resolve()
        try:
            raw_text = spec_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "exit_code": 2,
                        "error": "spec_read_error",
                        "message": f"Cannot read chain spec `{spec_path}`: {exc}",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        base_dir = spec_path.parent
        try:
            spec = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "exit_code": 2,
                        "error": "invalid_spec_json",
                        "message": f"Invalid JSON in chain spec: {exc}",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2

    auto_merge_opt: bool | None = True if args.auto_merge else None
    if args.dry_run:
        spec_eff = dict(spec) if isinstance(spec, dict) else spec
        if isinstance(spec_eff, dict):
            defaults_eff = dict(spec_eff["defaults"]) if isinstance(spec_eff.get("defaults"), dict) else {}
            if auto_merge_opt is not None:
                spec_eff["auto_merge"] = True
                defaults_eff["auto_merge_deps"] = True
                defaults_eff["auto_merge"] = True
            if args.merge_strategy is not None:
                spec_eff["merge_strategy"] = args.merge_strategy
                defaults_eff["merge_strategy"] = args.merge_strategy
            if args.on_dep_failure is not None:
                spec_eff["on_dep_failure"] = args.on_dep_failure
                defaults_eff["on_dep_failure"] = args.on_dep_failure
            if defaults_eff:
                spec_eff["defaults"] = defaults_eff
        try:
            validated = validate_chain_spec(spec_eff, base_dir=base_dir)
        except ValueError as exc:
            print(
                json.dumps(
                    {"ok": False, "exit_code": 2, "error": "invalid_budgets", "message": str(exc)},
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        if not validated.get("ok"):
            print(json.dumps(validated, indent=2, ensure_ascii=False), file=sys.stderr)
            return int(validated.get("exit_code", 2))
        repo_root_dry = Path(args.cwd or os.getcwd()).resolve()
        try:
            proj_cfg_dry, _ = load_project_config(repo_root_dry)
        except RuntimeError:
            proj_cfg_dry = {}
        try:
            base_budgets = resolve_budget_policy(proj_cfg_dry)
            resolved_chain_budgets = normalize_budgets_override(
                validated.get("budgets_overrides") or None,
                base=base_budgets,
            )
            if cli_budget_override:
                resolved_chain_budgets = normalize_budgets_override(
                    cli_budget_override,
                    base=resolved_chain_budgets,
                )
        except ValueError as exc:
            print(
                json.dumps(
                    {"ok": False, "exit_code": 2, "error": "invalid_budgets", "message": str(exc)},
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        dry_steps = []
        for s in validated["steps"]:
            step_copy = {
                k: v for k, v in s.items() if k not in {"brief", "budgets_overrides", "raw_mode_spec"}
            }
            try:
                raw_step_mode = s["raw_mode_spec"] if "raw_mode_spec" in s else s.get("mode")
                eff_step_mode = args.mode if args.mode is not None else raw_step_mode
                eff_allow_single = bool(args.allow_single or s.get("allow_single", False))
                step_mode_pol = resolve_mode_policy(
                    proj_cfg_dry,
                    cli_mode=eff_step_mode,
                    allow_single=eff_allow_single,
                )
            except ValueError as exc:
                print(
                    json.dumps(
                        {"ok": False, "exit_code": 2, "error": "invalid_mode_policy", "message": str(exc)},
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 2
            step_copy["mode"] = step_mode_pol["mode"]
            step_copy["allow_single"] = eff_allow_single
            step_copy["enforce_swarm"] = step_mode_pol["enforce_swarm"]
            step_copy["mode_upgraded_from"] = step_mode_pol["mode_upgraded_from"]
            step_copy["budgets"] = normalize_budgets_override(
                s.get("budgets_overrides") or None,
                base=resolved_chain_budgets,
            )
            dry_steps.append(step_copy)
        dry_out: dict[str, Any] = {
            "valid": True,
            "name": validated["name"],
            "auto_merge": validated["auto_merge"],
            "merge_strategy": validated["merge_strategy"],
            "on_dep_failure": validated["on_dep_failure"],
            "budgets": resolved_chain_budgets,
            "layers": validated["layers"],
            "steps": dry_steps,
        }
        if has_tpl:
            dry_out["template"] = args.template
        print(json.dumps(dry_out, indent=2, ensure_ascii=False))
        return 0

    if not _check_recursion_guard(allow_nested=bool(args.allow_nested)):
        return 2

    repo_root = Path(args.cwd or os.getcwd()).resolve()
    proj_id, pkey = resolve_project_identity(args.project_id, str(repo_root))
    _maybe_register_coordinator(pkey, str(repo_root), proj_id)
    current_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    result, rc = execute_chain_run(
        spec,
        base_dir=base_dir,
        auto_merge=auto_merge_opt,
        merge_strategy=args.merge_strategy,
        on_dep_failure=args.on_dep_failure,
        cli_mode=args.mode,
        allow_single=bool(args.allow_single),
        cli_max_runtime=args.max_runtime,
        cli_max_tokens=args.max_tokens,
        cli_max_compactions=args.max_compactions,
        cli_budget_action=args.budget_action,
        cwd=str(repo_root),
        project_id=proj_id or None,
        parent_coordinator_id=current_cid,
        allow_nested=bool(args.allow_nested),
        start_watcher=True,
        script_path=Path(__file__).resolve(),
        spawn_fn=_execute_spawn,
    )
    if rc != 0 and not result.get("chain_id"):
        print(json.dumps(result, indent=2, ensure_ascii=False), file=sys.stderr)
        return rc

    if args.wait and result.get("chain_id"):
        wait_rc = _wait_for_chain_tasks(
            str(result["chain_id"]),
            poll=float(args.poll),
            timeout=float(args.timeout),
            stall_timeout=float(args.stall_timeout),
            no_archive=bool(args.no_archive),
            no_pull=bool(args.no_pull),
            archive_wait=float(args.archive_wait),
            idle_grace=args.idle_grace,
        )
        return wait_rc if rc == 0 else rc

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return rc


def cmd_chain_status(args: argparse.Namespace) -> int:
    status_obj = build_chain_status(args.chain_id, live_snap_fn=live_conversation_snapshot)
    if status_obj is None:
        print(
            json.dumps(
                {"error": "unknown_chain_id", "message": f"unknown chain_id `{args.chain_id}`"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(status_obj, indent=2, ensure_ascii=False))
    return 0


def cmd_chain_list(args: argparse.Namespace) -> int:
    repo_root = Path(args.cwd or os.getcwd()).resolve()
    _proj_id, pkey = resolve_project_identity(args.project_id, str(repo_root))
    records = list_chain_records(
        limit=max(1, int(args.limit)),
        pkey=None if args.all_projects else pkey,
        all_projects=bool(args.all_projects),
    )
    print(
        json.dumps(
            {
                "project_key": None if args.all_projects else pkey,
                "all_projects": bool(args.all_projects),
                "chains_count": len(records),
                "chains": records,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_chain_wait(args: argparse.Namespace) -> int:
    return _wait_for_chain_tasks(
        args.chain_id,
        poll=float(args.poll),
        timeout=float(args.timeout),
        stall_timeout=float(args.stall_timeout),
        no_archive=bool(args.no_archive),
        no_pull=bool(args.no_pull),
        archive_wait=float(args.archive_wait),
        idle_grace=args.idle_grace,
    )


def cmd_chain_cancel(args: argparse.Namespace) -> int:
    def _cancel_fn(task_id: str, reason: str) -> int:
        rc, _ = _cancel_task_impl(task_id, reason=reason)
        return rc

    res = cancel_chain_tasks(args.chain_id, _cancel_fn, reason=args.reason or "")
    if not res.get("ok") and res.get("error") == "unknown_chain_id":
        print(json.dumps(res, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok", True) else 1


def _parse_iso_ts(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def cmd_archive(args: argparse.Namespace) -> int:
    archived: list[str] = []
    skipped: list[dict[str, Any]] = []
    my_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    now = time.time()
    min_age_s = max(0.0, float(args.older_than) * 3600.0) if args.older_than is not None else 0.0
    keep_last = max(0, int(args.keep_last or 0))

    # Candidate tuples: (sort_ts, cid, task_id_or_empty, tdir_or_none, meta_or_none, title)
    candidates: list[tuple[float, str, str, Path | None, dict[str, Any] | None, str]] = []
    seen_cids: set[str] = set()

    if args.task_id:
        tdir = tasks_dir() / args.task_id
        meta = read_json(tdir / "meta.json")
        if not meta:
            print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
            return 2
        cid = str(meta.get("conversation_id") or "")
        candidates.append((float(meta.get("created_ts") or 0.0), cid, meta["task_id"], tdir, meta, meta.get("title", "")))
        seen_cids.add(cid)
    elif args.done or args.stopped or args.all:
        want_done = bool(args.done or args.all)
        want_stopped = bool(args.stopped or args.all)
        proj_id, pkey = resolve_project_identity(args.project_id, args.cwd)
        for tdir in sorted(tasks_dir().iterdir()):
            if not tdir.is_dir():
                continue
            has_done = (tdir / "DONE.json").exists()
            has_stopped = (tdir / "STOPPED.json").exists()
            if not ((want_done and has_done) or (want_stopped and has_stopped)):
                continue
            meta = read_json(tdir / "meta.json")
            if not meta or meta.get("execution_target", "local") != "local":
                continue
            if not args.all_projects and meta.get("project_key") != pkey:
                continue
            if meta.get("archived_at") and not args.force:
                continue
            cid = str(meta.get("conversation_id") or "")
            if not cid or cid in seen_cids:
                continue
            seen_cids.add(cid)
            candidates.append(
                (float(meta.get("created_ts") or 0.0), cid, meta["task_id"], tdir, meta, meta.get("title", ""))
            )

        # In --all mode, also discover untracked idle `swarmer`-tagged sidebar chats
        if args.all and (args.all_projects or proj_id):
            list_req: dict[str, Any] = {
                "pageSize": 100,
                "includeArchived": False,
                "tags": ["swarmer"],
            }
            if proj_id and not args.all_projects:
                list_req["projectId"] = proj_id
            try:
                resp = conversation_rpc("ListConversations", list_req)
                for conv in resp.get("conversations") or []:
                    cid = str(conv.get("id") or "")
                    if not cid or cid in seen_cids or cid == my_cid:
                        continue
                    # Never sweep tracked tasks belonging to a different project_key (e.g. multi-root repo).
                    if not args.all_projects and (by_conv_dir() / f"{cid}.json").exists():
                        continue
                    st = conv.get("state") or {}
                    if st.get("runState") == "RUN_STATE_RUNNING":
                        continue
                    seen_cids.add(cid)
                    ts = _parse_iso_ts(st.get("updateTime") or (conv.get("metadata") or {}).get("createTime"))
                    title = (conv.get("annotations") or {}).get("title") or st.get("summary") or cid
                    candidates.append((ts, cid, "", None, None, title))
            except Exception:  # noqa: BLE001
                pass
    else:
        print("Error: pass <task_id>, --done, --stopped, or --all.", file=sys.stderr)
        return 2

    # Sort newest first so --keep-last preserves the most recent conversations
    candidates.sort(key=lambda item: item[0], reverse=True)
    if keep_last > 0 and not args.task_id:
        candidates = candidates[keep_last:]

    would_archive: list[dict[str, Any]] = []
    for sort_ts, cid, tid, tdir, meta, title in candidates:
        if min_age_s > 0 and sort_ts > 0 and (now - sort_ts) < min_age_s:
            skipped.append({"task_id": tid or cid, "reason": "newer_than_threshold"})
            continue
        if cid == my_cid:
            skipped.append({"task_id": tid or cid, "reason": "caller_self"})
            continue
        if args.dry_run:
            would_archive.append({"task_id": tid or None, "conversation_id": cid, "title": title})
            continue
        if tdir is not None and meta is not None:
            res = safe_archive_task(tdir, meta, wait_idle_seconds=0.0, force=bool(args.force))
            if res.get("archived"):
                archived.append(tid)
            else:
                skipped.append({"task_id": tid, "reason": res.get("reason", "failed")})
        else:
            snap = live_conversation_snapshot(cid)
            if snap.get("any_running") and not args.force:
                skipped.append({"conversation_id": cid, "reason": "still_running"})
                continue
            try:
                conversation_rpc(
                    "UpdateConversation",
                    {"conversationId": cid, "annotations": {"archived": True}},
                )
                archived.append(cid)
            except Exception as exc:  # noqa: BLE001
                skipped.append({"conversation_id": cid, "reason": str(exc)})

    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "would_archive_count": len(would_archive),
                    "would_archive": would_archive,
                    "skipped": skipped,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    print(
        json.dumps(
            {
                "archived_count": len(archived),
                "task_ids": archived,
                "skipped_count": len(skipped),
                "skipped": skipped,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    repo_root = Path(getattr(args, "cwd", None) or os.getcwd()).resolve()
    cfg, _ = load_project_config(repo_root)
    mdef = resolve_model_defaults(cfg)
    try:
        mode_pol = resolve_mode_policy(cfg)
    except ValueError as exc:
        print(
            json.dumps({"error": "invalid_mode_policy", "message": str(exc)}, indent=2, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            {
                "default_model": DEFAULT_MODEL,
                "default_verifier_model": DEFAULT_VERIFIER_MODEL,
                "cross_verify_model": CROSS_VERIFIER_MODEL,
                "defaults": {
                    "default_mode": DEFAULT_USER_CONFIG.get("default_mode", "swarm"),
                    "enforce_swarm": DEFAULT_USER_CONFIG.get("enforce_swarm", True),
                    "default_model": DEFAULT_MODEL,
                    "default_fallback_model": DEFAULT_USER_CONFIG.get("default_fallback_model", CROSS_VERIFIER_MODEL),
                    "default_verifier_model": DEFAULT_USER_CONFIG.get("default_verifier_model", ""),
                    "default_cross_verify": DEFAULT_USER_CONFIG.get("default_cross_verify", False),
                },
                "effective": {
                    "default_mode": mode_pol["default_mode"],
                    "enforce_swarm": mode_pol["enforce_swarm"],
                    "model": mdef["model"],
                    "fallback_model": mdef["fallback_model"],
                    "verifier_model": mdef["verifier_model"],
                    "raw_verifier_model": mdef["raw_verifier_model"],
                    "cross_verify": mdef["cross_verify"],
                },
                "sources": {
                    "default_mode": mode_pol["sources"]["mode"],
                    "enforce_swarm": mode_pol["sources"]["enforce_swarm"],
                    **mdef["sources"],
                },
                "aliases": MODEL_ALIASES,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def build_targets_sync_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarmer targets sync",
        description="Sync configured or explicit local files to a remote SSH target atomically.",
    )
    p.add_argument("target_name", help="Target name from .swarmer.json.")
    p.add_argument("--dry-run", action="store_true", help="Preview drift without writing remotely.")
    p.add_argument(
        "--files",
        default=None,
        help="Comma-separated relative file paths to sync (overrides target sync_files).",
    )
    p.add_argument("--cwd", help="Workspace directory path.")
    p.set_defaults(func=cmd_targets_sync)
    return p


def _extract_targets_sync_argv(raw_argv: list[str]) -> list[str] | None:
    if not raw_argv or raw_argv[0] != "targets":
        return None
    rest = raw_argv[1:]
    if not rest:
        return None
    if rest[0] == "sync":
        return rest[1:]
    if len(rest) >= 3 and rest[0] == "--cwd" and rest[2] == "sync":
        return ["--cwd", rest[1], *rest[3:]]
    if len(rest) >= 2 and rest[0].startswith("--cwd=") and rest[1] == "sync":
        return [rest[0], *rest[2:]]
    return None


def _add_budget_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-runtime",
        type=int,
        default=None,
        help="Max wall-clock runtime seconds (>= 0; 0 disables configured default).",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="Max active tokens (input+output excluding cache_read_tokens; >= 0; 0 disables).",
    )
    parser.add_argument(
        "--max-compactions",
        type=int,
        default=None,
        help="Max compaction count (>= 0; 0 disables configured default).",
    )
    parser.add_argument(
        "--budget-action",
        default=None,
        help=f"Action on budget breach: {', '.join(VALID_BUDGET_ACTIONS)}.",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarmer",
        description="Swarmer v1.5 Mega-Coordinator CLI for Google Antigravity.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("spawn", help="Create a fresh Swarm or single-agent Antigravity session.")
    sp.add_argument("--title", required=True, help="Short descriptive task title.")
    sp.add_argument("--brief", help="Self-contained task brief text.")
    sp.add_argument("--brief-file", help="Path to a markdown file containing the task brief.")
    sp.add_argument(
        "--mode",
        choices=["swarm", "single"],
        default=None,
        help="Execution mode (defaults to config default_mode, built-in: swarm).",
    )
    sp.add_argument(
        "--allow-single",
        action="store_true",
        help="Allow mode=single even when enforce_swarm is true.",
    )
    sp.add_argument("--access", choices=["rw", "ro"], default="rw")
    sp.add_argument("--model", default=None, help="Model ID or alias (defaults to config/built-in gemini-helium-xhigh).")
    sp.add_argument("--fallback-model", default=None, help="Fallback model if primary model is in 429 cooldown (\"none\" disables).")
    sp.add_argument("--no-fallback", action="store_true", help="Disable automatic 429 fallback model for this task.")
    sp.add_argument("--verifier-model", default=None, help="Verifier worker model ID or alias (swarm mode).")
    sp_cv = sp.add_mutually_exclusive_group()
    sp_cv.add_argument(
        "--cross-verify",
        dest="cross_verify",
        action="store_true",
        default=None,
        help="Pin @verifier to Gemini Neon (XHigh) and enforce worker-model attestation on complete.",
    )
    sp_cv.add_argument(
        "--no-cross-verify",
        dest="cross_verify",
        action="store_false",
        help="Disable cross-verify even if enabled in project or user config.",
    )
    sp.add_argument("--worktree", action="store_true", help="Create an isolated git worktree for parallel writes.")
    sp.add_argument(
        "--depends-on",
        action="append",
        default=None,
        help="Upstream task ID(s) to wait for before launching (comma-separated or repeatable).",
    )
    sp.add_argument(
        "--auto-merge-deps",
        action="store_true",
        help="Auto-merge completed upstream dependency worktree branches before launching this task.",
    )
    sp.add_argument(
        "--merge-strategy",
        choices=list(VALID_MERGE_STRATEGIES),
        default="default",
        help="Merge strategy when --auto-merge-deps is set (default, ff-only, squash).",
    )
    sp.add_argument(
        "--on-dep-failure",
        choices=list(VALID_ON_DEP_FAILURE),
        default="cancel",
        help="Action if an upstream dependency fails: cancel (default) or run.",
    )
    sp.add_argument(
        "--compute-target",
        help="Remote target name from .swarmer.json to pre-flight and inject into pulse.md (local execution).",
    )
    sp.add_argument(
        "--target",
        help="Remote target name from .swarmer.json to execute the session on via `agy -p --server` over SSH.",
    )
    sp.add_argument(
        "--auto-archive",
        choices=list(VALID_AUTO_ARCHIVE_MODES),
        help="Override auto-archive policy for this task: ok (default), all, or off.",
    )
    sp.add_argument(
        "--keep-open",
        action="store_true",
        help="Shortcut for --auto-archive off (keep session visible in sidebar after completion).",
    )
    sp.add_argument(
        "--strict-sync",
        action="store_true",
        help="Fail spawn if any remote target `sync_files` have drifted.",
    )
    sp.add_argument("--skip-preflight", action="store_true", help="Skip local/remote resource pre-flight checks.")
    sp.add_argument("--force", action="store_true", help="Bypass write lock, pre-flight, and cooldown blocks.")
    sp.add_argument("--allow-nested", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--project-id", help="Override ANTIGRAVITY_PROJECT_ID.")
    sp.add_argument("--cwd", help="Workspace directory path.")
    _add_budget_args(sp)
    sp.set_defaults(func=cmd_spawn)

    rs = sub.add_parser("resume", help="Spawn a clean-context continuation of a stopped/failed/partial task.")
    rs.add_argument("task_id", help="Previous task_id to resume.")
    rs.add_argument("--reuse-worktree", action="store_true", help="Reuse the previous task's existing git worktree.")
    rs.add_argument("--note", default="", help="Additional steering note for the continuation session.")
    rs.add_argument("--title", help="Override title for the resumed task.")
    rs.add_argument("--mode", choices=["swarm", "single"], default=None, help="Override execution mode.")
    rs.add_argument(
        "--allow-single",
        action="store_true",
        help="Allow mode=single even when enforce_swarm is true.",
    )
    rs.add_argument("--model", default=None, help="Override model ID or alias.")
    rs.add_argument("--fallback-model", default=None, help="Fallback model if primary model is in 429 cooldown (\"none\" disables).")
    rs.add_argument("--no-fallback", action="store_true", help="Disable automatic 429 fallback model for this resumed task.")
    rs.add_argument("--verifier-model", default=None, help="Override verifier model.")
    rs_cv = rs.add_mutually_exclusive_group()
    rs_cv.add_argument("--cross-verify", dest="cross_verify", action="store_true", default=None)
    rs_cv.add_argument("--no-cross-verify", dest="cross_verify", action="store_false")
    rs.add_argument("--compute-target", help="Override compute target.")
    rs.add_argument("--target", help="Override execution target.")
    rs.add_argument("--auto-archive", choices=list(VALID_AUTO_ARCHIVE_MODES), help="Override auto-archive for resumed task.")
    rs.add_argument("--keep-open", action="store_true", help="Keep resumed session visible in sidebar.")
    rs.add_argument("--keep-old", action="store_true", help="Do not auto-archive the superseded previous session.")
    rs.add_argument("--skip-preflight", action="store_true")
    rs.add_argument("--force", action="store_true")
    rs.set_defaults(func=cmd_resume)

    wt = sub.add_parser("wait", help="Wait for one or more spawned tasks to finish (run as a background command).")
    wt.add_argument("task_ids", nargs="+", help="One or more task IDs returned by spawn or resume.")
    wt.add_argument("--any", action="store_true", help="With multiple task IDs, return as soon as the first task reaches a terminal outcome.")
    wt.add_argument("--poll", type=float, default=2.0, help="Poll interval seconds (default: 2).")
    wt.add_argument("--timeout", type=float, default=3600.0, help="Max wait seconds (default: 3600).")
    wt.add_argument(
        "--stall-timeout",
        type=float,
        default=600.0,
        help="Seconds a running local task may show no activity before flagging stalled_or_permission_wait (0 disables; default: 600).",
    )
    wt.add_argument(
        "--idle-grace",
        type=float,
        default=None,
        help="Seconds all agents must remain IDLE with no DONE marker before flagging needs_attention.",
    )
    wt.add_argument(
        "--archive-wait",
        type=float,
        default=15.0,
        help="Max seconds to wait for child to hit RUN_STATE_IDLE before auto-archiving (default: 15).",
    )
    wt.add_argument("--no-archive", action="store_true", help="Skip auto-archiving when wait finishes.")
    wt.add_argument(
        "--no-pull",
        action="store_true",
        help="Skip auto-pulling target pull_artifacts when a remote task completes.",
    )
    _add_budget_args(wt)
    wt.set_defaults(func=cmd_wait)

    cn = sub.add_parser("cancel", help="Cancel a running local or remote Swarmer task without deleting transcripts.")
    cn.add_argument("task_id", help="Task ID to cancel.")
    cn.add_argument("--reason", default="", help="Optional cancellation reason recorded in meta.json and STOPPED.json.")
    cn.add_argument(
        "--keep-open",
        action="store_true",
        help="Keep coordinator unarchived (cancels running coordinator, waits up to 5s, then restores unarchived state).",
    )
    cn.add_argument("--force", action="store_true", help="Bypass caller-self and already-DONE guards.")
    cn.set_defaults(func=cmd_cancel)

    mg = sub.add_parser("merge", help="Safely merge a completed task's git worktree branch back into its repo.")
    mg.add_argument("task_id", help="Task ID whose worktree branch should be merged.")
    mg.add_argument("--ff-only", action="store_true", help="Require fast-forward merge.")
    mg.add_argument("--squash", action="store_true", help="Squash-merge branch commits into a single commit.")
    mg.add_argument("--no-cleanup", action="store_true", help="Do not clean up worktree/branch after merging.")
    mg.add_argument("--dry-run", action="store_true", help="Inspect mergeability and conflicts without modifying the repo.")
    mg.add_argument("--force", action="store_true", help="Bypass DONE.json ok requirement and dirty-tree guards.")
    mg.set_defaults(func=cmd_merge)

    cp = sub.add_parser("complete", help="Record verifiable structured completion report from a child session.")
    cp.add_argument("task_id", help="Task ID assigned to this session.")
    cp.add_argument("--status", choices=["ok", "partial", "blocked", "failed"], default="ok")
    cp.add_argument("--summary", required=True, help="Concise 2-5 sentence summary of outcomes.")
    cp.add_argument("--verification", default="", help="Exact commands/tests run and results.")
    cp.add_argument("--files", default="", help="Comma-separated list of modified/created files.")
    cp.add_argument("--decisions", default="", help="Key architectural decisions to save in project memory.")
    cp.add_argument("--open-questions", default="", help="Remaining blockers or questions for user.")
    cp.add_argument("--report-file", help="Optional path to extra markdown report details.")
    cp.add_argument("--archive", action="store_true", help="Schedule safe post-idle archiving upon completion.")
    cp.add_argument("--no-archive", action="store_true", help="Skip auto-archiving for this completion.")
    cp.add_argument("--require-clean", action="store_true", help="Enforce clean git tree even outside a worktree.")
    cp.add_argument("--allow-dirty", action="store_true", help="Bypass dirty-tree / ro-mutation guards.")
    cp.add_argument("--allow-unverified", action="store_true", help="Bypass cross-verify worker model attestation.")
    cp.add_argument(
        "--allow-no-workers",
        action="store_true",
        help="Bypass mode=swarm workers_count >= 1 verification on complete --status ok.",
    )
    cp.add_argument("--skip-gate", action="store_true", help="Bypass optional .swarmer.json complete_gate_cmd.")
    cp.set_defaults(func=cmd_complete)

    cl = sub.add_parser("cleanup", help="Safely remove merged/clean worktrees and reclaim disk space.")
    cl.add_argument("task_id", nargs="?", help="Specific task_id to clean up.")
    cl.add_argument("--done", action="store_true", help="Clean up all completed/stopped tasks with worktrees.")
    cl.add_argument("--force", action="store_true", help="Remove even dirty or unmerged worktrees/branches.")
    cl.add_argument("--dry-run", action="store_true", help="Show what would be removed without deleting.")
    cl.add_argument("--all-projects", action="store_true")
    cl.add_argument("--project-id")
    cl.add_argument("--cwd")
    cl.set_defaults(func=cmd_cleanup)

    st = sub.add_parser("status", help="List tasks, cooldowns, memory health, and optional remote targets.")
    st.add_argument("--limit", type=int, default=15)
    st.add_argument("--all-projects", action="store_true")
    st.add_argument("--all-targets", action="store_true", help="Probe all remote targets from .swarmer.json.")
    st.add_argument("--project-id")
    st.add_argument("--cwd")
    st.set_defaults(func=cmd_status)

    tg = sub.add_parser(
        "targets",
        help="Probe remote SSH targets from .swarmer.json (or use `targets sync <name>` to push files).",
        epilog="To sync files atomically to a remote target, run: swarmer targets sync <target_name> [--dry-run] [--files f1,f2] [--cwd ...]",
    )
    tg.add_argument("--target", help="Probe only a specific target name.")
    tg.add_argument("--cwd")
    tg.set_defaults(func=cmd_targets)

    bs = sub.add_parser(
        "bootstrap",
        help="Print a compact post-/compact coordinator digest (invariants, memory, tasks, cooldowns, hygiene).",
    )
    bs.add_argument("--json", action="store_true", help="Output structured JSON instead of markdown.")
    bs.add_argument("--limit", type=int, default=5, help="Max memory entries and recent finished tasks (default: 5).")
    bs.add_argument("--cwd", help="Workspace directory path.")
    bs.add_argument("--project-id", help="Override ANTIGRAVITY_PROJECT_ID.")
    bs.set_defaults(func=cmd_bootstrap)

    ini = sub.add_parser(
        "init",
        help="Detect repository layout and test command to scaffold `.swarmer.json`.",
    )
    ini.add_argument("--dry-run", action="store_true", help="Preview generated config without writing.")
    ini.add_argument("--with-gate", action="store_true", help="Set complete_gate_cmd when a test command is detected.")
    ini.add_argument("--force", action="store_true", help="Overwrite an existing `.swarmer.json`.")
    ini.add_argument("--cwd", help="Workspace directory path.")
    ini.set_defaults(func=cmd_init)

    doc = sub.add_parser(
        "doctor",
        help="Run health checks on plugin files, git, preflight, RPC, cooldowns, worktrees, and optional targets.",
    )
    doc.add_argument("--all-targets", action="store_true", help="Also probe configured remote SSH targets.")
    doc.add_argument("--cwd", help="Workspace directory path.")
    doc.set_defaults(func=cmd_doctor)

    stt = sub.add_parser(
        "stats",
        help="Aggregate task outcomes, error classes, latencies, token/compaction telemetry, and worktree hygiene.",
    )
    stt.add_argument("--days", type=float, default=0, help="Filter to tasks created within the last N days (0 = all).")
    stt.add_argument("--all-projects", action="store_true", help="Aggregate across all projects.")
    stt.add_argument("--cwd", help="Workspace directory path.")
    stt.add_argument("--project-id", help="Override ANTIGRAVITY_PROJECT_ID.")
    stt.set_defaults(func=cmd_stats)

    ins = sub.add_parser("inspect", help="Inspect a specific task's live state, workers, tokens, and attestation.")
    ins.add_argument("task_id")
    ins.set_defaults(func=cmd_inspect)

    mem = sub.add_parser("memory", help="Manage pinned invariants and rolling project architectural memory.")
    mem.add_argument("mem_action", choices=["show", "add", "pin", "unpin", "clear"])
    mem.add_argument("note", nargs="?", default="")
    mem.add_argument("--include-invariants", action="store_true", help="Also clear pinned invariants on `clear`.")
    mem.add_argument("--project-id")
    mem.add_argument("--cwd")
    mem.set_defaults(func=cmd_memory)

    cd_p = sub.add_parser("cooldown", help="Inspect or clear shared model 429 cooldowns.")
    cd_p.add_argument("cd_action", choices=["show", "clear"], nargs="?", default="show")
    cd_p.add_argument("--model", help="Specific model to clear (default: all).")
    cd_p.set_defaults(func=cmd_cooldown)

    ar = sub.add_parser("archive", help="Safely archive completed/stopped Swarmer conversations to tidy the sidebar.")
    ar.add_argument("task_id", nargs="?")
    ar.add_argument("--done", action="store_true", help="Archive completed tasks for this project.")
    ar.add_argument("--stopped", action="store_true", help="Archive stopped/failed tasks for this project.")
    ar.add_argument("--all", action="store_true", help="Archive all idle done/stopped & swarmer-tagged sidebar sessions.")
    ar.add_argument("--keep-last", type=int, default=0, help="Keep the N newest matching sessions unarchived.")
    ar.add_argument("--older-than", type=float, default=None, help="Only archive sessions older than N hours.")
    ar.add_argument("--dry-run", action="store_true", help="Preview sessions that would be archived.")
    ar.add_argument("--force", action="store_true", help="Bypass already-archived/running guards.")
    ar.add_argument("--all-projects", action="store_true")
    ar.add_argument("--project-id")
    ar.add_argument("--cwd")
    ar.set_defaults(func=cmd_archive)

    cf = sub.add_parser("config", help="View or configure global Swarmer settings (e.g. auto_archive).")
    cf.add_argument("cfg_action", choices=["show", "set", "reset"], nargs="?", default="show")
    cf.add_argument("key", nargs="?", default="")
    cf.add_argument("value", nargs="?", default="")
    cf.add_argument("--cwd")
    cf.set_defaults(func=cmd_config)

    awi = sub.add_parser("_archive-when-idle", help=argparse.SUPPRESS)
    awi.add_argument("task_id")
    awi.add_argument("--max-wait", type=float, default=30.0)
    awi.set_defaults(func=cmd_archive_when_idle)

    cr = sub.add_parser("_chain-runner", help=argparse.SUPPRESS)
    cr.add_argument("task_id")
    cr.add_argument("--poll", type=float, default=2.0)
    cr.add_argument("--max-wait", type=float, default=86400.0)
    cr.set_defaults(func=cmd_chain_runner)

    ch = sub.add_parser("chain", help="Run, inspect, list, wait on, or cancel DAG task chains.")
    ch_sub = ch.add_subparsers(dest="chain_action", required=True)

    ch_run = ch_sub.add_parser("run", help="Validate and launch a DAG task chain from a JSON spec file, `-` for stdin, or --template.")
    ch_run.add_argument("spec_file", nargs="?", default=None, help="Path to chain spec JSON file, or `-` to read from stdin.")
    ch_run.add_argument("--template", default=None, help="Chain template name (mutually exclusive with spec_file).")
    ch_run.add_argument("--var", action="append", default=None, help="Template variable assignment KEY=VALUE (repeatable; requires --template).")
    ch_run.add_argument("--auto-merge", action="store_true", help="Auto-merge completed upstream worktree branches before downstream steps launch.")
    ch_run.add_argument("--merge-strategy", choices=list(VALID_MERGE_STRATEGIES), default=None, help="Override merge strategy (default, ff-only, squash).")
    ch_run.add_argument("--on-dep-failure", choices=list(VALID_ON_DEP_FAILURE), default=None, help="Override on-dep-failure policy (cancel, run).")
    ch_run.add_argument(
        "--mode",
        choices=["swarm", "single"],
        default=None,
        help="Override execution mode for chain steps (defaults to step mode / config default_mode).",
    )
    ch_run.add_argument(
        "--allow-single",
        action="store_true",
        help="Allow mode=single steps even when enforce_swarm is true.",
    )
    ch_run.add_argument("--dry-run", action="store_true", help="Validate DAG and print layers/steps/budgets without launching tasks.")
    ch_run.add_argument("--wait", action="store_true", help="Wait for all chain steps to reach terminal state.")
    ch_run.add_argument("--poll", type=float, default=2.0, help="Poll interval seconds when --wait is set (default: 2).")
    ch_run.add_argument("--timeout", type=float, default=3600.0, help="Max wait seconds when --wait is set (default: 3600).")
    ch_run.add_argument("--stall-timeout", type=float, default=600.0, help="Stall timeout seconds when --wait is set (default: 600).")
    ch_run.add_argument("--archive-wait", type=float, default=20.0, help="Idle archive wait seconds when --wait is set (default: 20).")
    ch_run.add_argument("--idle-grace", type=float, default=None, help="Idle grace override when --wait is set.")
    ch_run.add_argument("--no-archive", action="store_true", help="Skip auto-archiving when --wait finishes.")
    ch_run.add_argument("--no-pull", action="store_true", help="Skip pulling remote artifacts when --wait finishes.")
    ch_run.add_argument("--allow-nested", action="store_true", help=argparse.SUPPRESS)
    ch_run.add_argument("--cwd", help="Workspace directory path.")
    ch_run.add_argument("--project-id", help="Override ANTIGRAVITY_PROJECT_ID.")
    _add_budget_args(ch_run)
    ch_run.set_defaults(func=cmd_chain_run)

    tpl = sub.add_parser("template", help="List, inspect, and render reusable DAG chain templates.")
    tpl_sub = tpl.add_subparsers(dest="template_action", required=True)

    tpl_ls = tpl_sub.add_parser("list", help="List available built-in, user, and project chain templates.")
    tpl_ls.add_argument("--cwd", help="Workspace directory path.")
    tpl_ls.set_defaults(func=cmd_template_list)

    tpl_sh = tpl_sub.add_parser("show", help="Show full definition of a chain template.")
    tpl_sh.add_argument("name", help="Template name.")
    tpl_sh.add_argument("--cwd", help="Workspace directory path.")
    tpl_sh.set_defaults(func=cmd_template_show)

    tpl_rn = tpl_sub.add_parser("render", help="Render a chain template into a validated chain spec JSON.")
    tpl_rn.add_argument("name", help="Template name.")
    tpl_rn.add_argument("--var", action="append", default=None, help="Template variable assignment KEY=VALUE (repeatable).")
    tpl_rn.add_argument("--output", default=None, help="Optional file path to atomically write rendered JSON.")
    tpl_rn.add_argument("--cwd", help="Workspace directory path.")
    tpl_rn.set_defaults(func=cmd_template_render)

    ch_st = ch_sub.add_parser("status", help="Show current status of all steps in a task chain.")
    ch_st.add_argument("chain_id", help="Chain ID returned by `chain run`.")
    ch_st.set_defaults(func=cmd_chain_status)

    ch_ls = ch_sub.add_parser("list", help="List recent task chains.")
    ch_ls.add_argument("--limit", type=int, default=15)
    ch_ls.add_argument("--all-projects", action="store_true")
    ch_ls.add_argument("--cwd", help="Workspace directory path.")
    ch_ls.add_argument("--project-id", help="Override ANTIGRAVITY_PROJECT_ID.")
    ch_ls.set_defaults(func=cmd_chain_list)

    ch_wt = ch_sub.add_parser("wait", help="Wait for all steps of a task chain to reach terminal state.")
    ch_wt.add_argument("chain_id", help="Chain ID returned by `chain run`.")
    ch_wt.add_argument("--poll", type=float, default=2.0, help="Poll interval seconds (default: 2).")
    ch_wt.add_argument("--timeout", type=float, default=3600.0, help="Max wait seconds (default: 3600).")
    ch_wt.add_argument("--stall-timeout", type=float, default=600.0, help="Stall timeout seconds (default: 600).")
    ch_wt.add_argument("--archive-wait", type=float, default=20.0, help="Max seconds to wait for idle before auto-archiving (default: 20).")
    ch_wt.add_argument("--idle-grace", type=float, default=None, help="Override idle grace seconds.")
    ch_wt.add_argument("--no-archive", action="store_true", help="Skip auto-archiving when wait finishes.")
    ch_wt.add_argument("--no-pull", action="store_true", help="Skip pulling remote artifacts when wait finishes.")
    ch_wt.set_defaults(func=cmd_chain_wait)

    ch_cn = ch_sub.add_parser("cancel", help="Cancel queued and running steps in a task chain.")
    ch_cn.add_argument("chain_id", help="Chain ID returned by `chain run`.")
    ch_cn.add_argument("--reason", default="", help="Optional cancellation reason.")
    ch_cn.set_defaults(func=cmd_chain_cancel)

    md = sub.add_parser("models", help="List supported model aliases and defaults.")
    md.add_argument("--cwd", help="Workspace directory path for resolving project .swarmer.json defaults.")
    md.set_defaults(func=cmd_models)

    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    sync_argv = _extract_targets_sync_argv(raw_argv)
    if sync_argv is not None:
        parser = build_targets_sync_parser()
        args = parser.parse_args(sync_argv)
    else:
        parser = build_parser()
        args = parser.parse_args(raw_argv)
    try:
        return int(args.func(args))
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
