#!/usr/bin/env python3
"""Remote SSH target health/drift probing, file sync, artifact pull,
git-attested completion, and sanctioned `agy -p --server` remote execution
for Swarmer v1.3."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from swarmer_common import (
    SCHEMA_VERSION,
    atomic_write_json,
    atomic_write_text,
    classify_failure,
    now_iso,
    record_model_cooldown,
)

SSH_BASE_OPTS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=8",
    "-o",
    "ServerAliveInterval=15",
]

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
DEFAULT_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024

# Executed remotely via `ssh <host> python3 - <json_payload>`
_REMOTE_PROBE_SCRIPT = r"""
import hashlib, json, os, posixpath, re, shutil, socket, subprocess, sys
from pathlib import Path

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

def _safe_rel(raw_path):
    if not isinstance(raw_path, str) or not raw_path or not raw_path.strip():
        return None
    if "\x00" in raw_path or "\\" in raw_path or raw_path.startswith("/") or raw_path.endswith("/"):
        return None
    if _WIN_DRIVE_RE.match(raw_path):
        return None
    if any(p == ".." for p in raw_path.split("/")):
        return None
    norm = posixpath.normpath(raw_path)
    if norm in ("", ".") or norm.startswith("/") or ".." in norm.split("/"):
        return None
    return norm

cfg = json.loads(sys.stdin.read())
remote_cwd = os.path.expanduser(cfg.get("remote_cwd") or "~")
remote_cwd_real = os.path.realpath(remote_cwd)
sync_files = cfg.get("sync_files") or []
health_cmd = (cfg.get("health_cmd") or "").strip()
agy_bin = os.path.expanduser(cfg.get("agy_bin") or "")

out = {
    "hostname": socket.gethostname(),
    "remote_cwd": remote_cwd,
    "cwd_exists": os.path.isdir(remote_cwd),
    "metrics": {},
    "agy_server": {"status": "not_found", "auth": "unknown", "active_turns": None, "mode": ""},
    "remote_hashes": {},
    "health_cmd_output": "",
}

cpu_count = os.cpu_count() or 1
try:
    l1, l5, l15 = os.getloadavg()
except OSError:
    l1, l5, l15 = 0.0, 0.0, 0.0

mem_total_gb = None
mem_avail_gb = None
try:
    for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        if ln.startswith("MemTotal:"):
            mem_total_gb = round(int(ln.split()[1]) / (1024 * 1024), 2)
        elif ln.startswith("MemAvailable:"):
            mem_avail_gb = round(int(ln.split()[1]) / (1024 * 1024), 2)
except Exception:
    pass

disk_target = remote_cwd if os.path.isdir(remote_cwd) else os.path.expanduser("~")
du = shutil.disk_usage(disk_target)
out["metrics"] = {
    "cpu_count": cpu_count,
    "load_1m": round(l1, 2),
    "load_5m": round(l5, 2),
    "load_15m": round(l15, 2),
    "load_per_cpu": round(l1 / cpu_count, 2),
    "mem_total_gb": mem_total_gb,
    "mem_avail_gb": mem_avail_gb,
    "disk_total_gb": round(du.total / (1024**3), 2),
    "disk_free_gb": round(du.free / (1024**3), 2),
    "disk_used_pct": round((du.used / du.total) * 100.0, 1) if du.total else 0.0,
}

env = os.environ.copy()
extra_paths = [
    os.path.expanduser("~/.local/bin"),
    os.path.expanduser("~/.antigravity/bin"),
    "/usr/local/bin",
]
env["PATH"] = ":".join(extra_paths) + ":" + env.get("PATH", "")

agy_exec = agy_bin if (agy_bin and os.path.isfile(agy_bin)) else shutil.which("agy", path=env["PATH"])
if agy_exec:
    try:
        r = subprocess.run([agy_exec, "server", "status"], capture_output=True, text=True, timeout=6, env=env)
        txt = (r.stdout or "") + "\n" + (r.stderr or "")
        info = {"bin": agy_exec, "status": "stopped", "auth": "unknown", "active_turns": None, "mode": ""}
        for ln in txt.splitlines():
            if ":" not in ln:
                continue
            k, v = ln.split(":", 1)
            kl = k.strip().lower()
            v = v.strip()
            if kl == "status":
                info["status"] = v
            elif kl == "auth":
                info["auth"] = v
            elif kl == "mode":
                info["mode"] = v
            elif kl == "active turns":
                try:
                    info["active_turns"] = int(v)
                except ValueError:
                    info["active_turns"] = v
        out["agy_server"] = info
    except Exception as exc:
        out["agy_server"] = {"bin": agy_exec, "status": f"error:{exc}", "auth": "unknown", "active_turns": None}

for rel in sync_files:
    norm = _safe_rel(rel)
    if not norm:
        out["remote_hashes"][rel] = None
        continue
    candidate = os.path.join(remote_cwd_real, *norm.split("/"))
    parent_real = os.path.realpath(os.path.dirname(candidate))
    target_real = os.path.realpath(candidate)
    if (
        os.path.commonpath([remote_cwd_real, parent_real]) != remote_cwd_real
        or target_real == remote_cwd_real
        or os.path.commonpath([remote_cwd_real, target_real]) != remote_cwd_real
    ):
        out["remote_hashes"][rel] = None
        continue
    p = Path(target_real)
    if p.is_file():
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        out["remote_hashes"][rel] = h.hexdigest()
    else:
        out["remote_hashes"][rel] = None

if health_cmd and os.path.isdir(remote_cwd):
    try:
        hr = subprocess.run(
            health_cmd,
            shell=True,
            cwd=remote_cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        lines = [ln.rstrip() for ln in (hr.stdout or "").splitlines() if ln.strip()]
        out["health_cmd_output"] = "\n".join(lines[:15])
    except Exception as exc:
        out["health_cmd_output"] = f"(health_cmd error: {exc})"

print(json.dumps(out))
"""

_REMOTE_LAUNCH_SCRIPT = r"""
import json, os, shlex, shutil, subprocess, sys
from pathlib import Path

payload = json.loads(sys.stdin.read())
task_id = payload["task_id"]
remote_cwd = os.path.expanduser(payload.get("remote_cwd") or "~")
remote_state = Path(os.path.expanduser(payload.get("remote_state_dir") or "~/.local/state/swarmer/remote-tasks"))
tdir = remote_state / task_id
tdir.mkdir(parents=True, exist_ok=True)

for fname, content in (payload.get("files") or {}).items():
    (tdir / fname).write_text(content, encoding="utf-8")

wrapper_code = payload["wrapper_code"]
wrapper_path = tdir / "run_remote.py"
wrapper_path.write_text(wrapper_code, encoding="utf-8")
(tdir / "spec.json").write_text(json.dumps(payload["spec"], indent=2), encoding="utf-8")

log_path = tdir / "wrapper.log"
with log_path.open("wb") as logf:
    proc = subprocess.Popen(
        [sys.executable, str(wrapper_path), str(tdir / "spec.json")],
        cwd=remote_cwd if os.path.isdir(remote_cwd) else os.path.expanduser("~"),
        stdin=subprocess.DEVNULL,
        stdout=logf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

(tdir / "pid").write_text(str(proc.pid), encoding="utf-8")
print(json.dumps({"pid": proc.pid, "remote_task_dir": str(tdir)}))
"""

_REMOTE_SYNC_SCRIPT = r"""
import base64, hashlib, json, os, posixpath, re, stat, sys, tempfile

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

def _validate_rel(raw_path):
    if not isinstance(raw_path, str):
        raise ValueError("path must be a string")
    if not raw_path or not raw_path.strip():
        raise ValueError("path must not be empty")
    if "\x00" in raw_path:
        raise ValueError("path must not contain null bytes")
    if "\\" in raw_path:
        raise ValueError("path must not contain backslashes")
    if raw_path.startswith("/"):
        raise ValueError("path must not be absolute")
    if _WIN_DRIVE_RE.match(raw_path):
        raise ValueError("path must not contain a Windows drive prefix")
    if raw_path.endswith("/"):
        raise ValueError("path must refer to a file, not a directory")
    if any(p == ".." for p in raw_path.split("/")):
        raise ValueError("path must not contain '..' components")
    norm = posixpath.normpath(raw_path)
    if norm in ("", ".") or norm.startswith("/") or ".." in norm.split("/"):
        raise ValueError("path must resolve to a non-empty relative file path")
    return norm

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

payload = json.loads(sys.stdin.read())
remote_cwd = os.path.expanduser(payload.get("remote_cwd") or "~")
root_real = os.path.realpath(remote_cwd)
items = payload.get("files") or []
results = []

if not os.path.isdir(root_real):
    for item in items:
        results.append({"file": str(item.get("path") or ""), "ok": False, "error": f"remote_cwd does not exist: {remote_cwd}"})
    print(json.dumps({"remote_cwd": root_real, "results": results}))
    raise SystemExit(0)

for item in items:
    raw_rel = item.get("path")
    try:
        norm = _validate_rel(raw_rel)
        dest = os.path.join(root_real, *norm.split("/"))
        parent = os.path.dirname(dest)
        parent_real = os.path.realpath(parent)
        if os.path.commonpath([root_real, parent_real]) != root_real:
            raise ValueError("remote parent escapes remote_cwd via symlink")
        target_real = os.path.realpath(dest)
        if target_real == root_real or os.path.commonpath([root_real, target_real]) != root_real:
            raise ValueError("remote path escapes remote_cwd via symlink")
        if os.path.isdir(dest) and not os.path.islink(dest):
            raise ValueError("remote destination is a directory")
        data = base64.b64decode(item["content_b64"].encode("ascii"), validate=True)
        expected_sha = str(item.get("sha256") or "")
        actual_in_sha = hashlib.sha256(data).hexdigest()
        if expected_sha and actual_in_sha != expected_sha:
            raise ValueError("decoded payload SHA-256 mismatch")
        mode = 0o755 if (int(item.get("mode", 0o644)) & 0o100) else 0o644
        os.makedirs(parent, exist_ok=True)
        parent_real = os.path.realpath(parent)
        if os.path.commonpath([root_real, parent_real]) != root_real:
            raise ValueError("remote parent escaped remote_cwd after mkdir")
        final_dest = os.path.join(parent_real, os.path.basename(dest))
        if os.path.isdir(final_dest) and not os.path.islink(final_dest):
            raise ValueError("remote destination is a directory")
        fd, tmp_path = tempfile.mkstemp(prefix=".swarmer-sync-", dir=parent_real)
        try:
            with os.fdopen(fd, "wb") as tf:
                tf.write(data)
                tf.flush()
                os.fsync(tf.fileno())
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, final_dest)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        verified_sha = _sha256_file(final_dest)
        results.append({
            "file": norm,
            "ok": verified_sha == actual_in_sha,
            "sha256": verified_sha,
            "bytes": len(data),
            "mode": oct(mode),
            "error": "" if verified_sha == actual_in_sha else "post-write SHA-256 mismatch",
        })
    except Exception as exc:
        results.append({"file": str(raw_rel or ""), "ok": False, "error": str(exc)})

print(json.dumps({"remote_cwd": root_real, "results": results}))
"""

_REMOTE_PULL_SCRIPT = r"""
import base64, hashlib, json, os, posixpath, re, stat, sys

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

def _validate_rel(raw_path):
    if not isinstance(raw_path, str):
        raise ValueError("path must be a string")
    if not raw_path or not raw_path.strip():
        raise ValueError("path must not be empty")
    if "\x00" in raw_path:
        raise ValueError("path must not contain null bytes")
    if "\\" in raw_path:
        raise ValueError("path must not contain backslashes")
    if raw_path.startswith("/"):
        raise ValueError("path must not be absolute")
    if _WIN_DRIVE_RE.match(raw_path):
        raise ValueError("path must not contain a Windows drive prefix")
    if raw_path.endswith("/"):
        raise ValueError("path must refer to a file, not a directory")
    if any(p == ".." for p in raw_path.split("/")):
        raise ValueError("path must not contain '..' components")
    norm = posixpath.normpath(raw_path)
    if norm in ("", ".") or norm.startswith("/") or ".." in norm.split("/"):
        raise ValueError("path must resolve to a non-empty relative file path")
    return norm

payload = json.loads(sys.stdin.read())
remote_cwd = os.path.expanduser(payload.get("remote_cwd") or "~")
root_real = os.path.realpath(remote_cwd)
artifacts = payload.get("artifacts") or []
max_bytes = int(payload.get("max_bytes", 20 * 1024 * 1024))
items = []

for raw_rel in artifacts:
    try:
        norm = _validate_rel(raw_rel)
    except Exception as exc:
        items.append({"file": str(raw_rel or ""), "status": "error", "error": str(exc)})
        continue
    if not os.path.isdir(root_real):
        items.append({"file": norm, "status": "skipped", "reason": f"remote_cwd does not exist: {remote_cwd}"})
        continue
    candidate = os.path.join(root_real, *norm.split("/"))
    parent_real = os.path.realpath(os.path.dirname(candidate))
    target_real = os.path.realpath(candidate)
    if (
        os.path.commonpath([root_real, parent_real]) != root_real
        or target_real == root_real
        or os.path.commonpath([root_real, target_real]) != root_real
    ):
        items.append({"file": norm, "status": "error", "error": "remote path escapes remote_cwd via symlink"})
        continue
    if not os.path.exists(target_real):
        items.append({"file": norm, "status": "skipped", "reason": "missing"})
        continue
    try:
        st = os.stat(target_real)
    except OSError as exc:
        items.append({"file": norm, "status": "error", "error": str(exc)})
        continue
    if not stat.S_ISREG(st.st_mode):
        items.append({"file": norm, "status": "skipped", "reason": "not_a_regular_file"})
        continue
    if st.st_size > max_bytes:
        items.append({
            "file": norm,
            "status": "skipped",
            "reason": f"exceeds max_bytes ({st.st_size} > {max_bytes})",
            "size_bytes": st.st_size,
        })
        continue
    try:
        with open(target_real, "rb") as f:
            data = f.read(max_bytes + 1)
    except OSError as exc:
        items.append({"file": norm, "status": "error", "error": str(exc)})
        continue
    if len(data) > max_bytes:
        items.append({
            "file": norm,
            "status": "skipped",
            "reason": f"exceeds max_bytes ({len(data)} > {max_bytes})",
            "size_bytes": len(data),
        })
        continue
    sha = hashlib.sha256(data).hexdigest()
    mode = 0o755 if (st.st_mode & 0o100) else 0o644
    items.append({
        "file": norm,
        "status": "ok",
        "size_bytes": len(data),
        "sha256": sha,
        "mode": mode,
        "content_b64": base64.b64encode(data).decode("ascii"),
    })

print(json.dumps({"remote_cwd": root_real, "items": items}))
"""

_REMOTE_WRAPPER_CODE = r"""#!/usr/bin/env python3
import json, os, shutil, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path


def _git_run(repo_dir, *args):
    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _resolve_git_repo(remote_cwd, remote_git_repo):
    base = Path(os.path.expanduser(remote_cwd or "~"))
    rel_repo = (remote_git_repo or "").strip()
    candidate = (base / os.path.expanduser(rel_repo)) if rel_repo else base
    if not candidate.is_dir():
        return None
    r = _git_run(candidate, "rev-parse", "--show-toplevel")
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    return r.stdout.strip()


def _parse_porcelain(text):
    files = []
    for line in text.splitlines():
        if len(line) < 4:
            continue
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        if path_part.startswith('"') and path_part.endswith('"'):
            path_part = path_part[1:-1]
        if path_part:
            files.append(path_part)
    return sorted(set(files))


def _git_head_sha(repo_root):
    r = _git_run(repo_root, "rev-parse", "HEAD")
    return r.stdout.strip() if (r is not None and r.returncode == 0) else ""


def _git_branch(repo_root):
    r = _git_run(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    if r is not None and r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    sr = _git_run(repo_root, "symbolic-ref", "--short", "HEAD")
    return sr.stdout.strip() if (sr is not None and sr.returncode == 0) else ""


def _git_dirty_files(repo_root):
    r = _git_run(repo_root, "status", "--porcelain", "-uall")
    if r is None or r.returncode != 0:
        return []
    return _parse_porcelain(r.stdout)


def _capture_git_before(remote_cwd, remote_git_repo):
    repo_root = _resolve_git_repo(remote_cwd, remote_git_repo)
    if not repo_root:
        return {
            "in_git": False,
            "repo_root": "",
            "base_sha": "",
            "base_branch": "",
            "base_dirty_files": [],
        }
    return {
        "in_git": True,
        "repo_root": repo_root,
        "base_sha": _git_head_sha(repo_root),
        "base_branch": _git_branch(repo_root),
        "base_dirty_files": _git_dirty_files(repo_root),
    }


def _finalize_git_after(before, access):
    if not before.get("in_git"):
        return {
            "in_git": False,
            "repo_root": "",
            "base_sha": "",
            "base_branch": "",
            "base_dirty_files": [],
            "head_sha": "",
            "head_branch": "",
            "commits_added": 0,
            "dirty_files": [],
            "new_dirty_files": [],
            "actual_files_changed": [],
        }
    repo_root = before["repo_root"]
    base_sha = before.get("base_sha") or ""
    base_dirty_files = list(before.get("base_dirty_files") or [])
    base_dirty_set = set(base_dirty_files)
    head_sha = _git_head_sha(repo_root)
    head_branch = _git_branch(repo_root)
    dirty_files = _git_dirty_files(repo_root)
    new_dirty_files = sorted(set(dirty_files) - base_dirty_set)

    commits_added = 0
    diff_files = set()
    if base_sha and head_sha:
        if base_sha != head_sha:
            cr = _git_run(repo_root, "rev-list", "--count", f"{base_sha}..{head_sha}")
            if cr is not None and cr.returncode == 0:
                try:
                    commits_added = int(cr.stdout.strip())
                except ValueError:
                    commits_added = 0
            dr = _git_run(repo_root, "diff", "--name-only", f"{base_sha}..{head_sha}")
            if dr is not None and dr.returncode == 0:
                for ln in dr.stdout.splitlines():
                    s = ln.strip()
                    if s:
                        diff_files.add(s)
    elif not base_sha and head_sha:
        cr = _git_run(repo_root, "rev-list", "--count", head_sha)
        if cr is not None and cr.returncode == 0:
            try:
                commits_added = int(cr.stdout.strip())
            except ValueError:
                commits_added = 0
        lr = _git_run(repo_root, "log", "--name-only", "--pretty=format:", head_sha)
        if lr is not None and lr.returncode == 0:
            for ln in lr.stdout.splitlines():
                s = ln.strip()
                if s:
                    diff_files.add(s)

    actual_set = diff_files | set(new_dirty_files)
    if str(access or "") == "ro":
        actual_set -= base_dirty_set

    return {
        "in_git": True,
        "repo_root": repo_root,
        "base_sha": base_sha,
        "base_branch": before.get("base_branch") or "",
        "base_dirty_files": base_dirty_files,
        "head_sha": head_sha,
        "head_branch": head_branch,
        "commits_added": commits_added,
        "dirty_files": dirty_files,
        "new_dirty_files": new_dirty_files,
        "actual_files_changed": sorted(actual_set),
    }


spec_path = Path(sys.argv[1])
spec = json.loads(spec_path.read_text(encoding="utf-8"))
tdir = spec_path.parent
t0 = time.time()

remote_cwd = os.path.expanduser(spec.get("remote_cwd") or "~")
remote_git_repo = str(spec.get("remote_git_repo") or "")
access = str(spec.get("access") or "")
git_before = _capture_git_before(remote_cwd, remote_git_repo)

env = os.environ.copy()
extra_paths = [
    os.path.expanduser("~/.local/bin"),
    os.path.expanduser("~/.antigravity/bin"),
    "/usr/local/bin",
]
env["PATH"] = ":".join(extra_paths) + ":" + env.get("PATH", "")

agy_bin = os.path.expanduser(spec.get("agy_bin") or "")
agy_exec = agy_bin if (agy_bin and os.path.isfile(agy_bin)) else shutil.which("agy", path=env["PATH"])
if not agy_exec:
    git_after = _finalize_git_after(git_before, access)
    res_obj = {
        "returncode": 127,
        "status": "failed",
        "error": "agy binary not found on remote host",
        "stdout": "",
        "stderr": "agy binary not found on remote host",
        "git": git_after,
        "elapsed_seconds": 0.0,
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    tmp = tdir / "remote_done.json.tmp"
    tmp.write_text(json.dumps(res_obj, indent=2), encoding="utf-8")
    os.replace(tmp, tdir / "remote_done.json")
    raise SystemExit(127)

cmd = [
    agy_exec,
    "-p",
    spec["prompt"],
    "--server",
    "--model",
    spec["model"],
    "--mode",
    spec["agy_mode"],
    "--output-format",
    "json",
]
if spec.get("effort"):
    cmd.extend(["--effort", spec["effort"]])
if spec.get("project"):
    cmd.extend(["--project", spec["project"]])
if spec.get("dangerously_skip_permissions"):
    cmd.append("--dangerously-skip-permissions")

proc = subprocess.run(
    cmd,
    cwd=remote_cwd,
    env=env,
    capture_output=True,
    text=True,
    check=False,
)
elapsed = round(time.time() - t0, 1)
git_after = _finalize_git_after(git_before, access)

parsed = None
raw_out = (proc.stdout or "").strip()
if raw_out:
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        # Handle trailing JSON line if stdout has preamble
        for ln in reversed(raw_out.splitlines()):
            ln = ln.strip()
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    parsed = json.loads(ln)
                    break
                except json.JSONDecodeError:
                    pass

summary_text = ""
conv_id = ""
if isinstance(parsed, dict):
    conv_id = str(parsed.get("conversation_id") or parsed.get("conversationId") or parsed.get("session_id") or "")
    summary_text = str(
        parsed.get("result")
        or parsed.get("response")
        or parsed.get("text")
        or parsed.get("output")
        or ""
    ).strip()
if not summary_text:
    summary_text = raw_out[-3000:] if raw_out else (proc.stderr or "").strip()[-1500:]

res_obj = {
    "returncode": proc.returncode,
    "status": "ok" if proc.returncode == 0 else "failed",
    "remote_conversation_id": conv_id,
    "summary": summary_text,
    "stderr": (proc.stderr or "").strip()[-1500:],
    "parsed_json": parsed if isinstance(parsed, dict) else None,
    "git": git_after,
    "elapsed_seconds": elapsed,
    "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
tmp = tdir / "remote_done.json.tmp"
tmp.write_text(json.dumps(res_obj, indent=2, ensure_ascii=False), encoding="utf-8")
os.replace(tmp, tdir / "remote_done.json")
"""

_REMOTE_POLL_SCRIPT = r"""
import json, os, sys
from pathlib import Path

payload = json.loads(sys.stdin.read())
tdir = Path(os.path.expanduser(payload["remote_task_dir"]))
done_file = tdir / "remote_done.json"
pid_file = tdir / "pid"
log_file = tdir / "wrapper.log"

out = {"done": False, "running": False, "remote_done": None, "log_tail": ""}
if done_file.exists():
    out["done"] = True
    try:
        out["remote_done"] = json.loads(done_file.read_text(encoding="utf-8"))
    except Exception as exc:
        out["remote_done"] = {"returncode": 1, "status": "failed", "error": f"bad remote_done.json: {exc}"}
else:
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            out["running"] = True
        except Exception:
            out["running"] = False
if log_file.exists():
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        out["log_tail"] = "\n".join(lines[-20:])
    except Exception:
        pass
print(json.dumps(out))
"""

_REMOTE_CANCEL_SCRIPT = r"""
import json, os, signal, sys
from pathlib import Path

def _parse_int(val):
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None

payload = json.loads(sys.stdin.read())
rdir_raw = str(payload.get("remote_task_dir") or "").strip()

pid = _parse_int(payload.get("remote_pid"))
if pid is None or pid <= 0:
    file_pid = None
    if rdir_raw:
        pid_file = Path(os.path.expanduser(rdir_raw)) / "pid"
        if pid_file.exists():
            try:
                file_pid = _parse_int(pid_file.read_text(encoding="utf-8"))
            except OSError:
                file_pid = None
    if file_pid is not None:
        pid = file_pid

out = {
    "ok": False,
    "remote_pid": pid,
    "signal": "SIGTERM",
    "signalled": False,
    "already_exited": False,
    "error": "",
}

if pid is None:
    out["error"] = "missing or invalid remote_pid"
    print(json.dumps(out))
    raise SystemExit(0)

my_pid = os.getpid()
try:
    my_pgid = os.getpgid(0)
except OSError:
    my_pgid = None

if pid <= 0 or pid == my_pid or (my_pgid is not None and pid == my_pgid):
    out["error"] = f"refusing to signal unsafe pid {pid}"
    print(json.dumps(out))
    raise SystemExit(0)

try:
    if hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            os.kill(pid, signal.SIGTERM)
    else:
        os.kill(pid, signal.SIGTERM)
    out["ok"] = True
    out["signalled"] = True
except ProcessLookupError:
    out["ok"] = True
    out["already_exited"] = True
except PermissionError as exc:
    out["error"] = str(exc)
except Exception as exc:
    out["error"] = str(exc)

print(json.dumps(out))
"""


def _parse_pid(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None


def validate_safe_rel_path(raw_path: Any) -> str:
    """Validate and normalize a relative POSIX file path, rejecting traversal or absolute paths."""
    if not isinstance(raw_path, str):
        raise ValueError("path must be a string")
    if not raw_path or not raw_path.strip():
        raise ValueError("path must not be empty")
    if "\x00" in raw_path:
        raise ValueError("path must not contain null bytes")
    if "\\" in raw_path:
        raise ValueError("path must not contain backslashes")
    if raw_path.startswith("/"):
        raise ValueError("path must not be absolute")
    if _WIN_DRIVE_RE.match(raw_path):
        raise ValueError("path must not contain a Windows drive prefix")
    if raw_path.endswith("/"):
        raise ValueError("path must refer to a file, not a directory")
    if any(part == ".." for part in raw_path.split("/")):
        raise ValueError("path must not contain '..' components")
    norm = posixpath.normpath(raw_path)
    if norm in ("", ".") or norm.startswith("/") or ".." in norm.split("/"):
        raise ValueError("path must resolve to a non-empty relative file path")
    return norm


def _resolve_contained_path(root: Path, norm_rel: str) -> tuple[Path, Path]:
    """Return `(root_real, candidate_path)` after verifying symlink-resolved containment."""
    root_real = Path(os.path.realpath(str(root)))
    root_str = str(root_real)
    candidate = root_real.joinpath(*norm_rel.split("/"))
    parent_real = os.path.realpath(str(candidate.parent))
    if os.path.commonpath([root_str, parent_real]) != root_str:
        raise ValueError(f"path escapes root via parent symlink: {norm_rel}")
    target_real = os.path.realpath(str(candidate))
    if target_real == root_str or os.path.commonpath([root_str, target_real]) != root_str:
        raise ValueError(f"path escapes root via symlink: {norm_rel}")
    return root_real, candidate


def _atomic_write_bytes(dest: Path, data: bytes, mode: int, root_real: Path) -> None:
    """Atomically write bytes into `dest` inside `root_real` with safe permissions."""
    root_str = str(root_real)
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    parent_real = os.path.realpath(str(parent))
    if os.path.commonpath([root_str, parent_real]) != root_str:
        raise ValueError(f"destination parent escapes root: {dest.name}")
    final_dest = Path(parent_real) / dest.name
    if final_dest.is_dir() and not final_dest.is_symlink():
        raise ValueError(f"destination is a directory: {final_dest}")
    safe_mode = 0o755 if (mode & 0o100) else 0o644
    fd, tmp_path = tempfile.mkstemp(prefix=".swarmer-tmp-", dir=parent_real)
    try:
        with os.fdopen(fd, "wb") as tf:
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_path, safe_mode)
        os.replace(tmp_path, final_dest)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ssh_python(ssh_host: str, script: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    """Run a self-contained Python snippet over SSH passing JSON on stdin.

    Base64-encodes the script so SSH's remote shell invocation never splits on
    newlines, quotes, or shell metacharacters.
    """
    if (
        not isinstance(ssh_host, str)
        or not ssh_host
        or ssh_host.startswith("-")
        or any(ch.isspace() for ch in ssh_host)
        or "\x00" in ssh_host
    ):
        raise RuntimeError(f"Invalid SSH host alias: {ssh_host!r}")
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""
    cmd = ["ssh", *SSH_BASE_OPTS, "--", ssh_host, remote_cmd]
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[:400]
        raise RuntimeError(f"SSH to `{ssh_host}` failed (exit {proc.returncode}): {err}")
    raw = (proc.stdout or "").strip()
    if not raw:
        raise RuntimeError(f"SSH to `{ssh_host}` returned empty output.")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from `{ssh_host}`: {raw[:200]}") from exc


def get_target_config(config: dict[str, Any], name: str) -> dict[str, Any]:
    targets = config.get("targets")
    if not isinstance(targets, dict) or name not in targets:
        avail = sorted(targets.keys()) if isinstance(targets, dict) else []
        raise RuntimeError(
            f"Unknown target `{name}` in .swarmer.json. Available targets: {avail or '(none)'}."
        )
    tcfg = targets[name]
    if not isinstance(tcfg, dict) or not tcfg.get("ssh"):
        raise RuntimeError(f"Target `{name}` in .swarmer.json must define an `ssh` host alias.")
    return tcfg


def probe_target(
    name: str,
    target_cfg: dict[str, Any],
    workspace_root: Path,
    timeout: int = 15,
) -> dict[str, Any]:
    """Single-roundtrip SSH probe for remote capacity, `agy server` state, and `sync_files` drift."""
    ssh_host = str(target_cfg["ssh"])
    remote_cwd = str(target_cfg.get("remote_cwd") or "~")
    sync_files = list(target_cfg.get("sync_files") or [])
    health_cmd = str(target_cfg.get("health_cmd") or "")
    rspawn = target_cfg.get("remote_spawn") if isinstance(target_cfg.get("remote_spawn"), dict) else {}
    agy_bin = str(rspawn.get("agy_bin") or "")

    try:
        raw = _ssh_python(
            ssh_host,
            _REMOTE_PROBE_SCRIPT,
            {
                "remote_cwd": remote_cwd,
                "sync_files": sync_files,
                "health_cmd": health_cmd,
                "agy_bin": agy_bin,
            },
            timeout=timeout,
        )
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        return {
            "target": name,
            "ssh": ssh_host,
            "reachable": False,
            "error": str(exc),
            "preflight_ok": False,
            "preflight_failures": [f"unreachable: {exc}"],
            "drifted_files": [],
            "sync_files": [],
            "pull_artifacts": list(target_cfg.get("pull_artifacts") or []),
        }

    metrics = raw.get("metrics") or {}
    pf_cfg = target_cfg.get("preflight") if isinstance(target_cfg.get("preflight"), dict) else {}
    pf_failures: list[str] = []

    min_disk = pf_cfg.get("min_free_disk_gb")
    if min_disk is not None and float(metrics.get("disk_free_gb") or 0) < float(min_disk):
        pf_failures.append(
            f"remote free disk {metrics.get('disk_free_gb')} GiB < min {min_disk} GiB"
        )
    min_ram = pf_cfg.get("min_avail_ram_gb")
    if (
        min_ram is not None
        and metrics.get("mem_avail_gb") is not None
        and float(metrics["mem_avail_gb"]) < float(min_ram)
    ):
        pf_failures.append(
            f"remote avail RAM {metrics.get('mem_avail_gb')} GiB < min {min_ram} GiB"
        )
    max_lpc = pf_cfg.get("max_load_per_cpu")
    if max_lpc is not None and float(metrics.get("load_per_cpu") or 0) > float(max_lpc):
        pf_failures.append(
            f"remote load/CPU {metrics.get('load_per_cpu')} > max {max_lpc}"
        )

    sync_results: list[dict[str, Any]] = []
    drifted: list[str] = []
    remote_hashes = raw.get("remote_hashes") or {}
    for rel in sync_files:
        l_hash = _sha256_file(workspace_root / rel)
        r_hash = remote_hashes.get(rel)
        if l_hash is None and r_hash is None:
            st = "missing_both"
        elif l_hash is None:
            st = "missing_local"
        elif r_hash is None:
            st = "missing_remote"
        elif l_hash == r_hash:
            st = "in_sync"
        else:
            st = "drifted"
        if st != "in_sync":
            drifted.append(rel)
        sync_results.append(
            {
                "file": rel,
                "status": st,
                "local_sha256": l_hash[:12] if l_hash else None,
                "remote_sha256": r_hash[:12] if r_hash else None,
            }
        )

    return {
        "target": name,
        "ssh": ssh_host,
        "hostname": raw.get("hostname", ssh_host),
        "remote_cwd": raw.get("remote_cwd", remote_cwd),
        "cwd_exists": bool(raw.get("cwd_exists", False)),
        "reachable": True,
        "metrics": metrics,
        "agy_server": raw.get("agy_server") or {},
        "sync_files": sync_results,
        "drifted_files": drifted,
        "health_cmd_output": raw.get("health_cmd_output") or "",
        "preflight_ok": len(pf_failures) == 0,
        "preflight_failures": pf_failures,
        "pull_artifacts": list(target_cfg.get("pull_artifacts") or []),
    }


def probe_all_targets(config: dict[str, Any], workspace_root: Path) -> list[dict[str, Any]]:
    targets = config.get("targets")
    if not isinstance(targets, dict):
        return []
    return [
        probe_target(name, tcfg, workspace_root)
        for name, tcfg in targets.items()
        if isinstance(tcfg, dict) and tcfg.get("ssh")
    ]


def spawn_remote_task(
    task_id: str,
    title: str,
    mode: str,
    access: str,
    model: str,
    target_name: str,
    target_cfg: dict[str, Any],
    brief_doc: str,
    pulse_doc: str,
    invariants_doc: str,
    memory_doc: str,
    verifier_model: str = "",
    cross_verify: bool = False,
    mode_upgraded_from: str | None = None,
) -> dict[str, Any]:
    """Stage context files and launch a detached `agy -p --server` turn on the remote host."""
    ssh_host = str(target_cfg["ssh"])
    remote_cwd = str(target_cfg.get("remote_cwd") or "~")
    rspawn = target_cfg.get("remote_spawn") if isinstance(target_cfg.get("remote_spawn"), dict) else {}

    default_agy_mode = "plan" if access == "ro" else str(rspawn.get("mode") or "accept-edits")
    agy_model = str(rspawn.get("model") or model)
    effort = str(rspawn.get("effort") or "")
    project = str(rspawn.get("project") or "")
    agy_bin = str(rspawn.get("agy_bin") or "")
    dangerously_skip = bool(rspawn.get("dangerously_skip_permissions", False))

    eff_verifier_model = (verifier_model or model) if mode == "swarm" else ""
    eff_cross_verify = bool(cross_verify) if mode == "swarm" else False

    files = {"brief.md": brief_doc, "pulse.md": pulse_doc}
    if invariants_doc:
        files["invariants.md"] = invariants_doc
    if memory_doc:
        files["memory.md"] = memory_doc

    header_line = (
        f"/swarm [SWARMER_TASK_ID={task_id}] {title}"
        if mode == "swarm"
        else f"[SWARMER_TASK_ID={task_id}] {title}"
    )
    prompt_lines = [
        header_line,
        "",
        "You are executing an isolated task dispatched by the local Swarmer Mega-Coordinator.",
        f"- Remote Task ID: `{task_id}`",
        f"- Access: `{access}`" + (" (READ-ONLY: do NOT modify project files)" if access == "ro" else ""),
        f"- Requested Mode: `{mode}`"
        + (f" (auto-upgraded from `{mode_upgraded_from}` by enforce_swarm)" if mode_upgraded_from else ""),
    ]
    if mode == "swarm":
        cv_note = (
            f" Cross-model verification is REQUIRED: `@verifier` MUST run on `{eff_verifier_model}`."
            if eff_cross_verify
            else ""
        )
        prompt_lines.append(
            f"- **EXECUTION MODE**: `swarm` (explicitly authorized by Swarmer). "
            f"Set swarm title, load `swarm_pane` if available, split into clean non-overlapping Swarm workers, "
            f"and include a `@verifier` worker (model: `{eff_verifier_model}`).{cv_note} "
            "When run via Swarmer, `complete --status ok` mechanically checks `workers_count >= 1`. "
            "Land/merge all worker changes BEFORE calling `swarm(action='kill')`."
        )
    else:
        prompt_lines.append(
            "- **EXECUTION MODE**: `single` (focused direct execution without spawning a swarm)."
        )
    prompt_lines.extend(
        [
            "",
            "## Live Workspace Pulse",
            pulse_doc.strip(),
            "",
        ]
    )
    if invariants_doc:
        prompt_lines.extend(["## Pinned Project Invariants", invariants_doc.strip(), ""])
    if memory_doc:
        prompt_lines.extend(["## Project Memory", memory_doc.strip(), ""])
    prompt_lines.extend(
        [
            "## Task Brief",
            brief_doc.strip(),
            "",
            "Finish cleanly and return a concise structured summary including: Summary, Verification (exact commands & pass/fail), Files Changed, and Decisions/Open Questions.",
        ]
    )

    spec = {
        "task_id": task_id,
        "remote_cwd": remote_cwd,
        "remote_git_repo": str(target_cfg.get("remote_git_repo") or ""),
        "mode": mode,
        "mode_upgraded_from": mode_upgraded_from,
        "verifier_model": eff_verifier_model,
        "cross_verify": eff_cross_verify,
        "access": access,
        "agy_bin": agy_bin,
        "model": agy_model,
        "effort": effort,
        "agy_mode": default_agy_mode,
        "project": project,
        "dangerously_skip_permissions": dangerously_skip,
        "prompt": "\n".join(prompt_lines),
    }

    launched = _ssh_python(
        ssh_host,
        _REMOTE_LAUNCH_SCRIPT,
        {
            "task_id": task_id,
            "remote_cwd": remote_cwd,
            "remote_state_dir": str(rspawn.get("remote_state_dir") or "~/.local/state/swarmer/remote-tasks"),
            "files": files,
            "wrapper_code": _REMOTE_WRAPPER_CODE,
            "spec": spec,
        },
        timeout=20,
    )
    return {
        "target": target_name,
        "ssh": ssh_host,
        "remote_pid": launched.get("pid"),
        "remote_task_dir": launched.get("remote_task_dir"),
        "remote_model": agy_model,
        "remote_agy_mode": default_agy_mode,
        "mode": mode,
        "mode_upgraded_from": mode_upgraded_from,
        "verifier_model": eff_verifier_model,
        "cross_verify": eff_cross_verify,
    }


def sync_target_files(
    target_cfg: dict[str, Any],
    local_cwd: Path | str,
    files: list[str] | None = None,
    dry_run: bool = False,
    *,
    target_name: str = "",
) -> dict[str, Any]:
    """Probe SHA-256 drift and atomically sync configured or explicit files to a remote target."""
    target_label = target_name or str(target_cfg.get("name") or target_cfg.get("ssh") or "")
    ssh_host = str(target_cfg.get("ssh") or "").strip() if isinstance(target_cfg, dict) else ""
    remote_cwd = str(target_cfg.get("remote_cwd") or "~") if isinstance(target_cfg, dict) else "~"
    raw_files = list(files) if files is not None else list((target_cfg or {}).get("sync_files") or [])

    would_sync: list[str] = []
    synced: list[str] = []
    in_sync: list[str] = []
    missing_local: list[str] = []
    errors: list[dict[str, str]] = []

    if not ssh_host:
        errors.append({"file": "", "error": "missing ssh host in target config"})
        return {
            "ok": False,
            "target": target_label,
            "dry_run": bool(dry_run),
            "would_sync": would_sync,
            "synced": synced,
            "in_sync": in_sync,
            "missing_local": missing_local,
            "errors": errors,
        }

    local_root = Path(local_cwd)
    valid_entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_files:
        try:
            norm = validate_safe_rel_path(raw)
        except ValueError as exc:
            errors.append({"file": str(raw), "error": str(exc)})
            continue
        if norm in seen:
            continue
        seen.add(norm)
        try:
            _, candidate = _resolve_contained_path(local_root, norm)
        except ValueError as exc:
            errors.append({"file": norm, "error": str(exc)})
            continue
        if not candidate.exists():
            missing_local.append(norm)
            continue
        if not candidate.is_file():
            errors.append({"file": norm, "error": "local path is not a regular file"})
            continue
        try:
            st = candidate.stat()
            if not stat.S_ISREG(st.st_mode):
                errors.append({"file": norm, "error": "local path is not a regular file"})
                continue
            local_sha = _sha256_file(candidate)
        except OSError as exc:
            errors.append({"file": norm, "error": str(exc)})
            continue
        if local_sha is None:
            missing_local.append(norm)
            continue
        valid_entries.append(
            {
                "file": norm,
                "path": candidate,
                "sha256": local_sha,
                "mode": 0o755 if (st.st_mode & stat.S_IXUSR) else 0o644,
            }
        )

    if not valid_entries:
        return {
            "ok": len(missing_local) == 0 and len(errors) == 0,
            "target": target_label,
            "dry_run": bool(dry_run),
            "would_sync": would_sync,
            "synced": synced,
            "in_sync": in_sync,
            "missing_local": missing_local,
            "errors": errors,
        }

    valid_paths = [e["file"] for e in valid_entries]
    try:
        probe_raw = _ssh_python(
            ssh_host,
            _REMOTE_PROBE_SCRIPT,
            {
                "remote_cwd": remote_cwd,
                "sync_files": valid_paths,
                "health_cmd": "",
                "agy_bin": "",
            },
            timeout=15,
        )
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        errors.append({"file": "", "error": f"remote probe failed: {exc}"})
        return {
            "ok": False,
            "target": target_label,
            "dry_run": bool(dry_run),
            "would_sync": would_sync,
            "synced": synced,
            "in_sync": in_sync,
            "missing_local": missing_local,
            "errors": errors,
        }

    remote_hashes = (probe_raw or {}).get("remote_hashes") or {}
    to_push: list[dict[str, Any]] = []
    for entry in valid_entries:
        rel = entry["file"]
        if remote_hashes.get(rel) == entry["sha256"]:
            in_sync.append(rel)
        elif dry_run:
            would_sync.append(rel)
        else:
            to_push.append(entry)

    if not dry_run and to_push:
        payload_files: list[dict[str, Any]] = []
        entry_by_rel: dict[str, dict[str, Any]] = {}
        for entry in to_push:
            rel = entry["file"]
            try:
                data = entry["path"].read_bytes()
            except OSError as exc:
                errors.append({"file": rel, "error": str(exc)})
                continue
            digest = hashlib.sha256(data).hexdigest()
            entry_by_rel[rel] = {**entry, "sha256": digest}
            payload_files.append(
                {
                    "path": rel,
                    "content_b64": base64.b64encode(data).decode("ascii"),
                    "mode": entry["mode"],
                    "sha256": digest,
                }
            )
        if payload_files:
            try:
                sync_resp = _ssh_python(
                    ssh_host,
                    _REMOTE_SYNC_SCRIPT,
                    {"remote_cwd": remote_cwd, "files": payload_files},
                    timeout=60,
                )
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
                errors.append({"file": "", "error": f"remote sync failed: {exc}"})
            else:
                seen_resp: set[str] = set()
                for item in (sync_resp or {}).get("results") or []:
                    if not isinstance(item, dict):
                        continue
                    rel = str(item.get("file") or "")
                    if rel not in entry_by_rel:
                        continue
                    seen_resp.add(rel)
                    expected_sha = entry_by_rel[rel]["sha256"]
                    remote_sha = str(item.get("sha256") or "")
                    if item.get("ok") and remote_sha == expected_sha:
                        synced.append(rel)
                    else:
                        err_msg = str(item.get("error") or "remote SHA-256 verification failed")
                        errors.append({"file": rel, "error": err_msg})
                for rel in entry_by_rel:
                    if rel not in seen_resp:
                        errors.append({"file": rel, "error": "missing from remote sync response"})

    return {
        "ok": len(missing_local) == 0 and len(errors) == 0,
        "target": target_label,
        "dry_run": bool(dry_run),
        "would_sync": would_sync,
        "synced": synced,
        "in_sync": in_sync,
        "missing_local": missing_local,
        "errors": errors,
    }


def pull_remote_artifacts(
    target_cfg: dict[str, Any],
    workspace_root: Path | str,
    artifacts: list[str],
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> dict[str, Any]:
    """Pull remote artifacts over SSH with strict path validation, size cap, and SHA-256 verification."""
    pulled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    raw_artifacts = list(artifacts or [])
    if not raw_artifacts:
        return {"ok": True, "pulled": pulled, "skipped": skipped, "errors": errors}

    if max_bytes < 0:
        errors.append({"file": "", "error": "max_bytes must be non-negative"})
        return {"ok": False, "pulled": pulled, "skipped": skipped, "errors": errors}

    ssh_host = str(target_cfg.get("ssh") or "").strip() if isinstance(target_cfg, dict) else ""
    remote_cwd = str(target_cfg.get("remote_cwd") or "~") if isinstance(target_cfg, dict) else "~"
    if not ssh_host:
        errors.append({"file": "", "error": "missing ssh host in target config"})
        return {"ok": False, "pulled": pulled, "skipped": skipped, "errors": errors}

    ws_root = Path(workspace_root)
    valid_paths: list[str] = []
    local_targets: dict[str, tuple[Path, Path]] = {}
    for raw in raw_artifacts:
        try:
            norm = validate_safe_rel_path(raw)
        except ValueError as exc:
            errors.append({"file": str(raw), "error": str(exc)})
            continue
        if norm in local_targets:
            continue
        try:
            root_real, candidate = _resolve_contained_path(ws_root, norm)
        except ValueError as exc:
            errors.append({"file": norm, "error": str(exc)})
            continue
        local_targets[norm] = (root_real, candidate)
        valid_paths.append(norm)

    if not valid_paths:
        return {"ok": False, "pulled": pulled, "skipped": skipped, "errors": errors}

    try:
        resp = _ssh_python(
            ssh_host,
            _REMOTE_PULL_SCRIPT,
            {
                "remote_cwd": remote_cwd,
                "artifacts": valid_paths,
                "max_bytes": int(max_bytes),
            },
            timeout=60,
        )
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        errors.append({"file": "", "error": f"remote pull failed: {exc}"})
        return {"ok": False, "pulled": pulled, "skipped": skipped, "errors": errors}

    seen_resp: set[str] = set()
    for item in (resp or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("file") or "")
        if rel not in local_targets:
            continue
        seen_resp.add(rel)
        status = str(item.get("status") or "")
        if status == "skipped":
            entry: dict[str, Any] = {"file": rel, "reason": str(item.get("reason") or "skipped")}
            if "size_bytes" in item:
                entry["size_bytes"] = item["size_bytes"]
            skipped.append(entry)
            continue
        if status != "ok":
            errors.append({"file": rel, "error": str(item.get("error") or "remote pull error")})
            continue
        try:
            root_real, candidate = _resolve_contained_path(ws_root, validate_safe_rel_path(rel))
            b64_data = item.get("content_b64")
            if not isinstance(b64_data, str):
                raise ValueError("missing content_b64 in remote response")
            data = base64.b64decode(b64_data.encode("ascii"), validate=True)
            if len(data) > max_bytes:
                skipped.append(
                    {
                        "file": rel,
                        "reason": f"exceeds max_bytes ({len(data)} > {max_bytes})",
                        "size_bytes": len(data),
                    }
                )
                continue
            expected_sha = str(item.get("sha256") or "")
            actual_sha = hashlib.sha256(data).hexdigest()
            if not expected_sha or actual_sha != expected_sha:
                raise ValueError("artifact SHA-256 verification failed")
            mode = 0o755 if (int(item.get("mode", 0o644)) & 0o100) else 0o644
            _atomic_write_bytes(candidate, data, mode, root_real)
            written_sha = _sha256_file(candidate)
            if written_sha != expected_sha:
                raise ValueError("post-write local SHA-256 verification failed")
            pulled.append(
                {
                    "file": rel,
                    "bytes": len(data),
                    "sha256": written_sha,
                    "mode": oct(mode),
                }
            )
        except Exception as exc:  # noqa: BLE001
            errors.append({"file": rel, "error": str(exc)})

    for rel in valid_paths:
        if rel not in seen_resp:
            errors.append({"file": rel, "error": "missing from remote pull response"})

    return {
        "ok": len(errors) == 0 and len(skipped) == 0,
        "pulled": pulled,
        "skipped": skipped,
        "errors": errors,
    }


def poll_remote_task(meta: dict[str, Any], target_cfg: dict[str, Any]) -> dict[str, Any]:
    ssh_host = str(target_cfg["ssh"])
    rdir = str(meta.get("remote_task_dir") or "")
    if not rdir:
        return {
            "done": True,
            "running": False,
            "remote_done": {"returncode": 1, "status": "failed", "error": "missing remote_task_dir"},
            "log_tail": "",
        }
    return _ssh_python(ssh_host, _REMOTE_POLL_SCRIPT, {"remote_task_dir": rdir}, timeout=15)


def cancel_remote_task(
    meta: dict[str, Any],
    target_cfg: dict[str, Any],
    reason: str = "",
) -> dict[str, Any]:
    """Send SIGTERM to a detached remote task's process group without deleting remote files."""
    is_cfg_dict = isinstance(target_cfg, dict)
    target_name = str(meta.get("execution_target") or (target_cfg.get("name") if is_cfg_dict else "") or "")
    ssh_host = str(target_cfg.get("ssh") or "").strip() if is_cfg_dict else ""
    fallback_pid = _parse_pid(meta.get("remote_pid"))

    if not ssh_host:
        return {
            "ok": False,
            "target": target_name,
            "ssh": "",
            "remote_pid": fallback_pid,
            "signal": "SIGTERM",
            "signalled": False,
            "already_exited": False,
            "error": "missing ssh host",
        }

    payload = {
        "remote_pid": meta.get("remote_pid"),
        "remote_task_dir": str(meta.get("remote_task_dir") or ""),
        "reason": reason,
    }
    try:
        res = _ssh_python(ssh_host, _REMOTE_CANCEL_SCRIPT, payload, timeout=15)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        return {
            "ok": False,
            "target": target_name,
            "ssh": ssh_host,
            "remote_pid": fallback_pid,
            "signal": "SIGTERM",
            "signalled": False,
            "already_exited": False,
            "error": str(exc),
        }

    if not isinstance(res, dict):
        return {
            "ok": False,
            "target": target_name,
            "ssh": ssh_host,
            "remote_pid": fallback_pid,
            "signal": "SIGTERM",
            "signalled": False,
            "already_exited": False,
            "error": "invalid response from remote cancel script",
        }

    return {
        "ok": bool(res.get("ok", False)),
        "target": target_name,
        "ssh": ssh_host,
        "remote_pid": _parse_pid(res.get("remote_pid")) if "remote_pid" in res else fallback_pid,
        "signal": "SIGTERM",
        "signalled": bool(res.get("signalled", False)),
        "already_exited": bool(res.get("already_exited", False)),
        "error": str(res.get("error") or ""),
    }


def _read_cancelled_stopped(tdir: Path) -> dict[str, Any] | None:
    stopped_path = tdir / "STOPPED.json"
    if not stopped_path.exists():
        return None
    try:
        data = json.loads(stopped_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and data.get("error_class") == "cancelled":
        return data
    return None


def _format_cancelled_remote_msg(meta: dict[str, Any], target_name: str, stopped: dict[str, Any]) -> str:
    reason = str(stopped.get("error") or stopped.get("reason") or "user_cancelled")
    return (
        f"## Remote Task Needs Attention: {meta['title']} (`{meta['task_id']}`)\n"
        f"- **Status**: `needs_attention` (`cancelled`, `{stopped.get('reason') or 'user_cancelled'}`) | **Target**: `{target_name}`\n"
        f"- **Reason**: `{reason[:400]}`"
    )


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def finalize_remote_done(
    meta: dict[str, Any],
    target_cfg: dict[str, Any],
    remote_done: dict[str, Any],
    *,
    pull_artifacts: bool = True,
) -> tuple[dict[str, Any], str]:
    """Build attested DONE.json payload and report.md text for a succeeded remote task."""
    task_id = meta["task_id"]
    target_name = meta.get("execution_target", "remote")
    rc = _safe_int(remote_done.get("returncode"), 0)
    summary = str(remote_done.get("summary") or "").strip()
    elapsed = float(
        remote_done.get("elapsed_seconds")
        or round(time.time() - float(meta.get("created_ts", time.time())), 1)
    )
    remote_cid = str(remote_done.get("remote_conversation_id") or "")

    git_snap = remote_done.get("git") if isinstance(remote_done.get("git"), dict) else {}
    in_git = bool(git_snap.get("in_git", False))
    base_sha = str(git_snap.get("base_sha") or "")
    head_sha = str(git_snap.get("head_sha") or "")
    commits_added = _safe_int(git_snap.get("commits_added"), 0)
    dirty_files = [str(x) for x in (git_snap.get("dirty_files") or [])]
    dirty_tree = bool(dirty_files)
    actual_files_changed = [str(x) for x in (git_snap.get("actual_files_changed") or [])]

    if in_git:
        files_changed = actual_files_changed
    else:
        fallback_changed = [str(x) for x in (remote_done.get("files_changed") or [])]
        files_changed = sorted(set(actual_files_changed) | set(fallback_changed))

    attestation = {
        "in_git": in_git,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "commits_added": commits_added,
        "dirty_tree": dirty_tree,
        "dirty_files": dirty_files,
        "actual_files_changed": actual_files_changed,
        "remote_host": target_cfg.get("ssh"),
        "remote_returncode": rc,
        "remote_task_dir": meta.get("remote_task_dir", ""),
    }

    done_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "title": meta["title"],
        "execution_target": target_name,
        "conversation_id": remote_cid or f"remote:{target_name}:{task_id}",
        "status": "ok",
        "summary": summary[:4000],
        "verification": f"remote agy exit=0 on {target_name}",
        "files_changed": files_changed,
        "decisions": "",
        "open_questions": "",
        "elapsed_seconds": elapsed,
        "completed_at": remote_done.get("completed_at") or now_iso(),
        "attestation": attestation,
    }
    budget_warnings = meta.get("budget_warnings")
    if isinstance(budget_warnings, list) and budget_warnings:
        done_payload["budget_warnings"] = list(budget_warnings)
    if isinstance(meta.get("budgets"), dict):
        done_payload["budgets"] = dict(meta["budgets"])

    pulled_result: dict[str, Any] | None = None
    configured_artifacts = list(target_cfg.get("pull_artifacts") or [])
    if pull_artifacts and configured_artifacts:
        ws_raw = meta.get("workspace_root") or meta.get("cwd") or ""
        workspace_root = Path(str(ws_raw)) if ws_raw else Path.cwd()
        pulled_result = pull_remote_artifacts(target_cfg, workspace_root, configured_artifacts)
        done_payload["pulled_artifacts"] = pulled_result

    if in_git:
        b_short = base_sha[:12] if base_sha else "(empty)"
        h_short = head_sha[:12] if head_sha else "(empty)"
        dirty_label = f"yes ({len(dirty_files)})" if dirty_tree else "no"
        att_line = f"- Attestation: git={b_short}..{h_short} (+{commits_added} commits) | dirty={dirty_label}\n"
    else:
        att_line = "- Attestation: git=none | dirty=n/a\n"

    report_parts = [
        f"## Remote Task Result: {meta['title']} (`{task_id}`)\n",
        f"- **Status**: `ok` | **Target**: `{target_name}` (`{target_cfg.get('ssh')}`) | **Duration**: {elapsed}s\n",
        f"- **Remote Conversation**: `{remote_cid}`\n" if remote_cid else "",
        f"- **Model**: `{meta.get('model')}`\n",
        att_line,
        f"\n### Summary\n{summary or '(empty output)'}\n",
        "\n### Files Changed (git-verified)\n",
    ]
    if files_changed:
        report_parts.extend(f"- `{p}`\n" for p in files_changed)
    elif in_git:
        report_parts.append("(none)\n")
    else:
        report_parts.append("(not a git repository)\n")

    if pulled_result is not None:
        report_parts.append("\n### Pulled Artifacts\n")
        for item in pulled_result.get("pulled") or []:
            sha_short = str(item.get("sha256") or "")[:12]
            report_parts.append(
                f"- pulled: `{item.get('file')}` ({item.get('bytes')} bytes, sha256=`{sha_short}`)\n"
            )
        for item in pulled_result.get("skipped") or []:
            report_parts.append(
                f"- skipped: `{item.get('file')}` ({item.get('reason')})\n"
            )
        for item in pulled_result.get("errors") or []:
            report_parts.append(
                f"- error: `{item.get('file')}` ({item.get('error')})\n"
            )
        if not (pulled_result.get("pulled") or pulled_result.get("skipped") or pulled_result.get("errors")):
            report_parts.append("(none)\n")

    if isinstance(budget_warnings, list) and budget_warnings:
        report_parts.append("\n### Budget Warnings\n")
        for warn in budget_warnings:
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
                report_parts.append(f"- [{scope}] {msg}{suffix}\n")
            else:
                report_parts.append(f"- {warn}\n")

    return done_payload, "".join(report_parts)


def wait_remote_task(
    meta: dict[str, Any],
    target_cfg: dict[str, Any],
    tdir: Path,
    poll: float,
    timeout: float,
    pull_artifacts: bool = True,
) -> tuple[int, str]:
    """Wait for a remote `--target` task over SSH and mirror DONE.json / report.md locally."""
    t_start = time.time()
    task_id = meta["task_id"]
    target_name = meta.get("execution_target", "remote")

    while True:
        if (tdir / "DONE.json").exists():
            rep = tdir / "report.md"
            return 0, rep.read_text(encoding="utf-8").strip() if rep.exists() else (tdir / "DONE.json").read_text(encoding="utf-8").strip()

        cancelled = _read_cancelled_stopped(tdir)
        if cancelled is not None:
            return 4, _format_cancelled_remote_msg(meta, target_name, cancelled)

        try:
            polled = poll_remote_task(meta, target_cfg)
        except Exception as exc:  # noqa: BLE001
            cancelled = _read_cancelled_stopped(tdir)
            if cancelled is not None:
                return 4, _format_cancelled_remote_msg(meta, target_name, cancelled)
            if (time.time() - t_start) >= timeout:
                return 5, f"## Remote Task Wait Timed Out: {meta['title']} (`{task_id}`)\n- SSH poll error: {exc}"
            time.sleep(max(3.0, poll))
            continue

        cancelled = _read_cancelled_stopped(tdir)
        if cancelled is not None:
            return 4, _format_cancelled_remote_msg(meta, target_name, cancelled)

        if polled.get("done"):
            rd = polled.get("remote_done") or {}
            rc = int(rd.get("returncode", 1))
            summary = str(rd.get("summary") or "").strip()
            stderr = str(rd.get("stderr") or rd.get("error") or "").strip()

            if rc == 0:
                done_payload, report_text = finalize_remote_done(
                    meta,
                    target_cfg,
                    rd,
                    pull_artifacts=pull_artifacts,
                )
                cancelled = _read_cancelled_stopped(tdir)
                if cancelled is not None:
                    return 4, _format_cancelled_remote_msg(meta, target_name, cancelled)
                atomic_write_text(tdir / "report.md", report_text)
                atomic_write_json(tdir / "DONE.json", done_payload)
                return 0, report_text.strip()

            cancelled = _read_cancelled_stopped(tdir)
            if cancelled is not None:
                return 4, _format_cancelled_remote_msg(meta, target_name, cancelled)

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
            atomic_write_json(tdir / "STOPPED.json", stopped_payload)
            msg = (
                f"## Remote Task Needs Attention: {meta['title']} (`{task_id}`)\n"
                f"- **Status**: `needs_attention` (`{err_class}`, remote exit `{rc}`) | **Target**: `{target_name}`\n"
                f"- **Error**: `{stderr[:400] or 'see remote wrapper.log'}`\n"
                + (f"\n### Remote Output\n{summary[:1200]}" if summary else "")
            )
            return 4, msg

        if not polled.get("running"):
            cancelled = _read_cancelled_stopped(tdir)
            if cancelled is not None:
                return 4, _format_cancelled_remote_msg(meta, target_name, cancelled)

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
            atomic_write_json(tdir / "STOPPED.json", stopped_payload)
            return (
                4,
                f"## Remote Task Needs Attention: {meta['title']} (`{task_id}`)\n"
                f"- **Status**: `needs_attention` (`{err_class}`, remote process exited without result) | **Target**: `{target_name}`\n"
                f"- **Remote Log Tail**:\n```\n{tail[:1000]}\n```",
            )

        if (time.time() - t_start) >= timeout:
            return (
                5,
                f"## Remote Task Wait Timed Out: {meta['title']} (`{task_id}`)\n"
                f"- **Target**: `{target_name}` | Remote PID `{meta.get('remote_pid')}` is still running.\n"
                f"- Re-run `wait {task_id}` to keep watching.",
            )

        time.sleep(max(3.0, poll))
