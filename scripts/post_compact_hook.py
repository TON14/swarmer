#!/usr/bin/env python3
"""Antigravity PreInvocation hook for automatic post-compact Mega-Coordinator recovery.

Design invariants:
1. O(1) no-op (`{}`) for every non-Swarmer chat, child session, and non-initial
   invocation (`invocationNum != 0`), with zero `mkdir` side effects on no-op paths.
2. NEVER imports or calls ConversationService RPCs (`conversation_rpc`,
   `live_conversation_snapshot`, or `urllib`).
3. Detects genuine new compaction events via `SYSTEM` `CHECKPOINT` transcript lines
   and persists the updated watermark atomically BEFORE emitting output (fires
   strictly once per compaction).
4. Always fails open (`print("{}")`, exit `0`) and emits strict
   `PreInvocationHookResult` protojson containing only `injectSteps`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from swarmer_common import (  # noqa: E402
    atomic_write_json,
    load_project_config,
    now_iso,
    read_json,
    register_coordinator_session,
    resolve_auto_bootstrap_policy,
    resolve_project_identity,
    scan_transcript_checkpoints,
    state_root,
    transcript_path_for,
)
from swarmer_ops import build_bootstrap_digest  # noqa: E402

_SWARMER_CMD_RE = re.compile(r"(?:^|\s)/swarmer(?:\s|$)", re.IGNORECASE)


def _emit_noop() -> int:
    print("{}")
    return 0


def _parse_invocation_num(raw_inv: Any) -> int | None:
    if raw_inv is None:
        return 0
    if isinstance(raw_inv, bool):
        return None
    if isinstance(raw_inv, float):
        if not raw_inv.is_integer():
            return None
        return int(raw_inv)
    try:
        return int(raw_inv)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _first_workspace_path(event: dict[str, Any]) -> str:
    wps = event.get("workspacePaths")
    if isinstance(wps, list):
        for entry in wps:
            text = str(entry or "").strip()
            if text:
                return text
    return ""


def _resolve_cwd(event: dict[str, Any], preferred: str = "") -> str:
    cand = str(preferred or "").strip()
    if cand:
        return cand
    ev_cwd = str(event.get("cwd") or "").strip()
    if ev_cwd:
        return ev_cwd
    ws_cwd = _first_workspace_path(event)
    if ws_cwd:
        return ws_cwd
    return os.getcwd()


def _run(event: dict[str, Any]) -> int:
    # 1. Only run at the start of a user turn (invocationNum == 0).
    inv_num = _parse_invocation_num(event.get("invocationNum"))
    if inv_num != 0:
        return _emit_noop()

    # 2. Require a valid non-empty conversationId.
    cid = str(event.get("conversationId") or "").strip()
    if not cid:
        return _emit_noop()

    # 3. Never act on Swarmer child sessions.
    sroot = state_root()
    if (sroot / "by_conv" / f"{cid}.json").exists():
        return _emit_noop()

    # 4. Check coordinator registration (O(1) no-op for non-Swarmer chats).
    coord_path = sroot / "coordinators" / f"{cid}.json"
    coord = read_json(coord_path)
    if not isinstance(coord, dict):
        last_input = str(event.get("lastUserInput") or "")
        if not _SWARMER_CMD_RE.search(last_input):
            return _emit_noop()
        cwd = _resolve_cwd(event)
        primary_cwd = _first_workspace_path(event) or None
        ev_pid = str(event.get("projectId") or "").strip() or None
        project_id, pkey = resolve_project_identity(
            None,
            cwd,
            primary_cwd=primary_cwd,
            ambient_project_id=ev_pid,
        )
        tp_raw = str(event.get("transcriptPath") or "").strip()
        tp = Path(tp_raw) if tp_raw else None
        register_coordinator_session(cid, pkey, cwd, project_id=project_id, transcript_path=tp)
        # Never spuriously inject on the initial /swarmer turn.
        return _emit_noop()

    # 5. Respect auto_bootstrap_after_compact policy without mutating coord state.
    coord_cwd = _resolve_cwd(event, preferred=str(coord.get("cwd") or ""))
    try:
        project_cfg, _ = load_project_config(Path(coord_cwd))
    except RuntimeError:
        project_cfg = {}
    if not resolve_auto_bootstrap_policy(project_cfg)["auto_bootstrap_after_compact"]:
        return _emit_noop()

    # 6. Detect whether a new SYSTEM CHECKPOINT compaction has occurred.
    tp_raw = str(event.get("transcriptPath") or "").strip()
    tp = Path(tp_raw) if tp_raw else transcript_path_for(cid)
    cp_count, last_step = scan_transcript_checkpoints(tp)
    prev_count = _safe_int(coord.get("last_checkpoint_count"), 0)
    prev_step = (
        _safe_int(coord.get("last_checkpoint_step"), -1)
        if coord.get("last_checkpoint_step") is not None
        else -1
    )
    has_new_compaction = (cp_count > prev_count) or (last_step >= 0 and last_step > prev_step)
    if not has_new_compaction:
        return _emit_noop()

    # 7. Build zero-RPC offline digest, persist watermark first (idempotent), then emit.
    coord_project_id = str(coord.get("project_id") or "").strip() or None
    coord_pkey = str(coord.get("project_key") or "").strip() or None
    digest = build_bootstrap_digest(
        cwd=coord_cwd,
        project_id=coord_project_id,
        project_key_override=coord_pkey,
        limit=5,
        offline=True,
    )

    now = now_iso()
    coord["last_checkpoint_count"] = cp_count
    coord["last_checkpoint_step"] = last_step
    coord["last_injected_at"] = now
    coord["updated_at"] = now
    atomic_write_json(coord_path, coord)

    reminder = (
        "[Swarmer auto-recovery] New compaction detected — Mega-Coordinator context restored offline.\n"
        "Stay thin: follow pinned invariants, delegate heavy work, and check active/unmerged tasks below.\n\n"
    )
    body = reminder + str(digest.get("markdown") or "").rstrip()
    inv_count = len(digest.get("invariants") or [])
    active_count = len(digest.get("active_tasks") or [])
    recent_count = len(digest.get("recent_tasks") or [])
    user_markdown = (
        f"> ⚡ **Swarmer**: контекст Мега-координатора автоматически восстановлен "
        f"после компакции ({inv_count} инвариантов, {active_count} активных / "
        f"{recent_count} недавних задач)."
    )

    payload = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": body,
                    "metadata": {
                        "user_markdown": user_markdown,
                    },
                }
            }
        ]
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def main() -> int:
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
        if not isinstance(event, dict):
            return _emit_noop()
        return _run(event)
    except Exception:  # noqa: BLE001
        return _emit_noop()


if __name__ == "__main__":
    raise SystemExit(main())
