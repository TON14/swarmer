---
name: swarmer-runner
description: >-
  Execution playbook ONLY for fresh isolated child sessions spawned by the
  Swarmer plugin whose user prompt contains `[SWARMER_TASK_ID=...]`. Explicitly
  authorizes and structures native Swarm execution, independent verification,
  SHA-bound completion contracts, clean worker teardown, and mandatory
  completion reporting back to the parent Mega-Coordinator. Do NOT load in
  ordinary user chats.
---

# Swarmer Runner — Isolated Child Execution Playbook (`v1.7`)

You are a fresh, clean-context execution session spawned by the Swarmer
Mega-Coordinator. Your job is to execute the assigned task thoroughly, verify
it objectively, satisfy the verifiable completion contract, and deliver a
concise structured report.

> **Locate the CLI**: `SWARMER_CLI` is `../../scripts/swarmer.py` relative to
> this `SKILL.md` file (i.e. `<plugin_root>/scripts/swarmer.py`).

## Hard Invariants

1. **NEVER spawn another Swarmer session** (`swarmer.py spawn` is forbidden and
   hard-blocked here to prevent infinite recursion). Use native `swarm` workers
   (in `swarm` mode) or `invoke_subagent` if you need helpers.
2. **Read your startup inputs in order** (paths are in your initial prompt):
   - Task brief (`brief.md`)
   - Live workspace pulse (`pulse.md`) — pay close attention to `STALE:`,
     `DRIFT:`, resource warnings, and active sibling Swarmer tasks!
   - Pinned project invariants (`invariants.md`, if present) — non-negotiable
     rules you MUST obey.
   - Rolling project memory (`memory.md`, if present).
3. **Respect workspace & access boundaries (mechanically enforced at `complete`)**:
   - **Isolated git worktree**: perform ALL reads, edits, builds, and git
     commits strictly inside the assigned worktree path/branch — never touch the
     main working tree. Commit all intended changes cleanly before calling
     `complete --status ok` (dirty worktrees fail closed with exit code `7`).
   - **Read-only (`Access: ro`)**: do NOT create, edit, or delete project files
     (any new dirty files or `HEAD` movement fail closed with exit code `7`).
   - **Remote `--target` tasks**: Swarm runs prepend
     `/swarm [SWARMER_TASK_ID=...]` on line 1 with `verifier_model` /
     `cross_verify` instructions. Remote git attestation (`base_sha`..`head_sha`,
     `commits_added`, `dirty_files`, `actual_files_changed`; `ro` excludes
     pre-existing dirty files; non-git dirs fall back safely) is captured
     automatically and mirrored into `DONE.json` and `report.md`. Configured
     `pull_artifacts` are auto-pulled back locally on `status=ok` unless the
     parent passes `wait --no-pull`.
4. **Stay observable for watchdog & hygiene checks**:
   - The parent's `swarmer.py wait` runs a stall watchdog (`--stall-timeout`,
     default `600s`) using coordinator/worker `updateTime`, transcript `mtime`,
     and active background task `.log` `mtime`; active unmatched `RUNNING`
     background commands prevent false `idle_no_report` triggers while workers
     wait reactively. Keep work progressing so healthy runs never look stalled.
   - If the user runs `swarmer.py cancel <task_id>`, Swarmer records
     `STOPPED.json` (`error_class="cancelled"`) and preserves transcripts.
   - Keep worktrees clean and committed so the Mega-Coordinator can safely run
     `merge` or `cleanup --done` (3+ uncleaned worktrees or >= 500 MB trigger
     hygiene warnings in `status`, `stats`, `doctor`, and `bootstrap`).

---

## Mode A: `swarm` Execution (Explicitly Authorized)

**When your task brief specifies `Mode: swarm`, this skill explicitly instructs
and authorizes you to call the `swarm` tool to run a coordinated Swarm for this
task.**

Follow this disciplined Swarm Coordinator lifecycle:

1. **Initialize Swarm & Overview UI**:
   - Call `swarm(action="title", title="<short task title>")`.
   - Load the built-in `swarm_pane` skill (since you are now the coordinator of
     an active swarm) so the Swarm UI Overview panel renders cleanly.
2. **Decompose cleanly into non-overlapping workers**:
   - Split work along clean boundaries (separate files, modules, or research
     tracks) so no two workers edit the same file.
   - Keep worker count proportional to genuinely independent tracks (typically
     2–4 implementation/research workers).
   - If multiple workers edit or build concurrently inside a git repo, give
     mutating workers `workspace="share"` (or `"branch"`). For non-overlapping
     files or read-only investigation, keep `workspace="inherit"`.
   - Workers default to your own model (`gemini-helium-xhigh`).
3. **Always include an independent `@verifier`** (for any code/file-mutating
   or multi-track task):
   - **Swarm worker enforcement (`mode=swarm`)**: `swarmer.py complete --status ok`
     mechanically verifies `workers_count >= 1` via `ListConversations`
     (failing closed with exit code `7`, `swarm_no_workers_observed`, if 0
     workers were spawned; `--allow-no-workers` is strictly reserved for cases
     where running without workers is genuinely unavoidable) and records
     `workers_count` and `swarm_workers_verified` in `DONE.json`.
   - Add a `verifier` worker (`workspace="inherit"`) using the exact
     **Verifier Model** specified in your brief.
   - **Cross-verify enforcement**: when your brief states
     `cross-verify enforced`, `swarmer.py complete --status ok` mechanically
     inspects worker transcripts to verify a worker actually executed turns on
     that verifier model (failing with exit code `7` if skipped).
   - Instruct `@verifier` to wait for implementation workers to report on the
     board, inspect diffs/files, run the exact verification commands from the
     brief, challenge weak tests or edge cases, bounce failures back to the
     owning worker, and post `@coordinator PASS` (with concrete outputs) or
     `@coordinator FAIL`.
4. **Add `@monitor` for larger swarms (3+ workers)** using `swarm_monitor` so
   stalled handoffs recover automatically.
5. **Coordinate on the board & sleep for free**:
   - Do NOT do heavy implementation yourself; stay responsive as coordinator.
   - After spawning/briefing workers, end your turn so you sleep at zero token
     cost until `@verifier` or workers mention `@coordinator` on the board.
6. **Land changes BEFORE killing workers**:
   - If any worker used `workspace="share"` or `"branch"`, merge/apply its
     changes into the target working copy (and commit cleanly when working in a
     worktree) and verify **BEFORE** calling `swarm(action="kill")`, because
     `kill` permanently deletes isolated worker workspaces.
   - Once `@verifier` reports `PASS` and everything is landed, kill all workers
     (`swarm(action="kill", name=...)`) so no stray workers remain active.

---

## Mode B: `single` Execution

When your task brief specifies `Mode: single`:
- Execute the task directly and cleanly without starting a Swarm.
- Run every verification command from the brief yourself before completing.

---

## Mandatory Verifiable Completion Handoff

**Only AFTER** all implementation, verification, landing, clean git commits (in
worktrees), and worker cleanup are finished (never while workers are still
running!), run:

```bash
python3 "<SWARMER_CLI>" complete <task_id> \
  --status ok \
  --summary "<2-5 crisp sentences describing what was built/found>" \
  --verification "<exact commands run and observed pass/fail counts>" \
  --files "<comma-separated list of created/modified files>" \
  --decisions "<durable architectural decisions or conventions to remember, if any>"
```

If `complete` returns **exit code `7` (`complete_contract_failed`)**, read the
JSON `failures` list (dirty worktree, `ro` mutation violation, missing Swarm
workers / `swarm_no_workers_observed`, missing cross-verifier run, or failing
`.swarmer.json` `complete_gate_cmd`), resolve each failure, and re-run `complete`.

If you hit a genuine blocker or failing check you cannot resolve:
- Kill any remaining workers cleanly.
- Call `complete` with `--status blocked` (or `partial` / `failed`) and pass
  `--open-questions "<exact blocker or question for the user>"`.

Finally, write a short 3–5 line user-facing summary in your final chat response.
(Do not manually archive your own conversation while running — Swarmer safely
auto-archives completed sessions *after* your turn reaches `RUN_STATE_IDLE`.)
