#!/usr/bin/env python3
"""Git nested-repo/worktree lifecycle, worktree hygiene, resource pre-flight,
completion gates, and freshness-stamped workspace pulse generation for Swarmer v1.3."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from swarmer_common import now_iso, project_key, read_json, state_root, tasks_dir

DEFAULT_PREFLIGHT: dict[str, float] = {
    "min_free_disk_gb": 2.0,
    "min_avail_ram_gb": 0.5,
    "max_load_per_cpu": 4.0,
}

WORKTREE_WARN_COUNT = 3
WORKTREE_WARN_MB = 500.0

_WARN_LINE_RE = re.compile(r"\b(STALE|DRIFT|WARN|WARNING|ERROR|ENOSPC|FULL)\b", re.IGNORECASE)


def _run_git(repo: Path, args: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_git_repo(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        res = _run_git(path, ["rev-parse", "--is-inside-work-tree"], timeout=5)
        return res.returncode == 0 and res.stdout.strip() == "true"
    except (OSError, subprocess.TimeoutExpired):
        return False


def resolve_git_repo(
    workspace_root: Path,
    config: dict[str, Any],
    config_dir: Path | None,
) -> Path | None:
    """Resolve the effective git repository root, respecting `.swarmer.json` `git_repo`."""
    explicit = str(config.get("git_repo") or "").strip()
    if explicit:
        base = config_dir if config_dir is not None else workspace_root
        candidate = (base / explicit).expanduser().resolve()
        if not is_git_repo(candidate):
            raise RuntimeError(
                f".swarmer.json git_repo `{explicit}` resolved to `{candidate}`, "
                "which is not a valid git repository."
            )
        return candidate

    if not is_git_repo(workspace_root):
        return None
    try:
        res = _run_git(workspace_root, ["rev-parse", "--show-toplevel"], timeout=5)
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return workspace_root.resolve()


def git_head_sha(repo: Path) -> str:
    try:
        res = _run_git(repo, ["rev-parse", "HEAD"], timeout=5)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def git_branch(repo: Path) -> str:
    try:
        res = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def git_head_summary(repo: Path) -> dict[str, str]:
    sha = git_head_sha(repo)
    branch = git_branch(repo)
    if not sha:
        return {"sha": "", "short_sha": "", "branch": branch or "(unborn)", "subject": "(no commits)", "age": ""}
    try:
        res = _run_git(repo, ["show", "-s", "--format=%h%x1f%s%x1f%cr", "HEAD"], timeout=5)
        parts = res.stdout.strip().split("\x1f") if res.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        parts = []
    return {
        "sha": sha,
        "short_sha": parts[0] if len(parts) > 0 else sha[:9],
        "branch": branch,
        "subject": parts[1][:80] if len(parts) > 1 else "",
        "age": parts[2] if len(parts) > 2 else "",
    }


def git_dirty_files(repo: Path) -> list[str]:
    """Return list of dirty/untracked file paths from `git status --porcelain`."""
    try:
        res = _run_git(repo, ["status", "--porcelain"], timeout=10)
        if res.returncode != 0:
            return []
        files: list[str] = []
        for line in res.stdout.splitlines():
            if len(line) < 4:
                continue
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            if path_part.startswith('"') and path_part.endswith('"'):
                path_part = path_part[1:-1]
            if path_part:
                files.append(path_part)
        return files
    except (OSError, subprocess.TimeoutExpired):
        return []


def git_commits_since(repo: Path, base_sha: str, head_sha: str = "HEAD") -> int:
    if not base_sha:
        return 0
    try:
        res = _run_git(repo, ["rev-list", "--count", f"{base_sha}..{head_sha}"], timeout=10)
        return int(res.stdout.strip()) if res.returncode == 0 else 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def git_changed_files_since(repo: Path, base_sha: str) -> list[str]:
    """Union of files changed in commits since `base_sha` and current working-tree dirty files."""
    changed: set[str] = set(git_dirty_files(repo))
    head = git_head_sha(repo)
    if base_sha and head and base_sha != head:
        try:
            res = _run_git(repo, ["diff", "--name-only", f"{base_sha}..{head}"], timeout=10)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    s = line.strip()
                    if s:
                        changed.add(s)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return sorted(changed)


def git_diff_stat(repo: Path, base_sha: str = "", max_lines: int = 30) -> str:
    """Compact git status + diff stat snapshot for clean continuation briefs."""
    parts: list[str] = []
    try:
        st = _run_git(repo, ["status", "--short"], timeout=10)
        if st.returncode == 0 and st.stdout.strip():
            lines = st.stdout.strip().splitlines()[:max_lines]
            parts.append("Working tree (`git status --short`):\n" + "\n".join(lines))
    except (OSError, subprocess.TimeoutExpired):
        pass

    head = git_head_sha(repo)
    if base_sha and head and base_sha != head:
        try:
            lg = _run_git(repo, ["log", "--oneline", f"{base_sha}..{head}"], timeout=10)
            if lg.returncode == 0 and lg.stdout.strip():
                lines = lg.stdout.strip().splitlines()[:15]
                parts.append("Commits since base_sha:\n" + "\n".join(lines))
            ds = _run_git(repo, ["diff", "--stat", f"{base_sha}..{head}"], timeout=10)
            if ds.returncode == 0 and ds.stdout.strip():
                lines = ds.stdout.strip().splitlines()[:max_lines]
                parts.append("Committed diff stat:\n" + "\n".join(lines))
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            ds = _run_git(repo, ["diff", "--stat"], timeout=10)
            if ds.returncode == 0 and ds.stdout.strip():
                lines = ds.stdout.strip().splitlines()[:max_lines]
                parts.append("Uncommitted diff stat:\n" + "\n".join(lines))
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "\n\n".join(parts)


def _format_cmd_template(template: str, values: dict[str, str]) -> str:
    """Safely substitute `{key}` placeholders using `shlex.quote`."""
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return shlex.quote(values[key])
        return match.group(0)

    return re.sub(r"\{([a-zA-Z0-9_]+)\}", repl, template)


def create_worktree(
    workspace_root: Path,
    git_repo_root: Path,
    task_id: str,
    config: dict[str, Any],
) -> tuple[Path, str]:
    """Create an isolated worktree using optional `.swarmer.json` hook or native git."""
    wt_root = state_root() / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    default_wt_path = wt_root / task_id
    branch = f"swarmer/{task_id}"

    custom_cmd = str(config.get("worktree_create_cmd") or "").strip()
    if custom_cmd:
        values = {
            "task_id": task_id,
            "branch": branch,
            "worktree_path": str(default_wt_path),
            "repo_root": str(git_repo_root),
            "workspace_root": str(workspace_root),
        }
        cmd = _format_cmd_template(custom_cmd, values)
        env = os.environ.copy()
        env.update(
            {
                "SWARMER_TASK_ID": task_id,
                "SWARMER_BRANCH": branch,
                "SWARMER_DEFAULT_WORKTREE_PATH": str(default_wt_path),
                "SWARMER_REPO_ROOT": str(git_repo_root),
                "SWARMER_WORKSPACE_ROOT": str(workspace_root),
            }
        )
        try:
            res = subprocess.run(
                cmd,
                shell=True,
                cwd=str(workspace_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"worktree_create_cmd timed out after 120s: {cmd}") from exc
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()[:500]
            raise RuntimeError(f"worktree_create_cmd failed (exit {res.returncode}): {detail}")

        detected_path: Path | None = None
        for line in reversed(res.stdout.splitlines()):
            s = line.strip()
            if not s:
                continue
            if s.startswith("WORKTREE_PATH="):
                detected_path = Path(s.split("=", 1)[1].strip()).expanduser().resolve()
                break
            cand = Path(s).expanduser()
            if cand.is_dir():
                detected_path = cand.resolve()
                break
        wt_path = detected_path or default_wt_path
        if not wt_path.is_dir():
            raise RuntimeError(
                f"worktree_create_cmd succeeded but worktree directory `{wt_path}` does not exist. "
                "Print `WORKTREE_PATH=/abs/path` to stdout or create SWARMER_DEFAULT_WORKTREE_PATH."
            )
        return wt_path, branch

    res = _run_git(
        git_repo_root,
        ["worktree", "add", "-b", branch, str(default_wt_path)],
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {res.stderr.strip() or res.stdout.strip()}")
    return default_wt_path, branch


def _estimate_dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        res = subprocess.run(
            ["du", "-sb", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.split()[0])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return 0


def _safe_dir_bytes(path: Path) -> int:
    """Safely sum regular file sizes inside `path` without following symlinks."""
    try:
        if path.is_symlink() or not path.is_dir():
            return 0
    except OSError:
        return 0

    total = 0
    seen_inodes: set[tuple[int, int]] = set()
    try:
        for dirpath, _dirnames, filenames in os.walk(path, followlinks=False, onerror=lambda _err: None):
            for name in filenames:
                fpath = os.path.join(dirpath, name)
                try:
                    st = os.lstat(fpath)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen_inodes:
                    continue
                seen_inodes.add(key)
                total += st.st_size
    except OSError:
        return total
    return total


def collect_worktree_hygiene(
    tasks_root: Path | None = None,
    project_id: str | None = None,
    cwd: str | Path | None = None,
    project_key_filter: str | None = None,
    all_projects: bool = False,
    count_threshold: int = WORKTREE_WARN_COUNT,
    mb_threshold: float = WORKTREE_WARN_MB,
) -> dict[str, Any]:
    """Scan completed/stopped tasks whose `worktree_path` still exists on disk.

    Skips broken symlinks and permission errors, and never follows symlinks
    outside each worktree directory.
    """
    root = Path(tasks_root) if tasks_root is not None else tasks_dir()
    if not root.exists():
        return {
            "uncleaned_count": 0,
            "uncleaned_bytes": 0,
            "uncleaned_mb": 0.0,
            "worktrees": [],
            "warning": None,
        }

    filter_mode = "all"
    target_pid = ""
    target_pkey = ""
    if not all_projects:
        if project_key_filter:
            filter_mode = "pkey"
            target_pkey = str(project_key_filter).strip()
        elif project_id is not None and str(project_id).strip():
            filter_mode = "pid_or_pkey"
            target_pid = str(project_id).strip()
            target_pkey = project_key(target_pid, str(cwd) if cwd is not None else None)
        elif cwd is not None:
            filter_mode = "pkey"
            target_pkey = project_key(None, str(cwd))

    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        entries = []

    active_wt_paths: set[str] = set()
    candidates_by_wt: dict[str, tuple[float, str, Path, dict[str, Any]]] = {}

    for tdir in entries:
        if not tdir.is_dir():
            continue
        meta = read_json(tdir / "meta.json")
        if not isinstance(meta, dict):
            continue
        wt_str = str(meta.get("worktree_path") or "").strip()
        if not wt_str:
            continue

        done_path = tdir / "DONE.json"
        stopped_path = tdir / "STOPPED.json"
        has_done = done_path.exists()
        has_stopped = stopped_path.exists()
        if not (has_done or has_stopped):
            try:
                active_wt_paths.add(os.path.realpath(wt_str))
            except OSError:
                pass
            continue

        if filter_mode == "pkey" and meta.get("project_key") != target_pkey:
            continue
        if filter_mode == "pid_or_pkey":
            if meta.get("project_id") != target_pid and meta.get("project_key") != target_pkey:
                continue

        wt_path = Path(wt_str)
        try:
            if wt_path.is_symlink() or not wt_path.is_dir():
                continue
            real_wt = os.path.realpath(wt_str)
        except OSError:
            continue

        if has_done:
            done_obj = read_json(done_path) or {}
            status = f"done:{done_obj.get('status') or 'ok'}"
        else:
            stopped_obj = read_json(stopped_path) or {}
            status = f"stopped:{stopped_obj.get('error_class') or stopped_obj.get('reason') or 'stopped'}"

        raw_ts = meta.get("created_ts")
        created_ts = float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else 0.0
        row = {
            "task_id": str(meta.get("task_id") or tdir.name),
            "status": status,
            "worktree_path": wt_str,
            "worktree_branch": str(meta.get("worktree_branch") or ""),
        }
        prev = candidates_by_wt.get(real_wt)
        if prev is None or (created_ts, tdir.name) > (prev[0], prev[1]):
            candidates_by_wt[real_wt] = (created_ts, tdir.name, wt_path, row)

    worktrees: list[dict[str, Any]] = []
    for real_wt, (_ts, _name, wt_path, row) in sorted(candidates_by_wt.items(), key=lambda kv: kv[1][1]):
        if real_wt in active_wt_paths:
            continue
        size_bytes = _safe_dir_bytes(wt_path)
        size_mb = round(size_bytes / (1024 * 1024), 2)
        worktrees.append(
            {
                **row,
                "size_bytes": size_bytes,
                "size_mb": size_mb,
            }
        )

    uncleaned_count = len(worktrees)
    uncleaned_bytes = sum(int(w["size_bytes"]) for w in worktrees)
    uncleaned_mb = round(uncleaned_bytes / (1024 * 1024), 2)
    warning: str | None = None
    if uncleaned_count >= count_threshold or uncleaned_mb >= mb_threshold:
        warning = (
            f"{uncleaned_count} uncleaned completed/stopped worktree(s) "
            f"({uncleaned_mb:.2f} MB) still on disk; run `swarmer.py cleanup --done`."
        )

    return {
        "uncleaned_count": uncleaned_count,
        "uncleaned_bytes": uncleaned_bytes,
        "uncleaned_mb": uncleaned_mb,
        "worktrees": worktrees,
        "warning": warning,
    }


def _branch_exists(repo: Path, branch: str) -> bool:
    if not branch or not repo.exists():
        return False
    res = _run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], timeout=5)
    return res.returncode == 0


def _is_branch_safely_merged(repo: Path, branch: str, base_sha: str) -> tuple[bool, int]:
    """Return `(safe_to_delete, unmerged_commits_count)`."""
    if not _branch_exists(repo, branch):
        return True, 0
    # 1. Zero new commits since spawn base_sha -> nothing to lose
    if base_sha:
        ahead_base = git_commits_since(repo, base_sha, branch)
        if ahead_base == 0:
            return True, 0
    # 2. Branch is an ancestor of current repo HEAD -> merged
    anc = _run_git(repo, ["merge-base", "--is-ancestor", branch, "HEAD"], timeout=10)
    if anc.returncode == 0:
        return True, 0
    # Count unmerged commits relative to HEAD
    cnt = _run_git(repo, ["rev-list", "--count", f"HEAD..{branch}"], timeout=10)
    unmerged = int(cnt.stdout.strip()) if cnt.returncode == 0 and cnt.stdout.strip().isdigit() else 1
    return unmerged == 0, unmerged


def cleanup_worktree(
    meta: dict[str, Any],
    config: dict[str, Any],
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely remove a task's worktree and branch (fail-closed on dirty/unmerged unless `force`)."""
    task_id = meta["task_id"]
    wt_str = str(meta.get("worktree_path") or "").strip()
    branch = str(meta.get("worktree_branch") or "").strip()
    repo_str = str(meta.get("git_repo_root") or meta.get("cwd") or "").strip()
    workspace_str = str(meta.get("cwd") or repo_str).strip()
    base_sha = str(meta.get("base_sha") or "").strip()

    if not wt_str:
        return {"task_id": task_id, "action": "skipped_no_worktree"}

    wt_path = Path(wt_str)
    repo_path = Path(repo_str) if repo_str else None
    workspace_path = Path(workspace_str) if workspace_str else repo_path

    wt_exists = wt_path.exists()
    branch_exists = bool(repo_path and branch and _branch_exists(repo_path, branch))
    if not wt_exists and not branch_exists:
        return {"task_id": task_id, "action": "already_clean", "worktree_path": wt_str}

    if not force:
        if wt_exists and is_git_repo(wt_path):
            dirty = git_dirty_files(wt_path)
            if dirty:
                return {
                    "task_id": task_id,
                    "action": "skipped_dirty",
                    "worktree_path": wt_str,
                    "branch": branch,
                    "dirty_count": len(dirty),
                    "dirty_sample": dirty[:10],
                }
        if repo_path and branch_exists:
            safe_merged, unmerged_count = _is_branch_safely_merged(repo_path, branch, base_sha)
            if not safe_merged:
                return {
                    "task_id": task_id,
                    "action": "skipped_unmerged",
                    "worktree_path": wt_str,
                    "branch": branch,
                    "unmerged_commits": unmerged_count,
                }

    est_bytes = _estimate_dir_bytes(wt_path) if wt_exists else 0
    if dry_run:
        return {
            "task_id": task_id,
            "action": "would_remove",
            "worktree_path": wt_str,
            "branch": branch,
            "estimated_bytes": est_bytes,
        }

    custom_cmd = str(config.get("worktree_cleanup_cmd") or "").strip()
    if custom_cmd and workspace_path and repo_path:
        values = {
            "task_id": task_id,
            "branch": branch,
            "worktree_path": wt_str,
            "repo_root": str(repo_path),
            "workspace_root": str(workspace_path),
        }
        cmd = _format_cmd_template(custom_cmd, values)
        env = os.environ.copy()
        env.update(
            {
                "SWARMER_TASK_ID": task_id,
                "SWARMER_BRANCH": branch,
                "SWARMER_WORKTREE_PATH": wt_str,
                "SWARMER_REPO_ROOT": str(repo_path),
                "SWARMER_WORKSPACE_ROOT": str(workspace_path),
                "SWARMER_FORCE": "1" if force else "0",
            }
        )
        res = subprocess.run(
            cmd,
            shell=True,
            cwd=str(workspace_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if res.returncode != 0:
            return {
                "task_id": task_id,
                "action": "error",
                "error": f"worktree_cleanup_cmd exit {res.returncode}: {(res.stderr or res.stdout).strip()[:300]}",
            }
        return {
            "task_id": task_id,
            "action": "removed",
            "worktree_path": wt_str,
            "branch": branch,
            "freed_bytes": est_bytes,
        }

    # Built-in git cleanup
    if repo_path and repo_path.exists():
        if wt_exists:
            rm_args = ["worktree", "remove"]
            if force:
                rm_args.append("--force")
            rm_args.append(wt_str)
            res = _run_git(repo_path, rm_args, timeout=30)
            if res.returncode != 0:
                if force:
                    shutil.rmtree(wt_path, ignore_errors=True)
                    _run_git(repo_path, ["worktree", "prune"], timeout=15)
                else:
                    return {
                        "task_id": task_id,
                        "action": "error",
                        "error": (res.stderr or res.stdout).strip()[:300],
                    }
        else:
            _run_git(repo_path, ["worktree", "prune"], timeout=15)

        if branch and _branch_exists(repo_path, branch):
            flag = "-D" if force else "-d"
            br_res = _run_git(repo_path, ["branch", flag, branch], timeout=15)
            if br_res.returncode != 0 and not force:
                # If base_sha..branch == 0 commits and HEAD moved on a detached/different branch, -D is safe
                if base_sha and git_commits_since(repo_path, base_sha, branch) == 0:
                    _run_git(repo_path, ["branch", "-D", branch], timeout=15)

    return {
        "task_id": task_id,
        "action": "removed",
        "worktree_path": wt_str,
        "branch": branch,
        "freed_bytes": est_bytes,
    }


def _git_combined_output(res: subprocess.CompletedProcess[str]) -> str:
    return ((res.stdout or "") + "\n" + (res.stderr or "")).strip()


def inspect_worktree_merge(
    meta: dict[str, Any],
    ff_only: bool = False,
) -> dict[str, Any]:
    """Inspect whether a task worktree branch can be merged into main repo HEAD without modifying disk."""
    branch = str(meta.get("worktree_branch") or "").strip()
    repo_str = str(meta.get("git_repo_root") or "").strip()
    if not branch:
        return {"ok": False, "exit_code": 2, "error": "missing worktree_branch"}
    if not repo_str:
        return {"ok": False, "exit_code": 2, "error": "missing git_repo_root"}

    repo = Path(repo_str)
    if not repo.exists() or not is_git_repo(repo):
        return {"ok": False, "exit_code": 2, "error": f"invalid git repository: {repo_str}"}

    if not _branch_exists(repo, branch):
        if meta.get("merged_at"):
            return {
                "ok": True,
                "exit_code": 0,
                "dry_run": True,
                "action": "already_merged",
                "would_merge": False,
                "already_merged": True,
                "commits_ahead": 0,
                "fast_forward_possible": False,
                "conflict_detected": False,
                "conflict_check": "not_needed",
                "conflict_output": "",
                "diff_stat": "",
                "branch": branch,
                "repo_root": str(repo),
            }
        return {"ok": False, "exit_code": 2, "error": f"branch not found: {branch}"}

    commits_ahead = git_commits_since(repo, "HEAD", branch)
    try:
        is_ancestor = _run_git(repo, ["merge-base", "--is-ancestor", branch, "HEAD"], timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        is_ancestor = False
    already_merged = commits_ahead == 0 and is_ancestor

    try:
        fast_forward_possible = (
            _run_git(repo, ["merge-base", "--is-ancestor", "HEAD", branch], timeout=10).returncode == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        fast_forward_possible = False

    diff_stat = ""
    if not already_merged:
        try:
            ds = _run_git(repo, ["diff", "--stat", f"HEAD...{branch}"], timeout=10)
            if ds.returncode == 0 and ds.stdout.strip():
                diff_stat = "\n".join(ds.stdout.strip().splitlines()[:30])
        except (OSError, subprocess.TimeoutExpired):
            diff_stat = ""

    conflict_detected: bool | None = None
    conflict_output = ""
    conflict_check = "unsupported"
    try:
        mt = _run_git(repo, ["merge-tree", "--write-tree", "HEAD", branch], timeout=30)
        if mt.returncode == 0:
            conflict_detected = False
            conflict_output = ""
            conflict_check = "merge-tree"
        elif mt.returncode == 1:
            conflict_detected = True
            conflict_output = _git_combined_output(mt)[:2000]
            conflict_check = "merge-tree"
        else:
            conflict_detected = None
            conflict_output = ""
            conflict_check = "unsupported"
    except (OSError, subprocess.TimeoutExpired):
        conflict_detected = None
        conflict_output = ""
        conflict_check = "unsupported"

    would_merge = (
        (not already_merged)
        and (conflict_detected is not True)
        and (not ff_only or fast_forward_possible)
    )
    action = "already_merged" if already_merged else ("would_merge" if would_merge else "would_fail")
    return {
        "ok": True,
        "exit_code": 0,
        "dry_run": True,
        "action": action,
        "would_merge": would_merge,
        "already_merged": already_merged,
        "commits_ahead": commits_ahead,
        "fast_forward_possible": fast_forward_possible,
        "conflict_detected": conflict_detected,
        "conflict_check": conflict_check,
        "conflict_output": conflict_output,
        "diff_stat": diff_stat,
        "branch": branch,
        "repo_root": str(repo),
    }


def merge_worktree(
    meta: dict[str, Any],
    config: dict[str, Any],
    ff_only: bool = False,
    squash: bool = False,
    no_cleanup: bool = False,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Merge a task worktree branch into the main repository HEAD with fail-closed safety checks."""
    if ff_only and squash:
        return {
            "ok": False,
            "exit_code": 2,
            "merged": False,
            "error": "cannot combine --ff-only and --squash",
        }

    branch = str(meta.get("worktree_branch") or "").strip()
    repo_str = str(meta.get("git_repo_root") or "").strip()
    if not branch:
        return {"ok": False, "exit_code": 2, "merged": False, "error": "missing worktree_branch"}
    if not repo_str:
        return {"ok": False, "exit_code": 2, "merged": False, "error": "missing git_repo_root"}

    repo = Path(repo_str)
    if not repo.exists() or not is_git_repo(repo):
        return {
            "ok": False,
            "exit_code": 2,
            "merged": False,
            "error": f"invalid git repository: {repo_str}",
        }

    if not force:
        dirty_repo = git_dirty_files(repo)
        if dirty_repo:
            return {
                "ok": False,
                "exit_code": 7,
                "merged": False,
                "action": "dirty_repo",
                "branch": branch,
                "dirty_count": len(dirty_repo),
                "dirty_sample": dirty_repo[:10],
                "error": f"main repository has {len(dirty_repo)} uncommitted/untracked file(s)",
            }
        wt_str = str(meta.get("worktree_path") or "").strip()
        if wt_str:
            wt_path = Path(wt_str)
            if wt_path.exists() and is_git_repo(wt_path):
                dirty_wt = git_dirty_files(wt_path)
                if dirty_wt:
                    return {
                        "ok": False,
                        "exit_code": 7,
                        "merged": False,
                        "action": "dirty_worktree",
                        "branch": branch,
                        "worktree_path": wt_str,
                        "dirty_count": len(dirty_wt),
                        "dirty_sample": dirty_wt[:10],
                        "error": f"worktree has {len(dirty_wt)} uncommitted/untracked file(s)",
                    }

    info = inspect_worktree_merge(meta, ff_only=ff_only)
    if not info.get("ok"):
        res_err = dict(info)
        res_err["merged"] = False
        return res_err

    if info.get("already_merged"):
        if dry_run:
            res_dry = dict(info)
            res_dry["merged"] = False
            res_dry["cleanup_result"] = None
            return res_dry
        cleanup_res = None if no_cleanup else cleanup_worktree(meta, config, force=force)
        return {
            "ok": True,
            "exit_code": 0,
            "merged": False,
            "action": "already_merged",
            "branch": branch,
            "merged_commit": git_head_sha(repo),
            "commits_merged": 0,
            "cleanup_result": cleanup_res,
        }

    if dry_run:
        res_dry = dict(info)
        res_dry["merged"] = False
        return res_dry

    def _abort_and_fail(err_msg: str) -> dict[str, Any]:
        cleanup_cmd = ["reset", "--merge"] if squash else ["merge", "--abort"]
        try:
            _run_git(repo, cleanup_cmd, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
        text = err_msg.strip() or "git merge failed"
        return {
            "ok": False,
            "exit_code": 7,
            "merged": False,
            "action": "conflict_aborted",
            "branch": branch,
            "error": text[:500],
            "conflict_output": text[:2000],
        }

    try:
        if ff_only:
            merge_res = _run_git(repo, ["merge", "--ff-only", branch], timeout=60)
            if merge_res.returncode != 0:
                return _abort_and_fail(
                    _git_combined_output(merge_res)
                    or f"git merge --ff-only failed (exit {merge_res.returncode})"
                )
        elif squash:
            merge_res = _run_git(repo, ["merge", "--squash", branch], timeout=60)
            if merge_res.returncode != 0:
                return _abort_and_fail(
                    _git_combined_output(merge_res)
                    or f"git merge --squash failed (exit {merge_res.returncode})"
                )
            staged = _run_git(repo, ["diff", "--cached", "--quiet"], timeout=15)
            if staged.returncode == 0:
                try:
                    _run_git(repo, ["reset", "--merge"], timeout=15)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                cleanup_res = None if no_cleanup else cleanup_worktree(meta, config, force=force)
                return {
                    "ok": True,
                    "exit_code": 0,
                    "merged": False,
                    "action": "already_merged",
                    "branch": branch,
                    "merged_commit": git_head_sha(repo),
                    "commits_merged": 0,
                    "cleanup_result": cleanup_res,
                }
            if staged.returncode != 1:
                return _abort_and_fail(
                    _git_combined_output(staged)
                    or f"git diff --cached --quiet failed (exit {staged.returncode})"
                )
            title = meta.get("title") or meta["task_id"]
            commit_msg = f"Swarmer: {title} ({meta['task_id']})"
            commit_res = _run_git(repo, ["commit", "-m", commit_msg], timeout=30)
            if commit_res.returncode != 0:
                return _abort_and_fail(
                    _git_combined_output(commit_res)
                    or f"git commit failed after squash (exit {commit_res.returncode})"
                )
        else:
            merge_res = _run_git(repo, ["merge", "--no-edit", branch], timeout=60)
            if merge_res.returncode != 0:
                return _abort_and_fail(
                    _git_combined_output(merge_res)
                    or f"git merge failed (exit {merge_res.returncode})"
                )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _abort_and_fail(str(exc))

    new_head = git_head_sha(repo)
    merged_at = now_iso()
    cleanup_res = None if no_cleanup else cleanup_worktree(meta, config, force=bool(squash or force))
    return {
        "ok": True,
        "exit_code": 0,
        "merged": True,
        "action": "fast_forwarded" if ff_only else ("squashed" if squash else "merged"),
        "branch": branch,
        "merged_commit": new_head,
        "merged_at": merged_at,
        "commits_merged": info["commits_ahead"],
        "cleanup_result": cleanup_res,
    }


def _read_proc_meminfo_gb() -> tuple[float | None, float | None]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None, None
    total_kb: int | None = None
    avail_kb: int | None = None
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None, None
    total_gb = round(total_kb / (1024 * 1024), 2) if total_kb is not None else None
    avail_gb = round(avail_kb / (1024 * 1024), 2) if avail_kb is not None else None
    return avail_gb, total_gb


def check_local_preflight(check_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Inspect local disk, RAM, and CPU load against configured pre-flight thresholds."""
    cfg_pf = config.get("preflight") if isinstance(config.get("preflight"), dict) else {}
    thresholds = {
        "min_free_disk_gb": float(cfg_pf.get("min_free_disk_gb", DEFAULT_PREFLIGHT["min_free_disk_gb"])),
        "min_avail_ram_gb": float(cfg_pf.get("min_avail_ram_gb", DEFAULT_PREFLIGHT["min_avail_ram_gb"])),
        "max_load_per_cpu": float(cfg_pf.get("max_load_per_cpu", DEFAULT_PREFLIGHT["max_load_per_cpu"])),
    }

    target_dir = check_path if check_path.exists() else Path.home()
    usage = shutil.disk_usage(target_dir)
    free_disk_gb = round(usage.free / (1024**3), 2)
    total_disk_gb = round(usage.total / (1024**3), 2)
    disk_used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0

    avail_ram_gb, total_ram_gb = _read_proc_meminfo_gb()
    cpu_count = os.cpu_count() or 1
    try:
        load_1m, load_5m, load_15m = os.getloadavg()
    except OSError:
        load_1m, load_5m, load_15m = 0.0, 0.0, 0.0
    load_per_cpu = round(load_1m / cpu_count, 2)

    failures: list[str] = []
    warnings: list[str] = []

    if free_disk_gb < thresholds["min_free_disk_gb"]:
        failures.append(
            f"free disk {free_disk_gb:.2f} GiB < min {thresholds['min_free_disk_gb']:.2f} GiB ({disk_used_pct:.1f}% used)"
        )
    elif disk_used_pct >= 88.0:
        warnings.append(f"disk usage high: {disk_used_pct:.1f}% used ({free_disk_gb:.2f} GiB free)")

    if avail_ram_gb is not None and avail_ram_gb < thresholds["min_avail_ram_gb"]:
        failures.append(
            f"available RAM {avail_ram_gb:.2f} GiB < min {thresholds['min_avail_ram_gb']:.2f} GiB"
        )

    if load_per_cpu > thresholds["max_load_per_cpu"]:
        failures.append(
            f"load/CPU {load_per_cpu:.2f} (1m={load_1m:.2f} on {cpu_count} CPUs) > max {thresholds['max_load_per_cpu']:.2f}"
        )
    elif load_per_cpu > max(1.5, thresholds["max_load_per_cpu"] * 0.75):
        warnings.append(f"elevated load: {load_1m:.2f} on {cpu_count} CPUs ({load_per_cpu:.2f}/CPU)")

    return {
        "ok": len(failures) == 0,
        "metrics": {
            "free_disk_gb": free_disk_gb,
            "total_disk_gb": total_disk_gb,
            "disk_used_pct": disk_used_pct,
            "avail_ram_gb": avail_ram_gb,
            "total_ram_gb": total_ram_gb,
            "cpu_count": cpu_count,
            "load_1m": round(load_1m, 2),
            "load_5m": round(load_5m, 2),
            "load_15m": round(load_15m, 2),
            "load_per_cpu": load_per_cpu,
        },
        "thresholds": thresholds,
        "failures": failures,
        "warnings": warnings,
    }


def run_complete_gate(
    workspace_root: Path,
    effective_repo: Path,
    meta: dict[str, Any],
    config: dict[str, Any],
    head_sha: str,
    changed_files: list[str],
    status: str,
) -> dict[str, Any]:
    """Run optional `.swarmer.json` `complete_gate_cmd` before allowing `complete --status ok`."""
    gate_cmd = str(config.get("complete_gate_cmd") or "").strip()
    if not gate_cmd:
        return {"configured": False, "passed": True, "cmd": "", "duration_s": 0.0, "output": ""}

    timeout_s = int(config.get("complete_gate_timeout_seconds", 120))
    values = {
        "task_id": meta["task_id"],
        "branch": str(meta.get("worktree_branch") or ""),
        "worktree_path": str(meta.get("worktree_path") or ""),
        "repo_root": str(effective_repo),
        "workspace_root": str(workspace_root),
        "base_sha": str(meta.get("base_sha") or ""),
        "head_sha": head_sha,
    }
    cmd = _format_cmd_template(gate_cmd, values)
    env = os.environ.copy()
    env.update(
        {
            "SWARMER_TASK_ID": meta["task_id"],
            "SWARMER_BASE_SHA": str(meta.get("base_sha") or ""),
            "SWARMER_HEAD_SHA": head_sha,
            "SWARMER_WORKTREE_PATH": str(meta.get("worktree_path") or ""),
            "SWARMER_REPO_ROOT": str(effective_repo),
            "SWARMER_WORKSPACE_ROOT": str(workspace_root),
            "SWARMER_STATUS": status,
            "SWARMER_MODE": str(meta.get("mode") or ""),
            "SWARMER_ACCESS": str(meta.get("access") or ""),
            "SWARMER_CHANGED_FILES": ",".join(changed_files),
        }
    )
    t0 = time.time()
    try:
        res = subprocess.run(
            cmd,
            shell=True,
            cwd=str(effective_repo if effective_repo.exists() else workspace_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        dur = round(time.time() - t0, 2)
        combined = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
        tail = "\n".join(combined.splitlines()[-25:])
        return {
            "configured": True,
            "passed": res.returncode == 0,
            "returncode": res.returncode,
            "cmd": gate_cmd,
            "duration_s": dur,
            "output": tail[:1500],
        }
    except subprocess.TimeoutExpired:
        return {
            "configured": True,
            "passed": False,
            "returncode": 124,
            "cmd": gate_cmd,
            "duration_s": round(time.time() - t0, 2),
            "output": f"complete_gate_cmd timed out after {timeout_s}s",
        }


def generate_workspace_pulse(
    workspace_root: Path,
    git_repo_root: Path | None,
    effective_repo: Path | None,
    config: dict[str, Any],
    sibling_tasks: list[dict[str, Any]],
    preflight: dict[str, Any],
    remote_probe: dict[str, Any] | None = None,
) -> str:
    """Build a compact, freshness-stamped live workspace pulse markdown document."""
    lines: list[str] = [
        "# Swarmer Live Workspace Pulse",
        "",
        f"- **Captured at**: `{now_iso()}`",
        f"- **Workspace**: `{workspace_root}`",
    ]
    warnings: list[str] = list(preflight.get("warnings") or [])
    for f in preflight.get("failures") or []:
        warnings.append(f"PREFLIGHT OVERRIDDEN: {f}")

    repo_for_git = effective_repo or git_repo_root
    if repo_for_git and is_git_repo(repo_for_git):
        head = git_head_summary(repo_for_git)
        dirty = git_dirty_files(repo_for_git)
        lines.append(
            f"- **Git Repo**: `{repo_for_git}` | **Branch**: `{head['branch']}` | "
            f"**HEAD**: `{head['short_sha'] or '(unborn)'}`"
            + (f" ({head['age']})" if head["age"] else "")
            + (f" — {head['subject']}" if head["subject"] else "")
        )
        lines.append(f"- **Dirty Files**: `{len(dirty)}`")

    m = preflight.get("metrics") or {}
    ram_part = (
        f"RAM {m['avail_ram_gb']} / {m['total_ram_gb']} GiB avail"
        if m.get("avail_ram_gb") is not None
        else "RAM n/a"
    )
    lines.append(
        f"- **Local Resources**: Disk {m.get('free_disk_gb', '?')} GiB free "
        f"({m.get('disk_used_pct', '?')}% used) | {ram_part} | "
        f"Load {m.get('load_1m', '?')} / {m.get('cpu_count', '?')} CPUs ({m.get('load_per_cpu', '?')}/CPU)"
    )

    if sibling_tasks:
        lines.append("")
        lines.append("## Active Sibling Swarmer Tasks")
        for s in sibling_tasks[:10]:
            wt = f", wt=`{s['worktree_branch']}`" if s.get("worktree_branch") else ""
            lines.append(
                f"- `{s['task_id']}` ({s['mode']}/{s['access']}{wt}): {s['title']}"
            )
    else:
        lines.append("- **Active Sibling Swarmer Tasks**: none")

    # Optional custom project pulse_cmd (bounded timeout & lines)
    pulse_cmd = str(config.get("pulse_cmd") or "").strip()
    if pulse_cmd:
        timeout_s = max(1, min(15, int(config.get("pulse_timeout_seconds", 5))))
        lines.append("")
        lines.append("## Project Pulse (`pulse_cmd`)")
        try:
            res = subprocess.run(
                pulse_cmd,
                shell=True,
                cwd=str(workspace_root),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            raw_lines = [ln.rstrip() for ln in (res.stdout or "").splitlines() if ln.strip()]
            if raw_lines:
                truncated = len(raw_lines) > 30
                shown = raw_lines[:30]
                for ln in shown:
                    lines.append(ln)
                    if _WARN_LINE_RE.search(ln):
                        warnings.append(f"PULSE: {ln[:160]}")
                if truncated:
                    lines.append(f"... ({len(raw_lines) - 30} more lines truncated)")
            elif res.returncode != 0:
                err_txt = (res.stderr or "").strip()[:200]
                lines.append(f"(pulse_cmd exited {res.returncode}: {err_txt})")
                warnings.append(f"pulse_cmd exited {res.returncode}")
            else:
                lines.append("(no output)")
        except subprocess.TimeoutExpired:
            lines.append(f"(pulse_cmd timed out after {timeout_s}s)")
            warnings.append(f"pulse_cmd timed out after {timeout_s}s")

    # Optional remote target snapshot
    if remote_probe:
        tname = remote_probe.get("target", "remote")
        lines.append("")
        lines.append(f"## Remote Target Snapshot (`{tname}`)")
        if not remote_probe.get("reachable"):
            err = remote_probe.get("error", "unreachable")
            lines.append(f"- **Reachable**: `false` ({err})")
            warnings.append(f"REMOTE `{tname}` unreachable: {err}")
        else:
            rm = remote_probe.get("metrics") or {}
            agy = remote_probe.get("agy_server") or {}
            lines.append(
                f"- **Host**: `{remote_probe.get('hostname', tname)}` | "
                f"Disk {rm.get('disk_free_gb', '?')} GiB free ({rm.get('disk_used_pct', '?')}% used) | "
                f"RAM {rm.get('mem_avail_gb', '?')}/{rm.get('mem_total_gb', '?')} GiB avail | "
                f"Load {rm.get('load_1m', '?')}/{rm.get('cpu_count', '?')} CPUs ({rm.get('load_per_cpu', '?')}/CPU)"
            )
            lines.append(
                f"- **Remote `agy server`**: status=`{agy.get('status', 'unknown')}`, "
                f"auth=`{agy.get('auth', 'unknown')}`, active_turns=`{agy.get('active_turns', '?')}`"
            )
            for pf_fail in remote_probe.get("preflight_failures") or []:
                warnings.append(f"REMOTE `{tname}`: {pf_fail}")
            for sf in remote_probe.get("sync_files") or []:
                if sf.get("status") != "in_sync":
                    warnings.append(
                        f"DRIFT on `{tname}`: `{sf['file']}` is `{sf['status']}`"
                    )
            if remote_probe.get("health_cmd_output"):
                lines.append("```text")
                lines.append(remote_probe["health_cmd_output"].strip())
                lines.append("```")
            if remote_probe.get("pull_artifacts"):
                lines.append(
                    "- **Artifacts to keep synced**: "
                    + ", ".join(f"`{a}`" for a in remote_probe["pull_artifacts"])
                )

    if warnings:
        header = lines[:1]
        body = lines[2:]
        warn_block = ["", "## Freshness & Resource Warnings", *[f"- **WARN**: {w}" for w in warnings[:12]], ""]
        lines = header + warn_block + body

    return "\n".join(lines) + "\n"
