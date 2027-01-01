#!/usr/bin/env python3
"""Comprehensive unit tests for Swarmer v1.1 (CLI, hooks, git lifecycle,
attestation, 429 cooldowns, resume, invariants/pulse, and remote targets)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import stop_guard  # noqa: E402
import swarmer  # noqa: E402
import swarmer_common  # noqa: E402
import swarmer_git  # noqa: E402
import swarmer_remote  # noqa: E402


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
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.app_data = self.root / "appdata"
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "SWARMER_STATE_DIR": str(self.state_dir),
                "SWARMER_NO_DETACH": "1",
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
                "ANTIGRAVITY_PROJECT_ID": "proj-test-1",
                "ANTIGRAVITY_CONVERSATION_ID": "coord-main-1",
                "ANTIGRAVITY_LS_ADDRESS": "localhost:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "test-token",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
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
            self.assertTrue(info["worktree_path"].startswith(str(custom_wt_base)))

        # Mark done and invoke custom cleanup hook
        swarmer.atomic_write_json(self.state_dir / "tasks" / tid / "DONE.json", {"status": "ok"})
        rc_cl, out_cl, _ = _run_cli(["cleanup", tid, "--cwd", str(self.workspace)])
        self.assertEqual(rc_cl, 0)
        self.assertEqual(json.loads(out_cl)["removed_count"], 1)
        self.assertTrue(cleanup_marker.exists())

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

        # Normal spawn on gemini-helium-xhigh is now blocked with exit code 8!
        with mock.patch.object(
            swarmer, "conversation_rpc", return_value={"conversation": {"id": "c-429-2"}}
        ):
            rc_cd, _, err_cd = _run_cli(
                ["spawn", "--title", "Blocked by 429", "--cwd", str(self.workspace), "--brief", "hi"]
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
                ["spawn", "--title", "Pulse check", "--mode", "single", "--cwd", str(self.workspace), "--brief", "Check"]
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
            "remote_cwd": "/home/u/proj",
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
                return {"pid": 4242, "remote_task_dir": "/home/u/.local/state/swarmer/remote-tasks/t1"}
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
                "created_ts": 1000.0,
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
                ["spawn", "--title", "Auto archive me", "--mode", "single", "--cwd", str(self.workspace), "--brief", "do x"]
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
                ["spawn", "--title", "Keep open", "--mode", "single", "--keep-open", "--cwd", str(self.workspace), "--brief", "x"]
            )
            t_keep = json.loads(o_keep)["task_id"]
            _run_cli(["complete", t_keep, "--status", "ok", "--summary", "ok"])
            _run_cli(["wait", t_keep, "--poll", "1"])
            self.assertEqual(archived_calls, [])

            _, o_noar, _ = _run_cli(
                ["spawn", "--title", "No archive on complete", "--mode", "single", "--cwd", str(self.workspace), "--brief", "x"]
            )
            t_noar = json.loads(o_noar)["task_id"]
            _run_cli(["complete", t_noar, "--status", "ok", "--no-archive", "--summary", "ok"])
            _run_cli(["wait", t_noar, "--poll", "1"])
            self.assertEqual(archived_calls, [])

            _, o_blk, _ = _run_cli(
                ["spawn", "--title", "Blocked task", "--mode", "single", "--cwd", str(self.workspace), "--brief", "x"]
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
                    ["spawn", "--title", f"KeepLast {i}", "--mode", "single", "--cwd", str(self.workspace), "--brief", "x"]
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


if __name__ == "__main__":
    unittest.main()
