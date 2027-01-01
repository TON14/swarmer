# Swarmer — Mega-Coordinator Plugin for Google Antigravity (`v1.4.0`)

**Swarmer** позволяет общаться с Antigravity в **одной удобной сессии (Мега-координаторе)**, не жертвуя качеством ответов из-за переполнения контекста.

Вся тяжёлая работа уходит в **свежие изолированные контексты** на **Gemini Helium (XHigh)** — от быстрых субагентов для мелких задач до полноценных отдельных **Swarm-сессий** с параллельными воркерами, механически проверяемым кросс-модельным `@verifier` (**Gemini Neon XHigh**), живым Swarm UI и гибридной поддержкой удалённых SSH-хостов.

---

## Уровни делегирования

| Уровень | Инструмент | Базовый оверхед | Когда используется |
| :--- | :--- | :--- | :--- |
| **Tier 0** | Прямой ответ в Мега-координаторе | мгновенно | Обсуждение, уточнение требований, планирование, разбор отчётов |
| **Tier 1** | `invoke_subagent` (`Gemini Helium XHigh`) | ~8–15 сек | Точечные задачи (1–3 файла, багфикс, исследование) — пустой контекст, без захламления сайдбара |
| **Tier 2A** | `swarmer.py spawn --mode single` | ~7–10 сек | Средняя самостоятельная задача в отдельной сессии сайдбара без оверхеда Swarm |
| **Tier 2B** | `swarmer.py spawn --mode swarm` | ~35–45 сек | Крупные, многофайловые, параллельные или критичные задачи: Swarm-координатор + воркеры + `@verifier` + Swarm UI |
| **Tier 2C** | `run_workflow` | быстро | Массовые однотипные проверки по списку файлов со строгой JSON-схемой и бюджетом |

---

## Возможности `v1.3`

### Базовая архитектура и гигиена контекста
1. **Безопасное авто-архивирование сайдбара (`auto_archive: "ok"`, `auto_archive_keep_last: 10`)**:
   - По умолчанию остаются видны **10 последних** успешно завершённых сессий проекта, а более старые автоматически архивируются только после перехода в `RUN_STATE_IDLE` (кликабельные ссылки `conversation://<id>` продолжают работать).
   - Упавшие/заблокированные сессии остаются видны (и архивируются при `swarmer.py resume`). Настраивается глобально (`config set`), в `.swarmer.json`, через `SWARMER_AUTO_ARCHIVE` или на запуск (`--keep-open` / `--auto-archive`).
2. **Проектный `.swarmer.json`, nested git repo, lifecycle worktree и pre-flight ресурсов**:
   - Поддержка вложенных репозиториев (`git_repo`), кастомных хуков `worktree_create_cmd` / `worktree_cleanup_cmd`, безопасной уборки `swarmer.py cleanup --done` (отказывается удалять грязные или несмёрженные ветки без `--force`) и pre-flight проверки диска, RAM и load average (`exit 6`).
3. **Верифицируемые SHA-bound контракты завершения (`schema_version: 1`)**:
   - Фиксация `base_sha` и `head_sha` + реального `git diff`; fail-closed блокировка (`exit 7`) при грязном worktree, мутации файлов в `--access ro`, пропущенном `--cross-verify` верификаторе и падении `complete_gate_cmd`.
4. **Таксономия сбоев, общий 429 cooldown, телеметрия компакций и `resume`**:
   - Классификация сбоев (`quota_429`, `enospc`, `timeout`, `permission_wait`, `cancelled`, `budget_limit`, `runtime_error`, `idle_no_report`), общий файл cooldown на модель, счётчик `CHECKPOINT`-компакций и пикового контекста, а также `swarmer.py resume <task_id> --reuse-worktree`.
5. **Невытесняемые инварианты + живой `pulse.md`**:
   - Постоянные правила (`memory pin` -> `invariants.md`) и скользящий лог (`memory.md`), плюс автогенерация `pulse.md` при каждом `spawn` (`HEAD`, ресурсы, активные задачи, опциональный `pulse_cmd` с подсветкой `STALE`/`DRIFT`).

### Управление выполнением (`v1.3` Wave 1)
6. **Stall watchdog в `swarmer.py wait` (`--stall-timeout`, по умолчанию `600`, `0` отключает)**:
   - Отслеживает реальный прогресс локальной сессии по максимуму из `created_ts`, `updateTime` координатора/воркеров и `mtime` их транскриптов (без привязки к старту `wait`, поэтому зависшая задача ловится сразу).
   - При застое возвращает `exit 4` (`stalled_or_permission_wait` / `running_stalled_no_progress`) и ссылку `conversation://<id>`. Не отменяет, не убивает, не архивирует сессию и не пишет постоянный `STOPPED.json`.
7. **Отмена задач `swarmer.py cancel <task_id> [--reason "..."] [--keep-open] [--force]`**:
   - Локальные задачи архивируют работающих воркеров и координатора через `UpdateConversation(archived=True)` (никогда не вызывает `DeleteConversation`; `--keep-open` возвращает координатора в сайдбар после остановки). Удалённые `--target` задачи получают `SIGTERM` в process group по SSH.
   - Отказывается отменять вызывающую саму себя сессию (`ANTIGRAVITY_CONVERSATION_ID`) и задачи с `DONE.json` без `--force`; записывает `STOPPED.json` (`reason="user_cancelled"`, `error_class="cancelled"`).
8. **Безопасный мердж worktree `swarmer.py merge <task_id> [--ff-only] [--squash] [--no-cleanup] [--dry-run] [--force]`**:
   - `--dry-run` проверяет `commits_ahead`, `fast_forward_possible`, `diff_stat` и конфликты через `git merge-tree --write-tree` без изменения рабочего дерева/индекса.
   - Fail-closed (`exit 7`) при грязном основном репозитории/worktree, отсутствии `DONE.json` со статусом `ok` или конфликтах (автоматический откат `git merge --abort` / `git reset --merge`). Поддерживает `--ff-only`, `--no-edit` и `--squash`, обрабатывает `already_merged`, выполняет авто-уборку (если нет `--no-cleanup`) и пишет `merged_at`/`merged_commit`.
9. **Мульти-задачный `swarmer.py wait <id1> [id2 ...] [--any] [--no-pull]`**:
   - Единый цикл опроса локальных, удалённых и смешанных задач: по умолчанию ждёт все и печатает сводную таблицу + отчёты с безопасным авто-архивированием (`exit 0`, если все `ok`; `exit 4` при `needs_attention`/stall; `exit 5` при `--timeout`).
   - `--any` возвращается по завершении первой задачи, показывая компактный статус остальных.
10. **Настраиваемые дефолты моделей и кросс-верификации**:
    - Ключи `default_model` (`gemini-helium-xhigh`), `default_fallback_model` (`gemini-4-neon-xhigh`, `""`/`"none"` отключает), `default_verifier_model` (`""`), `default_cross_verify` (`false`).
    - Приоритет: `CLI-флаг > .swarmer.json > user config > built-in default`. Флаги `--no-fallback`, `--cross-verify` / `--no-cross-verify`, команды `config show|set|reset` и `swarmer.py models`.

### Паритет удалённых таргетов и операции (`v1.3` Wave 2)
11. **Гибридные удалённые SSH-таргеты (`targets.<name>`) + полный паритет**:
    - `swarmer.py targets [--target <name>]` и `status --all-targets`: одним SSH-запросом проверяют load/RAM/диск, статус `agy server` и SHA-256 дрифт `sync_files`.
    - **`swarmer.py targets sync <target_name> [--dry-run] [--files f1,f2] [--cwd ...]`**: валидирует относительные пути (запрет `..`, абсолютных путей, обратных слэшей, null-байтов и выхода за пределы корня через symlink), проверяет SHA-256 дрифт, атомарно переносит изменённые файлы по base64 с сохранением exec-бита (`0o755`/`0o644`) и повторно сверяет SHA-256 (`--dry-run` показывает `would_sync`, `in_sync`, `missing_local`; exit `0` при успехе, `1` при ошибках или отсутствующих локальных файлах).
    - **Удалённая git-аттестация**: перед и после `agy -p` удалённый wrapper фиксирует `base_sha`, `head_sha`, `commits_added`, `dirty_files`, `new_dirty_files` и `actual_files_changed` (для `--access ro` исключает предсуществовавшие грязные файлы; не-git каталоги обрабатываются безопасно с `in_git: false`). Снимок попадает в `DONE.json` (`files_changed`, `attestation`) и `report.md`.
    - **Авто-вытягивание артефактов (`pull_artifacts` / `--no-pull`)**: при успешном завершении удалённой задачи файлы из `target.pull_artifacts` атомарно скачиваются локально с защитой от path traversal и лимитом `20 MiB` на файл; результат записывается в `pulled_artifacts` (`DONE.json` и `report.md`). Флаг `wait --no-pull` отключает скачивание.
    - **Живой удалённый `inspect <task_id>`**: для незавершённых удалённых задач опрашивает `poll_remote_task` и выводит актуальные `running`, `done`, `log_tail` (ошибки SSH безопасно попадают в `live.error`).
12. **`swarmer.py bootstrap [--json] [--limit 5] [--cwd ...] [--project-id ...]`**:
    - Компактный дайджест (`<= ~40` строк в текстовом режиме или JSON) для быстрого восстановления Мега-координатора после `/compact` или при возобновлении старого чата: все закреплённые `invariants.md`, последние `limit` записей `memory.md`, активные и недавние задачи с ссылками `conversation://<id>` и подсказками о несмёрженных ветках, активные 429 cooldown, эффективные дефолты конфига и предупреждение о гигиене worktree.
13. **`swarmer.py init [--dry-run] [--with-gate] [--force] [--cwd ...]`**:
    - Генерирует `.swarmer.json` атомарно: автоматически определяет единственный вложенный git-репозиторий (`git_repo`, либо перечисляет `git_repo_candidates` при нескольких), распознаёт тестовую команду (`pytest`, `python3 -m unittest discover -s tests -v`, `cargo test`, `npm test`, `go test ./...`), добавляет `complete_gate_cmd` только с `--with-gate` и отказывается перезаписывать существующий `.swarmer.json` без `--force` (`exit 2`).
14. **`swarmer.py doctor [--all-targets] [--cwd ...]`**:
    - Диагностика окружения (`exit 0` при `healthy`, иначе `1`): файлы плагина и хуков, `agy plugin validate --strict` (пропускается вне Antigravity/CI), Conversation RPC (пропускается без env), `git`, локальный pre-flight, активные cooldown, гигиена worktree и опциональный опрос удалённых SSH-таргетов (`--all-targets`).
15. **`swarmer.py stats [--days 0] [--all-projects] [--cwd ...] [--project-id ...]` и гигиена worktree**:
    - Агрегирует счётчики задач, процент успеха, разбивки по `mode`/`model`/`target`/`error_class`, задержки (`avg`/`median`/`max`), токены, `compactions` и `max_peak_context_tokens`.
    - Общая метрика `worktree_hygiene` (`uncleaned_count`, `uncleaned_mb`, `warning` при `>= 3` неубранных worktree или `>= 500 MB`) отображается в `status`, `stats`, `doctor` и `bootstrap`.

### Автовосстановление после компакции (`v1.3.1`)
16. **Автоматический `PreInvocation` bootstrap Мега-координатора (`scripts/post_compact_hook.py`)**:
    - Хук `swarmer-post-compact-bootstrap` в `hooks.json` автоматически регистрирует чат координатора при вызове `/swarmer` (а также из CLI-команд `spawn`, `resume`, `bootstrap`, `status`, `memory`, `wait`, `merge`, `cancel`, `stats` при наличии `ANTIGRAVITY_CONVERSATION_ID`). Для обычных и дочерних сессий работает как O(1) no-op без создания файлов и каталогов.
    - **Идемпотентность по `SYSTEM` `CHECKPOINT`**: потоково сканирует транскрипт на новые события с `type == "CHECKPOINT"` и `source == "SYSTEM"` (не срабатывает на упоминания `CHECKPOINT` в тексте модели/инструментов), сравнивает счётчик и `step_index` с водяным знаком сессии, атомарно сохраняет новый водяной знак до вывода и инжектирует дайджест строго **один раз** на каждую компакцию (включая повторные).
    - **Zero-RPC offline bootstrap**: строит дайджест через `build_bootstrap_digest(..., offline=True)` без вызовов `ConversationService`, без `git`-подпроцессов и без рекурсивного обхода worktree; при любой ошибке или невалидном входе безопасно завершается с `{}` и кодом `0`.
    - **Управление**: `config set auto_bootstrap_after_compact true|false` (по умолчанию `true`) или ключ `"auto_bootstrap_after_compact"` в `.swarmer.json` (приоритет: `.swarmer.json > user config > default`). Ручная команда `swarmer.py bootstrap` остаётся доступной.

### Цепочки задач и DAG-пайплайны (`v1.4.0`)
17. **Отложенный запуск зависимостей (`spawn --depends-on`) и декларативные DAG-цепочки (`chain`)**:
    - `swarmer.py spawn --depends-on <id1,id2> [--auto-merge-deps] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run]` ставит задачу в очередь (`queued`) без преждевременного создания worktree, фиксации `base_sha`, генерации `pulse.md` или вызова `ConversationService` RPC.
    - Валидация перед постановкой в очередь проверяет неизвестные зависимости и циклы (`exit 2`), а также уже упавшие зависимости при `--on-dep-failure cancel` (`exit 4`). Рекурсивный guard для дочерних сессий действует как обычно.
    - Фоновый watcher запускает задачу с тем же `task_id` только после завершения всех upstream-зависимостей:
      - **Атомарная блокировка запуска и мерджа**: `.launch.lock` гарантирует однократный запуск, а per-repo merge lock защищает одновременный `--auto-merge-deps` у параллельных fan-out задач (повторное чтение метаданных зависимости под блокировкой исключает двойной мердж).
      - **Контекст upstream**: блок `## Upstream Dependency Results` (статус, `base_sha..head_sha`/`merged_commit`, изменённые файлы, `summary`, `decisions` и причина сбоя при `--on-dep-failure run`) автоматически добавляется в brief downstream-задачи. При `--auto-merge-deps` worktree downstream-задачи создаётся уже поверх нового смёрженного `HEAD`.
      - **Распространение сбоев и канонические классы ошибок**: при `--on-dep-failure cancel` ошибка upstream записывает `STOPPED.json` с `error_class: "dependency_failed"` и каскадно отменяет следующие шаги; при конфликте авто-мерджа мердж чисто откатывается и записывается `error_class: "dependency_merge_failed"` без запуска downstream. При `--on-dep-failure run` downstream стартует с контекстом ошибки. При `exit 8` (429 cooldown) watcher один раз ждёт окончания cooldown (с проверкой отмены) и повторяет запуск.
      - **Интеграция с жизненным циклом**: `wait` отслеживает переход `queued -> launched -> done/stopped` (и фиксирует смерть `watcher_pid` как `chain_runner_exited`, `exit 4`), `cancel` на `queued`-задаче записывает `STOPPED.json` без вызова RPC, а `status`, `inspect`, `stats` и offline `build_bootstrap_digest(offline=True)` отображают `queued`-задачи без RPC.
    - **DAG-команды `chain`**:
      - `chain run <spec.json> [--auto-merge] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run] [--dry-run] [--wait]` (поддерживает `-` для stdin, топологическую сортировку Кана по параллельным слоям, детекцию циклов, внешние `task_id` и `--dry-run`).
      - `chain status <chain_id>`, `chain list`, `chain wait <chain_id>` и `chain cancel <chain_id>` (сначала отменяет `queued`-шаги, затем активные).

---

## CI (GitHub Actions)

Workflow [`.github/workflows/ci.yml`](.github/workflows/ci.yml) запускается на `push` и `pull_request` в `main` с матрицей Python `3.10` и `3.12` (`permissions: contents: read`):

1. `python3 -m py_compile scripts/*.py tests/*.py`
2. AST-аудит всех `scripts/*.py` на использование только stdlib (`sys.stdlib_module_names`) и локальных sibling-модулей (`swarmer_*`, `stop_guard`).
3. `python3 -m unittest discover -s tests -v`
4. `python3 scripts/swarmer.py doctor --cwd .`

---

## Пример опционального `.swarmer.json` в корне проекта

```json
{
  "schema_version": 1,
  "auto_archive": "ok",
  "auto_archive_on_resume": true,
  "auto_archive_keep_last": 10,
  "auto_bootstrap_after_compact": true,
  "default_model": "gemini-helium-xhigh",
  "default_fallback_model": "gemini-4-neon-xhigh",
  "default_verifier_model": "",
  "default_cross_verify": false,
  "git_repo": "server",
  "worktree_create_cmd": "./scripts/wt-create.sh {task_id} {branch}",
  "worktree_cleanup_cmd": "./scripts/wt-remove.sh {worktree_path} {branch}",
  "pulse_cmd": "./scripts/workspace-pulse.sh",
  "complete_gate_cmd": "pytest -q",
  "preflight": {
    "min_free_disk_gb": 10.0,
    "min_avail_ram_gb": 1.5,
    "max_load_per_cpu": 2.5
  },
  "targets": {
    "cloud-qa": {
      "ssh": "build-host",
      "remote_cwd": "~/my-project",
      "remote_git_repo": "server",
      "sync_files": ["scripts/dev.sh"],
      "pull_artifacts": ["artifacts/report.log"],
      "preflight": {
        "min_free_disk_gb": 20.0,
        "min_avail_ram_gb": 4.0,
        "max_load_per_cpu": 1.5
      },
      "health_cmd": "sccache --show-stats 2>/dev/null | grep -E 'Cache (hits rate|size)' || true"
    }
  }
}
```

---

## Установка

```bash
git clone https://github.com/TON14/swarmer.git
ln -s "$(pwd)/swarmer" ~/.gemini/config/plugins/swarmer
```

После этого проверь плагин командой `agy plugin validate --strict ~/.gemini/config/plugins/swarmer` и вызови `/swarmer <задача>` в своей основной сессии Google Antigravity.

---

## Основные CLI-команды

```bash
# Делегирование и ожидание
python3 scripts/swarmer.py spawn --title "Auth refactor" --mode swarm --cross-verify --fallback-model neon-xhigh --brief "..."
python3 scripts/swarmer.py spawn --title "Quick fix" --mode single --no-fallback --no-cross-verify --brief "..."
python3 scripts/swarmer.py spawn --title "E2E suite" --mode swarm --worktree --depends-on <id1,id2> --auto-merge-deps --merge-strategy squash --on-dep-failure cancel --brief "..."
python3 scripts/swarmer.py wait <task_id> --stall-timeout 600
python3 scripts/swarmer.py wait <task_id> --no-pull          # не вытягивать remote pull_artifacts
python3 scripts/swarmer.py wait <id1> <id2>                   # ждать все и вывести сводную таблицу
python3 scripts/swarmer.py wait <id1> <id2> --any             # вернуться по первой завершившейся задаче
python3 scripts/swarmer.py cancel <task_id> --reason "Superseded" --keep-open
python3 scripts/swarmer.py merge <task_id> --dry-run
python3 scripts/swarmer.py merge <task_id> --squash
python3 scripts/swarmer.py resume <task_id> --reuse-worktree --note "Fix edge case"
python3 scripts/swarmer.py cleanup --done --dry-run

# Цепочки задач и DAG-пайплайны (v1.4.0)
python3 scripts/swarmer.py chain run pipeline.json --dry-run
python3 scripts/swarmer.py chain run pipeline.json --auto-merge --merge-strategy ff-only --on-dep-failure cancel --wait
python3 scripts/swarmer.py chain status <chain_id>
python3 scripts/swarmer.py chain list
python3 scripts/swarmer.py chain wait <chain_id>
python3 scripts/swarmer.py chain cancel <chain_id> --reason "Superseded"

# Восстановление, диагностика и аналитика
python3 scripts/swarmer.py bootstrap                          # компактный дайджест после /compact
python3 scripts/swarmer.py bootstrap --json --limit 5
python3 scripts/swarmer.py init --dry-run --with-gate
python3 scripts/swarmer.py init --force
python3 scripts/swarmer.py doctor --all-targets
python3 scripts/swarmer.py stats --days 30
python3 scripts/swarmer.py stats --all-projects

# Таргеты, инспекция, память и конфигурация
python3 scripts/swarmer.py status --all-targets
python3 scripts/swarmer.py targets
python3 scripts/swarmer.py targets --target cloud-qa
python3 scripts/swarmer.py targets sync cloud-qa --dry-run
python3 scripts/swarmer.py targets sync cloud-qa --files scripts/dev.sh,scripts/check.sh
python3 scripts/swarmer.py models
python3 scripts/swarmer.py inspect <task_id>
python3 scripts/swarmer.py memory pin "Never commit directly to upstream"
python3 scripts/swarmer.py memory show
python3 scripts/swarmer.py cooldown show
python3 scripts/swarmer.py config show
python3 scripts/swarmer.py config set auto_archive ok         # ok | all | off
python3 scripts/swarmer.py config set auto_archive_keep_last 10
python3 scripts/swarmer.py config set auto_bootstrap_after_compact true # true | false (переопределяется в .swarmer.json)
python3 scripts/swarmer.py config set default_model gemini-helium-xhigh
python3 scripts/swarmer.py config set default_fallback_model none
python3 scripts/swarmer.py config set default_verifier_model neon-xhigh
python3 scripts/swarmer.py config set default_cross_verify true
python3 scripts/swarmer.py config reset
python3 scripts/swarmer.py archive --all --keep-last 10 --dry-run
python3 scripts/swarmer.py archive --all --all-projects
```

---

## Структура

```text
swarmer/
├── .github/workflows/ci.yml # CI: py_compile, AST stdlib-only audit, unittest, doctor (Python 3.10 & 3.12)
├── plugin.json              # Манифест плагина v1.4.0
├── hooks.json               # Хуки жизненного цикла (Stop + PreInvocation)
├── assets/logo.svg
├── scripts/
│   ├── swarmer.py           # CLI оркестрации (spawn, chain, wait, cancel, merge, complete, resume, cleanup, bootstrap, init, doctor, stats, status, targets, models, inspect, config, memory, cooldown, archive)
│   ├── swarmer_chain.py     # Очередь зависимостей, отложенный запуск (.launch.lock), merge lock, контекст upstream, DAG-пайплайны
│   ├── swarmer_common.py    # Конфиг .swarmer.json, RPC, телеметрия транскриптов, классификация сбоев, 429 cooldown
│   ├── swarmer_git.py       # Nested git repo, worktree/cleanup хуки, гигиена worktree, pre-flight ресурсов, complete_gate_cmd, pulse.md
│   ├── swarmer_ops.py       # Реализация bootstrap, init, doctor и stats
│   ├── swarmer_remote.py    # SSH-проверка таргетов/дрифта, targets sync, pull_artifacts, удалённая git-аттестация и запуск через `agy -p --server`
│   ├── post_compact_hook.py # PreInvocation-хук автовосстановления Мега-координатора после компакции (offline, zero-RPC)
│   └── stop_guard.py        # Stop-хук безопасности и классификации сбоев для дочерних сессий
├── skills/
│   ├── swarmer/SKILL.md         # Скилл Мега-координатора (/swarmer)
│   └── swarmer-runner/SKILL.md  # Скилл исполнения для свежих дочерних сессий
└── tests/
    └── test_swarmer.py      # Unit-тесты компонентов v1.3–v1.4 (Wave 1, Wave 2, post-compact hook, task chains/DAG)
```
