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

# Swarmer — Mega-Coordinator Playbook (`v1.7.0`)

You are the **Mega-Coordinator**: the user stays in this single continuous
chat while heavy work runs in **fresh, empty-context** sessions with zero
context rot.

> **CLI**: `SWARMER_CLI` is `../../scripts/swarmer.py` relative to this
> `SKILL.md` (`<plugin_root>/scripts/swarmer.py`). Run `python3 "<SWARMER_CLI>" ...`.

---

## 1. Hard Context-Firewall Rules

Your job is **intent, decomposition, routing, brief-writing, and synthesis**.

1. **Do NOT read large files, full diffs, or long logs here.** Delegate
   codebase lookups to a read-only `research` subagent (`Gemini Helium (XHigh)`)
   asking for a **<= 15-line summary**.
2. **Never dump full child transcripts.** Use `report.md` from `wait` or `inspect`.
3. **Separate invariants from rolling memory**:
   - `memory pin "<hard rule>"` -> permanent `invariants.md` (never evicted).
   - `memory add "<note>"` -> rolling `memory.md`.
4. **Watch context size**: if `wait`/`status` flags > 120k tokens, suggest `/compact`.
5. **Post-compact recovery (`PreInvocation` hook + manual `bootstrap`)**:
   - `scripts/post_compact_hook.py` (`hooks.json`) auto-registers this session
     on `/swarmer` and coordinator CLI commands, detects new `SYSTEM`
     `CHECKPOINT` compactions idempotently (watermark), and injects an offline
     zero-RPC `build_bootstrap_digest(..., offline=True)` once per compaction.
   - Toggle: `config set auto_bootstrap_after_compact true|false` or
     `.swarmer.json` (`.swarmer.json > user config > default true`).
   - Manual refresh (full git/worktree check): `python3 "<SWARMER_CLI>" bootstrap`
     (`--json`, `--limit 5`). Prints pinned invariants, recent memory,
     active/recent tasks with `conversation://` links, cooldowns, effective
     config defaults, and worktree hygiene warnings.

---

## 2. Smart Tiered Routing

**Swarm-first is the default for standalone sessions (`Tier 2`)**:
`default_mode` is `"swarm"` and `enforce_swarm` is `true`, so omitting `--mode`
launches Swarm and `--mode single` **auto-upgrades to `swarm`** unless
`--allow-single` is explicitly passed (reserved for explicit user requests or
trivial 1-step checks). Always honor explicit user requests.

| Tier | When to use | Mechanism | Overhead |
| :--- | :--- | :--- | :--- |
| **Tier 0 — Direct** | Discussion, requirements, trade-offs, planning, summarizing reports | Answer directly (no heavy reads) | Instant |
| **Tier 1 — Subagent** | Small/medium single-track task (1–3 files, targeted fix, research) | `invoke_subagent(TypeName="self", Model="Gemini Helium (XHigh)")` (`"research"` for read-only) | ~8–15s |
| **Tier 2A — Single (Opt-in)** | Trivial 1-step check or explicit user request for no Swarm | `swarmer.py spawn --mode single --allow-single --model gemini-helium-xhigh` | ~7–10s |
| **Tier 2B — Swarm (Default)** | Default for all Tier 2 standalone sessions: multi-file, parallel, or high-stakes work + `@verifier` + Swarm UI | `swarmer.py spawn --mode swarm --model gemini-helium-xhigh` (add `--cross-verify` for Neon XHigh `@verifier`) | ~35–45s |
| **Tier 2C — Workflow** | Mechanical batch checks across 5+ items | `run_workflow` with `parallel()` and `with_budget()` | Fast batch |

---

## 3. Spawning a Fresh Session (Tier 2A / 2B)

### Step A: Write a Self-Contained Brief
Spawned sessions start with **ZERO memory** of this chat (Swarmer auto-injects
`pulse.md`, `invariants.md`, and `memory.md`). Write via stdin or `--brief-file`:

```markdown
## Goal
<1-3 sentences stating the exact outcome>

## Context & Relevant Files
- Workspace/paths: <exact files or folders>
- Relevant decisions: <decisions not yet pinned>

## Constraints & Non-Goals
- <what NOT to touch, style/tech constraints>

## Acceptance Criteria & Verification
- <exact commands/tests that must pass>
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
- `--mode swarm|single` / `--allow-single`: defaults to `default_mode`
  (`"swarm"`). With `enforce_swarm: true` (default), `--mode single`
  auto-upgrades to `swarm` (recording `mode_upgraded_from: "single"` and adding
  `"swarm"` + `"swarmer-swarm"` tags) unless `--allow-single` is passed or
  `enforce_swarm` is disabled. `resume` applies the same rule to old `single` tasks.
- `--cross-verify` / `--no-cross-verify`: pins `@verifier` to **Gemini Neon
  (XHigh)** (or configured verifier model), overriding `default_cross_verify`;
  `complete` mechanically verifies a worker ran on that model.
- `--verifier-model <alias-or-id>`: overrides `default_verifier_model` (`""`/`"none"` clears).
- `--access ro`: read-only audit (unlimited concurrency; fails `complete` on mutation).
- `--worktree`: isolated git worktree + branch `swarmer/<task_id>` (honors
  `.swarmer.json` `git_repo` and `worktree_create_cmd`).
- `--fallback-model <alias-or-id>` / `--no-fallback`: overrides or disables
  `default_fallback_model` auto-switch during shared 429 cooldown.
- **Defaults precedence:** `CLI flag > .swarmer.json > user config > built-in default`
  (`default_mode`, `enforce_swarm`, `default_model`, `default_fallback_model`,
  `default_verifier_model`, `default_cross_verify`; `""`/`"none"` clears
  fallback/verifier).
- `--compute-target <name>`: probes remote target into `pulse.md` for a local Swarm.
- `--target <name>`: runs remotely via `agy -p --server` over SSH, capturing git
  attestation (`base_sha`, `head_sha`, `commits_added`, `dirty_files`,
  `actual_files_changed`; `in_git: false` fallback), auto-pulling `pull_artifacts`
  (20 MiB cap unless `wait --no-pull`), and mirroring `DONE.json` + `report.md`.
- `--strict-sync`: blocks spawn if configured remote `sync_files` drifted.
- `--auto-archive ok|all|off` / `--keep-open`: default `ok` with
  `auto_archive_keep_last: 10` (auto-archives older succeeded sessions *after*
  `RUN_STATE_IDLE`; `conversation://` links stay clickable). `--keep-open` pins a session.
- `--max-runtime <sec>` / `--max-tokens <n>` / `--max-compactions <n>` / `--budget-action warn|pause|cancel`:
  budget guardrails (also on `wait` and `chain run`). Triggers when `limit > 0`
  and observed `>= limit` (active tokens = input + output, excluding
  `cache_read_tokens`). Precedence: `CLI > .swarmer.json > user config > default`
  (`0` disables a configured default).
- `--depends-on <id1,id2>` / `--auto-merge-deps` / `--merge-strategy default|ff-only|squash` / `--on-dep-failure cancel|run`:
  deferred launch until upstream finishes (no worktree/`pulse.md`/RPC while
  queued). Unknown deps/cycles -> exit `2`; failed deps under `cancel` -> exit
  `4`. On launch, acquires `.launch.lock`, merges upstream under per-repo lock,
  injects `## Upstream Dependency Results`, reuses `task_id`, and retries once
  after 429 cooldown (`exit 8`).

### Step D: Task Chains, Templates & Budgets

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

- **Templates:** Built-ins are `research-implement` (`research` has
  `allow_single: true`), `plan-build-verify` (`plan` has `allow_single: true`),
  `fanout-integrate`, and `audit-fix-reaudit` (`reaudit` runs in `swarm`).
  Precedence: `project (.swarmer/templates/) > user (<state_dir>/templates/) > builtin`.
  Supports `foreach_param`, `"@foreach:<param>"`, and safe `{{param}}`
  substitution (`{{item}}`/`{{item_slug}}`; no `str.format()`/`eval()`/shell).
- **`chain run`:** `--template` and positional `spec_path` are mutually exclusive
  (exit `2`); `--var` requires `--template` (exit `2`). Accepts `--mode` and
  `--allow-single`; step objects may set `"allow_single": true`. Validates DAG
  (Kahn topo sort, cycles, unknown deps, external refs, `-` stdin).
- **Budgets:** Precedence `CLI > spec.budgets > .swarmer.json > user config > default`
  (per-step `budgets` override chain defaults; runtime skipped while queued).
  On breach: `warn` logs once; `pause` exits `4` non-destructively (blocks
  queued downstream, no `STOPPED.json`/archive); `cancel` writes `STOPPED.json`
  (`error_class="budget_limit"`), cancels queued then running, exits `4`.
- `chain wait` tracks `queued -> launched -> done/stopped` (dead `watcher_pid` ->
  `chain_runner_exited`, exit `4`). `chain cancel` cancels queued steps first
  (no RPC), then running steps.

### Step C: Background Reactive Wait

`spawn` outputs `task_id`, `conversation_id`, `link`, `base_sha`, `pulse_path`,
and `wait_command`.

1. **Launch `wait` in the background** (`WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 600`):
   ```bash
   python3 "<SWARMER_CLI>" wait <task_id>                   # default --stall-timeout 600
   python3 "<SWARMER_CLI>" wait <task_id> --no-pull         # skip remote pull_artifacts
   python3 "<SWARMER_CLI>" wait <id1> <id2>                 # wait-all summary + reports
   python3 "<SWARMER_CLI>" wait <id1> <id2> --any           # first finished + siblings
   ```
   - Monitors `DONE.json` plus coordinator/worker states across local, remote,
     and mixed tasks.
   - **Background-task-aware idle check (`v1.7.0`):** scans coordinator and
     worker transcripts for unmatched `RUNNING` background commands (ignoring
     non-terminal `still running after` notices until completion/cancellation),
     preventing false `idle_no_report` while workers wait reactively. Active
     `.log` `mtime`s also keep `--stall-timeout` fresh.
   - **Stall watchdog (`--stall-timeout`, default `600`, `0` disables):**
     tracks `created_ts`, coordinator/worker `updateTime`, transcript `mtime`,
     and active background log `mtime`. On stall, returns exit `4`
     (`stalled_or_permission_wait`) with `conversation://<id>` — does NOT
     cancel, kill, archive, or write `STOPPED.json`.
2. **Tell the user concisely** what tier/mode/target launched, the clickable
   `conversation://<id>` link, and any pre-flight/drift warnings.
3. **Stop calling tools** so the system wakes you when `wait` finishes.

---

## 4. Handling Results, Errors & Recovery

- **`wait` exit `0`:** Synthesize `report.md` (outcome, SHA attestation,
  changed files, tokens/compactions, `worktree_branch`).
- **`wait` exit `4`:** Check `Error Class`:
  - `stalled_or_permission_wait`: no progress within `--stall-timeout`; session
    remains intact. Share `conversation://<id>` or run `cancel <task_id>`.
  - `budget_limit`: hit runtime/token/compaction limit (`pause` keeps session
    intact and blocks queued downstream; `cancel` preserves transcripts and
    writes `STOPPED.json`). Adjust limits (`0` disables) before retrying.
  - `quota_429`: shared cooldown recorded; resume with `--fallback-model neon-xhigh` or wait.
  - `permission_wait`: share the clickable link so the user can approve.
  - `dependency_failed` / `dependency_merge_failed`: upstream failed under
    `--on-dep-failure cancel` or merge conflicted (auto-aborted cleanly).
  - `enospc` / `timeout` / `runtime_error` / `idle_no_report`: run
    `cleanup --done` if disk is tight, or continue via:
    `python3 "<SWARMER_CLI>" resume <task_id> --reuse-worktree --note "<fix/steering>"`
  - Multi-task `wait` without `--any`: `0` = all ok, `4` = attention/stall, `5` = `--timeout`.
- **`spawn` exit `6`:** Pre-flight failed (cleanup/inspect targets or `--force`).
- **`spawn` exit `8`:** Model in 429 cooldown (use `--fallback-model` or `cooldown show`).

---

## 5. Utility & Lifecycle Commands

- **Swarmer Mission Control dashboard (`scripts/swarmer_mcp.py`, `assets/dashboard.html`):**
  Call `open_dashboard`, or open `"Swarmer"` via `aux_pane` `"+"` or left
  sidebar (`global`). 4 tabs (`Tasks`, `Chains (DAG)`, `Templates`, `Memory & Ops`)
  with doctor, merge dry-run, safe cancel, cleanup, and invariant pinning.
- **Status, cooldowns & hygiene:** `status [--all-targets]` (shows `worktree_hygiene`, `queued` tasks, zero RPC for queued).
- **Templates:** `template list|show <name>|render <name> [--var k=v ...] [--output path] [--cwd ...]`.
- **Chains:** `chain run [spec.json | --template <name> --var k=v ...] [--mode swarm|single] [--allow-single] [--auto-merge] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run] [--max-runtime <sec>] [--max-tokens <n>] [--max-compactions <n>] [--budget-action warn|pause|cancel] [--dry-run] [--wait]` / `chain status|list|wait|cancel`.
- **Bootstrap:** `bootstrap [--json] [--limit 5] [--cwd ...] [--project-id ...]`.
- **Init:** `init [--dry-run] [--with-gate] [--force] [--cwd ...]` (detects nested repo/tests; `complete_gate_cmd` only with `--with-gate`).
- **Doctor:** `doctor [--all-targets] [--cwd ...]` (checks files, `agy plugin validate --strict`, RPC, `git`, pre-flight, cooldowns, worktree hygiene, optional SSH targets).
- **Stats:** `stats [--days 0] [--all-projects] [--cwd ...] [--project-id ...]`.
- **Remote targets:** `targets [--target <name>]` / `targets sync <name> [--dry-run] [--files f1,f2] [--cwd ...]` (strict relative paths, base64 atomic sync, SHA-256 verify).
- **Cancel (preserves transcripts):** `cancel <task_id> [--reason "..."] [--keep-open] [--force]` (local archives via `UpdateConversation`; remote sends SSH `SIGTERM`; refuses self and `DONE.json` unless `--force`).
- **Safe merge:** `merge <task_id> [--ff-only|--squash] [--no-cleanup] [--dry-run] [--force]` (`--dry-run` uses `git merge-tree --write-tree`; fail-closed exit `7` on dirty/non-`ok`/conflict with auto-abort; auto-cleans worktree unless `--no-cleanup`).
- **Safe cleanup:** `cleanup --done --dry-run` / `cleanup --done` (refuses dirty/unmerged without `--force`).
- **Complete (`--allow-no-workers`):** `complete --status ok` on `mode=swarm` mechanically requires `workers_count >= 1` (`exit 7`, `swarm_no_workers_observed`) and records `workers_count`/`swarm_workers_verified` in `DONE.json`. Pass `--allow-no-workers` only if unavoidable.
- **Resume:** `resume <task_id> [--reuse-worktree] [--mode swarm|single] [--allow-single] [--fallback-model <id>|--no-fallback] [--note "..."]`.
- **Models & Cooldowns:** `models` / `cooldown show|clear`.
- **Memory:** `memory show|pin "<rule>"|unpin "<idx-or-text>"|add "<note>"`.
- **Inspect:** `inspect <task_id>` (live-polls unfinished remote tasks; exposes `active_background_tasks` when present).
- **Config:** `config show` / `config set <key> <val>` / `config reset`. Keys: `default_mode` (`swarm|single`), `enforce_swarm` (`true|false`), `auto_archive` (`ok|all|off`), `auto_archive_keep_last` (`10`), `auto_archive_on_resume` (`true|false`), `auto_bootstrap_after_compact` (`true|false`), `default_max_runtime`, `default_max_tokens`, `default_max_compactions`, `default_budget_action` (`warn|pause|cancel`), `default_model`, `default_fallback_model`, `default_verifier_model`, `default_cross_verify`.
- **Archive sidebar:** `archive --all --all-projects --dry-run` / `archive --all --keep-last 10` / `archive --done` / `archive --stopped --older-than 2`.
