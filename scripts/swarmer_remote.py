#!/usr/bin/env python3
"""Remote SSH target health/drift probing and sanctioned `agy -p --server`
remote execution for Swarmer v1.1 (Upgrade 5)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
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

# Executed remotely via `ssh <host> python3 - <json_payload>`
_REMOTE_PROBE_SCRIPT = r"""
import hashlib, json, os, re, shutil, socket, subprocess, sys
from pathlib import Path

cfg = json.loads(sys.stdin.read())
remote_cwd = os.path.expanduser(cfg.get("remote_cwd") or "~")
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
    p = Path(remote_cwd) / rel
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

_REMOTE_WRAPPER_CODE = r"""#!/usr/bin/env python3
import json, os, shutil, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

spec_path = Path(sys.argv[1])
spec = json.loads(spec_path.read_text(encoding="utf-8"))
tdir = spec_path.parent
t0 = time.time()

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
    res_obj = {
        "returncode": 127,
        "status": "failed",
        "error": "agy binary not found on remote host",
        "stdout": "",
        "stderr": "agy binary not found on remote host",
        "elapsed_seconds": 0.0,
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (tdir / "remote_done.json").write_text(json.dumps(res_obj, indent=2), encoding="utf-8")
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
    cwd=os.path.expanduser(spec.get("remote_cwd") or "~"),
    env=env,
    capture_output=True,
    text=True,
    check=False,
)
elapsed = round(time.time() - t0, 1)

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
tdir = Path(payload["remote_task_dir"])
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
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""
    cmd = ["ssh", *SSH_BASE_OPTS, ssh_host, remote_cmd]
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

    files = {"brief.md": brief_doc, "pulse.md": pulse_doc}
    if invariants_doc:
        files["invariants.md"] = invariants_doc
    if memory_doc:
        files["memory.md"] = memory_doc

    prompt_lines = [
        f"[SWARMER_REMOTE_TASK_ID={task_id}] {title}",
        "",
        "You are executing an isolated task dispatched by the local Swarmer Mega-Coordinator.",
        f"- Access: `{access}`" + (" (READ-ONLY: do NOT modify project files)" if access == "ro" else ""),
        f"- Requested Mode: `{mode}`",
        "",
        "## Live Workspace Pulse",
        pulse_doc.strip(),
        "",
    ]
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
    }


def poll_remote_task(meta: dict[str, Any], target_cfg: dict[str, Any]) -> dict[str, Any]:
    ssh_host = str(target_cfg["ssh"])
    rdir = str(meta.get("remote_task_dir") or "")
    if not rdir:
        return {"done": True, "running": False, "remote_done": {"returncode": 1, "status": "failed", "error": "missing remote_task_dir"}}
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


def wait_remote_task(
    meta: dict[str, Any],
    target_cfg: dict[str, Any],
    tdir: Path,
    poll: float,
    timeout: float,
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

        if polled.get("done"):
            rd = polled.get("remote_done") or {}
            rc = int(rd.get("returncode", 1))
            summary = str(rd.get("summary") or "").strip()
            stderr = str(rd.get("stderr") or rd.get("error") or "").strip()
            elapsed = float(rd.get("elapsed_seconds") or round(time.time() - float(meta.get("created_ts", time.time())), 1))
            remote_cid = str(rd.get("remote_conversation_id") or "")

            if rc == 0:
                done_payload = {
                    "schema_version": SCHEMA_VERSION,
                    "task_id": task_id,
                    "title": meta["title"],
                    "execution_target": target_name,
                    "conversation_id": remote_cid or f"remote:{target_name}:{task_id}",
                    "status": "ok",
                    "summary": summary[:4000],
                    "verification": f"remote agy exit=0 on {target_name}",
                    "files_changed": [],
                    "decisions": "",
                    "open_questions": "",
                    "elapsed_seconds": elapsed,
                    "completed_at": rd.get("completed_at") or now_iso(),
                    "attestation": {
                        "remote_host": target_cfg.get("ssh"),
                        "remote_returncode": rc,
                        "remote_task_dir": meta.get("remote_task_dir", ""),
                    },
                }
                report_text = (
                    f"## Remote Task Result: {meta['title']} (`{task_id}`)\n"
                    f"- **Status**: `ok` | **Target**: `{target_name}` (`{target_cfg.get('ssh')}`) | **Duration**: {elapsed}s\n"
                    + (f"- **Remote Conversation**: `{remote_cid}`\n" if remote_cid else "")
                    + f"- **Model**: `{meta.get('model')}`\n\n"
                    f"### Summary\n{summary or '(empty output)'}\n"
                )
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
