#!/usr/bin/env python3
"""Antigravity Stop lifecycle hook for Swarmer child sessions (v1.1).

Design invariants:
1. O(1) no-op (`{}`) for EVERY non-swarmer conversation.
2. NEVER interrupts a Swarm coordinator legitimately sleeping while workers run:
   - Respects `fullyIdle` from hook input.
   - Ignores Swarm board-wait termination reasons (`TERMINAL_CUSTOM_HOOK`, etc.).
   - Checks ConversationService child worker states if LS env is available.
   - Detects recent swarm worker additions / board-wait text in transcript.
3. Nudges ONCE (`decision: continue`) if a swarmer child truly finished work
   (`NO_TOOL_CALL`, `fullyIdle`, no active workers) without calling
   `swarmer.py complete`.
4. Classifies failures (`quota_429`, `enospc`, `timeout`, `permission_wait`,
   `cancelled`, `budget_limit`, `runtime_error`, `idle_no_report`), records
   shared model cooldowns on `quota_429`, and writes `STOPPED.json` so parent
   `swarmer.py wait` wakes up immediately with actionable context.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from swarmer_common import (  # noqa: E402
    HARD_TERMINATION_REASONS,
    SCHEMA_VERSION,
    SWARM_WAIT_TERMINATION_REASONS,
    atomic_write_json,
    classify_failure,
    now_iso,
    read_json,
    record_model_cooldown,
    state_root,
    summarize_transcript,
)


def any_child_worker_running(conversation_id: str) -> bool | None:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        return None
    try:
        req = urllib.request.Request(
            f"http://{addr}/product.v1.ConversationService/ListConversations",
            data=json.dumps({"parentConversationId": conversation_id, "pageSize": 50}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for child in payload.get("conversations") or []:
            if (child.get("state") or {}).get("runState") == "RUN_STATE_RUNNING":
                return True
        return False
    except Exception:  # noqa: BLE001
        return None


def inspect_recent_transcript(transcript_path: str) -> tuple[str, bool, list[str]]:
    """Return `(last_assistant_text, looks_like_waiting_on_swarm, recent_errors)`."""
    if not transcript_path:
        return "", False, []
    p = Path(transcript_path)
    if not p.exists():
        return "", False, []

    stats = summarize_transcript("", explicit_path=p)
    last_text = stats.get("last_assistant_text") or ""
    recent_errors = list(stats.get("recent_errors") or [])

    last_content = ""
    last_swarm_add_idx = -1
    last_swarm_kill_idx = -1
    last_board_read_idx = -1
    idx = 0
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                idx += 1
                content = str(ev.get("content") or "")
                if content.strip():
                    last_content = content.strip()
                if '"status":"added"' in content or '"status": "added"' in content:
                    last_swarm_add_idx = idx
                if '"status":"killed"' in content or '"status": "killed"' in content:
                    last_swarm_kill_idx = idx
                if '"messages":[' in content or '"messages": [' in content:
                    last_board_read_idx = idx
    except OSError:
        return last_text, False, recent_errors

    if "Waiting for a message that calls on you by name" in last_content:
        return last_text, True, recent_errors

    waiting_on_swarm = (
        last_swarm_add_idx > 0
        and last_swarm_add_idx > last_swarm_kill_idx
        and (idx - last_swarm_add_idx) <= 6
        and last_board_read_idx < last_swarm_add_idx
    )
    return last_text, waiting_on_swarm, recent_errors


def _write_stopped(
    task_dir: Path,
    task_id: str,
    reason: str,
    term_reason: str,
    error_msg: str,
    last_text: str,
    recent_errors: list[str],
) -> None:
    err_class, retry_s = classify_failure(term_reason, error_msg, last_text, recent_errors)
    if err_class == "quota_429" and retry_s:
        meta = read_json(task_dir / "meta.json") or {}
        model = str(meta.get("model") or "").strip()
        if model:
            record_model_cooldown(model, retry_s, reason="quota_429", task_id=task_id)
    atomic_write_json(
        task_dir / "STOPPED.json",
        {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "reason": reason,
            "error_class": err_class,
            "retry_after_seconds": retry_s,
            "error": error_msg,
            "last_assistant_text": last_text[:1500],
            "stopped_at": now_iso(),
        },
    )


def main() -> int:
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except Exception:  # noqa: BLE001
        print("{}")
        return 0

    cid = str(event.get("conversationId") or "").strip()
    if not cid:
        print("{}")
        return 0

    # Fast O(1) check: ignore all non-swarmer conversations
    lookup_path = state_root() / "by_conv" / f"{cid}.json"
    lookup = read_json(lookup_path)
    if not lookup:
        print("{}")
        return 0

    task_dir = Path(lookup["task_dir"])
    task_id = lookup["task_id"]

    # Already completed cleanly
    if (task_dir / "DONE.json").exists():
        print("{}")
        return 0

    term_reason = str(event.get("terminationReason") or "")
    fully_idle = bool(event.get("fullyIdle", True))
    continuation_active = bool(event.get("continuationActive", False))
    transcript_path = str(event.get("transcriptPath") or "")
    error_msg = str(event.get("error") or "")

    last_text, looks_waiting_on_swarm, recent_errors = inspect_recent_transcript(transcript_path)

    # Hard termination (error, cancel, limits) -> classify & record STOPPED.json immediately
    if term_reason in HARD_TERMINATION_REASONS:
        _write_stopped(
            task_dir=task_dir,
            task_id=task_id,
            reason=term_reason,
            term_reason=term_reason,
            error_msg=error_msg,
            last_text=last_text,
            recent_errors=recent_errors,
        )
        print("{}")
        return 0

    # Swarm board-wait terminates the turn with TERMINAL_CUSTOM_HOOK / TERMINAL_STEP_TYPE
    # while sleeping for free waiting on board mentions. Never treat this as a stop/error.
    if term_reason in SWARM_WAIT_TERMINATION_REASONS or looks_waiting_on_swarm:
        print("{}")
        return 0

    # Do NOT wake a coordinator that is waiting on active background tasks or swarm workers
    if not fully_idle:
        print("{}")
        return 0

    workers_running = any_child_worker_running(cid)
    if workers_running is True:
        print("{}")
        return 0

    guard_state_path = task_dir / ".stop_guard.json"
    guard_state = read_json(guard_state_path) or {"nudges": 0}
    nudges = int(guard_state.get("nudges", 0))

    if not continuation_active and nudges < 1:
        guard_state["nudges"] = nudges + 1
        atomic_write_json(guard_state_path, guard_state)
        script_path = Path(__file__).resolve().parent / "swarmer.py"
        print(
            json.dumps(
                {
                    "decision": "continue",
                    "reason": (
                        f"Swarmer completion guard: task `{task_id}` has not recorded its "
                        "completion report yet. If swarm workers are still active, wait for them "
                        "without stopping; otherwise finish verification and run: "
                        f'`python3 "{script_path}" complete {task_id} --status ok '
                        '--summary "..." --verification "..." --files "..."` '
                        "(or `--status blocked` if user input is needed)."
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 0

    # Already nudged once and still exiting -> classify & write STOPPED.json so parent wakes
    _write_stopped(
        task_dir=task_dir,
        task_id=task_id,
        reason="stopped_without_complete",
        term_reason=term_reason,
        error_msg=error_msg,
        last_text=last_text,
        recent_errors=recent_errors,
    )
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
