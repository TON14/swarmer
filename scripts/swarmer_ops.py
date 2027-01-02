#!/usr/bin/env python3
"""Operational helpers for Swarmer v1.3: bootstrap digest, project init detection,
health doctor, and aggregated task telemetry stats (stdlib-only)."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from swarmer_common import (
    DEFAULT_USER_CONFIG,
    SCHEMA_VERSION,
    atomic_write_json,
    conversation_rpc,
    list_active_cooldowns,
    load_project_config,
    memory_path,
    read_invariants,
    read_json,
    resolve_archive_policy,
    resolve_budget_policy,
    resolve_mode_policy,
    resolve_model_defaults,
    resolve_project_identity,
    tasks_dir,
)
from swarmer_git import (
    DEFAULT_PREFLIGHT,
    _branch_exists,
    _is_branch_safely_merged,
    check_local_preflight,
    collect_worktree_hygiene,
    is_git_repo,
)

_IGNORED_SCAN_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".tox",
    ".pytest_cache",
}
_PYTEST_HINT_RE = re.compile(r"\[tool\.pytest\b|\bpytest\b", re.IGNORECASE)
_SCRIPT_EXTS = (".py", ".sh")


def _parse_iso_ts(raw: Any) -> float:
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _read_memory_entries(pkey: str, limit: int) -> list[str]:
    if limit <= 0:
        return []
    mpath = memory_path(pkey)
    if not mpath.exists():
        return []
    try:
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
    return entries[-limit:]


def _task_matches_project(
    meta: dict[str, Any],
    *,
    pkey: str,
    project_id: str | None,
    all_projects: bool,
) -> bool:
    if all_projects:
        return True
    if meta.get("project_key") == pkey:
        return True
    if project_id and str(project_id).strip() and meta.get("project_id") == str(project_id).strip():
        return True
    return False


def _worktree_merge_status(
    meta: dict[str, Any],
    *,
    offline: bool = False,
) -> tuple[bool | None, int, bool]:
    """Return `(worktree_merged, unmerged_commits, branch_exists)` safely and cheaply."""
    branch = str(meta.get("worktree_branch") or "").strip()
    if not branch:
        return None, 0, False
    if meta.get("merged_at"):
        return True, 0, False
    if offline:
        return None, 0, False
    repo_str = str(meta.get("git_repo_root") or "").strip()
    if not repo_str:
        return None, 0, False
    repo = Path(repo_str)
    if not repo.exists() or not is_git_repo(repo):
        return None, 0, False
    try:
        if not _branch_exists(repo, branch):
            return None, 0, False
        base_sha = str(meta.get("base_sha") or "").strip()
        safe_merged, unmerged_count = _is_branch_safely_merged(repo, branch, base_sha)
        return bool(safe_merged), int(unmerged_count), True
    except (OSError, subprocess.TimeoutExpired):
        return None, 0, False


def _is_queued_meta(meta: dict[str, Any]) -> bool:
    return (
        bool(meta.get("queued"))
        and not bool(meta.get("launched"))
        and not str(meta.get("conversation_id") or "").strip()
    )


def _truncate(text: str, max_len: int = 120) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3] + "..."


def _format_task_md_line(task: dict[str, Any]) -> str:
    title = _truncate(task["title"], 64)
    if task.get("link"):
        label = f"[{title}]({task['link']})"
    else:
        label = f"{title} (`{task['task_id']}`)"
    hints: list[str] = []
    if task.get("branch_exists") and task.get("worktree_merged") is False:
        hints.append(f"unmerged: `{task['worktree_branch']}`")
    elif task.get("worktree_branch") and not task.get("worktree_merged") and task["status"].startswith("active"):
        hints.append(f"wt: `{task['worktree_branch']}`")
    suffix = f" ({', '.join(hints)})" if hints else ""
    return f"- `{task['status']}` {label}{suffix}"


def _build_bootstrap_markdown(digest: dict[str, Any], limit: int) -> str:
    cfg = digest["effective_config"]
    lines: list[str] = [
        f"# Swarmer Bootstrap (`{digest['project_key']}`)",
        (
            f"Mode: `{cfg.get('default_mode', DEFAULT_USER_CONFIG['default_mode'])}` "
            f"(enforce_swarm=`{cfg.get('enforce_swarm', DEFAULT_USER_CONFIG['enforce_swarm'])}`) | "
            f"Model: `{cfg['default_model']}` | Fallback: `{cfg['default_fallback_model'] or 'none'}` | "
            f"Cross-verify: `{cfg['default_cross_verify']}` | "
            f"Auto-archive: `{cfg['auto_archive']}` (keep_last={cfg['auto_archive_keep_last']})"
        ),
    ]
    b_parts: list[str] = []
    if int(cfg.get("default_max_runtime") or 0) > 0:
        b_parts.append(f"runtime={cfg['default_max_runtime']}s")
    if int(cfg.get("default_max_tokens") or 0) > 0:
        b_parts.append(f"tokens={cfg['default_max_tokens']:,}")
    if int(cfg.get("default_max_compactions") or 0) > 0:
        b_parts.append(f"compactions={cfg['default_max_compactions']}")
    if b_parts:
        lines.append(
            f"Budgets: {', '.join(b_parts)} (action=`{cfg.get('default_budget_action', 'pause')}`)"
        )

    invs = digest["invariants"]
    lines.append(f"## Invariants ({len(invs)})")
    if invs:
        for item in invs:
            lines.append(f"- {_truncate(item, 140)}")
    else:
        lines.append("- (none)")

    mem = digest["memory_entries"]
    lines.append(f"## Memory (last {limit})")
    if mem:
        for item in mem:
            lines.append(f"- {_truncate(item, 130)}")
    else:
        lines.append("- (none)")

    active = digest["active_tasks"]
    lines.append(f"## Active Tasks ({len(active)})")
    if active:
        shown_active = active[:5]
        for task in shown_active:
            lines.append(_format_task_md_line(task))
        if len(active) > len(shown_active):
            lines.append(f"- ... (+{len(active) - len(shown_active)} more)")
    else:
        lines.append("- (none)")

    recent = digest["recent_tasks"]
    lines.append(f"## Recent Finished ({len(recent)})")
    if recent:
        for task in recent:
            lines.append(_format_task_md_line(task))
    else:
        lines.append("- (none)")

    cds = digest["active_cooldowns"]
    if cds:
        cd_desc = ", ".join(
            f"`{c.get('model', '?')}` ({c.get('remaining_seconds', '?')}s left)" for c in cds[:5]
        )
        lines.append(f"## Cooldowns: {cd_desc}")
    else:
        lines.append("## Cooldowns: none")

    hyg = digest["worktree_hygiene"]
    if hyg.get("warning"):
        lines.append(f"## Worktree Hygiene: WARN — {hyg['warning']}")
    elif digest.get("offline"):
        lines.append(f"## Worktree Hygiene: {hyg['uncleaned_count']} uncleaned (offline)")
    else:
        lines.append(
            f"## Worktree Hygiene: {hyg['uncleaned_count']} uncleaned ({hyg['uncleaned_mb']:.2f} MB)"
        )

    return "\n".join(lines) + "\n"


def build_bootstrap_digest(
    cwd: str | Path | None = None,
    project_id: str | None = None,
    project_key_override: str | None = None,
    limit: int = 5,
    as_json: bool = False,
    offline: bool = False,
) -> dict[str, Any]:
    """Build a compact post-`/compact` bootstrap digest for a Swarmer Mega-Coordinator.

    Always returns the full structured dictionary including `"markdown"` (compact
    text summary suitable for CLI printing when `--json` is not requested).
    """
    _ = as_json  # Returned payload always contains both structured fields and "markdown".
    repo_root = Path(cwd or os.getcwd()).resolve()
    cfg, cfg_dir = load_project_config(repo_root)
    if project_key_override and str(project_key_override).strip():
        pkey = str(project_key_override).strip()
        eff_pid: str | None = (project_id or "").strip() or None
    else:
        eff_pid_raw, pkey = resolve_project_identity(project_id, str(repo_root))
        eff_pid = eff_pid_raw or None
    eff_limit = max(0, int(limit))

    invariants = read_invariants(pkey)
    memory_entries = _read_memory_entries(pkey, eff_limit)

    active_raw: list[tuple[float, Path, dict[str, Any], str]] = []
    finished_raw: list[tuple[float, Path, dict[str, Any], str]] = []
    troot = tasks_dir()
    for tdir in sorted(troot.iterdir(), key=lambda p: p.name, reverse=True):
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not isinstance(meta, dict):
            continue
        if not _task_matches_project(meta, pkey=pkey, project_id=eff_pid, all_projects=False):
            continue
        done_path = tdir / "DONE.json"
        stopped_path = tdir / "STOPPED.json"
        has_done = done_path.exists()
        has_stopped = stopped_path.exists()
        exec_target = str(meta.get("execution_target") or "local")

        if has_done:
            done_obj = read_json(done_path) or {}
            status = f"done:{done_obj.get('status') or 'ok'}"
        elif has_stopped:
            stopped_obj = read_json(stopped_path) or {}
            status = f"stopped:{stopped_obj.get('error_class') or stopped_obj.get('reason') or 'stopped'}"
        elif _is_queued_meta(meta):
            deps = [str(d) for d in (meta.get("depends_on") or []) if str(d).strip()]
            status = f"queued (waiting on: {', '.join(deps)})" if deps else "queued"
        elif exec_target != "local":
            status = f"active_remote:{exec_target}"
        else:
            status = "active"

        created_ts = float(meta.get("created_ts") or 0.0) or _parse_iso_ts(meta.get("created_at"))
        if has_done or has_stopped:
            finished_raw.append((created_ts, tdir, meta, status))
        else:
            active_raw.append((created_ts, tdir, meta, status))

    active_raw.sort(key=lambda row: row[0], reverse=True)
    finished_raw.sort(key=lambda row: row[0], reverse=True)

    def _serialize_task(created_ts: float, tdir: Path, meta: dict[str, Any], status: str) -> dict[str, Any]:
        exec_target = str(meta.get("execution_target") or "local")
        cid = str(meta.get("conversation_id") or "")
        wt_merged, wt_unmerged_commits, branch_exists = _worktree_merge_status(
            meta,
            offline=bool(offline),
        )
        return {
            "task_id": str(meta.get("task_id") or tdir.name),
            "title": str(meta.get("title") or tdir.name),
            "status": status,
            "mode": str(meta.get("mode") or ""),
            "access": str(meta.get("access") or ""),
            "model": str(meta.get("model") or ""),
            "execution_target": exec_target,
            "conversation_id": cid,
            "link": (
                f"conversation://{cid}"
                if exec_target == "local" and cid and not _is_queued_meta(meta)
                else None
            ),
            "worktree_branch": str(meta.get("worktree_branch") or "") or None,
            "worktree_path": str(meta.get("worktree_path") or "") or None,
            "worktree_merged": wt_merged,
            "worktree_unmerged_commits": wt_unmerged_commits,
            "branch_exists": branch_exists,
            "created_at": str(meta.get("created_at") or ""),
            "created_ts": created_ts,
        }

    active_tasks = [_serialize_task(*row) for row in active_raw]
    recent_tasks = [_serialize_task(*row) for row in finished_raw[:eff_limit]]

    active_cooldowns = list_active_cooldowns()
    pol = resolve_archive_policy(cfg)
    mdef = resolve_model_defaults(cfg)
    bpol_default = {
        "max_runtime": int(DEFAULT_USER_CONFIG["default_max_runtime"]),
        "max_tokens": int(DEFAULT_USER_CONFIG["default_max_tokens"]),
        "max_compactions": int(DEFAULT_USER_CONFIG["default_max_compactions"]),
        "action": str(DEFAULT_USER_CONFIG["default_budget_action"]),
    }
    try:
        bpol = resolve_budget_policy(cfg)
    except ValueError:
        bpol = bpol_default
    try:
        mode_policy = resolve_mode_policy(cfg)
    except ValueError:
        mode_policy = {
            "default_mode": str(DEFAULT_USER_CONFIG["default_mode"]),
            "enforce_swarm": bool(DEFAULT_USER_CONFIG["enforce_swarm"]),
        }
    effective_config = {
        "default_mode": mode_policy["default_mode"],
        "enforce_swarm": mode_policy["enforce_swarm"],
        "default_model": mdef["model"],
        "default_fallback_model": mdef["fallback_model"],
        "default_verifier_model": mdef["verifier_model"],
        "default_cross_verify": mdef["cross_verify"],
        "auto_archive": pol["auto_archive"],
        "auto_archive_on_resume": pol["auto_archive_on_resume"],
        "auto_archive_keep_last": pol["auto_archive_keep_last"],
        "default_max_runtime": bpol["max_runtime"],
        "default_max_tokens": bpol["max_tokens"],
        "default_max_compactions": bpol["max_compactions"],
        "default_budget_action": bpol["action"],
    }

    if offline:
        uncleaned_paths: set[str] = set()
        for _, _, meta, _ in finished_raw:
            wt_raw = str(meta.get("worktree_path") or "").strip()
            if not wt_raw or meta.get("worktree_cleaned_at"):
                continue
            uncleaned_paths.add(os.path.normpath(wt_raw))
        hygiene = {
            "uncleaned_count": len(uncleaned_paths),
            "uncleaned_mb": 0.0,
            "warning": None,
            "worktrees": [],
        }
    else:
        hygiene = collect_worktree_hygiene(
            project_id=eff_pid,
            cwd=repo_root,
            project_key_filter=pkey if project_key_override else None,
        )
    digest: dict[str, Any] = {
        "offline": bool(offline),
        "project_key": pkey,
        "cwd": str(repo_root),
        "project_config_file": str(cfg_dir / ".swarmer.json") if cfg_dir else None,
        "invariants": invariants,
        "memory_entries": memory_entries,
        "active_tasks": active_tasks,
        "recent_tasks": recent_tasks,
        "active_cooldowns": active_cooldowns,
        "effective_config": effective_config,
        "worktree_hygiene": {
            "uncleaned_count": hygiene["uncleaned_count"],
            "uncleaned_mb": hygiene["uncleaned_mb"],
            "warning": hygiene["warning"],
            "worktrees": hygiene["worktrees"],
        },
    }
    digest["markdown"] = _build_bootstrap_markdown(digest, eff_limit)
    return digest


def _detect_test_command(target_dir: Path) -> str | None:
    if (target_dir / "pytest.ini").is_file():
        return "pytest"
    pyproject = target_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            content = pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""
        if _PYTEST_HINT_RE.search(content):
            return "pytest"
    if (target_dir / "Cargo.toml").is_file():
        return "cargo test"
    if (target_dir / "go.mod").is_file():
        return "go test ./..."
    if (target_dir / "package.json").is_file():
        return "npm test"
    tests_dir = target_dir / "tests"
    if tests_dir.is_dir():
        try:
            if any(p.is_file() for p in tests_dir.rglob("test_*.py")):
                return "python3 -m unittest discover -s tests -v"
        except OSError:
            pass
    return None


def detect_init_config(
    cwd: str | Path | None = None,
    with_gate: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Detect repository layout and test command, and generate `.swarmer.json`.

    Refuses to overwrite an existing `.swarmer.json` unless `force=True`
    (returns `ok=False`, `exit_code=2`). With `dry_run=True`, returns the
    generated config without writing to disk.
    """
    root = Path(cwd or os.getcwd()).resolve()
    cfg_path = root / ".swarmer.json"
    existed = cfg_path.exists()

    cwd_is_git = (root / ".git").exists() or is_git_repo(root)
    git_repo_candidates: list[str] = []
    selected_git_repo: str | None = None

    if not cwd_is_git and root.is_dir():
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for child in children:
            if not child.is_dir():
                continue
            if child.name.startswith(".") or child.name in _IGNORED_SCAN_DIRS:
                continue
            if (child / ".git").exists():
                git_repo_candidates.append(child.name)
        if len(git_repo_candidates) == 1:
            selected_git_repo = git_repo_candidates[0]

    target_dir = (root / selected_git_repo) if selected_git_repo else root
    detected_test_cmd = _detect_test_command(target_dir)

    config: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "auto_archive": str(DEFAULT_USER_CONFIG["auto_archive"]),
        "auto_archive_on_resume": bool(DEFAULT_USER_CONFIG["auto_archive_on_resume"]),
        "auto_archive_keep_last": int(DEFAULT_USER_CONFIG["auto_archive_keep_last"]),
        "preflight": {
            "min_free_disk_gb": DEFAULT_PREFLIGHT["min_free_disk_gb"],
            "min_avail_ram_gb": DEFAULT_PREFLIGHT["min_avail_ram_gb"],
            "max_load_per_cpu": DEFAULT_PREFLIGHT["max_load_per_cpu"],
        },
    }
    if selected_git_repo:
        config["git_repo"] = selected_git_repo
    if with_gate and detected_test_cmd:
        config["complete_gate_cmd"] = detected_test_cmd

    if existed and not force and not dry_run:
        return {
            "ok": False,
            "exit_code": 2,
            "error": f"{cfg_path} already exists; pass --force to overwrite.",
            "dry_run": False,
            "written": False,
            "overwritten": False,
            "already_exists": True,
            "config_path": str(cfg_path),
            "cwd": str(root),
            "is_git_repo": cwd_is_git,
            "git_repo": selected_git_repo,
            "git_repo_candidates": git_repo_candidates,
            "detected_test_cmd": detected_test_cmd,
            "with_gate": bool(with_gate),
            "config": config,
        }

    written = False
    if not dry_run:
        atomic_write_json(cfg_path, config)
        written = True

    return {
        "ok": True,
        "exit_code": 0,
        "dry_run": bool(dry_run),
        "written": written,
        "overwritten": bool(existed and written),
        "already_exists": existed,
        "config_path": str(cfg_path),
        "cwd": str(root),
        "is_git_repo": cwd_is_git,
        "git_repo": selected_git_repo,
        "git_repo_candidates": git_repo_candidates,
        "detected_test_cmd": detected_test_cmd,
        "with_gate": bool(with_gate),
        "config": config,
    }


def _extract_hook_script_paths(hooks_data: dict[str, Any], proot: Path) -> list[str]:
    missing: list[str] = []
    for _hook_name, hook_cfg in hooks_data.items():
        if not isinstance(hook_cfg, dict):
            continue
        for _event_name, handlers in hook_cfg.items():
            if not isinstance(handlers, list):
                continue
            for handler in handlers:
                if not isinstance(handler, dict):
                    continue
                cmd = str(handler.get("command") or "").strip()
                if not cmd:
                    continue
                try:
                    tokens = shlex.split(cmd)
                except ValueError:
                    missing.append(f"unparseable hook command: {cmd}")
                    continue
                for tok in tokens:
                    if tok.startswith("./") or tok.endswith(_SCRIPT_EXTS):
                        cand = Path(tok)
                        resolved = cand if cand.is_absolute() else (proot / cand)
                        if not resolved.is_file():
                            missing.append(f"missing hook script: {tok}")
    return missing


def _check_plugin_files(proot: Path) -> dict[str, Any]:
    issues: list[str] = []
    pjson = proot / "plugin.json"
    if not pjson.is_file():
        issues.append("missing plugin.json")
    else:
        try:
            pdata = json.loads(pjson.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            issues.append(f"invalid plugin.json: {exc}")
        else:
            if not isinstance(pdata, dict):
                issues.append("plugin.json must be a JSON object")
            else:
                if not str(pdata.get("name") or "").strip():
                    issues.append("plugin.json missing non-empty `name`")
                if not str(pdata.get("version") or "").strip():
                    issues.append("plugin.json missing non-empty `version`")

    hjson = proot / "hooks.json"
    if not hjson.is_file():
        issues.append("missing hooks.json")
    else:
        try:
            hdata = json.loads(hjson.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            issues.append(f"invalid hooks.json: {exc}")
        else:
            if not isinstance(hdata, dict):
                issues.append("hooks.json must be a JSON object")
            else:
                issues.extend(_extract_hook_script_paths(hdata, proot))

    for rel in ("skills/swarmer/SKILL.md", "skills/swarmer-runner/SKILL.md"):
        sp = proot / rel
        if not sp.is_file():
            issues.append(f"missing {rel}")
        else:
            try:
                if sp.stat().st_size == 0:
                    issues.append(f"empty {rel}")
            except OSError as exc:
                issues.append(f"unreadable {rel}: {exc}")

    if issues:
        return {
            "name": "plugin_files",
            "status": "error",
            "detail": "; ".join(issues),
            "issues": issues,
        }
    return {
        "name": "plugin_files",
        "status": "ok",
        "detail": "plugin.json, hooks.json, hook scripts, and SKILL.md files valid",
        "issues": [],
    }


def run_doctor(
    plugin_root: str | Path,
    cwd: str | Path | None = None,
    all_targets: bool = False,
    probe_target_fn: Callable[[str, dict[str, Any], Path], dict[str, Any]] | None = None,
    rpc_check_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run local and optional remote health checks for Swarmer."""
    proot = Path(plugin_root).resolve()
    repo_root = Path(cwd or os.getcwd()).resolve()
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []

    def _record(entry: dict[str, Any]) -> None:
        checks.append(entry)
        st = entry.get("status")
        if st == "warn":
            warnings.append(f"{entry['name']}: {entry['detail']}")
        elif st == "error":
            errors.append(f"{entry['name']}: {entry['detail']}")

    # 1. plugin_files
    _record(_check_plugin_files(proot))

    # 2. agy_validate
    agy_bin = shutil.which("agy")
    if not agy_bin:
        _record({"name": "agy_validate", "status": "skipped", "detail": "agy not found on PATH"})
    else:
        try:
            res = subprocess.run(
                [agy_bin, "plugin", "validate", "--strict", str(proot)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if res.returncode == 0:
                _record(
                    {
                        "name": "agy_validate",
                        "status": "ok",
                        "detail": "agy plugin validate --strict passed",
                    }
                )
            else:
                out = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
                tail = " | ".join(out.splitlines()[-5:])[:300]
                _record(
                    {
                        "name": "agy_validate",
                        "status": "error",
                        "detail": f"exit {res.returncode}: {tail or 'validation failed'}",
                    }
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _record({"name": "agy_validate", "status": "error", "detail": str(exc)})

    # 3. conversation_rpc
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    ls_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not ls_csrf:
        _record(
            {
                "name": "conversation_rpc",
                "status": "skipped",
                "detail": "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN unset",
            }
        )
    else:
        try:
            if rpc_check_fn is not None:
                rpc_check_fn()
            else:
                conversation_rpc("ListConversations", {"pageSize": 1}, timeout=10)
            _record(
                {
                    "name": "conversation_rpc",
                    "status": "ok",
                    "detail": "ConversationService/ListConversations reachable",
                }
            )
        except Exception as exc:  # noqa: BLE001
            _record({"name": "conversation_rpc", "status": "error", "detail": str(exc)})

    # 4. git
    try:
        gres = subprocess.run(
            ["git", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if gres.returncode == 0:
            _record({"name": "git", "status": "ok", "detail": gres.stdout.strip() or "git available"})
        else:
            detail = (gres.stderr or gres.stdout or f"exit {gres.returncode}").strip()
            _record({"name": "git", "status": "error", "detail": detail})
    except (OSError, subprocess.TimeoutExpired) as exc:
        _record({"name": "git", "status": "error", "detail": str(exc)})

    # Load project config safely for preflight & remote targets
    cfg: dict[str, Any] = {}
    cfg_error: str | None = None
    try:
        cfg, _ = load_project_config(repo_root)
    except RuntimeError as exc:
        cfg_error = str(exc)

    # 5. preflight
    if cfg_error:
        _record(
            {
                "name": "preflight",
                "status": "error",
                "detail": f"invalid project config: {cfg_error}",
                "failures": [cfg_error],
                "warnings": [],
            }
        )
    else:
        pf = check_local_preflight(repo_root, cfg)
        pf_failures = list(pf.get("failures") or [])
        pf_warnings = list(pf.get("warnings") or [])
        metrics = pf.get("metrics") or {}
        summary = (
            f"disk {metrics.get('free_disk_gb', '?')} GiB free ({metrics.get('disk_used_pct', '?')}% used), "
            f"load {metrics.get('load_per_cpu', '?')}/CPU"
        )
        if not pf.get("ok"):
            _record(
                {
                    "name": "preflight",
                    "status": "error",
                    "detail": "; ".join(pf_failures) or summary,
                    "metrics": metrics,
                    "thresholds": pf.get("thresholds") or {},
                    "failures": pf_failures,
                    "warnings": pf_warnings,
                }
            )
        elif pf_warnings:
            _record(
                {
                    "name": "preflight",
                    "status": "warn",
                    "detail": "; ".join(pf_warnings),
                    "metrics": metrics,
                    "thresholds": pf.get("thresholds") or {},
                    "failures": [],
                    "warnings": pf_warnings,
                }
            )
        else:
            _record(
                {
                    "name": "preflight",
                    "status": "ok",
                    "detail": summary,
                    "metrics": metrics,
                    "thresholds": pf.get("thresholds") or {},
                    "failures": [],
                    "warnings": [],
                }
            )

    # 6. cooldowns
    cds = list_active_cooldowns()
    if cds:
        cd_detail = ", ".join(
            f"{c.get('model', '?')} ({c.get('remaining_seconds', '?')}s left)" for c in cds
        )
        _record(
            {
                "name": "cooldowns",
                "status": "warn",
                "detail": f"{len(cds)} active 429 cooldown(s): {cd_detail}",
                "active_cooldowns": cds,
            }
        )
    else:
        _record(
            {
                "name": "cooldowns",
                "status": "ok",
                "detail": "no active model 429 cooldowns",
                "active_cooldowns": [],
            }
        )

    # 7. worktree_hygiene (global disk hygiene; warning only, never fatal)
    hygiene = collect_worktree_hygiene(all_projects=True)
    if hygiene.get("warning"):
        _record(
            {
                "name": "worktree_hygiene",
                "status": "warn",
                "detail": str(hygiene["warning"]),
                "uncleaned_count": hygiene["uncleaned_count"],
                "uncleaned_mb": hygiene["uncleaned_mb"],
            }
        )
    else:
        _record(
            {
                "name": "worktree_hygiene",
                "status": "ok",
                "detail": (
                    f"{hygiene['uncleaned_count']} uncleaned completed/stopped worktree(s) "
                    f"({hygiene['uncleaned_mb']:.2f} MB)"
                ),
                "uncleaned_count": hygiene["uncleaned_count"],
                "uncleaned_mb": hygiene["uncleaned_mb"],
            }
        )

    # 8. remote_targets
    if not all_targets:
        _record(
            {
                "name": "remote_targets",
                "status": "skipped",
                "detail": "pass --all-targets to probe SSH targets",
            }
        )
    elif cfg_error:
        _record(
            {
                "name": "remote_targets",
                "status": "error",
                "detail": f"cannot read targets: {cfg_error}",
                "targets": [],
            }
        )
    else:
        raw_targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
        if not raw_targets:
            _record(
                {
                    "name": "remote_targets",
                    "status": "ok",
                    "detail": "no remote targets configured",
                    "targets": [],
                }
            )
        elif probe_target_fn is None:
            _record(
                {
                    "name": "remote_targets",
                    "status": "skipped",
                    "detail": "no probe_target_fn supplied",
                    "targets": [],
                }
            )
        else:
            probed: list[dict[str, Any]] = []
            target_issues: list[str] = []
            for tname, tcfg in sorted(raw_targets.items()):
                if not isinstance(tcfg, dict):
                    probed.append({"target": tname, "reachable": False, "error": "invalid target config"})
                    target_issues.append(f"{tname} invalid config")
                    continue
                try:
                    pres = probe_target_fn(tname, tcfg, repo_root)
                except Exception as exc:  # noqa: BLE001
                    pres = {"target": tname, "reachable": False, "error": str(exc)}
                probed.append(pres)
                if not pres.get("reachable"):
                    target_issues.append(f"{tname} unreachable ({pres.get('error') or 'ssh error'})")
                else:
                    if pres.get("preflight_ok") is False:
                        target_issues.append(f"{tname} preflight failed")
                    drifted = pres.get("drifted_files") or []
                    if drifted:
                        target_issues.append(f"{tname} drift: {', '.join(str(x) for x in drifted[:5])}")
            if target_issues:
                _record(
                    {
                        "name": "remote_targets",
                        "status": "warn",
                        "detail": "; ".join(target_issues),
                        "targets": probed,
                    }
                )
            else:
                _record(
                    {
                        "name": "remote_targets",
                        "status": "ok",
                        "detail": f"{len(probed)} target(s) reachable and in sync",
                        "targets": probed,
                    }
                )

    healthy = len(errors) == 0
    return {
        "healthy": healthy,
        "exit_code": 0 if healthy else 1,
        "plugin_root": str(proot),
        "cwd": str(repo_root),
        "checks": checks,
        "warnings": warnings,
        "errors": errors,
    }


def _extract_duration_seconds(meta: dict[str, Any], rec: dict[str, Any]) -> float | None:
    for key in ("duration_seconds", "elapsed_seconds"):
        val = rec.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return float(val)
    created_ts = float(meta.get("created_ts") or 0.0) or _parse_iso_ts(meta.get("created_at"))
    end_ts = (
        _parse_iso_ts(rec.get("completed_ts"))
        or _parse_iso_ts(rec.get("stopped_ts"))
        or _parse_iso_ts(rec.get("completed_at"))
        or _parse_iso_ts(rec.get("stopped_at"))
    )
    if created_ts > 0 and end_ts > created_ts:
        return round(end_ts - created_ts, 3)
    return None


def compute_stats(
    cwd: str | Path | None = None,
    project_id: str | None = None,
    days: float = 0,
    all_projects: bool = False,
) -> dict[str, Any]:
    """Aggregate task outcomes, breakdowns, durations, token/context totals, and worktree hygiene.

    `success_rate_pct` uses denominator `finished = done_ok + done_partial +
    done_blocked + done_failed + stopped` (0.0 when `finished == 0`).
    """
    repo_root = Path(cwd or os.getcwd()).resolve()
    eff_pid_raw, pkey = resolve_project_identity(project_id, str(repo_root))
    eff_pid = eff_pid_raw or None
    cutoff_ts = (time.time() - float(days) * 86400.0) if days and float(days) > 0 else 0.0

    counts = {
        "total": 0,
        "done_ok": 0,
        "done_partial": 0,
        "done_blocked": 0,
        "done_failed": 0,
        "stopped": 0,
        "queued": 0,
        "running": 0,
    }
    by_mode: dict[str, int] = {}
    by_model: dict[str, int] = {}
    by_target: dict[str, int] = {}
    by_error_class: dict[str, int] = {}
    durations: list[float] = []

    total_input_tokens = 0
    total_cache_read_tokens = 0
    total_output_tokens = 0
    total_compactions = 0
    max_peak_context_tokens = 0
    budget_warnings_count = 0

    for tdir in sorted(tasks_dir().iterdir(), key=lambda p: p.name):
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not isinstance(meta, dict):
            continue
        if not _task_matches_project(meta, pkey=pkey, project_id=eff_pid, all_projects=all_projects):
            continue
        if cutoff_ts > 0:
            created_ts = float(meta.get("created_ts") or 0.0) or _parse_iso_ts(meta.get("created_at"))
            if created_ts < cutoff_ts:
                continue

        counts["total"] += 1
        mode = str(meta.get("mode") or "unknown")
        model = str(meta.get("model") or "unknown")
        target = str(meta.get("execution_target") or "local")
        by_mode[mode] = by_mode.get(mode, 0) + 1
        by_model[model] = by_model.get(model, 0) + 1
        by_target[target] = by_target.get(target, 0) + 1

        done_path = tdir / "DONE.json"
        stopped_path = tdir / "STOPPED.json"
        rec: dict[str, Any] | None = None
        if done_path.exists():
            rec = read_json(done_path) or {}
            status = str(rec.get("status") or "ok").strip().lower()
            if status == "ok":
                counts["done_ok"] += 1
            elif status == "partial":
                counts["done_partial"] += 1
            elif status == "blocked":
                counts["done_blocked"] += 1
            else:
                counts["done_failed"] += 1
            if rec.get("error_class"):
                ec = str(rec["error_class"])
                by_error_class[ec] = by_error_class.get(ec, 0) + 1
        elif stopped_path.exists():
            rec = read_json(stopped_path) or {}
            counts["stopped"] += 1
            ec = str(rec.get("error_class") or rec.get("reason") or "unknown")
            by_error_class[ec] = by_error_class.get(ec, 0) + 1
        elif _is_queued_meta(meta):
            counts["queued"] += 1
        else:
            counts["running"] += 1

        bw = meta.get("budget_warnings")
        if (not isinstance(bw, list) or not bw) and isinstance(rec, dict):
            bw = rec.get("budget_warnings")
        if isinstance(bw, list):
            budget_warnings_count += len(bw)

        if rec is not None:
            dur = _extract_duration_seconds(meta, rec)
            if dur is not None:
                durations.append(dur)
            tok = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
            total_input_tokens += int(tok.get("total_input_tokens") or rec.get("total_input_tokens") or 0)
            total_cache_read_tokens += int(
                tok.get("total_cache_read_tokens") or rec.get("total_cache_read_tokens") or 0
            )
            total_output_tokens += int(tok.get("total_output_tokens") or rec.get("total_output_tokens") or 0)
            total_compactions += int(tok.get("total_compactions") or rec.get("total_compactions") or 0)
            peak = int(tok.get("max_context_tokens") or rec.get("max_context_tokens") or 0)
            if peak > max_peak_context_tokens:
                max_peak_context_tokens = peak

    finished = (
        counts["done_ok"]
        + counts["done_partial"]
        + counts["done_blocked"]
        + counts["done_failed"]
        + counts["stopped"]
    )
    success_rate_pct = round((counts["done_ok"] / finished) * 100.0, 1) if finished > 0 else 0.0

    if durations:
        dur_stats = {
            "avg": round(sum(durations) / len(durations), 2),
            "median": round(float(statistics.median(durations)), 2),
            "max": round(max(durations), 2),
            "samples": len(durations),
        }
    else:
        dur_stats = {"avg": 0.0, "median": 0.0, "max": 0.0, "samples": 0}

    hygiene = collect_worktree_hygiene(
        project_id=eff_pid,
        cwd=repo_root,
        project_key_filter=None if all_projects else (pkey if eff_pid is None else None),
        all_projects=all_projects,
    )

    return {
        "project_key": None if all_projects else pkey,
        "all_projects": bool(all_projects),
        "days": days,
        **counts,
        "finished": finished,
        "success_rate_pct": success_rate_pct,
        "success_rate_basis": "done_ok / (done_ok + done_partial + done_blocked + done_failed + stopped)",
        "by_mode": dict(sorted(by_mode.items())),
        "by_model": dict(sorted(by_model.items())),
        "by_target": dict(sorted(by_target.items())),
        "by_error_class": dict(sorted(by_error_class.items())),
        "duration_seconds": dur_stats,
        "total_input_tokens": total_input_tokens,
        "total_cache_read_tokens": total_cache_read_tokens,
        "total_output_tokens": total_output_tokens,
        "total_compactions": total_compactions,
        "max_peak_context_tokens": max_peak_context_tokens,
        "budget_warnings_count": budget_warnings_count,
        "worktree_hygiene": {
            "uncleaned_count": hygiene["uncleaned_count"],
            "uncleaned_mb": hygiene["uncleaned_mb"],
            "warning": hygiene["warning"],
        },
    }
