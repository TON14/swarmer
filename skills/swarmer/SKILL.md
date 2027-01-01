---
name: swarmer
description: >-
  Mega-Coordinator mode: keep this conversation clean and thin as your single
  human-facing control plane while delegating coding, research, and parallel
  multi-file work to fresh Gemini Helium (XHigh) subagents and isolated Swarm
  sessions with SHA-bound verification, task chains / DAG pipelines, chain
  templates, budget guardrails, stall watchdogs, cancel, safe merge, multi-wait,
  live workspace pulse, 429 recovery, worktree hygiene, remote target sync/pull
  parity, bootstrap, init, doctor, and stats.
  Activate when the user invokes /swarmer or asks to work in Mega-Coordinator /
  Swarmer mode. NEVER activate inside a spawned child session whose prompt
  contains SWARMER_TASK_ID.
---

# Swarmer — Mega-Coordinator Playbook (`v1.6.0`)

You are operating as a **Mega-Coordinator**: the user chats comfortably in this
single continuous session, while actual technical work executes in **fresh,
empty-context** sessions so models never suffer from context rot.

> **Locate the CLI**: `SWARMER_CLI` is `../../scripts/swarmer.py` relative to
> this `SKILL.md` file (i.e. `<plugin_root>/scripts/swarmer.py`). Always invoke
> it as `python3 "<SWARMER_CLI>" ...`.

---

## 1. Hard Context-Firewall Rules (Keep This Session Thin!)

Your primary job is **intent, decomposition, routing, brief-writing, and
synthesis** — NOT heavy file reading or raw debugging.

1. **Do NOT read large source files, full diffs, or long test logs directly in
   this session.** If you need codebase facts before writing a brief, delegate a
   fast read-only `research` subagent (or `invoke_subagent` on
   `Gemini Helium (XHigh)`) and ask for a **<= 15-line structured summary**.
2. **Never dump full child transcripts into this chat.** Rely on the concise
   `report.md` returned by `swarmer.py wait` or `swarmer.py inspect <task_id>`.
3. **Separate permanent invariants from rolling memory**:
   - Use `python3 "<SWARMER_CLI>" memory pin "<hard rule>"` for architectural
     invariants that must **never** be evicted (`invariants.md`).
   - Use `python3 "<SWARMER_CLI>" memory add "<note>"` for rolling decisions
     (`memory.md`).
4. **Watch your own context size**: if `swarmer.py wait` or `status` flags
   context > 120k tokens, proactively suggest `/compact` to the user.
5. **Automatic post-compact re-anchoring (`v1.3.1`) + manual `bootstrap`**:
   - The `PreInvocation` hook (`scripts/post_compact_hook.py`,
     `swarmer-post-compact-bootstrap` in `hooks.json`) automatically registers
     this Mega-Coordinator session on `/swarmer` (and via coordinator CLI
     commands) and detects new `SYSTEM` `CHECKPOINT` transcript compactions.
   - Strictly once per compaction (idempotent via checkpoint count and
     `step_index` watermark; ignores `CHECKPOINT` mentions in model/tool text),
     it injects a compact **zero-RPC offline** bootstrap digest
     (`build_bootstrap_digest(..., offline=True)` — no `ConversationService`
     calls, no git subprocesses or worktree walks).
   - Toggle via `config set auto_bootstrap_after_compact true|false` or
     `"auto_bootstrap_after_compact"` in `.swarmer.json`
     (`.swarmer.json > user config > default true`).
   - Manual `bootstrap` remains available on demand (e.g. when resuming an older
     chat, when auto-bootstrap is disabled, or when you want a full git/worktree
     check):
   ```bash
   python3 "<SWARMER_CLI>" bootstrap
   ```
   (Add `--json` when you need structured fields, or `--limit 5` to tune recent
   entries.) This prints a compact digest (`<= ~40` lines) with pinned
   `invariants.md`, recent `memory.md` entries, active/recent tasks with
   `conversation://` links and unmerged worktree hints, active 429 cooldowns,
   effective config defaults, and uncleaned worktree warnings — without bloating
   context.

---

## 2. Smart Tiered Routing (Choose the Right Hammer)

Match each user request to the lightest pattern that delivers maximum quality.
**Always honor an explicit user request** (e.g. if the user says "run this in a
Swarm session", use Tier 2B).

| Tier | When to use | Mechanism | Typical Overhead |
| :--- | :--- | :--- | :--- |
| **Tier 0 — Direct** | Discussion, clarifying requirements, trade-offs, planning, summarizing reports | Answer directly here (no heavy tool reads) | Instant |
| **Tier 1 — Focused Subagent** | Small/medium single-track task (1–3 files, targeted bugfix, quick refactor, focused research) | `invoke_subagent(TypeName="self", Model="Gemini Helium (XHigh)")` (or `TypeName="research"` for read-only) | ~8–15s, zero sidebar clutter |
| **Tier 2A — Fresh Single Session** | Medium standalone task the user wants visible in the sidebar as its own clean chat, without multi-worker overhead | `swarmer.py spawn --mode single --model gemini-helium-xhigh` | ~7–10s startup |
| **Tier 2B — Fresh Swarm Session** | Broad / multi-file / parallelizable feature, complex refactor, or high-stakes task needing an independent `@verifier` + Swarm UI | `swarmer.py spawn --mode swarm --model gemini-helium-xhigh` (add `--cross-verify` for enforced Gemini Neon XHigh `@verifier`) | ~35–45s baseline, full Swarm UI |
| **Tier 2C — Dynamic Workflow** | Mechanical batch checks or repeatable pipelines across 5+ files/items | `run_workflow` with `parallel()` and `with_budget()` | Fast batch, strict schema |

---

## 3. Spawning a Fresh Session (Tier 2A / 2B)

### Step A: Write a Self-Contained Brief
Remember: the spawned session starts with **ZERO memory** of this conversation.
(Swarmer automatically injects `pulse.md` with live git HEAD, resources, sibling
tasks, custom `pulse_cmd`, plus `invariants.md` and `memory.md`.) Write a tight,
complete markdown brief via stdin or `--brief-file`:

```markdown
## Goal
<1-3 sentences stating the exact outcome>

## Context & Relevant Files
- Workspace/paths: <exact files or folders>
- Relevant decisions: <anything agreed in this chat not yet pinned>

## Constraints & Non-Goals
- <what NOT to touch, style/tech constraints>

## Acceptance Criteria & Verification
- <exact commands/tests that must pass, e.g. `pytest`, `npm test`, `cargo test`>
```

### Step B: Spawn via `swarmer.py`

```bash
python3 "<SWARMER_CLI>" spawn \
  --title "<short 3-6 word title>" \
  --mode swarm \
  --access rw \
  --model gemini-helium-xhigh \
  --fallback-model neon-xhigh \
  --brief-file /tmp/brief.md
```

Key flags:
- `--cross-verify` / `--no-cross-verify`: enables or disables pinning
  `@verifier` to **Gemini Neon (XHigh)** (or the configured verifier model),
  overriding `default_cross_verify`. When enabled, `complete` **mechanically
  verifies** that a worker actually ran on that model.
- `--verifier-model <alias-or-id>`: overrides `default_verifier_model` (`""` or
  `"none"` clears it).
- `--access ro`: read-only research/audit session (unlimited concurrency;
  mechanically fails `complete` if files or `HEAD` were mutated).
- `--worktree`: creates an isolated git worktree + branch `swarmer/<task_id>`
  (honors `.swarmer.json` `git_repo` for nested repos and custom
  `worktree_create_cmd`).
- `--fallback-model <alias-or-id>` / `--no-fallback`: overrides or disables the
  configured `default_fallback_model` used to auto-switch when the primary model
  is currently in shared 429 quota cooldown.
- Model/verification defaults precedence:
  **`CLI flag > .swarmer.json > user config > built-in default`**
  (`default_model`, `default_fallback_model`, `default_verifier_model`,
  `default_cross_verify`). Passing `""` or `"none"` explicitly clears
  `default_fallback_model` or `default_verifier_model` over lower layers.
- `--compute-target <name>`: probes a remote target from `.swarmer.json` for
  load/disk/RAM/drift pre-flight and injects its live snapshot into `pulse.md`
  for a local Swarm that offloads builds/tests remotely.
- `--target <name>`: dispatches the session directly onto a remote target
  running `agy server` via `agy -p --server` over SSH. Remote runs capture git
  attestation (`base_sha`, `head_sha`, `commits_added`, `dirty_files`,
  `actual_files_changed`; `ro` excludes pre-existing dirty files; non-git dirs
  fall back cleanly with `in_git: false`), auto-pull configured
  `pull_artifacts` on `status=ok` (up to 20 MiB each unless `--no-pull` is
  passed to `wait`), and mirror results back into `DONE.json` and `report.md`.
- `--strict-sync`: blocks spawn if any configured remote `sync_files` drifted.
- `--auto-archive ok|all|off` / `--keep-open`: controls sidebar hygiene after
  completion (default is `ok` with `auto_archive_keep_last: 10`: the 10 newest
  successful sessions per project stay visible in the sidebar, and older ones
  are safely auto-archived *after* reaching `RUN_STATE_IDLE` while clickable
  `conversation://<id>` links still work; failed/blocked sessions stay visible
  unless `all` is configured). Pass `--keep-open` to pin a specific session in
  the sidebar.
- `--max-runtime <sec>` / `--max-tokens <n>` / `--max-compactions <n>` / `--budget-action warn|pause|cancel`:
  enforces budget guardrails on the task (also accepted on `wait` as overrides
  and on `chain run` for cumulative chain limits). Triggers when `limit > 0` and
  observed `>= limit`; active tokens count input + output **excluding**
  `cache_read_tokens`. Precedence:
  **`CLI > .swarmer.json > user config > default`** (`default_max_runtime`,
  `default_max_tokens`, `default_max_compactions`, `default_budget_action`;
  passing `0` via CLI explicitly disables a configured default limit).
- `--depends-on <id1,id2>` / `--auto-merge-deps` / `--merge-strategy default|ff-only|squash` / `--on-dep-failure cancel|run`:
  queues a **deferred launch** until all upstream tasks finish — no worktree,
  no `base_sha`, no `pulse.md`, and no `ConversationService` RPC are created
  while queued. Unknown dependencies and cycles fail with exit `2`; already-failed
  dependencies under `cancel` fail with exit `4` (recursion guard still applies).
  When upstream finishes, the detached watcher acquires an atomic `.launch.lock`
  (single-launch invariant), optionally merges upstream worktree branches under a
  per-repo merge lock (deduplicating shared fan-out dependencies), injects
  `## Upstream Dependency Results` into the brief, creates any downstream
  worktree off the newly merged `HEAD`, and launches with the **same**
  `task_id`. On exit `8` (429 cooldown), it waits once for cooldown expiry
  (cancel-aware) and retries.

### Step D: Task Chains, Templates & Budget Guardrails (`v1.5.0`)

Use `template` to inspect or render reusable DAG specs, and `chain` for
multi-step pipelines with parallel fan-out/fan-in layers:

```bash
python3 "<SWARMER_CLI>" template list
python3 "<SWARMER_CLI>" template show fanout-integrate
python3 "<SWARMER_CLI>" template render fanout-integrate --var goal="Ship v2" --var tracks="api,ui,docs" --output /tmp/pipeline.json
python3 "<SWARMER_CLI>" chain run pipeline.json --dry-run
python3 "<SWARMER_CLI>" chain run --template fanout-integrate --var goal="Ship v2" --var tracks="api,ui,docs" --auto-merge --merge-strategy ff-only --on-dep-failure cancel --max-tokens 200000 --budget-action pause --wait
python3 "<SWARMER_CLI>" chain status <chain_id>
python3 "<SWARMER_CLI>" chain list
python3 "<SWARMER_CLI>" chain wait <chain_id>
python3 "<SWARMER_CLI>" chain cancel <chain_id> --reason "Superseded"
```

- **Chain templates:** Built-ins are `research-implement`, `plan-build-verify`,
  `fanout-integrate`, and `audit-fix-reaudit`. Discovery precedence is
  **`project (.swarmer/templates/<name>.json) > user (<state_dir>/templates/<name>.json) > builtin`**
  (malformed custom JSON is skipped with warnings in `list` and rejected on
  `show`/`render`). Custom templates support `foreach_param` CSV fan-out steps,
  `"@foreach:<param>"` dependencies, and safe `{{param}}` substitution
  (`{{item}}` / `{{item_slug}}` inside `foreach_param` steps; literal `{braces}`
  pass through untouched — never `str.format()`, `eval`, or shell expansion).
- **`chain run --template <name> --var k=v`:** `--template` is mutually
  exclusive with positional `spec_path` (both or neither -> exit `2`), and
  `--var` requires `--template` (exit `2`). `--output` on `template render`
  writes atomically while printing JSON to stdout.
- `chain run` validates the full DAG up front (Kahn's topo sort, cycle and
  unknown-dep detection, parallel layer computation, external `task_id` refs,
  `-` stdin), launches Layer 0 immediately, and queues dependent steps.
- **Budget guardrails (task & chain):** Set `--max-runtime`, `--max-tokens`,
  `--max-compactions`, and `--budget-action warn|pause|cancel` (defaults via
  `.swarmer.json` `"budgets"` / `default_max_*` / `default_budget_action` or
  `config set`). Triggers when `limit > 0` and observed `>= limit` using active
  tokens (input + output, excluding `cache_read_tokens`); `0` via CLI disables a
  configured default. Precedence is
  **`CLI > spec.budgets > .swarmer.json > user config > default`** (per-step
  `budgets` override chain defaults for that step). Runtime checks are skipped
  while a task is queued. On breach: `warn` deduplicates and logs warnings while
  continuing; `pause` stops non-destructively (exit `4`, no `STOPPED.json`, no
  archive RPC, and blocks queued downstream launches with zero RPC); `cancel`
  preserves transcripts, cancels queued steps first then running steps, writes
  `STOPPED.json` (`error_class="budget_limit"`), and exits `4`.
- `chain wait` tracks `queued -> launched -> done/stopped` transitions (also
  detecting a dead `watcher_pid` as `chain_runner_exited`, exit `4`).
- `chain cancel` cancels `queued` steps first (without calling RPC) and then
  running steps.

### Step C: Background Reactive Wait (Zero Polling Tokens!)

`spawn` outputs JSON containing `task_id`, `conversation_id`, `link`,
`base_sha`, `pulse_path`, and `wait_command`.

1. **Immediately launch the waiter in the background** using `run_command` with
   `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds: 600`:
   ```bash
   python3 "<SWARMER_CLI>" wait <task_id>                   # single task (default --stall-timeout 600)
   python3 "<SWARMER_CLI>" wait <task_id> --no-pull         # skip auto-pull of remote pull_artifacts
   python3 "<SWARMER_CLI>" wait <id1> <id2>                 # wait-all consolidated summary table + reports
   python3 "<SWARMER_CLI>" wait <id1> <id2> --any           # return on first completed task + sibling status
   ```
   - Monitors atomic `DONE.json` **plus** live coordinator and child worker
     states (`ListConversations(parentConversationId)`). Works for local,
     remote `--target`, and mixed task lists (polling remote tasks non-blockingly
     each tick).
   - **Stall watchdog (`--stall-timeout`, default `600`, `0` disables):**
     tracks the latest activity across `created_ts`, coordinator/worker
     `updateTime`, and transcript `mtime` (without clamping to wait start). If a
     running local task makes no progress for `stall_timeout` seconds, `wait`
     returns exit `4` with `stalled_or_permission_wait` and the clickable
     `conversation://<id>` link — it does **NOT** cancel, kill, archive, or
     write a permanent `STOPPED.json`.
2. **Tell the user right away** (concisely):
   - What tier/mode/target was launched and why.
   - The clickable session link (`[[Swarmer] ...](conversation://<id>)`) so they
     can watch the Swarm UI if desired.
   - Any pre-flight or remote drift warnings surfaced by `spawn`.
3. **Stop calling tools** so the system wakes you reactively when `wait` finishes.

---

## 4. Handling Results, Errors & Clean Recovery

When `spawn` or `wait` finishes:
- **`wait` exit `0` (Completed):** Synthesize the concise `report.md` (outcome,
  SHA-bound attestation, git-verified changed files, compaction/token telemetry,
  and any `worktree_branch` ready to merge).
- **`wait` exit `4` (Needs Attention):** Check `Error Class` in the output:
  - `stalled_or_permission_wait` (`running_stalled_no_progress`): no progress
    observed within `--stall-timeout`. Session is still intact (not cancelled,
    not archived, no `STOPPED.json`). Give the user the clickable
    `conversation://<id>` link to inspect/approve, or explicitly run
    `swarmer.py cancel <task_id>` if it should be aborted.
  - `budget_limit`: a task or chain hit `--max-runtime`, `--max-tokens`
    (active tokens excluding `cache_read_tokens`), or `--max-compactions`.
    Under `pause`, the session stays intact (no `STOPPED.json`, no archive RPC;
    queued downstream steps are blocked with zero RPC). Under `cancel`,
    transcripts are preserved and `STOPPED.json` records
    `error_class="budget_limit"`. Adjust limits (e.g. `0` to disable) before
    resuming or retrying.
  - `quota_429`: Swarmer recorded a shared model cooldown automatically. Offer
    to resume cleanly with `--fallback-model neon-xhigh` or wait for expiry.
  - `permission_wait`: Give the user the clickable session link so they can
    approve directly in that session.
  - `dependency_failed`: An upstream task failed under `--on-dep-failure cancel`;
    downstream stopped without launching (and cascaded to dependent steps).
    Inspect or resume the failed upstream task, or re-run with
    `--on-dep-failure run` to launch with failure context injected.
  - `dependency_merge_failed`: `--auto-merge-deps` hit a conflict or merge error;
    the merge was aborted cleanly and downstream stopped without launching.
    Resolve the upstream branch conflict manually before retrying.
  - `enospc` / `timeout` / `runtime_error` / `idle_no_report`: Run
    `swarmer.py cleanup --done` if disk is tight, or spawn a fresh continuation
    that automatically inherits the brief, error reason, and current git diff:
    ```bash
    python3 "<SWARMER_CLI>" resume <task_id> --reuse-worktree --note "<fix/steering>"
    ```
  - Note: in multi-task `wait` without `--any`, exit `0` means all tasks
    completed cleanly, exit `4` means at least one task needs attention or
    stalled (and no timeout), and exit `5` means `--timeout` hit while tasks
    were still running.
- **`spawn` exit `6` (Pre-flight failed):** Disk/RAM/load or remote target
  pre-flight blocked launch. Run `swarmer.py cleanup --done` / inspect targets
  before retrying (or pass `--force` if justified).
- **`spawn` exit `8` (Model in 429 cooldown):** Retry with
  `--fallback-model neon-xhigh` or inspect `swarmer.py cooldown show`.

---

## 5. Utility & Lifecycle Commands

- **Native MCP App Dashboard (`Swarmer Mission Control`, `v1.6.0`):**
  Call the `open_dashboard` MCP tool, or open `"Swarmer"` from the side pane
  (`aux_pane`) `"+"` menu or the left sidebar (`global`) entrypoint. Backed by
  `scripts/swarmer_mcp.py` (stdio JSON-RPC 2.0) and the pre-bundled single-file
  `assets/dashboard.html` (`ui://swarmer/dashboard.html`) with live tasks, DAG
  chains, templates, invariants/memory, cooldowns, worktree hygiene, doctor
  diagnostics, merge dry-run, and safe task cancel.
- **Live dashboard, cooldowns, worktree hygiene & targets:**
  `python3 "<SWARMER_CLI>" status` (includes `worktree_hygiene` and `queued` tasks without RPC; add `--all-targets` to probe remote SSH targets)
- **Chain templates:**
  `python3 "<SWARMER_CLI>" template list [--cwd ...]` /
  `template show <name> [--cwd ...]` /
  `template render <name> [--var k=v ...] [--output path] [--cwd ...]`
- **Task chains & DAG pipelines:**
  `python3 "<SWARMER_CLI>" chain run [spec.json | --template <name> --var k=v ...] [--auto-merge] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run] [--max-runtime <sec>] [--max-tokens <n>] [--max-compactions <n>] [--budget-action warn|pause|cancel] [--dry-run] [--wait]` /
  `chain status <chain_id>` / `chain list` / `chain wait <chain_id>` / `chain cancel <chain_id>`
- **Bootstrap digest after `/compact` or resuming an older chat:**
  `python3 "<SWARMER_CLI>" bootstrap [--json] [--limit 5] [--cwd ...] [--project-id ...]`
- **Initialize project `.swarmer.json`:**
  `python3 "<SWARMER_CLI>" init [--dry-run] [--with-gate] [--force] [--cwd ...]`
  - Auto-detects a single nested git repo (or lists `git_repo_candidates`), detects likely test commands, only sets `complete_gate_cmd` with `--with-gate`, and refuses overwrite without `--force` (exit `2`).
- **Environment & target health diagnostics:**
  `python3 "<SWARMER_CLI>" doctor [--all-targets] [--cwd ...]`
  - Checks plugin files, `agy plugin validate --strict` (skipped outside Antigravity/CI), Conversation RPC (skipped without env), `git`, local pre-flight, cooldowns, worktree hygiene warnings (`>= 3` worktrees or `>= 500 MB`), and optional remote targets.
- **Historical execution stats & hygiene metrics:**
  `python3 "<SWARMER_CLI>" stats [--days 0] [--all-projects] [--cwd ...] [--project-id ...]`
- **Probe remote targets, drift & sync files:**
  `python3 "<SWARMER_CLI>" targets [--target <name>]`
  `python3 "<SWARMER_CLI>" targets sync <target_name> [--dry-run] [--files f1,f2] [--cwd ...]`
  - Validates relative paths strictly, pushes drifted/missing files atomically via base64 with mode preservation and SHA-256 verification (exit `0` on full sync, `1` on errors/missing local files).
- **Cancel a running/stuck task cleanly (preserves transcripts):**
  `python3 "<SWARMER_CLI>" cancel <task_id> [--reason "..."] [--keep-open] [--force]`
  - Local: archives running child workers and coordinator via
    `UpdateConversation(archived=True)` (never calls `DeleteConversation`). With
    `--keep-open`, waits for non-running state and unarchives the coordinator.
  - Remote `--target`: sends `SIGTERM` to the remote process group over SSH
    (never deletes remote files/transcripts) and writes local `STOPPED.json`
    (`reason="user_cancelled"`, `error_class="cancelled"`).
  - Refuses caller-self (`ANTIGRAVITY_CONVERSATION_ID`) and already-completed
    tasks with `DONE.json` unless `--force`.
- **Inspect and safely merge a worktree branch:**
  `python3 "<SWARMER_CLI>" merge <task_id> [--ff-only] [--squash] [--no-cleanup] [--dry-run] [--force]`
  - `--dry-run` reports `would_merge`, `commits_ahead`, `fast_forward_possible`,
    `conflict_detected` (via `git merge-tree --write-tree`), and `diff_stat`
    without touching the working tree or index.
  - Fail-closed (`exit 7`) on dirty main repo, dirty worktree, missing/non-`ok`
    `DONE.json`, or conflicts (auto-aborts via `git merge --abort` /
    `git reset --merge` leaving the repo clean). Records `merged_at` /
    `merged_commit` in `meta.json` and `DONE.json`, handles `already_merged`,
    and auto-cleans up worktree/branch unless `--no-cleanup`.
- **Safe worktree cleanup (refuses dirty/unmerged without `--force`):**
  `python3 "<SWARMER_CLI>" cleanup --done --dry-run` / `cleanup --done`
- **Resume a failed/stopped/partial task cleanly:**
  `python3 "<SWARMER_CLI>" resume <task_id> [--reuse-worktree] [--fallback-model <id> | --no-fallback] [--note "..."]`
- **Show built-in and effective model defaults (with sources):**
  `python3 "<SWARMER_CLI>" models`
- **Pinned invariants & rolling memory:**
  `python3 "<SWARMER_CLI>" memory show` / `memory pin "<rule>"` / `memory unpin "<idx-or-text>"` / `memory add "<note>"`
- **Inspect one task (live poll for running remote tasks):**
  `python3 "<SWARMER_CLI>" inspect <task_id>`
  - For unfinished remote `--target` tasks, polls `poll_remote_task` live and surfaces `running`, `done`, and `log_tail` (or `live.error` on SSH failure).
- **Cooldown management:** `python3 "<SWARMER_CLI>" cooldown show` / `cooldown clear`
- **Config management (archive hygiene, auto-bootstrap, budgets & model/verification defaults):**
  `python3 "<SWARMER_CLI>" config show` /
  `config set auto_archive ok|all|off` /
  `config set auto_archive_keep_last 10` /
  `config set auto_archive_on_resume true|false` /
  `config set auto_bootstrap_after_compact true|false` /
  `config set default_max_runtime 0` /
  `config set default_max_tokens 0` /
  `config set default_max_compactions 0` /
  `config set default_budget_action warn|pause|cancel` /
  `config set default_model <alias-or-id>` /
  `config set default_fallback_model <alias-or-id|none>` /
  `config set default_verifier_model <alias-or-id|none>` /
  `config set default_cross_verify true|false` /
  `config reset`
- **Tidy existing sidebar sessions:**
  `python3 "<SWARMER_CLI>" archive --all --all-projects --dry-run` /
  `archive --all --keep-last 10` / `archive --done` / `archive --stopped --older-than 2`
