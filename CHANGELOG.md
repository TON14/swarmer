# Changelog

All notable changes to **Swarmer** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.7.0] - 2027-01-02

### Added
- Swarm-first mode policy defaults in `DEFAULT_USER_CONFIG` and `resolve_mode_policy` (`scripts/swarmer_common.py`): `default_mode: "swarm"` and `enforce_swarm: true` (precedence `CLI > .swarmer.json > user config > default`, strict validation rejecting invalid values with `ValueError` / `exit 2`).
- CLI flags `--allow-single` on `spawn`, `resume`, and `chain run` (plus `--mode` on `chain run` and optional `"allow_single": true` per step in chain specs/templates) and `--allow-no-workers` on `complete`.
- `config set|show|reset` support for `default_mode` and `enforce_swarm`, plus observability in `build_bootstrap_digest` (`effective_config` and header) and `scripts/swarmer_mcp.py` (`effective_config`).
- Mechanical Swarm worker verification in `cmd_complete`: `mode=swarm` tasks with `0` observed workers fail closed on `--status ok` with `exit 7` (`swarm_no_workers_observed`) unless `--allow-no-workers` or `--allow-unverified` is passed; `DONE.json` attestation records `workers_count` and `swarm_workers_verified`.
- Explicit `"swarm"` tag alongside `"swarmer-swarm"` in `CreateConversation` tags for Swarm sessions (omitted in `single` mode), plus `mode_upgraded_from` persistence/output when `--mode single` is auto-upgraded to `swarm`.
- Background-task-aware `summarize_transcript`, `_compute_last_activity_ts`, `wait`, and `inspect`: unmatched `RUNNING` background tasks across coordinator and worker transcripts (ignoring non-terminal `still running after` notices until terminal completion/cancellation) suppress false-positive `idle_no_report`, fold active `.log` `mtime`s into stall tracking (with `file://` URI decoding and path-traversal-guarded `../tasks/task-<N>.log` fallback), and expose `active_background_tasks` in `inspect`.

### Fixed
- Remote `--target` Swarm parity in `scripts/swarmer_remote.py`: `spawn_remote_task` now starts line 1 with `/swarm [SWARMER_TASK_ID=...]` for `mode="swarm"`, emits `verifier_model`/`cross_verify` instructions, and persists `mode_upgraded_from`, `verifier_model`, and `cross_verify` in remote `meta.json`.
- Built-in template `audit-fix-reaudit` (`scripts/swarmer_templates.py`): fixed `reaudit` from contradictory `single` + `cross_verify: true` to `mode: "swarm"`; marked intentional single-agent read-only steps (`research` in `research-implement` and `plan` in `plan-build-verify`) with `"allow_single": true`.

### Changed
- `resume` now auto-upgrades resumed `single` tasks to `swarm` under `enforce_swarm=true` unless `--allow-single` is passed.
- Bumped `plugin.json` and `scripts/swarmer_mcp.py` `SERVER_VERSION` to `1.7.0`, and updated `skills/swarmer/SKILL.md`, `skills/swarmer-runner/SKILL.md`, `README.md`, and `README.ru.md`.

## [1.6.1] - 2027-01-01

### Fixed
- Multi-root workspace `project_key` isolation (`resolve_project_identity` in `scripts/swarmer_common.py`): when `ANTIGRAVITY_PROJECT_ID` is set and `--cwd` targets a different git repository (distinct `--git-common-dir`) or a path outside the primary workspace, Swarmer now derives an isolated `dir-<12hex>` key with empty task `project_id` so primary `invariants.md`, `memory.md`, tasks, chains, stats, and worktree hygiene never leak across repositories.
- Zero-subprocess `.git` traversal (pure Python walking `.git` directories and `gitdir:`/`commondir` files) keeps linked worktrees and subdirectories bound to their repository while keeping `scripts/post_compact_hook.py` strictly offline and subprocess-free.
- Preserved exact `project_key` across queued/chained launches, `resume`, `complete`, `wait`, `status`, `stats`, `memory`, `bootstrap`, `archive`, and `swarmer_mcp.py`, and guarded `archive --all` against sweeping tracked conversations belonging to other project keys.
- Disambiguated duplicate repository basenames in `swarmer_mcp.py` `projects[]` labels (`parent/name`).

### Changed
- Bumped `plugin.json` and `scripts/swarmer_mcp.py` `SERVER_VERSION` to `1.6.1`.

## [1.6.0] - 2027-01-01

### Added
- Native stdio MCP App server (`scripts/swarmer_mcp.py`, `swarmer-dashboard` v1.6.0) registered via `mcp_config.json` (newline-delimited JSON-RPC 2.0, stdlib only).
- **Swarmer Mission Control** single-file self-contained dashboard bundle at `assets/dashboard.html` (297.1 KB / 304,200 bytes; enforced `< 500 KB` and zero external assets) served at `ui://swarmer/dashboard.html` (`text/html;profile=mcp-app`) with a 650 KB snapshot cap.
- Native Antigravity UI entrypoints on `open_dashboard`: `aux_pane` (`hideFloatingComposer: true`) and `global`.
- 8 app-only MCP tools (`visibility: ["app"]`): `app_refresh`, `app_inspect_task`, `app_run_doctor`, `app_merge_dry_run`, `app_cancel_task`, `app_cleanup_done`, `app_pin_invariant`, `app_unpin_invariant`.
- Dashboard build workspace in `ui/` (`@modelcontextprotocol/ext-apps`, `esbuild`, `ui/build.mjs`) with 4 views (`Tasks`, `Chains (DAG)`, `Templates`, `Memory & Ops`), DAG SVG rendering, and host light/dark theming.
- Unit test coverage for the MCP server, payload capping, security guards, and dashboard bundle.

### Changed
- Updated `plugin.json` to `1.6.0` and documented Mission Control usage in `skills/swarmer/SKILL.md`.
- Added `ui/node_modules/` to `.gitignore`.

## [1.5.0] - 2027-01-01

### Added
- Chain template engine (`scripts/swarmer_templates.py`) with precedence `project > user > builtin`, strict `{{param}}` substitution (no `str.format()` or `eval()`), and `foreach_param` / `@foreach:<param>` expansion.
- 4 built-in templates: `research-implement`, `plan-build-verify`, `fanout-integrate`, `audit-fix-reaudit`.
- CLI commands `template list|show|render` and `chain run --template <name> --var KEY=VALUE`.
- Budget guardrails across `spawn`, `wait`, `chain`, and remote tasks: `--max-runtime`, `--max-tokens` (active `input + output`, excluding `cache_read_tokens`), `--max-compactions`, and `--budget-action warn|pause|cancel`.
- Configurable budget defaults via `config set` (`default_max_runtime`, `default_max_tokens`, `default_max_compactions`, `default_budget_action`) and `.swarmer.json` `budgets`.

### Changed
- Updated `plugin.json` to `1.5.0`, `skills/swarmer/SKILL.md`, and `tests/test_swarmer.py` for templates and budget enforcement.

## [1.4.0] - 2027-01-01

### Added
- Task chains and DAG pipelines (`scripts/swarmer_chain.py`): `spawn --depends-on`, `--auto-merge-deps`, `--merge-strategy default|ff-only|squash`, `--on-dep-failure cancel|run`.
- Atomic `.launch.lock` and per-repo merge lock for safe parallel fan-in merges.
- Automatic `## Upstream Dependency Results` brief injection for downstream steps.
- Canonical failure propagation classes (`dependency_failed`, `dependency_merge_failed`, `chain_runner_exited`) and single retry wait on 429 cooldown (`exit 8`).
- Declarative DAG subcommands: `chain run` (JSON file or `-` stdin, topological layers, cycle detection, `--dry-run`, `--wait`), `chain status`, `chain list`, `chain wait`, and `chain cancel`.
- Offline visibility of `queued` tasks in `status`, `inspect`, `stats`, and `build_bootstrap_digest(offline=True)`.

### Changed
- Updated `plugin.json` to `1.4.0`, `README.md`, `skills/swarmer/SKILL.md`, and unit tests.

## [1.3.1] - 2027-01-01

### Added
- Automatic post-compact recovery hook (`scripts/post_compact_hook.py`) registered as `swarmer-post-compact-bootstrap` (`PreInvocation`) in `hooks.json`.
- Auto-registration of Mega-Coordinator sessions on `/swarmer` and coordinator CLI commands with near-zero no-op overhead for non-Swarmer and child sessions.
- Idempotent `SYSTEM` `CHECKPOINT` watermark tracking and zero-RPC offline `build_bootstrap_digest(..., offline=True)` injection once per compaction.
- Config key `auto_bootstrap_after_compact` (default `true`, precedence `.swarmer.json > user config > default`).

### Changed
- Updated `plugin.json` to `1.3.1`, `README.md`, `skills/swarmer/SKILL.md`, and unit tests.

## [1.3.0] - 2027-01-01

### Added
- **Wave 1 — Control & Model Defaults:**
  - Stall watchdog in `wait` (`--stall-timeout`, default `600s`, `0` disables) based on `created_ts`, `updateTime`, and transcript `mtime` (`exit 4` without cancelling or deleting).
  - `swarmer.py cancel` for local (archiving via `UpdateConversation`, optional `--keep-open`) and remote SSH tasks (process-group `SIGTERM`), with self-cancel and `DONE.json` guards.
  - Safe `swarmer.py merge` (`--dry-run` via `git merge-tree --write-tree`, `--ff-only`, `--squash`, `--no-cleanup`, conflict auto-rollback).
  - Multi-task `swarmer.py wait <id1> [id2 ...]` with `--any` and summary table output.
  - Configurable model/cross-verify defaults (`default_model`, `default_fallback_model`, `default_verifier_model`, `default_cross_verify`), `--no-fallback`, `--cross-verify` / `--no-cross-verify`, and `swarmer.py models`.
- **Wave 2 — Remote Parity, Operations & CI:**
  - Operations module (`scripts/swarmer_ops.py`) implementing `bootstrap` (`--json`, `--limit`), `init` (`--dry-run`, `--with-gate`, `--force`), `doctor` (`--all-targets`), and `stats` (`--days`, `--all-projects`).
  - Shared `worktree_hygiene` metrics and warning thresholds (`>= 3` uncleaned worktrees or `>= 500 MB`) across `status`, `stats`, `doctor`, and `bootstrap`.
  - `swarmer.py targets sync` with path-traversal protection, SHA-256 drift detection, atomic base64 transfer, exec-bit preservation, and `--dry-run`.
  - Remote git attestation, automatic `pull_artifacts` (20 MiB per-file cap, `--no-pull` opt-out), and live remote `inspect`.
  - GitHub Actions CI workflow (`.github/workflows/ci.yml`) with `py_compile`, AST stdlib-only import audit, `unittest`, and `doctor`.

## [1.2.1] - 2027-01-01

### Changed
- Changed default `auto_archive_keep_last` from `0` to `10` so the 10 newest succeeded sessions per project stay visible in the sidebar.
- Hardened `keep-last` edge cases in `archive` and auto-archiving logic.

## [1.2.0] - 2026-12-31

### Added
- Safe post-idle auto-archiving (`auto_archive: "ok"`, waits for `RUN_STATE_IDLE` before archiving; keeps `conversation://` links clickable).
- Global `swarmer.py config` command (`show`, `set`, `reset`).
- Enhanced `swarmer.py archive` cleanup (`--done`, `--stopped`, `--all`, `--keep-last`, `--older-than`, `--dry-run`, `--all-projects`).

## [1.1.0] - 2026-12-31

### Added
- Initial tagged release of the **Swarmer** Mega-Coordinator plugin for Google Antigravity (`skills/swarmer/SKILL.md`, `skills/swarmer-runner/SKILL.md`, `hooks.json`, `plugin.json`, `assets/logo.svg`, MIT `LICENSE`).
- Tiered delegation CLI (`scripts/swarmer.py`, `scripts/swarmer_common.py`, `scripts/swarmer_git.py`, `scripts/swarmer_remote.py`, `scripts/stop_guard.py`).
- Optional `.swarmer.json` config, nested `git_repo`, custom `worktree_create_cmd` / `worktree_cleanup_cmd`, safe `cleanup --done`, and resource pre-flight checks (`exit 6`).
- SHA-bound completion attestation (`schema_version: 1`, `base_sha`/`head_sha`, `--access ro` mutation guard, `--cross-verify` worker model verification, `complete_gate_cmd`, `exit 7`).
- Failure taxonomy, shared per-model 429 cooldown with fallback switching, compaction telemetry, and `resume --reuse-worktree`.
- Non-evictable `invariants.md`, rolling `memory.md`, and live `pulse.md` injection.
- Hybrid remote SSH `targets` (`--compute-target`, `--target` via `agy -p --server`).
- Initial unit test suite (`tests/test_swarmer.py`).

[1.7.0]: https://github.com/TON14/swarmer/compare/v1.6.1...v1.7.0
[1.6.1]: https://github.com/TON14/swarmer/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/TON14/swarmer/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/TON14/swarmer/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/TON14/swarmer/compare/v1.3.1...v1.4.0
[1.3.1]: https://github.com/TON14/swarmer/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/TON14/swarmer/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/TON14/swarmer/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/TON14/swarmer/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/TON14/swarmer/releases/tag/v1.1.0
