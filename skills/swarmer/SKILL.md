---
name: swarmer
description: >-
  Mega-Coordinator mode: keep this conversation clean and thin as your single
  human-facing control plane while delegating coding, research, and parallel
  multi-file work to fresh Gemini Helium (XHigh) subagents and isolated Swarm
  sessions with SHA-bound verification, live workspace pulse, 429 recovery,
  worktree lifecycle management, and optional remote target visibility/dispatch.
  Activate when the user invokes /swarmer or asks to work in Mega-Coordinator /
  Swarmer mode. NEVER activate inside a spawned child session whose prompt
  contains SWARMER_TASK_ID.
---

# Swarmer — Mega-Coordinator Playbook (`v1.2`)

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

Key flags (`v1.1`):
- `--cross-verify`: pins `@verifier` to **Gemini Neon (XHigh)** and
  **mechanically verifies** on `complete` that a worker actually ran on that
  model.
- `--access ro`: read-only research/audit session (unlimited concurrency;
  mechanically fails `complete` if files or `HEAD` were mutated).
- `--worktree`: creates an isolated git worktree + branch `swarmer/<task_id>`
  (honors `.swarmer.json` `git_repo` for nested repos and custom
  `worktree_create_cmd`).
- `--fallback-model <alias-or-id>`: auto-switches if primary model is currently
  in shared 429 quota cooldown.
- `--compute-target <name>`: probes a remote target from `.swarmer.json` for
  load/disk/RAM/drift pre-flight and injects its live snapshot into `pulse.md`
  for a local Swarm that offloads builds/tests remotely.
- `--target <name>`: dispatches the session directly onto a remote target
  running `agy server` via `agy -p --server` over SSH and mirrors the result
  back into `wait`.
- `--strict-sync`: blocks spawn if any configured remote `sync_files` drifted.
- `--auto-archive ok|all|off` / `--keep-open`: controls sidebar hygiene after
  completion (default is `ok` with `auto_archive_keep_last: 10`: the 10 newest
  successful sessions per project stay visible in the sidebar, and older ones
  are safely auto-archived *after* reaching `RUN_STATE_IDLE` while clickable
  `conversation://<id>` links still work; failed/blocked sessions stay visible
  unless `all` is configured). Pass `--keep-open` to pin a specific session in
  the sidebar.

### Step C: Background Reactive Wait (Zero Polling Tokens!)

`spawn` outputs JSON containing `task_id`, `conversation_id`, `link`,
`base_sha`, `pulse_path`, and `wait_command`.

1. **Immediately launch the waiter in the background** using `run_command` with
   `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds: 600`:
   ```bash
   python3 "<SWARMER_CLI>" wait <task_id>
   ```
   - Monitors atomic `DONE.json` **plus** live coordinator and child worker
     states (`ListConversations(parentConversationId)`). Works for both local
     and remote `--target` tasks.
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
  - `quota_429`: Swarmer recorded a shared model cooldown automatically. Offer
    to resume cleanly with `--fallback-model neon-xhigh` or wait for expiry.
  - `permission_wait`: Give the user the clickable session link so they can
    approve directly in that session.
  - `enospc` / `timeout` / `runtime_error` / `idle_no_report`: Run
    `swarmer.py cleanup --done` if disk is tight, or spawn a fresh continuation
    that automatically inherits the brief, error reason, and current git diff:
    ```bash
    python3 "<SWARMER_CLI>" resume <task_id> --reuse-worktree --note "<fix/steering>"
    ```
- **`spawn` exit `6` (Pre-flight failed):** Disk/RAM/load or remote target
  pre-flight blocked launch. Run `swarmer.py cleanup --done` / inspect targets
  before retrying (or pass `--force` if justified).
- **`spawn` exit `8` (Model in 429 cooldown):** Retry with
  `--fallback-model neon-xhigh` or inspect `swarmer.py cooldown show`.

---

## 5. Utility & Lifecycle Commands

- **Live dashboard, cooldowns & targets:**
  `python3 "<SWARMER_CLI>" status` (add `--all-targets` to probe remote SSH targets)
- **Probe remote targets & file drift:**
  `python3 "<SWARMER_CLI>" targets`
- **Safe worktree cleanup (refuses dirty/unmerged without `--force`):**
  `python3 "<SWARMER_CLI>" cleanup --done --dry-run` / `cleanup --done`
- **Resume a failed/stopped/partial task cleanly:**
  `python3 "<SWARMER_CLI>" resume <task_id> [--reuse-worktree] [--note "..."]`
- **Pinned invariants & rolling memory:**
  `python3 "<SWARMER_CLI>" memory show` / `memory pin "<rule>"` / `memory unpin "<idx-or-text>"` / `memory add "<note>"`
- **Inspect one task:** `python3 "<SWARMER_CLI>" inspect <task_id>`
- **Cooldown management:** `python3 "<SWARMER_CLI>" cooldown show` / `cooldown clear`
- **Auto-archive settings (global defaults `auto_archive: ok`, `auto_archive_keep_last: 10`):**
  `python3 "<SWARMER_CLI>" config show` /
  `config set auto_archive ok|all|off` /
  `config set auto_archive_keep_last 10` /
  `config set auto_archive_on_resume true|false`
- **Tidy existing sidebar sessions:**
  `python3 "<SWARMER_CLI>" archive --all --all-projects --dry-run` /
  `archive --all --keep-last 10` / `archive --done` / `archive --stopped --older-than 2`
