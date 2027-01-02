#!/usr/bin/env python3
"""Comprehensive unit tests for Swarmer v1.1 (CLI, hooks, git lifecycle,
attestation, 429 cooldowns, resume, invariants/pulse, and remote targets)."""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import post_compact_hook  # noqa: E402
import stop_guard  # noqa: E402
import swarmer  # noqa: E402
import swarmer_chain  # noqa: E402
import swarmer_common  # noqa: E402
import swarmer_git  # noqa: E402
import swarmer_mcp  # noqa: E402
import swarmer_ops  # noqa: E402
import swarmer_remote  # noqa: E402
import swarmer_templates  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@swarmer.local")
    _git(path, "config", "user.name", "Swarmer Test")
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial commit")
    return _git(path, "rev-parse", "HEAD")


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = swarmer.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _write_transcript(app_data: Path, cid: str, events: list[dict]) -> Path:
    p = app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return p


class TestSwarmerV11(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-test-1",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-1",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_model_resolution(self) -> None:
        self.assertEqual(swarmer.resolve_model(None), "gemini-helium-xhigh")
        self.assertEqual(swarmer.resolve_model("helium-xhigh"), "gemini-helium-xhigh")
        self.assertEqual(swarmer.resolve_model("neon-xhigh"), "gemini-4-neon-xhigh")
        self.assertEqual(swarmer.resolve_model("gemini-4-carbon-high"), "gemini-4-carbon-high")

    def test_spawn_guards_and_cross_verify_attestation(self) -> None:
        fake_create = {"conversation": {"id": "child-conv-1"}}
        with mock.patch.object(swarmer, "conversation_rpc", return_value=fake_create) as rpc_mock:
            rc, out, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Build parser",
                    "--mode",
                    "swarm",
                    "--cross-verify",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Implement parser and tests.",
                ]
            )
            self.assertEqual(rc, 0)
            spawned = json.loads(out)
            task_id = spawned["task_id"]
            self.assertTrue(Path(spawned["pulse_path"]).exists())
            req_body = rpc_mock.call_args[0][1]
            self.assertEqual(req_body["model"], "gemini-helium-xhigh")
            self.assertIn("/swarm [SWARMER_TASK_ID=", req_body["prompt"][0]["text"])
            self.assertIn("gemini-4-neon-xhigh", req_body["prompt"][0]["text"])
            self.assertIn("pulse.md", req_body["prompt"][0]["text"])

        # Recursion guard: child-conv-1 cannot spawn nested Swarmer session (rc=2)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "child-conv-1"}):
            rc_rec, _, err_rec = _run_cli(
                ["spawn", "--title", "Nested", "--cwd", str(self.workspace), "--brief", "nope"]
            )
            self.assertEqual(rc_rec, 2)
            self.assertIn("recursion_blocked", err_rec)

        # Write lock: second rw task blocked while child-conv-1 running (rc=3), ro allowed
        def fake_rpc_running(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            return {"conversation": {"id": "child-conv-2"}}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_running):
            rc_lock, _, _ = _run_cli(
                ["spawn", "--title", "Second RW", "--cwd", str(self.workspace), "--brief", "conflict"]
            )
            self.assertEqual(rc_lock, 3)

            rc_ro, _, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Parallel RO",
                    "--access",
                    "ro",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "audit only",
                ]
            )
            self.assertEqual(rc_ro, 0)

        # Cross-verify fail-closed: no worker transcript on gemini-4-neon-xhigh -> rc=7!
        def fake_rpc_workers(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            if method == "ListConversations":
                return {
                    "conversations": [
                        {"id": "w-builder", "state": {"runState": "RUN_STATE_IDLE"}},
                        {"id": "w-verifier", "state": {"runState": "RUN_STATE_IDLE"}},
                    ]
                }
            return {}

        _write_transcript(
            self.app_data,
            "child-conv-1",
            [
                {"type": "PLANNER_RESPONSE", "model": "gemini-helium-xhigh", "input_tokens": 1000, "cache_read_tokens": 5000, "output_tokens": 200},
                {"type": "CHECKPOINT", "content": "compacted"},
            ],
        )
        _write_transcript(
            self.app_data,
            "w-builder",
            [{"type": "PLANNER_RESPONSE", "model": "gemini-helium-xhigh", "input_tokens": 2000, "cache_read_tokens": 8000, "output_tokens": 300}],
        )

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_workers):
            rc_fail, _, err_fail = _run_cli(
                ["complete", task_id, "--status", "ok", "--summary", "Done without neon verifier"]
            )
            self.assertEqual(rc_fail, 7)
            self.assertIn("cross_verify_not_observed", err_fail)

            # Now record actual @verifier transcript on gemini-4-neon-xhigh -> passes!
            _write_transcript(
                self.app_data,
                "w-verifier",
                [{"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 1500, "cache_read_tokens": 12000, "output_tokens": 400}],
            )
            rc_ok, out_ok, _ = _run_cli(
                [
                    "complete",
                    task_id,
                    "--status",
                    "ok",
                    "--summary",
                    "Parser implemented cleanly.",
                    "--verification",
                    "pytest: 14 passed",
                    "--files",
                    "parser.py,tests/test_parser.py",
                    "--decisions",
                    "Use recursive descent parser",
                ]
            )
            self.assertEqual(rc_ok, 0)
            comp = json.loads(out_ok)
            self.assertEqual(comp["schema_version"], 1)
            self.assertTrue(comp["attestation"]["cross_verify_verified"])

        tdir = self.state_dir / "tasks" / task_id
        done = swarmer.read_json(tdir / "DONE.json")
        self.assertEqual(done["schema_version"], 1)
        self.assertEqual(done["tokens"]["total_compactions"], 1)
        self.assertEqual(done["tokens"]["max_context_tokens"], 13500)
        self.assertIn("compactions=1", (tdir / "report.md").read_text(encoding="utf-8"))
        self.assertIn("cross_verify=PASS", (tdir / "report.md").read_text(encoding="utf-8"))

        rc_wait, wait_out, _ = _run_cli(["wait", task_id, "--poll", "1"])
        self.assertEqual(rc_wait, 0)
        self.assertIn("Parser implemented cleanly.", wait_out)

    def test_nested_repo_worktree_attestation_gate_and_cleanup(self) -> None:
        # Simulate nested multi-repo layout: outer workspace + inner `server` git repo
        inner_repo = self.workspace / "server"
        base_sha = _init_git_repo(inner_repo)
        gate_flag = self.workspace / "gate_ok"

        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "git_repo": "server",
                    "complete_gate_cmd": f"test -f {gate_flag}",
                }
            ),
            encoding="utf-8",
        )

        # 1. Spawn --worktree -> branches inner `server` repo!
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-wt-1"}}
        ):
            rc, out, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Inner repo feature",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--worktree",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Add feature.txt in inner repo.",
                ]
            )
            self.assertEqual(rc, 0)
            info = json.loads(out)
            task_id = info["task_id"]
            wt_path = Path(info["worktree_path"])
            wt_branch = info["worktree_branch"]
            self.assertEqual(info["base_sha"], base_sha)
            self.assertEqual(Path(info["git_repo_root"]), inner_repo.resolve())
            self.assertTrue(wt_path.is_dir())

        # Create dirty uncommitted file in worktree
        (wt_path / "feature.txt").write_text("hello v1.1\n", encoding="utf-8")

        def idle_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            return {"conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=idle_rpc):
            # Dirty worktree fails closed (rc=7)
            rc_dirty, _, err_dirty = _run_cli(
                ["complete", task_id, "--status", "ok", "--summary", "Forgot to commit"]
            )
            self.assertEqual(rc_dirty, 7)
            self.assertIn("dirty_working_tree", err_dirty)

            # Commit cleanly -> now gate fails (rc=7) because gate_flag doesn't exist yet
            _git(wt_path, "add", "feature.txt")
            _git(wt_path, "commit", "-m", "add feature.txt")
            rc_gate, _, err_gate = _run_cli(
                ["complete", task_id, "--status", "ok", "--summary", "Committed feature"]
            )
            self.assertEqual(rc_gate, 7)
            self.assertIn("complete_gate_failed", err_gate)

            # Satisfy gate -> complete succeeds with verified SHA & actual_files_changed!
            gate_flag.write_text("ok", encoding="utf-8")
            rc_ok, out_ok, _ = _run_cli(
                ["complete", task_id, "--status", "ok", "--summary", "Committed feature"]
            )
            self.assertEqual(rc_ok, 0)
            att = json.loads(out_ok)["attestation"]
            self.assertEqual(att["base_sha"], base_sha)
            self.assertNotEqual(att["head_sha"], base_sha)
            self.assertEqual(att["commits_added"], 1)
            self.assertEqual(att["actual_files_changed"], ["feature.txt"])
            self.assertTrue(att["gate_passed"])

        # Cleanup WITHOUT merge must skip_unmerged (fail-closed!)
        rc_cl1, out_cl1, _ = _run_cli(["cleanup", task_id, "--cwd", str(self.workspace)])
        self.assertEqual(rc_cl1, 0)
        cl1 = json.loads(out_cl1)
        self.assertEqual(cl1["removed_count"], 0)
        self.assertEqual(cl1["results"][0]["action"], "skipped_unmerged")
        self.assertTrue(wt_path.exists())

        # Merge branch into inner repo main -> cleanup --done now removes safely!
        _git(inner_repo, "merge", "--ff-only", wt_branch)
        rc_cl2, out_cl2, _ = _run_cli(["cleanup", "--done", "--cwd", str(self.workspace)])
        self.assertEqual(rc_cl2, 0)
        cl2 = json.loads(out_cl2)
        self.assertEqual(cl2["removed_count"], 1)
        self.assertFalse(wt_path.exists())

        # Read-only mutation guard: spawn --access ro, dirty a file, complete fails closed (rc=7)
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-ro-1"}}
        ):
            rc_ro, out_ro, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Audit inner repo",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--access",
                    "ro",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Read only audit",
                ]
            )
            self.assertEqual(rc_ro, 0)
            ro_tid = json.loads(out_ro)["task_id"]

        (inner_repo / "accidental_edit.txt").write_text("oops\n", encoding="utf-8")
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=idle_rpc):
            rc_mut, _, err_mut = _run_cli(
                ["complete", ro_tid, "--status", "ok", "--summary", "Just reading"]
            )
            self.assertEqual(rc_mut, 7)
            self.assertIn("ro_mutation_violation", err_mut)

    def test_custom_worktree_hooks_and_preflight(self) -> None:
        _init_git_repo(self.workspace)
        custom_wt_base = self.root / "custom_wts"
        custom_wt_base.mkdir()
        create_sh = self.workspace / "wt_create.sh"
        create_sh.write_text(
            f"#!/bin/sh\nset -e\nDEST=\"{custom_wt_base}/$SWARMER_TASK_ID\"\n"
            "git -C \"$SWARMER_REPO_ROOT\" worktree add -b \"$SWARMER_BRANCH\" \"$DEST\" >/dev/null\n"
            "echo \"WORKTREE_PATH=$DEST\"\n",
            encoding="utf-8",
        )
        create_sh.chmod(0o755)

        cleanup_marker = self.root / "cleanup_called"
        clean_sh = self.workspace / "wt_clean.sh"
        clean_sh.write_text(
            f"#!/bin/sh\nset -e\necho \"$SWARMER_WORKTREE_PATH\" > \"{cleanup_marker}\"\n"
            "git -C \"$SWARMER_REPO_ROOT\" worktree remove --force \"$SWARMER_WORKTREE_PATH\"\n"
            "git -C \"$SWARMER_REPO_ROOT\" branch -D \"$SWARMER_BRANCH\"\n",
            encoding="utf-8",
        )
        clean_sh.chmod(0o755)

        # Impossible disk threshold -> preflight must block rw spawn (rc=6)
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "worktree_create_cmd": str(create_sh),
                    "worktree_cleanup_cmd": str(clean_sh),
                    "preflight": {"min_free_disk_gb": 999999.0},
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-pf-1"}}
        ):
            rc_pf, _, err_pf = _run_cli(
                ["spawn", "--title", "Tight disk", "--cwd", str(self.workspace), "--brief", "work"]
            )
            self.assertEqual(rc_pf, 6)
            self.assertIn("preflight_failed", err_pf)

            # With --force, custom worktree hook runs and creates custom path!
            rc_f, out_f, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Custom WT",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--worktree",
                    "--force",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "work",
                ]
            )
            self.assertEqual(rc_f, 0)
            info = json.loads(out_f)
            tid = info["task_id"]
            self.assertTrue(Path(info["worktree_path"]).resolve().is_relative_to(custom_wt_base.resolve()))

        # Mark done and invoke custom cleanup hook
        swarmer.atomic_write_json(self.state_dir / "tasks" / tid / "DONE.json", {"status": "ok"})
        rc_cl, out_cl, _ = _run_cli(["cleanup", tid, "--cwd", str(self.workspace)])
        self.assertEqual(rc_cl, 0)
        self.assertEqual(json.loads(out_cl)["removed_count"], 1)
        self.assertTrue(cleanup_marker.exists())

        # High CPU load must still trigger preflight_failed (rc=6)
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"preflight": {"max_load_per_cpu": 4.0}}),
            encoding="utf-8",
        )
        with mock.patch("os.getloadavg", return_value=(142.46, 112.49, 90.0)), mock.patch(
            "os.cpu_count", return_value=3
        ), mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-pf-load"}}
        ):
            rc_ld, _, err_ld = _run_cli(
                ["spawn", "--title", "High load", "--cwd", str(self.workspace), "--brief", "work"]
            )
            self.assertEqual(rc_ld, 6)
            self.assertIn("preflight_failed", err_ld)

    def test_error_taxonomy_429_cooldown_fallback_and_resume(self) -> None:
        self.assertEqual(
            swarmer_common.classify_failure("ERROR", "HTTP 429 RESOURCE_EXHAUSTED retry-after: 120s")[0],
            "quota_429",
        )
        self.assertEqual(
            swarmer_common.classify_failure("ERROR", "HTTP 429 retry-after: 120s")[1],
            120,
        )
        self.assertEqual(
            swarmer_common.classify_failure("ERROR", "OSError: [Errno 28] No space left on device")[0],
            "enospc",
        )
        self.assertEqual(
            swarmer_common.classify_failure("", "", "Waiting for user permission approval")[0],
            "permission_wait",
        )
        self.assertEqual(
            swarmer_common.classify_failure("USER_CANCELED", "")[0],
            "cancelled",
        )
        self.assertEqual(
            swarmer_common.classify_failure("MAX_TOKEN_BUDGET_EXCEEDED", "")[0],
            "budget_limit",
        )

        # Spawn a worktree task, simulate 429 stop, verify cooldown + fallback + resume --reuse-worktree
        base_sha = _init_git_repo(self.workspace)
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-429-1"}}
        ):
            rc, out, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Fix engine",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--worktree",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Implement engine fix.",
                ]
            )
            self.assertEqual(rc, 0)
            first = json.loads(out)
            tid1 = first["task_id"]
            wt1 = Path(first["worktree_path"])

        # Partial uncommitted progress in worktree
        (wt1 / "partial.py").write_text("x = 1\n", encoding="utf-8")

        # Simulate stop_guard receiving a 429 ERROR on child c-429-1
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_guard.py")],
            input=json.dumps(
                {
                    "conversationId": "c-429-1",
                    "terminationReason": "ERROR",
                    "error": "HTTP 429 RESOURCE_EXHAUSTED retry after 180s",
                }
            ),
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            check=True,
        )
        self.assertEqual(json.loads(proc.stdout), {})
        stopped = swarmer.read_json(self.state_dir / "tasks" / tid1 / "STOPPED.json")
        self.assertEqual(stopped["error_class"], "quota_429")
        self.assertIsNotNone(swarmer_common.get_active_cooldown("gemini-helium-xhigh"))

        # Normal spawn on gemini-helium-xhigh with --no-fallback is blocked with exit code 8!
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-429-2"}}
        ):
            rc_cd, _, err_cd = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Blocked by 429",
                    "--no-fallback",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "hi",
                ]
            )
            self.assertEqual(rc_cd, 8)
            self.assertIn("model_in_cooldown", err_cd)

            # Resume with --reuse-worktree and --fallback-model neon-xhigh succeeds!
            rc_res, out_res, _ = _run_cli(
                [
                    "resume",
                    tid1,
                    "--reuse-worktree",
                    "--fallback-model",
                    "neon-xhigh",
                    "--note",
                    "Finish partial.py and add tests.",
                ]
            )
            self.assertEqual(rc_res, 0)
            resumed = json.loads(out_res)
            self.assertEqual(resumed["model"], "gemini-4-neon-xhigh")
            self.assertEqual(resumed["fallback_from"], "gemini-helium-xhigh")
            self.assertEqual(resumed["worktree_path"], str(wt1))
            self.assertEqual(resumed["base_sha"], base_sha)
            self.assertEqual(resumed["resumed_from"], tid1)
            brief2 = (self.state_dir / "tasks" / resumed["task_id"] / "brief.md").read_text(encoding="utf-8")
            self.assertIn("quota_429", brief2)
            self.assertIn("partial.py", brief2)
            self.assertIn("Finish partial.py and add tests.", brief2)

        # Cooldown show & clear
        rc_cds, out_cds, _ = _run_cli(["cooldown", "show"])
        self.assertEqual(rc_cds, 0)
        self.assertEqual(len(json.loads(out_cds)["active_cooldowns"]), 1)
        rc_cdc, out_cdc, _ = _run_cli(["cooldown", "clear"])
        self.assertEqual(rc_cdc, 0)
        self.assertEqual(json.loads(out_cdc)["cleared_count"], 1)

    def test_pinned_invariants_and_live_pulse(self) -> None:
        _init_git_repo(self.workspace)
        pulse_sh = self.workspace / "pulse.sh"
        pulse_sh.write_text(
            "#!/bin/sh\necho 'codegraph: STALE @ abc123'\necho 'tests: ok'\n",
            encoding="utf-8",
        )
        pulse_sh.chmod(0o755)
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"pulse_cmd": str(pulse_sh)}), encoding="utf-8"
        )

        # Pin two invariants, dedupe check, add rolling memory, clear rolling memory -> invariants survive!
        rc1, out1, _ = _run_cli(["memory", "pin", "Never force-push main", "--cwd", str(self.workspace)])
        self.assertEqual(rc1, 0)
        self.assertTrue(json.loads(out1)["pinned"])
        rc_dup, out_dup, _ = _run_cli(["memory", "pin", "never force-push main", "--cwd", str(self.workspace)])
        self.assertEqual(rc_dup, 0)
        self.assertTrue(json.loads(out_dup)["duplicate"])
        _run_cli(["memory", "pin", "Always run unit tests", "--cwd", str(self.workspace)])
        _run_cli(["memory", "add", "Temp rolling note", "--cwd", str(self.workspace)])

        _run_cli(["memory", "clear", "--cwd", str(self.workspace)])
        _, show_out, _ = _run_cli(["memory", "show", "--cwd", str(self.workspace)])
        self.assertIn("Never force-push main", show_out)
        self.assertNotIn("Temp rolling note", show_out)

        # Spawn and verify prompt references invariants.md + pulse.md contains STALE warning
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-pulse-1"}}
        ) as rpc_mock:
            rc_sp, out_sp, _ = _run_cli(
                ["spawn", "--title", "Pulse check", "--mode", "single", "--allow-single", "--cwd", str(self.workspace), "--brief", "Check"]
            )
            self.assertEqual(rc_sp, 0)
            info = json.loads(out_sp)
            pulse_text = Path(info["pulse_path"]).read_text(encoding="utf-8")
            self.assertIn("Freshness & Resource Warnings", pulse_text)
            self.assertIn("codegraph: STALE @ abc123", pulse_text)
            prompt_text = rpc_mock.call_args[0][1]["prompt"][0]["text"]
            self.assertIn("invariants.md", prompt_text)
            self.assertIn("pulse.md", prompt_text)

        # Unpin by index
        rc_un, out_un, _ = _run_cli(["memory", "unpin", "1", "--cwd", str(self.workspace)])
        self.assertEqual(rc_un, 0)
        self.assertEqual(json.loads(out_un)["removed"], ["Never force-push main"])

    def test_remote_targets_drift_and_remote_exec(self) -> None:
        (self.workspace / "tool.sh").write_text("echo v1\n", encoding="utf-8")
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "targets": {
                        "cloud-1": {
                            "ssh": "cloud-1",
                            "remote_cwd": "~/proj",
                            "sync_files": ["tool.sh"],
                            "preflight": {"min_free_disk_gb": 10.0, "max_load_per_cpu": 2.0},
                            "health_cmd": "echo sccache=70%",
                            "pull_artifacts": [".cache/reports/"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        fake_probe_raw = {
            "hostname": "cloud-1.internal",
            "remote_cwd": "/srv/proj",
            "cwd_exists": True,
            "metrics": {
                "cpu_count": 8,
                "load_1m": 2.4,
                "load_5m": 2.0,
                "load_15m": 1.8,
                "load_per_cpu": 0.3,
                "mem_total_gb": 31.0,
                "mem_avail_gb": 24.0,
                "disk_total_gb": 240.0,
                "disk_free_gb": 85.0,
                "disk_used_pct": 65.0,
            },
            "agy_server": {"status": "running", "auth": "ok", "active_turns": 0, "mode": "remote-control"},
            "remote_hashes": {"tool.sh": "0000000000000000000000000000000000000000000000000000000000000000"},
            "health_cmd_output": "sccache=70%",
        }

        with mock.patch.object(swarmer_remote, "_ssh_python", return_value=fake_probe_raw):
            # 1. targets command detects SHA-256 drift
            rc_t, out_t, _ = _run_cli(["targets", "--cwd", str(self.workspace)])
            self.assertEqual(rc_t, 0)
            tdata = json.loads(out_t)["targets"][0]
            self.assertTrue(tdata["reachable"])
            self.assertTrue(tdata["preflight_ok"])
            self.assertEqual(tdata["drifted_files"], ["tool.sh"])

            # 2. status --all-targets includes remote target summary
            rc_st, out_st, _ = _run_cli(["status", "--all-targets", "--cwd", str(self.workspace)])
            self.assertEqual(rc_st, 0)
            self.assertEqual(len(json.loads(out_st)["targets"]), 1)

            # 3. --compute-target + --strict-sync blocks on drift (rc=6)
            rc_ds, _, err_ds = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Compute offload",
                    "--compute-target",
                    "cloud-1",
                    "--strict-sync",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Run tests remotely",
                ]
            )
            self.assertEqual(rc_ds, 6)
            self.assertIn("remote_sync_drift", err_ds)

            # 4. --compute-target (without --strict-sync) injects remote snapshot + drift warning into pulse.md
            with mock.patch.object(
                swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-ct-1"}}
            ):
                rc_ct, out_ct, _ = _run_cli(
                    [
                        "spawn",
                        "--title",
                        "Compute offload",
                        "--mode",
                        "single",
                        "--allow-single",
                        "--compute-target",
                        "cloud-1",
                        "--cwd",
                        str(self.workspace),
                        "--brief",
                        "Run tests remotely",
                    ]
                )
                self.assertEqual(rc_ct, 0)
                ct_info = json.loads(out_ct)
                self.assertEqual(ct_info["drifted_files"], ["tool.sh"])
                pulse = Path(ct_info["pulse_path"]).read_text(encoding="utf-8")
                self.assertIn("Remote Target Snapshot (`cloud-1`)", pulse)
                self.assertIn("DRIFT on `cloud-1`: `tool.sh`", pulse)

        # 5. Phase 2: --target cloud-1 spawns remotely & wait mirrors DONE.json/report.md locally
        def ssh_dispatch(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            if "remote_hashes" in script:
                return fake_probe_raw
            if "wrapper_code" in payload:
                return {"pid": 4242, "remote_task_dir": "/srv/swarmer/remote-tasks/t1"}
            return {
                "done": True,
                "running": False,
                "remote_done": {
                    "returncode": 0,
                    "status": "ok",
                    "remote_conversation_id": "rem-conv-99",
                    "summary": "All remote tests passed (12/12).",
                    "elapsed_seconds": 14.2,
                },
            }

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=ssh_dispatch):
            rc_rm, out_rm, _ = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Remote job",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--target",
                    "cloud-1",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Execute remote suite",
                ]
            )
            self.assertEqual(rc_rm, 0)
            rm_info = json.loads(out_rm)
            self.assertEqual(rm_info["status"], "spawned_remote")
            self.assertEqual(rm_info["remote_pid"], 4242)

            rc_rw, out_rw, _ = _run_cli(["wait", rm_info["task_id"], "--poll", "1"])
            self.assertEqual(rc_rw, 0)
            self.assertIn("All remote tests passed (12/12).", out_rw)
            done = swarmer.read_json(self.state_dir / "tasks" / rm_info["task_id"] / "DONE.json")
            self.assertEqual(done["execution_target"], "cloud-1")

        # 6. Verify _ssh_python encodes multiline scripts into a single newline-free remote command
        with mock.patch("subprocess.run") as run_mock:
            run_mock.return_value = mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
            res = swarmer_remote._ssh_python("h1", "import sys\nprint(1)\n", {"a": 1})
            self.assertEqual(res, {"ok": True})
            ssh_cmd = run_mock.call_args[0][0]
            self.assertNotIn("\n", ssh_cmd[-1])
            self.assertIn("base64.b64decode", ssh_cmd[-1])

    def test_wait_does_not_exit_while_worker_running(self) -> None:
        tdir = self.state_dir / "tasks" / "t-swarm"
        tdir.mkdir(parents=True)
        swarmer.atomic_write_json(
            tdir / "meta.json",
            {
                "task_id": "t-swarm",
                "title": "Swarm test",
                "conversation_id": "coord-s1",
                "project_key": "proj-test-1",
                "mode": "swarm",
                "access": "rw",
                "model": "gemini-helium-xhigh",
                "created_ts": time.time(),
            },
        )
        calls = {"n": 0}

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            if method == "ListConversations":
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"conversations": [{"id": "w1", "state": {"runState": "RUN_STATE_RUNNING"}}]}
                swarmer.atomic_write_json(tdir / "DONE.json", {"status": "ok"})
                swarmer.atomic_write_text(tdir / "report.md", "ALL_GOOD\n")
                return {"conversations": [{"id": "w1", "state": {"runState": "RUN_STATE_IDLE"}}]}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            with mock.patch("time.sleep", return_value=None):
                rc, out, _ = _run_cli(["wait", "t-swarm", "--poll", "1", "--idle-grace", "0"])
                self.assertEqual(rc, 0)
                self.assertIn("ALL_GOOD", out)
                self.assertGreaterEqual(calls["n"], 2)

    def test_stop_guard_behaviors(self) -> None:
        def run_hook(payload: dict, extra_env: dict | None = None) -> dict:
            env = os.environ.copy()
            if extra_env:
                env.update(extra_env)
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "stop_guard.py")],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            return json.loads(proc.stdout)

        # 1. Non-swarmer conversation -> instant {}
        self.assertEqual(run_hook({"conversationId": "random-chat-123"}), {})

        tdir = self.state_dir / "tasks" / "t-guard"
        tdir.mkdir(parents=True)
        swarmer.atomic_write_json(
            self.state_dir / "by_conv" / "child-g1.json",
            {"task_id": "t-guard", "task_dir": str(tdir)},
        )

        # 2. fullyIdle=False -> NEVER interrupt
        self.assertEqual(
            run_hook(
                {
                    "conversationId": "child-g1",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": False,
                    "continuationActive": False,
                }
            ),
            {},
        )

        # 2b. TERMINAL_CUSTOM_HOOK (Swarm board wait) -> NEVER write STOPPED.json
        self.assertEqual(
            run_hook(
                {
                    "conversationId": "child-g1",
                    "terminationReason": "TERMINAL_CUSTOM_HOOK",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
                extra_env={"ANTIGRAVITY_LS_ADDRESS": ""},
            ),
            {},
        )
        self.assertFalse((tdir / "STOPPED.json").exists())

        # 3. Coordinator just added swarm workers -> NEVER interrupt
        tr_file = self.root / "tr_waiting.jsonl"
        tr_file.write_text(
            json.dumps({"type": "GENERIC", "content": '{"status":"added","name":"builder"}'})
            + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": "Waiting on builder..."})
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            run_hook(
                {
                    "conversationId": "child-g1",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                    "transcriptPath": str(tr_file),
                },
                extra_env={"ANTIGRAVITY_LS_ADDRESS": ""},
            ),
            {},
        )

        # 4. Truly finished without calling complete -> nudge ONCE
        tr_done = self.root / "tr_done.jsonl"
        tr_done.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "content": "I fixed everything!"}) + "\n",
            encoding="utf-8",
        )
        res1 = run_hook(
            {
                "conversationId": "child-g1",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "transcriptPath": str(tr_done),
            },
            extra_env={"ANTIGRAVITY_LS_ADDRESS": ""},
        )
        self.assertEqual(res1.get("decision"), "continue")
        self.assertIn("t-guard", res1.get("reason", ""))

        # 5. Second stop without complete -> allow stop & write classified STOPPED.json
        res2 = run_hook(
            {
                "conversationId": "child-g1",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": True,
                "transcriptPath": str(tr_done),
            },
            extra_env={"ANTIGRAVITY_LS_ADDRESS": ""},
        )
        self.assertEqual(res2, {})
        stopped = swarmer.read_json(tdir / "STOPPED.json")
        self.assertIsNotNone(stopped)
        self.assertEqual(stopped["reason"], "stopped_without_complete")
        self.assertEqual(stopped["error_class"], "idle_no_report")
        self.assertIn("I fixed everything!", stopped["last_assistant_text"])

    def test_auto_archive_policy_config_safe_post_idle_and_keep_last(self) -> None:
        # 1. Default policy is `ok` with `keep_last = 10`
        rc, out, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc, 0)
        cfg_data = json.loads(out)
        self.assertEqual(cfg_data["effective"]["auto_archive"], "ok")
        self.assertTrue(cfg_data["effective"]["auto_archive_on_resume"])
        self.assertEqual(cfg_data["effective"]["auto_archive_keep_last"], 10)

        # 2. Config set/reset + precedence (.swarmer.json overrides user config)
        rc_s, _, _ = _run_cli(["config", "set", "auto_archive", "all"])
        self.assertEqual(rc_s, 0)
        rc_k, _, _ = _run_cli(["config", "set", "auto_archive_keep_last", "2"])
        self.assertEqual(rc_k, 0)
        _, out2, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(json.loads(out2)["effective"]["auto_archive"], "all")
        self.assertEqual(json.loads(out2)["effective"]["auto_archive_keep_last"], 2)

        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"auto_archive": "ok", "auto_archive_keep_last": 0}), encoding="utf-8"
        )
        _, out3, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(json.loads(out3)["effective"]["auto_archive"], "ok")
        self.assertEqual(json.loads(out3)["sources"]["auto_archive"], "project_config")

        # 3. Safe post-idle archive: calling complete from INSIDE the running child MUST NOT call UpdateConversation!
        archived_calls: list[str] = []
        child_state = {"runState": "RUN_STATE_RUNNING"}

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "CreateConversation":
                return {"conversation": {"id": "c-arch-1"}}
            if method == "GetConversation":
                return {"state": {"runState": child_state["runState"]}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                if (body.get("annotations") or {}).get("archived"):
                    archived_calls.append(body["conversationId"])
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            rc_sp, out_sp, _ = _run_cli(
                ["spawn", "--title", "Auto archive me", "--mode", "single", "--allow-single", "--cwd", str(self.workspace), "--brief", "do x"]
            )
            self.assertEqual(rc_sp, 0)
            tid = json.loads(out_sp)["task_id"]

            # Child calls complete while running -> must defer archive, NOT cancel active turn!
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "c-arch-1"}):
                rc_cp, out_cp, _ = _run_cli(["complete", tid, "--status", "ok", "--summary", "done"])
                self.assertEqual(rc_cp, 0)
                cp_data = json.loads(out_cp)
                self.assertFalse(cp_data["archived"])
                self.assertTrue(cp_data["archive_deferred"])
                self.assertEqual(archived_calls, [])

            # Parent wait sees DONE.json; once child transitions to IDLE, wait archives cleanly!
            child_state["runState"] = "RUN_STATE_IDLE"
            rc_wt, out_wt, _ = _run_cli(["wait", tid, "--poll", "1", "--archive-wait", "2"])
            self.assertEqual(rc_wt, 0)
            self.assertEqual(archived_calls, ["c-arch-1"])
            self.assertIn("auto-archived", out_wt)
            self.assertTrue(swarmer.read_json(self.state_dir / "tasks" / tid / "DONE.json")["archived"])

        # 4. --keep-open and complete --no-archive prevent auto-archive; blocked status under `ok` stays unarchived
        archived_calls.clear()
        seq = {"n": 10}

        def fake_rpc_multi(method: str, body: dict) -> dict:
            if method == "CreateConversation":
                seq["n"] += 1
                return {"conversation": {"id": f"c-m-{seq['n']}"}}
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                if (body.get("annotations") or {}).get("archived"):
                    archived_calls.append(body["conversationId"])
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_multi):
            _, o_keep, _ = _run_cli(
                ["spawn", "--title", "Keep open", "--mode", "single", "--allow-single", "--keep-open", "--cwd", str(self.workspace), "--brief", "x"]
            )
            t_keep = json.loads(o_keep)["task_id"]
            _run_cli(["complete", t_keep, "--status", "ok", "--summary", "ok"])
            _run_cli(["wait", t_keep, "--poll", "1"])
            self.assertEqual(archived_calls, [])

            _, o_noar, _ = _run_cli(
                ["spawn", "--title", "No archive on complete", "--mode", "single", "--allow-single", "--cwd", str(self.workspace), "--brief", "x"]
            )
            t_noar = json.loads(o_noar)["task_id"]
            _run_cli(["complete", t_noar, "--status", "ok", "--no-archive", "--summary", "ok"])
            _run_cli(["wait", t_noar, "--poll", "1"])
            self.assertEqual(archived_calls, [])

            _, o_blk, _ = _run_cli(
                ["spawn", "--title", "Blocked task", "--mode", "single", "--allow-single", "--cwd", str(self.workspace), "--brief", "x"]
            )
            t_blk = json.loads(o_blk)["task_id"]
            _run_cli(["complete", t_blk, "--status", "blocked", "--summary", "stuck"])
            _run_cli(["wait", t_blk, "--poll", "1"])
            self.assertEqual(archived_calls, [])

        # 5. keep_last = 2 keeps 2 newest completed tasks and archives older ones (and surfaces in wait)
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"auto_archive": "ok", "auto_archive_keep_last": 2}), encoding="utf-8"
        )
        archived_calls.clear()
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_multi):
            tids = []
            for i in range(3):
                _, oo, _ = _run_cli(
                    ["spawn", "--title", f"KeepLast {i}", "--mode", "single", "--allow-single", "--cwd", str(self.workspace), "--brief", "x"]
                )
                info = json.loads(oo)
                # Ensure distinct ascending created_ts
                mpath = self.state_dir / "tasks" / info["task_id"] / "meta.json"
                m = swarmer.read_json(mpath)
                m["created_ts"] = 5000.0 + i * 10
                swarmer.atomic_write_json(mpath, m)
                _run_cli(["complete", info["task_id"], "--status", "ok", "--summary", f"done {i}"])
                tids.append(info)
            # Oldest (KeepLast 0) archived, 2 newest (KeepLast 1 & 2) remain unarchived!
            self.assertIn(tids[0]["conversation_id"], archived_calls)
            self.assertNotIn(tids[1]["conversation_id"], archived_calls)
            self.assertNotIn(tids[2]["conversation_id"], archived_calls)
            rc_wlast, out_wlast, _ = _run_cli(["wait", tids[2]["task_id"], "--poll", "1"])
            self.assertEqual(rc_wlast, 0)
            self.assertIn("Auto-archived 1 older", out_wlast)
            self.assertIn("keeping newest 2 visible", out_wlast)

            # 6. auto_archive: off MUST NOT sweep even when auto_archive_keep_last > 0
            (self.workspace / ".swarmer.json").write_text(
                json.dumps({"auto_archive": "off", "auto_archive_keep_last": 1}), encoding="utf-8"
            )
            archived_calls.clear()
            rc_st, _, _ = _run_cli(["status", "--cwd", str(self.workspace)])
            self.assertEqual(rc_st, 0)
            self.assertEqual(archived_calls, [])

        rc_rst, _, _ = _run_cli(["config", "reset"])
        self.assertEqual(rc_rst, 0)

    def test_archive_all_stopped_keep_last_and_resume_cleanup(self) -> None:
        archived_cids: list[str] = []

        # Create 1 stopped task, 1 done task, and 1 untracked swarmer sidebar chat
        for idx, (tid, cid, marker, ts) in enumerate(
            [
                ("t-old-stop", "c-stop-1", "STOPPED.json", 1790000000.0),
                ("t-old-done", "c-done-1", "DONE.json", 1790001000.0),
            ]
        ):
            td = self.state_dir / "tasks" / tid
            td.mkdir(parents=True)
            swarmer.atomic_write_json(
                td / "meta.json",
                {
                    "task_id": tid,
                    "title": f"Task {idx}",
                    "conversation_id": cid,
                    "execution_target": "local",
                    "project_key": "proj-test-1",
                    "cwd": str(self.workspace),
                    "mode": "single",
                    "access": "rw",
                    "model": "gemini-helium-xhigh",
                    "created_ts": ts,
                },
            )
            swarmer.atomic_write_json(td / marker, {"status": "ok" if marker == "DONE.json" else "stopped"})

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "CreateConversation":
                return {"conversation": {"id": "c-resumed-new"}}
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            if method == "ListConversations":
                if body.get("tags") == ["swarmer"]:
                    return {
                        "conversations": [
                            {
                                "id": "c-orphan-idle",
                                "annotations": {"title": "[Swarmer] Orphan"},
                                "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-01-01T00:00:00Z"},
                            },
                            {
                                "id": "c-orphan-running",
                                "annotations": {"title": "[Swarmer] Active"},
                                "state": {"runState": "RUN_STATE_RUNNING", "updateTime": "2026-12-31T00:00:00Z"},
                            },
                        ]
                    }
                return {"conversations": []}
            if method == "UpdateConversation":
                if (body.get("annotations") or {}).get("archived"):
                    archived_cids.append(body["conversationId"])
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            # 1. Resume auto-archives superseded stopped session `c-stop-1`!
            rc_res, _, _ = _run_cli(["resume", "t-old-stop"])
            self.assertEqual(rc_res, 0)
            self.assertIn("c-stop-1", archived_cids)

            # 2. archive --all --dry-run finds done + idle orphan, skips running orphan
            rc_dry, out_dry, _ = _run_cli(["archive", "--all", "--dry-run", "--cwd", str(self.workspace)])
            self.assertEqual(rc_dry, 0)
            dry = json.loads(out_dry)
            dry_cids = {x["conversation_id"] for x in dry["would_archive"]}
            self.assertIn("c-done-1", dry_cids)
            self.assertIn("c-orphan-idle", dry_cids)
            self.assertNotIn("c-orphan-running", dry_cids)

            # 3. archive --all --keep-last 1 keeps newest (`c-done-1`) and archives older (`c-orphan-idle`)
            archived_cids.clear()
            rc_ar, out_ar, _ = _run_cli(["archive", "--all", "--keep-last", "1", "--cwd", str(self.workspace)])
            self.assertEqual(rc_ar, 0)
            self.assertEqual(archived_cids, ["c-orphan-idle"])


class TestSwarmerWave1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-wave1",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-w1",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _iso_ago(self, seconds: float) -> str:
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def _create_task(
        self,
        task_id: str,
        conv_id: str,
        *,
        title: str | None = None,
        mode: str = "single",
        created_ts: float | None = None,
        execution_target: str = "local",
        extra_meta: dict | None = None,
    ) -> Path:
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        meta = {
            "task_id": task_id,
            "title": title or task_id,
            "conversation_id": conv_id,
            "execution_target": execution_target,
            "project_key": "proj-wave1",
            "cwd": str(self.workspace),
            "mode": mode,
            "access": "rw",
            "model": "gemini-helium-xhigh",
            "created_ts": time.time() if created_ts is None else created_ts,
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        swarmer.atomic_write_json(
            self.state_dir / "by_conv" / f"{conv_id}.json",
            {"task_id": task_id, "task_dir": str(tdir)},
        )
        return tdir

    def _spawn_worktree_task(self, title: str, conv_id: str) -> dict:
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": conv_id}}
        ):
            rc, out, err = _run_cli(
                [
                    "spawn",
                    "--title",
                    title,
                    "--mode",
                    "single",
                    "--allow-single",
                    "--worktree",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    f"Implement {title}",
                ]
            )
            self.assertEqual(rc, 0, msg=err)
            return json.loads(out)

    def _mark_done_ok(self, task_id: str, summary: str = "ok") -> None:
        tdir = self.state_dir / "tasks" / task_id
        swarmer.atomic_write_json(
            tdir / "DONE.json",
            {"schema_version": 1, "task_id": task_id, "status": "ok", "summary": summary},
        )
        swarmer.atomic_write_text(tdir / "report.md", f"{summary}\n")

    def test_stall_watchdog_detection_fresh_activity_and_disable(self) -> None:
        # 1. Stalled running local task detected immediately (not clamped to wait start)
        stale_ts = time.time() - 3600.0
        tdir = self._create_task(
            "t-stalled",
            "c-stalled-1",
            title="Stalled task",
            mode="swarm",
            created_ts=stale_ts,
        )
        stale_tr = _write_transcript(
            self.app_data,
            "c-stalled-1",
            [{"type": "PLANNER_RESPONSE", "content": "waiting..."}],
        )
        os.utime(stale_tr, (stale_ts, stale_ts))

        rpc_methods: list[str] = []

        def fake_rpc_stalled(method: str, body: dict) -> dict:
            rpc_methods.append(method)
            if method == "GetConversation":
                return {
                    "state": {
                        "runState": "RUN_STATE_RUNNING",
                        "updateTime": self._iso_ago(3600),
                    }
                }
            if method == "ListConversations":
                return {
                    "conversations": [
                        {
                            "id": "w-stalled-1",
                            "state": {
                                "runState": "RUN_STATE_RUNNING",
                                "updateTime": self._iso_ago(3600),
                            },
                        }
                    ]
                }
            raise AssertionError(f"Unexpected RPC during stall detection: {method}")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_stalled):
            with mock.patch("time.sleep", return_value=None):
                rc, out, _ = _run_cli(
                    ["wait", "t-stalled", "--poll", "1", "--stall-timeout", "60"]
                )
        self.assertEqual(rc, 4)
        self.assertIn("stalled_or_permission_wait", out)
        self.assertIn("running_stalled_no_progress", out)
        self.assertIn("conversation://c-stalled-1", out)
        self.assertNotIn("UpdateConversation", rpc_methods)
        self.assertNotIn("DeleteConversation", rpc_methods)
        self.assertFalse((tdir / "STOPPED.json").exists())

        # 2. Fresh worker updateTime prevents false stall until DONE.json lands
        polls = {"n": 0}

        def fake_rpc_fresh_worker(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {
                    "state": {
                        "runState": "RUN_STATE_RUNNING",
                        "updateTime": self._iso_ago(3600),
                    }
                }
            if method == "ListConversations":
                polls["n"] += 1
                if polls["n"] == 1:
                    return {
                        "conversations": [
                            {
                                "id": "w-fresh-1",
                                "state": {
                                    "runState": "RUN_STATE_RUNNING",
                                    "updateTime": self._iso_ago(5),
                                },
                            }
                        ]
                    }
                self._mark_done_ok("t-stalled", "RECOVERED_OK")
                return {
                    "conversations": [
                        {
                            "id": "w-fresh-1",
                            "state": {
                                "runState": "RUN_STATE_IDLE",
                                "updateTime": self._iso_ago(1),
                            },
                        }
                    ]
                }
            if method == "UpdateConversation":
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_fresh_worker):
            with mock.patch("time.sleep", return_value=None):
                rc_f, out_f, _ = _run_cli(
                    [
                        "wait",
                        "t-stalled",
                        "--poll",
                        "1",
                        "--stall-timeout",
                        "60",
                        "--no-archive",
                    ]
                )
        self.assertEqual(rc_f, 0)
        self.assertIn("RECOVERED_OK", out_f)
        self.assertGreaterEqual(polls["n"], 2)

        # 3. Fresh transcript mtime also prevents false stall
        tdir_tr = self._create_task(
            "t-fresh-tr", "c-fresh-tr", title="Fresh transcript", created_ts=stale_ts
        )
        _write_transcript(
            self.app_data,
            "c-fresh-tr",
            [{"type": "PLANNER_RESPONSE", "content": "making progress"}],
        )
        tr_polls = {"n": 0}

        def fake_rpc_fresh_tr(method: str, body: dict) -> dict:
            if method == "GetConversation":
                tr_polls["n"] += 1
                if tr_polls["n"] >= 2:
                    self._mark_done_ok("t-fresh-tr", "TR_FRESH_OK")
                    return {
                        "state": {
                            "runState": "RUN_STATE_IDLE",
                            "updateTime": self._iso_ago(3600),
                        }
                    }
                return {
                    "state": {
                        "runState": "RUN_STATE_RUNNING",
                        "updateTime": self._iso_ago(3600),
                    }
                }
            if method == "ListConversations":
                return {"conversations": []}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_fresh_tr):
            with mock.patch("time.sleep", return_value=None):
                rc_tr, out_tr, _ = _run_cli(
                    [
                        "wait",
                        "t-fresh-tr",
                        "--poll",
                        "1",
                        "--stall-timeout",
                        "60",
                        "--no-archive",
                    ]
                )
        self.assertEqual(rc_tr, 0)
        self.assertIn("TR_FRESH_OK", out_tr)
        self.assertFalse((tdir_tr / "STOPPED.json").exists())

        # 4. --stall-timeout 0 disables watchdog even when completely stale
        self._create_task(
            "t-no-wd", "c-no-wd", title="Disabled watchdog", created_ts=stale_ts
        )
        dis_polls = {"n": 0}

        def fake_rpc_disabled(method: str, body: dict) -> dict:
            if method == "GetConversation":
                dis_polls["n"] += 1
                if dis_polls["n"] >= 3:
                    self._mark_done_ok("t-no-wd", "DISABLED_WD_OK")
                    return {"state": {"runState": "RUN_STATE_IDLE"}}
                return {
                    "state": {
                        "runState": "RUN_STATE_RUNNING",
                        "updateTime": self._iso_ago(7200),
                    }
                }
            if method == "ListConversations":
                return {"conversations": []}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_disabled):
            with mock.patch("time.sleep", return_value=None):
                rc_d, out_d, _ = _run_cli(
                    [
                        "wait",
                        "t-no-wd",
                        "--poll",
                        "1",
                        "--stall-timeout",
                        "0",
                        "--no-archive",
                    ]
                )
        self.assertEqual(rc_d, 0)
        self.assertIn("DISABLED_WD_OK", out_d)
        self.assertGreaterEqual(dis_polls["n"], 3)

    def test_cancel_local_keep_open_guards_and_remote(self) -> None:
        # 1. Local cancel with coordinator + running worker + idle worker
        tdir = self._create_task("t-can-1", "c-can-1", title="Cancel me", mode="swarm")
        calls: list[tuple[str, dict]] = []

        def fake_rpc_cancel(method: str, body: dict) -> dict:
            calls.append((method, body))
            if method == "DeleteConversation":
                raise AssertionError("DeleteConversation must NEVER be called!")
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {
                    "conversations": [
                        {"id": "w-run-1", "state": {"runState": "RUN_STATE_RUNNING"}},
                        {"id": "w-idle-1", "state": {"runState": "RUN_STATE_IDLE"}},
                    ]
                }
            if method == "UpdateConversation":
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_cancel):
            rc, out, err = _run_cli(["cancel", "t-can-1", "--reason", "No longer needed"])
        self.assertEqual(rc, 0, msg=err)
        archived_true = [
            b["conversationId"]
            for m, b in calls
            if m == "UpdateConversation" and (b.get("annotations") or {}).get("archived") is True
        ]
        self.assertIn("w-run-1", archived_true)
        self.assertIn("c-can-1", archived_true)
        self.assertNotIn("DeleteConversation", [m for m, _ in calls])
        stopped = swarmer.read_json(tdir / "STOPPED.json")
        self.assertEqual(stopped["reason"], "user_cancelled")
        self.assertEqual(stopped["error_class"], "cancelled")
        self.assertIn("No longer needed", stopped.get("error", ""))
        meta = swarmer.read_json(tdir / "meta.json")
        self.assertTrue(meta.get("cancelled_at"))
        self.assertEqual(meta.get("cancel_reason"), "No longer needed")
        self.assertTrue(meta.get("archived_at"))

        # 2. --keep-open archives running coordinator to stop it, waits until non-running, then unarchives
        tdir_ko = self._create_task("t-can-ko", "c-can-ko", title="Keep open cancel")
        ko_calls: list[tuple[str, bool | None]] = []
        get_count = {"n": 0}

        def fake_rpc_ko(method: str, body: dict) -> dict:
            if method == "DeleteConversation":
                raise AssertionError("DeleteConversation must NEVER be called!")
            if method == "GetConversation":
                get_count["n"] += 1
                state = "RUN_STATE_RUNNING" if get_count["n"] == 1 else "RUN_STATE_IDLE"
                return {"state": {"runState": state}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                ko_calls.append(
                    (body["conversationId"], (body.get("annotations") or {}).get("archived"))
                )
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_ko):
            with mock.patch("time.sleep", return_value=None):
                rc_ko, out_ko, err_ko = _run_cli(["cancel", "t-can-ko", "--keep-open"])
        self.assertEqual(rc_ko, 0, msg=err_ko)
        self.assertEqual(ko_calls, [("c-can-ko", True), ("c-can-ko", False)])
        self.assertTrue(json.loads(out_ko).get("coordinator_unarchived"))
        meta_ko = swarmer.read_json(tdir_ko / "meta.json")
        self.assertTrue(meta_ko.get("cancelled_at"))
        self.assertFalse(meta_ko.get("archived_at"))

        # 3. Caller-self protection refused unless --force
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "c-self"}):
            self._create_task("t-self", "c-self", title="Self task")
            rc_self, _, err_self = _run_cli(["cancel", "t-self"])
            self.assertEqual(rc_self, 2)
            self.assertTrue(err_self.strip())

        # 4. Existing DONE.json refused unless --force
        self._create_task("t-done", "c-done", title="Done task")
        self._mark_done_ok("t-done", "Already complete")
        rc_dn, _, _ = _run_cli(["cancel", "t-done"])
        self.assertEqual(rc_dn, 7)
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_cancel):
            rc_dnf, _, _ = _run_cli(["cancel", "t-done", "--force", "--reason", "Override"])
        self.assertEqual(rc_dnf, 0)

        # 5. Missing task -> exit 2
        rc_miss, _, _ = _run_cli(["cancel", "t-does-not-exist"])
        self.assertEqual(rc_miss, 2)

        # 6. Direct unit tests for cancel_remote_task
        res_nossh = swarmer_remote.cancel_remote_task(
            {"target": "cloud-1", "remote_pid": 1234}, {}
        )
        self.assertFalse(res_nossh["ok"])
        self.assertEqual(res_nossh["error"], "missing ssh host")

        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            return_value={
                "ok": True,
                "remote_pid": 4321,
                "signalled": True,
                "already_exited": False,
                "error": "",
            },
        ) as ssh_mock:
            res_sig = swarmer_remote.cancel_remote_task(
                {
                    "execution_target": "cloud-1",
                    "remote_pid": 4321,
                    "remote_task_dir": "/tmp/rt",
                },
                {"ssh": "build-host"},
                reason="stop remote",
            )
            self.assertTrue(res_sig["ok"])
            self.assertTrue(res_sig["signalled"])
            self.assertFalse(res_sig["already_exited"])
            self.assertEqual(res_sig["signal"], "SIGTERM")
            self.assertEqual(res_sig["remote_pid"], 4321)
            self.assertEqual(ssh_mock.call_args[0][0], "build-host")

        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            return_value={
                "ok": True,
                "remote_pid": 4321,
                "signalled": False,
                "already_exited": True,
                "error": "",
            },
        ):
            res_exited = swarmer_remote.cancel_remote_task(
                {"execution_target": "cloud-1", "remote_pid": 4321},
                {"ssh": "build-host"},
            )
            self.assertTrue(res_exited["ok"])
            self.assertTrue(res_exited["already_exited"])
            self.assertFalse(res_exited["signalled"])

        # 7. CLI cancel for remote task writes local STOPPED.json
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"targets": {"cloud-1": {"ssh": "build-host", "remote_cwd": "~/proj"}}}),
            encoding="utf-8",
        )
        tdir_rm = self._create_task(
            "t-rm-can",
            "remote:cloud-1:t-rm-can",
            title="Remote cancel",
            execution_target="cloud-1",
            extra_meta={"remote_pid": 7777, "remote_task_dir": "/tmp/rem-1"},
        )
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            return_value={
                "ok": True,
                "remote_pid": 7777,
                "signalled": True,
                "already_exited": False,
                "error": "",
            },
        ):
            rc_rm, out_rm, err_rm = _run_cli(["cancel", "t-rm-can", "--reason", "Abort remote"])
        self.assertEqual(rc_rm, 0, msg=err_rm)
        stopped_rm = swarmer.read_json(tdir_rm / "STOPPED.json")
        self.assertEqual(stopped_rm["reason"], "user_cancelled")
        self.assertEqual(stopped_rm["error_class"], "cancelled")
        self.assertTrue(swarmer.read_json(tdir_rm / "meta.json").get("cancelled_at"))

    def test_merge_dry_run_ff_default_squash_conflicts_and_guards(self) -> None:
        _init_git_repo(self.workspace)

        # 1. Missing branch/repo metadata -> exit 2
        self._create_task("t-no-wt", "c-no-wt", title="No worktree")
        self._mark_done_ok("t-no-wt")
        rc_nw, _, _ = _run_cli(["merge", "t-no-wt"])
        self.assertEqual(rc_nw, 2)

        # 2. Fast-forward dry-run, missing/non-ok DONE.json guard, dirty guards, and --ff-only merge
        sp1 = self._spawn_worktree_task("FF feature", "c-m-1")
        tid1 = sp1["task_id"]
        wt1 = Path(sp1["worktree_path"])
        br1 = sp1["worktree_branch"]
        (wt1 / "ff.txt").write_text("fast forward\n", encoding="utf-8")
        _git(wt1, "add", "ff.txt")
        _git(wt1, "commit", "-m", "add ff.txt")

        # Missing DONE.json -> exit 7
        rc_nodone, _, _ = _run_cli(["merge", tid1])
        self.assertEqual(rc_nodone, 7)

        # Non-ok DONE.json -> exit 7
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / tid1 / "DONE.json",
            {"status": "blocked", "summary": "not ready"},
        )
        rc_badstatus, _, _ = _run_cli(["merge", tid1])
        self.assertEqual(rc_badstatus, 7)

        # Mark ok
        self._mark_done_ok(tid1, "FF ready")

        # --dry-run does NOT modify main repo
        head_before = _git(self.workspace, "rev-parse", "HEAD")
        rc_dry, out_dry, err_dry = _run_cli(["merge", tid1, "--dry-run"])
        self.assertEqual(rc_dry, 0, msg=err_dry)
        dry = json.loads(out_dry)
        self.assertTrue(dry["would_merge"])
        self.assertEqual(dry["commits_ahead"], 1)
        self.assertTrue(dry["fast_forward_possible"])
        self.assertFalse(dry["conflict_detected"])
        self.assertIn("ff.txt", dry["diff_stat"])
        self.assertEqual(_git(self.workspace, "rev-parse", "HEAD"), head_before)
        self.assertFalse((self.workspace / "ff.txt").exists())

        # Dirty worktree -> exit 7
        (wt1 / "temp.txt").write_text("dirty\n", encoding="utf-8")
        rc_dw, _, _ = _run_cli(["merge", tid1])
        self.assertEqual(rc_dw, 7)
        (wt1 / "temp.txt").unlink()

        # Dirty main repo -> exit 7
        (self.workspace / "dirty_main.txt").write_text("dirty\n", encoding="utf-8")
        rc_dm, _, _ = _run_cli(["merge", tid1])
        self.assertEqual(rc_dm, 7)
        (self.workspace / "dirty_main.txt").unlink()

        # Clean --ff-only merge + auto-cleanup + metadata recorded in meta.json and DONE.json
        rc_ff, out_ff, err_ff = _run_cli(["merge", tid1, "--ff-only"])
        self.assertEqual(rc_ff, 0, msg=err_ff)
        res_ff = json.loads(out_ff)
        self.assertTrue(res_ff["merged"])
        self.assertEqual(res_ff["action"], "fast_forwarded")
        self.assertTrue((self.workspace / "ff.txt").exists())
        self.assertFalse(wt1.exists())
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", str(self.workspace), "show-ref", "--verify", f"refs/heads/{br1}"],
                capture_output=True,
            ).returncode,
            0,
        )
        m1 = swarmer.read_json(self.state_dir / "tasks" / tid1 / "meta.json")
        d1 = swarmer.read_json(self.state_dir / "tasks" / tid1 / "DONE.json")
        self.assertTrue(m1.get("merged_at"))
        self.assertEqual(m1.get("merged_commit"), _git(self.workspace, "rev-parse", "HEAD"))
        self.assertEqual(d1.get("merged_commit"), m1.get("merged_commit"))
        self.assertEqual(d1.get("merged_at"), m1.get("merged_at"))

        # 3. Default --no-edit merge (non-FF diverged main) + auto-cleanup
        sp2 = self._spawn_worktree_task("No-edit feature", "c-m-2")
        tid2 = sp2["task_id"]
        wt2 = Path(sp2["worktree_path"])
        (wt2 / "side.txt").write_text("side branch\n", encoding="utf-8")
        _git(wt2, "add", "side.txt")
        _git(wt2, "commit", "-m", "add side.txt")
        self._mark_done_ok(tid2)

        (self.workspace / "main_only.txt").write_text("main advance\n", encoding="utf-8")
        _git(self.workspace, "add", "main_only.txt")
        _git(self.workspace, "commit", "-m", "advance main")

        rc_def, out_def, err_def = _run_cli(["merge", tid2])
        self.assertEqual(rc_def, 0, msg=err_def)
        res_def = json.loads(out_def)
        self.assertTrue(res_def["merged"])
        self.assertEqual(res_def["action"], "merged")
        self.assertTrue((self.workspace / "side.txt").exists())
        self.assertFalse(wt2.exists())

        # 4. --squash merge + commit message + branch/worktree auto-cleanup
        sp3 = self._spawn_worktree_task("Squash feature", "c-m-3")
        tid3 = sp3["task_id"]
        wt3 = Path(sp3["worktree_path"])
        br3 = sp3["worktree_branch"]
        (wt3 / "sq1.txt").write_text("one\n", encoding="utf-8")
        _git(wt3, "add", "sq1.txt")
        _git(wt3, "commit", "-m", "squash commit 1")
        (wt3 / "sq2.txt").write_text("two\n", encoding="utf-8")
        _git(wt3, "add", "sq2.txt")
        _git(wt3, "commit", "-m", "squash commit 2")
        self._mark_done_ok(tid3)

        rc_sq, out_sq, err_sq = _run_cli(["merge", tid3, "--squash"])
        self.assertEqual(rc_sq, 0, msg=err_sq)
        res_sq = json.loads(out_sq)
        self.assertTrue(res_sq["merged"])
        self.assertEqual(res_sq["action"], "squashed")
        self.assertIn(f"Swarmer: Squash feature ({tid3})", _git(self.workspace, "log", "-1", "--pretty=%s"))
        self.assertFalse(wt3.exists())
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", str(self.workspace), "show-ref", "--verify", f"refs/heads/{br3}"],
                capture_output=True,
            ).returncode,
            0,
        )

        # 5. Conflict auto-abort for both default merge and --squash leaves main repo clean (exit 7)
        sp4 = self._spawn_worktree_task("Conflict feature", "c-m-4")
        tid4 = sp4["task_id"]
        wt4 = Path(sp4["worktree_path"])
        (wt4 / "README.md").write_text("branch edit\n", encoding="utf-8")
        _git(wt4, "add", "README.md")
        _git(wt4, "commit", "-m", "branch readme conflict")
        self._mark_done_ok(tid4)

        (self.workspace / "README.md").write_text("main edit\n", encoding="utf-8")
        _git(self.workspace, "add", "README.md")
        _git(self.workspace, "commit", "-m", "main readme conflict")

        rc_cdry, out_cdry, _ = _run_cli(["merge", tid4, "--dry-run"])
        self.assertEqual(rc_cdry, 0)
        self.assertTrue(json.loads(out_cdry)["conflict_detected"])
        self.assertFalse(json.loads(out_cdry)["would_merge"])

        rc_cf, out_cf, _ = _run_cli(["merge", tid4])
        self.assertEqual(rc_cf, 7)
        self.assertEqual(_git(self.workspace, "status", "--porcelain"), "")
        self.assertEqual((self.workspace / "README.md").read_text(encoding="utf-8"), "main edit\n")

        rc_csq, _, _ = _run_cli(["merge", tid4, "--squash"])
        self.assertEqual(rc_csq, 7)
        self.assertEqual(_git(self.workspace, "status", "--porcelain"), "")
        self.assertEqual((self.workspace / "README.md").read_text(encoding="utf-8"), "main edit\n")

        # 6. already_merged (0 commits ahead, ancestor of HEAD) + cleanup (respects --no-cleanup)
        sp5 = self._spawn_worktree_task("Already merged", "c-m-5")
        tid5 = sp5["task_id"]
        wt5 = Path(sp5["worktree_path"])
        self._mark_done_ok(tid5)

        rc_am_nc, out_am_nc, err_am_nc = _run_cli(["merge", tid5, "--no-cleanup"])
        self.assertEqual(rc_am_nc, 0, msg=err_am_nc)
        self.assertEqual(json.loads(out_am_nc)["action"], "already_merged")
        self.assertTrue(wt5.exists())

        rc_am, out_am, err_am = _run_cli(["merge", tid5])
        self.assertEqual(rc_am, 0, msg=err_am)
        self.assertEqual(json.loads(out_am)["action"], "already_merged")
        self.assertFalse(wt5.exists())

    def test_multi_task_wait_all_any_mixed_and_remote(self) -> None:
        # Configure remote target for mixed local + remote wait-all
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "auto_archive": "ok",
                    "auto_archive_keep_last": 0,
                    "targets": {"cloud-1": {"ssh": "build-host", "remote_cwd": "~/proj"}},
                }
            ),
            encoding="utf-8",
        )
        t_loc = self._create_task("t-mw-loc", "c-mw-loc", title="Local task", created_ts=time.time())
        t_rem = self._create_task(
            "t-mw-rem",
            "remote:cloud-1:t-mw-rem",
            title="Remote task",
            execution_target="cloud-1",
            created_ts=time.time(),
            extra_meta={"remote_task_dir": "/tmp/rmw"},
        )
        polls = {"loc": 0, "rem": 0}
        archived: list[str] = []

        def fake_rpc_all(method: str, body: dict) -> dict:
            if method == "GetConversation":
                polls["loc"] += 1
                if polls["loc"] >= 2:
                    self._mark_done_ok("t-mw-loc", "LOCAL_DONE")
                    return {"state": {"runState": "RUN_STATE_IDLE"}}
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                if (body.get("annotations") or {}).get("archived"):
                    archived.append(body["conversationId"])
                return {}
            return {}

        def fake_ssh_all(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            polls["rem"] += 1
            if polls["rem"] == 1:
                return {"done": False, "running": True}
            return {
                "done": True,
                "running": False,
                "remote_done": {
                    "returncode": 0,
                    "status": "ok",
                    "summary": "REMOTE_DONE",
                    "elapsed_seconds": 3.5,
                },
            }

        # 1. Mixed local + remote wait-all with fake advancing clock (no 3s busy-spin)
        fake_now = {"t": time.time()}

        def fake_time() -> float:
            return fake_now["t"]

        def fake_sleep(sec: float) -> None:
            fake_now["t"] += max(float(sec), 3.0)

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_all):
            with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=fake_ssh_all):
                with mock.patch("time.time", side_effect=fake_time):
                    with mock.patch("time.sleep", side_effect=fake_sleep):
                        rc_all, out_all, err_all = _run_cli(
                            [
                                "wait",
                                "t-mw-loc",
                                "t-mw-rem",
                                "--poll",
                                "1",
                                "--stall-timeout",
                                "0",
                            ]
                        )
        self.assertEqual(rc_all, 0, msg=err_all)
        self.assertIn("t-mw-loc", out_all)
        self.assertIn("t-mw-rem", out_all)
        self.assertIn("LOCAL_DONE", out_all)
        self.assertIn("REMOTE_DONE", out_all)
        self.assertIn("|", out_all)
        self.assertIn("c-mw-loc", archived)
        self.assertTrue((t_loc / "DONE.json").exists())
        self.assertTrue((t_rem / "DONE.json").exists())

        # --any returns as soon as first task completes, printing sibling still running
        self._create_task("t-any-1", "c-any-1", title="Fast task", created_ts=time.time())
        self._create_task("t-any-2", "c-any-2", title="Slow task", created_ts=time.time())
        self._mark_done_ok("t-any-1", "FIRST_DONE")

        def fake_rpc_any(method: str, body: dict) -> dict:
            if method == "GetConversation":
                cid = body.get("conversationId")
                if cid == "c-any-1":
                    return {"state": {"runState": "RUN_STATE_IDLE"}}
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_any):
            with mock.patch("time.sleep", return_value=None):
                rc_any, out_any, err_any = _run_cli(
                    [
                        "wait",
                        "t-any-1",
                        "t-any-2",
                        "--any",
                        "--poll",
                        "1",
                        "--stall-timeout",
                        "0",
                        "--no-archive",
                    ]
                )
        self.assertEqual(rc_any, 0, msg=err_any)
        self.assertIn("FIRST_DONE", out_any)
        self.assertIn("t-any-2", out_any)
        self.assertIn("RUN_STATE_RUNNING", out_any)
        self.assertNotIn("UNKNOWN", out_any)

        # Multi-task --timeout -> exit 5 when tasks stay running
        self._create_task("t-to-1", "c-to-1", title="Slow 1", created_ts=fake_now["t"])
        self._create_task("t-to-2", "c-to-2", title="Slow 2", created_ts=fake_now["t"])

        def fake_rpc_timeout(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_timeout):
            with mock.patch("time.time", side_effect=fake_time):
                with mock.patch("time.sleep", side_effect=fake_sleep):
                    rc_to, out_to, _ = _run_cli(
                        [
                            "wait",
                            "t-to-1",
                            "t-to-2",
                            "--poll",
                            "1",
                            "--timeout",
                            "2",
                            "--stall-timeout",
                            "0",
                            "--no-archive",
                        ]
                    )
        self.assertEqual(rc_to, 5)
        self.assertIn("t-to-1", out_to)
        self.assertIn("t-to-2", out_to)

        # Mixed done + stalled/needs_attention -> exit 4
        stale_ts = time.time() - 3600.0
        self._create_task("t-mix-ok", "c-mix-ok", title="Done sibling", created_ts=time.time())
        self._mark_done_ok("t-mix-ok", "MIX_OK")
        self._create_task("t-mix-st", "c-mix-st", title="Stalled sibling", created_ts=stale_ts)

        def fake_rpc_mix(method: str, body: dict) -> dict:
            if method == "GetConversation":
                if body.get("conversationId") == "c-mix-ok":
                    return {"state": {"runState": "RUN_STATE_IDLE"}}
                return {
                    "state": {
                        "runState": "RUN_STATE_RUNNING",
                        "updateTime": self._iso_ago(3600),
                    }
                }
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_mix):
            with mock.patch("time.sleep", return_value=None):
                rc_mix, out_mix, _ = _run_cli(
                    [
                        "wait",
                        "t-mix-ok",
                        "t-mix-st",
                        "--poll",
                        "1",
                        "--stall-timeout",
                        "60",
                        "--no-archive",
                    ]
                )
        self.assertEqual(rc_mix, 4)
        self.assertIn("MIX_OK", out_mix)
        self.assertIn("stalled_or_permission_wait", out_mix)

        # Single-task wait backward compatibility preserved
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc_mix):
            rc_single, out_single, _ = _run_cli(
                ["wait", "t-mix-ok", "--poll", "1", "--no-archive"]
            )
        self.assertEqual(rc_single, 0)
        self.assertIn("MIX_OK", out_single)

    def test_configurable_model_defaults_precedence_fallback_and_cross_verify(self) -> None:
        # 1. Built-in defaults via resolve_model_defaults
        d0 = swarmer_common.resolve_model_defaults()
        self.assertEqual(d0["model"], "gemini-helium-xhigh")
        self.assertEqual(d0["fallback_model"], "gemini-4-neon-xhigh")
        self.assertEqual(d0["raw_verifier_model"], "")
        self.assertEqual(d0["verifier_model"], "gemini-helium-xhigh")
        self.assertFalse(d0["cross_verify"])
        self.assertEqual(d0["sources"]["model"], "default")

        # 2. User config overrides built-in; project config overrides user config; CLI overrides all
        rc, _, err = _run_cli(["config", "set", "default_model", "neon-xhigh"])
        self.assertEqual(rc, 0, msg=err)
        rc, _, err = _run_cli(["config", "set", "default_fallback_model", "carbon-high"])
        self.assertEqual(rc, 0, msg=err)
        rc, _, err = _run_cli(["config", "set", "default_verifier_model", "neon-xhigh"])
        self.assertEqual(rc, 0, msg=err)
        rc, _, err = _run_cli(["config", "set", "default_cross_verify", "true"])
        self.assertEqual(rc, 0, msg=err)

        # Invalid boolean rejected with exit 2
        rc_bad, _, _ = _run_cli(["config", "set", "default_cross_verify", "maybe"])
        self.assertEqual(rc_bad, 2)

        d_user = swarmer_common.resolve_model_defaults()
        self.assertEqual(d_user["model"], "gemini-4-neon-xhigh")
        self.assertEqual(d_user["fallback_model"], "gemini-4-carbon-high")
        self.assertEqual(d_user["verifier_model"], "gemini-4-neon-xhigh")
        self.assertTrue(d_user["cross_verify"])
        self.assertEqual(d_user["sources"]["model"], "user_config")

        # Project config clears fallback via "none" and verifier via ""
        proj_cfg = {
            "default_model": "helium-xhigh",
            "default_fallback_model": "none",
            "default_verifier_model": "",
            "default_cross_verify": False,
        }
        d_proj = swarmer_common.resolve_model_defaults(project_cfg=proj_cfg)
        self.assertEqual(d_proj["model"], "gemini-helium-xhigh")
        self.assertEqual(d_proj["fallback_model"], "")
        self.assertEqual(d_proj["raw_verifier_model"], "")
        self.assertEqual(d_proj["verifier_model"], "gemini-helium-xhigh")
        self.assertFalse(d_proj["cross_verify"])
        self.assertEqual(d_proj["sources"]["fallback_model"], "project_config")

        # CLI overrides project config (including --no-fallback and cross_verify=True inheriting neon-xhigh)
        d_cli = swarmer_common.resolve_model_defaults(
            project_cfg=proj_cfg,
            cli_model="carbon-high",
            cli_fallback_model="neon-xhigh",
            no_fallback=True,
            cli_cross_verify=True,
        )
        self.assertEqual(d_cli["model"], "gemini-4-carbon-high")
        self.assertEqual(d_cli["fallback_model"], "")
        self.assertEqual(d_cli["sources"]["fallback_model"], "cli")
        self.assertTrue(d_cli["cross_verify"])
        self.assertEqual(d_cli["verifier_model"], "gemini-4-neon-xhigh")

        # config show reflects effective + sources
        (self.workspace / ".swarmer.json").write_text(json.dumps(proj_cfg), encoding="utf-8")
        rc_sh, out_sh, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_sh, 0)
        sh_data = json.loads(out_sh)
        self.assertEqual(sh_data["effective"]["default_model"], "gemini-helium-xhigh")
        self.assertEqual(sh_data["effective"]["default_fallback_model"], "")
        self.assertEqual(sh_data["effective"]["default_cross_verify"], False)

        # models shows built-in and effective configured defaults
        rc_md, out_md, _ = _run_cli(["models", "--cwd", str(self.workspace)])
        self.assertEqual(rc_md, 0)
        self.assertIn("gemini-helium-xhigh", out_md)
        self.assertIn("gemini-4-neon-xhigh", out_md)
        self.assertIn("project_config", out_md)

        # config set with "" and "none" clears user config fallback/verifier
        rc_c1, _, _ = _run_cli(["config", "set", "default_fallback_model", "none"])
        rc_c2, _, _ = _run_cli(["config", "set", "default_verifier_model", ""])
        self.assertEqual(rc_c1, 0)
        self.assertEqual(rc_c2, 0)
        d_cleared = swarmer_common.resolve_model_defaults()
        self.assertEqual(d_cleared["fallback_model"], "")
        self.assertEqual(d_cleared["raw_verifier_model"], "")

        # config reset restores built-in defaults
        rc_rs, _, _ = _run_cli(["config", "reset"])
        self.assertEqual(rc_rs, 0)
        self.assertEqual(swarmer_common.resolve_model_defaults()["model"], "gemini-helium-xhigh")

        # 3. Automatic 429 cooldown fallback uses default_fallback_model, and --no-fallback opts out
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "default_model": "helium-xhigh",
                    "default_fallback_model": "neon-xhigh",
                    "default_cross_verify": True,
                }
            ),
            encoding="utf-8",
        )
        swarmer_common.record_model_cooldown("gemini-helium-xhigh", 300, "429 test")

        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-fb-1"}}
        ):
            rc_fb, out_fb, err_fb = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Auto fallback",
                    "--mode",
                    "swarm",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "fallback test",
                ]
            )
            self.assertEqual(rc_fb, 0, msg=err_fb)
            fb_info = json.loads(out_fb)
            self.assertEqual(fb_info["model"], "gemini-4-neon-xhigh")
            self.assertEqual(fb_info["fallback_from"], "gemini-helium-xhigh")
            self.assertTrue(fb_info.get("cross_verify"))

            # --no-fallback opts out -> blocked by cooldown (exit 8)
            rc_nofb, _, err_nofb = _run_cli(
                [
                    "spawn",
                    "--title",
                    "No fallback",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--no-fallback",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "must fail",
                ]
            )
            self.assertEqual(rc_nofb, 8)
            self.assertIn("model_in_cooldown", err_nofb)

            # --no-cross-verify overrides project default_cross_verify=True
            swarmer_common.clear_model_cooldown()
            rc_ncv, out_ncv, err_ncv = _run_cli(
                [
                    "spawn",
                    "--title",
                    "No cross verify",
                    "--mode",
                    "swarm",
                    "--no-cross-verify",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "override cv",
                ]
            )
            self.assertEqual(rc_ncv, 0, msg=err_ncv)
            self.assertFalse(json.loads(out_ncv).get("cross_verify"))

            # --cross-verify overrides project default_cross_verify=False
            (self.workspace / ".swarmer.json").write_text(
                json.dumps({"default_cross_verify": False}), encoding="utf-8"
            )
            rc_cv, out_cv, err_cv = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Force cross verify",
                    "--mode",
                    "swarm",
                    "--cross-verify",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "enable cv",
                ]
            )
            self.assertEqual(rc_cv, 0, msg=err_cv)
            self.assertTrue(json.loads(out_cv).get("cross_verify"))

    def test_wave1_verifier_regressions(self) -> None:
        # (a) Local cancel fails closed on snapshot RPC error (--keep-open) and archive RPC error
        tdir_snap = self._create_task("t-can-snaperr", "c-can-snaperr", title="Snap err")

        def rpc_snap_err(method: str, body: dict) -> dict:
            raise RuntimeError("ls unavailable")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_snap_err):
            rc_se, out_se, err_se = _run_cli(["cancel", "t-can-snaperr", "--keep-open"])
        self.assertEqual(rc_se, 1)
        self.assertTrue((err_se or out_se).strip())
        self.assertFalse((tdir_snap / "STOPPED.json").exists())
        self.assertFalse(swarmer.read_json(tdir_snap / "meta.json").get("cancelled_at"))

        tdir_arerr = self._create_task("t-can-arerr", "c-can-arerr", title="Archive err")

        def rpc_archive_err(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                raise RuntimeError("archive denied")
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_archive_err):
            rc_ae, out_ae, err_ae = _run_cli(["cancel", "t-can-arerr"])
        self.assertEqual(rc_ae, 1)
        self.assertTrue((err_ae or out_ae).strip())
        self.assertFalse((tdir_arerr / "STOPPED.json").exists())
        self.assertFalse(swarmer.read_json(tdir_arerr / "meta.json").get("cancelled_at"))

        # (b) Caller-self guard matching a child worker ID (refused exit 2 unless --force)
        self._create_task("t-self-w", "c-coord-sw", title="Worker self guard", mode="swarm")

        def rpc_worker_self(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {
                    "conversations": [
                        {"id": "w-caller-self", "state": {"runState": "RUN_STATE_RUNNING"}}
                    ]
                }
            if method == "UpdateConversation":
                return {}
            return {}

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "w-caller-self"}):
            with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_worker_self):
                rc_ws, _, err_ws = _run_cli(["cancel", "t-self-w"])
                self.assertEqual(rc_ws, 2)
                self.assertTrue(err_ws.strip())

        # (c) wait preserves cancelled STOPPED.json for both local (any_running=True) and remote
        tdir_lc = self._create_task("t-wait-lc", "c-wait-lc", title="Local cancelled")
        swarmer.atomic_write_json(
            tdir_lc / "STOPPED.json",
            {
                "schema_version": 1,
                "task_id": "t-wait-lc",
                "reason": "user_cancelled",
                "error_class": "cancelled",
                "error": "cancelled by user",
            },
        )

        def rpc_still_running(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_still_running):
            rc_lc, out_lc, _ = _run_cli(["wait", "t-wait-lc", "--poll", "1", "--idle-grace", "0"])
        self.assertEqual(rc_lc, 4)
        self.assertIn("cancelled", out_lc)
        self.assertTrue((tdir_lc / "STOPPED.json").exists())
        self.assertEqual(
            swarmer.read_json(tdir_lc / "STOPPED.json")["error_class"], "cancelled"
        )

        # Remote wait_remote_task preserves pre-existing cancelled STOPPED.json without polling SSH
        tdir_rc = self._create_task(
            "t-wait-rc",
            "remote:cloud-1:t-wait-rc",
            title="Remote cancelled",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/r-canc"},
        )
        swarmer.atomic_write_json(
            tdir_rc / "STOPPED.json",
            {
                "schema_version": 1,
                "task_id": "t-wait-rc",
                "reason": "user_cancelled",
                "error_class": "cancelled",
                "error": "cancelled remotely",
            },
        )
        meta_rc = swarmer.read_json(tdir_rc / "meta.json")
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            side_effect=AssertionError("should not poll SSH when already cancelled"),
        ):
            r_rc, r_msg = swarmer_remote.wait_remote_task(
                meta_rc, {"ssh": "build-host"}, tdir_rc, poll=1, timeout=5
            )
        self.assertEqual(r_rc, 4)
        self.assertIn("cancelled", r_msg)
        self.assertEqual(
            swarmer.read_json(tdir_rc / "STOPPED.json")["error_class"], "cancelled"
        )

        # Remote wait_remote_task preserves cancelled STOPPED.json written mid-poll (exited-without-done)
        tdir_rm = self._create_task(
            "t-wait-rm",
            "remote:cloud-1:t-wait-rm",
            title="Remote cancelled mid-poll",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/r-canc-mid"},
        )
        meta_rm = swarmer.read_json(tdir_rm / "meta.json")

        def ssh_cancel_mid(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            swarmer.atomic_write_json(
                tdir_rm / "STOPPED.json",
                {
                    "schema_version": 1,
                    "task_id": "t-wait-rm",
                    "reason": "user_cancelled",
                    "error_class": "cancelled",
                    "error": "mid-poll cancel",
                },
            )
            return {"done": False, "running": False}

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=ssh_cancel_mid):
            rm_rc, rm_msg = swarmer_remote.wait_remote_task(
                meta_rm, {"ssh": "build-host"}, tdir_rm, poll=1, timeout=5
            )
        self.assertEqual(rm_rc, 4)
        self.assertIn("cancelled", rm_msg)
        self.assertEqual(
            swarmer.read_json(tdir_rm / "STOPPED.json")["error_class"], "cancelled"
        )

        # Remote wait_remote_task preserves cancelled STOPPED.json on SSH poll exception
        tdir_re = self._create_task(
            "t-wait-re",
            "remote:cloud-1:t-wait-re",
            title="Remote cancelled ssh err",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/r-canc-err"},
        )
        meta_re = swarmer.read_json(tdir_re / "meta.json")

        def ssh_cancel_err(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            swarmer.atomic_write_json(
                tdir_re / "STOPPED.json",
                {
                    "schema_version": 1,
                    "task_id": "t-wait-re",
                    "reason": "user_cancelled",
                    "error_class": "cancelled",
                    "error": "ssh err after cancel",
                },
            )
            raise RuntimeError("ssh reset")

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=ssh_cancel_err):
            re_rc, re_msg = swarmer_remote.wait_remote_task(
                meta_re, {"ssh": "build-host"}, tdir_re, poll=1, timeout=5
            )
        self.assertEqual(re_rc, 4)
        self.assertIn("cancelled", re_msg)
        self.assertEqual(
            swarmer.read_json(tdir_re / "STOPPED.json")["error_class"], "cancelled"
        )

        # (d) Direct execution of swarmer_remote._REMOTE_CANCEL_SCRIPT
        def run_cancel_script(payload: dict) -> dict:
            proc = subprocess.run(
                [sys.executable, "-c", swarmer_remote._REMOTE_CANCEL_SCRIPT],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            return json.loads(proc.stdout)

        rdir = self.root / "fake_remote_task"
        rdir.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        try:
            pid_file = rdir / "pid"
            pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
            sig_res = run_cancel_script({"remote_pid": None, "remote_task_dir": str(rdir)})
            self.assertTrue(sig_res["ok"])
            self.assertTrue(sig_res["signalled"])
            self.assertFalse(sig_res["already_exited"])
            self.assertEqual(sig_res["remote_pid"], proc.pid)
            self.assertTrue(pid_file.exists())
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        exited_res = run_cancel_script({"remote_pid": proc.pid, "remote_task_dir": str(rdir)})
        self.assertTrue(exited_res["ok"])
        self.assertTrue(exited_res["already_exited"])
        self.assertFalse(exited_res["signalled"])

        self_wrapper = (
            "import io, json, os, sys; "
            "sys.stdin = io.StringIO(json.dumps({'remote_pid': os.getpid(), 'remote_task_dir': ''})); "
            f"exec({swarmer_remote._REMOTE_CANCEL_SCRIPT!r})"
        )
        self_proc = subprocess.run(
            [sys.executable, "-c", self_wrapper],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self_res = json.loads(self_proc.stdout)
        self.assertFalse(self_res["ok"])
        self.assertIn("unsafe pid", self_res["error"])

        # (e) resume preserves old_meta["model"] over config default_model, updates verifier_model on 429 fallback, and honors --no-fallback
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "default_model": "carbon-high",
                    "default_fallback_model": "neon-xhigh",
                    "default_cross_verify": False,
                }
            ),
            encoding="utf-8",
        )
        swarmer_common.clear_model_cooldown()
        tdir_res = self._create_task(
            "t-res-prev",
            "c-res-prev",
            title="Resume prev model",
            mode="swarm",
            extra_meta={
                "model": "gemini-helium-xhigh",
                "verifier_model": "gemini-helium-xhigh",
                "cross_verify": False,
            },
        )
        swarmer.atomic_write_json(
            tdir_res / "STOPPED.json",
            {"reason": "stopped_without_complete", "error_class": "idle_no_report"},
        )
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-res-new-1"}}
        ):
            rc_rp, out_rp, err_rp = _run_cli(["resume", "t-res-prev"])
            self.assertEqual(rc_rp, 0, msg=err_rp)
            rp_info = json.loads(out_rp)
            self.assertEqual(rp_info["model"], "gemini-helium-xhigh")
            self.assertEqual(rp_info["verifier_model"], "gemini-helium-xhigh")

            # 429 cooldown on helium -> fallback updates BOTH model AND inherited verifier_model to neon-xhigh
            swarmer_common.record_model_cooldown("gemini-helium-xhigh", 300, "429 resume test")
            rc_rf, out_rf, err_rf = _run_cli(["resume", "t-res-prev"])
            self.assertEqual(rc_rf, 0, msg=err_rf)
            rf_info = json.loads(out_rf)
            self.assertEqual(rf_info["model"], "gemini-4-neon-xhigh")
            self.assertEqual(rf_info["fallback_from"], "gemini-helium-xhigh")
            self.assertEqual(rf_info["verifier_model"], "gemini-4-neon-xhigh")

            # --no-fallback refuses resume while old_meta["model"] is in cooldown (exit 8)
            rc_rnf, _, err_rnf = _run_cli(["resume", "t-res-prev", "--no-fallback"])
            self.assertEqual(rc_rnf, 8)
            self.assertIn("model_in_cooldown", err_rnf)


class TestSwarmerWave2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.remote_dir = self.root / "remote_ws"
        self.workspace.mkdir(parents=True)
        self.remote_dir.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-wave2",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-w2",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _run_remote_script(self, script: str, payload: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        return json.loads(proc.stdout)

    def _create_task(
        self,
        task_id: str,
        conv_id: str,
        *,
        title: str | None = None,
        project_key: str = "proj-wave2",
        project_id: str = "proj-wave2",
        mode: str = "single",
        access: str = "rw",
        model: str = "gemini-helium-xhigh",
        execution_target: str = "local",
        created_ts: float | None = None,
        extra_meta: dict | None = None,
    ) -> Path:
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        meta = {
            "task_id": task_id,
            "title": title or task_id,
            "conversation_id": conv_id,
            "execution_target": execution_target,
            "project_key": project_key,
            "project_id": project_id,
            "cwd": str(self.workspace),
            "mode": mode,
            "access": access,
            "model": model,
            "created_ts": time.time() if created_ts is None else created_ts,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        return tdir

    def _make_fake_agy(self, script_body: str) -> Path:
        agy = self.root / "fake_agy.py"
        agy.write_text("#!/usr/bin/env python3\n" + script_body, encoding="utf-8")
        agy.chmod(0o755)
        return agy

    def _run_wrapper(self, spec: dict, task_name: str) -> dict:
        rdir = self.root / f"rem_task_{task_name}"
        rdir.mkdir(parents=True, exist_ok=True)
        wrapper_path = rdir / "run_remote.py"
        wrapper_path.write_text(swarmer_remote._REMOTE_WRAPPER_CODE, encoding="utf-8")
        spec_path = rdir / "spec.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        subprocess.run(
            [sys.executable, str(wrapper_path), str(spec_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        return json.loads((rdir / "remote_done.json").read_text(encoding="utf-8"))

    def test_remote_git_attestation_and_report_mirroring(self) -> None:
        # 1. rw repo: commits 1 file and leaves 1 new dirty file
        rw_repo = self.root / "rw_repo"
        base_sha = _init_git_repo(rw_repo)
        agy_rw = self._make_fake_agy(
            f"""
import json, subprocess
from pathlib import Path
repo = Path({str(rw_repo)!r})
(repo / "added.py").write_text("print('hi')\\n", encoding="utf-8")
subprocess.run(["git", "-C", str(repo), "add", "added.py"], check=True)
subprocess.run(["git", "-C", str(repo), "commit", "-m", "add added.py"], check=True, capture_output=True)
(repo / "wip.txt").write_text("dirty\\n", encoding="utf-8")
print(json.dumps({{"conversation_id": "rem-c1", "result": "Committed added.py"}}))
"""
        )
        rd_rw = self._run_wrapper(
            {
                "remote_cwd": str(rw_repo),
                "remote_git_repo": "",
                "access": "rw",
                "agy_bin": str(agy_rw),
                "prompt": "do rw",
                "model": "gemini-helium-xhigh",
                "agy_mode": "agent",
            },
            "rw",
        )
        git_rw = rd_rw["git"]
        self.assertTrue(git_rw["in_git"])
        self.assertEqual(git_rw["base_sha"], base_sha)
        self.assertNotEqual(git_rw["head_sha"], base_sha)
        self.assertEqual(git_rw["commits_added"], 1)
        self.assertIn("added.py", git_rw["actual_files_changed"])
        self.assertIn("wip.txt", git_rw["actual_files_changed"])
        self.assertEqual(git_rw["dirty_files"], ["wip.txt"])

        # Mirror into local DONE.json & report.md via wait_remote_task
        tdir_rw = self._create_task(
            "t-att-rw",
            "remote:cloud-1:t-att-rw",
            title="Remote RW Attestation",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rem-rw"},
        )
        meta_rw = swarmer.read_json(tdir_rw / "meta.json")
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            return_value={"done": True, "running": False, "remote_done": rd_rw, "log_tail": ""},
        ):
            rc, report = swarmer_remote.wait_remote_task(
                meta_rw, {"ssh": "build-host"}, tdir_rw, poll=1, timeout=10
            )
        self.assertEqual(rc, 0)
        done_rw = swarmer.read_json(tdir_rw / "DONE.json")
        self.assertEqual(done_rw["files_changed"], ["added.py", "wip.txt"])
        self.assertTrue(done_rw["attestation"]["in_git"])
        self.assertEqual(done_rw["attestation"]["base_sha"], base_sha)
        self.assertEqual(done_rw["attestation"]["commits_added"], 1)
        self.assertTrue(done_rw["attestation"]["dirty_tree"])
        self.assertIn(
            f"Attestation: git={base_sha[:12]}..{git_rw['head_sha'][:12]} (+1 commits) | dirty=yes (1)",
            report,
        )
        self.assertIn("### Files Changed (git-verified)", report)

        # 2. ro repo with pre-existing dirty file excludes pre-existing dirty file
        ro_repo = self.root / "ro_repo"
        _init_git_repo(ro_repo)
        (ro_repo / "preexisting.txt").write_text("already dirty\n", encoding="utf-8")
        agy_ro = self._make_fake_agy(
            f"""
import json
from pathlib import Path
repo = Path({str(ro_repo)!r})
(repo / "new_ro_leak.txt").write_text("leak\\n", encoding="utf-8")
print(json.dumps({{"conversation_id": "rem-c2", "result": "ro check"}}))
"""
        )
        rd_ro = self._run_wrapper(
            {
                "remote_cwd": str(ro_repo),
                "remote_git_repo": "",
                "access": "ro",
                "agy_bin": str(agy_ro),
                "prompt": "do ro",
                "model": "gemini-helium-xhigh",
                "agy_mode": "agent",
            },
            "ro",
        )
        self.assertTrue(rd_ro["git"]["in_git"])
        self.assertEqual(rd_ro["git"]["actual_files_changed"], ["new_ro_leak.txt"])
        self.assertIn("preexisting.txt", rd_ro["git"]["dirty_files"])

        # 3. Non-git directory falls back gracefully
        non_git = self.root / "plain_dir"
        non_git.mkdir()
        agy_ng = self._make_fake_agy(
            'import json\nprint(json.dumps({"conversation_id": "rem-c3", "result": "plain ok"}))\n'
        )
        rd_ng = self._run_wrapper(
            {
                "remote_cwd": str(non_git),
                "remote_git_repo": "",
                "access": "rw",
                "agy_bin": str(agy_ng),
                "prompt": "plain",
                "model": "gemini-helium-xhigh",
                "agy_mode": "agent",
            },
            "nongit",
        )
        self.assertFalse(rd_ng["git"]["in_git"])
        self.assertEqual(rd_ng["git"]["commits_added"], 0)
        self.assertEqual(rd_ng["git"]["actual_files_changed"], [])
        tdir_ng = self._create_task(
            "t-att-ng",
            "remote:cloud-1:t-att-ng",
            title="Remote Non-Git",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rem-ng"},
        )
        meta_ng = swarmer.read_json(tdir_ng / "meta.json")
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            return_value={"done": True, "running": False, "remote_done": rd_ng, "log_tail": ""},
        ):
            rc_ng, rep_ng = swarmer_remote.wait_remote_task(
                meta_ng, {"ssh": "build-host"}, tdir_ng, poll=1, timeout=10
            )
        self.assertEqual(rc_ng, 0)
        self.assertFalse(swarmer.read_json(tdir_ng / "DONE.json")["attestation"]["in_git"])
        self.assertIn("Attestation: git=none | dirty=n/a", rep_ng)

    def test_targets_sync_and_backward_compat(self) -> None:
        exec_file = self.workspace / "bin" / "run.sh"
        exec_file.parent.mkdir(parents=True)
        exec_file.write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
        exec_file.chmod(0o755)
        data_file = self.workspace / "cfg.json"
        data_file.write_text('{"k": "v"}\n', encoding="utf-8")
        data_file.chmod(0o644)

        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "targets": {
                        "cloud-1": {
                            "ssh": "build-host",
                            "remote_cwd": str(self.remote_dir),
                            "sync_files": ["bin/run.sh", "cfg.json"],
                        },
                        "sync": {
                            "ssh": "sync-host",
                            "remote_cwd": str(self.remote_dir),
                            "sync_files": ["cfg.json"],
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        # Bridge _ssh_python directly to real probe/sync scripts on self.remote_dir
        def local_ssh(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            return self._run_remote_script(script, payload)

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=local_ssh):
            # Backward compat: targets, targets --target, targets --cwd X --target Y, targets --target sync
            rc_t0, out_t0, err_t0 = _run_cli(["targets", "--cwd", str(self.workspace)])
            self.assertEqual(rc_t0, 0, msg=err_t0)
            self.assertEqual(json.loads(out_t0)["targets_count"], 2)

            rc_t1, out_t1, err_t1 = _run_cli(
                ["targets", "--cwd", str(self.workspace), "--target", "cloud-1"]
            )
            self.assertEqual(rc_t1, 0, msg=err_t1)
            self.assertEqual(json.loads(out_t1)["targets"][0]["target"], "cloud-1")

            rc_ts, out_ts, err_ts = _run_cli(
                ["targets", "--target", "sync", "--cwd", str(self.workspace)]
            )
            self.assertEqual(rc_ts, 0, msg=err_ts)
            self.assertEqual(json.loads(out_ts)["targets"][0]["target"], "sync")

            # --dry-run reports would_sync without writing remotely
            rc_dry, out_dry, err_dry = _run_cli(
                ["targets", "sync", "cloud-1", "--dry-run", "--cwd", str(self.workspace)]
            )
            self.assertEqual(rc_dry, 0, msg=err_dry)
            dry = json.loads(out_dry)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["target"], "cloud-1")
            self.assertEqual(sorted(dry["would_sync"]), ["bin/run.sh", "cfg.json"])
            self.assertEqual(dry["synced"], [])
            self.assertFalse((self.remote_dir / "bin" / "run.sh").exists())

            # --cwd before `sync` also works cleanly
            rc_cwd_pre, out_cwd_pre, _ = _run_cli(
                ["targets", "--cwd", str(self.workspace), "sync", "cloud-1", "--dry-run"]
            )
            self.assertEqual(rc_cwd_pre, 0)
            self.assertEqual(len(json.loads(out_cwd_pre)["would_sync"]), 2)

            # Actual sync: atomic push + exec mode preservation + SHA-256 verification
            rc_sy, out_sy, err_sy = _run_cli(
                ["targets", "sync", "cloud-1", "--cwd", str(self.workspace)]
            )
            self.assertEqual(rc_sy, 0, msg=err_sy)
            sy = json.loads(out_sy)
            self.assertTrue(sy["ok"])
            self.assertEqual(sorted(sy["synced"]), ["bin/run.sh", "cfg.json"])
            rem_exec = self.remote_dir / "bin" / "run.sh"
            rem_cfg = self.remote_dir / "cfg.json"
            self.assertEqual(rem_exec.read_bytes(), exec_file.read_bytes())
            self.assertEqual(rem_cfg.read_bytes(), data_file.read_bytes())
            self.assertEqual(rem_exec.stat().st_mode & 0o777, 0o755)
            self.assertEqual(rem_cfg.stat().st_mode & 0o777, 0o644)

            # Re-running sync reports in_sync
            rc_sy2, out_sy2, _ = _run_cli(
                ["targets", "sync", "cloud-1", "--cwd", str(self.workspace)]
            )
            self.assertEqual(rc_sy2, 0)
            sy2 = json.loads(out_sy2)
            self.assertEqual(sy2["synced"], [])
            self.assertEqual(sorted(sy2["in_sync"]), ["bin/run.sh", "cfg.json"])

            # Missing local file -> exit 1
            rc_ms, out_ms, _ = _run_cli(
                [
                    "targets",
                    "sync",
                    "cloud-1",
                    "--files",
                    "cfg.json,missing.txt",
                    "--cwd",
                    str(self.workspace),
                ]
            )
            self.assertEqual(rc_ms, 1)
            ms = json.loads(out_ms)
            self.assertFalse(ms["ok"])
            self.assertEqual(ms["missing_local"], ["missing.txt"])

        # Path traversal rejection: invalid paths never reach _ssh_python
        outside_secret = self.root / "outside.txt"
        outside_secret.write_text("secret\n", encoding="utf-8")
        symlink_escape = self.workspace / "escape.txt"
        symlink_escape.symlink_to(outside_secret)
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            side_effect=AssertionError("invalid paths must never invoke SSH"),
        ):
            rc_trav, out_trav, _ = _run_cli(
                [
                    "targets",
                    "sync",
                    "cloud-1",
                    "--files",
                    "../outside.txt,/etc/passwd,escape.txt",
                    "--cwd",
                    str(self.workspace),
                ]
            )
        self.assertEqual(rc_trav, 1)
        trav = json.loads(out_trav)
        self.assertFalse(trav["ok"])
        self.assertEqual(len(trav["errors"]), 3)

    def test_pull_artifacts_wait_auto_pull_and_no_pull(self) -> None:
        # Prepare remote artifacts (regular, exec, oversized, directory, symlink escape)
        (self.remote_dir / "reports").mkdir(parents=True)
        rep_bin = self.remote_dir / "reports" / "summary.txt"
        rep_bin.write_text("remote summary payload\n", encoding="utf-8")
        rep_bin.chmod(0o644)
        rep_exec = self.remote_dir / "reports" / "helper.sh"
        rep_exec.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        rep_exec.chmod(0o755)
        big_file = self.remote_dir / "reports" / "big.bin"
        big_file.write_bytes(b"x" * 2048)
        sub_dir = self.remote_dir / "reports" / "adir"
        sub_dir.mkdir()
        outside = self.root / "rem_outside.txt"
        outside.write_text("nope\n", encoding="utf-8")
        rem_sym = self.remote_dir / "reports" / "sym.txt"
        rem_sym.symlink_to(outside)

        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "targets": {
                        "cloud-1": {
                            "ssh": "build-host",
                            "remote_cwd": str(self.remote_dir),
                            "pull_artifacts": ["reports/summary.txt", "reports/helper.sh"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        def ssh_pull_dispatch(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            if "artifacts" in payload:
                return self._run_remote_script(script, payload)
            return {
                "done": True,
                "running": False,
                "remote_done": {
                    "returncode": 0,
                    "status": "ok",
                    "summary": "Remote artifacts ready",
                    "elapsed_seconds": 2.0,
                },
                "log_tail": "",
            }

        # 1. wait --no-pull opts out of auto-pull
        tdir_np = self._create_task(
            "t-pull-no",
            "remote:cloud-1:t-pull-no",
            title="No pull task",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rnp"},
        )
        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=ssh_pull_dispatch):
            rc_np, _, err_np = _run_cli(["wait", "t-pull-no", "--poll", "1", "--no-pull"])
        self.assertEqual(rc_np, 0, msg=err_np)
        self.assertFalse((self.workspace / "reports" / "summary.txt").exists())
        self.assertNotIn("pulled_artifacts", swarmer.read_json(tdir_np / "DONE.json"))

        # 2. Single wait auto-pulls artifacts, preserves modes, and records report.md / DONE.json
        tdir_yes = self._create_task(
            "t-pull-yes",
            "remote:cloud-1:t-pull-yes",
            title="Auto pull task",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/ryes"},
        )
        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=ssh_pull_dispatch):
            rc_y, out_y, err_y = _run_cli(["wait", "t-pull-yes", "--poll", "1"])
        self.assertEqual(rc_y, 0, msg=err_y)
        self.assertEqual((self.workspace / "reports" / "summary.txt").read_bytes(), rep_bin.read_bytes())
        self.assertEqual((self.workspace / "reports" / "helper.sh").stat().st_mode & 0o777, 0o755)
        done_y = swarmer.read_json(tdir_yes / "DONE.json")
        self.assertTrue(done_y["pulled_artifacts"]["ok"])
        self.assertEqual(len(done_y["pulled_artifacts"]["pulled"]), 2)
        self.assertIn("### Pulled Artifacts", out_y)

        # 3. Direct pull_remote_artifacts: path traversal, remote symlink escape, oversized, missing, dir
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            side_effect=lambda h, s, p, timeout=15: self._run_remote_script(s, p),
        ):
            res_p = swarmer_remote.pull_remote_artifacts(
                {"ssh": "build-host", "remote_cwd": str(self.remote_dir)},
                self.workspace,
                [
                    "reports/big.bin",
                    "reports/missing.bin",
                    "reports/adir",
                    "reports/sym.txt",
                    "../rem_outside.txt",
                    "/etc/hosts",
                ],
                max_bytes=512,
            )
        self.assertFalse(res_p["ok"])
        skipped_reasons = {x["file"]: x["reason"] for x in res_p["skipped"]}
        self.assertIn("exceeds max_bytes", skipped_reasons["reports/big.bin"])
        self.assertEqual(skipped_reasons["reports/missing.bin"], "missing")
        self.assertEqual(skipped_reasons["reports/adir"], "not_a_regular_file")
        err_files = {x["file"] for x in res_p["errors"]}
        self.assertIn("reports/sym.txt", err_files)
        self.assertIn("../rem_outside.txt", err_files)
        self.assertIn("/etc/hosts", err_files)
        self.assertFalse((self.workspace / "reports" / "big.bin").exists())

        # 4. Multi-task wait respects --no-pull as well
        self._create_task(
            "t-mw-np1",
            "remote:cloud-1:t-mw-np1",
            title="Multi no pull 1",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rmnp1"},
        )
        tdir_np2 = self._create_task(
            "t-mw-np2",
            "remote:cloud-1:t-mw-np2",
            title="Multi no pull 2",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rmnp2"},
        )
        (self.workspace / "reports" / "summary.txt").unlink()
        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=ssh_pull_dispatch):
            rc_mnp, _, err_mnp = _run_cli(
                ["wait", "t-mw-np1", "t-mw-np2", "--poll", "1", "--no-pull"]
            )
        self.assertEqual(rc_mnp, 0, msg=err_mnp)
        self.assertFalse((self.workspace / "reports" / "summary.txt").exists())
        self.assertNotIn("pulled_artifacts", swarmer.read_json(tdir_np2 / "DONE.json"))

    def test_live_remote_inspect(self) -> None:
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"targets": {"cloud-1": {"ssh": "build-host", "remote_cwd": str(self.remote_dir)}}}),
            encoding="utf-8",
        )
        tdir = self._create_task(
            "t-ins-rem",
            "remote:cloud-1:t-ins-rem",
            title="Remote inspect",
            execution_target="cloud-1",
            extra_meta={"remote_pid": 9001, "remote_task_dir": "/tmp/rins"},
        )
        with mock.patch.object(
            swarmer,
            "poll_remote_task",
            return_value={"running": True, "done": False, "remote_done": None, "log_tail": "line 1\nline 2"},
        ) as poll_mock:
            rc, out, err = _run_cli(["inspect", "t-ins-rem"])
        self.assertEqual(rc, 0, msg=err)
        poll_mock.assert_called_once()
        data = json.loads(out)
        self.assertTrue(data["live"]["running"])
        self.assertFalse(data["live"]["done"])
        self.assertEqual(data["live"]["log_tail"], "line 1\nline 2")

        # SSH error surfaced cleanly inside live["error"]
        with mock.patch.object(
            swarmer, "poll_remote_task", side_effect=RuntimeError("ssh connection refused")
        ):
            rc_err, out_err, _ = _run_cli(["inspect", "t-ins-rem"])
        self.assertEqual(rc_err, 0)
        self.assertIn("ssh connection refused", json.loads(out_err)["live"]["error"])

        # Finished task skips poll_remote_task
        swarmer.atomic_write_json(tdir / "DONE.json", {"status": "ok"})
        with mock.patch.object(
            swarmer, "poll_remote_task", side_effect=AssertionError("should not poll finished task")
        ):
            rc_done, out_done, _ = _run_cli(["inspect", "t-ins-rem"])
        self.assertEqual(rc_done, 0)
        self.assertEqual(json.loads(out_done)["done"]["status"], "ok")

    def test_bootstrap_digest_markdown_and_json(self) -> None:
        repo = self.workspace
        _init_git_repo(repo)
        (repo / ".swarmer.json").write_text(
            json.dumps({"default_model": "helium-xhigh", "auto_archive": "ok", "auto_archive_keep_last": 5}),
            encoding="utf-8",
        )
        swarmer_common.pin_invariant("proj-wave2", "Never push directly to main")
        for i in range(1, 8):
            swarmer_common.append_memory_entry("proj-wave2", f"- [2027-01-0{i}] Decision number {i}")
        swarmer_common.record_model_cooldown("gemini-helium-xhigh", 240, reason="quota_429")

        # Create 1 active task and 3 completed uncleaned worktrees (1 unmerged branch)
        wt_unmerged = self.root / "wt_unmerged"
        _git(repo, "worktree", "add", "-b", "swarmer/unmerged-br", str(wt_unmerged))
        (wt_unmerged / "u.txt").write_text("unmerged work\n", encoding="utf-8")
        _git(wt_unmerged, "add", "u.txt")
        _git(wt_unmerged, "commit", "-m", "unmerged commit")
        self._create_task(
            "t-bs-fin1",
            "c-bs-fin1",
            title="Unmerged finished",
            created_ts=time.time() - 10,
            extra_meta={
                "git_repo_root": str(repo),
                "worktree_path": str(wt_unmerged),
                "worktree_branch": "swarmer/unmerged-br",
                "base_sha": _git(repo, "rev-parse", "HEAD"),
            },
        )
        swarmer.atomic_write_json(self.state_dir / "tasks" / "t-bs-fin1" / "DONE.json", {"status": "ok"})

        for idx in (2, 3):
            wt_dir = self.root / f"wt_done_{idx}"
            wt_dir.mkdir()
            (wt_dir / "blob.bin").write_bytes(b"a" * 1024)
            tid = f"t-bs-fin{idx}"
            self._create_task(
                tid,
                f"c-bs-fin{idx}",
                title=f"Finished {idx}",
                created_ts=time.time() - (20 * idx),
                extra_meta={"worktree_path": str(wt_dir)},
            )
            swarmer.atomic_write_json(self.state_dir / "tasks" / tid / "DONE.json", {"status": "ok"})

        self._create_task("t-bs-act", "c-bs-act", title="Active task", created_ts=time.time())

        rc_md, out_md, err_md = _run_cli(["bootstrap", "--cwd", str(repo)])
        self.assertEqual(rc_md, 0, msg=err_md)
        lines = out_md.splitlines()
        self.assertLessEqual(len(lines), 45)
        self.assertIn("Never push directly to main", out_md)
        self.assertIn("Decision number 7", out_md)
        self.assertIn("Decision number 3", out_md)
        self.assertNotIn("Decision number 2", out_md)
        self.assertIn("conversation://c-bs-act", out_md)
        self.assertIn("conversation://c-bs-fin1", out_md)
        self.assertIn("unmerged: `swarmer/unmerged-br`", out_md)
        self.assertIn("gemini-helium-xhigh", out_md)
        self.assertIn("WARN", out_md)

        rc_js, out_js, err_js = _run_cli(["bootstrap", "--json", "--limit", "3", "--cwd", str(repo)])
        self.assertEqual(rc_js, 0, msg=err_js)
        js = json.loads(out_js)
        self.assertEqual(len(js["memory_entries"]), 3)
        self.assertEqual(len(js["recent_tasks"]), 3)
        self.assertEqual(js["effective_config"]["default_model"], "gemini-helium-xhigh")
        self.assertEqual(js["worktree_hygiene"]["uncleaned_count"], 3)
        self.assertIsNotNone(js["worktree_hygiene"]["warning"])

    def test_init_detection_dry_run_force_and_gate(self) -> None:
        # 1. Single nested git repo with unittest files
        outer_one = self.root / "outer_one"
        inner_one = outer_one / "app"
        _init_git_repo(inner_one)
        (inner_one / "tests").mkdir()
        (inner_one / "tests" / "test_app.py").write_text("import unittest\n", encoding="utf-8")

        rc_dry, out_dry, err_dry = _run_cli(["init", "--dry-run", "--cwd", str(outer_one)])
        self.assertEqual(rc_dry, 0, msg=err_dry)
        dry = json.loads(out_dry)
        self.assertEqual(dry["git_repo"], "app")
        self.assertEqual(dry["detected_test_cmd"], "python3 -m unittest discover -s tests -v")
        self.assertNotIn("complete_gate_cmd", dry["config"])
        self.assertFalse((outer_one / ".swarmer.json").exists())

        rc_w, out_w, err_w = _run_cli(["init", "--with-gate", "--cwd", str(outer_one)])
        self.assertEqual(rc_w, 0, msg=err_w)
        wrote = json.loads(out_w)
        self.assertTrue(wrote["written"])
        cfg_file = outer_one / ".swarmer.json"
        self.assertTrue(cfg_file.exists())
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["git_repo"], "app")
        self.assertEqual(saved["complete_gate_cmd"], "python3 -m unittest discover -s tests -v")

        # Refuse overwrite without --force -> exit 2
        rc_ref, out_ref, _ = _run_cli(["init", "--cwd", str(outer_one)])
        self.assertEqual(rc_ref, 2)
        self.assertEqual(json.loads(out_ref)["exit_code"], 2)

        # --force overwrites -> exit 0
        rc_frc, out_frc, _ = _run_cli(["init", "--force", "--cwd", str(outer_one)])
        self.assertEqual(rc_frc, 0)
        self.assertTrue(json.loads(out_frc)["overwritten"])
        self.assertNotIn("complete_gate_cmd", json.loads(cfg_file.read_text(encoding="utf-8")))

        # 2. Multiple nested git repos -> candidates listed, git_repo not guessed
        outer_multi = self.root / "outer_multi"
        _init_git_repo(outer_multi / "svc_a")
        _init_git_repo(outer_multi / "svc_b")
        rc_m, out_m, _ = _run_cli(["init", "--dry-run", "--cwd", str(outer_multi)])
        self.assertEqual(rc_m, 0)
        multi = json.loads(out_m)
        self.assertIsNone(multi["git_repo"])
        self.assertEqual(multi["git_repo_candidates"], ["svc_a", "svc_b"])

        # 3. Other ecosystem test detectors (pytest, cargo, npm, go)
        for dirname, marker, expected_cmd in (
            ("py_dir", "pytest.ini", "pytest"),
            ("rs_dir", "Cargo.toml", "cargo test"),
            ("js_dir", "package.json", "npm test"),
            ("go_dir", "go.mod", "go test ./..."),
        ):
            d = self.root / dirname
            _init_git_repo(d)
            (d / marker).write_text("{}\n" if marker.endswith(".json") else "", encoding="utf-8")
            rc_e, out_e, _ = _run_cli(["init", "--dry-run", "--with-gate", "--cwd", str(d)])
            self.assertEqual(rc_e, 0)
            self.assertEqual(json.loads(out_e)["detected_test_cmd"], expected_cmd)

    def test_doctor_healthy_skipped_broken_hygiene_and_all_targets(self) -> None:
        # 1. Healthy outside Antigravity/CI: agy_validate and conversation_rpc skipped
        clean_env = {
            k: v for k, v in os.environ.items() if k not in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with mock.patch("swarmer_ops.shutil.which", side_effect=lambda name: None if name == "agy" else "/usr/bin/git"):
                rc_d, out_d, err_d = _run_cli(["doctor", "--cwd", str(self.workspace)])
        self.assertEqual(rc_d, 0, msg=err_d)
        doc = json.loads(out_d)
        self.assertTrue(doc["healthy"])
        checks = {c["name"]: c for c in doc["checks"]}
        self.assertEqual(checks["agy_validate"]["status"], "skipped")
        self.assertEqual(checks["conversation_rpc"]["status"], "skipped")

        # 2. Broken/missing plugin files -> healthy False, exit 1
        broken_plugin = self.root / "broken_plugin"
        broken_plugin.mkdir()
        res_bad = swarmer.run_doctor(broken_plugin, cwd=self.workspace)
        self.assertFalse(res_bad["healthy"])
        self.assertEqual(res_bad["exit_code"], 1)

        # 3. Worktree hygiene warning when >= 3 uncleaned worktrees (still healthy!)
        for idx in range(3):
            wt = self.root / f"hyg_wt_{idx}"
            wt.mkdir()
            (wt / "f.bin").write_bytes(b"z" * 2048)
            tid = f"t-doc-wt-{idx}"
            self._create_task(tid, f"c-doc-wt-{idx}", extra_meta={"worktree_path": str(wt)})
            swarmer.atomic_write_json(self.state_dir / "tasks" / tid / "DONE.json", {"status": "ok"})

        with mock.patch.dict(os.environ, clean_env, clear=True):
            rc_h, out_h, _ = _run_cli(["doctor", "--cwd", str(self.workspace)])
        self.assertEqual(rc_h, 0)
        doc_h = json.loads(out_h)
        self.assertTrue(doc_h["healthy"])
        checks_h = {c["name"]: c for c in doc_h["checks"]}
        self.assertEqual(checks_h["worktree_hygiene"]["status"], "warn")
        self.assertTrue(doc_h["warnings"])

        # 4. --all-targets probes configured targets via probe_target
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"targets": {"cloud-1": {"ssh": "build-host", "remote_cwd": "~/proj"}}}),
            encoding="utf-8",
        )
        fake_probe = {
            "target": "cloud-1",
            "reachable": True,
            "preflight_ok": True,
            "drifted_files": ["a.py"],
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with mock.patch.object(swarmer, "probe_target", return_value=fake_probe) as p_mock:
                rc_at, out_at, _ = _run_cli(["doctor", "--all-targets", "--cwd", str(self.workspace)])
        self.assertEqual(rc_at, 0)
        p_mock.assert_called_once()
        checks_at = {c["name"]: c for c in json.loads(out_at)["checks"]}
        self.assertEqual(checks_at["remote_targets"]["status"], "warn")
        self.assertIn("a.py", checks_at["remote_targets"]["detail"])

    def test_stats_filters_telemetry_and_status_hygiene(self) -> None:
        now = time.time()
        # Recent tasks in proj-wave2
        t1 = self._create_task("t-st-1", "c-st-1", mode="swarm", model="gemini-helium-xhigh", created_ts=now - 60)
        swarmer.atomic_write_json(
            t1 / "DONE.json",
            {
                "status": "ok",
                "elapsed_seconds": 10.0,
                "tokens": {
                    "total_input_tokens": 100,
                    "total_cache_read_tokens": 500,
                    "total_output_tokens": 50,
                    "total_compactions": 1,
                    "max_context_tokens": 12000,
                },
            },
        )
        t2 = self._create_task(
            "t-st-2",
            "c-st-2",
            mode="single",
            model="gemini-4-neon-xhigh",
            execution_target="cloud-1",
            created_ts=now - 120,
        )
        swarmer.atomic_write_json(
            t2 / "DONE.json",
            {
                "status": "partial",
                "duration_seconds": 20.0,
                "tokens": {
                    "total_input_tokens": 200,
                    "total_cache_read_tokens": 300,
                    "total_output_tokens": 80,
                    "total_compactions": 2,
                    "max_context_tokens": 18000,
                },
            },
        )
        t3 = self._create_task("t-st-3", "c-st-3", mode="single", created_ts=now - 180)
        swarmer.atomic_write_json(
            t3 / "STOPPED.json",
            {"error_class": "quota_429", "elapsed_seconds": 60.0},
        )
        self._create_task("t-st-4", "c-st-4", mode="single", created_ts=now - 30)

        # Old task (> 30 days) in proj-wave2
        t_old = self._create_task("t-st-old", "c-st-old", mode="swarm", created_ts=now - 40 * 86400)
        swarmer.atomic_write_json(t_old / "DONE.json", {"status": "ok", "elapsed_seconds": 30.0})

        # Other project task
        t_other = self._create_task(
            "t-st-other",
            "c-st-other",
            project_key="proj-other",
            project_id="proj-other",
            created_ts=now - 15,
        )
        swarmer.atomic_write_json(t_other / "DONE.json", {"status": "ok", "elapsed_seconds": 5.0})

        # Add 3 uncleaned completed worktrees for hygiene check
        for idx, tid in enumerate(("t-st-1", "t-st-2", "t-st-3")):
            wt = self.root / f"st_wt_{idx}"
            wt.mkdir()
            (wt / "d.bin").write_bytes(b"q" * 1024)
            m = swarmer.read_json(self.state_dir / "tasks" / tid / "meta.json")
            m["worktree_path"] = str(wt)
            swarmer.atomic_write_json(self.state_dir / "tasks" / tid / "meta.json", m)

        # All-time project stats
        rc, out, err = _run_cli(["stats", "--cwd", str(self.workspace)])
        self.assertEqual(rc, 0, msg=err)
        st = json.loads(out)
        self.assertEqual(st["total"], 5)
        self.assertEqual(st["done_ok"], 2)
        self.assertEqual(st["done_partial"], 1)
        self.assertEqual(st["stopped"], 1)
        self.assertEqual(st["running"], 1)
        self.assertEqual(st["finished"], 4)
        self.assertEqual(st["success_rate_pct"], 50.0)
        self.assertEqual(st["by_error_class"], {"quota_429": 1})
        self.assertEqual(st["by_target"]["cloud-1"], 1)
        self.assertEqual(st["duration_seconds"]["avg"], 30.0)
        self.assertEqual(st["duration_seconds"]["median"], 25.0)
        self.assertEqual(st["duration_seconds"]["max"], 60.0)
        self.assertEqual(st["total_input_tokens"], 300)
        self.assertEqual(st["total_cache_read_tokens"], 800)
        self.assertEqual(st["total_output_tokens"], 130)
        self.assertEqual(st["total_compactions"], 3)
        self.assertEqual(st["max_peak_context_tokens"], 18000)
        self.assertEqual(st["worktree_hygiene"]["uncleaned_count"], 3)
        self.assertIsNotNone(st["worktree_hygiene"]["warning"])

        # --days 7 excludes t-st-old
        rc_7, out_7, _ = _run_cli(["stats", "--days", "7", "--cwd", str(self.workspace)])
        self.assertEqual(rc_7, 0)
        self.assertEqual(json.loads(out_7)["total"], 4)

        # --all-projects includes proj-other
        rc_ap, out_ap, _ = _run_cli(["stats", "--all-projects", "--cwd", str(self.workspace)])
        self.assertEqual(rc_ap, 0)
        self.assertEqual(json.loads(out_ap)["total"], 6)

        # status attaches lightweight worktree_hygiene
        with mock.patch.object(
            swarmer,
            "conversation_rpc",
            return_value={"state": {"runState": "RUN_STATE_RUNNING"}, "conversations": []},
        ):
            rc_s, out_s, err_s = _run_cli(["status", "--cwd", str(self.workspace)])
        self.assertEqual(rc_s, 0, msg=err_s)
        hyg = json.loads(out_s)["worktree_hygiene"]
        self.assertEqual(set(hyg.keys()), {"uncleaned_count", "uncleaned_mb", "warning"})
        self.assertEqual(hyg["uncleaned_count"], 3)
        self.assertIsNotNone(hyg["warning"])

    def test_ci_workflow_and_plugin_manifest_v13(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        plugin = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], "1.7.0")
        self.assertEqual(plugin["author"], "TON14")
        self.assertIsInstance(plugin["suggestedPrompts"], list)
        self.assertEqual(len(plugin["suggestedPrompts"]), 3)
        for prompt in plugin["suggestedPrompts"]:
            self.assertIsInstance(prompt, str)
            self.assertTrue(prompt.strip())

        ci_text = (repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("\t", ci_text)
        for token in (
            "on:",
            "push:",
            "pull_request:",
            "permissions:",
            "contents: read",
            "jobs:",
            "fail-fast: false",
            "include:",
            "ubuntu-latest",
            "macos-latest",
            "actions/checkout@v6",
            "actions/setup-python@v6",
            '"3.10"',
            '"3.12"',
            '"3.13"',
            "python3 -m py_compile scripts/*.py tests/*.py",
            "Static plugin bundle validation",
            "Privacy & leak guard",
            "python3 -m unittest discover -s tests -v",
            "python3 scripts/swarmer.py doctor --cwd .",
            "CLI, template & live MCP stdio smoke tests",
            "template list",
            "fanout-integrate",
            "init --dry-run",
            "swarmer_mcp.py",
            "ui://swarmer/dashboard.html",
            "text/html;profile=mcp-app",
            "stdlib_module_names",
            'expected_version = json.loads(pathlib.Path("plugin.json").read_text(encoding="utf-8"))["version"]',
            'assert init_res["serverInfo"]["version"] == expected_version',
        ):
            self.assertIn(token, ci_text)
        self.assertNotIn('init_res["serverInfo"]["version"] == "1.6.0"', ci_text)

        # Verify help exits cleanly for both `targets` and `targets sync`
        for help_argv in (["targets", "--help"], ["targets", "sync", "--help"]):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    swarmer.main(help_argv)
            self.assertEqual(ctx.exception.code, 0)

    def test_wave2_verifier_regressions(self) -> None:
        # (a) Remote cancel race on rc==0 (wait_remote_task & _poll_remote_once) + _ssh_python option injection
        tdir_wrc = self._create_task(
            "t-wrc-mid",
            "remote:cloud-1:t-wrc-mid",
            title="Mid-poll cancel rc=0",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rwrc1"},
        )
        meta_wrc = swarmer.read_json(tdir_wrc / "meta.json")

        def cancel_during_poll(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            swarmer.atomic_write_json(
                tdir_wrc / "STOPPED.json",
                {"task_id": "t-wrc-mid", "reason": "user_cancelled", "error_class": "cancelled"},
            )
            return {
                "done": True,
                "running": False,
                "remote_done": {"returncode": 0, "status": "ok", "summary": "done"},
                "log_tail": "",
            }

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=cancel_during_poll):
            with mock.patch.object(
                swarmer_remote,
                "finalize_remote_done",
                side_effect=AssertionError("must not finalize after mid-poll cancel"),
            ):
                rc_wrc, msg_wrc = swarmer_remote.wait_remote_task(
                    meta_wrc,
                    {"ssh": "build-host", "pull_artifacts": ["a.txt"]},
                    tdir_wrc,
                    poll=1,
                    timeout=5,
                )
        self.assertEqual(rc_wrc, 4)
        self.assertIn("cancelled", msg_wrc)
        self.assertFalse((tdir_wrc / "DONE.json").exists())
        self.assertEqual(swarmer.read_json(tdir_wrc / "STOPPED.json")["error_class"], "cancelled")

        # Cancel arriving during finalize_remote_done in both wait_remote_task and _poll_remote_once
        tdir_wrc2 = self._create_task(
            "t-wrc-fin",
            "remote:cloud-1:t-wrc-fin",
            title="Finalize cancel rc=0",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rwrc2"},
        )
        meta_wrc2 = swarmer.read_json(tdir_wrc2 / "meta.json")

        def cancel_in_finalize(*args, **kwargs):
            swarmer.atomic_write_json(
                tdir_wrc2 / "STOPPED.json",
                {"task_id": "t-wrc-fin", "reason": "user_cancelled", "error_class": "cancelled"},
            )
            return {"status": "ok"}, "ok\n"

        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            return_value={
                "done": True,
                "running": False,
                "remote_done": {"returncode": 0, "status": "ok", "summary": "done"},
                "log_tail": "",
            },
        ):
            with mock.patch.object(swarmer_remote, "finalize_remote_done", side_effect=cancel_in_finalize):
                rc_wrc2, msg_wrc2 = swarmer_remote.wait_remote_task(
                    meta_wrc2, {"ssh": "build-host"}, tdir_wrc2, poll=1, timeout=5
                )
        self.assertEqual(rc_wrc2, 4)
        self.assertIn("cancelled", msg_wrc2)
        self.assertFalse((tdir_wrc2 / "DONE.json").exists())

        tdir_pro = self._create_task(
            "t-pro-fin",
            "remote:cloud-1:t-pro-fin",
            title="Multi-poll finalize cancel rc=0",
            execution_target="cloud-1",
            extra_meta={"remote_task_dir": "/tmp/rpro"},
        )
        meta_pro = swarmer.read_json(tdir_pro / "meta.json")

        def cancel_in_pro_finalize(*args, **kwargs):
            swarmer.atomic_write_json(
                tdir_pro / "STOPPED.json",
                {"task_id": "t-pro-fin", "reason": "user_cancelled", "error_class": "cancelled"},
            )
            return {"status": "ok"}, "ok\n"

        with mock.patch.object(
            swarmer,
            "poll_remote_task",
            return_value={
                "done": True,
                "running": False,
                "remote_done": {"returncode": 0, "status": "ok", "summary": "done"},
                "log_tail": "",
            },
        ):
            with mock.patch.object(swarmer, "finalize_remote_done", side_effect=cancel_in_pro_finalize):
                rc_pro, msg_pro = swarmer._poll_remote_once(tdir_pro, meta_pro, {"ssh": "build-host"})
        self.assertEqual(rc_pro, 4)
        self.assertIn("cancelled", msg_pro)
        self.assertFalse((tdir_pro / "DONE.json").exists())

        # _ssh_python rejects leading-dash and whitespace hosts, and inserts "--" before ssh_host
        with mock.patch("subprocess.run") as run_mock:
            for bad_host in ("-oProxyCommand=id", "host name", "-bad"):
                with self.assertRaises((ValueError, RuntimeError)):
                    swarmer_remote._ssh_python(bad_host, "print('{}')", {})
            run_mock.assert_not_called()
            run_mock.return_value = mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
            self.assertEqual(swarmer_remote._ssh_python("build-host", "print('{}')", {}), {"ok": True})
            ssh_cmd = run_mock.call_args[0][0]
            self.assertIn("--", ssh_cmd)
            self.assertEqual(ssh_cmd[ssh_cmd.index("--") + 1], "build-host")

        # (b) Remote symlink escape on sync, local symlink escape on pull, validate_safe_rel_path edge cases
        for bad_rel in ("", "   ", "a\\b", "a\x00b", "C:foo", ".", "dir/", "../x", "/abs"):
            with self.assertRaises(ValueError, msg=f"should reject {bad_rel!r}"):
                swarmer_remote.validate_safe_rel_path(bad_rel)

        local_src = self.workspace / "payload.txt"
        local_src.write_text("new content\n", encoding="utf-8")
        rem_outside = self.root / "rem_sync_outside.txt"
        rem_outside.write_text("preserve me\n", encoding="utf-8")
        (self.remote_dir / "payload.txt").symlink_to(rem_outside)
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            side_effect=lambda h, s, p, timeout=15: self._run_remote_script(s, p),
        ):
            sync_esc = swarmer_remote.sync_target_files(
                {"ssh": "build-host", "remote_cwd": str(self.remote_dir)},
                self.workspace,
                files=["payload.txt"],
                target_name="cloud-1",
            )
        self.assertFalse(sync_esc["ok"])
        self.assertTrue(sync_esc["errors"])
        self.assertEqual(rem_outside.read_text(encoding="utf-8"), "preserve me\n")

        rem_good = self.remote_dir / "art.txt"
        rem_good.write_text("remote art\n", encoding="utf-8")
        loc_outside = self.root / "loc_pull_outside.txt"
        loc_outside.write_text("keep local\n", encoding="utf-8")
        (self.workspace / "art.txt").symlink_to(loc_outside)
        with mock.patch.object(
            swarmer_remote,
            "_ssh_python",
            side_effect=lambda h, s, p, timeout=15: self._run_remote_script(s, p),
        ):
            pull_esc = swarmer_remote.pull_remote_artifacts(
                {"ssh": "build-host", "remote_cwd": str(self.remote_dir)},
                self.workspace,
                ["art.txt"],
            )
        self.assertFalse(pull_esc["ok"])
        self.assertTrue(pull_esc["errors"])
        self.assertEqual(loc_outside.read_text(encoding="utf-8"), "keep local\n")

        # (c) Non-empty remote_git_repo (nested remote git repo) in _REMOTE_WRAPPER_CODE
        nested_parent = self.root / "rem_parent_nongit"
        nested_svc = nested_parent / "nested_svc"
        nested_base = _init_git_repo(nested_svc)
        agy_nested = self._make_fake_agy(
            f"""
import json, subprocess
from pathlib import Path
repo = Path({str(nested_svc)!r})
(repo / "svc.py").write_text("ok = True\\n", encoding="utf-8")
subprocess.run(["git", "-C", str(repo), "add", "svc.py"], check=True)
subprocess.run(["git", "-C", str(repo), "commit", "-m", "add svc.py"], check=True, capture_output=True)
print(json.dumps({{"conversation_id": "rem-nested", "result": "nested committed"}}))
"""
        )
        rd_nested = self._run_wrapper(
            {
                "remote_cwd": str(nested_parent),
                "remote_git_repo": "nested_svc",
                "access": "rw",
                "agy_bin": str(agy_nested),
                "prompt": "nested",
                "model": "gemini-helium-xhigh",
                "agy_mode": "agent",
            },
            "nested",
        )
        self.assertTrue(rd_nested["git"]["in_git"])
        self.assertEqual(rd_nested["git"]["base_sha"], nested_base)
        self.assertEqual(rd_nested["git"]["commits_added"], 1)
        self.assertEqual(rd_nested["git"]["actual_files_changed"], ["svc.py"])

        # (d) collect_worktree_hygiene dedup, active reuse skip, and mb_threshold warning
        hyg_tasks = self.root / "hyg_tasks"
        hyg_tasks.mkdir()
        wt_shared = self.root / "wt_shared"
        wt_shared.mkdir()
        (wt_shared / "data.bin").write_bytes(b"b" * (1024 * 1024))
        for tid, ts, marker in (("t-h1", 10.0, "STOPPED.json"), ("t-h2", 20.0, "DONE.json")):
            td = hyg_tasks / tid
            td.mkdir()
            swarmer.atomic_write_json(
                td / "meta.json",
                {"task_id": tid, "project_key": "p-hyg", "worktree_path": str(wt_shared), "created_ts": ts},
            )
            swarmer.atomic_write_json(td / marker, {"status": "ok"})
        # Deduped to 1 worktree (1.0 MB, not 2.0 MB), and mb_threshold triggers warning
        hyg_dup = swarmer_git.collect_worktree_hygiene(
            tasks_root=hyg_tasks, project_key_filter="p-hyg", mb_threshold=0.5
        )
        self.assertEqual(hyg_dup["uncleaned_count"], 1)
        self.assertEqual(hyg_dup["uncleaned_mb"], 1.0)
        self.assertEqual(hyg_dup["worktrees"][0]["task_id"], "t-h2")
        self.assertIsNotNone(hyg_dup["warning"])
        # Active reused task pointing to same worktree skips it completely
        td_act = hyg_tasks / "t-h3-active"
        td_act.mkdir()
        swarmer.atomic_write_json(
            td_act / "meta.json",
            {"task_id": "t-h3-active", "project_key": "p-hyg", "worktree_path": str(wt_shared), "created_ts": 30.0},
        )
        hyg_act = swarmer_git.collect_worktree_hygiene(tasks_root=hyg_tasks, project_key_filter="p-hyg")
        self.assertEqual(hyg_act["uncleaned_count"], 0)
        self.assertIsNone(hyg_act["warning"])

        # (e) init test detection via pyproject.toml (with/without pytest hint, fallback to unittest/None)
        pp_yes = self.root / "pp_yes"
        _init_git_repo(pp_yes)
        (pp_yes / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
        rc_py, out_py, _ = _run_cli(["init", "--dry-run", "--cwd", str(pp_yes)])
        self.assertEqual(rc_py, 0)
        self.assertEqual(json.loads(out_py)["detected_test_cmd"], "pytest")

        pp_no = self.root / "pp_no"
        _init_git_repo(pp_no)
        (pp_no / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
        rc_pn, out_pn, _ = _run_cli(["init", "--dry-run", "--cwd", str(pp_no)])
        self.assertEqual(rc_pn, 0)
        self.assertIsNone(json.loads(out_pn)["detected_test_cmd"])

        pp_ut = self.root / "pp_ut"
        _init_git_repo(pp_ut)
        (pp_ut / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
        (pp_ut / "tests").mkdir()
        (pp_ut / "tests" / "test_demo.py").write_text("import unittest\n", encoding="utf-8")
        rc_pu, out_pu, _ = _run_cli(["init", "--dry-run", "--cwd", str(pp_ut)])
        self.assertEqual(rc_pu, 0)
        self.assertEqual(json.loads(out_pu)["detected_test_cmd"], "python3 -m unittest discover -s tests -v")


class TestSwarmerPostCompactHook(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-hook",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-hook-1",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",
                "ANTIGRAVITY_CSRF_TOKEN": "bogus-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _run_hook(
        self,
        payload: dict | str,
        *,
        direct_exec: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> dict:
        script = SCRIPTS_DIR / "post_compact_hook.py"
        cmd = [str(script)] if direct_exec else [sys.executable, str(script)]
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        raw_in = payload if isinstance(payload, str) else json.dumps(payload)
        proc = subprocess.run(
            cmd,
            input=raw_in,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r} stdout={proc.stdout!r}")
        self.assertEqual(proc.stderr, "", msg=f"unexpected stderr: {proc.stderr!r}")
        return json.loads(proc.stdout)

    def _create_task(
        self,
        task_id: str,
        conv_id: str,
        *,
        title: str | None = None,
        project_key: str = "proj-hook",
        project_id: str = "proj-hook",
        execution_target: str = "local",
        created_ts: float | None = None,
        extra_meta: dict | None = None,
    ) -> Path:
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        meta: dict = {
            "task_id": task_id,
            "title": title or task_id,
            "conversation_id": conv_id,
            "execution_target": execution_target,
            "project_key": project_key,
            "project_id": project_id,
            "cwd": str(self.workspace),
            "mode": "single",
            "access": "rw",
            "model": "gemini-helium-xhigh",
            "created_ts": time.time() if created_ts is None else created_ts,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        return tdir

    def _coord_file(self, cid: str) -> Path:
        return self.state_dir / "coordinators" / f"{cid}.json"

    def test_noop_non_swarmer_child_and_invocation_num(self) -> None:
        # 1. Non-Swarmer chat -> instant {} and no coordinators/ directory created
        tp = _write_transcript(
            self.app_data,
            "plain-chat",
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 5}],
        )
        res = self._run_hook(
            {
                "conversationId": "plain-chat",
                "invocationNum": 0,
                "lastUserInput": "Hello, help me debug /swarmerbar foo",
                "cwd": str(self.workspace),
                "transcriptPath": str(tp),
            }
        )
        self.assertEqual(res, {})
        self.assertFalse((self.state_dir / "coordinators").exists())

        # Empty/whitespace conversationId -> instant {} without mkdir
        self.assertEqual(
            self._run_hook({"conversationId": "   ", "invocationNum": 0, "lastUserInput": "/swarmer"}),
            {},
        )
        self.assertFalse((self.state_dir / "coordinators").exists())

        # 2. Swarmer child session -> instant {} even with SYSTEM CHECKPOINT and /swarmer
        child_tp = _write_transcript(
            self.app_data,
            "child-hook-1",
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 9}],
        )
        swarmer.atomic_write_json(
            self.state_dir / "by_conv" / "child-hook-1.json",
            {"task_id": "t-child", "task_dir": str(self.state_dir / "tasks" / "t-child")},
        )
        self.assertEqual(
            self._run_hook(
                {
                    "conversationId": "child-hook-1",
                    "invocationNum": 0,
                    "lastUserInput": "/swarmer run nested",
                    "cwd": str(self.workspace),
                    "transcriptPath": str(child_tp),
                }
            ),
            {},
        )
        self.assertFalse((self.state_dir / "coordinators").exists())

        # 3. invocationNum != 0 (including bool/invalid/float/negative) -> instant {}
        coord_tp = _write_transcript(
            self.app_data,
            "coord-inv-1",
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 12}],
        )
        swarmer_common.register_coordinator_session(
            "coord-inv-1",
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "empty.jsonl",
        )
        before = swarmer.read_json(self._coord_file("coord-inv-1"))
        for bad_inv in (1, 2, -1, True, False, "abc", 1.5):
            res_inv = self._run_hook(
                {
                    "conversationId": "coord-inv-1",
                    "invocationNum": bad_inv,
                    "transcriptPath": str(coord_tp),
                }
            )
            self.assertEqual(res_inv, {}, msg=f"expected no-op for invocationNum={bad_inv!r}")
        self.assertEqual(swarmer.read_json(self._coord_file("coord-inv-1")), before)

        # Valid zero forms pass the guard (None, 0, "0", 0.0)
        for idx, zero_inv in enumerate((None, 0, "0", 0.0)):
            cid = f"coord-zero-{idx}"
            tp_z = _write_transcript(
                self.app_data,
                cid,
                [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 3}],
            )
            swarmer_common.register_coordinator_session(
                cid,
                "proj-hook",
                str(self.workspace),
                project_id="proj-hook",
                transcript_path=self.root / "empty.jsonl",
            )
            ev: dict = {"conversationId": cid, "transcriptPath": str(tp_z)}
            if zero_inv is not None:
                ev["invocationNum"] = zero_inv
            res_z = self._run_hook(ev)
            self.assertIn("injectSteps", res_z, msg=f"expected inject for invocationNum={zero_inv!r}")

    def test_swarmer_auto_register_idempotency_and_second_compaction(self) -> None:
        cid = "coord-seq-1"
        tp = _write_transcript(
            self.app_data,
            cid,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 10}],
        )
        # First /swarmer turn registers coordinator with existing checkpoint watermark, no injection
        res0 = self._run_hook(
            {
                "conversationId": cid,
                "invocationNum": 0,
                "lastUserInput": "please run /SWARMER now",
                "cwd": str(self.workspace),
                "transcriptPath": str(tp),
            }
        )
        self.assertEqual(res0, {})
        coord = swarmer.read_json(self._coord_file(cid))
        self.assertEqual(coord["project_key"], "proj-hook")
        self.assertEqual(coord["cwd"], str(self.workspace))
        self.assertEqual(coord["last_checkpoint_count"], 1)
        self.assertEqual(coord["last_checkpoint_step"], 10)
        self.assertIsNone(coord["last_injected_at"])

        # Repeated turn with no new CHECKPOINT -> {}
        self.assertEqual(
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
            {},
        )

        # First new CHECKPOINT -> injects ONCE
        _write_transcript(
            self.app_data,
            cid,
            [
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 10},
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 25},
            ],
        )
        res1 = self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)})
        self.assertIn("injectSteps", res1)
        coord1 = swarmer.read_json(self._coord_file(cid))
        self.assertEqual(coord1["last_checkpoint_count"], 2)
        self.assertEqual(coord1["last_checkpoint_step"], 25)
        self.assertIsNotNone(coord1["last_injected_at"])

        # Repeated invocationNum == 0 with same transcript -> {} (idempotent)
        self.assertEqual(
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
            {},
        )

        # Second new CHECKPOINT (higher count, missing step_index) -> triggers again
        _write_transcript(
            self.app_data,
            cid,
            [
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 10},
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 25},
                {"type": "CHECKPOINT", "source": "SYSTEM"},
            ],
        )
        res2 = self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)})
        self.assertIn("injectSteps", res2)
        coord2 = swarmer.read_json(self._coord_file(cid))
        self.assertEqual(coord2["last_checkpoint_count"], 3)
        self.assertEqual(coord2["last_checkpoint_step"], 25)

        # Higher step_index even when count is lower/equal (e.g. rotated transcript) -> triggers again
        _write_transcript(
            self.app_data,
            cid,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 99}],
        )
        res3 = self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)})
        self.assertIn("injectSteps", res3)
        coord3 = swarmer.read_json(self._coord_file(cid))
        self.assertEqual(coord3["last_checkpoint_count"], 1)
        self.assertEqual(coord3["last_checkpoint_step"], 99)

    def test_ignores_non_system_checkpoints_and_scanner_edge_cases(self) -> None:
        cid = "coord-noise-1"
        tp = _write_transcript(
            self.app_data,
            cid,
            [
                {"type": "CHECKPOINT", "source": "MODEL", "step_index": 1},
                {"type": "CHECKPOINT", "source": "TOOL", "step_index": 2},
                {
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "content": 'Saw {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 3}',
                },
                {"type": "TOOL_RESPONSE", "source": "TOOL", "content": "CHECKPOINT reached"},
            ],
        )
        # Append a malformed JSON line that contains "CHECKPOINT"
        with tp.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "CHECKPOINT", broken json\n')

        swarmer_common.register_coordinator_session(
            cid,
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "missing.jsonl",
        )
        self.assertEqual(
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
            {},
        )
        self.assertEqual(swarmer_common.scan_transcript_checkpoints(tp), (0, -1))
        self.assertEqual(swarmer_common.scan_transcript_checkpoints(self.root / "nope.jsonl"), (0, -1))

        # Edge cases: omitted source defaults to SYSTEM; bool/negative/str step_index ignored
        edge_tp = self.root / "edge.jsonl"
        edge_tp.write_text(
            "\n".join(
                [
                    json.dumps({"type": "CHECKPOINT", "step_index": True}),
                    json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "step_index": False}),
                    json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "step_index": -5}),
                    json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "step_index": "42"}),
                    json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 7}),
                    json.dumps({"type": "CHECKPOINT", "source": "USER", "step_index": 100}),
                    "plain line without marker",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(swarmer_common.scan_transcript_checkpoints(edge_tp), (5, 7))

        empty_tp = self.root / "empty_only.jsonl"
        empty_tp.write_text("", encoding="utf-8")
        self.assertEqual(swarmer_common.scan_transcript_checkpoints(empty_tp), (0, -1))

    def test_protojson_schema_zero_rpc_and_offline_bootstrap(self) -> None:
        # Ensure post_compact_hook AST never imports or references RPC helpers or urllib
        hook_src = (SCRIPTS_DIR / "post_compact_hook.py").read_text(encoding="utf-8")
        hook_tree = ast.parse(hook_src)
        imported: set[str] = set()
        referenced: set[str] = set()
        for node in ast.walk(hook_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module)
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.Name):
                referenced.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced.add(node.attr)
        self.assertNotIn("conversation_rpc", imported | referenced)
        self.assertNotIn("live_conversation_snapshot", imported | referenced)
        self.assertFalse(any(m == "urllib" or m.startswith("urllib.") for m in imported))

        # Populate invariants, rolling memory, active local/remote tasks, and finished tasks
        swarmer_common.pin_invariant("proj-hook", "Never bypass hooks in tests")
        swarmer_common.append_memory_entry("proj-hook", "- [2027-01-01] Kept offline recovery fast")
        now = time.time()
        self._create_task("t-act-loc", "c-act-loc", title="Active local task", created_ts=now)
        self._create_task(
            "t-act-rem",
            "remote:cloud-1:t-act-rem",
            title="Active remote task",
            execution_target="cloud-1",
            created_ts=now - 5,
        )
        wt_dir = self.root / "wt_dup"
        t_m1 = self._create_task(
            "t-fin-merged",
            "c-fin-merged",
            title="Merged branch task",
            created_ts=now - 10,
            extra_meta={
                "worktree_path": str(wt_dir),
                "worktree_branch": "swarmer/merged-br",
                "merged_at": "2027-01-01T00:00:00Z",
            },
        )
        swarmer.atomic_write_json(t_m1 / "DONE.json", {"status": "ok"})
        t_u1 = self._create_task(
            "t-fin-unmerged",
            "c-fin-unmerged",
            title="Unmerged branch task",
            created_ts=now - 20,
            extra_meta={
                "worktree_path": f"{wt_dir}/sub/..",
                "worktree_branch": "swarmer/unmerged-br",
                "git_repo_root": str(self.workspace),
            },
        )
        swarmer.atomic_write_json(t_u1 / "DONE.json", {"status": "ok"})
        t_clean = self._create_task(
            "t-fin-clean",
            "c-fin-clean",
            title="Cleaned worktree task",
            created_ts=now - 30,
            extra_meta={
                "worktree_path": str(self.root / "wt_cleaned"),
                "worktree_cleaned_at": "2027-01-01T01:00:00Z",
            },
        )
        swarmer.atomic_write_json(t_clean / "DONE.json", {"status": "ok"})

        # Offline digest skips collect_worktree_hygiene and git subprocesses completely
        with mock.patch.object(
            swarmer_ops,
            "collect_worktree_hygiene",
            side_effect=AssertionError("offline bootstrap must skip collect_worktree_hygiene"),
        ):
            with mock.patch(
                "subprocess.run",
                side_effect=AssertionError("offline bootstrap must not spawn git subprocesses"),
            ):
                digest = swarmer_ops.build_bootstrap_digest(
                    cwd=self.workspace,
                    project_id="proj-hook",
                    limit=5,
                    offline=True,
                )
        self.assertTrue(digest["offline"])
        self.assertEqual(
            digest["worktree_hygiene"],
            {"uncleaned_count": 1, "uncleaned_mb": 0.0, "warning": None, "worktrees": []},
        )
        recent_by_id = {t["task_id"]: t for t in digest["recent_tasks"]}
        self.assertIs(recent_by_id["t-fin-merged"]["worktree_merged"], True)
        self.assertIsNone(recent_by_id["t-fin-unmerged"]["worktree_merged"])
        active_by_id = {t["task_id"]: t for t in digest["active_tasks"]}
        self.assertEqual(active_by_id["t-act-rem"]["status"], "active_remote:cloud-1")
        self.assertIn("## Worktree Hygiene: 1 uncleaned (offline)", digest["markdown"])

        # Subprocess hook invocation with bogus LS env succeeds with strict protojson schema
        cid = "coord-schema-1"
        tp = _write_transcript(
            self.app_data,
            cid,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 4}],
        )
        swarmer_common.register_coordinator_session(
            cid,
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "empty.jsonl",
        )
        res = self._run_hook(
            {"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)},
            extra_env={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": "bogus"},
        )
        self.assertEqual(set(res.keys()), {"injectSteps"})
        self.assertIsInstance(res["injectSteps"], list)
        self.assertEqual(len(res["injectSteps"]), 1)
        entry = res["injectSteps"][0]
        self.assertEqual(set(entry.keys()), {"systemMessage"})
        sys_msg = entry["systemMessage"]
        self.assertEqual(set(sys_msg.keys()), {"systemMessage", "metadata"})
        metadata = sys_msg["metadata"]
        self.assertEqual(set(metadata.keys()), {"user_markdown"})
        self.assertIn("1 инвариантов, 2 активных / 3 недавних задач", metadata["user_markdown"])
        body = sys_msg["systemMessage"]
        self.assertIn("Never bypass hooks in tests", body)
        self.assertIn("Kept offline recovery fast", body)
        self.assertIn("Active local task", body)
        self.assertIn("Active remote task", body)
        self.assertIn("Merged branch task", body)
        self.assertIn("## Worktree Hygiene: 1 uncleaned (offline)", body)

        # In-process check proving zero RPC calls even if conversation_rpc / urlopen explode
        cid2 = "coord-schema-2"
        tp2 = _write_transcript(
            self.app_data,
            cid2,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 6}],
        )
        swarmer_common.register_coordinator_session(
            cid2,
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "empty.jsonl",
        )
        out_buf = io.StringIO()
        with mock.patch.object(
            swarmer,
            "conversation_rpc",
            side_effect=AssertionError("hook must never call conversation_rpc"),
        ):
            with mock.patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("hook must never call urlopen"),
            ):
                with mock.patch.object(
                    sys,
                    "stdin",
                    io.StringIO(
                        json.dumps({"conversationId": cid2, "invocationNum": 0, "transcriptPath": str(tp2)})
                    ),
                ):
                    with redirect_stdout(out_buf):
                        rc = post_compact_hook.main()
        self.assertEqual(rc, 0)
        self.assertEqual(set(json.loads(out_buf.getvalue()).keys()), {"injectSteps"})

    def test_auto_bootstrap_policy_precedence_and_config_cli(self) -> None:
        # Backward compatibility of resolve_archive_policy
        arch_pol = swarmer_common.resolve_archive_policy({})
        self.assertEqual(
            set(arch_pol.keys()),
            {"auto_archive", "auto_archive_on_resume", "auto_archive_keep_last", "sources"},
        )

        # Default config show exposes auto_bootstrap_after_compact + source="default"
        rc_s0, out_s0, err_s0 = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_s0, 0, msg=err_s0)
        s0 = json.loads(out_s0)
        self.assertIs(s0["effective"]["auto_bootstrap_after_compact"], True)
        self.assertEqual(s0["sources"]["auto_bootstrap_after_compact"], "default")

        # Invalid value -> exit 2
        rc_bad, _, err_bad = _run_cli(["config", "set", "auto_bootstrap_after_compact", "maybe"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("auto_bootstrap_after_compact", err_bad)

        cid = "coord-optout-1"
        tp = _write_transcript(
            self.app_data,
            cid,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 8}],
        )
        swarmer_common.register_coordinator_session(
            cid,
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "empty.jsonl",
        )
        orig_coord = swarmer.read_json(self._coord_file(cid))

        # User config false disables injection without mutating watermark
        rc_set_f, _, err_set_f = _run_cli(["config", "set", "auto_bootstrap_after_compact", "false"])
        self.assertEqual(rc_set_f, 0, msg=err_set_f)
        rc_sf, out_sf, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_sf, 0)
        sf = json.loads(out_sf)
        self.assertIs(sf["effective"]["auto_bootstrap_after_compact"], False)
        self.assertEqual(sf["sources"]["auto_bootstrap_after_compact"], "user_config")
        self.assertEqual(
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
            {},
        )
        self.assertEqual(swarmer.read_json(self._coord_file(cid)), orig_coord)

        # User false + project .swarmer.json true -> project wins, hook injects!
        proj_cfg_file = self.workspace / ".swarmer.json"
        proj_cfg_file.write_text(json.dumps({"auto_bootstrap_after_compact": True}), encoding="utf-8")
        rc_sp1, out_sp1, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_sp1, 0)
        sp1 = json.loads(out_sp1)
        self.assertIs(sp1["effective"]["auto_bootstrap_after_compact"], True)
        self.assertEqual(sp1["sources"]["auto_bootstrap_after_compact"], "project_config")
        self.assertIn(
            "injectSteps",
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
        )

        # User true + project .swarmer.json false -> project wins, hook skips without mutating watermark
        rc_set_t, _, _ = _run_cli(["config", "set", "auto_bootstrap_after_compact", "true"])
        self.assertEqual(rc_set_t, 0)
        proj_cfg_file.write_text(json.dumps({"auto_bootstrap_after_compact": False}), encoding="utf-8")
        _write_transcript(
            self.app_data,
            cid,
            [
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 8},
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 16},
            ],
        )
        coord_before_proj_off = swarmer.read_json(self._coord_file(cid))
        rc_sp2, out_sp2, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_sp2, 0)
        sp2 = json.loads(out_sp2)
        self.assertIs(sp2["effective"]["auto_bootstrap_after_compact"], False)
        self.assertEqual(sp2["sources"]["auto_bootstrap_after_compact"], "project_config")
        self.assertEqual(
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
            {},
        )
        self.assertEqual(swarmer.read_json(self._coord_file(cid)), coord_before_proj_off)

        # Re-enabling by removing project override triggers the deferred compaction recovery
        proj_cfg_file.unlink()
        self.assertIn(
            "injectSteps",
            self._run_hook({"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)}),
        )

    def test_cli_commands_register_coordinator_and_preserve_watermark(self) -> None:
        # Empty conversation id and child sessions are ignored without creating coordinators/
        self.assertIsNone(swarmer_common.register_coordinator_session("   ", "proj-hook", str(self.workspace)))
        swarmer.atomic_write_json(
            self.state_dir / "by_conv" / "child-reg-skip.json",
            {"task_id": "t-skip", "task_dir": str(self.state_dir / "tasks" / "t-skip")},
        )
        self.assertIsNone(
            swarmer_common.register_coordinator_session("child-reg-skip", "proj-hook", str(self.workspace))
        )
        self.assertFalse((self.state_dir / "coordinators").exists())

        # Re-registration strictly preserves checkpoint watermark, created_at, and last_injected_at
        tp_reg = _write_transcript(
            self.app_data,
            "coord-preserve",
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 5}],
        )
        first = swarmer_common.register_coordinator_session(
            "coord-preserve", "proj-a", "/tmp/a", project_id="pa", transcript_path=tp_reg
        )
        assert first is not None
        first["last_injected_at"] = "2027-01-01T01:02:03Z"
        swarmer.atomic_write_json(self._coord_file("coord-preserve"), first)
        _write_transcript(
            self.app_data,
            "coord-preserve",
            [
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 5},
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 20},
            ],
        )
        updated = swarmer_common.register_coordinator_session(
            "coord-preserve", "proj-b", str(self.workspace), project_id="pb", transcript_path=tp_reg
        )
        assert updated is not None
        self.assertEqual(updated["project_key"], "proj-b")
        self.assertEqual(updated["project_id"], "pb")
        self.assertEqual(updated["cwd"], str(self.workspace))
        self.assertEqual(updated["last_checkpoint_count"], 1)
        self.assertEqual(updated["last_checkpoint_step"], 5)
        self.assertEqual(updated["created_at"], first["created_at"])
        self.assertEqual(updated["last_injected_at"], "2027-01-01T01:02:03Z")

        # Helper to assert a CLI invocation registers a fresh coordinator conversation id
        def assert_registers(cid: str, fn) -> None:
            cf = self._coord_file(cid)
            self.assertFalse(cf.exists())
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": cid}):
                fn()
            self.assertTrue(cf.exists(), msg=f"{cid} was not registered")
            rec = swarmer.read_json(cf)
            self.assertEqual(rec["conversation_id"], cid)
            self.assertEqual(rec["project_key"], "proj-hook")

        # 1. spawn
        def do_spawn() -> None:
            with mock.patch.object(
                swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-reg-spawn"}}
            ):
                rc, _, err = _run_cli(
                    ["spawn", "--title", "Reg spawn", "--cwd", str(self.workspace), "--brief", "check"]
                )
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-spawn", do_spawn)

        # 2. bootstrap
        def do_bootstrap() -> None:
            rc, _, err = _run_cli(["bootstrap", "--cwd", str(self.workspace)])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-bootstrap", do_bootstrap)

        # 3. status
        def do_status() -> None:
            with mock.patch.object(
                swarmer,
                "conversation_rpc",
                return_value={"state": {"runState": "RUN_STATE_RUNNING"}, "conversations": []},
            ):
                rc, _, err = _run_cli(["status", "--cwd", str(self.workspace)])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-status", do_status)

        # 4. memory
        def do_memory() -> None:
            rc, _, err = _run_cli(["memory", "show", "--cwd", str(self.workspace)])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-memory", do_memory)

        # 5. wait
        t_wait = self._create_task("t-reg-wait", "c-reg-wait")
        swarmer.atomic_write_json(t_wait / "DONE.json", {"status": "ok", "summary": "done"})

        def do_wait() -> None:
            rc, _, err = _run_cli(["wait", "t-reg-wait", "--poll", "1"])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-wait", do_wait)

        # 6. merge
        repo = self.workspace
        _init_git_repo(repo)
        wt_merge = self.root / "wt_reg_merge"
        _git(repo, "worktree", "add", "-b", "swarmer/reg-merge", str(wt_merge))
        (wt_merge / "m.txt").write_text("merged\n", encoding="utf-8")
        _git(wt_merge, "add", "m.txt")
        _git(wt_merge, "commit", "-m", "add m.txt")
        t_merge = self._create_task(
            "t-reg-merge",
            "c-reg-merge",
            extra_meta={
                "git_repo_root": str(repo),
                "worktree_path": str(wt_merge),
                "worktree_branch": "swarmer/reg-merge",
                "base_sha": _git(repo, "rev-parse", "HEAD"),
            },
        )
        swarmer.atomic_write_json(t_merge / "DONE.json", {"status": "ok", "summary": "merge me"})

        def do_merge() -> None:
            rc, _, err = _run_cli(["merge", "t-reg-merge"])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-merge", do_merge)

        # 7. cancel
        self._create_task("t-reg-cancel", "c-reg-cancel")

        def do_cancel() -> None:
            def fake_rpc(method: str, body: dict) -> dict:
                if method == "ListConversations":
                    return {"conversations": []}
                if method == "GetConversation":
                    return {"state": {"runState": "RUN_STATE_IDLE"}}
                return {}

            with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
                rc, _, err = _run_cli(["cancel", "t-reg-cancel", "--reason", "test"])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-cancel", do_cancel)

        # 8. stats
        def do_stats() -> None:
            rc, _, err = _run_cli(["stats", "--cwd", str(self.workspace)])
            self.assertEqual(rc, 0, msg=err)

        assert_registers("coord-cmd-stats", do_stats)

    def test_fail_open_executable_hooks_and_doctor(self) -> None:
        hook_path = SCRIPTS_DIR / "post_compact_hook.py"
        self.assertTrue(os.access(hook_path, os.X_OK), msg="post_compact_hook.py must be executable")

        # Direct executable invocation: malformed JSON stdin -> {} exit 0, zero stderr
        for bad_stdin in ("{bad json", "", "[1, 2]", "null", "123"):
            self.assertEqual(self._run_hook(bad_stdin, direct_exec=True), {})

        # Direct executable invocation: valid compaction -> clean JSON-only stdout, zero stderr
        cid = "coord-exec-1"
        tp = _write_transcript(
            self.app_data,
            cid,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 2}],
        )
        swarmer_common.register_coordinator_session(
            cid,
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "empty.jsonl",
        )
        exec_res = self._run_hook(
            {"conversationId": cid, "invocationNum": 0, "transcriptPath": str(tp)},
            direct_exec=True,
        )
        self.assertEqual(set(exec_res.keys()), {"injectSteps"})

        # Missing transcript -> {} exit 0, zero stderr
        cid_miss = "coord-miss-tr"
        swarmer_common.register_coordinator_session(
            cid_miss,
            "proj-hook",
            str(self.workspace),
            project_id="proj-hook",
            transcript_path=self.root / "absent.jsonl",
        )
        self.assertEqual(
            self._run_hook(
                {
                    "conversationId": cid_miss,
                    "invocationNum": 0,
                    "transcriptPath": str(self.root / "still-absent.jsonl"),
                },
                direct_exec=True,
            ),
            {},
        )

        # Malformed .swarmer.json fails open (no crash, exit 0, zero stderr)
        (self.workspace / ".swarmer.json").write_text("{not valid json", encoding="utf-8")
        self.assertEqual(
            self._run_hook(
                {
                    "conversationId": cid_miss,
                    "invocationNum": 0,
                    "transcriptPath": str(self.root / "still-absent.jsonl"),
                },
                direct_exec=True,
            ),
            {},
        )
        # With user config false + malformed .swarmer.json + new checkpoint -> fails open to {}
        rc_cf, _, _ = _run_cli(["config", "set", "auto_bootstrap_after_compact", "false"])
        self.assertEqual(rc_cf, 0)
        tp_mal = _write_transcript(
            self.app_data,
            cid_miss,
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 3}],
        )
        self.assertEqual(
            self._run_hook(
                {"conversationId": cid_miss, "invocationNum": 0, "transcriptPath": str(tp_mal)},
                direct_exec=True,
            ),
            {},
        )

        # hooks.json contains both Stop and PreInvocation hooks and doctor plugin_files passes
        repo_root = Path(__file__).resolve().parent.parent
        hooks = json.loads((repo_root / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("swarmer-child-completion-guard", hooks)
        self.assertIn("swarmer-post-compact-bootstrap", hooks)
        self.assertTrue(hooks["swarmer-child-completion-guard"]["enabled"])
        self.assertTrue(hooks["swarmer-post-compact-bootstrap"]["enabled"])
        self.assertIn("Stop", hooks["swarmer-child-completion-guard"])
        self.assertIn("PreInvocation", hooks["swarmer-post-compact-bootstrap"])

        clean_env = {
            k: v for k, v in os.environ.items() if k not in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with mock.patch("swarmer_ops.shutil.which", side_effect=lambda name: None if name == "agy" else "/usr/bin/git"):
                doc = swarmer.run_doctor(repo_root, cwd=self.workspace)
        checks = {c["name"]: c for c in doc["checks"]}
        self.assertEqual(checks["plugin_files"]["status"], "ok")


class TestSwarmerChains(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-chains",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-chain",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_task(
        self,
        task_id: str,
        conv_id: str,
        *,
        title: str | None = None,
        extra_meta: dict | None = None,
    ) -> Path:
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        meta = {
            "task_id": task_id,
            "title": title or task_id,
            "conversation_id": conv_id,
            "execution_target": "local",
            "project_id": "proj-chains",
            "project_key": swarmer_common.project_key("proj-chains", str(self.workspace.resolve())),
            "cwd": str(self.workspace.resolve()),
            "mode": "single",
            "access": "rw",
            "model": "gemini-helium-xhigh",
            "created_ts": time.time(),
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        if conv_id:
            swarmer.atomic_write_json(
                self.state_dir / "by_conv" / f"{conv_id}.json",
                {"task_id": task_id, "task_dir": str(tdir)},
            )
        return tdir

    def _spawn_wt(self, title: str, conv_id: str, extra_args: list[str] | None = None) -> dict:
        args = [
            "spawn",
            "--title",
            title,
            "--mode",
            "single",
            "--allow-single",
            "--worktree",
            "--cwd",
            str(self.workspace),
            "--brief",
            f"Implement {title}",
        ]
        if extra_args:
            args.extend(extra_args)
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": conv_id}}
        ):
            rc, out, err = _run_cli(args)
        self.assertEqual(rc, 0, msg=err)
        return json.loads(out)

    def _commit_and_complete(
        self,
        task_info: dict,
        filename: str,
        content: str,
        *,
        summary: str = "Done cleanly",
        decisions: str = "Keep change minimal",
    ) -> str:
        wt_path = Path(task_info["worktree_path"])
        (wt_path / filename).write_text(content, encoding="utf-8")
        _git(wt_path, "add", filename)
        _git(wt_path, "commit", "-m", f"add {filename}")
        head_sha = _git(wt_path, "rev-parse", "HEAD")
        tdir = self.state_dir / "tasks" / task_info["task_id"]
        swarmer.atomic_write_json(
            tdir / "DONE.json",
            {
                "schema_version": 1,
                "task_id": task_info["task_id"],
                "title": task_info.get("title", task_info["task_id"]),
                "status": "ok",
                "summary": summary,
                "decisions": decisions,
                "files_changed": [filename],
                "attestation": {
                    "base_sha": task_info["base_sha"],
                    "head_sha": head_sha,
                    "actual_files_changed": [filename],
                },
            },
        )
        swarmer.atomic_write_text(tdir / "report.md", f"{summary}\n")
        return head_sha

    def _write_spec(self, filename: str, spec: dict) -> Path:
        p = self.root / filename
        p.write_text(json.dumps(spec), encoding="utf-8")
        return p

    def test_spawn_depends_on_validation_and_deferred_launch(self) -> None:
        _init_git_repo(self.workspace)

        # 1. Unknown dependency -> exit 2, no RPC
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_unk, _, err_unk = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Downstream unknown",
                    "--depends-on",
                    "missing-task-1",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Should fail validation",
                ]
            )
            self.assertEqual(rc_unk, 2)
            self.assertIn("unknown_dependency", err_unk)
            rpc_mock.assert_not_called()

        # 2. Already-failed dep under default cancel -> exit 4, no RPC
        t_fail = self._create_task("t-dep-failed", "c-dep-failed", title="Failed upstream")
        swarmer.atomic_write_json(
            t_fail / "STOPPED.json",
            {"error_class": "runtime_error", "reason": "boom"},
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_af, _, err_af = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Downstream failed dep",
                    "--depends-on",
                    "t-dep-failed",
                    "--on-dep-failure",
                    "cancel",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Should refuse",
                ]
            )
            self.assertEqual(rc_af, 4)
            self.assertIn("dependency_already_failed", err_af)
            rpc_mock.assert_not_called()

        # 3. Valid running dep -> queued task with deferred launch (no worktree, base_sha, pulse.md, or RPC)
        self._create_task("t-dep-live", "c-dep-live", title="Live upstream")
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_q, out_q, err_q = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Queued feature",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--worktree",
                    "--depends-on",
                    "t-dep-live,t-dep-live",
                    "--auto-merge-deps",
                    "--merge-strategy",
                    "ff-only",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Build on top of upstream.",
                ]
            )
            self.assertEqual(rc_q, 0, msg=err_q)
            rpc_mock.assert_not_called()

        q_info = json.loads(out_q)
        qid = q_info["task_id"]
        self.assertEqual(q_info["status"], "queued")
        self.assertEqual(q_info["depends_on"], ["t-dep-live"])
        self.assertTrue(q_info["auto_merge_deps"])
        self.assertEqual(q_info["merge_strategy"], "ff-only")

        qdir = self.state_dir / "tasks" / qid
        qmeta = swarmer.read_json(qdir / "meta.json")
        self.assertTrue(swarmer_chain.is_task_queued(qmeta))
        self.assertFalse(qmeta.get("worktree_path"))
        self.assertFalse(qmeta.get("base_sha"))
        self.assertFalse((qdir / "pulse.md").exists())
        self.assertEqual(qmeta.get("conversation_id"), "")
        self.assertEqual(_git(self.workspace, "worktree", "list", "--porcelain").count("worktree "), 1)

        # 4. Recursion guard still blocks child session even with --depends-on
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "c-dep-live"}):
            with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
                rc_rec, _, err_rec = _run_cli(
                    [
                        "spawn",
                        "--title",
                        "Nested queued",
                        "--depends-on",
                        "t-dep-live",
                        "--cwd",
                        str(self.workspace),
                        "--brief",
                        "nope",
                    ]
                )
                self.assertEqual(rc_rec, 2)
                self.assertIn("recursion_blocked", err_rec)
                rpc_mock.assert_not_called()

    def test_step_queued_task_lifecycle_auto_merge_context_and_same_id(self) -> None:
        base_sha = _init_git_repo(self.workspace)
        up = self._spawn_wt("Upstream API", "c-up-1")
        up_id = up["task_id"]

        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_q, out_q, err_q = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Downstream E2E",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--worktree",
                    "--depends-on",
                    up_id,
                    "--auto-merge-deps",
                    "--merge-strategy",
                    "default",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Write E2E tests for upstream API.",
                ]
            )
            self.assertEqual(rc_q, 0, msg=err_q)
            rpc_mock.assert_not_called()
        down_id = json.loads(out_q)["task_id"]

        # While upstream is still running -> waits without launching
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            wait_res = swarmer_chain.step_queued_task(down_id, spawn_fn=swarmer._execute_spawn)
            self.assertEqual(wait_res["state"], "waiting")
            self.assertEqual(wait_res["pending_dependencies"], [up_id])
            rpc_mock.assert_not_called()

        # Complete upstream cleanly with a commit
        up_head = self._commit_and_complete(
            up,
            "api.py",
            "def ping():\n    return 'pong'\n",
            summary="Added ping endpoint.",
            decisions="Return plain pong string.",
        )

        # Step downstream -> auto-merges upstream, injects context, creates worktree off NEW merged HEAD, same task_id
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-down-1"}}
        ):
            launch_res = swarmer_chain.step_queued_task(down_id, spawn_fn=swarmer._execute_spawn)

        self.assertEqual(launch_res["state"], "launched")
        self.assertEqual(launch_res["task_id"], down_id)
        self.assertEqual(len(launch_res["merged_dependencies"]), 1)
        self.assertTrue(launch_res["merged_dependencies"][0]["merged"])

        new_main_head = _git(self.workspace, "rev-parse", "HEAD")
        self.assertNotEqual(new_main_head, base_sha)
        self.assertTrue((self.workspace / "api.py").exists())

        up_meta = swarmer.read_json(self.state_dir / "tasks" / up_id / "meta.json")
        self.assertEqual(up_meta.get("merged_commit"), new_main_head)
        self.assertTrue(up_meta.get("merged_at"))
        self.assertEqual(up_meta.get("merged_strategy"), "default")
        self.assertTrue(up_meta.get("worktree_cleaned_at"))

        down_dir = self.state_dir / "tasks" / down_id
        down_meta = swarmer.read_json(down_dir / "meta.json")
        self.assertFalse(swarmer_chain.is_task_queued(down_meta))
        self.assertTrue(down_meta["launched"])
        self.assertEqual(down_meta["task_id"], down_id)
        self.assertEqual(down_meta["conversation_id"], "c-down-1")
        self.assertEqual(down_meta["base_sha"], new_main_head)
        self.assertTrue((down_dir / "pulse.md").exists())
        down_wt = Path(down_meta["worktree_path"])
        self.assertTrue((down_wt / "api.py").exists())
        self.assertEqual(_git(down_wt, "rev-parse", "HEAD"), new_main_head)

        brief_text = (down_dir / "brief.md").read_text(encoding="utf-8")
        self.assertIn("## Upstream Dependency Results", brief_text)
        self.assertIn(up_id, brief_text)
        self.assertIn("Added ping endpoint.", brief_text)
        self.assertIn("Return plain pong string.", brief_text)
        self.assertIn("api.py", brief_text)
        self.assertIn(up_head[:12], brief_text)
        self.assertIn("Write E2E tests for upstream API.", brief_text)

    def test_failure_propagation_cancel_cascade_and_run_with_context(self) -> None:
        # 1. Three-step chain A -> B -> C with on_dep_failure=cancel
        self._create_task("t-prop-a", "c-prop-a", title="Step A")
        rc_b, out_b, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Step B",
                "--depends-on",
                "t-prop-a",
                "--on-dep-failure",
                "cancel",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Step B work",
            ]
        )
        self.assertEqual(rc_b, 0)
        tid_b = json.loads(out_b)["task_id"]

        rc_c, out_c, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Step C",
                "--depends-on",
                tid_b,
                "--on-dep-failure",
                "cancel",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Step C work",
            ]
        )
        self.assertEqual(rc_c, 0)
        tid_c = json.loads(out_c)["task_id"]

        # Fail A -> B stops with dependency_failed -> C cascades with dependency_failed
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / "t-prop-a" / "STOPPED.json",
            {"error_class": "runtime_error", "reason": "unit_tests_failed", "error": "assertion failed"},
        )
        spawn_spy = mock.Mock(return_value=0)
        res_b = swarmer_chain.step_queued_task(tid_b, spawn_fn=spawn_spy)
        self.assertEqual(res_b["state"], "stopped")
        self.assertEqual(res_b["error_class"], "dependency_failed")
        stopped_b = swarmer.read_json(self.state_dir / "tasks" / tid_b / "STOPPED.json")
        self.assertEqual(stopped_b["error_class"], "dependency_failed")
        self.assertEqual(stopped_b["failed_dependencies"][0]["task_id"], "t-prop-a")

        res_c = swarmer_chain.step_queued_task(tid_c, spawn_fn=spawn_spy)
        self.assertEqual(res_c["state"], "stopped")
        self.assertEqual(res_c["error_class"], "dependency_failed")
        stopped_c = swarmer.read_json(self.state_dir / "tasks" / tid_c / "STOPPED.json")
        self.assertEqual(stopped_c["error_class"], "dependency_failed")
        self.assertEqual(stopped_c["failed_dependencies"][0]["task_id"], tid_b)
        spawn_spy.assert_not_called()

        # 2. Under --on-dep-failure run, downstream STILL launches with failure context injected
        rc_r, out_r, err_r = _run_cli(
            [
                "spawn",
                "--title",
                "Fallback reporter",
                "--mode",
                "single",
                "--allow-single",
                "--depends-on",
                "t-prop-a",
                "--on-dep-failure",
                "run",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Summarize what broke.",
            ]
        )
        self.assertEqual(rc_r, 0, msg=err_r)
        tid_r = json.loads(out_r)["task_id"]

        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-prop-r"}}
        ):
            res_r = swarmer_chain.step_queued_task(tid_r, spawn_fn=swarmer._execute_spawn)
        self.assertEqual(res_r["state"], "launched")
        brief_r = (self.state_dir / "tasks" / tid_r / "brief.md").read_text(encoding="utf-8")
        self.assertIn("## Upstream Dependency Results", brief_r)
        self.assertIn("stopped:runtime_error", brief_r)
        self.assertIn("unit_tests_failed", brief_r)
        self.assertIn("assertion failed", brief_r)
        self.assertIn("Summarize what broke.", brief_r)

    def test_auto_merge_conflict_aborts_cleanly_and_stops_downstream(self) -> None:
        _init_git_repo(self.workspace)
        up = self._spawn_wt("Conflicting change", "c-conf-1")
        self._commit_and_complete(up, "README.md", "# branch version\n", summary="Edited README on branch.")

        # Diverge main on the exact same line so merge conflicts
        (self.workspace / "README.md").write_text("# main version\n", encoding="utf-8")
        _git(self.workspace, "add", "README.md")
        _git(self.workspace, "commit", "-m", "diverge README on main")
        main_sha_before = _git(self.workspace, "rev-parse", "HEAD")

        rc_q, out_q, err_q = _run_cli(
            [
                "spawn",
                "--title",
                "Blocked downstream",
                "--mode",
                "single",
                "--allow-single",
                "--depends-on",
                up["task_id"],
                "--auto-merge-deps",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Should never launch.",
            ]
        )
        self.assertEqual(rc_q, 0, msg=err_q)
        down_id = json.loads(out_q)["task_id"]

        spawn_spy = mock.Mock(return_value=0)
        res = swarmer_chain.step_queued_task(down_id, spawn_fn=spawn_spy)
        self.assertEqual(res["state"], "stopped")
        self.assertEqual(res["error_class"], "dependency_merge_failed")
        spawn_spy.assert_not_called()

        stopped = swarmer.read_json(self.state_dir / "tasks" / down_id / "STOPPED.json")
        self.assertEqual(stopped["error_class"], "dependency_merge_failed")
        self.assertEqual(stopped["failed_dependency"], up["task_id"])

        # Main repo must be completely clean with merge aborted and HEAD unchanged
        self.assertEqual(_git(self.workspace, "rev-parse", "HEAD"), main_sha_before)
        self.assertEqual(_git(self.workspace, "status", "--porcelain"), "")
        self.assertFalse((self.workspace / ".git" / "MERGE_HEAD").exists())

    def test_launch_lock_queued_cancel_and_wait_transitions_and_dead_watcher(self) -> None:
        self._create_task("t-lk-up", "c-lk-up", title="Upstream")
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / "t-lk-up" / "DONE.json",
            {"schema_version": 1, "status": "ok", "summary": "ready"},
        )

        # 1. Atomic .launch.lock prevents double-launch
        rc_q, out_q, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Lock target",
                "--depends-on",
                "t-lk-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Run once",
            ]
        )
        self.assertEqual(rc_q, 0)
        qid = json.loads(out_q)["task_id"]
        qdir = self.state_dir / "tasks" / qid
        lock_path = qdir / ".launch.lock"
        self.assertTrue(swarmer_chain.acquire_file_lock(lock_path, stale_seconds=0.0))
        self.assertFalse(swarmer_chain.acquire_file_lock(lock_path, stale_seconds=0.0))
        spawn_spy = mock.Mock(return_value=0)
        busy_res = swarmer_chain.step_queued_task(qid, spawn_fn=spawn_spy)
        self.assertEqual(busy_res["state"], "lock_busy")
        spawn_spy.assert_not_called()
        swarmer_chain.release_file_lock(lock_path)

        # 2. cancel on queued task prevents launch and does NOT call ConversationService RPC
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_c, out_c, err_c = _run_cli(["cancel", qid, "--reason", "not needed"])
            self.assertEqual(rc_c, 0, msg=err_c)
            rpc_mock.assert_not_called()
        c_data = json.loads(out_c)
        self.assertTrue(c_data["ok"])
        self.assertTrue(c_data["queued"])
        self.assertEqual(swarmer.read_json(qdir / "STOPPED.json")["error_class"], "cancelled")

        after_cancel = swarmer_chain.step_queued_task(qid, spawn_fn=spawn_spy)
        self.assertEqual(after_cancel["state"], "cancelled")
        spawn_spy.assert_not_called()

        # 3. wait on queued task handles transition queued -> launched -> done
        rc_w, out_w, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Wait transition",
                "--depends-on",
                "t-lk-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Transition test",
            ]
        )
        self.assertEqual(rc_w, 0)
        wid = json.loads(out_w)["task_id"]
        wdir = self.state_dir / "tasks" / wid
        ticks = {"n": 0}

        def fake_sleep(_sec: float) -> None:
            ticks["n"] += 1
            if ticks["n"] == 1:
                meta = swarmer.read_json(wdir / "meta.json")
                meta["queued"] = False
                meta["launched"] = True
                meta["conversation_id"] = "c-wait-live"
                meta["state"] = "active"
                swarmer.atomic_write_json(wdir / "meta.json", meta)
            elif ticks["n"] == 2:
                swarmer.atomic_write_json(
                    wdir / "DONE.json",
                    {"schema_version": 1, "status": "ok", "summary": "TRANSITION_OK"},
                )
                swarmer.atomic_write_text(wdir / "report.md", "TRANSITION_OK\n")

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            return {"conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            with mock.patch("time.sleep", side_effect=fake_sleep):
                rc_wt, out_wt, err_wt = _run_cli(["wait", wid, "--poll", "1"])
        self.assertEqual(rc_wt, 0, msg=err_wt)
        self.assertIn("TRANSITION_OK", out_wt)
        self.assertGreaterEqual(ticks["n"], 2)

        # 4. wait detects dead watcher_pid -> writes STOPPED.json (chain_runner_exited), returns 4
        rc_d, out_d, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Dead watcher",
                "--depends-on",
                "t-lk-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Watcher dies",
            ]
        )
        self.assertEqual(rc_d, 0)
        did = json.loads(out_d)["task_id"]
        ddir = self.state_dir / "tasks" / did
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=5)
        dmeta = swarmer.read_json(ddir / "meta.json")
        dmeta["watcher_pid"] = dead_proc.pid
        swarmer.atomic_write_json(ddir / "meta.json", dmeta)

        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_dw, out_dw, err_dw = _run_cli(["wait", did, "--poll", "1"])
            rpc_mock.assert_not_called()
        self.assertEqual(rc_dw, 4)
        self.assertIn("chain_runner_exited", out_dw + err_dw)
        dstopped = swarmer.read_json(ddir / "STOPPED.json")
        self.assertEqual(dstopped["reason"], "chain_runner_exited")

    def test_chain_run_dry_run_dag_validation_and_cycles(self) -> None:
        # 1. 2-layer fan-in: [api, ui] -> e2e
        p_2l = self._write_spec(
            "dag2.json",
            {
                "name": "two-layer",
                "steps": [
                    {"id": "api", "title": "API", "brief": "Build API"},
                    {"id": "ui", "title": "UI", "brief": "Build UI"},
                    {"id": "e2e", "title": "E2E", "brief": "Run E2E", "depends_on": ["api", "ui"]},
                ],
            },
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc, out, err = _run_cli(["chain", "run", str(p_2l), "--dry-run"])
            rpc_mock.assert_not_called()
        self.assertEqual(rc, 0, msg=err)
        d2 = json.loads(out)
        self.assertTrue(d2["valid"])
        self.assertEqual(d2["layers"], [["api", "ui"], ["e2e"]])

        # 2. 3-layer diamond: root -> [api, ui] -> e2e
        p_3l = self._write_spec(
            "dag3.json",
            {
                "name": "diamond",
                "steps": [
                    {"id": "root", "title": "Root", "brief": "Schema"},
                    {"id": "api", "title": "API", "brief": "Build API", "depends_on": ["root"]},
                    {"id": "ui", "title": "UI", "brief": "Build UI", "depends_on": ["root"]},
                    {"id": "e2e", "title": "E2E", "brief": "Run E2E", "depends_on": ["api", "ui"]},
                ],
            },
        )
        rc3, out3, err3 = _run_cli(["chain", "run", str(p_3l), "--dry-run"])
        self.assertEqual(rc3, 0, msg=err3)
        self.assertEqual(json.loads(out3)["layers"], [["root"], ["api", "ui"], ["e2e"]])

        # 3. Cycles (A -> B -> A and self-loop A -> A) -> exit 2
        p_cyc = self._write_spec(
            "cycle2.json",
            {
                "name": "cyc2",
                "steps": [
                    {"id": "a", "title": "A", "brief": "A", "depends_on": ["b"]},
                    {"id": "b", "title": "B", "brief": "B", "depends_on": ["a"]},
                ],
            },
        )
        rc_c2, _, err_c2 = _run_cli(["chain", "run", str(p_cyc), "--dry-run"])
        self.assertEqual(rc_c2, 2)
        self.assertIn("dependency_cycle", err_c2)

        p_self = self._write_spec(
            "self.json",
            {
                "name": "self",
                "steps": [{"id": "a", "title": "A", "brief": "A", "depends_on": ["a"]}],
            },
        )
        rc_cs, _, err_cs = _run_cli(["chain", "run", str(p_self), "--dry-run"])
        self.assertEqual(rc_cs, 2)
        self.assertIn("dependency_cycle", err_cs)

        # 4. Unknown dep / missing brief / bad step ID -> exit 2
        bad_specs = [
            (
                "unk.json",
                {"name": "unk", "steps": [{"id": "a", "title": "A", "brief": "A", "depends_on": ["ghost"]}]},
                "unknown_dependency",
            ),
            (
                "nobrief.json",
                {"name": "nb", "steps": [{"id": "a", "title": "A", "brief": "   "}]},
                "missing_brief",
            ),
            (
                "badid.json",
                {"name": "bi", "steps": [{"id": "../bad!", "title": "A", "brief": "A"}]},
                "invalid_step_id",
            ),
        ]
        for fname, spec, expected_err in bad_specs:
            bp = self._write_spec(fname, spec)
            rc_b, _, err_b = _run_cli(["chain", "run", str(bp), "--dry-run"])
            self.assertEqual(rc_b, 2, msg=fname)
            self.assertIn(expected_err, err_b, msg=fname)

    def test_chain_end_to_end_run_status_list_wait_and_cancel(self) -> None:
        _init_git_repo(self.workspace)
        spec_path = self._write_spec(
            "e2e.json",
            {
                "name": "e2e-pipeline",
                "defaults": {"mode": "single", "worktree": True},
                "steps": [
                    {"id": "api", "title": "API", "brief": "Add api module"},
                    {"id": "tests", "title": "Tests", "brief": "Add tests", "depends_on": ["api"]},
                ],
            },
        )

        # 1. Start chain run (Layer 0 launched immediately, Layer 1 queued)
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-e2e-api"}}
        ):
            rc_run, out_run, err_run = _run_cli(
                [
                    "chain",
                    "run",
                    str(spec_path),
                    "--auto-merge",
                    "--merge-strategy",
                    "default",
                    "--cwd",
                    str(self.workspace),
                ]
            )
        self.assertEqual(rc_run, 0, msg=err_run)
        run_info = json.loads(out_run)
        chain_id = run_info["chain_id"]
        api_tid = run_info["tasks"]["api"]
        tests_tid = run_info["tasks"]["tests"]
        self.assertEqual(run_info["layers"], [["api"], ["tests"]])
        self.assertEqual(run_info["launched"], [api_tid])
        self.assertEqual(run_info["queued"], [tests_tid])

        # 2. chain status & chain list show the chain cleanly
        with mock.patch.object(
            swarmer,
            "conversation_rpc",
            return_value={"state": {"runState": "RUN_STATE_RUNNING"}, "conversations": []},
        ):
            rc_st, out_st, err_st = _run_cli(["chain", "status", chain_id])
        self.assertEqual(rc_st, 0, msg=err_st)
        st_obj = json.loads(out_st)
        self.assertEqual(st_obj["state"], "running")
        self.assertEqual(st_obj["counts"]["queued"], 1)
        self.assertEqual(st_obj["counts"]["running"], 1)

        rc_ls, out_ls, err_ls = _run_cli(["chain", "list", "--cwd", str(self.workspace)])
        self.assertEqual(rc_ls, 0, msg=err_ls)
        chains_list = json.loads(out_ls)["chains"]
        self.assertTrue(any(c["chain_id"] == chain_id for c in chains_list))

        # 3. Complete api -> deterministically step tests -> complete tests -> chain wait returns 0
        api_meta = swarmer.read_json(self.state_dir / "tasks" / api_tid / "meta.json")
        self._commit_and_complete(api_meta, "svc.py", "VAL = 42\n", summary="Added svc.py")

        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-e2e-tests"}}
        ):
            step_res = swarmer_chain.step_queued_task(tests_tid, spawn_fn=swarmer._execute_spawn)
        self.assertEqual(step_res["state"], "launched")
        self.assertTrue((self.workspace / "svc.py").exists())

        tests_meta = swarmer.read_json(self.state_dir / "tasks" / tests_tid / "meta.json")
        self._commit_and_complete(tests_meta, "test_svc.py", "assert True\n", summary="Added test_svc.py")

        with mock.patch.object(
            swarmer,
            "conversation_rpc",
            return_value={"state": {"runState": "RUN_STATE_IDLE"}, "conversations": []},
        ):
            rc_cw, out_cw, err_cw = _run_cli(["chain", "wait", chain_id, "--poll", "1"])
        self.assertEqual(rc_cw, 0, msg=err_cw)
        self.assertIn("done:ok", out_cw)
        self.assertIn("Added svc.py", out_cw)
        self.assertIn("Added test_svc.py", out_cw)

        # 4. chain cancel cancels queued steps FIRST, then running steps
        spec2 = self._write_spec(
            "cancel_chain.json",
            {
                "name": "cancel-me",
                "defaults": {"mode": "single"},
                "steps": [
                    {"id": "s1", "title": "S1", "brief": "Step 1"},
                    {"id": "s2", "title": "S2", "brief": "Step 2", "depends_on": ["s1"]},
                ],
            },
        )
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-cancel-s1"}}
        ):
            rc_r2, out_r2, _ = _run_cli(["chain", "run", str(spec2), "--cwd", str(self.workspace)])
        self.assertEqual(rc_r2, 0)
        run2 = json.loads(out_r2)
        c2_id = run2["chain_id"]
        s1_tid = run2["tasks"]["s1"]
        s2_tid = run2["tasks"]["s2"]

        def fake_cancel_rpc(method: str, body: dict) -> dict:
            if method == "ListConversations":
                return {"conversations": []}
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_cancel_rpc):
            rc_cc, out_cc, err_cc = _run_cli(["chain", "cancel", c2_id, "--reason", "abort pipeline"])
        self.assertEqual(rc_cc, 0, msg=err_cc)
        cc_data = json.loads(out_cc)
        self.assertEqual(cc_data["cancelled_queued"], [s2_tid])
        self.assertEqual(cc_data["cancelled_running"], [s1_tid])
        self.assertEqual([r["phase"] for r in cc_data["results"]], ["queued", "running"])
        self.assertEqual(swarmer.read_json(self.state_dir / "tasks" / s2_tid / "STOPPED.json")["error_class"], "cancelled")
        self.assertEqual(swarmer.read_json(self.state_dir / "tasks" / s1_tid / "STOPPED.json")["error_class"], "cancelled")

    def test_status_inspect_stats_and_offline_bootstrap_render_queued_without_rpc(self) -> None:
        self._create_task("t-obs-up", "c-obs-up", title="Upstream")
        rc_q, out_q, err_q = _run_cli(
            [
                "spawn",
                "--title",
                "Queued observer",
                "--depends-on",
                "t-obs-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Waiting task",
            ]
        )
        self.assertEqual(rc_q, 0, msg=err_q)
        qid = json.loads(out_q)["task_id"]

        # 1. status (only call RPC for t-obs-up? Wait: mock RPC to verify NEVER called for queued task!)
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / "t-obs-up" / "DONE.json",
            {"schema_version": 1, "status": "ok", "summary": "done"},
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_s, out_s, err_s = _run_cli(["status", "--cwd", str(self.workspace)])
            self.assertEqual(rc_s, 0, msg=err_s)
            rpc_mock.assert_not_called()
        st_tasks = {t["task_id"]: t for t in json.loads(out_s)["tasks"]}
        self.assertIn("queued", st_tasks[qid]["state"])
        self.assertIn("t-obs-up", st_tasks[qid]["state"])
        self.assertIsNone(st_tasks[qid]["link"])

        # 2. inspect renders queued task without RPC
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_i, out_i, err_i = _run_cli(["inspect", qid])
            self.assertEqual(rc_i, 0, msg=err_i)
            rpc_mock.assert_not_called()
        insp = json.loads(out_i)
        self.assertEqual(insp["live"]["state"], "queued")
        self.assertEqual(insp["live"]["depends_on"], ["t-obs-up"])
        self.assertIsNone(insp["link"])
        self.assertEqual(insp["tokens"], {})

        # 3. stats counts queued separately from running and preserves success_rate_pct denominator
        rc_st, out_st, err_st = _run_cli(["stats", "--cwd", str(self.workspace)])
        self.assertEqual(rc_st, 0, msg=err_st)
        stats = json.loads(out_st)
        self.assertEqual(stats["queued"], 1)
        self.assertEqual(stats["running"], 0)
        self.assertEqual(stats["done_ok"], 1)
        self.assertEqual(stats["success_rate_pct"], 100.0)

        # 4. offline build_bootstrap_digest(offline=True) renders queued task without RPC
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            digest = swarmer_ops.build_bootstrap_digest(
                self.workspace,
                project_id="proj-chains",
                offline=True,
            )
            rpc_mock.assert_not_called()
        active_by_id = {t["task_id"]: t for t in digest["active_tasks"]}
        self.assertIn(qid, active_by_id)
        self.assertIn("queued", active_by_id[qid]["status"])
        self.assertIn("t-obs-up", active_by_id[qid]["status"])
        self.assertIsNone(active_by_id[qid]["link"])

    def test_429_cooldown_wait_single_retry_and_cancel_during_sleep(self) -> None:
        self._create_task("t-429-up", "c-429-up", title="Upstream")
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / "t-429-up" / "DONE.json",
            {"schema_version": 1, "status": "ok", "summary": "ok"},
        )

        # Case A: exit 8 -> sleeps remaining_seconds -> single retry succeeds
        rc_q, out_q, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Retry once",
                "--depends-on",
                "t-429-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Handle 429",
            ]
        )
        self.assertEqual(rc_q, 0)
        qid = json.loads(out_q)["task_id"]

        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky_spawn(**_kwargs) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                sys.stderr.write(json.dumps({"error": "model_in_cooldown", "cooldown": {"remaining_seconds": 5}}))
                return 8
            return 0

        res = swarmer_chain.step_queued_task(
            qid,
            spawn_fn=flaky_spawn,
            sleep_fn=lambda s: sleeps.append(s),
        )
        self.assertEqual(res["state"], "launched")
        self.assertEqual(calls["n"], 2)
        self.assertAlmostEqual(sum(sleeps), 5.0)
        self.assertTrue(all(s <= 2.0 for s in sleeps))

        # Case B: retry STILL returns 8 -> stops with quota_429 after exactly 2 attempts
        rc_q2, out_q2, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Still 429",
                "--depends-on",
                "t-429-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Fail on second 429",
            ]
        )
        self.assertEqual(rc_q2, 0)
        qid2 = json.loads(out_q2)["task_id"]
        calls2 = {"n": 0}

        def always_429(**_kwargs) -> int:
            calls2["n"] += 1
            sys.stderr.write(json.dumps({"error": "model_in_cooldown", "cooldown": {"remaining_seconds": 3}}))
            return 8

        res2 = swarmer_chain.step_queued_task(qid2, spawn_fn=always_429, sleep_fn=lambda _s: None)
        self.assertEqual(res2["state"], "stopped")
        self.assertEqual(res2["error_class"], "quota_429")
        self.assertEqual(calls2["n"], 2)

        # Case C: cancel written during cooldown sleep stops before retry
        rc_q3, out_q3, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Cancel during sleep",
                "--depends-on",
                "t-429-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Cancel mid-cooldown",
            ]
        )
        self.assertEqual(rc_q3, 0)
        qid3 = json.loads(out_q3)["task_id"]
        qdir3 = self.state_dir / "tasks" / qid3
        calls3 = {"n": 0}

        def spawn_then_cancel(**_kwargs) -> int:
            calls3["n"] += 1
            sys.stderr.write(json.dumps({"error": "model_in_cooldown", "cooldown": {"remaining_seconds": 6}}))
            return 8

        def cancel_on_sleep(_s: float) -> None:
            swarmer.atomic_write_json(
                qdir3 / "STOPPED.json",
                {"error_class": "cancelled", "reason": "user_cancelled"},
            )

        res3 = swarmer_chain.step_queued_task(qid3, spawn_fn=spawn_then_cancel, sleep_fn=cancel_on_sleep)
        self.assertEqual(res3["state"], "cancelled")
        self.assertEqual(calls3["n"], 1)

    def test_per_repo_merge_lock_deduplicates_fan_out_siblings(self) -> None:
        import threading

        _init_git_repo(self.workspace)
        up = self._spawn_wt("Shared root", "c-fan-root")
        up_id = up["task_id"]
        self._commit_and_complete(up, "shared.txt", "shared=1\n", summary="Shared change")

        rc_a, out_a, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Sibling A",
                "--depends-on",
                up_id,
                "--auto-merge-deps",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Sibling A work",
            ]
        )
        rc_b, out_b, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Sibling B",
                "--depends-on",
                up_id,
                "--auto-merge-deps",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Sibling B work",
            ]
        )
        self.assertEqual(rc_a, 0)
        self.assertEqual(rc_b, 0)
        tid_a = json.loads(out_a)["task_id"]
        tid_b = json.loads(out_b)["task_id"]

        merge_calls = {"n": 0}
        merge_lock = threading.Lock()
        barrier = threading.Barrier(2)
        results: dict[str, dict] = {}

        def counting_merge(*args, **kwargs):
            with merge_lock:
                merge_calls["n"] += 1
            time.sleep(0.05)
            return swarmer_git.merge_worktree(*args, **kwargs)

        def run_sibling(tid: str) -> None:
            barrier.wait(timeout=5)
            results[tid] = swarmer_chain.step_queued_task(
                tid,
                spawn_fn=lambda **_kw: 0,
                merge_fn=counting_merge,
            )

        t1 = threading.Thread(target=run_sibling, args=(tid_a,))
        t2 = threading.Thread(target=run_sibling, args=(tid_b,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(results[tid_a]["state"], "launched")
        self.assertEqual(results[tid_b]["state"], "launched")
        self.assertEqual(merge_calls["n"], 1)
        merged_flags = sorted(
            [
                bool(results[tid_a]["merged_dependencies"][0]["merged"]),
                bool(results[tid_b]["merged_dependencies"][0]["merged"]),
            ]
        )
        self.assertEqual(merged_flags, [False, True])
        self.assertEqual(
            results[tid_a]["merged_dependencies"][0]["merged_commit"],
            results[tid_b]["merged_dependencies"][0]["merged_commit"],
        )

    def test_cancel_during_merge_lock_stale_recovery_and_fresh_lock_ts(self) -> None:
        import threading

        _init_git_repo(self.workspace)
        up = self._spawn_wt("Lock race root", "c-mlr-up")
        up_id = up["task_id"]
        self._commit_and_complete(up, "race.txt", "v1\n", summary="Root ready")
        main_sha_before = _git(self.workspace, "rev-parse", "HEAD")

        rc_q, out_q, err_q = _run_cli(
            [
                "spawn",
                "--title",
                "Cancel while waiting mlock",
                "--depends-on",
                up_id,
                "--auto-merge-deps",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Wait on merge lock",
            ]
        )
        self.assertEqual(rc_q, 0, msg=err_q)
        qid = json.loads(out_q)["task_id"]
        qdir = self.state_dir / "tasks" / qid

        # 1. Hold per-repo merge lock, start step_queued_task, cancel downstream while waiting, release
        mlock = swarmer_chain.merge_lock_path(self.workspace)
        self.assertTrue(swarmer_chain.acquire_file_lock(mlock, stale_seconds=300.0))
        merge_spy = mock.Mock(side_effect=swarmer_git.merge_worktree)
        spawn_spy = mock.Mock(return_value=0)
        holder: dict[str, dict] = {}

        def _worker() -> None:
            holder["res"] = swarmer_chain.step_queued_task(
                qid,
                spawn_fn=spawn_spy,
                merge_fn=merge_spy,
            )

        th = threading.Thread(target=_worker)
        th.start()
        time.sleep(0.15)
        swarmer.atomic_write_json(
            qdir / "STOPPED.json",
            {"error_class": "cancelled", "reason": "cancelled_during_merge_wait"},
        )
        swarmer_chain.release_file_lock(mlock)
        th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertEqual(holder["res"]["state"], "cancelled")
        merge_spy.assert_not_called()
        spawn_spy.assert_not_called()
        self.assertEqual(_git(self.workspace, "rev-parse", "HEAD"), main_sha_before)

        # 2. Stale lock recovery: dead PID and expired age
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=5)
        stale_pid_lock = self.state_dir / "locks" / "stale-pid.lock"
        swarmer.atomic_write_json(
            stale_pid_lock,
            {"pid": dead_proc.pid, "created_ts": time.time()},
        )
        self.assertTrue(
            swarmer_chain.acquire_file_lock(stale_pid_lock, stale_seconds=300.0, wait_seconds=0.5)
        )
        swarmer_chain.release_file_lock(stale_pid_lock)

        stale_age_lock = self.state_dir / "locks" / "stale-age.lock"
        swarmer.atomic_write_json(
            stale_age_lock,
            {"pid": os.getpid(), "created_ts": time.time() - 600.0},
        )
        self.assertTrue(
            swarmer_chain.acquire_file_lock(stale_age_lock, stale_seconds=60.0, wait_seconds=0.5)
        )
        swarmer_chain.release_file_lock(stale_age_lock)

        # 3. Fresh created_ts stamped AFTER acquiring waited lock (not before wait loop)
        wait_lock = self.state_dir / "locks" / "fresh-ts.lock"
        self.assertTrue(swarmer_chain.acquire_file_lock(wait_lock, stale_seconds=300.0))

        def _release_later() -> None:
            time.sleep(0.25)
            swarmer_chain.release_file_lock(wait_lock)

        t_rel = threading.Thread(target=_release_later)
        wait_started = time.time()
        t_rel.start()
        acquired = swarmer_chain.acquire_file_lock(
            wait_lock, stale_seconds=300.0, wait_seconds=2.0, poll=0.02
        )
        t_rel.join(timeout=5)
        self.assertTrue(acquired)
        lock_data = swarmer.read_json(wait_lock)
        self.assertGreaterEqual(lock_data["created_ts"], wait_started + 0.2)
        swarmer_chain.release_file_lock(wait_lock)

    def test_layer0_launch_failure_status_wait_and_chain_wait_including_remote(self) -> None:
        # 1. Local Layer-0 launch failure populates model and does not crash status/wait/chain wait
        res_local, rc_local = swarmer_chain.execute_chain_run(
            {
                "name": "fail-local-l0",
                "steps": [{"id": "s0", "title": "Fail L0", "mode": "single", "brief": "Boom"}],
            },
            cwd=str(self.workspace),
            project_id="proj-chains",
            start_watcher=False,
            spawn_fn=lambda **_kw: 6,
        )
        self.assertEqual(rc_local, 4)
        local_cid = res_local["chain_id"]
        local_tid = res_local["tasks"]["s0"]
        local_meta = swarmer.read_json(self.state_dir / "tasks" / local_tid / "meta.json")
        self.assertTrue(local_meta.get("model"))

        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_st, out_st, err_st = _run_cli(["status", "--cwd", str(self.workspace)])
            self.assertEqual(rc_st, 0, msg=err_st)
            rpc_mock.assert_not_called()
            rc_w, out_w, err_w = _run_cli(["wait", local_tid, "--poll", "1"])
            self.assertEqual(rc_w, 4, msg=err_w)
            self.assertIn("chain_launch_failed", out_w + err_w)
            rc_cw, out_cw, err_cw = _run_cli(["chain", "wait", local_cid, "--poll", "1"])
            self.assertEqual(rc_cw, 4, msg=err_cw)
            self.assertIn("failed", out_cw)
            rpc_mock.assert_not_called()

        # 2. Failed remote Layer-0 task (missing target, empty cid) does not crash status/inspect/wait/chain wait
        res_rem, rc_rem = swarmer_chain.execute_chain_run(
            {
                "name": "fail-remote-l0",
                "steps": [
                    {
                        "id": "r0",
                        "title": "Remote L0",
                        "mode": "single",
                        "execution_target": "missing-remote",
                        "brief": "Remote boom",
                    }
                ],
            },
            cwd=str(self.workspace),
            project_id="proj-chains",
            start_watcher=False,
            spawn_fn=lambda **_kw: 2,
        )
        self.assertEqual(rc_rem, 4)
        rem_cid = res_rem["chain_id"]
        rem_tid = res_rem["tasks"]["r0"]

        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock, mock.patch.object(
            swarmer_remote, "_ssh_python"
        ) as ssh_mock:
            rc_st2, _, err_st2 = _run_cli(["status", "--cwd", str(self.workspace)])
            self.assertEqual(rc_st2, 0, msg=err_st2)
            rc_i2, out_i2, err_i2 = _run_cli(["inspect", rem_tid])
            self.assertEqual(rc_i2, 0, msg=err_i2)
            self.assertNotEqual(json.loads(out_i2)["live"]["state"], "queued")
            rc_w2, out_w2, err_w2 = _run_cli(["wait", rem_tid, "--poll", "1"])
            self.assertEqual(rc_w2, 4, msg=err_w2)
            self.assertIn("chain_launch_failed", out_w2 + err_w2)
            rc_cw2, out_cw2, err_cw2 = _run_cli(["chain", "wait", rem_cid, "--poll", "1"])
            self.assertEqual(rc_cw2, 4, msg=err_cw2)
            self.assertIn("failed", out_cw2)
            rpc_mock.assert_not_called()
            ssh_mock.assert_not_called()

    def test_stopped_queued_inspect_remote_queued_cancel_and_chain_cancel_failure(self) -> None:
        self._create_task("t-sq-up", "c-sq-up", title="Upstream")
        rc_q, out_q, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Queued stopped inspect",
                "--depends-on",
                "t-sq-up",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Inspect me",
            ]
        )
        self.assertEqual(rc_q, 0)
        qid = json.loads(out_q)["task_id"]
        qdir = self.state_dir / "tasks" / qid

        # 1. STOPPED.json present while meta.json still has queued=True, launched=False, conversation_id=""
        swarmer.atomic_write_json(
            qdir / "STOPPED.json",
            {"error_class": "dependency_failed", "reason": "upstream_failed"},
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_i, out_i, err_i = _run_cli(["inspect", qid])
            self.assertEqual(rc_i, 0, msg=err_i)
            rpc_mock.assert_not_called()
        self.assertNotEqual(json.loads(out_i)["live"]["state"], "queued")

        # 2. Cancel on a queued remote task preserves execution_target with zero RPC/SSH
        rem_qid = "t-queued-rem-1"
        rem_dir = self.state_dir / "tasks" / rem_qid
        rem_dir.mkdir(parents=True, exist_ok=True)
        swarmer.atomic_write_json(
            rem_dir / "meta.json",
            {
                "task_id": rem_qid,
                "title": "Queued remote",
                "state": "queued",
                "queued": True,
                "launched": False,
                "conversation_id": "",
                "execution_target": "cloud-qa",
                "project_id": "proj-chains",
                "project_key": swarmer_common.project_key("proj-chains", str(self.workspace.resolve())),
                "cwd": str(self.workspace.resolve()),
                "mode": "single",
                "access": "rw",
                "model": "gemini-helium-xhigh",
                "depends_on": ["t-sq-up"],
                "watcher_pid": 0,
                "created_ts": time.time(),
            },
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock, mock.patch.object(
            swarmer_remote, "_ssh_python"
        ) as ssh_mock:
            rc_c, out_c, err_c = _run_cli(["cancel", rem_qid, "--reason", "stop remote queue"])
            self.assertEqual(rc_c, 0, msg=err_c)
            rpc_mock.assert_not_called()
            ssh_mock.assert_not_called()
        c_res = json.loads(out_c)
        self.assertTrue(c_res["ok"])
        self.assertTrue(c_res["queued"])
        self.assertEqual(c_res["execution_target"], "cloud-qa")
        self.assertEqual(swarmer.read_json(rem_dir / "STOPPED.json")["error_class"], "cancelled")

        # 3. chain cancel propagates exit 1 when cancel fails, and treats rc=7 as skipped (ok=True)
        spec_c = self._write_spec(
            "cancel_fail.json",
            {
                "name": "cancel-fail",
                "defaults": {"mode": "single"},
                "steps": [{"id": "s1", "title": "S1", "brief": "Run"}],
            },
        )
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-cf-1"}}
        ):
            rc_r, out_r, _ = _run_cli(["chain", "run", str(spec_c), "--cwd", str(self.workspace)])
        self.assertEqual(rc_r, 0)
        chain_id = json.loads(out_r)["chain_id"]
        s1_tid = json.loads(out_r)["tasks"]["s1"]

        with mock.patch.object(swarmer, "_cancel_task_impl", return_value=(1, {"ok": False})):
            rc_cc_fail, out_cc_fail, _ = _run_cli(["chain", "cancel", chain_id])
        self.assertEqual(rc_cc_fail, 1)
        cc_fail_obj = json.loads(out_cc_fail)
        self.assertFalse(cc_fail_obj["ok"])
        self.assertEqual(len(cc_fail_obj["failed"]), 1)
        self.assertEqual(cc_fail_obj["failed"][0]["task_id"], s1_tid)

        skip_res = swarmer_chain.cancel_chain_tasks(chain_id, lambda _tid, _rsn: 7, reason="already done")
        self.assertTrue(skip_res["ok"])
        self.assertEqual(skip_res["exit_code"], 0)
        self.assertIn(s1_tid, skip_res["skipped"])

    def test_chain_dry_run_three_cycle_relative_brief_stdin_and_external_dep(self) -> None:
        # 1. 3-cycle a -> b -> c -> a -> exit 2
        p_3cyc = self._write_spec(
            "cycle3.json",
            {
                "name": "cyc3",
                "steps": [
                    {"id": "a", "title": "A", "brief": "A", "depends_on": ["c"]},
                    {"id": "b", "title": "B", "brief": "B", "depends_on": ["a"]},
                    {"id": "c", "title": "C", "brief": "C", "depends_on": ["b"]},
                ],
            },
        )
        rc_c3, _, err_c3 = _run_cli(["chain", "run", str(p_3cyc), "--dry-run"])
        self.assertEqual(rc_c3, 2)
        self.assertIn("dependency_cycle", err_c3)

        # 2. Relative brief_file resolved against spec file dir AND stdin `-` with --cwd
        spec_dir = self.root / "specs"
        briefs_dir = spec_dir / "briefs"
        briefs_dir.mkdir(parents=True)
        (briefs_dir / "step1.md").write_text("Step one brief from file.\n", encoding="utf-8")

        p_rel = spec_dir / "rel_spec.json"
        p_rel.write_text(
            json.dumps(
                {
                    "name": "rel-brief",
                    "steps": [{"id": "s1", "title": "S1", "brief_file": "briefs/step1.md"}],
                }
            ),
            encoding="utf-8",
        )
        rc_rel, out_rel, err_rel = _run_cli(["chain", "run", str(p_rel), "--dry-run"])
        self.assertEqual(rc_rel, 0, msg=err_rel)
        self.assertTrue(json.loads(out_rel)["valid"])

        stdin_spec = json.dumps(
            {
                "name": "stdin-rel",
                "steps": [{"id": "s1", "title": "S1", "brief_file": "briefs/step1.md"}],
            }
        )
        with mock.patch("sys.stdin", io.StringIO(stdin_spec)):
            rc_in, out_in, err_in = _run_cli(
                ["chain", "run", "-", "--dry-run", "--cwd", str(spec_dir)]
            )
        self.assertEqual(rc_in, 0, msg=err_in)
        self.assertTrue(json.loads(out_in)["valid"])

        # 3. External existing task_id dependency
        self._create_task("ext-task-99", "c-ext-99", title="Existing external")
        p_ext = self._write_spec(
            "ext_dep.json",
            {
                "name": "ext-dep",
                "steps": [
                    {"id": "after", "title": "After ext", "brief": "Run after ext", "depends_on": ["ext-task-99"]},
                    {"id": "final", "title": "Final", "brief": "Finalize", "depends_on": ["after"]},
                ],
            },
        )
        rc_ext, out_ext, err_ext = _run_cli(["chain", "run", str(p_ext), "--dry-run"])
        self.assertEqual(rc_ext, 0, msg=err_ext)
        ext_obj = json.loads(out_ext)
        self.assertTrue(ext_obj["valid"])
        self.assertEqual(ext_obj["layers"], [["after"], ["final"]])
        self.assertEqual(ext_obj["steps"][0]["external_depends_on"], ["ext-task-99"])

    def test_chain_wait_and_multi_wait_queued_transitions_and_any(self) -> None:
        # 1. chain wait transitions a queued step -> launched -> done inside the wait loop
        spec = self._write_spec(
            "cw_trans.json",
            {
                "name": "cw-trans",
                "defaults": {"mode": "single"},
                "steps": [
                    {"id": "s1", "title": "S1", "brief": "First"},
                    {"id": "s2", "title": "S2", "brief": "Second", "depends_on": ["s1"]},
                ],
            },
        )
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-cw-s1"}}
        ):
            rc_r, out_r, err_r = _run_cli(["chain", "run", str(spec), "--cwd", str(self.workspace)])
        self.assertEqual(rc_r, 0, msg=err_r)
        run_obj = json.loads(out_r)
        chain_id = run_obj["chain_id"]
        s1_tid = run_obj["tasks"]["s1"]
        s2_tid = run_obj["tasks"]["s2"]
        s1_dir = self.state_dir / "tasks" / s1_tid
        s2_dir = self.state_dir / "tasks" / s2_tid

        cw_ticks = {"n": 0}

        def cw_sleep(_sec: float) -> None:
            cw_ticks["n"] += 1
            if cw_ticks["n"] == 1:
                swarmer.atomic_write_json(
                    s1_dir / "DONE.json",
                    {"schema_version": 1, "status": "ok", "summary": "S1_DONE"},
                )
                swarmer.atomic_write_text(s1_dir / "report.md", "S1_DONE\n")
            elif cw_ticks["n"] == 2:
                m2 = swarmer.read_json(s2_dir / "meta.json")
                m2["queued"] = False
                m2["launched"] = True
                m2["conversation_id"] = "c-cw-s2"
                m2["state"] = "active"
                swarmer.atomic_write_json(s2_dir / "meta.json", m2)
            elif cw_ticks["n"] == 3:
                swarmer.atomic_write_json(
                    s2_dir / "DONE.json",
                    {"schema_version": 1, "status": "ok", "summary": "S2_TRANSITION_DONE"},
                )
                swarmer.atomic_write_text(s2_dir / "report.md", "S2_TRANSITION_DONE\n")

        def running_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            return {"conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch(
            "time.sleep", side_effect=cw_sleep
        ):
            rc_cw, out_cw, err_cw = _run_cli(["chain", "wait", chain_id, "--poll", "1"])
        self.assertEqual(rc_cw, 0, msg=err_cw)
        self.assertIn("done:ok", out_cw)
        self.assertIn("S1_DONE", out_cw)
        self.assertIn("S2_TRANSITION_DONE", out_cw)
        self.assertGreaterEqual(cw_ticks["n"], 3)

        # 2. Multi-task wait with queued + running: wait-all transitions queued -> launched -> done
        self._create_task("t-mw-run", "c-mw-run", title="Running sibling")
        rc_mq, out_mq, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Queued sibling",
                "--depends-on",
                "t-mw-run",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Wait with sibling",
            ]
        )
        self.assertEqual(rc_mq, 0)
        mw_qid = json.loads(out_mq)["task_id"]
        mw_rdir = self.state_dir / "tasks" / "t-mw-run"
        mw_qdir = self.state_dir / "tasks" / mw_qid
        mw_ticks = {"n": 0}

        def mw_sleep(_sec: float) -> None:
            mw_ticks["n"] += 1
            if mw_ticks["n"] == 1:
                swarmer.atomic_write_json(
                    mw_rdir / "DONE.json",
                    {"schema_version": 1, "status": "ok", "summary": "MW_RUN_OK"},
                )
                swarmer.atomic_write_text(mw_rdir / "report.md", "MW_RUN_OK\n")
            elif mw_ticks["n"] == 2:
                mq = swarmer.read_json(mw_qdir / "meta.json")
                mq["queued"] = False
                mq["launched"] = True
                mq["conversation_id"] = "c-mw-q"
                mq["state"] = "active"
                swarmer.atomic_write_json(mw_qdir / "meta.json", mq)
            elif mw_ticks["n"] == 3:
                swarmer.atomic_write_json(
                    mw_qdir / "DONE.json",
                    {"schema_version": 1, "status": "ok", "summary": "MW_QUEUED_OK"},
                )
                swarmer.atomic_write_text(mw_qdir / "report.md", "MW_QUEUED_OK\n")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch(
            "time.sleep", side_effect=mw_sleep
        ):
            rc_mw, out_mw, err_mw = _run_cli(["wait", "t-mw-run", mw_qid, "--poll", "1"])
        self.assertEqual(rc_mw, 0, msg=err_mw)
        self.assertIn("MW_RUN_OK", out_mw)
        self.assertIn("MW_QUEUED_OK", out_mw)

        # 3. Multi-task wait --any returns immediately when first task finishes while sibling is queued
        self._create_task("t-any-fast", "c-any-fast", title="Fast sibling")
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / "t-any-fast" / "DONE.json",
            {"schema_version": 1, "status": "ok", "summary": "FAST_FIRST"},
        )
        swarmer.atomic_write_text(self.state_dir / "tasks" / "t-any-fast" / "report.md", "FAST_FIRST\n")
        rc_aq, out_aq, _ = _run_cli(
            [
                "spawn",
                "--title",
                "Still queued sibling",
                "--depends-on",
                "t-any-fast",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Stay queued",
            ]
        )
        self.assertEqual(rc_aq, 0)
        any_qid = json.loads(out_aq)["task_id"]
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_any, out_any, err_any = _run_cli(["wait", "t-any-fast", any_qid, "--any", "--poll", "1"])
            rpc_mock.assert_not_called()
        self.assertEqual(rc_any, 0, msg=err_any)
        self.assertIn("FAST_FIRST", out_any)
        self.assertIn("queued", out_any)


class TestSwarmerTemplatesAndBudgets(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-v15",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-v15",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_task(
        self,
        task_id: str,
        conv_id: str,
        *,
        title: str | None = None,
        extra_meta: dict | None = None,
    ) -> Path:
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        meta = {
            "task_id": task_id,
            "title": title or task_id,
            "conversation_id": conv_id,
            "execution_target": "local",
            "project_id": "proj-v15",
            "project_key": swarmer_common.project_key("proj-v15", str(self.workspace.resolve())),
            "cwd": str(self.workspace.resolve()),
            "mode": "single",
            "access": "rw",
            "model": "gemini-helium-xhigh",
            "created_ts": time.time(),
            "created_at": swarmer_common.now_iso(),
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        if conv_id:
            swarmer.atomic_write_json(
                self.state_dir / "by_conv" / f"{conv_id}.json",
                {"task_id": task_id, "task_dir": str(tdir)},
            )
        return tdir

    def _write_tpl(self, base_dir: Path, name: str, doc: dict | str) -> Path:
        base_dir.mkdir(parents=True, exist_ok=True)
        p = base_dir / f"{name}.json"
        if isinstance(doc, str):
            p.write_text(doc, encoding="utf-8")
        else:
            p.write_text(json.dumps(doc), encoding="utf-8")
        return p

    def test_builtin_templates_render_valid_dags(self) -> None:
        expected_layers = {
            "research-implement": [["research"], ["implement"]],
            "plan-build-verify": [["plan"], ["build"], ["verify"]],
            "fanout-integrate": [["track_part_a", "track_part_b"], ["integrate"]],
            "audit-fix-reaudit": [["audit"], ["fix"], ["reaudit"]],
        }
        for name, layers in expected_layers.items():
            rendered = swarmer_templates.render_template(
                name,
                variables={"goal": "Ship v1.5"},
                cwd=self.workspace,
            )
            val = swarmer_chain.validate_chain_spec(rendered, base_dir=self.workspace)
            self.assertTrue(val["ok"], msg=f"{name}: {val}")
            self.assertEqual(val["layers"], layers, msg=name)

        # Verify step attributes across key built-ins
        ri = {s["id"]: s for s in swarmer_templates.render_template("research-implement", {"goal": "G"})["steps"]}
        self.assertEqual((ri["research"]["mode"], ri["research"]["access"], ri["research"]["worktree"]), ("single", "ro", False))
        self.assertIs(ri["research"]["allow_single"], True)
        self.assertEqual((ri["implement"]["mode"], ri["implement"]["access"], ri["implement"]["worktree"], ri["implement"]["cross_verify"]), ("swarm", "rw", True, True))
        self.assertEqual(ri["implement"]["on_dep_failure"], "cancel")

        pbv = {s["id"]: s for s in swarmer_templates.render_template("plan-build-verify", {"goal": "G"})["steps"]}
        self.assertEqual((pbv["plan"]["mode"], pbv["plan"]["access"]), ("single", "ro"))
        self.assertIs(pbv["plan"]["allow_single"], True)
        self.assertEqual((pbv["build"]["mode"], pbv["build"]["access"], pbv["build"]["worktree"]), ("swarm", "rw", True))
        self.assertTrue(pbv["verify"]["auto_merge_deps"])
        self.assertTrue(pbv["verify"]["cross_verify"])
        self.assertEqual(pbv["verify"]["access"], "ro")

        afr = {s["id"]: s for s in swarmer_templates.render_template("audit-fix-reaudit", {"goal": "G"})["steps"]}
        self.assertEqual((afr["audit"]["mode"], afr["audit"]["access"], afr["audit"]["worktree"]), ("swarm", "ro", False))
        self.assertEqual((afr["fix"]["mode"], afr["fix"]["access"], afr["fix"]["worktree"]), ("swarm", "rw", True))
        self.assertEqual((afr["reaudit"]["mode"], afr["reaudit"]["access"], afr["reaudit"]["auto_merge_deps"]), ("swarm", "ro", True))

        # Custom tracks including whitespace and duplicate slug dedup
        fi_custom = swarmer_templates.render_template(
            "fanout-integrate",
            variables={"goal": "Parallel release", "tracks": " api , ui , docs , API "},
            cwd=self.workspace,
        )
        val_fi = swarmer_chain.validate_chain_spec(fi_custom, base_dir=self.workspace)
        self.assertTrue(val_fi["ok"], msg=val_fi)
        self.assertEqual(val_fi["layers"], [["track_api", "track_ui", "track_docs"], ["integrate"]])
        integrate_step = next(s for s in fi_custom["steps"] if s["id"] == "integrate")
        self.assertEqual(integrate_step["depends_on"], ["track_api", "track_ui", "track_docs"])
        self.assertTrue(integrate_step["auto_merge_deps"])
        self.assertTrue(integrate_step["cross_verify"])

    def test_template_cli_and_chain_run_dry_run(self) -> None:
        rc_ls, out_ls, err_ls = _run_cli(["template", "list", "--cwd", str(self.workspace)])
        self.assertEqual(rc_ls, 0, msg=err_ls)
        ls_obj = json.loads(out_ls)
        names = [t["name"] for t in ls_obj["templates"]]
        for builtin in ("research-implement", "plan-build-verify", "fanout-integrate", "audit-fix-reaudit"):
            self.assertIn(builtin, names)
        self.assertEqual(ls_obj["warnings"], [])

        rc_sh, out_sh, err_sh = _run_cli(["template", "show", "fanout-integrate", "--cwd", str(self.workspace)])
        self.assertEqual(rc_sh, 0, msg=err_sh)
        sh_obj = json.loads(out_sh)
        self.assertEqual(sh_obj["name"], "fanout-integrate")
        self.assertEqual(sh_obj["source"], "builtin")
        self.assertIn("goal", sh_obj["params"])

        out_file = self.root / "rendered" / "pipeline.json"
        rc_rn, out_rn, err_rn = _run_cli(
            [
                "template",
                "render",
                "fanout-integrate",
                "--var",
                "goal=Add endpoints",
                "--var",
                "tracks=api,ui,docs",
                "--output",
                str(out_file),
                "--cwd",
                str(self.workspace),
            ]
        )
        self.assertEqual(rc_rn, 0, msg=err_rn)
        stdout_spec = json.loads(out_rn)
        self.assertTrue(out_file.is_file())
        file_spec = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(stdout_spec, file_spec)
        self.assertEqual([s["id"] for s in file_spec["steps"]], ["track_api", "track_ui", "track_docs", "integrate"])

        # chain run --template --dry-run creates zero state files / tasks / chains
        rc_dr, out_dr, err_dr = _run_cli(
            [
                "chain",
                "run",
                "--template",
                "fanout-integrate",
                "--var",
                "goal=Dry run ship",
                "--var",
                "tracks=api,ui,docs",
                "--max-tokens",
                "50000",
                "--budget-action",
                "warn",
                "--dry-run",
                "--cwd",
                str(self.workspace),
            ]
        )
        self.assertEqual(rc_dr, 0, msg=err_dr)
        dr = json.loads(out_dr)
        self.assertTrue(dr["valid"])
        self.assertEqual(dr["template"], "fanout-integrate")
        self.assertEqual(dr["layers"], [["track_api", "track_ui", "track_docs"], ["integrate"]])
        self.assertEqual(dr["budgets"]["max_tokens"], 50000)
        self.assertEqual(dr["budgets"]["action"], "warn")
        self.assertFalse((self.state_dir / "chains").exists())
        self.assertFalse((self.state_dir / "tasks").exists())

    def test_chain_run_mutual_exclusion(self) -> None:
        spec_path = self.root / "spec.json"
        spec_path.write_text(
            json.dumps({"name": "s", "steps": [{"id": "a", "title": "A", "brief": "go"}]}),
            encoding="utf-8",
        )
        # Both positional spec and --template -> exit 2
        rc_both, _, err_both = _run_cli(
            ["chain", "run", str(spec_path), "--template", "research-implement", "--dry-run"]
        )
        self.assertEqual(rc_both, 2)
        self.assertIn("conflicting_chain_source", err_both)

        # Neither spec nor --template -> exit 2
        rc_none, _, err_none = _run_cli(["chain", "run", "--dry-run"])
        self.assertEqual(rc_none, 2)
        self.assertIn("missing_chain_source", err_none)

        # --var without --template -> exit 2
        rc_var, _, err_var = _run_cli(
            ["chain", "run", str(spec_path), "--var", "goal=hi", "--dry-run"]
        )
        self.assertEqual(rc_var, 2)
        self.assertIn("var_requires_template", err_var)

    def test_custom_template_precedence_foreach_and_malformed_skipped(self) -> None:
        proj_dir = self.workspace / ".swarmer" / "templates"
        user_dir = swarmer_common.user_config_path().parent / "templates"

        # Override built-in research-implement in BOTH user and project -> project wins
        self._write_tpl(
            user_dir,
            "research-implement",
            {
                "name": "research-implement",
                "description": "from-user",
                "params": {"goal": {"required": True}},
                "steps": [{"id": "u_step", "title": "U {{goal}}", "brief": "user"}],
            },
        )
        self._write_tpl(
            proj_dir,
            "research-implement",
            {
                "name": "research-implement",
                "description": "from-project",
                "params": {"goal": {"required": True}},
                "steps": [{"id": "p_step", "title": "P {{goal}}", "brief": "project"}],
            },
        )
        # User-only custom template with foreach_param + @foreach:<param> + partial budgets
        self._write_tpl(
            user_dir,
            "custom-services",
            {
                "name": "custom-services",
                "description": "user custom foreach",
                "params": {
                    "goal": {"required": True},
                    "services": {"required": False, "default": "auth,billing"},
                },
                "budgets": {"max_tokens": 120000, "action": "warn"},
                "steps": [
                    {
                        "id": "svc_{{item_slug}}",
                        "foreach_param": "services",
                        "title": "Service {{item}}",
                        "mode": "single",
                        "access": "rw",
                        "brief": "Update {{item}} for {{goal}}",
                    },
                    {
                        "id": "smoke",
                        "title": "Smoke test",
                        "depends_on": ["@foreach:services"],
                        "mode": "single",
                        "access": "ro",
                        "brief": "Verify {{services}}",
                    },
                ],
            },
        )
        # Malformed JSON file must NOT crash list, must emit warning, and show/render -> exit 2
        self._write_tpl(proj_dir, "broken-tpl", "{not valid json")

        rc_ls, out_ls, err_ls = _run_cli(["template", "list", "--cwd", str(self.workspace)])
        self.assertEqual(rc_ls, 0, msg=err_ls)
        ls_obj = json.loads(out_ls)
        by_name = {t["name"]: t for t in ls_obj["templates"]}
        self.assertEqual(by_name["research-implement"]["source"], "project")
        self.assertEqual(by_name["research-implement"]["description"], "from-project")
        self.assertEqual(by_name["custom-services"]["source"], "user")
        self.assertNotIn("broken-tpl", by_name)
        self.assertTrue(any("broken-tpl" in w for w in ls_obj["warnings"]))

        # Remove project override -> falls back to user override
        (proj_dir / "research-implement.json").unlink()
        sh_user = swarmer_templates.show_template("research-implement", cwd=self.workspace)
        self.assertEqual(sh_user["source"], "user")
        self.assertEqual(sh_user["description"], "from-user")

        # Explicit show & render of malformed template -> exit 2
        rc_bs, _, err_bs = _run_cli(["template", "show", "broken-tpl", "--cwd", str(self.workspace)])
        self.assertEqual(rc_bs, 2)
        self.assertIn("invalid_template", err_bs)
        rc_br, _, err_br = _run_cli(["template", "render", "broken-tpl", "--cwd", str(self.workspace)])
        self.assertEqual(rc_br, 2)
        self.assertIn("template_render_error", err_br)

        # Render custom-services with custom foreach param
        rendered = swarmer_templates.render_template(
            "custom-services",
            variables={"goal": "Rotate keys", "services": "edge,core"},
            cwd=self.workspace,
        )
        self.assertEqual([s["id"] for s in rendered["steps"]], ["svc_edge", "svc_core", "smoke"])
        self.assertEqual(rendered["steps"][2]["depends_on"], ["svc_edge", "svc_core"])
        self.assertEqual(rendered["budgets"], {"max_tokens": 120000, "action": "warn"})
        self.assertNotIn("max_runtime", rendered["budgets"])

    def test_template_invalid_names_vars_tracks_and_literal_braces(self) -> None:
        bad_names = ["../x", "a/b", "a\\b", "BadName", "bad name", "a\x00b", "", "-leading"]
        for bad in bad_names:
            with self.assertRaises(ValueError, msg=repr(bad)):
                swarmer_templates.validate_template_name(bad)
            tail = ["--cwd", str(self.workspace), "--", bad] if bad.startswith("-") else [bad, "--cwd", str(self.workspace)]
            rc_s, _, _ = _run_cli(["template", "show", *tail])
            self.assertEqual(rc_s, 2, msg=repr(bad))
            rc_r, _, _ = _run_cli(["template", "render", *tail])
            self.assertEqual(rc_r, 2, msg=repr(bad))

        # Invalid/empty track lists
        for bad_tracks in ("", "   ", "api,,ui", "../evil", "a/b", "api$1"):
            rc_t, _, err_t = _run_cli(
                [
                    "template",
                    "render",
                    "fanout-integrate",
                    "--var",
                    "goal=Track test",
                    "--var",
                    f"tracks={bad_tracks}",
                    "--cwd",
                    str(self.workspace),
                ]
            )
            self.assertEqual(rc_t, 2, msg=f"tracks={bad_tracks!r}: {err_t}")

        # Missing required variable
        rc_miss, _, err_miss = _run_cli(
            ["template", "render", "research-implement", "--cwd", str(self.workspace)]
        )
        self.assertEqual(rc_miss, 2)
        self.assertIn("goal", err_miss)

        # Bad KEY=VALUE syntax
        for bad_var in ("no_equals", "123=abc", "=value", "bad key=val"):
            rc_v, _, _ = _run_cli(
                [
                    "template",
                    "render",
                    "research-implement",
                    "--var",
                    bad_var,
                    "--cwd",
                    str(self.workspace),
                ]
            )
            self.assertEqual(rc_v, 2, msg=repr(bad_var))

        # Literal {braces} and single-pass substitution pass through untouched
        proj_dir = self.workspace / ".swarmer" / "templates"
        self._write_tpl(
            proj_dir,
            "brace-safe",
            {
                "name": "brace-safe",
                "description": "brace safety test",
                "params": {
                    "goal": {"required": True},
                    "scope": {"required": False, "default": "core"},
                },
                "steps": [
                    {
                        "id": "s1",
                        "title": "Check {0} and {foo}",
                        "brief": 'Goal={{goal}} scope={{scope}} literal={"a": 1} unknown={{nope}}',
                    }
                ],
            },
        )
        goal_val = "Handle {dict} and {0} and {{scope}}"
        rc_br, out_br, err_br = _run_cli(
            [
                "template",
                "render",
                "brace-safe",
                "--var",
                f"goal={goal_val}",
                "--cwd",
                str(self.workspace),
            ]
        )
        self.assertEqual(rc_br, 0, msg=err_br)
        step = json.loads(out_br)["steps"][0]
        self.assertEqual(step["title"], "Check {0} and {foo}")
        # Single-pass: {{scope}} inside goal_val must NOT be re-expanded to "core"
        self.assertEqual(
            step["brief"],
            'Goal=Handle {dict} and {0} and {{scope}} scope=core literal={"a": 1} unknown={{nope}}',
        )

    def test_budget_config_precedence_validation_and_cli(self) -> None:
        # 1. Defaults via config show
        rc_s0, out_s0, err_s0 = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_s0, 0, msg=err_s0)
        s0 = json.loads(out_s0)
        self.assertEqual(s0["effective"]["default_max_runtime"], 0)
        self.assertEqual(s0["effective"]["default_max_tokens"], 0)
        self.assertEqual(s0["effective"]["default_max_compactions"], 0)
        self.assertEqual(s0["effective"]["default_budget_action"], "pause")
        self.assertEqual(s0["sources"]["default_max_tokens"], "default")

        # 2. config set for all 4 keys
        for k, v in (
            ("default_max_runtime", "300"),
            ("default_max_tokens", "100000"),
            ("default_max_compactions", "4"),
            ("default_budget_action", "warn"),
        ):
            rc_set, _, err_set = _run_cli(["config", "set", k, v, "--cwd", str(self.workspace)])
            self.assertEqual(rc_set, 0, msg=f"{k}={v}: {err_set}")

        _, out_s1, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        s1 = json.loads(out_s1)
        self.assertEqual(s1["effective"]["default_max_runtime"], 300)
        self.assertEqual(s1["effective"]["default_max_tokens"], 100000)
        self.assertEqual(s1["effective"]["default_max_compactions"], 4)
        self.assertEqual(s1["effective"]["default_budget_action"], "warn")
        for k in ("default_max_runtime", "default_max_tokens", "default_max_compactions", "default_budget_action"):
            self.assertEqual(s1["sources"][k], "user")

        # 3. .swarmer.json top-level default_max_* overrides user config, and "budgets" overrides top-level
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "default_max_runtime": 120,
                    "default_max_tokens": 50000,
                    "default_max_compactions": 3,
                    "default_budget_action": "pause",
                    "budgets": {"max_tokens": 25000, "action": "cancel"},
                }
            ),
            encoding="utf-8",
        )
        _, out_s2, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        s2 = json.loads(out_s2)
        self.assertEqual(s2["effective"]["default_max_runtime"], 120)
        self.assertEqual(s2["effective"]["default_max_tokens"], 25000)
        self.assertEqual(s2["effective"]["default_max_compactions"], 3)
        self.assertEqual(s2["effective"]["default_budget_action"], "cancel")
        self.assertEqual(s2["sources"]["default_max_tokens"], "project")

        # 4. CLI 0 explicitly disables configured project/user default!
        resolved_zero = swarmer_common.resolve_budget_policy(
            swarmer_common.load_project_config(self.workspace)[0],
            cli_max_tokens=0,
            cli_max_runtime=0,
            cli_budget_action="warn",
        )
        self.assertEqual(
            resolved_zero,
            {"max_runtime": 0, "max_tokens": 0, "max_compactions": 3, "action": "warn"},
        )
        rc_dr, out_dr, err_dr = _run_cli(
            [
                "chain",
                "run",
                "--template",
                "research-implement",
                "--var",
                "goal=Disable default",
                "--max-tokens",
                "0",
                "--dry-run",
                "--cwd",
                str(self.workspace),
            ]
        )
        self.assertEqual(rc_dr, 0, msg=err_dr)
        self.assertEqual(json.loads(out_dr)["budgets"]["max_tokens"], 0)
        self.assertEqual(json.loads(out_dr)["budgets"]["max_runtime"], 120)

        # Spawn persists CLI override 0 disabling default limit
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-bud-zero"}}
        ):
            rc_sp, out_sp, err_sp = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Zero override",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--max-tokens",
                    "0",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Run",
                ]
            )
        self.assertEqual(rc_sp, 0, msg=err_sp)
        sp_meta = swarmer.read_json(self.state_dir / "tasks" / json.loads(out_sp)["task_id"] / "meta.json")
        self.assertEqual(sp_meta["budgets"]["max_tokens"], 0)
        self.assertEqual(sp_meta["budgets"]["max_runtime"], 120)

        # 5. Negative, bool, float, invalid action rejections (helpers + CLI exit 2)
        for bad_int in (-1, True, False, 1.5, "abc", None):
            with self.assertRaises(ValueError, msg=repr(bad_int)):
                swarmer_common.normalize_budget_int(bad_int)
        with self.assertRaises(ValueError):
            swarmer_common.normalize_budget_action("kill")
        with self.assertRaises(ValueError):
            swarmer_common.normalize_budgets_override({"max_tokens": True})
        with self.assertRaises(ValueError):
            swarmer_common.normalize_budgets_override({"unknown_key": 1})

        for bad_args in (
            ["config", "set", "default_max_tokens", "-5"],
            ["config", "set", "default_max_runtime", "1.5"],
            ["config", "set", "default_max_compactions", "true"],
            ["config", "set", "default_budget_action", "destroy"],
            ["spawn", "--title", "Bad", "--max-tokens", "-10", "--cwd", str(self.workspace), "--brief", "x"],
            ["spawn", "--title", "Bad", "--budget-action", "invalid", "--cwd", str(self.workspace), "--brief", "x"],
            ["chain", "run", "--template", "research-implement", "--var", "goal=G", "--max-runtime", "-1", "--dry-run"],
        ):
            rc_bad, _, _ = _run_cli(bad_args)
            self.assertEqual(rc_bad, 2, msg=str(bad_args))

        # 6. config reset restores defaults
        rc_rs, _, err_rs = _run_cli(["config", "reset", "--cwd", str(self.workspace)])
        self.assertEqual(rc_rs, 0, msg=err_rs)
        (self.workspace / ".swarmer.json").unlink()
        _, out_s3, _ = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        s3 = json.loads(out_s3)
        self.assertEqual(s3["effective"]["default_max_runtime"], 0)
        self.assertEqual(s3["effective"]["default_max_tokens"], 0)
        self.assertEqual(s3["effective"]["default_max_compactions"], 0)
        self.assertEqual(s3["effective"]["default_budget_action"], "pause")
        self.assertEqual(s3["sources"]["default_max_tokens"], "default")

    def test_task_budget_warn_pause_cancel_and_cache_read_excluded(self) -> None:
        def running_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            return {}

        # 1. cache_read_tokens excluded: input=400 + output=100 = 500 < 1000 even with cache_read=50000
        t_tok = self._create_task(
            "t-bud-tok",
            "c-bud-tok",
            title="Token check",
            extra_meta={
                "budgets": {"max_runtime": 0, "max_tokens": 1000, "max_compactions": 0, "action": "pause"},
                "budget_warnings": [],
            },
        )
        _write_transcript(
            self.app_data,
            "c-bud-tok",
            [
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-helium-xhigh",
                    "input_tokens": 400,
                    "output_tokens": 100,
                    "cache_read_tokens": 50000,
                }
            ],
        )
        tok_eval_ok = swarmer_common.evaluate_budget(
            {"max_runtime": 0, "max_tokens": 1000, "max_compactions": 0, "action": "pause"},
            elapsed_s=10.0,
            total_tokens=500,
            compactions=0,
            cache_read_tokens=50000,
        )
        self.assertFalse(tok_eval_ok["exceeded"])

        # During wait, task finishes cleanly because active tokens (500) < 1000 despite 50k cache_read!
        def finish_on_sleep(_sec: float) -> None:
            swarmer.atomic_write_json(t_tok / "DONE.json", {"schema_version": 1, "status": "ok"})
            swarmer.atomic_write_text(t_tok / "report.md", "CACHE_EXCLUDED_OK\n")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch(
            "time.sleep", side_effect=finish_on_sleep
        ):
            rc_ok, out_ok, err_ok = _run_cli(["wait", "t-bud-tok", "--poll", "1"])
        self.assertEqual(rc_ok, 0, msg=err_ok)
        self.assertIn("CACHE_EXCLUDED_OK", out_ok)

        # 2. warn action on active tokens (exact boundary >= limit: 800 + 200 == 1000): deduplicates & continues
        t_warn = self._create_task(
            "t-bud-warn",
            "c-bud-warn",
            title="Warn task",
            extra_meta={
                "budgets": {"max_runtime": 0, "max_tokens": 1000, "max_compactions": 0, "action": "warn"},
                "budget_warnings": [],
            },
        )
        _write_transcript(
            self.app_data,
            "c-bud-warn",
            [
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-helium-xhigh",
                    "input_tokens": 800,
                    "output_tokens": 200,
                    "cache_read_tokens": 9000,
                }
            ],
        )
        warn_ticks = {"n": 0}

        def warn_sleep(_sec: float) -> None:
            warn_ticks["n"] += 1
            if warn_ticks["n"] >= 3:
                swarmer.atomic_write_json(t_warn / "DONE.json", {"schema_version": 1, "status": "ok"})
                swarmer.atomic_write_text(t_warn / "report.md", "WARN_CONTINUED_OK\n")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch(
            "time.sleep", side_effect=warn_sleep
        ):
            rc_w, out_w, err_w = _run_cli(["wait", "t-bud-warn", "--poll", "1"])
        self.assertEqual(rc_w, 0, msg=err_w)
        self.assertIn("WARN_CONTINUED_OK", out_w)
        self.assertEqual(err_w.count("[Swarmer Budget Warning] t-bud-warn:"), 1)
        warn_meta = swarmer.read_json(t_warn / "meta.json")
        self.assertEqual(len(warn_meta["budget_warnings"]), 1)
        self.assertEqual(warn_meta["budget_warnings"][0]["metric"], "max_tokens")
        self.assertEqual(warn_meta["budget_warnings"][0]["observed"], 1000)

        # 3. pause action on runtime: exit 4, NO STOPPED.json, NO UpdateConversation(archived=True), clickable link
        t_pause = self._create_task(
            "t-bud-pause",
            "c-bud-pause",
            title="Pause runtime task",
            extra_meta={
                "created_ts": time.time() - 120.0,
                "budgets": {"max_runtime": 60, "max_tokens": 0, "max_compactions": 0, "action": "pause"},
                "budget_warnings": [],
            },
        )
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc) as rpc_mock:
            rc_p, out_p, err_p = _run_cli(["wait", "t-bud-pause", "--poll", "1"])
        self.assertEqual(rc_p, 4, msg=err_p)
        self.assertIn("budget_limit", out_p)
        self.assertIn("max_runtime", out_p)
        self.assertIn("conversation://c-bud-pause", out_p)
        self.assertFalse((t_pause / "STOPPED.json").exists())
        rpc_methods = [call.args[0] for call in rpc_mock.call_args_list]
        self.assertNotIn("UpdateConversation", rpc_methods)
        self.assertNotIn("DeleteConversation", rpc_methods)

        # 4. cancel action on compactions: exit 4, STOPPED.json error_class=budget_limit, transcript preserved
        t_cancel = self._create_task(
            "t-bud-cancel",
            "c-bud-cancel",
            title="Cancel compactions task",
            extra_meta={
                "budgets": {"max_runtime": 0, "max_tokens": 0, "max_compactions": 2, "action": "cancel"},
                "budget_warnings": [],
            },
        )
        tr_cancel = _write_transcript(
            self.app_data,
            "c-bud-cancel",
            [
                {"type": "CHECKPOINT", "content": "c1"},
                {"type": "CHECKPOINT", "content": "c2"},
            ],
        )
        cancel_rpc_calls: list[tuple[str, dict]] = []

        def cancel_rpc(method: str, body: dict) -> dict:
            cancel_rpc_calls.append((method, body))
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                return {"ok": True}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=cancel_rpc):
            rc_c, out_c, err_c = _run_cli(["wait", "t-bud-cancel", "--poll", "1"])
        self.assertEqual(rc_c, 4, msg=err_c)
        self.assertIn("budget_limit", out_c)
        self.assertIn("max_compactions", out_c)
        stopped = swarmer.read_json(t_cancel / "STOPPED.json")
        self.assertEqual(stopped["error_class"], "budget_limit")
        self.assertIn("max_compactions", stopped["reason"])
        self.assertEqual(stopped["budget_status"]["observed"]["compactions"], 2)
        self.assertTrue(tr_cancel.exists())
        self.assertIn("UpdateConversation", [m for m, _ in cancel_rpc_calls])
        self.assertNotIn("DeleteConversation", [m for m, _ in cancel_rpc_calls])

        # 5. Runtime check skipped while task is queued (even if created_ts is old)
        queued_eval = swarmer_common.evaluate_budget(
            {"max_runtime": 1, "max_tokens": 0, "max_compactions": 0, "action": "cancel"},
            elapsed_s=None,
            total_tokens=0,
            compactions=0,
        )
        self.assertFalse(queued_eval["exceeded"])
        self._create_task(
            "t-bud-q",
            "",
            title="Queued old task",
            extra_meta={
                "queued": True,
                "launched": False,
                "state": "queued",
                "created_ts": time.time() - 500.0,
                "budgets": {"max_runtime": 10, "max_tokens": 0, "max_compactions": 0, "action": "cancel"},
                "depends_on": ["t-bud-pause"],
            },
        )
        q_meta = swarmer.read_json(self.state_dir / "tasks" / "t-bud-q" / "meta.json")
        self.assertIsNone(swarmer._compute_task_elapsed_s(q_meta))

    def test_token_cache_reuses_unchanged_and_skips_when_unlimited(self) -> None:
        tr_path = _write_transcript(
            self.app_data,
            "c-cache-1",
            [{"type": "PLANNER_RESPONSE", "input_tokens": 200, "output_tokens": 50, "cache_read_tokens": 4000}],
        )
        cache: dict = {}
        orig_sum = swarmer_common.summarize_transcript
        with mock.patch.object(swarmer_common, "summarize_transcript", wraps=orig_sum) as spy:
            r1 = swarmer_common.collect_total_tokens_cached("c-cache-1", [], cache=cache)
            r2 = swarmer_common.collect_total_tokens_cached("c-cache-1", [], cache=cache)
            self.assertEqual(r1["total_tokens"], 250)
            self.assertEqual(r1["cache_read_tokens"], 4000)
            self.assertEqual(r2["total_tokens"], 250)
            self.assertEqual(spy.call_count, 1)

            # Mutate transcript (new size + mtime) -> cache invalidates and re-parses
            tr_path.write_text(
                tr_path.read_text(encoding="utf-8")
                + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 300, "output_tokens": 100})
                + "\n",
                encoding="utf-8",
            )
            r3 = swarmer_common.collect_total_tokens_cached("c-cache-1", [], cache=cache)
            self.assertEqual(r3["total_tokens"], 650)
            self.assertEqual(spy.call_count, 2)

        # Wait polling with unchanged transcript only parses once across 3 ticks
        t_poll = self._create_task(
            "t-cache-wait",
            "c-cache-1",
            extra_meta={
                "budgets": {"max_runtime": 0, "max_tokens": 99999, "max_compactions": 0, "action": "warn"},
            },
        )
        ticks = {"n": 0}

        def finish_after_3(_sec: float) -> None:
            ticks["n"] += 1
            if ticks["n"] >= 3:
                swarmer.atomic_write_json(t_poll / "DONE.json", {"schema_version": 1, "status": "ok"})
                swarmer.atomic_write_text(t_poll / "report.md", "CACHE_WAIT_OK\n")

        def running_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            return {"conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch.object(
            swarmer_common, "summarize_transcript", wraps=orig_sum
        ) as spy_wait, mock.patch("time.sleep", side_effect=finish_after_3):
            rc_cw, _, err_cw = _run_cli(["wait", "t-cache-wait", "--poll", "1"])
        self.assertEqual(rc_cw, 0, msg=err_cw)
        self.assertGreaterEqual(ticks["n"], 3)
        self.assertEqual(spy_wait.call_count, 1)

        # Zero token collection when max_tokens=0 and max_compactions=0 (even with max_runtime > 0)
        t_unlim2 = self._create_task(
            "t-no-tok-run",
            "c-no-tok-run",
            extra_meta={
                "budgets": {"max_runtime": 3600, "max_tokens": 0, "max_compactions": 0, "action": "pause"},
            },
        )

        def finish_unlim(_sec: float) -> None:
            swarmer.atomic_write_json(t_unlim2 / "DONE.json", {"schema_version": 1, "status": "ok"})
            swarmer.atomic_write_text(t_unlim2 / "report.md", "NO_TOK_RUN_OK\n")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch.object(
            swarmer, "collect_total_tokens_cached"
        ) as tok_mock, mock.patch("time.sleep", side_effect=finish_unlim):
            rc_u, _, err_u = _run_cli(["wait", "t-no-tok-run", "--poll", "1"])
        self.assertEqual(rc_u, 0, msg=err_u)
        tok_mock.assert_not_called()

    def test_chain_budget_step_queued_task_blocks_and_warns(self) -> None:
        def _fake_spawn_factory(launched: list[str], cid_prefix: str):
            def _spawn(**kw):
                tid = kw["existing_task_id"]
                launched.append(tid)
                tdir = self.state_dir / "tasks" / tid
                tdir.mkdir(parents=True, exist_ok=True)
                meta = {
                    "task_id": tid,
                    "title": kw.get("title", tid),
                    "conversation_id": f"{cid_prefix}-{len(launched)}",
                    "execution_target": "local",
                    "project_id": "proj-v15",
                    "project_key": swarmer_common.project_key("proj-v15", str(self.workspace.resolve())),
                    "cwd": str(self.workspace.resolve()),
                    "mode": kw.get("mode", "single"),
                    "access": kw.get("access", "rw"),
                    "model": "gemini-helium-xhigh",
                    "created_ts": time.time(),
                    "created_at": swarmer_common.now_iso(),
                    "queued": False,
                    "launched": True,
                    "state": "active",
                }
                if kw.get("extra_meta"):
                    meta.update(kw["extra_meta"])
                swarmer.atomic_write_json(tdir / "meta.json", meta)
                return 0

            return _spawn

        # 1. Chain pause blocks downstream launch with zero RPC and STOPPED.json error_class=budget_limit
        launched_pause: list[str] = []
        res_p, rc_rp = swarmer_chain.execute_chain_run(
            {
                "name": "chain-block",
                "budgets": {"max_tokens": 500, "action": "pause"},
                "steps": [
                    {"id": "s1", "title": "S1", "mode": "single", "brief": "first"},
                    {"id": "s2", "title": "S2", "mode": "single", "depends_on": ["s1"], "brief": "second"},
                ],
            },
            cwd=str(self.workspace),
            project_id="proj-v15",
            start_watcher=False,
            spawn_fn=_fake_spawn_factory(launched_pause, "c-cp"),
        )
        self.assertEqual(rc_rp, 0)
        s1_tid = res_p["tasks"]["s1"]
        s2_tid = res_p["tasks"]["s2"]
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / s1_tid / "DONE.json",
            {
                "schema_version": 1,
                "status": "ok",
                "tokens": {"total_input_tokens": 400, "total_output_tokens": 200, "total_cache_read_tokens": 10000, "total_compactions": 0},
            },
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            step_res = swarmer_chain.step_queued_task(
                s2_tid,
                spawn_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("spawn_fn must not be called")),
            )
            rpc_mock.assert_not_called()
        self.assertEqual(step_res["status"], "stopped")
        self.assertEqual(step_res["error_class"], "budget_limit")
        self.assertEqual(step_res["reason"], "chain_budget_exceeded:max_tokens")
        s2_stopped = swarmer.read_json(self.state_dir / "tasks" / s2_tid / "STOPPED.json")
        self.assertEqual(s2_stopped["error_class"], "budget_limit")
        self.assertEqual(s2_stopped["reason"], "chain_budget_exceeded:max_tokens")
        chain_rec = swarmer_chain.load_chain_record(res_p["chain_id"])
        self.assertEqual(len(chain_rec["budget_warnings"]), 1)
        self.assertEqual(chain_rec["budget_warnings"][0]["metric"], "max_tokens")

        # 2. Chain warn records warning on chain + task meta and proceeds to launch downstream
        launched_warn: list[str] = []
        res_w, rc_rw = swarmer_chain.execute_chain_run(
            {
                "name": "chain-warn-launch",
                "budgets": {"max_tokens": 500, "action": "warn"},
                "steps": [
                    {"id": "s1", "title": "S1", "mode": "single", "brief": "first"},
                    {"id": "s2", "title": "S2", "mode": "single", "depends_on": ["s1"], "brief": "second"},
                ],
            },
            cwd=str(self.workspace),
            project_id="proj-v15",
            start_watcher=False,
            spawn_fn=_fake_spawn_factory(launched_warn, "c-cw"),
        )
        self.assertEqual(rc_rw, 0)
        ws1_tid = res_w["tasks"]["s1"]
        ws2_tid = res_w["tasks"]["s2"]
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / ws1_tid / "DONE.json",
            {
                "schema_version": 1,
                "status": "ok",
                "tokens": {"total_input_tokens": 600, "total_output_tokens": 100, "total_cache_read_tokens": 0, "total_compactions": 0},
            },
        )
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            w_step_res = swarmer_chain.step_queued_task(
                ws2_tid,
                spawn_fn=_fake_spawn_factory(launched_warn, "c-cw2"),
            )
        self.assertEqual(w_step_res["state"], "launched")
        self.assertIn(ws2_tid, launched_warn)
        self.assertFalse((self.state_dir / "tasks" / ws2_tid / "STOPPED.json").exists())
        ws2_meta = swarmer.read_json(self.state_dir / "tasks" / ws2_tid / "meta.json")
        self.assertEqual(len(ws2_meta["budget_warnings"]), 1)
        wchain_rec = swarmer_chain.load_chain_record(res_w["chain_id"])
        self.assertEqual(len(wchain_rec["budget_warnings"]), 1)

    def test_chain_wait_budget_warn_pause_cancel_order(self) -> None:
        def _make_chain(name: str, action: str, max_tokens: int) -> tuple[str, str, str]:
            def _sp(**kw):
                tid = kw["existing_task_id"]
                tdir = self.state_dir / "tasks" / tid
                tdir.mkdir(parents=True, exist_ok=True)
                meta = {
                    "task_id": tid,
                    "title": kw.get("title", tid),
                    "conversation_id": f"c-{tid}",
                    "execution_target": "local",
                    "project_id": "proj-v15",
                    "project_key": swarmer_common.project_key("proj-v15", str(self.workspace.resolve())),
                    "cwd": str(self.workspace.resolve()),
                    "mode": "single",
                    "access": "rw",
                    "model": "gemini-helium-xhigh",
                    "created_ts": time.time(),
                    "created_at": swarmer_common.now_iso(),
                    "queued": False,
                    "launched": True,
                    "state": "active",
                }
                if kw.get("extra_meta"):
                    meta.update(kw["extra_meta"])
                swarmer.atomic_write_json(tdir / "meta.json", meta)
                return 0

            res, rc = swarmer_chain.execute_chain_run(
                {
                    "name": name,
                    "budgets": {"max_tokens": max_tokens, "action": action},
                    "steps": [
                        {"id": "s1", "title": "S1", "mode": "single", "brief": "first"},
                        {"id": "s2", "title": "S2", "mode": "single", "depends_on": ["s1"], "brief": "second"},
                    ],
                },
                cwd=str(self.workspace),
                project_id="proj-v15",
                start_watcher=False,
                spawn_fn=_sp,
            )
            self.assertEqual(rc, 0)
            return res["chain_id"], res["tasks"]["s1"], res["tasks"]["s2"]

        def running_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            return {"conversations": []}

        # 1. chain wait warn: logs warning once and completes exit 0
        wc_id, ws1, ws2 = _make_chain("cw-warn", "warn", 100)
        _write_transcript(
            self.app_data,
            f"c-{ws1}",
            [{"type": "PLANNER_RESPONSE", "input_tokens": 120, "output_tokens": 30}],
        )
        # Mark s2 launched so wait completes cleanly without spawning watcher
        m2 = swarmer.read_json(self.state_dir / "tasks" / ws2 / "meta.json")
        m2.update({"queued": False, "launched": True, "conversation_id": f"c-{ws2}", "state": "active"})
        swarmer.atomic_write_json(self.state_dir / "tasks" / ws2 / "meta.json", m2)

        w_ticks = {"n": 0}

        def w_sleep(_sec: float) -> None:
            w_ticks["n"] += 1
            if w_ticks["n"] == 2:
                for tid in (ws1, ws2):
                    swarmer.atomic_write_json(
                        self.state_dir / "tasks" / tid / "DONE.json",
                        {"schema_version": 1, "status": "ok", "summary": "OK"},
                    )
                    swarmer.atomic_write_text(self.state_dir / "tasks" / tid / "report.md", "OK\n")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch(
            "time.sleep", side_effect=w_sleep
        ):
            rc_w, out_w, err_w = _run_cli(["chain", "wait", wc_id, "--poll", "1"])
        self.assertEqual(rc_w, 0, msg=err_w)
        self.assertEqual(err_w.count(f"[Swarmer Chain Budget Warning] {wc_id}:"), 1)
        self.assertIn("Budget Warnings", out_w)

        # 2. chain wait pause: exit 4 WITHOUT killing/archiving running task or writing STOPPED.json
        pc_id, ps1, ps2 = _make_chain("cw-pause", "pause", 100)
        _write_transcript(
            self.app_data,
            f"c-{ps1}",
            [{"type": "PLANNER_RESPONSE", "input_tokens": 150, "output_tokens": 50}],
        )
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc) as rpc_mock:
            rc_p, out_p, err_p = _run_cli(["chain", "wait", pc_id, "--poll", "1"])
        self.assertEqual(rc_p, 4, msg=err_p)
        self.assertIn("budget_limit", out_p)
        self.assertIn("chain_budget_exceeded:max_tokens", out_p)
        self.assertFalse((self.state_dir / "tasks" / ps1 / "STOPPED.json").exists())
        self.assertFalse((self.state_dir / "tasks" / ps2 / "STOPPED.json").exists())
        self.assertNotIn("UpdateConversation", [c.args[0] for c in rpc_mock.call_args_list])

        # 3. chain wait cancel: cancels QUEUED steps FIRST, then RUNNING steps, error_class=budget_limit
        cc_id, cs1, cs2 = _make_chain("cw-cancel", "cancel", 100)
        _write_transcript(
            self.app_data,
            f"c-{cs1}",
            [{"type": "PLANNER_RESPONSE", "input_tokens": 150, "output_tokens": 50}],
        )
        cancel_order: list[tuple[str, str]] = []
        orig_cancel = swarmer._cancel_task_impl

        def spy_cancel(tid: str, **kw):
            cancel_order.append((tid, kw.get("error_class", "")))
            return orig_cancel(tid, **kw)

        def cancel_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            if method == "ListConversations":
                return {"conversations": []}
            if method == "UpdateConversation":
                return {"ok": True}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=cancel_rpc), mock.patch.object(
            swarmer, "_cancel_task_impl", side_effect=spy_cancel
        ):
            rc_c, out_c, err_c = _run_cli(["chain", "wait", cc_id, "--poll", "1"])
        self.assertEqual(rc_c, 4, msg=err_c)
        self.assertIn("budget_limit", out_c)
        self.assertEqual(cancel_order, [(cs2, "budget_limit"), (cs1, "budget_limit")])
        self.assertEqual(swarmer.read_json(self.state_dir / "tasks" / cs2 / "STOPPED.json")["error_class"], "budget_limit")
        self.assertEqual(swarmer.read_json(self.state_dir / "tasks" / cs1 / "STOPPED.json")["error_class"], "budget_limit")

        # 4. Tighter per-step pause while downstream is queued: exits 4 immediately without sleeping/hanging
        def _sp_step_pause(**kw):
            tid = kw["existing_task_id"]
            tdir = self.state_dir / "tasks" / tid
            tdir.mkdir(parents=True, exist_ok=True)
            meta = {
                "task_id": tid,
                "title": kw.get("title", tid),
                "conversation_id": f"c-{tid}",
                "execution_target": "local",
                "project_id": "proj-v15",
                "project_key": swarmer_common.project_key("proj-v15", str(self.workspace.resolve())),
                "cwd": str(self.workspace.resolve()),
                "mode": kw.get("mode", "single"),
                "access": kw.get("access", "rw"),
                "model": "gemini-helium-xhigh",
                "created_ts": time.time(),
                "created_at": swarmer_common.now_iso(),
                "queued": False,
                "launched": True,
                "state": "active",
            }
            if kw.get("extra_meta"):
                meta.update(kw["extra_meta"])
            swarmer.atomic_write_json(tdir / "meta.json", meta)
            return 0

        res_sp, rc_sp = swarmer_chain.execute_chain_run(
            {
                "name": "cw-step-pause",
                "budgets": {"max_tokens": 5000, "action": "pause"},
                "steps": [
                    {"id": "s1", "title": "S1", "mode": "single", "brief": "first", "budgets": {"max_tokens": 100, "action": "pause"}},
                    {"id": "s2", "title": "S2", "mode": "single", "depends_on": ["s1"], "brief": "second"},
                ],
            },
            cwd=str(self.workspace),
            project_id="proj-v15",
            start_watcher=False,
            spawn_fn=_sp_step_pause,
        )
        self.assertEqual(rc_sp, 0)
        sp_c_id = res_sp["chain_id"]
        sp_s1, sp_s2 = res_sp["tasks"]["s1"], res_sp["tasks"]["s2"]
        _write_transcript(
            self.app_data,
            f"c-{sp_s1}",
            [{"type": "PLANNER_RESPONSE", "input_tokens": 150, "output_tokens": 50}],
        )
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc) as sp_rpc, mock.patch(
            "time.sleep", side_effect=AssertionError("chain wait must exit immediately on per-step pause")
        ):
            rc_stp, out_stp, err_stp = _run_cli(["chain", "wait", sp_c_id, "--poll", "1"])
        self.assertEqual(rc_stp, 4, msg=err_stp)
        self.assertIn("budget_limit", out_stp)
        self.assertIn("max_tokens", out_stp)
        self.assertFalse((self.state_dir / "tasks" / sp_s1 / "STOPPED.json").exists())
        self.assertFalse((self.state_dir / "tasks" / sp_s2 / "STOPPED.json").exists())
        self.assertNotIn("UpdateConversation", [c.args[0] for c in sp_rpc.call_args_list])

    def test_observability_status_inspect_report_stats_and_bootstrap(self) -> None:
        budgets = {"max_runtime": 600, "max_tokens": 1000, "max_compactions": 2, "action": "warn"}
        warning = {
            "metric": "max_tokens",
            "action": "warn",
            "limit": 1000,
            "observed": 1200,
            "at": swarmer_common.now_iso(),
            "scope": "task",
            "message": "max_tokens exceeded (1200 >= 1000)",
        }
        t_ok = self._create_task(
            "t-obs-ok",
            "c-obs-ok",
            title="Obs warned task",
            extra_meta={"budgets": budgets, "budget_warnings": [warning]},
        )
        t_stop = self._create_task(
            "t-obs-stop",
            "c-obs-stop",
            title="Obs budget stopped",
            extra_meta={
                "budgets": {"max_runtime": 60, "max_tokens": 0, "max_compactions": 0, "action": "cancel"},
                "budget_warnings": [],
            },
        )
        swarmer.atomic_write_json(
            t_stop / "STOPPED.json",
            {
                "task_id": "t-obs-stop",
                "status": "stopped",
                "error_class": "budget_limit",
                "reason": "budget_exceeded:max_runtime",
                "budget_warnings": [warning],
            },
        )

        # Complete t-obs-ok and confirm DONE.json + report.md surface budgets & Budget Warnings
        def idle_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            return {"conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=idle_rpc):
            rc_comp, _, err_comp = _run_cli(
                ["complete", "t-obs-ok", "--status", "ok", "--summary", "Completed with warning."]
            )
        self.assertEqual(rc_comp, 0, msg=err_comp)
        done_ok = swarmer.read_json(t_ok / "DONE.json")
        self.assertEqual(done_ok["budgets"], budgets)
        self.assertEqual(done_ok["budget_warnings"], [warning])
        report_md = (t_ok / "report.md").read_text(encoding="utf-8")
        self.assertIn("### Budget Warnings", report_md)
        self.assertIn("max_tokens exceeded (1200 >= 1000)", report_md)

        # Remote finalize_remote_done also surfaces Budget Warnings in report.md
        rem_meta = swarmer.read_json(t_ok / "meta.json")
        rem_meta["execution_target"] = "cloud-1"
        rem_done, rem_report = swarmer_remote.finalize_remote_done(
            rem_meta,
            {"ssh": "cloud-1", "remote_cwd": "~/proj"},
            {"returncode": 0, "summary": "Remote done"},
            pull_artifacts=False,
        )
        self.assertEqual(rem_done["budget_warnings"], [warning])
        self.assertIn("### Budget Warnings", rem_report)

        # status & inspect surface budgets and budget_warnings
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=idle_rpc):
            rc_st, out_st, err_st = _run_cli(["status", "--cwd", str(self.workspace)])
            self.assertEqual(rc_st, 0, msg=err_st)
            st_tasks = {t["task_id"]: t for t in json.loads(out_st)["tasks"]}
            self.assertEqual(st_tasks["t-obs-ok"]["budgets"], budgets)
            self.assertEqual(st_tasks["t-obs-ok"]["budget_warnings"], [warning])

            rc_in, out_in, err_in = _run_cli(["inspect", "t-obs-ok"])
            self.assertEqual(rc_in, 0, msg=err_in)
            in_obj = json.loads(out_in)
            self.assertEqual(in_obj["budgets"], budgets)
            self.assertEqual(in_obj["budget_warnings"], [warning])

        # stats includes budget_warnings_count and by_error_class["budget_limit"]
        rc_stats, out_stats, err_stats = _run_cli(["stats", "--cwd", str(self.workspace)])
        self.assertEqual(rc_stats, 0, msg=err_stats)
        stats_obj = json.loads(out_stats)
        self.assertEqual(stats_obj["budget_warnings_count"], 2)
        self.assertEqual(stats_obj["by_error_class"]["budget_limit"], 1)

        # bootstrap omits budget line when all defaults are 0, includes when any > 0
        rc_b0, out_b0, err_b0 = _run_cli(["bootstrap", "--json", "--cwd", str(self.workspace)])
        self.assertEqual(rc_b0, 0, msg=err_b0)
        b0 = json.loads(out_b0)
        self.assertEqual(b0["effective_config"]["default_max_runtime"], 0)
        self.assertEqual(b0["effective_config"]["default_max_tokens"], 0)
        self.assertEqual(b0["effective_config"]["default_max_compactions"], 0)
        self.assertEqual(b0["effective_config"]["default_budget_action"], "pause")
        self.assertNotIn("Budgets:", b0["markdown"])

        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"budgets": {"max_runtime": 900, "max_tokens": 50000, "action": "warn"}}),
            encoding="utf-8",
        )
        rc_b1, out_b1, err_b1 = _run_cli(["bootstrap", "--json", "--cwd", str(self.workspace)])
        self.assertEqual(rc_b1, 0, msg=err_b1)
        b1 = json.loads(out_b1)
        self.assertEqual(b1["effective_config"]["default_max_runtime"], 900)
        self.assertEqual(b1["effective_config"]["default_max_tokens"], 50000)
        self.assertEqual(b1["effective_config"]["default_budget_action"], "warn")
        self.assertIn("Budgets:", b1["markdown"])
        self.assertIn("runtime=900s", b1["markdown"])
        self.assertIn("tokens=50,000", b1["markdown"])

        # bootstrap fails open (exit 0 with defaults) on malformed project budgets
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"budgets": {"max_tokens": -5}}),
            encoding="utf-8",
        )
        rc_bf, out_bf, err_bf = _run_cli(["bootstrap", "--json", "--cwd", str(self.workspace)])
        self.assertEqual(rc_bf, 0, msg=err_bf)
        bf = json.loads(out_bf)
        self.assertEqual(bf["effective_config"]["default_max_runtime"], 0)
        self.assertEqual(bf["effective_config"]["default_max_tokens"], 0)
        self.assertEqual(bf["effective_config"]["default_max_compactions"], 0)
        self.assertEqual(bf["effective_config"]["default_budget_action"], "pause")

    def test_verifier_regressions_symlinks_defaults_and_wait_cli(self) -> None:
        proj_tpl_dir = self.workspace / ".swarmer" / "templates"
        proj_tpl_dir.mkdir(parents=True, exist_ok=True)

        # 1. Symlink escaping .swarmer/templates/ skipped with warning in list and rejected (exit 2) in show
        outside_tpl = self.root / "outside.json"
        outside_tpl.write_text(
            json.dumps(
                {
                    "name": "escape-link",
                    "description": "outside",
                    "steps": [{"id": "s1", "title": "S1", "brief": "escape"}],
                }
            ),
            encoding="utf-8",
        )
        (proj_tpl_dir / "escape-link.json").symlink_to(outside_tpl)

        # 2. Malformed defaults.budgets skipped with warning in list and rejected (exit 2) in show
        self._write_tpl(
            proj_tpl_dir,
            "bad-default-budget",
            {
                "name": "bad-default-budget",
                "description": "malformed defaults.budgets",
                "defaults": {"budgets": {"max_tokens": -1}},
                "steps": [{"id": "s1", "title": "S1", "brief": "hi"}],
            },
        )

        rc_ls, out_ls, err_ls = _run_cli(["template", "list", "--cwd", str(self.workspace)])
        self.assertEqual(rc_ls, 0, msg=err_ls)
        ls_obj = json.loads(out_ls)
        tpl_names = {t["name"] for t in ls_obj["templates"]}
        self.assertNotIn("escape-link", tpl_names)
        self.assertNotIn("bad-default-budget", tpl_names)
        self.assertTrue(any("escape-link" in w for w in ls_obj["warnings"]))
        self.assertTrue(any("bad-default-budget" in w for w in ls_obj["warnings"]))

        rc_es, _, _ = _run_cli(["template", "show", "escape-link", "--cwd", str(self.workspace)])
        self.assertEqual(rc_es, 2)
        rc_bd, _, _ = _run_cli(["template", "show", "bad-default-budget", "--cwd", str(self.workspace)])
        self.assertEqual(rc_bd, 2)

        # 3. Non-ASCII Unicode digits rejected consistently
        with self.assertRaises(ValueError):
            swarmer_common.normalize_budget_int("\u0661\u0660")

        # 4. wait --max-tokens 0 disables persisted task budget limit
        t_dis = self._create_task(
            "t-wait-zero",
            "c-wait-zero",
            extra_meta={
                "budgets": {"max_runtime": 0, "max_tokens": 10, "max_compactions": 0, "action": "pause"},
                "budget_warnings": [],
            },
        )
        _write_transcript(
            self.app_data,
            "c-wait-zero",
            [{"type": "PLANNER_RESPONSE", "input_tokens": 400, "output_tokens": 100}],
        )

        def running_rpc(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_RUNNING"}}
            return {"conversations": []}

        def finish_zero(_sec: float) -> None:
            swarmer.atomic_write_json(t_dis / "DONE.json", {"schema_version": 1, "status": "ok"})
            swarmer.atomic_write_text(t_dis / "report.md", "ZERO_DISABLED_OK\n")

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=running_rpc), mock.patch(
            "time.sleep", side_effect=finish_zero
        ):
            rc_z, out_z, err_z = _run_cli(["wait", "t-wait-zero", "--max-tokens", "0", "--poll", "1"])
        self.assertEqual(rc_z, 0, msg=err_z)
        self.assertIn("ZERO_DISABLED_OK", out_z)

        # 5. Multi-task wait returns exit 2 cleanly on invalid persisted budgets
        self._create_task(
            "t-mw-ok",
            "c-mw-ok",
            extra_meta={"budgets": {"max_runtime": 0, "max_tokens": 0, "max_compactions": 0, "action": "pause"}},
        )
        self._create_task(
            "t-mw-bad",
            "c-mw-bad",
            extra_meta={"budgets": {"max_tokens": -5}},
        )
        with mock.patch.object(swarmer, "conversation_rpc") as rpc_mock:
            rc_bad, _, err_bad = _run_cli(["wait", "t-mw-ok", "t-mw-bad", "--poll", "1"])
            rpc_mock.assert_not_called()
        self.assertEqual(rc_bad, 2)
        self.assertIn("invalid_budgets", err_bad)


class TestSwarmerMcpDashboard(unittest.TestCase):
    """Comprehensive tests for Swarmer v1.6.0 native stdio MCP App Dashboard."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.other_ws = self.root / "other-ws"
        self.other_ws.mkdir(parents=True)
        self.mcp_script = Path(__file__).resolve().parent.parent / "scripts" / "swarmer_mcp.py"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-v16",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-v16",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()
        os.environ.pop("SWARMER_DASHBOARD_HTML", None)

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_task(
        self,
        task_id: str,
        conv_id: str = "",
        *,
        title: str | None = None,
        cwd: Path | None = None,
        project_id: str = "proj-v16",
        project_key: str | None = None,
        extra_meta: dict | None = None,
        done: dict | None = None,
        stopped: dict | None = None,
        report_md: str | None = None,
    ) -> Path:
        eff_cwd = (cwd or self.workspace).resolve()
        pkey = project_key or swarmer_common.project_key(project_id, str(eff_cwd))
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        now_ts = time.time()
        meta = {
            "task_id": task_id,
            "title": title or task_id,
            "conversation_id": conv_id,
            "execution_target": "local",
            "project_id": project_id,
            "project_key": pkey,
            "cwd": str(eff_cwd),
            "mode": "single",
            "access": "rw",
            "model": "gemini-helium-xhigh",
            "created_ts": now_ts,
            "created_at": swarmer_common.now_iso(),
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        if conv_id:
            swarmer.atomic_write_json(
                self.state_dir / "by_conv" / f"{conv_id}.json",
                {"task_id": task_id, "task_dir": str(tdir)},
            )
        if done is not None:
            swarmer.atomic_write_json(tdir / "DONE.json", done)
        if stopped is not None:
            swarmer.atomic_write_json(tdir / "STOPPED.json", stopped)
        if report_md is not None:
            swarmer.atomic_write_text(tdir / "report.md", report_md)
        return tdir

    def _call_tool(
        self,
        server: swarmer_mcp.SwarmerMcpServer,
        name: str,
        arguments: dict | None = None,
        req_id: int = 1,
    ) -> dict:
        resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": {} if arguments is None else arguments},
            }
        )
        self.assertIsNotNone(resp)
        assert resp is not None
        self.assertIn("result", resp, msg=f"unexpected error response: {resp}")
        return resp["result"]

    def _make_git_worktree_task(
        self,
        repo: Path,
        task_id: str,
        branch: str,
        filename: str,
        content: str,
        *,
        done_status: str | None = "ok",
    ) -> tuple[Path, Path]:
        wt_path = self.root / "worktrees" / task_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", "-b", branch, str(wt_path))
        (wt_path / filename).write_text(content, encoding="utf-8")
        _git(wt_path, "add", filename)
        _git(wt_path, "commit", "-m", f"add {filename}")
        done = (
            {
                "schema_version": 1,
                "task_id": task_id,
                "status": done_status,
                "summary": f"Added {filename}",
            }
            if done_status is not None
            else None
        )
        tdir = self._create_task(
            task_id,
            f"conv-{task_id}",
            cwd=repo,
            extra_meta={
                "git_repo_root": str(repo.resolve()),
                "worktree_path": str(wt_path.resolve()),
                "worktree_branch": branch,
                "base_sha": _git(repo, "rev-parse", "HEAD"),
            },
            done=done,
        )
        return tdir, wt_path

    def test_stdio_subprocess_handshake_and_stdout_purity(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "resources/read",
                "params": {"uri": "ui://swarmer/dashboard.html"},
            },
        ]
        stdin_payload = "".join(json.dumps(r) + "\n" for r in requests)
        proc = subprocess.run(
            [sys.executable, str(self.mcp_script)],
            input=stdin_payload,
            capture_output=True,
            text=True,
            cwd=str(self.root),  # neutral cwd verifies sys.path bootstrap
            env=os.environ.copy(),
            timeout=20,
            check=True,
        )
        self.assertEqual(proc.stderr, "")
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        # 5 responses expected; notifications/initialized MUST emit NO stdout line.
        self.assertEqual(len(lines), 5, msg=proc.stdout)
        parsed = [json.loads(ln) for ln in lines]
        self.assertEqual([p["id"] for p in parsed], [1, 2, 3, 4, 5])

        init_res = parsed[0]["result"]
        self.assertEqual(init_res["protocolVersion"], "2025-06-18")
        self.assertEqual(init_res["capabilities"], {"tools": {}, "resources": {}})
        self.assertEqual(init_res["serverInfo"]["name"], "swarmer-dashboard")
        self.assertEqual(init_res["serverInfo"]["version"], "1.7.0")

        self.assertEqual(parsed[1]["result"], {})
        tools = parsed[2]["result"]["tools"]
        self.assertEqual(len(tools), 9)
        resources = parsed[3]["result"]["resources"]
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["uri"], "ui://swarmer/dashboard.html")
        self.assertEqual(resources[0]["mimeType"], "text/html;profile=mcp-app")

        contents = parsed[4]["result"]["contents"]
        self.assertEqual(len(contents), 1)
        html = contents[0]["text"]
        self.assertEqual(contents[0]["mimeType"], "text/html;profile=mcp-app")
        self.assertGreater(len(html.encode("utf-8")), 0)
        self.assertLess(len(html.encode("utf-8")), 500 * 1024)

        # --self-test flag emits valid JSON and exits 0.
        st_proc = subprocess.run(
            [sys.executable, str(self.mcp_script), "--self-test"],
            capture_output=True,
            text=True,
            cwd=str(self.root),
            env=os.environ.copy(),
            timeout=15,
            check=True,
        )
        st = json.loads(st_proc.stdout)
        self.assertTrue(st["ok"])
        self.assertEqual(st["tool_count"], 9)
        self.assertEqual(st["resource_count"], 1)

        # Stray print inside a tool handler is diverted to stderr, never stdout.
        log_buf = io.StringIO()
        out_buf = io.StringIO()
        server = swarmer_mcp.SwarmerMcpServer(log_stream=log_buf)

        def noisy_handler(_args: dict) -> dict:
            print("NOISY_DEBUG_LINE")
            return swarmer_mcp._tool_result("ok", {"ok": True})

        with mock.patch.dict(swarmer_mcp._TOOL_HANDLERS, {"app_run_doctor": noisy_handler}):
            in_buf = io.StringIO(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "app_run_doctor", "arguments": {}},
                    }
                )
                + "\n"
            )
            server.serve(in_buf, out_buf)
        self.assertNotIn("NOISY_DEBUG_LINE", out_buf.getvalue())
        self.assertIn("NOISY_DEBUG_LINE", log_buf.getvalue())
        self.assertEqual(json.loads(out_buf.getvalue())["result"]["structuredContent"], {"ok": True})

    def test_tool_meta_and_resource_contracts_and_env_override(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())
        tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert tools_resp is not None
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}

        open_meta = tools["open_dashboard"]["_meta"]
        self.assertEqual(open_meta["ui"]["resourceUri"], "ui://swarmer/dashboard.html")
        entrypoints = open_meta["com.google.antigravity/ui"]["entrypoints"]
        by_type = {e["type"]: e for e in entrypoints}
        self.assertIn("aux_pane", by_type)
        self.assertTrue(by_type["aux_pane"]["hideFloatingComposer"])
        self.assertIn("global", by_type)

        app_tools = [name for name in tools if name.startswith("app_")]
        self.assertEqual(len(app_tools), 8)
        for name in app_tools:
            self.assertEqual(tools[name]["_meta"]["ui"]["visibility"], ["app"], msg=name)

        res_resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": "ui://swarmer/dashboard.html"},
            }
        )
        assert res_resp is not None
        item = res_resp["result"]["contents"][0]
        self.assertEqual(item["mimeType"], "text/html;profile=mcp-app")
        html = item["text"]
        html_bytes = html.encode("utf-8")
        self.assertGreater(len(html_bytes), 100)
        self.assertLess(len(html_bytes), 500 * 1024)
        self.assertIsNone(re.search(r"<script\b[^>]*\bsrc\s*=", html, flags=re.IGNORECASE))
        self.assertIsNone(
            re.search(r"<link\b[^>]*\bhref\s*=\s*['\"]?https?:", html, flags=re.IGNORECASE)
        )

        # SWARMER_DASHBOARD_HTML valid override, missing, empty, and >10 MiB.
        custom_html = self.root / "custom_dashboard.html"
        custom_html.write_text("<!doctype html><html><body>CUSTOM_OK</body></html>", encoding="utf-8")
        with mock.patch.dict(os.environ, {"SWARMER_DASHBOARD_HTML": str(custom_html)}):
            ov = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "resources/read",
                    "params": {"uri": "ui://swarmer/dashboard.html"},
                }
            )
            assert ov is not None
            self.assertIn("CUSTOM_OK", ov["result"]["contents"][0]["text"])

        with mock.patch.dict(os.environ, {"SWARMER_DASHBOARD_HTML": str(self.root / "missing.html")}):
            miss = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/read",
                    "params": {"uri": "ui://swarmer/dashboard.html"},
                }
            )
            assert miss is not None
            self.assertEqual(miss["error"]["code"], -32002)

        empty_html = self.root / "empty.html"
        empty_html.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"SWARMER_DASHBOARD_HTML": str(empty_html)}):
            emp = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "resources/read",
                    "params": {"uri": "ui://swarmer/dashboard.html"},
                }
            )
            assert emp is not None
            self.assertEqual(emp["error"]["code"], -32002)

        big_html = self.root / "big.html"
        with big_html.open("wb") as fh:
            fh.truncate((10 * 1024 * 1024) + 1)
        with mock.patch.dict(os.environ, {"SWARMER_DASHBOARD_HTML": str(big_html)}):
            too_big = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "resources/read",
                    "params": {"uri": "ui://swarmer/dashboard.html"},
                }
            )
            assert too_big is not None
            self.assertEqual(too_big["error"]["code"], -32603)

    def test_open_dashboard_refresh_inspect_and_doctor(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())
        pk_a = swarmer_common.project_key("proj-a", str(self.workspace.resolve()))
        pk_b = swarmer_common.project_key("proj-b", str(self.other_ws.resolve()))

        huge_report = "# Report\n\n" + ("R" * 40_000)
        self._create_task(
            "t-a-done",
            "c-a-done",
            title="Project A Done",
            cwd=self.workspace,
            project_id="proj-a",
            project_key=pk_a,
            extra_meta={
                "git_repo_root": str(self.workspace.resolve()),
                "worktree_branch": "swarmer/t-a-done",
                "worktree_path": str(self.root / "wt-a"),
            },
            done={
                "schema_version": 1,
                "status": "ok",
                "summary": "Done A",
                "files_changed": ["a.py", "b.py"],
                "attestation": {"base_sha": "aaa111", "head_sha": "bbb222", "commits_added": 1},
                "tokens": {
                    "total_input_tokens": 1200,
                    "total_output_tokens": 300,
                    "total_cache_read_tokens": 9000,
                    "total_compactions": 2,
                },
            },
            report_md=huge_report,
        )
        self._create_task(
            "t-b-run",
            "c-b-run",
            title="Project B Running",
            cwd=self.other_ws,
            project_id="proj-b",
            project_key=pk_b,
            extra_meta={"created_ts": time.time() - (10 * 86400)},
        )

        # open_dashboard({}) defaults to all_projects=True and concise <=12 line summary.
        open_res = self._call_tool(server, "open_dashboard", {})
        self.assertFalse(open_res["isError"])
        summary_lines = open_res["content"][0]["text"].splitlines()
        self.assertLessEqual(len(summary_lines), 12)
        snap = open_res["structuredContent"]
        self.assertEqual(snap["version"], "1.7.0")
        self.assertTrue(snap["scope"]["all_projects"])
        self.assertEqual({t["task_id"] for t in snap["tasks"]}, {"t-a-done", "t-b-run"})

        # app_refresh scoped to project A, live=False (must not invoke RPC).
        with mock.patch.object(swarmer_mcp, "live_conversation_snapshot") as live_mock:
            ref_a = self._call_tool(
                server,
                "app_refresh",
                {"all_projects": False, "project_id": "proj-a", "cwd": str(self.workspace), "live": False},
            )
            live_mock.assert_not_called()
        snap_a = ref_a["structuredContent"]
        self.assertFalse(snap_a["scope"]["all_projects"])
        self.assertEqual([t["task_id"] for t in snap_a["tasks"]], ["t-a-done"])

        # app_refresh with days window excludes 10-day-old task.
        ref_days = self._call_tool(server, "app_refresh", {"all_projects": True, "days": 2, "live": False})
        self.assertEqual([t["task_id"] for t in ref_days["structuredContent"]["tasks"]], ["t-a-done"])

        # app_inspect_task on real fixture: report truncated <= 32768 chars, attestation, tokens, flags.
        insp = self._call_tool(server, "app_inspect_task", {"task_id": "t-a-done"})
        self.assertFalse(insp["isError"])
        idata = insp["structuredContent"]
        self.assertTrue(idata["ok"])
        self.assertLessEqual(len(idata["report_md"]), swarmer_mcp.MAX_REPORT_CHARS)
        self.assertTrue(idata["report_md"].endswith("...(truncated)"))
        self.assertEqual(idata["attestation"]["head_sha"], "bbb222")
        self.assertEqual(idata["files_changed"], ["a.py", "b.py"])
        self.assertEqual(idata["tokens"]["active_tokens"], 1500)
        self.assertEqual(idata["tokens"]["cache_read_tokens"], 9000)
        self.assertEqual(idata["tokens"]["compactions"], 2)
        self.assertTrue(idata["can_merge"])
        self.assertFalse(idata["can_cancel"])

        # Path-traversal / unsafe task_id rejection.
        for bad_id in ("../secret", "a/b", "foo\\bar", "", ".leading", "has space", "a" * 129, "nonexistent"):
            bad_res = self._call_tool(server, "app_inspect_task", {"task_id": bad_id})
            self.assertTrue(bad_res["isError"], msg=f"expected error for {bad_id!r}")
            self.assertFalse(bad_res["structuredContent"]["ok"], msg=f"expected ok=False for {bad_id!r}")

        # app_run_doctor returns structured checks, warnings, errors.
        doc_res = self._call_tool(server, "app_run_doctor", {"cwd": str(self.workspace), "all_targets": False})
        self.assertFalse(doc_res["isError"])
        doc = doc_res["structuredContent"]
        self.assertIn("healthy", doc)
        self.assertIsInstance(doc["checks"], list)
        self.assertGreater(len(doc["checks"]), 0)
        self.assertIsInstance(doc["warnings"], list)
        self.assertIsInstance(doc["errors"], list)

    def test_merge_dry_run_is_readonly_and_detects_conflicts(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())
        repo = self.root / "repo"
        _init_git_repo(repo)
        self._make_git_worktree_task(
            repo, "t-merge-ff", "swarmer/t-merge-ff", "feature.txt", "hello ff\n"
        )
        head_before = _git(repo, "rev-parse", "HEAD")
        branch_before = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        status_before = _git(repo, "status", "--porcelain")

        res = self._call_tool(server, "app_merge_dry_run", {"task_id": "t-merge-ff"})
        self.assertFalse(res["isError"])
        data = res["structuredContent"]
        self.assertTrue(data["ok"])
        self.assertTrue(data["would_merge"])
        self.assertFalse(data["already_merged"])
        self.assertEqual(data["commits_ahead"], 1)
        self.assertTrue(data["fast_forward_possible"])
        self.assertFalse(data["conflict_detected"])
        self.assertIn("feature.txt", data["diff_stat"])
        self.assertEqual(data["branch"], "swarmer/t-merge-ff")
        self.assertEqual(Path(data["target_repo"]).resolve(), repo.resolve())

        # Main repo HEAD, branch, working tree MUST remain completely untouched.
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD"), branch_before)
        self.assertEqual(_git(repo, "status", "--porcelain"), status_before)
        self.assertFalse((repo / "feature.txt").exists())

        # Conflict case: modify README.md on both branch and main.
        self._make_git_worktree_task(
            repo, "t-merge-conf", "swarmer/t-merge-conf", "README.md", "# branch line\n"
        )
        (repo / "README.md").write_text("# main line\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "main README edit")
        head_conf_before = _git(repo, "rev-parse", "HEAD")
        status_conf_before = _git(repo, "status", "--porcelain")

        cres = self._call_tool(server, "app_merge_dry_run", {"task_id": "t-merge-conf"})
        cdata = cres["structuredContent"]
        self.assertTrue(cdata["conflict_detected"])
        self.assertFalse(cdata["would_merge"])
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), head_conf_before)
        self.assertEqual(_git(repo, "status", "--porcelain"), status_conf_before)
        self.assertFalse((repo / ".git" / "MERGE_HEAD").exists())

    def test_cancel_task_queued_flag_injection_and_guards(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())

        # 1. Queued task cancelled cleanly even with reason starting with '-'.
        t_q = self._create_task(
            "t-q-cancel",
            "",
            extra_meta={"queued": True, "launched": False, "state": "queued"},
        )
        tr_q = _write_transcript(self.app_data, "conv-q-keep", [{"type": "PLANNER_RESPONSE"}])
        flag_reason = "-f --force abort reason"
        res_q = self._call_tool(server, "app_cancel_task", {"task_id": "t-q-cancel", "reason": flag_reason})
        self.assertFalse(res_q["isError"], msg=res_q)
        self.assertTrue(res_q["structuredContent"]["ok"])
        stopped = swarmer.read_json(t_q / "STOPPED.json")
        self.assertEqual(stopped["error_class"], "cancelled")
        self.assertEqual(stopped["reason"], "user_cancelled")
        self.assertEqual(stopped["error"], flag_reason)
        self.assertTrue(tr_q.exists())

        # 2. Completed task (DONE.json present) refused safely; transcript untouched.
        t_done = self._create_task(
            "t-done-refuse",
            "conv-done-refuse",
            done={"schema_version": 1, "status": "ok", "summary": "already finished"},
        )
        tr_done = _write_transcript(self.app_data, "conv-done-refuse", [{"type": "PLANNER_RESPONSE"}])
        res_done = self._call_tool(server, "app_cancel_task", {"task_id": "t-done-refuse"})
        self.assertTrue(res_done["isError"])
        self.assertFalse(res_done["structuredContent"]["ok"])
        self.assertTrue((t_done / "DONE.json").exists())
        self.assertFalse((t_done / "STOPPED.json").exists())
        self.assertTrue(tr_done.exists())

        # 3. Caller-self guard refusal via ANTIGRAVITY_CONVERSATION_ID; transcript untouched.
        t_self = self._create_task("t-self-guard", "conv-self-1")
        tr_self = _write_transcript(self.app_data, "conv-self-1", [{"type": "PLANNER_RESPONSE"}])
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-self-1"}):
            res_self = self._call_tool(server, "app_cancel_task", {"task_id": "t-self-guard"})
        self.assertTrue(res_self["isError"])
        self.assertFalse(res_self["structuredContent"]["ok"])
        self.assertFalse((t_self / "STOPPED.json").exists())
        self.assertTrue(tr_self.exists())

    def test_cleanup_done_dry_run_and_safe_non_force(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())
        repo = self.root / "cleanup-repo"
        _init_git_repo(repo)
        with mock.patch.dict(os.environ, {"SWARMER_PRIMARY_WORKSPACE": str(repo)}):
            t_clean, wt_clean = self._make_git_worktree_task(
                repo, "t-wt-clean", "swarmer/t-wt-clean", "clean.txt", "clean\n"
            )
            t_dirty, wt_dirty = self._make_git_worktree_task(
                repo, "t-wt-dirty", "swarmer/t-wt-dirty", "dirty_base.txt", "merged\n"
            )
            t_unmerged, wt_unmerged = self._make_git_worktree_task(
                repo, "t-wt-unmerged", "swarmer/t-wt-unmerged", "unmerged.txt", "unmerged\n"
            )
            _git(repo, "merge", "--ff-only", "swarmer/t-wt-clean")
            _git(repo, "merge", "--no-ff", "-m", "merge dirty_base", "swarmer/t-wt-dirty")
            (wt_dirty / "uncommitted.txt").write_text("do not delete\n", encoding="utf-8")

            # Dry-run leaves all worktrees intact.
            dr = self._call_tool(server, "app_cleanup_done", {"dry_run": True, "cwd": str(repo)})
            self.assertFalse(dr["isError"])
            dr_data = dr["structuredContent"]
            self.assertTrue(dr_data["dry_run"])
            self.assertTrue(dr_data["ok"])
            self.assertEqual([c["task_id"] for c in dr_data["candidates"]], ["t-wt-clean"])
            self.assertEqual(dr_data["cleaned"], [])
            self.assertEqual({s["task_id"] for s in dr_data["skipped"]}, {"t-wt-dirty", "t-wt-unmerged"})
            self.assertTrue(wt_clean.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertTrue(wt_unmerged.exists())

            # Actual cleanup removes ONLY clean merged worktree and refuses dirty/unmerged.
            real = self._call_tool(server, "app_cleanup_done", {"dry_run": False, "cwd": str(repo)})
            self.assertFalse(real["isError"])
            rdata = real["structuredContent"]
            self.assertFalse(rdata["dry_run"])
            self.assertTrue(rdata["ok"])
            self.assertEqual([c["task_id"] for c in rdata["cleaned"]], ["t-wt-clean"])
            self.assertEqual({s["task_id"] for s in rdata["skipped"]}, {"t-wt-dirty", "t-wt-unmerged"})
            self.assertFalse(wt_clean.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertTrue(wt_unmerged.exists())
            self.assertTrue(bool(swarmer.read_json(t_clean / "meta.json").get("worktree_cleaned_at")))
            self.assertIsNone(swarmer.read_json(t_dirty / "meta.json").get("worktree_cleaned_at"))
            self.assertIsNone(swarmer.read_json(t_unmerged / "meta.json").get("worktree_cleaned_at"))

    def test_pin_and_unpin_invariant_roundtrip_and_no_double_hash(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())

        # Pin using cwd.
        p1 = self._call_tool(server, "app_pin_invariant", {"rule": "Never force push main", "cwd": str(self.workspace)})
        self.assertFalse(p1["isError"])
        d1 = p1["structuredContent"]
        self.assertTrue(d1["ok"])
        self.assertTrue(d1["added"])
        pkey = d1["project_key"]
        inv_path = self.state_dir / "projects" / pkey / "invariants.md"
        self.assertTrue(inv_path.exists())
        self.assertIn("Never force push main", inv_path.read_text(encoding="utf-8"))

        # Duplicate pin is idempotent.
        pdup = self._call_tool(server, "app_pin_invariant", {"rule": "never force push main", "cwd": str(self.workspace)})
        self.assertFalse(pdup["isError"])
        self.assertFalse(pdup["structuredContent"]["added"])

        # Pin using an already-hashed dir-<12hex> project_id MUST NOT double-hash!
        hashed_key = "dir-abcdef123456"
        p_hash = self._call_tool(
            server,
            "app_pin_invariant",
            {"rule": "Keep dashboard bundle self-contained", "project_id": hashed_key},
        )
        self.assertFalse(p_hash["isError"])
        self.assertEqual(p_hash["structuredContent"]["project_key"], hashed_key)
        self.assertIn(
            "Keep dashboard bundle self-contained",
            (self.state_dir / "projects" / hashed_key / "invariants.md").read_text(encoding="utf-8"),
        )

        # Reject empty and >500-char rules.
        for bad_rule in ("   ", "x" * 501):
            rb = self._call_tool(server, "app_pin_invariant", {"rule": bad_rule, "project_key": pkey})
            self.assertTrue(rb["isError"])
            self.assertFalse(rb["structuredContent"]["ok"])

        # Add second rule, unpin #1 by integer index, then #1 by text substring.
        self._call_tool(server, "app_pin_invariant", {"rule": "Always run unittest", "project_key": pkey})
        u1 = self._call_tool(server, "app_unpin_invariant", {"target": 1, "project_key": pkey})
        self.assertFalse(u1["isError"])
        self.assertEqual(u1["structuredContent"]["removed"], ["Never force push main"])
        self.assertEqual(u1["structuredContent"]["invariants"], ["Always run unittest"])

        u2 = self._call_tool(server, "app_unpin_invariant", {"target": "unittest", "project_key": pkey})
        self.assertFalse(u2["isError"])
        self.assertEqual(u2["structuredContent"]["removed"], ["Always run unittest"])
        self.assertEqual(u2["structuredContent"]["invariants"], [])
        self.assertFalse(inv_path.exists())

    def test_dag_serialization_and_payload_bounds(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())
        ext_task_id = "ext-seed-1"
        self._create_task(
            ext_task_id,
            "conv-ext-1",
            done={"schema_version": 1, "status": "ok", "summary": "external done"},
        )

        def fake_spawn(**kw):
            tid = kw["existing_task_id"]
            self._create_task(
                tid,
                f"c-{tid}",
                title=kw.get("title", tid),
                extra_meta={"queued": False, "launched": True, "state": "active"},
            )
            return 0

        res, rc = swarmer_chain.execute_chain_run(
            {
                "name": "dag-test",
                "steps": [
                    {"id": "prep", "title": "Prep", "mode": "single", "depends_on": [ext_task_id], "brief": "p"},
                    {"id": "part_a", "title": "Part A", "mode": "single", "depends_on": ["prep"], "brief": "a"},
                    {"id": "part_b", "title": "Part B", "mode": "single", "depends_on": ["prep"], "brief": "b"},
                    {"id": "merge", "title": "Merge", "mode": "single", "depends_on": ["part_a", "part_b"], "brief": "m"},
                ],
            },
            cwd=str(self.workspace),
            project_id="proj-v16",
            start_watcher=False,
            spawn_fn=fake_spawn,
        )
        self.assertEqual(rc, 0)
        cid = res["chain_id"]

        snap = self._call_tool(server, "app_refresh", {"all_projects": True})["structuredContent"]
        chain_map = {c["chain_id"]: c for c in snap["chains"]}
        self.assertIn(cid, chain_map)
        ch = chain_map[cid]
        self.assertEqual(ch["layers"], [["prep"], ["part_a", "part_b"], ["merge"]])
        node_ids = {n["id"] for n in ch["nodes"]}
        self.assertEqual(node_ids, {"prep", "part_a", "part_b", "merge"})
        edge_set = {(e["from"], e["to"], e["kind"]) for e in ch["edges"]}
        self.assertIn((ext_task_id, "prep", "external"), edge_set)
        self.assertIn(("prep", "part_a", "depends_on"), edge_set)
        self.assertIn(("prep", "part_b", "depends_on"), edge_set)
        self.assertIn(("part_a", "merge", "depends_on"), edge_set)
        self.assertIn(("part_b", "merge", "depends_on"), edge_set)
        self.assertIn("usage", ch)

        # Populate >50 tasks (with huge titles/reports), >20 chains, >20 memory entries, and huge invariants.
        pkey = swarmer_common.project_key("proj-v16", str(self.workspace.resolve()))
        for i in range(60):
            self._create_task(
                f"t-bulk-{i:03d}",
                f"c-bulk-{i:03d}",
                title=f"Bulk task {i} " + ("T" * 1500),
                project_key=pkey,
                extra_meta={"created_ts": time.time() - i},
                done={"schema_version": 1, "status": "ok", "summary": "S" * 2000},
                report_md="H" * 50_000,
            )
        croot = self.state_dir / "chains"
        croot.mkdir(parents=True, exist_ok=True)
        for i in range(25):
            swarmer.atomic_write_json(
                croot / f"chain-bulk-{i:03d}.json",
                {
                    "chain_id": f"chain-bulk-{i:03d}",
                    "name": f"bulk-chain-{i} " + ("C" * 300),
                    "project_key": pkey,
                    "cwd": str(self.workspace.resolve()),
                    "created_ts": time.time() - i,
                    "created_at": swarmer_common.now_iso(),
                    "layers": [["s1"]],
                    "steps": [{"id": "s1", "title": "S" * 300, "task_id": f"t-bulk-{i:03d}", "depends_on": [], "layer": 0}],
                },
            )
        pdir = self.state_dir / "projects" / pkey
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "invariants.md").write_text(
            "".join(f"- Invariant {i} " + ("I" * 5000) + "\n" for i in range(200)),
            encoding="utf-8",
        )
        (pdir / "memory.md").write_text(
            "".join(f"- Memory {i} " + ("M" * 2000) + "\n" for i in range(30)),
            encoding="utf-8",
        )

        big_snap = self._call_tool(server, "app_refresh", {"all_projects": True})["structuredContent"]
        self.assertLessEqual(len(big_snap["tasks"]), 50)
        self.assertLessEqual(len(big_snap["chains"]), 20)
        self.assertLessEqual(len(big_snap["memory_entries"]), 20)
        raw_bytes = json.dumps(big_snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLess(len(raw_bytes), 700_000)
        self.assertTrue(big_snap.get("truncated"))

    def test_protocol_error_handling_and_silent_notifications(self) -> None:
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())

        # Malformed JSON -> -32700 parse error.
        parse_err = json.loads(server.handle_raw_line("{not valid json") or "{}")
        self.assertEqual(parse_err["error"]["code"], -32700)
        self.assertIsNone(parse_err["id"])

        # Blank line ignored silently.
        self.assertIsNone(server.handle_raw_line("   \n"))

        # Invalid requests -> -32600.
        for bad_req in (
            [],
            "hello",
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2},
            {"jsonrpc": "2.0", "id": True, "method": "ping"},
        ):
            resp = server.handle_request(bad_req)
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32600, msg=f"req={bad_req!r}")

        # Unknown method -> -32601.
        um = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "no/such/method"})
        assert um is not None
        self.assertEqual(um["error"]["code"], -32601)

        # Unknown tool -> -32602.
        ut = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "no_such_tool", "arguments": {}},
            }
        )
        assert ut is not None
        self.assertEqual(ut["error"]["code"], -32602)

        # Bad params / invalid arg types -> -32602.
        bad_param_reqs = [
            {"jsonrpc": "2.0", "id": 10, "method": "ping", "params": ["not-dict"]},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "app_refresh", "arguments": []}},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"arguments": {}}},
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "app_refresh", "arguments": {"days": -1}}},
            {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "app_refresh", "arguments": {"live": "yes"}}},
            {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "app_cleanup_done", "arguments": {"dry_run": "no"}}},
            {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "app_inspect_task", "arguments": {"task_id": 123}}},
            {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "app_pin_invariant", "arguments": {"rule": 99}}},
            {"jsonrpc": "2.0", "id": 18, "method": "tools/call", "params": {"name": "app_unpin_invariant", "arguments": {"target": True}}},
        ]
        for breq in bad_param_reqs:
            resp = server.handle_request(breq)
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32602, msg=f"req={breq!r}")

        # Unknown resource URI -> -32002.
        ur = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "resources/read",
                "params": {"uri": "ui://swarmer/does-not-exist.html"},
            }
        )
        assert ur is not None
        self.assertEqual(ur["error"]["code"], -32002)

        # Notifications produce NO response.
        for notif in (
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
            {"jsonrpc": "2.0", "id": 21, "method": "notifications/custom"},
            {"jsonrpc": "2.0", "method": "ping"},
        ):
            self.assertIsNone(server.handle_request(notif), msg=f"notif={notif!r}")


class TestSwarmerMultiRootIsolation(unittest.TestCase):
    """Tests for Swarmer v1.6.1 multi-root workspace project_key isolation."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.primary = self.root / "primary-repo"
        self.primary_sub = self.primary / "packages" / "core"
        self.primary_wt = self.root / "primary-repo-wt"
        self.prefix_sibling = self.root / "primary-repo-other"
        self.secondary = self.root / "secondary-repo"
        self.secondary_sub = self.secondary / "src"
        self.secondary_wt = self.root / "secondary-repo-wt"
        self.unrelated_plain = self.root / "plain-outside"

        self.primary_sub.mkdir(parents=True)
        self.prefix_sibling.mkdir(parents=True)
        self.secondary_sub.mkdir(parents=True)
        self.unrelated_plain.mkdir(parents=True)

        _init_git_repo(self.primary)
        _git(self.primary, "worktree", "add", "-b", "feat-primary", str(self.primary_wt))
        _init_git_repo(self.secondary)
        _git(self.secondary, "worktree", "add", "-b", "feat-secondary", str(self.secondary_wt))
        _init_git_repo(self.prefix_sibling)

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.primary),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-primary-root",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-multi-1",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_identity_resolution_same_repo_worktree_foreign_and_zero_subprocess(self) -> None:
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("must not call subprocess.run")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("must not call subprocess.Popen")),
        ):
            # Omitted cwd, primary root, subdir, and linked worktree all stay on ANTIGRAVITY_PROJECT_ID.
            for same_cwd in (None, str(self.primary), str(self.primary_sub), str(self.primary_wt)):
                pid, pkey = swarmer_common.resolve_project_identity(None, same_cwd)
                self.assertEqual(pid, "proj-primary-root", msg=f"cwd={same_cwd!r}")
                self.assertEqual(pkey, "proj-primary-root", msg=f"cwd={same_cwd!r}")
                self.assertEqual(swarmer_common.project_key(None, same_cwd), "proj-primary-root")

            # Linked worktree as primary -> main repo matches too.
            pid_rev, pkey_rev = swarmer_common.resolve_project_identity(
                None, str(self.primary), primary_cwd=str(self.primary_wt)
            )
            self.assertEqual((pid_rev, pkey_rev), ("proj-primary-root", "proj-primary-root"))

            # Non-git parent dir containing a nested git repo stays on primary project_id.
            parent_ws = self.root / "parent-ws"
            nested_repo = parent_ws / "nested-app"
            nested_repo.mkdir(parents=True)
            (nested_repo / ".git").mkdir()
            pid_nest, pkey_nest = swarmer_common.resolve_project_identity(
                None, str(nested_repo), primary_cwd=str(parent_ws)
            )
            self.assertEqual((pid_nest, pkey_nest), ("proj-primary-root", "proj-primary-root"))

            # Foreign git repo, its subdir, and its linked worktree share one isolated dir-<12hex> key.
            sec_pid, sec_pkey = swarmer_common.resolve_project_identity(None, str(self.secondary))
            self.assertEqual(sec_pid, "")
            self.assertRegex(sec_pkey, r"^dir-[0-9a-f]{12}$")
            self.assertNotEqual(sec_pkey, "proj-primary-root")
            for alias_cwd in (str(self.secondary_sub), str(self.secondary_wt)):
                a_pid, a_pkey = swarmer_common.resolve_project_identity(None, alias_cwd)
                self.assertEqual(a_pid, "")
                self.assertEqual(a_pkey, sec_pkey, msg=f"alias_cwd={alias_cwd!r}")

            # Sibling prefix-collision repo and outside plain directory are isolated too.
            pref_pid, pref_pkey = swarmer_common.resolve_project_identity(None, str(self.prefix_sibling))
            self.assertEqual(pref_pid, "")
            self.assertRegex(pref_pkey, r"^dir-[0-9a-f]{12}$")
            self.assertNotEqual(pref_pkey, sec_pkey)

            plain_pid, plain_pkey = swarmer_common.resolve_project_identity(None, str(self.unrelated_plain))
            self.assertEqual(plain_pid, "")
            self.assertRegex(plain_pkey, r"^dir-[0-9a-f]{12}$")

            # Explicit --project-id override still wins unconditionally.
            exp_pid, exp_pkey = swarmer_common.resolve_project_identity("custom-override", str(self.secondary))
            self.assertEqual((exp_pid, exp_pkey), ("custom-override", "custom-override"))

    def test_memory_spawn_complete_resume_status_stats_bootstrap_archive_and_chain_isolation(self) -> None:
        # 1. Pin distinct invariants and memory entries in primary vs secondary.
        rc1, out1, err1 = _run_cli(["memory", "pin", "Primary rule only", "--cwd", str(self.primary)])
        self.assertEqual(rc1, 0, msg=err1)
        rc2, out2, err2 = _run_cli(["memory", "pin", "Secondary rule only", "--cwd", str(self.secondary)])
        self.assertEqual(rc2, 0, msg=err2)
        sec_pkey = swarmer_common.project_key(None, str(self.secondary))
        self.assertIn("proj-primary-root", json.loads(out1)["invariants_file"])
        self.assertIn(sec_pkey, json.loads(out2)["invariants_file"])

        _, show_p, _ = _run_cli(["memory", "show", "--cwd", str(self.primary)])
        _, show_s, _ = _run_cli(["memory", "show", "--cwd", str(self.secondary)])
        self.assertIn("Primary rule only", show_p)
        self.assertNotIn("Secondary rule only", show_p)
        self.assertIn("Secondary rule only", show_s)
        self.assertNotIn("Primary rule only", show_s)

        # 2. Spawn in primary and secondary; verify metadata isolation and CreateConversation payload.
        created: list[dict] = []
        seq = {"n": 0}

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "CreateConversation":
                seq["n"] += 1
                created.append(body)
                return {"conversation": {"id": f"conv-mr-{seq['n']}"}}
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            if method == "ListConversations":
                if body.get("tags") == ["swarmer"]:
                    return {
                        "conversations": [
                            {"id": "conv-mr-1", "state": {"runState": "RUN_STATE_IDLE"}},
                            {"id": "conv-mr-2", "state": {"runState": "RUN_STATE_IDLE"}},
                        ]
                    }
                return {"conversations": []}
            if method == "UpdateConversation":
                return {}
            return {}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            rc_sp_p, out_sp_p, err_sp_p = _run_cli(
                ["spawn", "--title", "Primary task", "--mode", "single", "--allow-single", "--cwd", str(self.primary), "--brief", "work primary"]
            )
            self.assertEqual(rc_sp_p, 0, msg=err_sp_p)
            tid_p = json.loads(out_sp_p)["task_id"]

            rc_sp_s, out_sp_s, err_sp_s = _run_cli(
                ["spawn", "--title", "Secondary task", "--mode", "single", "--allow-single", "--cwd", str(self.secondary), "--brief", "work secondary"]
            )
            self.assertEqual(rc_sp_s, 0, msg=err_sp_s)
            tid_s = json.loads(out_sp_s)["task_id"]

            meta_p = swarmer.read_json(self.state_dir / "tasks" / tid_p / "meta.json")
            meta_s = swarmer.read_json(self.state_dir / "tasks" / tid_s / "meta.json")
            self.assertEqual(meta_p["project_key"], "proj-primary-root")
            self.assertEqual(meta_p["project_id"], "proj-primary-root")
            self.assertEqual(meta_s["project_key"], sec_pkey)
            self.assertEqual(meta_s["project_id"], "")
            self.assertEqual(created[1].get("projectId"), "proj-primary-root")
            self.assertIn(f"TARGET WORKSPACE**: Operate inside `{self.secondary}`", created[1]["prompt"][0]["text"])

            # Complete secondary task -> memory entry goes ONLY to secondary project.
            rc_cp_s, _, err_cp_s = _run_cli(
                [
                    "complete",
                    tid_s,
                    "--status",
                    "ok",
                    "--no-archive",
                    "--summary",
                    "Completed secondary fix",
                    "--decisions",
                    "Secondary isolated decision",
                ]
            )
            self.assertEqual(rc_cp_s, 0, msg=err_cp_s)
            self.assertIn("Secondary isolated decision", swarmer_common.memory_path(sec_pkey).read_text(encoding="utf-8"))
            self.assertFalse(swarmer_common.memory_path("proj-primary-root").exists())

            # Resume secondary task even when SWARMER_PRIMARY_WORKSPACE points to secondary -> preserves sec_pkey.
            with mock.patch.dict(os.environ, {"SWARMER_PRIMARY_WORKSPACE": str(self.secondary)}):
                rc_res_s, out_res_s, err_res_s = _run_cli(
                    ["resume", tid_s, "--allow-single", "--keep-old", "--note", "follow up"]
                )
            self.assertEqual(rc_res_s, 0, msg=err_res_s)
            tid_s2 = json.loads(out_res_s)["task_id"]
            self.assertEqual(swarmer.read_json(self.state_dir / "tasks" / tid_s2 / "meta.json")["project_key"], sec_pkey)
            self.assertEqual(swarmer.read_json(self.state_dir / "tasks" / tid_s2 / "meta.json")["project_id"], "")

            # Primary status, stats, and bootstrap never see secondary tasks or invariants.
            _, out_st_p, _ = _run_cli(["status", "--cwd", str(self.primary)])
            _, out_st_s, _ = _run_cli(["status", "--cwd", str(self.secondary)])
            self.assertEqual([t["task_id"] for t in json.loads(out_st_p)["tasks"]], [tid_p])
            self.assertEqual({t["task_id"] for t in json.loads(out_st_s)["tasks"]}, {tid_s, tid_s2})

            _, out_stats_p, _ = _run_cli(["stats", "--cwd", str(self.primary)])
            _, out_stats_s, _ = _run_cli(["stats", "--cwd", str(self.secondary)])
            self.assertEqual(json.loads(out_stats_p)["total"], 1)
            self.assertEqual(json.loads(out_stats_s)["total"], 2)

            _, out_bs_p, _ = _run_cli(["bootstrap", "--json", "--cwd", str(self.primary)])
            _, out_bs_s, _ = _run_cli(["bootstrap", "--json", "--cwd", str(self.secondary)])
            bs_p = json.loads(out_bs_p)
            bs_s = json.loads(out_bs_s)
            self.assertEqual(bs_p["project_key"], "proj-primary-root")
            self.assertEqual(bs_p["invariants"], ["Primary rule only"])
            self.assertEqual(bs_s["project_key"], sec_pkey)
            self.assertEqual(bs_s["invariants"], ["Secondary rule only"])

            # Explicit --project-id primary query must not pull in secondary tasks either.
            _, out_bs_exp, _ = _run_cli(["bootstrap", "--json", "--project-id", "proj-primary-root", "--cwd", str(self.primary)])
            bs_exp = json.loads(out_bs_exp)
            self.assertEqual([t["task_id"] for t in bs_exp["active_tasks"]], [tid_p])
            self.assertEqual(bs_exp["recent_tasks"], [])

            # Primary `archive --all --dry-run` must NOT sweep tracked secondary conversation conv-mr-2.
            _, out_arch, _ = _run_cli(["archive", "--all", "--dry-run", "--cwd", str(self.primary)])
            arch_data = json.loads(out_arch)
            self.assertNotIn("conv-mr-2", arch_data.get("would_archive", []))

            # Chain run/list scoped to secondary stays isolated from primary.
            spec_path = self.root / "sec-chain.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "name": "sec-pipe",
                        "steps": [{"id": "only", "title": "Only sec", "mode": "single", "brief": "do it"}],
                    }
                ),
                encoding="utf-8",
            )
            rc_ch, out_ch, err_ch = _run_cli(["chain", "run", str(spec_path), "--cwd", str(self.secondary)])
            self.assertEqual(rc_ch, 0, msg=err_ch)
            sec_chain_id = json.loads(out_ch)["chain_id"]
            _, out_cl_p, _ = _run_cli(["chain", "list", "--cwd", str(self.primary)])
            _, out_cl_s, _ = _run_cli(["chain", "list", "--cwd", str(self.secondary)])
            self.assertEqual(json.loads(out_cl_p)["chains"], [])
            self.assertEqual([c["chain_id"] for c in json.loads(out_cl_s)["chains"]], [sec_chain_id])

        # 3. MCP dashboard projects[] shows distinct entries with clean labels (and disambiguates duplicate basenames).
        dup_a = self.root / "client-a" / "app"
        dup_b = self.root / "client-b" / "app"
        dup_a.mkdir(parents=True)
        dup_b.mkdir(parents=True)
        _init_git_repo(dup_a)
        _init_git_repo(dup_b)
        pk_da = swarmer_common.project_key(None, str(dup_a))
        pk_db = swarmer_common.project_key(None, str(dup_b))
        for tid_d, d_cwd, d_pk in (("t-dup-a", dup_a, pk_da), ("t-dup-b", dup_b, pk_db)):
            td = self.state_dir / "tasks" / tid_d
            td.mkdir(parents=True, exist_ok=True)
            swarmer.atomic_write_json(
                td / "meta.json",
                {
                    "schema_version": 1,
                    "task_id": tid_d,
                    "title": tid_d,
                    "conversation_id": f"c-{tid_d}",
                    "execution_target": "local",
                    "project_id": "",
                    "project_key": d_pk,
                    "cwd": str(d_cwd),
                    "mode": "single",
                    "access": "rw",
                    "model": "gemini-helium-xhigh",
                    "created_ts": time.time(),
                    "created_at": swarmer_common.now_iso(),
                },
            )
        server = swarmer_mcp.SwarmerMcpServer(log_stream=io.StringIO())
        snap_all = server.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "app_refresh", "arguments": {"all_projects": True}}}
        )["result"]["structuredContent"]
        proj_by_key = {p["project_key"]: p for p in snap_all["projects"]}
        self.assertEqual(proj_by_key["proj-primary-root"]["label"], "primary-repo")
        self.assertEqual(proj_by_key[sec_pkey]["label"], "secondary-repo")
        self.assertEqual(proj_by_key[pk_da]["label"], "client-a/app")
        self.assertEqual(proj_by_key[pk_db]["label"], "client-b/app")

        snap_sec = server.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "app_refresh", "arguments": {"cwd": str(self.secondary), "all_projects": False}}}
        )["result"]["structuredContent"]
        self.assertEqual(snap_sec["scope"]["project_key"], sec_pkey)
        self.assertEqual([i["text"] for i in snap_sec["invariants"]], ["Secondary rule only"])

    def test_post_compact_hook_multi_root_zero_subprocess(self) -> None:
        sec_pkey = swarmer_common.project_key(None, str(self.secondary))
        swarmer_common.pin_invariant("proj-primary-root", "Primary hook rule")
        swarmer_common.pin_invariant(sec_pkey, "Secondary hook rule")
        tp = _write_transcript(
            self.app_data,
            "coord-mr-hook",
            [{"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 1}],
        )
        ev_reg = {
            "conversationId": "coord-mr-hook",
            "invocationNum": 0,
            "lastUserInput": "/swarmer start",
            "projectId": "proj-primary-root",
            "cwd": str(self.secondary),
            "workspacePaths": [str(self.primary), str(self.secondary)],
            "transcriptPath": str(tp),
        }
        out_reg = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("hook must not call subprocess.run")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("hook must not call subprocess.Popen")),
            redirect_stdout(out_reg),
        ):
            rc = post_compact_hook._run(ev_reg)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_reg.getvalue()), {})
        coord = swarmer.read_json(self.state_dir / "coordinators" / "coord-mr-hook.json")
        self.assertEqual(coord["project_key"], sec_pkey)
        self.assertEqual(coord["project_id"], "")

        # Trigger a new compaction while cwd/env point at primary -> recovery MUST still use sec_pkey!
        _write_transcript(
            self.app_data,
            "coord-mr-hook",
            [
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 1},
                {"type": "CHECKPOINT", "source": "SYSTEM", "step_index": 5},
            ],
        )
        out_rec = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("hook must not call subprocess.run")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("hook must not call subprocess.Popen")),
            mock.patch.dict(os.environ, {"SWARMER_PRIMARY_WORKSPACE": str(self.secondary)}),
            redirect_stdout(out_rec),
        ):
            rc2 = post_compact_hook._run(
                {
                    "conversationId": "coord-mr-hook",
                    "invocationNum": 0,
                    "cwd": str(self.secondary),
                    "transcriptPath": str(tp),
                }
            )
        self.assertEqual(rc2, 0)
        injected = json.loads(out_rec.getvalue())["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Secondary hook rule", injected)
        self.assertNotIn("Primary hook rule", injected)


class TestSwarmerV17SwarmEnforceAndIdleFix(unittest.TestCase):
    """Comprehensive tests for Swarmer v1.7.0 swarm enforcement, remote parity, and background-task idle fix."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "SWARMER_PRIMARY_WORKSPACE": str(self.workspace),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-v17",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-v17",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.loadavg_patch = mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5))
        self.loadavg_patch.start()

    def tearDown(self) -> None:
        self.loadavg_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_task(
        self,
        task_id: str,
        conv_id: str,
        *,
        title: str = "Task v17",
        mode: str = "swarm",
        extra_meta: dict | None = None,
    ) -> Path:
        tdir = self.state_dir / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        meta: dict = {
            "schema_version": 1,
            "task_id": task_id,
            "title": title,
            "conversation_id": conv_id,
            "execution_target": "local",
            "project_id": "proj-v17",
            "project_key": "proj-v17",
            "cwd": str(self.workspace),
            "mode": mode,
            "access": "rw",
            "model": "gemini-helium-xhigh",
            "created_ts": time.time(),
            "created_at": swarmer_common.now_iso(),
        }
        if extra_meta:
            meta.update(extra_meta)
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        if conv_id:
            swarmer.atomic_write_json(
                self.state_dir / "by_conv" / f"{conv_id}.json",
                {"task_id": task_id, "task_dir": str(tdir)},
            )
        return tdir

    def test_enforce_swarm_spawn_upgrade_tags_and_allow_single(self) -> None:
        captured: list[dict] = []
        seq = {"n": 0}

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "CreateConversation":
                seq["n"] += 1
                captured.append(body)
                return {"conversation": {"id": f"c-enf-{seq['n']}"}}
            return {"conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            # 1. Default omitted --mode launches swarm with explicit "swarm" + "swarmer-swarm" tags
            rc0, out0, err0 = _run_cli(
                ["spawn", "--title", "Default mode", "--cwd", str(self.workspace), "--brief", "do work"]
            )
            self.assertEqual(rc0, 0, msg=err0)
            info0 = json.loads(out0)
            self.assertEqual(info0["mode"], "swarm")
            self.assertTrue(info0["enforce_swarm"])
            self.assertIsNone(info0["mode_upgraded_from"])
            self.assertIn("swarm", captured[0]["tags"])
            self.assertIn("swarmer-swarm", captured[0]["tags"])
            self.assertNotIn("swarmer-single", captured[0]["tags"])
            self.assertTrue(captured[0]["prompt"][0]["text"].startswith("/swarm [SWARMER_TASK_ID="))

            # 2. --mode single without --allow-single auto-upgrades to swarm
            rc1, out1, err1 = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Upgrade me",
                    "--mode",
                    "single",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "should upgrade",
                ]
            )
            self.assertEqual(rc1, 0, msg=err1)
            self.assertIn("auto-upgraded", err1)
            info1 = json.loads(out1)
            self.assertEqual(info1["mode"], "swarm")
            self.assertTrue(info1["enforce_swarm"])
            self.assertEqual(info1["mode_upgraded_from"], "single")
            meta1 = swarmer.read_json(self.state_dir / "tasks" / info1["task_id"] / "meta.json")
            self.assertEqual(meta1["mode"], "swarm")
            self.assertTrue(meta1["enforce_swarm"])
            self.assertEqual(meta1["mode_upgraded_from"], "single")
            self.assertIn("swarm", captured[1]["tags"])
            self.assertIn("swarmer-swarm", captured[1]["tags"])
            self.assertNotIn("swarmer-single", captured[1]["tags"])
            self.assertTrue(captured[1]["prompt"][0]["text"].startswith("/swarm [SWARMER_TASK_ID="))
            self.assertIn("workers_count >= 1", captured[1]["prompt"][0]["text"])

            # 3. --mode single --allow-single stays single without /swarm prefix or "swarm" tag
            rc2, out2, err2 = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Allowed single",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "stay single",
                ]
            )
            self.assertEqual(rc2, 0, msg=err2)
            info2 = json.loads(out2)
            self.assertEqual(info2["mode"], "single")
            self.assertIsNone(info2["mode_upgraded_from"])
            meta2 = swarmer.read_json(self.state_dir / "tasks" / info2["task_id"] / "meta.json")
            self.assertEqual(meta2["mode"], "single")
            self.assertIsNone(meta2["mode_upgraded_from"])
            self.assertNotIn("swarm", captured[2]["tags"])
            self.assertIn("swarmer-single", captured[2]["tags"])
            self.assertFalse(captured[2]["prompt"][0]["text"].startswith("/swarm "))
            self.assertTrue(captured[2]["prompt"][0]["text"].startswith("[SWARMER_TASK_ID="))

    def test_mode_policy_precedence_validation_and_config_cli(self) -> None:
        # 1. Built-in defaults
        p0 = swarmer_common.resolve_mode_policy()
        self.assertEqual(p0["mode"], "swarm")
        self.assertEqual(p0["default_mode"], "swarm")
        self.assertTrue(p0["enforce_swarm"])
        self.assertIsNone(p0["mode_upgraded_from"])
        self.assertFalse(p0["enforced_swarm"])
        self.assertEqual(p0["sources"], {"mode": "default", "enforce_swarm": "default"})

        # 2. User config overrides defaults via CLI
        rc_m, _, err_m = _run_cli(["config", "set", "default_mode", "single"])
        rc_e, _, err_e = _run_cli(["config", "set", "enforce_swarm", "false"])
        self.assertEqual(rc_m, 0, msg=err_m)
        self.assertEqual(rc_e, 0, msg=err_e)
        pu = swarmer_common.resolve_mode_policy()
        self.assertEqual(pu["mode"], "single")
        self.assertEqual(pu["default_mode"], "single")
        self.assertFalse(pu["enforce_swarm"])
        self.assertEqual(pu["sources"], {"mode": "user_config", "enforce_swarm": "user_config"})

        # 3. Project config overrides user config (with whitespace/case normalization for default_mode)
        proj_cfg = {"default_mode": "  SINGLE  ", "enforce_swarm": True}
        pp = swarmer_common.resolve_mode_policy(project_cfg=proj_cfg)
        self.assertEqual(pp["default_mode"], "single")
        self.assertTrue(pp["enforce_swarm"])
        self.assertEqual(pp["mode"], "swarm")
        self.assertEqual(pp["mode_upgraded_from"], "single")
        self.assertTrue(pp["enforced_swarm"])
        self.assertEqual(pp["sources"], {"mode": "project_config", "enforce_swarm": "project_config"})

        # 4. CLI overrides project config
        pc = swarmer_common.resolve_mode_policy(project_cfg=proj_cfg, cli_mode="single", allow_single=True)
        self.assertEqual(pc["mode"], "single")
        self.assertIsNone(pc["mode_upgraded_from"])
        self.assertFalse(pc["enforced_swarm"])
        self.assertEqual(pc["sources"]["mode"], "cli")

        # 5. Strict validation rejects invalid default_mode / cli_mode / enforce_swarm
        for bad_mode in ("turbo", "", 123, True):
            with self.assertRaises(ValueError, msg=repr(bad_mode)):
                swarmer_common.resolve_mode_policy(project_cfg={"default_mode": bad_mode})
        for bad_bool in ("true", "false", 1, 0, 1.0, []):
            with self.assertRaises(ValueError, msg=repr(bad_bool)):
                swarmer_common.resolve_mode_policy(project_cfg={"enforce_swarm": bad_bool})
        with self.assertRaises(ValueError):
            swarmer_common.resolve_mode_policy(cli_mode="invalid")

        for bad_argv in (
            ["config", "set", "default_mode", "multi"],
            ["config", "set", "enforce_swarm", "maybe"],
        ):
            rc_bad, _, _ = _run_cli(bad_argv)
            self.assertEqual(rc_bad, 2, msg=str(bad_argv))

        # 6. config show and models surface default_mode and enforce_swarm + sources
        (self.workspace / ".swarmer.json").write_text(json.dumps(proj_cfg), encoding="utf-8")
        rc_sh, out_sh, err_sh = _run_cli(["config", "show", "--cwd", str(self.workspace)])
        self.assertEqual(rc_sh, 0, msg=err_sh)
        sh = json.loads(out_sh)
        self.assertEqual(sh["effective"]["default_mode"], "single")
        self.assertTrue(sh["effective"]["enforce_swarm"])
        self.assertEqual(sh["sources"]["default_mode"], "project_config")
        self.assertEqual(sh["sources"]["enforce_swarm"], "project_config")

        rc_md, out_md, err_md = _run_cli(["models", "--cwd", str(self.workspace)])
        self.assertEqual(rc_md, 0, msg=err_md)
        md = json.loads(out_md)
        self.assertEqual(md["effective"]["default_mode"], "single")
        self.assertTrue(md["effective"]["enforce_swarm"])

        # Invalid .swarmer.json enforce_swarm fails spawn with exit 2
        (self.workspace / ".swarmer.json").write_text(json.dumps({"enforce_swarm": "yes"}), encoding="utf-8")
        rc_inv, _, err_inv = _run_cli(
            ["spawn", "--title", "Bad cfg", "--cwd", str(self.workspace), "--brief", "x"]
        )
        self.assertEqual(rc_inv, 2)
        self.assertIn("invalid_mode_policy", err_inv)
        (self.workspace / ".swarmer.json").unlink()

        # 7. config reset restores defaults
        rc_rs, _, err_rs = _run_cli(["config", "reset"])
        self.assertEqual(rc_rs, 0, msg=err_rs)
        pr = swarmer_common.resolve_mode_policy()
        self.assertEqual(pr["default_mode"], "swarm")
        self.assertTrue(pr["enforce_swarm"])

    def test_resume_upgrades_old_single_task_unless_allow_single(self) -> None:
        self._create_task("t-old-single", "c-old-single", title="Legacy single", mode="single")
        swarmer.atomic_write_json(
            self.state_dir / "tasks" / "t-old-single" / "STOPPED.json",
            {"error_class": "idle_no_report", "reason": "stopped"},
        )
        captured: list[dict] = []
        seq = {"n": 0}

        def fake_rpc(method: str, body: dict) -> dict:
            if method == "CreateConversation":
                seq["n"] += 1
                captured.append(body)
                return {"conversation": {"id": f"c-res-{seq['n']}"}}
            return {"state": {"runState": "RUN_STATE_IDLE"}, "conversations": []}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=fake_rpc):
            # Omitting --mode on resume upgrades legacy single -> swarm
            rc1, out1, err1 = _run_cli(["resume", "t-old-single", "--keep-old"])
            self.assertEqual(rc1, 0, msg=err1)
            r1 = json.loads(out1)
            self.assertEqual(r1["mode"], "swarm")
            self.assertEqual(r1["mode_upgraded_from"], "single")
            self.assertIn("swarm", captured[0]["tags"])
            self.assertIn("swarmer-swarm", captured[0]["tags"])

            # --allow-single preserves single mode
            rc2, out2, err2 = _run_cli(["resume", "t-old-single", "--allow-single", "--keep-old"])
            self.assertEqual(rc2, 0, msg=err2)
            r2 = json.loads(out2)
            self.assertEqual(r2["mode"], "single")
            self.assertIsNone(r2["mode_upgraded_from"])
            self.assertNotIn("swarm", captured[1]["tags"])
            self.assertIn("swarmer-single", captured[1]["tags"])

    def test_chain_run_enforce_swarm_allow_single_and_step_queued_forwarding(self) -> None:
        # 1. Template audit-fix-reaudit has swarm reaudit; research/plan carry allow_single=True; no single+cross_verify contradiction
        for tpl_name in ("research-implement", "plan-build-verify", "fanout-integrate", "audit-fix-reaudit"):
            rendered = swarmer_templates.render_template(tpl_name, {"goal": "Check v17"}, cwd=self.workspace)
            for st in rendered["steps"]:
                self.assertFalse(
                    st.get("mode") == "single" and bool(st.get("cross_verify")),
                    msg=f"{tpl_name}/{st['id']} has contradictory single + cross_verify=True",
                )
        afr = {s["id"]: s for s in swarmer_templates.render_template("audit-fix-reaudit", {"goal": "G"})["steps"]}
        self.assertEqual(afr["reaudit"]["mode"], "swarm")
        self.assertTrue(afr["reaudit"]["cross_verify"])

        # 2. chain run --dry-run enforces swarm on unflagged single step, honors step allow_single=True and CLI --allow-single
        spec_path = self.root / "enforce_chain.json"
        spec_path.write_text(
            json.dumps(
                {
                    "name": "enforce-chain",
                    "steps": [
                        {"id": "s_upg", "title": "Upgrade", "mode": "single", "brief": "up"},
                        {"id": "s_ok", "title": "AllowSingle", "mode": "single", "allow_single": True, "brief": "ok"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc_dr, out_dr, err_dr = _run_cli(["chain", "run", str(spec_path), "--dry-run", "--cwd", str(self.workspace)])
        self.assertEqual(rc_dr, 0, msg=err_dr)
        steps_dr = {s["id"]: s for s in json.loads(out_dr)["steps"]}
        self.assertEqual(steps_dr["s_upg"]["mode"], "swarm")
        self.assertEqual(steps_dr["s_upg"]["mode_upgraded_from"], "single")
        self.assertEqual(steps_dr["s_ok"]["mode"], "single")
        self.assertTrue(steps_dr["s_ok"]["allow_single"])
        self.assertIsNone(steps_dr["s_ok"]["mode_upgraded_from"])

        # CLI --allow-single overrides upgrade for s_upg; invalid allow_single type -> exit 2
        rc_as, out_as, err_as = _run_cli(
            ["chain", "run", str(spec_path), "--allow-single", "--dry-run", "--cwd", str(self.workspace)]
        )
        self.assertEqual(rc_as, 0, msg=err_as)
        steps_as = {s["id"]: s for s in json.loads(out_as)["steps"]}
        self.assertEqual(steps_as["s_upg"]["mode"], "single")
        self.assertIsNone(steps_as["s_upg"]["mode_upgraded_from"])

        bad_spec = self.root / "bad_allow_single.json"
        bad_spec.write_text(
            json.dumps({"name": "bad", "steps": [{"id": "s1", "title": "S", "allow_single": "yes", "brief": "x"}]}),
            encoding="utf-8",
        )
        rc_bad, _, err_bad = _run_cli(["chain", "run", str(bad_spec), "--dry-run"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("invalid_allow_single", err_bad)

        # 3. execute_chain_run + step_queued_task forward mode and allow_single cleanly
        spawn_calls: list[dict] = []

        def fake_spawn(**kw):
            spawn_calls.append(dict(kw))
            tid = kw["existing_task_id"]
            self._create_task(tid, f"c-{tid}", mode=kw["mode"], extra_meta={"launched": True, "queued": False})
            return 0

        res, rc_ch = swarmer_chain.execute_chain_run(
            {
                "name": "fwd-chain",
                "steps": [
                    {"id": "first", "title": "First", "mode": "single", "allow_single": True, "brief": "1"},
                    {"id": "second", "title": "Second", "mode": "single", "allow_single": True, "depends_on": ["first"], "brief": "2"},
                ],
            },
            cwd=str(self.workspace),
            project_id="proj-v17",
            start_watcher=False,
            spawn_fn=fake_spawn,
        )
        self.assertEqual(rc_ch, 0)
        self.assertEqual(spawn_calls[0]["mode"], "single")
        self.assertTrue(spawn_calls[0]["allow_single"])
        t1 = res["tasks"]["first"]
        t2 = res["tasks"]["second"]
        swarmer.atomic_write_json(self.state_dir / "tasks" / t1 / "DONE.json", {"status": "ok", "summary": "done"})
        step_res = swarmer_chain.step_queued_task(t2, spawn_fn=fake_spawn)
        self.assertEqual(step_res["state"], "launched")
        self.assertEqual(spawn_calls[1]["mode"], "single")
        self.assertTrue(spawn_calls[1]["allow_single"])

        # 4. Queued spawn --depends-on --mode single emits stderr notice and returns mode/upgrade fields
        self._create_task("t-q-up-v17", "c-q-up-v17", title="Upstream v17")
        rc_q, out_q, err_q = _run_cli(
            [
                "spawn",
                "--title",
                "Queued upgrade",
                "--mode",
                "single",
                "--depends-on",
                "t-q-up-v17",
                "--cwd",
                str(self.workspace),
                "--brief",
                "queued single upgraded",
            ]
        )
        self.assertEqual(rc_q, 0, msg=err_q)
        self.assertIn("auto-upgraded", err_q)
        q_json = json.loads(out_q)
        self.assertEqual(q_json["mode"], "swarm")
        self.assertTrue(q_json["enforce_swarm"])
        self.assertEqual(q_json["mode_upgraded_from"], "single")
        self.assertFalse(q_json["allow_single"])

        # 5. Upgraded chain step through REAL _execute_spawn preserves mode_upgraded_from="single" in brief.md + spawn JSON + remote spec.json
        local_stdout = io.StringIO()
        local_stderr = io.StringIO()

        def _cap_local_spawn(**kw):
            with redirect_stdout(local_stdout), redirect_stderr(local_stderr):
                return swarmer._execute_spawn(**kw)

        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-chain-real-loc"}}
        ):
            res_real_loc, rc_real_loc = swarmer_chain.execute_chain_run(
                {
                    "name": "real-upg-local",
                    "steps": [{"id": "s1", "title": "Upgraded local", "mode": "single", "brief": "go"}],
                },
                cwd=str(self.workspace),
                project_id="proj-v17",
                start_watcher=False,
                spawn_fn=_cap_local_spawn,
            )
        self.assertEqual(rc_real_loc, 0)
        loc_tid = res_real_loc["tasks"]["s1"]
        loc_spawn = json.loads(local_stdout.getvalue())
        self.assertEqual(loc_spawn["mode"], "swarm")
        self.assertEqual(loc_spawn["mode_upgraded_from"], "single")
        self.assertIn("auto-upgraded", local_stderr.getvalue())
        loc_brief = (self.state_dir / "tasks" / loc_tid / "brief.md").read_text(encoding="utf-8")
        self.assertIn("upgraded from `single` by `enforce_swarm`", loc_brief)

        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"targets": {"cloud-ch": {"ssh": "build-host", "remote_cwd": "/srv/proj"}}}),
            encoding="utf-8",
        )
        rem_dispatched: list[dict] = []

        def fake_chain_ssh(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            if "remote_hashes" in script:
                return {
                    "hostname": "build-host",
                    "remote_cwd": "/srv/proj",
                    "cwd_exists": True,
                    "metrics": {
                        "cpu_count": 4,
                        "load_1m": 0.2,
                        "load_5m": 0.2,
                        "load_15m": 0.2,
                        "load_per_cpu": 0.05,
                        "mem_total_gb": 16.0,
                        "mem_avail_gb": 12.0,
                        "disk_total_gb": 100.0,
                        "disk_free_gb": 60.0,
                        "disk_used_pct": 40.0,
                    },
                    "agy_server": {"status": "running", "auth": "ok", "active_turns": 0},
                    "remote_hashes": {},
                }
            rem_dispatched.append(payload)
            return {"pid": 8888, "remote_task_dir": "/srv/swarmer/remote-tasks/t-ch"}

        rem_stdout = io.StringIO()
        rem_stderr = io.StringIO()

        def _cap_rem_spawn(**kw):
            with redirect_stdout(rem_stdout), redirect_stderr(rem_stderr):
                return swarmer._execute_spawn(**kw)

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=fake_chain_ssh):
            res_real_rem, rc_real_rem = swarmer_chain.execute_chain_run(
                {
                    "name": "real-upg-rem",
                    "steps": [
                        {
                            "id": "r1",
                            "title": "Upgraded remote",
                            "mode": "single",
                            "execution_target": "cloud-ch",
                            "brief": "go remote",
                        }
                    ],
                },
                cwd=str(self.workspace),
                project_id="proj-v17",
                start_watcher=False,
                spawn_fn=_cap_rem_spawn,
            )
        self.assertEqual(rc_real_rem, 0)
        rem_tid = res_real_rem["tasks"]["r1"]
        rem_spawn = json.loads(rem_stdout.getvalue())
        self.assertEqual(rem_spawn["mode"], "swarm")
        self.assertEqual(rem_spawn["mode_upgraded_from"], "single")
        self.assertEqual(rem_dispatched[0]["spec"]["mode_upgraded_from"], "single")
        rem_brief = (self.state_dir / "tasks" / rem_tid / "brief.md").read_text(encoding="utf-8")
        self.assertIn("upgraded from `single` by `enforce_swarm`", rem_brief)
        (self.workspace / ".swarmer.json").unlink()

    def test_complete_swarm_requires_workers_and_records_attestation(self) -> None:
        self._create_task("t-sw-0", "c-sw-0", title="No workers swarm", mode="swarm")
        self._create_task("t-sw-1", "c-sw-1", title="One worker swarm", mode="swarm")
        self._create_task("t-sg-0", "c-sg-0", title="Single task", mode="single")

        def rpc_zero_workers(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            return {"conversations": []}

        def rpc_one_worker(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            return {"conversations": [{"id": "w-1", "state": {"runState": "RUN_STATE_IDLE"}}]}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_zero_workers):
            # 1. mode=swarm with 0 workers fails closed (exit 7, swarm_no_workers_observed)
            rc_fail, _, err_fail = _run_cli(
                ["complete", "t-sw-0", "--status", "ok", "--summary", "Skipped swarm"]
            )
            self.assertEqual(rc_fail, 7)
            self.assertIn("swarm_no_workers_observed", err_fail)

            # 2. --allow-no-workers bypasses and records workers_count=0, swarm_workers_verified=False
            rc_byp, out_byp, err_byp = _run_cli(
                ["complete", "t-sw-0", "--status", "ok", "--allow-no-workers", "--summary", "Unavoidable solo"]
            )
            self.assertEqual(rc_byp, 0, msg=err_byp)
            att_byp = json.loads(out_byp)["attestation"]
            self.assertEqual(att_byp["workers_count"], 0)
            self.assertFalse(att_byp["swarm_workers_verified"])
            done_byp = swarmer.read_json(self.state_dir / "tasks" / "t-sw-0" / "DONE.json")
            self.assertEqual(done_byp["attestation"]["workers_count"], 0)
            self.assertFalse(done_byp["attestation"]["swarm_workers_verified"])
            self.assertIn(
                "swarm_workers=BYPASSED (0)",
                (self.state_dir / "tasks" / "t-sw-0" / "report.md").read_text(encoding="utf-8"),
            )

            # 2b. --allow-unverified also bypasses swarm_no_workers_observed
            self._create_task("t-sw-unv", "c-sw-unv", title="Unverified swarm", mode="swarm")
            rc_unv, out_unv, err_unv = _run_cli(
                ["complete", "t-sw-unv", "--status", "ok", "--allow-unverified", "--summary", "Bypassed unverified"]
            )
            self.assertEqual(rc_unv, 0, msg=err_unv)
            att_unv = json.loads(out_unv)["attestation"]
            self.assertEqual(att_unv["workers_count"], 0)
            self.assertFalse(att_unv["swarm_workers_verified"])

            # 3. mode=single with 0 workers passes cleanly
            rc_sg, out_sg, err_sg = _run_cli(
                ["complete", "t-sg-0", "--status", "ok", "--summary", "Single ok"]
            )
            self.assertEqual(rc_sg, 0, msg=err_sg)
            att_sg = json.loads(out_sg)["attestation"]
            self.assertEqual(att_sg["workers_count"], 0)
            self.assertTrue(att_sg["swarm_workers_verified"])

        # 4. mode=swarm with >= 1 worker passes and records workers_count=1, swarm_workers_verified=True
        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_one_worker):
            rc_ok, out_ok, err_ok = _run_cli(
                ["complete", "t-sw-1", "--status", "ok", "--summary", "Swarm ok"]
            )
            self.assertEqual(rc_ok, 0, msg=err_ok)
            att_ok = json.loads(out_ok)["attestation"]
            self.assertEqual(att_ok["workers_count"], 1)
            self.assertTrue(att_ok["swarm_workers_verified"])
            self.assertIn(
                "swarm_workers=PASS (1)",
                (self.state_dir / "tasks" / "t-sw-1" / "report.md").read_text(encoding="utf-8"),
            )

    def test_remote_swarm_prompt_parity_and_single_mode(self) -> None:
        (self.workspace / ".swarmer.json").write_text(
            json.dumps(
                {
                    "targets": {
                        "cloud-1": {
                            "ssh": "build-host",
                            "remote_cwd": "/srv/proj",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        dispatched: list[dict] = []

        def fake_ssh(ssh_host: str, script: str, payload: dict, timeout: int = 15) -> dict:
            if "remote_hashes" in script:
                return {
                    "hostname": "build-host",
                    "remote_cwd": "/srv/proj",
                    "cwd_exists": True,
                    "metrics": {
                        "cpu_count": 4,
                        "load_1m": 0.2,
                        "load_5m": 0.2,
                        "load_15m": 0.2,
                        "load_per_cpu": 0.05,
                        "mem_total_gb": 16.0,
                        "mem_avail_gb": 12.0,
                        "disk_total_gb": 100.0,
                        "disk_free_gb": 60.0,
                        "disk_used_pct": 40.0,
                    },
                    "agy_server": {"status": "running", "auth": "ok", "active_turns": 0},
                    "remote_hashes": {},
                }
            dispatched.append(payload)
            return {"pid": 7777, "remote_task_dir": "/srv/swarmer/remote-tasks/t-rem"}

        with mock.patch.object(swarmer_remote, "_ssh_python", side_effect=fake_ssh):
            # 1. Auto-upgraded single -> swarm on remote target with cross-verify
            rc1, out1, err1 = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Remote swarm job",
                    "--mode",
                    "single",
                    "--target",
                    "cloud-1",
                    "--cross-verify",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Run remotely in swarm",
                ]
            )
            self.assertEqual(rc1, 0, msg=err1)
            info1 = json.loads(out1)
            self.assertEqual(info1["mode"], "swarm")
            self.assertEqual(info1["mode_upgraded_from"], "single")
            self.assertTrue(info1["cross_verify"])
            self.assertEqual(info1["verifier_model"], "gemini-4-neon-xhigh")
            meta1 = swarmer.read_json(self.state_dir / "tasks" / info1["task_id"] / "meta.json")
            self.assertEqual(meta1["mode_upgraded_from"], "single")
            self.assertEqual(meta1["verifier_model"], "gemini-4-neon-xhigh")
            self.assertTrue(meta1["cross_verify"])

            spec1 = dispatched[0]["spec"]
            self.assertEqual(spec1["mode"], "swarm")
            self.assertEqual(spec1["mode_upgraded_from"], "single")
            self.assertEqual(spec1["verifier_model"], "gemini-4-neon-xhigh")
            self.assertTrue(spec1["cross_verify"])
            prompt1 = spec1["prompt"]
            self.assertTrue(prompt1.splitlines()[0].startswith(f"/swarm [SWARMER_TASK_ID={info1['task_id']}]"))
            self.assertIn(f"- Remote Task ID: `{info1['task_id']}`", prompt1)
            self.assertIn("gemini-4-neon-xhigh", prompt1)
            self.assertIn("Cross-model verification is REQUIRED", prompt1)

            # 2. Explicit --allow-single remote job (even with --cross-verify) omits /swarm and forces cross_verify=False
            rc2, out2, err2 = _run_cli(
                [
                    "spawn",
                    "--title",
                    "Remote single job",
                    "--mode",
                    "single",
                    "--allow-single",
                    "--cross-verify",
                    "--target",
                    "cloud-1",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Run remotely single",
                ]
            )
            self.assertEqual(rc2, 0, msg=err2)
            info2 = json.loads(out2)
            self.assertFalse(info2["cross_verify"])
            self.assertIsNone(info2["verifier_model"])
            spec2 = dispatched[1]["spec"]
            self.assertEqual(spec2["mode"], "single")
            self.assertIsNone(spec2["mode_upgraded_from"])
            self.assertFalse(spec2["cross_verify"])
            self.assertEqual(spec2["verifier_model"], "")
            prompt2 = spec2["prompt"]
            self.assertTrue(prompt2.splitlines()[0].startswith(f"[SWARMER_TASK_ID={info2['task_id']}]"))
            self.assertFalse(prompt2.startswith("/swarm "))

            # Direct spawn_remote_task(..., mode="single", cross_verify=True) forces eff_cross_verify=False
            ret_single = swarmer_remote.spawn_remote_task(
                task_id="t-rem-direct-single",
                title="Direct single cv",
                mode="single",
                access="rw",
                model="gemini-helium-xhigh",
                target_name="cloud-1",
                target_cfg={"ssh": "build-host", "remote_cwd": "/srv/proj"},
                brief_doc="check",
                pulse_doc="pulse",
                invariants_doc="",
                memory_doc="",
                cross_verify=True,
                verifier_model="gemini-4-neon-xhigh",
            )
            self.assertFalse(ret_single["cross_verify"])
            self.assertEqual(ret_single["verifier_model"], "")
            self.assertFalse(dispatched[2]["spec"]["cross_verify"])
            self.assertEqual(dispatched[2]["spec"]["verifier_model"], "")

    def test_background_tasks_transcript_wait_stall_and_inspect(self) -> None:
        # 1. File URI with encoded space + non-terminal still-running notice MUST remain active
        log_dir = self.root / "bg logs"
        log_dir.mkdir()
        uri_log = log_dir / "task-101.log"
        uri_log.write_text("compiling...\n", encoding="utf-8")
        now = time.time()
        os.utime(uri_log, (now - 2.0, now - 2.0))
        uri = "file://" + str(uri_log).replace(" ", "%20")

        tr_coord = _write_transcript(
            self.app_data,
            "c-bg-coord",
            [
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": (
                        "Tool is running as a background task with task id: c-bg-coord/task-101\n"
                        f"Task logs are available at: {uri}"
                    ),
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "content": "Background command is still running after 600s: cargo test",
                },
            ],
        )
        old_ts = now - 500.0
        os.utime(tr_coord, (old_ts, old_ts))
        s1 = swarmer_common.summarize_transcript("c-bg-coord")
        self.assertEqual(s1["active_background_tasks"], ["c-bg-coord/task-101"])
        self.assertAlmostEqual(s1["active_background_log_mtime"], uri_log.stat().st_mtime, delta=1.0)

        # 2. Fallback ../tasks/task-<N>.log mtime + nested text + traversal guard
        fb_tasks_dir = self.app_data / "brain" / "c-bg-worker" / ".system_generated" / "tasks"
        fb_tasks_dir.mkdir(parents=True, exist_ok=True)
        fb_log = fb_tasks_dir / "task-202.log"
        fb_log.write_text("linking...\n", encoding="utf-8")
        os.utime(fb_log, (now - 1.0, now - 1.0))
        _write_transcript(
            self.app_data,
            "c-bg-worker",
            [
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "output": {
                        "message": "Tool is running as a background task with task id: c-bg-worker/task-202"
                    },
                },
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "Tool is running as a background task with task id: c-bg-worker/../../etc/passwd",
                },
            ],
        )
        sw = swarmer_common.summarize_transcript("c-bg-worker")
        self.assertIn("c-bg-worker/task-202", sw["active_background_tasks"])
        self.assertAlmostEqual(sw["active_background_log_mtime"], fb_log.stat().st_mtime, delta=1.0)
        for bad_tid in ("cid/../../etc/passwd", "../task-1", "/task-1", "a/b/task-1"):
            self.assertIsNone(swarmer_common._fallback_bg_log_path(tr_coord, bad_tid), msg=bad_tid)

        # 3. _compute_last_activity_ts incorporates background log mtime; wait suppresses false idle_no_report
        tdir = self._create_task("t-bg-wait", "c-bg-coord", title="BG wait", mode="swarm")
        meta = swarmer.read_json(tdir / "meta.json")
        meta["created_ts"] = old_ts
        swarmer.atomic_write_json(tdir / "meta.json", meta)
        snap_idle = {
            "coord_state": "RUN_STATE_IDLE",
            "coord_updated": "",
            "workers": [{"id": "c-bg-worker", "state": {"runState": "RUN_STATE_IDLE"}}],
            "any_running": False,
        }
        last_act, latest_mt = swarmer._compute_last_activity_ts(meta, snap_idle, "c-bg-coord")
        self.assertGreaterEqual(last_act, now - 3.0)
        self.assertGreaterEqual(latest_mt, now - 3.0)

        state = {
            "task_id": "t-bg-wait",
            "cid": "c-bg-coord",
            "meta": meta,
            "tdir": tdir,
            "idle_grace": 0.0,
            "all_idle_since": now - 10.0,
        }
        rc_step, _ = swarmer._check_local_task_step(
            state,
            stall_timeout=600.0,
            no_archive=True,
            archive_wait=0.0,
            pre_snap=snap_idle,
        )
        self.assertIsNone(rc_step)
        self.assertIsNone(state["all_idle_since"])

        # 4. cmd_inspect includes active_background_tasks while active
        def rpc_idle_with_worker(method: str, body: dict) -> dict:
            if method == "GetConversation":
                return {"state": {"runState": "RUN_STATE_IDLE"}}
            return {"conversations": [{"id": "c-bg-worker", "state": {"runState": "RUN_STATE_IDLE"}}]}

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_idle_with_worker):
            rc_in, out_in, err_in = _run_cli(["inspect", "t-bg-wait"])
        self.assertEqual(rc_in, 0, msg=err_in)
        live_in = json.loads(out_in)["live"]
        self.assertIn("c-bg-coord/task-101", live_in["active_background_tasks"])
        self.assertIn("c-bg-worker/task-202", live_in["active_background_tasks"])

        # 5. Terminal completion & cancellation events close tasks and restore normal idle_no_report
        _write_transcript(
            self.app_data,
            "c-bg-coord",
            [
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "Tool is running as a background task with task id: c-bg-coord/task-101",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "content": 'Task id "c-bg-coord/task-101" finished with result: ok',
                },
            ],
        )
        _write_transcript(
            self.app_data,
            "c-bg-worker",
            [
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "Tool is running as a background task with task id: c-bg-worker/task-301",
                },
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "Tool is running as a background task with task id: c-bg-worker/task-302",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "content": 'Task id "c-bg-worker/task-301" was canceled with result: killed',
                },
                {
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": 'Task "c-bg-worker/task-302" cancelled.',
                },
            ],
        )
        self.assertEqual(swarmer_common.summarize_transcript("c-bg-coord")["active_background_tasks"], [])
        self.assertEqual(swarmer_common.summarize_transcript("c-bg-worker")["active_background_tasks"], [])

        with mock.patch.object(swarmer, "conversation_rpc", side_effect=rpc_idle_with_worker):
            rc_in2, out_in2, _ = _run_cli(["inspect", "t-bg-wait"])
        self.assertEqual(rc_in2, 0)
        self.assertNotIn("active_background_tasks", json.loads(out_in2)["live"])

        rc_idle, msg_idle = swarmer._check_local_task_step(
            {
                "task_id": "t-bg-wait",
                "cid": "c-bg-coord",
                "meta": meta,
                "tdir": tdir,
                "idle_grace": 0.0,
                "all_idle_since": now - 5.0,
            },
            stall_timeout=600.0,
            no_archive=True,
            archive_wait=0.0,
            pre_snap=snap_idle,
        )
        self.assertEqual(rc_idle, 4)
        self.assertIn("idle_no_report", msg_idle)

        # 6. Active background task whose log & transcript are both stale still triggers stall watchdog
        stale_tr = _write_transcript(
            self.app_data,
            "c-bg-stale",
            [
                {
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "Tool is running as a background task with task id: c-bg-stale/task-999",
                }
            ],
        )
        os.utime(stale_tr, (now - 120.0, now - 120.0))
        tdir_st = self._create_task(
            "t-bg-stale",
            "c-bg-stale",
            title="Stale bg",
            mode="swarm",
            extra_meta={"created_ts": now - 120.0},
        )
        meta_st = swarmer.read_json(tdir_st / "meta.json")
        snap_st = {"coord_state": "RUN_STATE_IDLE", "coord_updated": "", "workers": [], "any_running": False}
        rc_st, msg_st = swarmer._check_local_task_step(
            {
                "task_id": "t-bg-stale",
                "cid": "c-bg-stale",
                "meta": meta_st,
                "tdir": tdir_st,
                "idle_grace": 0.0,
                "all_idle_since": None,
            },
            stall_timeout=30.0,
            no_archive=True,
            archive_wait=0.0,
            pre_snap=snap_st,
        )
        self.assertEqual(rc_st, 4)
        self.assertIn("stalled_or_permission_wait", msg_st)

    def test_bootstrap_digest_and_mcp_expose_mode_policy_and_v170(self) -> None:
        self.assertEqual(swarmer_mcp.SERVER_VERSION, "1.7.0")
        (self.workspace / ".swarmer.json").write_text(
            json.dumps({"default_mode": "single", "enforce_swarm": False}),
            encoding="utf-8",
        )
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("offline digest must not call subprocess")),
            mock.patch.object(swarmer, "conversation_rpc", side_effect=AssertionError("offline digest must not call RPC")),
        ):
            digest = swarmer_ops.build_bootstrap_digest(
                self.workspace,
                project_id="proj-v17",
                offline=True,
            )
        self.assertEqual(digest["effective_config"]["default_mode"], "single")
        self.assertFalse(digest["effective_config"]["enforce_swarm"])
        self.assertIn("Mode: `single`", digest["markdown"])
        self.assertIn("enforce_swarm=`False`", digest["markdown"])

        mcp_eff = swarmer_mcp._effective_config(self.workspace)
        self.assertEqual(mcp_eff["default_mode"], "single")
        self.assertFalse(mcp_eff["enforce_swarm"])


if __name__ == "__main__":
    unittest.main()
