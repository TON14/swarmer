#!/usr/bin/env python3
"""Chain template discovery, inspection, and safe rendering engine for Swarmer v1.5.

Discovery precedence:
  1. Project: `<cwd>/.swarmer/templates/<name>.json`
  2. User:    `<user_config_path().parent>/templates/<name>.json`
  3. Built-in templates bundled in this module.

Uses strict regex placeholder substitution (`{{param}}`) without `str.format()`,
`eval()`, or shell expansion so literal `{braces}` pass through untouched.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

import swarmer_common

TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VAR_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_-]*)\s*\}\}")
_TRACK_TOKEN_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")
_FOREACH_DEP_PREFIX = "@foreach:"

DEFAULT_VERIFY_CMD = "Run the project test suite"

BUILTIN_TEMPLATES: dict[str, dict[str, Any]] = {
    "research-implement": {
        "name": "research-implement",
        "description": "Research in read-only single mode, then implement in an isolated swarm worktree with cross-verification.",
        "params": {
            "goal": {
                "required": True,
                "default": None,
                "description": "Goal to research and implement.",
            },
            "scope": {
                "required": False,
                "default": "repository",
                "description": "Target directory, module, or scope.",
            },
            "verify_cmd": {
                "required": False,
                "default": DEFAULT_VERIFY_CMD,
                "description": "Verification command or instructions.",
            },
        },
        "defaults": {},
        "steps": [
            {
                "id": "research",
                "title": "Research: {{goal}}",
                "mode": "single",
                "allow_single": True,
                "access": "ro",
                "worktree": False,
                "brief": (
                    "Research the codebase for the goal below in read-only mode.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n\n"
                    "Identify relevant files, existing patterns, constraints, edge cases, and a concise "
                    "implementation and verification plan (covering: {{verify_cmd}}). Do not edit files."
                ),
            },
            {
                "id": "implement",
                "title": "Implement: {{goal}}",
                "depends_on": ["research"],
                "mode": "swarm",
                "access": "rw",
                "worktree": True,
                "cross_verify": True,
                "on_dep_failure": "cancel",
                "brief": (
                    "Implement the goal using the upstream research findings.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Keep changes minimal and scoped, run verification, and report exact results."
                ),
            },
        ],
    },
    "plan-build-verify": {
        "name": "plan-build-verify",
        "description": "Produce a read-only plan, build in a swarm worktree, then independently verify with auto-merge and cross-verification.",
        "params": {
            "goal": {
                "required": True,
                "default": None,
                "description": "Goal to plan, build, and verify.",
            },
            "scope": {
                "required": False,
                "default": "repository",
                "description": "Target directory, module, or scope.",
            },
            "verify_cmd": {
                "required": False,
                "default": DEFAULT_VERIFY_CMD,
                "description": "Verification command or instructions.",
            },
        },
        "defaults": {},
        "steps": [
            {
                "id": "plan",
                "title": "Plan: {{goal}}",
                "mode": "single",
                "allow_single": True,
                "access": "ro",
                "worktree": False,
                "brief": (
                    "Create a concrete, step-by-step engineering plan in read-only mode.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n\n"
                    "Specify exact files to touch, interfaces, risks, and verification steps ({{verify_cmd}}). "
                    "Do not modify files."
                ),
            },
            {
                "id": "build",
                "title": "Build: {{goal}}",
                "depends_on": ["plan"],
                "mode": "swarm",
                "access": "rw",
                "worktree": True,
                "on_dep_failure": "cancel",
                "brief": (
                    "Implement the upstream plan cleanly inside this worktree.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Follow existing repository conventions and report changed files and test results."
                ),
            },
            {
                "id": "verify",
                "title": "Verify: {{goal}}",
                "depends_on": ["build"],
                "mode": "swarm",
                "access": "ro",
                "cross_verify": True,
                "auto_merge_deps": True,
                "on_dep_failure": "cancel",
                "brief": (
                    "Independently verify the merged build results in read-only mode.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Review diffs, run verification checks, and report any defects with file/line evidence."
                ),
            },
        ],
    },
    "fanout-integrate": {
        "name": "fanout-integrate",
        "description": "Fan out parallel worktree tracks from a comma-separated list, then auto-merge and integrate with cross-verification.",
        "params": {
            "goal": {
                "required": True,
                "default": None,
                "description": "Overall goal spanning all tracks.",
            },
            "tracks": {
                "required": False,
                "default": "part_a,part_b",
                "description": "Comma-separated list of parallel track names.",
            },
            "verify_cmd": {
                "required": False,
                "default": DEFAULT_VERIFY_CMD,
                "description": "Verification command or instructions.",
            },
        },
        "defaults": {},
        "steps": [
            {
                "id": "track_{{item_slug}}",
                "foreach_param": "tracks",
                "title": "Track {{item}}: {{goal}}",
                "mode": "swarm",
                "access": "rw",
                "worktree": True,
                "brief": (
                    "Execute parallel track '{{item}}' (slug: {{item_slug}}) for the goal below.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Track: {{item}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Restrict edits to this track's scope to minimize merge conflicts during integration."
                ),
            },
            {
                "id": "integrate",
                "title": "Integrate: {{goal}}",
                "depends_on": ["@foreach:tracks"],
                "mode": "swarm",
                "access": "rw",
                "worktree": True,
                "auto_merge_deps": True,
                "cross_verify": True,
                "on_dep_failure": "cancel",
                "brief": (
                    "Integrate and verify all merged parallel tracks ({{tracks}}).\n\n"
                    "- Goal: {{goal}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Reconcile interfaces across tracks, run full verification, and report final status."
                ),
            },
        ],
    },
    "audit-fix-reaudit": {
        "name": "audit-fix-reaudit",
        "description": "Audit in read-only swarm mode, apply fixes in a worktree, then run a final read-only swarm re-audit with cross-verification.",
        "params": {
            "goal": {
                "required": True,
                "default": None,
                "description": "Audit focus and remediation goal.",
            },
            "scope": {
                "required": False,
                "default": "repository",
                "description": "Target directory, module, or scope.",
            },
            "verify_cmd": {
                "required": False,
                "default": DEFAULT_VERIFY_CMD,
                "description": "Verification command or instructions.",
            },
        },
        "defaults": {},
        "steps": [
            {
                "id": "audit",
                "title": "Audit: {{goal}}",
                "mode": "swarm",
                "access": "ro",
                "worktree": False,
                "brief": (
                    "Audit the target scope in read-only mode.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n\n"
                    "Produce a prioritized list of concrete findings with file/line references and "
                    "recommended fixes. Do not edit files."
                ),
            },
            {
                "id": "fix",
                "title": "Fix: {{goal}}",
                "depends_on": ["audit"],
                "mode": "swarm",
                "access": "rw",
                "worktree": True,
                "on_dep_failure": "cancel",
                "brief": (
                    "Fix the findings identified in the upstream audit inside this worktree.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Keep fixes minimal and verifiable; run checks and summarize each resolved item."
                ),
            },
            {
                "id": "reaudit",
                "title": "Re-audit: {{goal}}",
                "depends_on": ["fix"],
                "mode": "swarm",
                "access": "ro",
                "cross_verify": True,
                "auto_merge_deps": True,
                "on_dep_failure": "cancel",
                "brief": (
                    "Re-audit the merged fixes in read-only mode.\n\n"
                    "- Goal: {{goal}}\n"
                    "- Scope: {{scope}}\n"
                    "- Verification: {{verify_cmd}}\n\n"
                    "Confirm each upstream finding is resolved without regressions."
                ),
            },
        ],
    },
}


def validate_template_name(name: str) -> str:
    """Validate a template name against `^[a-z0-9][a-z0-9_-]{0,63}$`."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError(f"Invalid template name: {name!r}")
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError(
            f"Invalid template name {name!r}: path separators and traversal are not allowed."
        )
    if not TEMPLATE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid template name {name!r}; must match ^[a-z0-9][a-z0-9_-]{{0,63}}$."
        )
    return name


def parse_var_assignments(raw_vars: list[str] | None) -> dict[str, str]:
    """Parse strict `KEY=VALUE` assignments into a dict."""
    if not raw_vars:
        return {}
    out: dict[str, str] = {}
    for entry in raw_vars:
        if not isinstance(entry, str) or "\x00" in entry or "=" not in entry:
            raise ValueError(f"Invalid variable assignment {entry!r}; expected KEY=VALUE.")
        key, value = entry.split("=", 1)
        if not _VAR_KEY_RE.fullmatch(key):
            raise ValueError(
                f"Invalid variable name {key!r} in assignment {entry!r}; "
                "must match ^[a-zA-Z_][a-zA-Z0-9_-]*$."
            )
        out[key] = value
    return out


def _project_templates_dir(cwd: str | Path | None = None) -> Path:
    return Path(cwd or os.getcwd()).resolve() / ".swarmer" / "templates"


def _user_templates_dir() -> Path:
    return swarmer_common.user_config_path().parent / "templates"


def _validate_partial_budgets(raw: Any) -> dict[str, Any]:
    """Validate a partial budgets dict without filling unset keys with defaults."""
    normalized = swarmer_common.normalize_budgets_override(raw)
    out: dict[str, Any] = {}
    for key in ("max_runtime", "max_tokens", "max_compactions"):
        if key in raw and raw[key] is not None:
            out[key] = normalized[key]
    if ("action" in raw and raw["action"] is not None) or (
        "budget_action" in raw and raw["budget_action"] is not None
    ):
        out["action"] = normalized["action"]
    return out


def _validate_template_doc(
    data: Any,
    expected_name: str,
    source: str,
    path: str | None = None,
) -> dict[str, Any]:
    loc = f"{source} template '{expected_name}'" + (f" ({path})" if path else "")
    if not isinstance(data, dict):
        raise ValueError(f"Malformed {loc}: root must be a JSON object.")

    raw_name = data.get("name")
    if raw_name is None:
        tpl_name = expected_name
    else:
        tpl_name = validate_template_name(raw_name)
        if tpl_name != expected_name:
            raise ValueError(
                f"Malformed {loc}: declared name {tpl_name!r} does not match filename '{expected_name}'."
            )

    raw_desc = data.get("description", "")
    if not isinstance(raw_desc, str):
        raise ValueError(f"Malformed {loc}: 'description' must be a string.")

    raw_params = data.get("params")
    params: dict[str, dict[str, Any]] = {}
    if raw_params is not None:
        if not isinstance(raw_params, dict):
            raise ValueError(f"Malformed {loc}: 'params' must be a JSON object.")
        for pkey, pspec in raw_params.items():
            if not isinstance(pkey, str) or not _VAR_KEY_RE.fullmatch(pkey):
                raise ValueError(f"Malformed {loc}: invalid parameter name {pkey!r}.")
            if not isinstance(pspec, dict):
                raise ValueError(f"Malformed {loc}: param '{pkey}' spec must be a JSON object.")
            required = pspec.get("required", False)
            if not isinstance(required, bool):
                raise ValueError(
                    f"Malformed {loc}: param '{pkey}' field 'required' must be a boolean."
                )
            default_val = pspec.get("default")
            if default_val is not None and not isinstance(default_val, (str, int, float, bool)):
                raise ValueError(
                    f"Malformed {loc}: param '{pkey}' field 'default' must be a scalar or null."
                )
            pdesc = pspec.get("description", "")
            if not isinstance(pdesc, str):
                raise ValueError(
                    f"Malformed {loc}: param '{pkey}' field 'description' must be a string."
                )
            params[pkey] = {
                "required": required,
                "default": str(default_val) if default_val is not None else None,
                "description": pdesc,
            }

    raw_defaults = data.get("defaults")
    if raw_defaults is None:
        defaults: dict[str, Any] = {}
    elif isinstance(raw_defaults, dict):
        defaults = copy.deepcopy(raw_defaults)
        if "budgets" in defaults and defaults["budgets"] is not None:
            try:
                defaults["budgets"] = _validate_partial_budgets(defaults["budgets"])
            except ValueError as exc:
                raise ValueError(
                    f"Malformed {loc}: invalid 'defaults.budgets': {exc}"
                ) from exc
    else:
        raise ValueError(f"Malformed {loc}: 'defaults' must be a JSON object.")

    budgets: dict[str, Any] | None = None
    if "budgets" in data and data["budgets"] is not None:
        try:
            budgets = _validate_partial_budgets(data["budgets"])
        except ValueError as exc:
            raise ValueError(f"Malformed {loc}: invalid 'budgets': {exc}") from exc

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError(f"Malformed {loc}: 'steps' must be a non-empty array.")

    steps: list[dict[str, Any]] = []
    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise ValueError(f"Malformed {loc}: step at index {idx} must be a JSON object.")
        if "foreach_param" in step and step["foreach_param"] is not None:
            fp = step["foreach_param"]
            if not isinstance(fp, str) or not _VAR_KEY_RE.fullmatch(fp):
                raise ValueError(
                    f"Malformed {loc}: step {idx} has invalid 'foreach_param' {fp!r}."
                )
        if "budgets" in step and step["budgets"] is not None:
            try:
                swarmer_common.normalize_budgets_override(step["budgets"])
            except ValueError as exc:
                raise ValueError(
                    f"Malformed {loc}: step {idx} has invalid 'budgets': {exc}"
                ) from exc
        steps.append(copy.deepcopy(step))

    out: dict[str, Any] = {
        "name": tpl_name,
        "source": source,
        "path": path,
        "description": raw_desc,
        "params": params,
        "defaults": defaults,
        "steps": steps,
    }
    if budgets is not None:
        out["budgets"] = budgets
    return out


def _read_template_file(path: Path, name: str, source: str) -> dict[str, Any]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Malformed {source} template '{name}' ({path}): unreadable: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed {source} template '{name}' ({path}): invalid JSON: {exc}") from exc
    return _validate_template_doc(data, expected_name=name, source=source, path=str(path))


def _resolve_template_file(tdir: Path, name: str) -> Path | None:
    if not tdir.is_dir():
        return None
    candidate = tdir / f"{name}.json"
    if not candidate.is_file():
        return None
    resolved_dir = tdir.resolve()
    resolved_file = candidate.resolve()
    if resolved_file.parent != resolved_dir:
        raise ValueError(f"Invalid template path for '{name}': escapes templates directory.")
    return candidate


def list_templates(cwd: str | Path | None = None) -> dict[str, Any]:
    """Discover templates across project, user, and built-in sources.

    Precedence: project > user > builtin.
    Malformed files in project/user template directories are skipped and recorded in `warnings`.
    """
    discovered: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    sources = (
        ("project", _project_templates_dir(cwd)),
        ("user", _user_templates_dir()),
    )
    for source, tdir in sources:
        if not tdir.is_dir():
            continue
        try:
            entries = sorted(tdir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            warnings.append(f"Could not read {source} templates directory ({tdir}): {exc}")
            continue
        resolved_dir = tdir.resolve()
        for entry in entries:
            if entry.suffix != ".json" or not entry.is_file():
                continue
            try:
                resolved_entry = entry.resolve()
            except OSError as exc:
                warnings.append(f"Skipped unreadable {source} template file ({entry.name}): {exc}")
                continue
            if resolved_entry.parent != resolved_dir:
                warnings.append(
                    f"Skipped {source} template file ({entry.name}): symlink escapes templates directory."
                )
                continue
            try:
                tname = validate_template_name(entry.stem)
            except ValueError as exc:
                warnings.append(f"Skipped invalid {source} template file ({entry.name}): {exc}")
                continue
            if tname in discovered:
                continue
            try:
                tpl = _read_template_file(entry, tname, source)
            except ValueError as exc:
                warnings.append(str(exc))
                continue
            discovered[tname] = tpl

    for tname, raw_tpl in BUILTIN_TEMPLATES.items():
        if tname in discovered:
            continue
        discovered[tname] = _validate_template_doc(raw_tpl, expected_name=tname, source="builtin")

    items = [
        {
            "name": tpl["name"],
            "source": tpl["source"],
            "description": tpl["description"],
            "params": tpl["params"],
            "path": tpl["path"],
            "step_count": len(tpl["steps"]),
        }
        for tpl in (discovered[k] for k in sorted(discovered))
    ]
    return {"templates": items, "warnings": warnings}


def load_template(name: str, cwd: str | Path | None = None) -> dict[str, Any]:
    """Load and validate a template by name with precedence project > user > builtin.

    Raises ValueError on invalid names, malformed files, or unknown templates.
    """
    tname = validate_template_name(name)
    for source, tdir in (
        ("project", _project_templates_dir(cwd)),
        ("user", _user_templates_dir()),
    ):
        found = _resolve_template_file(tdir, tname)
        if found is not None:
            return _read_template_file(found, tname, source)
    if tname in BUILTIN_TEMPLATES:
        return _validate_template_doc(
            BUILTIN_TEMPLATES[tname], expected_name=tname, source="builtin"
        )
    raise ValueError(f"Unknown template '{tname}'.")


def show_template(name: str, cwd: str | Path | None = None) -> dict[str, Any]:
    """Return the full validated template definition for inspection."""
    return load_template(name, cwd=cwd)


def _parse_and_validate_items(raw_csv: str, param_name: str) -> list[tuple[str, str]]:
    if not isinstance(raw_csv, str) or "\x00" in raw_csv:
        raise ValueError(f"Invalid value for foreach parameter '{param_name}'.")
    if not raw_csv.strip():
        raise ValueError(
            f"Template parameter '{param_name}' must be a non-empty comma-separated list."
        )
    raw_tokens = raw_csv.split(",")
    items: list[tuple[str, str]] = []
    seen_slugs: set[str] = set()
    for raw_tok in raw_tokens:
        tok = raw_tok.strip()
        if not tok:
            raise ValueError(
                f"Template parameter '{param_name}' contains an empty item in {raw_csv!r}."
            )
        if ".." in tok or "/" in tok or "\\" in tok:
            raise ValueError(
                f"Invalid item {tok!r} in parameter '{param_name}': path traversal is not allowed."
            )
        if not _TRACK_TOKEN_RE.fullmatch(tok):
            raise ValueError(
                f"Invalid item {tok!r} in parameter '{param_name}'; "
                "must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$."
            )
        slug = re.sub(r"[^a-z0-9]+", "_", tok.lower()).strip("_")
        if not slug:
            raise ValueError(
                f"Invalid item {tok!r} in parameter '{param_name}': produces empty slug."
            )
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        items.append((tok, slug))
    if not items:
        raise ValueError(
            f"Template parameter '{param_name}' produced no valid items from {raw_csv!r}."
        )
    return items


def _render_value(obj: Any, mapping: dict[str, str]) -> Any:
    if isinstance(obj, str):
        return _PLACEHOLDER_RE.sub(
            lambda m: mapping[m.group(1)] if m.group(1) in mapping else m.group(0),
            obj,
        )
    if isinstance(obj, list):
        return [_render_value(v, mapping) for v in obj]
    if isinstance(obj, dict):
        return {k: _render_value(v, mapping) for k, v in obj.items()}
    return obj


def _normalize_dep_tokens(raw_deps: Any) -> list[str]:
    if raw_deps is None:
        return []
    if isinstance(raw_deps, str):
        return [p.strip() for p in raw_deps.split(",") if p.strip()]
    if isinstance(raw_deps, list):
        out: list[str] = []
        for entry in raw_deps:
            if entry is None:
                continue
            for part in str(entry).split(","):
                tok = part.strip()
                if tok:
                    out.append(tok)
        return out
    return [str(raw_deps)]


def render_template(
    name: str,
    variables: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Render a template into a validated chain spec dict.

    Validates all parameters, expands `foreach_param` steps and `@foreach:<param>`
    dependencies, performs single-pass `{{param}}` substitution without `str.format()`,
    and validates the resulting DAG via `swarmer_chain.validate_chain_spec`.
    """
    tpl = load_template(name, cwd=cwd)
    if variables is not None and not isinstance(variables, dict):
        raise ValueError("Template variables must be a mapping of KEY -> VALUE.")

    resolved: dict[str, str] = {}
    for pkey, pspec in tpl["params"].items():
        if pspec.get("default") is not None:
            resolved[pkey] = str(pspec["default"])

    if variables:
        for k, v in variables.items():
            if not isinstance(k, str) or not _VAR_KEY_RE.fullmatch(k):
                raise ValueError(f"Invalid template variable name: {k!r}")
            if v is None:
                continue
            if not isinstance(v, (str, int, float)) or isinstance(v, bool):
                raise ValueError(
                    f"Invalid value for template variable '{k}': expected string, got {type(v).__name__}."
                )
            resolved[k] = str(v)

    for pkey, pspec in tpl["params"].items():
        if pspec.get("required"):
            val = resolved.get(pkey)
            if val is None or not str(val).strip():
                raise ValueError(
                    f"Missing required template variable '{pkey}' for template '{tpl['name']}'."
                )

    foreach_items: dict[str, list[tuple[str, str]]] = {}
    for step in tpl["steps"]:
        fp = step.get("foreach_param")
        if fp:
            if fp not in resolved:
                raise ValueError(
                    f"Missing required foreach parameter '{fp}' for template '{tpl['name']}'."
                )
            if fp not in foreach_items:
                foreach_items[fp] = _parse_and_validate_items(resolved[fp], fp)

    expanded_steps: list[dict[str, Any]] = []
    foreach_step_ids: dict[str, list[str]] = {fp: [] for fp in foreach_items}

    for step in tpl["steps"]:
        fp = step.get("foreach_param")
        if fp:
            step_tpl = {k: v for k, v in step.items() if k != "foreach_param"}
            for item, slug in foreach_items[fp]:
                step_vars = dict(resolved)
                step_vars["item"] = item
                step_vars["item_slug"] = slug
                rendered_step = _render_value(step_tpl, step_vars)
                sid = str(rendered_step.get("id") or "").strip()
                if sid and sid not in foreach_step_ids[fp]:
                    foreach_step_ids[fp].append(sid)
                expanded_steps.append(rendered_step)
        else:
            rendered_step = _render_value(step, resolved)
            expanded_steps.append(rendered_step)

    for step in expanded_steps:
        if "depends_on" not in step or step["depends_on"] is None:
            continue
        raw_tokens = _normalize_dep_tokens(step["depends_on"])
        expanded_deps: list[str] = []
        seen_deps: set[str] = set()
        for tok in raw_tokens:
            if tok.startswith(_FOREACH_DEP_PREFIX):
                target_param = tok[len(_FOREACH_DEP_PREFIX) :].strip()
                if not target_param or target_param not in foreach_step_ids:
                    raise ValueError(
                        f"Template step '{step.get('id')}' references unknown foreach dependency '{tok}'."
                    )
                for dep_id in foreach_step_ids[target_param]:
                    if dep_id not in seen_deps:
                        seen_deps.add(dep_id)
                        expanded_deps.append(dep_id)
            else:
                if tok not in seen_deps:
                    seen_deps.add(tok)
                    expanded_deps.append(tok)
        step["depends_on"] = expanded_deps

    rendered: dict[str, Any] = {
        "name": tpl["name"],
        "steps": expanded_steps,
    }
    if tpl.get("defaults"):
        rendered["defaults"] = _render_value(tpl["defaults"], resolved)
    if tpl.get("budgets") is not None:
        rendered["budgets"] = _validate_partial_budgets(tpl["budgets"])

    eff_base_dir: Path | None
    if base_dir is not None:
        eff_base_dir = Path(base_dir).resolve()
    elif cwd is not None:
        eff_base_dir = Path(cwd).resolve()
    else:
        eff_base_dir = None

    from swarmer_chain import validate_chain_spec

    val_res = validate_chain_spec(rendered, base_dir=eff_base_dir)
    if not val_res.get("ok"):
        raise ValueError(
            f"Rendered template '{tpl['name']}' failed chain validation: "
            f"{val_res.get('message') or val_res.get('error') or 'invalid chain spec'}"
        )

    return rendered
