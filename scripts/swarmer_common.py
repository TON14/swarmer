#!/usr/bin/env python3
"""Shared utilities, config loading, RPC, transcript telemetry, error taxonomy,
and model cooldown tracking for Swarmer CLI and Stop hook."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

VALID_AUTO_ARCHIVE_MODES = ("ok", "all", "off")
VALID_MODES = ("swarm", "single")
VALID_BUDGET_ACTIONS = ("warn", "pause", "cancel")
DEFAULT_MODEL = "gemini-helium-xhigh"
DEFAULT_VERIFIER_MODEL = "gemini-helium-xhigh"
CROSS_VERIFIER_MODEL = "gemini-4-neon-xhigh"

DEFAULT_USER_CONFIG: dict[str, Any] = {
    "auto_archive": "ok",
    "auto_archive_on_resume": True,
    "auto_archive_keep_last": 10,
    "auto_bootstrap_after_compact": True,
    "default_mode": "swarm",
    "enforce_swarm": True,
    "default_model": DEFAULT_MODEL,
    "default_fallback_model": CROSS_VERIFIER_MODEL,
    "default_verifier_model": "",
    "default_cross_verify": False,
    "default_max_runtime": 0,
    "default_max_tokens": 0,
    "default_max_compactions": 0,
    "default_budget_action": "pause",
}

MODEL_ALIASES: dict[str, str] = {
    "helium-xhigh": "gemini-helium-xhigh",
    "helium-high": "gemini-helium-high",
    "helium-medium": "gemini-helium-medium",
    "helium-low": "gemini-helium-low",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "neon-high": "gemini-4-neon-high",
    "neon-medium": "gemini-4-neon-medium",
    "neon-low": "gemini-4-neon-low",
    "carbon-high": "gemini-4-carbon-high",
    "carbon-medium": "gemini-4-carbon-medium",
    "carbon-low": "gemini-4-carbon-low",
    "hydrogen-xhigh": "gemini-4-hydrogen-xhigh",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "opus-high": "claude-opus-5-5-high",
    "sonnet-high": "claude-sonnet-5-5-high",
}

CONTEXT_WARN_TOKENS = 120_000

HARD_TERMINATION_REASONS = {
    "ERROR",
    "USER_CANCELED",
    "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS",
    "MAX_TOKEN_BUDGET_EXCEEDED",
}

SWARM_WAIT_TERMINATION_REASONS = {
    "TERMINAL_CUSTOM_HOOK",
    "TERMINAL_STEP_TYPE",
    "INJECTED_RESPONSE",
}

DEFAULT_COOLDOWN_SECONDS = 300
MIN_COOLDOWN_SECONDS = 60
MAX_COOLDOWN_SECONDS = 3600

_RE_QUOTA_429 = re.compile(
    r"\b429\b|resource_exhausted|quota\s+exceeded|rate\s*limit|too\s+many\s+requests|"
    r"5h\s+quota|capacity\s+exhausted|model\s+overloaded",
    re.IGNORECASE,
)
_RE_ENOSPC = re.compile(
    r"\benospc\b|no\s+space\s+left\s+on\s+device|disk\s+full",
    re.IGNORECASE,
)
_RE_TIMEOUT = re.compile(
    r"\btimed?\s*out\b|deadline\s+exceeded|context\s+deadline",
    re.IGNORECASE,
)
_RE_PERMISSION = re.compile(
    r"awaiting\s+approval|approval\s+required|waiting\s+for\s+(?:user\s+)?(?:permission|approval|confirmation)|"
    r"permission\s+denied\s+by\s+user|approve\s+this\s+command|needs?\s+user\s+approval",
    re.IGNORECASE,
)
_RE_RETRY_AFTER = re.compile(
    r"(?:retry[- ]?after|wait|cooldown|try\s+again\s+in)[^\d]{0,20}(\d+)\s*(s|sec|seconds|m|min|minutes|h|hr|hours)?",
    re.IGNORECASE,
)
_RE_BG_TASK_START = re.compile(
    r"Tool is running as a background task with task id:\s*([^\s\"'<>`]+)"
)
_RE_BG_TASK_LOG = re.compile(
    r"Task logs are available at:\s*(file://[^\r\n\"'<>`]+)"
)
_RE_BG_TASK_STILL_RUNNING = re.compile(
    r"Background command is still running after\s+\d+(?:\.\d+)?s?:",
    re.IGNORECASE,
)
_RE_BG_TASK_FINISHED = re.compile(
    r'Task id\s+"([^"]+)"\s+(?:finished|was\s+(?:canceled|cancelled))\s+with\s+result:',
    re.IGNORECASE,
)
_RE_BG_TASK_CANCELLED_DONE = re.compile(
    r'Task\s+"([^"]+)"\s+(?:canceled|cancelled)\.',
    re.IGNORECASE,
)
_SAFE_BG_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent


def state_root() -> Path:
    override = os.environ.get("SWARMER_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "swarmer"
    return Path.home() / ".local" / "state" / "swarmer"


def app_data_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def resolve_model(raw: str | None, default: str = DEFAULT_MODEL) -> str:
    if not raw:
        return default
    key = raw.strip().lower()
    return MODEL_ALIASES.get(key, raw.strip())


def _resolve_git_identity(path: Path) -> tuple[Path, Path] | None:
    """Walk upward from `path` using pure Python (zero subprocess) to find
    `(toplevel_root, common_dir)`. Handles linked worktrees via `gitdir:` ->
    `commondir` and submodules (distinct `gitdir:` without `commondir`).
    """
    try:
        cur = path.expanduser().resolve()
    except OSError:
        return None
    for _ in range(64):
        dot_git = cur / ".git"
        try:
            if dot_git.is_dir():
                common_dir = dot_git.resolve()
                commondir_file = dot_git / "commondir"
                if commondir_file.is_file():
                    raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_common:
                        cpath = Path(raw_common)
                        common_dir = (cpath if cpath.is_absolute() else (dot_git / cpath)).resolve()
                return cur, common_dir
            if dot_git.is_file():
                raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                first_line = raw.splitlines()[0].strip() if raw else ""
                if first_line.lower().startswith("gitdir:"):
                    raw_gitdir = first_line.split(":", 1)[1].strip()
                    if raw_gitdir:
                        gpath = Path(raw_gitdir)
                        gitdir = (gpath if gpath.is_absolute() else (cur / gpath)).resolve()
                        common_dir = gitdir
                        commondir_file = gitdir / "commondir"
                        if commondir_file.is_file():
                            raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                            if raw_common:
                                cpath = Path(raw_common)
                                common_dir = (cpath if cpath.is_absolute() else (gitdir / cpath)).resolve()
                        return cur, common_dir
        except OSError:
            return None
        if cur == cur.parent:
            break
        cur = cur.parent
    return None


def _primary_workspace_path() -> Path:
    override = os.environ.get("SWARMER_PRIMARY_WORKSPACE", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(os.getcwd()).resolve()


def _canonical_project_root(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    git_id = _resolve_git_identity(resolved)
    if git_id is not None:
        common_dir = git_id[1]
        if common_dir.name == ".git":
            return common_dir.parent
        return common_dir
    return resolved


def _is_same_workspace(target: Path, primary: Path) -> bool:
    t_res = target.expanduser().resolve()
    p_res = primary.expanduser().resolve()
    t_git = _resolve_git_identity(t_res)
    p_git = _resolve_git_identity(p_res)
    if t_git is not None and p_git is not None:
        return t_git[1] == p_git[1]
    if p_git is not None:
        return t_res.is_relative_to(p_git[0])
    if t_git is not None:
        return t_git[0].is_relative_to(p_res)
    return t_res.is_relative_to(p_res)


def resolve_project_identity(
    project_id: str | None = None,
    cwd: str | None = None,
    *,
    primary_cwd: str | None = None,
    ambient_project_id: str | None = None,
) -> tuple[str, str]:
    """Return `(effective_project_id, project_key)` with multi-root isolation.

    - Explicit `project_id` is always honored as-is.
    - Otherwise, ambient `ANTIGRAVITY_PROJECT_ID` (or `ambient_project_id`) is
      used only when `cwd` is omitted or resolves to the same workspace / git
      repository (matching `--git-common-dir`, including linked worktrees and
      subdirectories, via zero-subprocess `.git` traversal).
    - Foreign repositories or directories outside the primary workspace receive
      an isolated deterministic `dir-<12hex>` key and empty `effective_project_id`.
    """
    explicit = (project_id or "").strip()
    if explicit:
        return explicit, re.sub(r"[^a-zA-Z0-9._-]", "_", explicit)

    env_pid = (ambient_project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    if env_pid:
        if cwd is None or not str(cwd).strip():
            return env_pid, re.sub(r"[^a-zA-Z0-9._-]", "_", env_pid)
        target = Path(str(cwd)).expanduser()
        primary = (
            Path(str(primary_cwd)).expanduser()
            if primary_cwd and str(primary_cwd).strip()
            else _primary_workspace_path()
        )
        if _is_same_workspace(target, primary):
            return env_pid, re.sub(r"[^a-zA-Z0-9._-]", "_", env_pid)

    base = _canonical_project_root(Path(str(cwd) if (cwd and str(cwd).strip()) else os.getcwd()))
    digest = hashlib.sha256(str(base).encode("utf-8")).hexdigest()[:12]
    return "", f"dir-{digest}"


def project_key(
    project_id: str | None = None,
    cwd: str | None = None,
    *,
    primary_cwd: str | None = None,
    ambient_project_id: str | None = None,
) -> str:
    _eff_pid, pkey = resolve_project_identity(
        project_id,
        cwd,
        primary_cwd=primary_cwd,
        ambient_project_id=ambient_project_id,
    )
    return pkey


def tasks_dir() -> Path:
    d = state_root() / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def by_conv_dir() -> Path:
    d = state_root() / "by_conv"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cooldowns_dir() -> Path:
    d = state_root() / "cooldowns"
    d.mkdir(parents=True, exist_ok=True)
    return d


def coordinators_dir() -> Path:
    d = state_root() / "coordinators"
    d.mkdir(parents=True, exist_ok=True)
    return d


def chains_dir() -> Path:
    d = state_root() / "chains"
    d.mkdir(parents=True, exist_ok=True)
    return d


def project_dir(pkey: str) -> Path:
    d = state_root() / "projects" / pkey
    d.mkdir(parents=True, exist_ok=True)
    return d


def memory_path(pkey: str) -> Path:
    return project_dir(pkey) / "memory.md"


def invariants_path(pkey: str) -> Path:
    return project_dir(pkey) / "invariants.md"


def user_config_path() -> Path:
    return state_root() / "config.json"


def load_user_config() -> dict[str, Any]:
    data = read_json(user_config_path())
    return data if isinstance(data, dict) else {}


def save_user_config(data: dict[str, Any]) -> Path:
    p = user_config_path()
    atomic_write_json(p, data)
    return p


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return default


def _parse_optional_model(val: Any) -> tuple[bool, str]:
    """Parse an optional model setting where "" or "none" explicitly clears it.

    Returns `(is_present, resolved_model_or_empty)`.
    """
    if not isinstance(val, str):
        return False, ""
    stripped = val.strip()
    if not stripped or stripped.lower() == "none":
        return True, ""
    return True, resolve_model(stripped)


def resolve_model_defaults(
    project_cfg: dict[str, Any] | None = None,
    cli_model: str | None = None,
    cli_fallback_model: str | None = None,
    no_fallback: bool = False,
    cli_verifier_model: str | None = None,
    cli_cross_verify: bool | None = None,
) -> dict[str, Any]:
    """Resolve effective model and verification defaults with precedence:
    CLI flag > `.swarmer.json` (`project_cfg`) > user `config.json` > `DEFAULT_USER_CONFIG`.
    """
    pcfg = project_cfg if isinstance(project_cfg, dict) else {}
    ucfg = load_user_config()

    model = resolve_model(str(DEFAULT_USER_CONFIG["default_model"]))
    model_src = "default"
    if isinstance(ucfg.get("default_model"), str) and ucfg["default_model"].strip():
        model = resolve_model(ucfg["default_model"])
        model_src = "user_config"
    if isinstance(pcfg.get("default_model"), str) and pcfg["default_model"].strip():
        model = resolve_model(pcfg["default_model"])
        model_src = "project_config"
    if isinstance(cli_model, str) and cli_model.strip():
        model = resolve_model(cli_model)
        model_src = "cli"

    default_fb = DEFAULT_USER_CONFIG["default_fallback_model"]
    fallback_model = resolve_model(str(default_fb)) if default_fb else ""
    fallback_src = "default"
    if "default_fallback_model" in ucfg:
        present, parsed = _parse_optional_model(ucfg["default_fallback_model"])
        if present:
            fallback_model = parsed
            fallback_src = "user_config"
    if "default_fallback_model" in pcfg:
        present, parsed = _parse_optional_model(pcfg["default_fallback_model"])
        if present:
            fallback_model = parsed
            fallback_src = "project_config"
    if no_fallback:
        fallback_model = ""
        fallback_src = "cli"
    elif cli_fallback_model is not None:
        present, parsed = _parse_optional_model(cli_fallback_model)
        if present:
            fallback_model = parsed
            fallback_src = "cli"

    cross_verify = bool(DEFAULT_USER_CONFIG["default_cross_verify"])
    cross_src = "default"
    if "default_cross_verify" in ucfg and ucfg["default_cross_verify"] is not None:
        cross_verify = _parse_bool(ucfg["default_cross_verify"], cross_verify)
        cross_src = "user_config"
    if "default_cross_verify" in pcfg and pcfg["default_cross_verify"] is not None:
        cross_verify = _parse_bool(pcfg["default_cross_verify"], cross_verify)
        cross_src = "project_config"
    if cli_cross_verify is not None:
        cross_verify = bool(cli_cross_verify)
        cross_src = "cli"

    default_ver = DEFAULT_USER_CONFIG["default_verifier_model"]
    raw_verifier = resolve_model(str(default_ver)) if default_ver else ""
    verifier_src = "default"
    if "default_verifier_model" in ucfg:
        present, parsed = _parse_optional_model(ucfg["default_verifier_model"])
        if present:
            raw_verifier = parsed
            verifier_src = "user_config"
    if "default_verifier_model" in pcfg:
        present, parsed = _parse_optional_model(pcfg["default_verifier_model"])
        if present:
            raw_verifier = parsed
            verifier_src = "project_config"
    if cli_verifier_model is not None:
        present, parsed = _parse_optional_model(cli_verifier_model)
        if present:
            raw_verifier = parsed
            verifier_src = "cli"

    if raw_verifier:
        verifier_model = raw_verifier
    elif cross_verify:
        verifier_model = CROSS_VERIFIER_MODEL
    else:
        verifier_model = model

    return {
        "model": model,
        "fallback_model": fallback_model,
        "verifier_model": verifier_model,
        "raw_verifier_model": raw_verifier,
        "cross_verify": cross_verify,
        "sources": {
            "model": model_src,
            "fallback_model": fallback_src,
            "verifier_model": verifier_src,
            "cross_verify": cross_src,
        },
    }


def resolve_archive_policy(
    project_cfg: dict[str, Any] | None = None,
    cli_auto_archive: str | None = None,
) -> dict[str, Any]:
    """Resolve effective auto-archive settings with clear precedence:
    CLI flag > `.swarmer.json` > env `SWARMER_AUTO_ARCHIVE` > user `config.json` > defaults.
    """
    pcfg = project_cfg if isinstance(project_cfg, dict) else {}
    ucfg = load_user_config()

    mode = DEFAULT_USER_CONFIG["auto_archive"]
    mode_src = "default"
    if isinstance(ucfg.get("auto_archive"), str) and ucfg["auto_archive"].lower() in VALID_AUTO_ARCHIVE_MODES:
        mode = ucfg["auto_archive"].lower()
        mode_src = "user_config"
    env_mode = os.environ.get("SWARMER_AUTO_ARCHIVE", "").strip().lower()
    if env_mode in VALID_AUTO_ARCHIVE_MODES:
        mode = env_mode
        mode_src = "env"
    if isinstance(pcfg.get("auto_archive"), str) and pcfg["auto_archive"].lower() in VALID_AUTO_ARCHIVE_MODES:
        mode = pcfg["auto_archive"].lower()
        mode_src = "project_config"
    if cli_auto_archive and cli_auto_archive.lower() in VALID_AUTO_ARCHIVE_MODES:
        mode = cli_auto_archive.lower()
        mode_src = "cli"

    on_resume = bool(DEFAULT_USER_CONFIG["auto_archive_on_resume"])
    resume_src = "default"
    if "auto_archive_on_resume" in ucfg:
        on_resume = _parse_bool(ucfg["auto_archive_on_resume"], on_resume)
        resume_src = "user_config"
    if "auto_archive_on_resume" in pcfg:
        on_resume = _parse_bool(pcfg["auto_archive_on_resume"], on_resume)
        resume_src = "project_config"

    keep_last = int(DEFAULT_USER_CONFIG["auto_archive_keep_last"])
    keep_src = "default"
    if "auto_archive_keep_last" in ucfg:
        try:
            keep_last = max(0, int(ucfg["auto_archive_keep_last"]))
            keep_src = "user_config"
        except (TypeError, ValueError):
            pass
    if "auto_archive_keep_last" in pcfg:
        try:
            keep_last = max(0, int(pcfg["auto_archive_keep_last"]))
            keep_src = "project_config"
        except (TypeError, ValueError):
            pass

    return {
        "auto_archive": mode,
        "auto_archive_on_resume": on_resume,
        "auto_archive_keep_last": keep_last,
        "sources": {
            "auto_archive": mode_src,
            "auto_archive_on_resume": resume_src,
            "auto_archive_keep_last": keep_src,
        },
    }


def resolve_auto_bootstrap_policy(
    project_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective post-compact auto-bootstrap setting with precedence:
    `.swarmer.json` (`project_cfg`) > user `config.json` > `DEFAULT_USER_CONFIG`.
    """
    pcfg = project_cfg if isinstance(project_cfg, dict) else {}
    ucfg = load_user_config()

    enabled = bool(DEFAULT_USER_CONFIG["auto_bootstrap_after_compact"])
    src = "default"
    if "auto_bootstrap_after_compact" in ucfg and ucfg["auto_bootstrap_after_compact"] is not None:
        enabled = _parse_bool(ucfg["auto_bootstrap_after_compact"], enabled)
        src = "user_config"
    if "auto_bootstrap_after_compact" in pcfg and pcfg["auto_bootstrap_after_compact"] is not None:
        enabled = _parse_bool(pcfg["auto_bootstrap_after_compact"], enabled)
        src = "project_config"

    return {
        "auto_bootstrap_after_compact": enabled,
        "source": src,
    }


def _normalize_mode(val: Any, label: str = "default_mode") -> str:
    if not isinstance(val, str):
        raise ValueError(f"Invalid {label}: {val!r}; expected one of {list(VALID_MODES)}.")
    normalized = val.strip().lower()
    if normalized not in VALID_MODES:
        raise ValueError(f"Invalid {label}: {val!r}; expected one of {list(VALID_MODES)}.")
    return normalized


def _normalize_strict_bool(val: Any, label: str = "enforce_swarm") -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"Invalid {label}: {val!r}; expected a boolean (true/false).")
    return val


def resolve_mode_policy(
    project_cfg: dict[str, Any] | None = None,
    cli_mode: str | None = None,
    allow_single: bool = False,
) -> dict[str, Any]:
    """Resolve effective execution mode and swarm-enforcement policy.

    Precedence:
      - `mode`: `cli_mode > project_cfg["default_mode"] > user_cfg["default_mode"] > DEFAULT_USER_CONFIG["default_mode"]`
      - `enforce_swarm`: `project_cfg["enforce_swarm"] > user_cfg["enforce_swarm"] > DEFAULT_USER_CONFIG["enforce_swarm"]`
    """
    pcfg = project_cfg if isinstance(project_cfg, dict) else {}
    ucfg = load_user_config()

    default_mode = _normalize_mode(DEFAULT_USER_CONFIG["default_mode"], "default_mode")
    mode_src = "default"
    if "default_mode" in ucfg and ucfg["default_mode"] is not None:
        default_mode = _normalize_mode(ucfg["default_mode"], "user config default_mode")
        mode_src = "user_config"
    if "default_mode" in pcfg and pcfg["default_mode"] is not None:
        default_mode = _normalize_mode(pcfg["default_mode"], "project config default_mode")
        mode_src = "project_config"

    raw_mode = default_mode
    if cli_mode is not None:
        raw_mode = _normalize_mode(cli_mode, "mode")
        mode_src = "cli"

    enforce_swarm = _normalize_strict_bool(DEFAULT_USER_CONFIG["enforce_swarm"], "enforce_swarm")
    enforce_src = "default"
    if "enforce_swarm" in ucfg and ucfg["enforce_swarm"] is not None:
        enforce_swarm = _normalize_strict_bool(ucfg["enforce_swarm"], "user config enforce_swarm")
        enforce_src = "user_config"
    if "enforce_swarm" in pcfg and pcfg["enforce_swarm"] is not None:
        enforce_swarm = _normalize_strict_bool(
            pcfg["enforce_swarm"], "project config enforce_swarm"
        )
        enforce_src = "project_config"

    allow_single_bool = bool(allow_single)
    if enforce_swarm and raw_mode == "single" and not allow_single_bool:
        mode = "swarm"
        mode_upgraded_from: str | None = "single"
        enforced_swarm = True
    else:
        mode = raw_mode
        mode_upgraded_from = None
        enforced_swarm = False

    return {
        "mode": mode,
        "enforce_swarm": enforce_swarm,
        "default_mode": default_mode,
        "allow_single": allow_single_bool,
        "mode_upgraded_from": mode_upgraded_from,
        "enforced_swarm": enforced_swarm,
        "sources": {
            "mode": mode_src,
            "enforce_swarm": enforce_src,
        },
    }


def should_auto_archive(policy_mode: str, status: str) -> bool:
    m = (policy_mode or "off").strip().lower()
    if m == "all":
        return True
    if m == "ok":
        return status == "ok"
    return False


_BUDGET_INT_KEYS = ("max_runtime", "max_tokens", "max_compactions")
_BUDGET_ALLOWED_KEYS = frozenset((*_BUDGET_INT_KEYS, "action", "budget_action"))


def normalize_budget_int(value: Any, field_name: str = "budget") -> int:
    """Validate and normalize a budget integer limit (>= 0; 0 disables).

    Rejects booleans, floats, negative integers, and invalid strings with ValueError.
    """
    if isinstance(value, bool):
        raise ValueError(
            f"Invalid {field_name}: boolean {value!r} is not allowed; expected non-negative integer."
        )
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"Invalid {field_name}: {value} must be >= 0.")
        return value
    if isinstance(value, float):
        raise ValueError(
            f"Invalid {field_name}: float {value!r} is not allowed; expected non-negative integer."
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not re.fullmatch(r"[0-9]+", stripped):
            raise ValueError(f"Invalid {field_name}: {value!r} is not a non-negative integer.")
        return int(stripped)
    raise ValueError(f"Invalid {field_name}: {value!r} is not a non-negative integer.")


def normalize_budget_action(value: Any) -> str:
    """Validate and normalize a budget breach action (case-insensitive strip)."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid budget action {value!r}; expected one of {list(VALID_BUDGET_ACTIONS)}."
        )
    normalized = value.strip().lower()
    if normalized not in VALID_BUDGET_ACTIONS:
        raise ValueError(
            f"Invalid budget action {value!r}; expected one of {list(VALID_BUDGET_ACTIONS)}."
        )
    return normalized


def _apply_budget_dict(target: dict[str, Any], raw: dict[str, Any], label: str) -> None:
    unknown = set(raw.keys()) - _BUDGET_ALLOWED_KEYS
    if unknown:
        raise ValueError(
            f"Unknown key(s) in {label}: {', '.join(sorted(str(k) for k in unknown))}."
        )
    for key in _BUDGET_INT_KEYS:
        if key in raw and raw[key] is not None:
            target[key] = normalize_budget_int(raw[key], field_name=key)
    has_action = "action" in raw and raw["action"] is not None
    has_budget_action = "budget_action" in raw and raw["budget_action"] is not None
    if has_action and has_budget_action:
        a1 = normalize_budget_action(raw["action"])
        a2 = normalize_budget_action(raw["budget_action"])
        if a1 != a2:
            raise ValueError(
                f"Conflicting 'action' ({a1!r}) and 'budget_action' ({a2!r}) in {label}."
            )
        target["action"] = a1
    elif has_action:
        target["action"] = normalize_budget_action(raw["action"])
    elif has_budget_action:
        target["action"] = normalize_budget_action(raw["budget_action"])


def normalize_budgets_override(
    raw: dict[str, Any] | None,
    *,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an optional budgets dict and merge over `base` (or defaults)."""
    result: dict[str, Any] = {
        "max_runtime": int(DEFAULT_USER_CONFIG["default_max_runtime"]),
        "max_tokens": int(DEFAULT_USER_CONFIG["default_max_tokens"]),
        "max_compactions": int(DEFAULT_USER_CONFIG["default_max_compactions"]),
        "action": str(DEFAULT_USER_CONFIG["default_budget_action"]),
    }
    if base is not None:
        if not isinstance(base, dict):
            raise ValueError(
                f"Invalid base budgets: expected a JSON object, got {type(base).__name__}."
            )
        _apply_budget_dict(result, base, label="base budgets")
    if raw is None:
        return result
    if not isinstance(raw, dict):
        raise ValueError(
            f"Invalid budgets: expected a JSON object, got {type(raw).__name__}."
        )
    _apply_budget_dict(result, raw, label="budgets")
    return result


def resolve_budget_policy(
    project_cfg: dict[str, Any] | None = None,
    cli_max_runtime: int | None = None,
    cli_max_tokens: int | None = None,
    cli_max_compactions: int | None = None,
    cli_budget_action: str | None = None,
    user_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective budget policy with precedence:
    CLI flag > `.swarmer.json` (`budgets` dict > top-level `default_max_*`/`default_budget_action`)
    > user `config.json` (`load_user_config()` when `user_cfg is None`) > `DEFAULT_USER_CONFIG`.

    Passing `0` via CLI explicitly disables a configured default limit.
    """
    pcfg = project_cfg if isinstance(project_cfg, dict) else {}
    ucfg = load_user_config() if user_cfg is None else (user_cfg if isinstance(user_cfg, dict) else {})

    result: dict[str, Any] = {
        "max_runtime": int(DEFAULT_USER_CONFIG["default_max_runtime"]),
        "max_tokens": int(DEFAULT_USER_CONFIG["default_max_tokens"]),
        "max_compactions": int(DEFAULT_USER_CONFIG["default_max_compactions"]),
        "action": str(DEFAULT_USER_CONFIG["default_budget_action"]),
    }

    for src in (ucfg, pcfg):
        for key in _BUDGET_INT_KEYS:
            top_key = f"default_{key}"
            if top_key in src and src[top_key] is not None:
                result[key] = normalize_budget_int(src[top_key], field_name=top_key)
        if "default_budget_action" in src and src["default_budget_action"] is not None:
            result["action"] = normalize_budget_action(src["default_budget_action"])

    if "budgets" in pcfg and pcfg["budgets"] is not None:
        result = normalize_budgets_override(pcfg["budgets"], base=result)

    if cli_max_runtime is not None:
        result["max_runtime"] = normalize_budget_int(cli_max_runtime, field_name="max_runtime")
    if cli_max_tokens is not None:
        result["max_tokens"] = normalize_budget_int(cli_max_tokens, field_name="max_tokens")
    if cli_max_compactions is not None:
        result["max_compactions"] = normalize_budget_int(
            cli_max_compactions, field_name="max_compactions"
        )
    if cli_budget_action is not None:
        result["action"] = normalize_budget_action(cli_budget_action)

    return result


def evaluate_budget(
    budgets: dict[str, Any] | None,
    elapsed_s: float | None,
    total_tokens: int,
    compactions: int,
    cache_read_tokens: int = 0,
) -> dict[str, Any]:
    """Evaluate observed runtime, active tokens (excluding cache reads), and compactions
    against budget limits (`limit > 0` and `observed >= limit`).
    """
    norm = normalize_budgets_override(budgets)
    max_runtime = norm["max_runtime"]
    max_tokens = norm["max_tokens"]
    max_compactions = norm["max_compactions"]
    action = norm["action"]

    obs_elapsed = None if elapsed_s is None else float(elapsed_s)
    obs_tokens = int(total_tokens)
    obs_compactions = int(compactions)
    obs_cache = int(cache_read_tokens)

    breached_metrics: list[str] = []
    if max_runtime > 0 and obs_elapsed is not None and obs_elapsed >= max_runtime:
        breached_metrics.append("max_runtime")
    if max_tokens > 0 and obs_tokens >= max_tokens:
        breached_metrics.append("max_tokens")
    if max_compactions > 0 and obs_compactions >= max_compactions:
        breached_metrics.append("max_compactions")

    return {
        "exceeded": bool(breached_metrics),
        "breached_metrics": breached_metrics,
        "action": action,
        "limits": {
            "max_runtime": max_runtime,
            "max_tokens": max_tokens,
            "max_compactions": max_compactions,
        },
        "observed": {
            "elapsed_s": obs_elapsed,
            "total_tokens": obs_tokens,
            "compactions": obs_compactions,
            "cache_read_tokens": obs_cache,
        },
    }


def append_budget_warnings(
    existing: list[dict[str, Any]] | None,
    eval_result: dict[str, Any],
    scope: str = "task",
    at: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Append deduplicated structured warnings for breached budget metrics.

    Deduplicates per `(scope, metric)`. Returns `(updated_list, newly_added_list)`.
    """
    updated = [dict(w) for w in existing if isinstance(w, dict)] if isinstance(existing, list) else []
    seen: set[tuple[str, str]] = {
        (str(w.get("scope") or "task"), str(w.get("metric") or "")) for w in updated
    }
    newly_added: list[dict[str, Any]] = []

    if not isinstance(eval_result, dict) or not eval_result.get("exceeded"):
        return updated, newly_added

    breached = eval_result.get("breached_metrics")
    if not isinstance(breached, list) or not breached:
        return updated, newly_added

    limits = eval_result.get("limits") if isinstance(eval_result.get("limits"), dict) else {}
    observed = eval_result.get("observed") if isinstance(eval_result.get("observed"), dict) else {}
    action = str(eval_result.get("action") or DEFAULT_USER_CONFIG["default_budget_action"])
    ts = at or now_iso()

    for raw_metric in breached:
        metric = str(raw_metric)
        key = (scope, metric)
        if key in seen:
            continue
        seen.add(key)

        limit_val = limits.get(metric, 0)
        if metric == "max_runtime":
            obs_val: Any = observed.get("elapsed_s")
            obs_fmt = f"{float(obs_val):.1f}s" if isinstance(obs_val, (int, float)) else str(obs_val)
            message = f"{scope} budget exceeded ({metric}): {obs_fmt} >= {limit_val}s (action={action})"
        elif metric == "max_tokens":
            obs_val = observed.get("total_tokens", 0)
            message = (
                f"{scope} budget exceeded ({metric}): {obs_val} >= {limit_val} "
                f"active tokens (action={action})"
            )
        elif metric == "max_compactions":
            obs_val = observed.get("compactions", 0)
            message = (
                f"{scope} budget exceeded ({metric}): {obs_val} >= {limit_val} "
                f"compactions (action={action})"
            )
        else:
            obs_val = observed.get(metric)
            message = f"{scope} budget exceeded ({metric}): {obs_val} >= {limit_val} (action={action})"

        entry = {
            "metric": metric,
            "action": action,
            "limit": limit_val,
            "observed": obs_val,
            "at": ts,
            "scope": scope,
            "message": message,
        }
        updated.append(entry)
        newly_added.append(entry)

    return updated, newly_added


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def load_project_config(start_dir: Path) -> tuple[dict[str, Any], Path | None]:
    """Locate and parse `.swarmer.json` walking upward from `start_dir`.

    Returns `(config_dict, config_dir)`. Raises RuntimeError on malformed JSON.
    """
    env_cfg = os.environ.get("SWARMER_CONFIG", "").strip()
    if env_cfg:
        p = Path(env_cfg).expanduser().resolve()
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Invalid SWARMER_CONFIG at {p}: {exc}") from exc
            if not isinstance(data, dict):
                raise RuntimeError(f"SWARMER_CONFIG at {p} must be a JSON object.")
            return data, p.parent
        return {}, None

    cur = start_dir.resolve()
    home = Path.home().resolve()
    for _ in range(12):
        candidate = cur / ".swarmer.json"
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Invalid .swarmer.json at {candidate}: {exc}") from exc
            if not isinstance(data, dict):
                raise RuntimeError(f".swarmer.json at {candidate} must be a JSON object.")
            return data, cur
        if cur == home or cur == cur.parent:
            break
        cur = cur.parent
    return {}, None


def conversation_rpc(method: str, body: dict[str, Any], timeout: int = 20) -> dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        raise RuntimeError(
            "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set in environment. "
            "Run swarmer.py from inside an Antigravity session."
        )
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"ConversationService/{method} connection failed: {exc}") from exc


def transcript_path_for(conversation_id: str) -> Path:
    return (
        app_data_dir()
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )


def scan_transcript_checkpoints(transcript_path: Path) -> tuple[int, int]:
    """Fast streaming scan returning `(checkpoint_count, last_checkpoint_step_index)`.

    Counts only JSON objects with `type == "CHECKPOINT"` and `source == "SYSTEM"`
    (defaulting missing `source` to `"SYSTEM"`). Returns `(0, -1)` if missing,
    empty, unreadable, or when no matching checkpoints exist.
    """
    count = 0
    last_step = -1
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "CHECKPOINT" not in line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") != "CHECKPOINT" or ev.get("source", "SYSTEM") != "SYSTEM":
                    continue
                count += 1
                raw_step = ev.get("step_index")
                if isinstance(raw_step, int) and not isinstance(raw_step, bool) and raw_step >= 0:
                    if raw_step > last_step:
                        last_step = raw_step
    except OSError:
        return (0, -1)
    return (count, last_step)


def register_coordinator_session(
    conversation_id: str,
    project_key: str,
    cwd: str,
    project_id: str = "",
    transcript_path: Path | None = None,
) -> dict[str, Any] | None:
    """Register or refresh a Swarmer Mega-Coordinator session record.

    Refuses empty conversation IDs and known Swarmer child sessions (those with
    an entry in `by_conv/`), without creating `coordinators/` on rejection.
    """
    cid = (conversation_id or "").strip()
    if not cid or (state_root() / "by_conv" / f"{cid}.json").exists():
        return None
    path = coordinators_dir() / f"{cid}.json"
    existing = read_json(path)
    ts = now_iso()
    if isinstance(existing, dict):
        raw_count = existing.get("last_checkpoint_count")
        last_count = (
            raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 0
        )
        raw_step = existing.get("last_checkpoint_step")
        last_step = (
            raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else -1
        )
        payload = dict(existing)
        payload["schema_version"] = existing.get("schema_version", SCHEMA_VERSION)
        payload["conversation_id"] = cid
        payload["project_key"] = project_key
        payload["project_id"] = project_id
        payload["cwd"] = cwd
        payload["last_checkpoint_count"] = last_count
        payload["last_checkpoint_step"] = last_step
        payload["created_at"] = existing.get("created_at") if existing.get("created_at") is not None else ts
        payload["updated_at"] = ts
        payload["last_injected_at"] = existing.get("last_injected_at")
        atomic_write_json(path, payload)
        return payload

    tp = transcript_path if transcript_path is not None else transcript_path_for(cid)
    cp_count, last_step = scan_transcript_checkpoints(tp)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "conversation_id": cid,
        "project_key": project_key,
        "project_id": project_id,
        "cwd": cwd,
        "last_checkpoint_count": cp_count,
        "last_checkpoint_step": last_step,
        "created_at": ts,
        "updated_at": ts,
        "last_injected_at": None,
    }
    atomic_write_json(path, payload)
    return payload


def _collect_nested_text(obj: Any, out: list[str], depth: int = 0) -> None:
    if depth > 6 or obj is None:
        return
    if isinstance(obj, str):
        if obj:
            out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            _collect_nested_text(item, out, depth + 1)
    elif isinstance(obj, dict):
        for key in ("text", "content", "message", "output", "result", "error"):
            if key in obj:
                _collect_nested_text(obj[key], out, depth + 1)


def _extract_step_text(ev: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("content", "text", "message", "output", "result"):
        if key in ev:
            _collect_nested_text(ev.get(key), parts)
    return "\n".join(parts)


def _parse_file_uri(uri: str) -> str | None:
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    decoded = urllib.parse.unquote(parsed.path)
    if not decoded or "\x00" in decoded:
        return None
    return decoded


def _fallback_bg_log_path(transcript_path: Path, task_id: str) -> Path | None:
    if (
        not task_id
        or ".." in task_id
        or "\\" in task_id
        or "\x00" in task_id
        or task_id.startswith("/")
        or task_id.count("/") > 1
    ):
        return None
    suffix = task_id.rsplit("/", 1)[-1] if "/" in task_id else task_id
    if not suffix or not _SAFE_BG_SUFFIX_RE.match(suffix):
        return None
    try:
        tasks_dir_path = (transcript_path.parent.parent / "tasks").resolve()
        candidate = (tasks_dir_path / f"{suffix}.log").resolve()
        if not candidate.is_relative_to(tasks_dir_path):
            return None
        return candidate
    except OSError:
        return None


def summarize_transcript(conversation_id: str, explicit_path: Path | None = None) -> dict[str, Any]:
    path = explicit_path if explicit_path is not None else transcript_path_for(conversation_id)
    stats: dict[str, Any] = {
        "exists": path.exists(),
        "steps": 0,
        "models": [],
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "last_context_tokens": 0,
        "max_context_tokens": 0,
        "compaction_count": 0,
        "last_assistant_text": "",
        "swarm_link": "",
        "recent_errors": [],
        "mtime": 0.0,
        "active_background_tasks": [],
        "active_background_log_mtime": 0.0,
    }
    if not path.exists():
        return stats
    try:
        stats["mtime"] = path.stat().st_mtime
        models: set[str] = set()
        recent_errors: list[str] = []
        active_bg: dict[str, str | None] = {}
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                stats["steps"] += 1
                ev_type = ev.get("type")
                ev_status = str(ev.get("status") or "").upper()
                ev_source = str(ev.get("source") or "SYSTEM").upper()
                content = str(ev.get("content") or "")
                ev_err = str(ev.get("error") or "")

                step_text = ""
                if ev_type == "GENERIC" or ev_type == "SYSTEM_MESSAGE":
                    step_text = _extract_step_text(ev)

                if ev_type == "CHECKPOINT":
                    stats["compaction_count"] += 1
                elif ev_type == "PLANNER_RESPONSE":
                    m = ev.get("model")
                    if m:
                        models.add(m)
                    in_t = int(ev.get("input_tokens") or 0)
                    cache_t = int(ev.get("cache_read_tokens") or 0)
                    out_t = int(ev.get("output_tokens") or 0)
                    stats["input_tokens"] += in_t
                    stats["cache_read_tokens"] += cache_t
                    stats["output_tokens"] += out_t
                    ctx = in_t + cache_t
                    if ctx:
                        stats["last_context_tokens"] = ctx
                        if ctx > stats["max_context_tokens"]:
                            stats["max_context_tokens"] = ctx
                    if content.strip():
                        stats["last_assistant_text"] = content.strip()
                elif ev_type == "GENERIC" and ev_status == "RUNNING":
                    m_start = _RE_BG_TASK_START.search(step_text)
                    if m_start:
                        tid = m_start.group(1).strip().rstrip(".,;:)]")
                        if tid:
                            log_path: str | None = None
                            m_log = _RE_BG_TASK_LOG.search(step_text)
                            if m_log:
                                raw_uri = m_log.group(1).strip().rstrip(".,;)]")
                                log_path = _parse_file_uri(raw_uri)
                            if log_path is not None or tid not in active_bg:
                                active_bg[tid] = log_path
                elif ev_type == "SYSTEM_MESSAGE":
                    if (
                        ev_source == "SYSTEM"
                        and _RE_BG_TASK_STILL_RUNNING.search(step_text)
                        and not re.search(
                            r'(?:^|\n|content=)\s*Task id\s+"[^"]+"\s+(?:finished|was\s+(?:canceled|cancelled))\s+with\s+result:',
                            step_text,
                            re.IGNORECASE,
                        )
                    ):
                        pass
                    else:
                        for m_fin in _RE_BG_TASK_FINISHED.finditer(step_text):
                            active_bg.pop(m_fin.group(1).strip(), None)
                elif ev_type == "GENERIC" and ev_status == "DONE":
                    for m_can in _RE_BG_TASK_CANCELLED_DONE.finditer(step_text):
                        active_bg.pop(m_can.group(1).strip(), None)

                if "sidecar://swarm/swarm_board/" in content and not stats["swarm_link"]:
                    m_link = re.search(r"sidecar://swarm/swarm_board/[^\s)\"']+", content)
                    if m_link:
                        stats["swarm_link"] = m_link.group(0)

                err_candidate = ev_err or ""
                if not err_candidate and content:
                    if (
                        _RE_QUOTA_429.search(content)
                        or _RE_ENOSPC.search(content)
                        or _RE_TIMEOUT.search(content)
                        or _RE_PERMISSION.search(content)
                    ):
                        err_candidate = content
                if err_candidate:
                    snippet = err_candidate.strip().replace("\n", " ")[:300]
                    recent_errors.append(snippet)
                    if len(recent_errors) > 6:
                        recent_errors = recent_errors[-6:]

        bg_tasks = sorted(active_bg.keys())
        bg_log_mtime = 0.0
        for tid in bg_tasks:
            explicit_log = active_bg[tid]
            log_candidate = Path(explicit_log) if explicit_log else _fallback_bg_log_path(path, tid)
            if log_candidate is None:
                continue
            try:
                mt = os.path.getmtime(log_candidate)
                if mt > bg_log_mtime:
                    bg_log_mtime = mt
            except OSError:
                pass

        stats["models"] = sorted(models)
        stats["recent_errors"] = recent_errors
        stats["active_background_tasks"] = bg_tasks
        stats["active_background_log_mtime"] = bg_log_mtime
    except OSError:
        pass
    return stats


def classify_failure(
    term_reason: str = "",
    error_msg: str = "",
    last_text: str = "",
    recent_errors: list[str] | None = None,
) -> tuple[str, int | None]:
    """Return `(error_class, retry_after_seconds_if_429)`.

    Canonical error classes:
      - quota_429
      - enospc
      - timeout
      - permission_wait
      - cancelled
      - budget_limit
      - runtime_error
      - idle_no_report
      - dependency_failed (chain-originated)
      - dependency_merge_failed (chain-originated)
    """
    tr = (term_reason or "").strip().upper()
    if tr == "USER_CANCELED":
        return "cancelled", None
    if tr in {"MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"}:
        return "budget_limit", None

    haystack_parts = [error_msg or "", last_text or ""]
    if recent_errors:
        haystack_parts.extend(recent_errors[-4:])
    haystack = "\n".join(p for p in haystack_parts if p)

    if _RE_QUOTA_429.search(haystack):
        retry_s = DEFAULT_COOLDOWN_SECONDS
        m = _RE_RETRY_AFTER.search(haystack)
        if m:
            val = int(m.group(1))
            unit = (m.group(2) or "s").lower()
            if unit.startswith("m"):
                val *= 60
            elif unit.startswith("h"):
                val *= 3600
            retry_s = max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, val))
        return "quota_429", retry_s

    if _RE_ENOSPC.search(haystack):
        return "enospc", None

    if _RE_TIMEOUT.search(haystack):
        return "timeout", None

    if _RE_PERMISSION.search(haystack):
        return "permission_wait", None

    if tr == "ERROR" or (error_msg or "").strip():
        return "runtime_error", None

    return "idle_no_report", None


def _cooldown_file(model: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", model.strip())
    return cooldowns_dir() / f"{safe}.json"


def record_model_cooldown(
    model: str,
    seconds: int = DEFAULT_COOLDOWN_SECONDS,
    reason: str = "quota_429",
    task_id: str = "",
) -> dict[str, Any]:
    now = time.time()
    sec = max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, int(seconds)))
    until_ts = now + sec
    # Extend existing cooldown rather than shortening it
    existing = read_json(_cooldown_file(model))
    if existing and float(existing.get("until_ts") or 0) > until_ts:
        until_ts = float(existing["until_ts"])
    payload = {
        "model": model,
        "until_ts": until_ts,
        "until_iso": datetime.fromtimestamp(until_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "recorded_at": now_iso(),
        "reason": reason,
        "task_id": task_id,
    }
    atomic_write_json(_cooldown_file(model), payload)
    return payload


def get_active_cooldown(model: str) -> dict[str, Any] | None:
    path = _cooldown_file(model)
    data = read_json(path)
    if not data:
        return None
    until_ts = float(data.get("until_ts") or 0)
    remaining = int(round(until_ts - time.time()))
    if remaining <= 0:
        path.unlink(missing_ok=True)
        return None
    out = dict(data)
    out["remaining_seconds"] = remaining
    return out


def list_active_cooldowns() -> list[dict[str, Any]]:
    active: list[dict[str, Any]] = []
    cdir = cooldowns_dir()
    for p in sorted(cdir.glob("*.json")):
        data = read_json(p)
        if not data:
            continue
        until_ts = float(data.get("until_ts") or 0)
        rem = int(round(until_ts - time.time()))
        if rem <= 0:
            p.unlink(missing_ok=True)
            continue
        item = dict(data)
        item["remaining_seconds"] = rem
        active.append(item)
    return active


def clear_model_cooldown(model: str | None = None) -> int:
    if model:
        p = _cooldown_file(model)
        if p.exists():
            p.unlink(missing_ok=True)
            return 1
        return 0
    count = 0
    for p in cooldowns_dir().glob("*.json"):
        p.unlink(missing_ok=True)
        count += 1
    return count


def live_conversation_snapshot(
    conversation_id: str,
    rpc_fn: Any = None,
) -> dict[str, Any]:
    """Query coordinator state + all live child workers via ConversationService."""
    rpc = rpc_fn or conversation_rpc
    coord_state = "UNKNOWN"
    coord_updated = ""
    workers: list[dict[str, Any]] = []
    error: str | None = None
    try:
        conv = rpc("GetConversation", {"conversationId": conversation_id})
        st = conv.get("state") or {}
        coord_state = st.get("runState") or "UNKNOWN"
        coord_updated = st.get("updateTime") or ""
        children = rpc(
            "ListConversations",
            {"parentConversationId": conversation_id, "pageSize": 50},
        )
        for child in children.get("conversations") or []:
            cst = child.get("state") or {}
            cann = child.get("annotations") or {}
            workers.append(
                {
                    "id": child.get("id", ""),
                    "title": cann.get("title") or "",
                    "runState": cst.get("runState") or "UNKNOWN",
                    "updateTime": cst.get("updateTime") or "",
                }
            )
    except Exception as exc:  # noqa: BLE001
        error = str(exc)

    running_workers = [w for w in workers if w["runState"] == "RUN_STATE_RUNNING"]
    any_running = (coord_state == "RUN_STATE_RUNNING") or bool(running_workers)
    return {
        "coord_state": coord_state,
        "coord_updated": coord_updated,
        "workers": workers,
        "running_workers_count": len(running_workers),
        "any_running": any_running,
        "error": error,
    }


def _empty_transcript_summary() -> dict[str, Any]:
    return {
        "exists": False,
        "steps": 0,
        "models": [],
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "last_context_tokens": 0,
        "max_context_tokens": 0,
        "compaction_count": 0,
        "last_assistant_text": "",
        "swarm_link": "",
        "recent_errors": [],
        "mtime": 0.0,
        "active_background_tasks": [],
        "active_background_log_mtime": 0.0,
    }


def _summarize_transcript_cached(
    conversation_id: str,
    cache: dict[str, tuple[int, int, dict[str, Any]]] | None,
) -> dict[str, Any]:
    path = transcript_path_for(conversation_id)
    if cache is None:
        return summarize_transcript(conversation_id, explicit_path=path)
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        cache.pop(key, None)
        return _empty_transcript_summary()
    cached = cache.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    summary = summarize_transcript(conversation_id, explicit_path=path)
    cache[key] = (st.st_mtime_ns, st.st_size, summary)
    return summary


def collect_total_tokens_cached(
    conversation_id: str,
    workers: list[dict[str, Any]] | None = None,
    cache: dict[str, tuple[int, int, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Collect coordinator + worker token/compaction stats using an mtime+size cache.

    `cache` maps transcript path strings to `(mtime_ns, size, summary_dict)`.
    Returns all keys from `collect_total_tokens` plus `total_tokens` (active
    input + output excluding `cache_read_tokens`), `cache_read_tokens`, and `compactions`.
    """
    worker_list = workers if isinstance(workers, list) else []
    coord = _summarize_transcript_cached(conversation_id, cache)
    total_in = coord["input_tokens"]
    total_cache = coord["cache_read_tokens"]
    total_out = coord["output_tokens"]
    coord_comp = coord["compaction_count"]
    worker_comp = 0
    max_ctx = coord["max_context_tokens"]
    models = set(coord["models"])
    worker_models: dict[str, list[str]] = {}
    observed_worker_models: set[str] = set()

    for w in worker_list:
        if not isinstance(w, dict):
            continue
        wid = w.get("id", "")
        if not wid:
            continue
        ws = _summarize_transcript_cached(wid, cache)
        total_in += ws["input_tokens"]
        total_cache += ws["cache_read_tokens"]
        total_out += ws["output_tokens"]
        worker_comp += ws["compaction_count"]
        if ws["max_context_tokens"] > max_ctx:
            max_ctx = ws["max_context_tokens"]
        models.update(ws["models"])
        worker_models[wid] = ws["models"]
        observed_worker_models.update(ws["models"])

    total_compactions = coord_comp + worker_comp
    return {
        "coord_input_tokens": coord["input_tokens"],
        "coord_cache_read_tokens": coord["cache_read_tokens"],
        "coord_output_tokens": coord["output_tokens"],
        "total_input_tokens": total_in,
        "total_cache_read_tokens": total_cache,
        "total_output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "cache_read_tokens": total_cache,
        "coord_compactions": coord_comp,
        "worker_compactions": worker_comp,
        "total_compactions": total_compactions,
        "compactions": total_compactions,
        "coord_max_context_tokens": coord["max_context_tokens"],
        "max_context_tokens": max_ctx,
        "models_used": sorted(models),
        "observed_worker_models": sorted(observed_worker_models),
        "worker_models": worker_models,
        "workers_count": len(worker_list),
    }


def collect_total_tokens(conversation_id: str, workers: list[dict[str, Any]]) -> dict[str, Any]:
    coord = summarize_transcript(conversation_id)
    total_in = coord["input_tokens"]
    total_cache = coord["cache_read_tokens"]
    total_out = coord["output_tokens"]
    coord_comp = coord["compaction_count"]
    worker_comp = 0
    max_ctx = coord["max_context_tokens"]
    models = set(coord["models"])
    worker_models: dict[str, list[str]] = {}
    observed_worker_models: set[str] = set()

    for w in workers:
        wid = w.get("id", "")
        if not wid:
            continue
        ws = summarize_transcript(wid)
        total_in += ws["input_tokens"]
        total_cache += ws["cache_read_tokens"]
        total_out += ws["output_tokens"]
        worker_comp += ws["compaction_count"]
        if ws["max_context_tokens"] > max_ctx:
            max_ctx = ws["max_context_tokens"]
        models.update(ws["models"])
        worker_models[wid] = ws["models"]
        observed_worker_models.update(ws["models"])

    return {
        "coord_input_tokens": coord["input_tokens"],
        "coord_cache_read_tokens": coord["cache_read_tokens"],
        "coord_output_tokens": coord["output_tokens"],
        "total_input_tokens": total_in,
        "total_cache_read_tokens": total_cache,
        "total_output_tokens": total_out,
        "coord_compactions": coord_comp,
        "worker_compactions": worker_comp,
        "total_compactions": coord_comp + worker_comp,
        "coord_max_context_tokens": coord["max_context_tokens"],
        "max_context_tokens": max_ctx,
        "models_used": sorted(models),
        "observed_worker_models": sorted(observed_worker_models),
        "worker_models": worker_models,
        "workers_count": len(workers),
    }


def append_memory_entry(pkey: str, entry: str, max_lines: int = 120) -> None:
    mpath = memory_path(pkey)
    if mpath.exists():
        lines = mpath.read_text(encoding="utf-8").splitlines()
    else:
        lines = [
            "# Swarmer Project Memory",
            "",
            "Compact rolling log of architectural decisions, conventions, and completed tasks.",
            "",
        ]
    lines.append(entry)
    if len(lines) > max_lines:
        header = lines[:4]
        tail = lines[-(max_lines - 4) :]
        lines = header + tail
    atomic_write_text(mpath, "\n".join(lines) + "\n")


def read_invariants(pkey: str) -> list[str]:
    ipath = invariants_path(pkey)
    if not ipath.exists():
        return []
    items: list[str] = []
    for line in ipath.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("- "):
            items.append(s[2:].strip())
    return items


def write_invariants(pkey: str, items: list[str]) -> Path:
    ipath = invariants_path(pkey)
    if not items:
        ipath.unlink(missing_ok=True)
        return ipath
    lines = [
        "# Swarmer Pinned Project Invariants",
        "",
        "Permanent, non-evictable architectural rules and constraints. Every spawned session MUST honor these.",
        "",
        *[f"- {item}" for item in items],
    ]
    atomic_write_text(ipath, "\n".join(lines) + "\n")
    return ipath


def pin_invariant(pkey: str, note: str) -> tuple[bool, Path]:
    clean = " ".join(note.strip().splitlines()).strip()
    if not clean:
        raise RuntimeError("Invariant text cannot be empty.")
    items = read_invariants(pkey)
    if any(existing.lower() == clean.lower() for existing in items):
        return False, invariants_path(pkey)
    items.append(clean)
    return True, write_invariants(pkey, items)


def unpin_invariant(pkey: str, selector: str) -> list[str]:
    sel = selector.strip()
    items = read_invariants(pkey)
    if not items or not sel:
        return []
    removed: list[str] = []
    kept: list[str] = []
    if sel.isdigit():
        idx = int(sel)
        for i, item in enumerate(items, start=1):
            if i == idx:
                removed.append(item)
            else:
                kept.append(item)
    else:
        low = sel.lower()
        for item in items:
            if low in item.lower():
                removed.append(item)
            else:
                kept.append(item)
    if removed:
        write_invariants(pkey, kept)
    return removed
