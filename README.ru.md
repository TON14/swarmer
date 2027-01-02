<p align="center"><img src="assets/logo.svg" width="96" height="96" alt="Swarmer Logo" /></p>

<h1 align="center">Swarmer</h1>

<p align="center"><em>Плагин Мега-координатора для Google Antigravity — один непрерывный чат с пользователем, ноль деградации контекста.</em></p>

<p align="center">
  <a href="https://github.com/TON14/swarmer/actions/workflows/ci.yml"><img src="https://github.com/TON14/swarmer/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/TON14/swarmer/releases"><img src="https://img.shields.io/github/v/release/TON14/swarmer?sort=semver" alt="Release" /></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" /></a>
  <a href="scripts/"><img src="https://img.shields.io/badge/dependencies-stdlib%20only-10B981" alt="Zero Python Deps" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-6366F1" alt="License MIT" /></a>
</p>

<p align="center"><a href="README.md">English</a> | <strong>Русский</strong></p>

---

## Зачем нужен Swarmer?

В длинной сессии с AI-ассистентом почти всегда приходится выбирать между двумя неудобными вариантами: либо держать всё в одном чате и наблюдать **деградацию контекста** (потеря ранних ограничений, размытые правки, частые компакции), либо вручную плодить десятки вкладок и каждый раз пересказывать задачу с нуля.

**Swarmer** выступает **файрволом контекста (Context Firewall)** для Google Antigravity:

- **Один непрерывный чат с пользователем.** Мега-координатор остаётся лёгким: он обсуждает требования, принимает решения, держит невытесняемые инварианты проекта и проверяет короткие структурированные отчёты.
- **Свежие изолированные контексты под каждую задачу.** Вся тяжёлая работа — от чтения кода и правок до многопоточных рефакторингов и ревью — уходит в чистые сессии на **Gemini Helium (XHigh)** с опциональной кросс-модельной верификацией (`@verifier` на **Gemini Neon XHigh**).
- **Никаких потерянных правок и ручной рутины.** SHA-bound аттестация, бюджетные ограничители, stall watchdog, DAG-шаблоны, автовосстановление после `/compact`, безопасный мердж, гигиена сайдбара и нативный дашборд **Swarmer Mission Control** работают прямо поверх стандартного stdlib Python.

---

## Архитектура

```mermaid
flowchart TD
    User["Пользователь"] <-->|"Непрерывный диалог"| Coord["Мега-координатор (тонкий контекст, инварианты, PreInvocation автовосстановление)"]
    Coord -->|"Выбор уровня задачи"| Router["Уровневый маршрутизатор Swarmer"]

    Router -->|"Tier 0"| Direct["Прямой ответ (обсуждение и планирование)"]
    Router -->|"Tier 1"| Sub["invoke_subagent (Gemini Helium XHigh)"]
    Router -->|"Tier 2A"| Single["swarmer.py spawn --mode single (отдельная сессия)"]
    Router -->|"Tier 2B"| Swarm["swarmer.py spawn --mode swarm (воркеры + @verifier Gemini Neon XHigh)"]
    Router -->|"Tier 2C"| Dag["DAG-цепочки, шаблоны и run_workflow"]
    Router -->|"SSH"| Remote["Удалённые SSH-таргеты (targets sync, agy -p --server)"]

    Single --> Artifacts["SHA-bound отчёты, DONE.json, worktree и память проекта"]
    Swarm --> Artifacts
    Dag --> Artifacts
    Remote --> Artifacts
    Artifacts -->|"Короткие сводки и гейты"| Coord

    Coord <-->|"MCP stdio (open_dashboard)"| Dash["Swarmer Mission Control (MCP App: aux_pane и global)"]
    Dash -->|"app-only инструменты"| State["Локальное состояние, задачи, цепочки, инварианты и диагностика"]
    Artifacts --> State
```

---

## Быстрый старт

1. **Установите и проверьте плагин** (требуется Python 3.10+ и установленный CLI Google Antigravity `agy`):

   ```bash
   git clone https://github.com/TON14/swarmer.git
   ln -s "$(pwd)/swarmer" ~/.gemini/config/plugins/swarmer
   agy plugin validate --strict ~/.gemini/config/plugins/swarmer
   ```

2. **Запустите Мега-координатор** в основной сессии Google Antigravity:

   ```text
   /swarmer Разбей задачу на изолированные треки и запусти Swarm с кросс-модельным верификатором
   ```

3. **Откройте Swarmer Mission Control**:
   Включите плагин **Swarmer** в разделе **Customizations**, затем откройте дашборд через меню **`+`** боковой панели (`aux_pane`) либо через левый сайдбар (`global`).

---

## Матрица уровней делегирования

| Уровень | Инструмент | Типичный оверхед | Когда использовать |
| :--- | :--- | :--- | :--- |
| **Tier 0** | Прямой ответ в Мега-координаторе | мгновенно | Обсуждение, уточнение требований, архитектура, разбор отчётов |
| **Tier 1** | `invoke_subagent` (`Gemini Helium XHigh`) | ~8–15 с | Точечные задачи (1–3 файла, багфикс, исследование) без захламления сайдбара |
| **Tier 2A** | `swarmer.py spawn --mode single --allow-single` | ~7–10 с | Только по явному запросу или для тривиальной 1-шаговой проверки (`enforce_swarm: true` автоматически повышает `--mode single` до `swarm`) |
| **Tier 2B** | `swarmer.py spawn --mode swarm` *(по умолчанию)* | ~35–45 с | По умолчанию для всех отдельных Tier 2 сессий: координатор + воркеры + `@verifier` + Swarm UI |
| **Tier 2C** | `run_workflow` / `chain run --template` | по числу шагов | Массовые однотипные прогоны и многошаговые DAG-пайплайны с зависимостями и бюджетами |

---

## Ключевые возможности

### 1. Нативный MCP App Dashboard (`Swarmer Mission Control`)
- Самодостаточный однофайловый бандл [`assets/dashboard.html`](assets/dashboard.html) (`304 200` байт / `297.1 KiB`, ноль внешних `<script>`/`<link>` CDN-зависимостей), отдаваемый по ресурсу `ui://swarmer/dashboard.html` с MIME-типом `text/html;profile=mcp-app`.
- Две нативные точки входа в Antigravity: `aux_pane` (меню `+` боковой панели) и `global` (левый сайдбар).
- **4 вкладки**: `Tasks`, `Chains (DAG)`, `Templates` и `Memory & Ops` — работают поверх одного публичного инструмента `open_dashboard` для модели и 8 app-only инструментов (`visibility: ["app"]`): `app_refresh`, `app_inspect_task`, `app_run_doctor`, `app_merge_dry_run`, `app_cancel_task`, `app_cleanup_done`, `app_pin_invariant`, `app_unpin_invariant`.
- Защищённый размер снимка (`MAX_PAYLOAD_BYTES = 650_000` при потолке ресурса `10 MiB`), лимиты отображения: до 50 задач, 20 цепочек, 20 записей памяти, 200 инвариантов и 10 обогащённых live-RPC записей.

### 2. Swarm-first политика, шаблоны цепочек и DAG-пайплайны
- **Swarm-first по умолчанию (`v1.7.0`):** `default_mode: "swarm"` и `enforce_swarm: true` включены из коробки (`CLI > .swarmer.json > user config > default`). Вызов `--mode single` в `spawn`, `resume` и `chain run` автоматически повышается до `swarm` (с записью `mode_upgraded_from: "single"` и тегом `"swarm"` рядом с `"swarmer-swarm"`), если явно не передан `--allow-single` (или `"allow_single": true` в шаге цепочки) либо не выключен `enforce_swarm`.
- Отложенные зависимости `spawn --depends-on <id1,id2>` с `--auto-merge-deps`, `--merge-strategy default|ff-only|squash` и `--on-dep-failure cancel|run`: worktree и RPC не создаются до завершения upstream-задач.
- Декларативные цепочки `chain run|status|list|wait|cancel` (JSON-файл или `-` для stdin, `--mode`, `--allow-single`): топологическая сортировка Кана по параллельным слоям, детекция циклов, атомарные `.launch.lock` и per-repo merge lock, автоматическая вставка секции `## Upstream Dependency Results` в brief downstream-задач.
- Каскадное распространение сбоев (`dependency_failed`, `dependency_merge_failed`, `chain_runner_exited`) и автоматический повтор после истечения 429 cooldown (`exit 8`).
- **4 встроенных шаблона** (`template list|show|render` и `chain run --template <name> --var KEY=VALUE`):
  - `audit-fix-reaudit` (3 шага) — read-only аудит в swarm, фикс в worktree, повторный read-only аудит в `swarm`.
  - `fanout-integrate` (2 шага) — параллельный fan-out по списку `tracks` в отдельных worktree, затем авто-мердж и интеграция с кросс-верификацией.
  - `plan-build-verify` (3 шага) — read-only план (`allow_single: true`), сборка в swarm worktree, независимая проверка с авто-мерджем.
  - `research-implement` (2 шага) — исследование в read-only single-режиме (`allow_single: true`), затем реализация в изолированном swarm worktree с кросс-верификацией.
- Порядок разрешения шаблонов: `<cwd>/.swarmer/templates/<name>.json` → пользовательские шаблоны в `~/.local/state/swarmer/templates/` (с учётом `SWARMER_STATE_DIR` / `XDG_STATE_HOME`) → встроенные.

### 3. Бюджетные и stall-ограничители
- Бюджеты задач и цепочек: `--max-runtime` (секунды), `--max-tokens` (активные `input+output` без `cache_read_tokens`), `--max-compactions`, `--budget-action warn|pause|cancel` (по умолчанию `pause`; числовые лимиты по умолчанию `0` — отключено).
- Приоритет настроек: `CLI-флаг > .swarmer.json (budgets > default_max_*) > user config > built-in default`. При нарушении в режиме `pause`/`cancel` `wait` завершается с `exit 4` и классом ошибки `budget_limit`.
- **Stall watchdog** в `wait --stall-timeout` (по умолчанию `600` с, `0` отключает): отслеживает реальную активность по координатору, воркерам, `mtime` транскриптов и `mtime` логов активных фоновых команд без привязки к старту `wait`. При застое возвращает `exit 4` (`stalled_or_permission_wait`), не убивая и не архивируя сессию.
- **Учёт фоновых задач в `wait` (`v1.7.0`):** отслеживает незавершённые `RUNNING` фоновые команды в транскриптах координатора и воркеров (игнорируя промежуточные уведомления `still running after`), исключая ложный `idle_no_report` во время длинных сборок/тестов, и показывает `active_background_tasks` в `inspect`.
- Безопасный `cancel`: архивирует локальных воркеров и координатора вместо удаления транскриптов (`--keep-open` возвращает координатора в сайдбар), посылает `SIGTERM` удалённым процессам по SSH и защищает текущую сессию и завершённые `DONE`-задачи от случайной отмены без `--force`.

### 4. SHA-bound аттестация и безопасный мердж
- Контракты завершения `DONE.json` (`schema_version: 1`) фиксируют `base_sha`, `head_sha`, реальный `git diff`, `workers_count` и `swarm_workers_verified`.
- Fail-closed проверки в `complete` (`exit 7`): блокировка при грязном worktree, мутации файлов в `--access ro`, `0` наблюдаемых воркерах в `mode=swarm` (`swarm_no_workers_observed`, обход только через `--allow-no-workers`), пропущенном `--cross-verify` верификаторе (закреплённом на `gemini-4-neon-xhigh`) и падении `complete_gate_cmd`.
- Безопасный `merge`: `--dry-run` проверяет `commits_ahead`, `fast_forward_possible`, `diff_stat` и конфликты через `git merge-tree --write-tree` без изменения рабочего дерева и индекса. Поддерживает `--ff-only`, `--squash`, `--no-cleanup`, `--force`, автоматический откат при конфликте и авто-уборку worktree после успешного мерджа.

### 5. Автовосстановление после компакции и гигиена сайдбара
- `PreInvocation`-хук [`scripts/post_compact_hook.py`](scripts/post_compact_hook.py) регистрирует чат координатора при вызове `/swarmer` и из CLI-команд. Для обычных и дочерних сессий работает как O(1) no-op без обращений к диску и RPC.
- Идемпотентно отслеживает новые события `type == "CHECKPOINT"` с `source == "SYSTEM"`, сохраняет водяной знак до вывода и ровно один раз инжектирует offline zero-RPC дайджест (`auto_bootstrap_after_compact`, по умолчанию `true`).
- Безопасное авто-архивирование (`auto_archive: "ok"`, `auto_archive_keep_last: 10`): держит на виду 10 последних успешных сессий проекта, а более старые архивирует строго после `RUN_STATE_IDLE` (ссылки `conversation://<id>` остаются кликабельными). Упавшие сессии остаются видны до `resume`.
- Невытесняемые правила (`memory pin` → `invariants.md`), скользящая память (`memory.md`) и автоматически обновляемый `pulse.md` при каждом `spawn`.

### 6. Гибридные удалённые SSH-таргеты
- Раздельные режимы `--compute-target` (локальная сессия + удалённый pre-flight/контекст) и `--target` (выполнение сессии на хосте через `agy -p --server` по SSH с паритетом Swarm: `/swarm [SWARMER_TASK_ID=...]`, `verifier_model`/`cross_verify` и `mode_upgraded_from` в удалённом `meta.json`).
- `targets` и `status --all-targets`: одним SSH-запросом проверяют load, RAM, диск, статус `agy server` и SHA-256 дрифт `sync_files`.
- `targets sync <name>`: валидирует пути (защита от `..`, абсолютных путей, null-байтов и выхода через symlink), атомарно передаёт изменённые файлы по base64 с сохранением exec-бита (`0o755`/`0o644`) и повторно сверяет SHA-256.
- Удалённая git-аттестация (`base_sha..head_sha`, учёт предсуществовавших грязных файлов в `--access ro`), авто-вытягивание `pull_artifacts` (лимит `20 MiB` на файл; отключается через `wait --no-pull`) и живой удалённый `inspect`.

### 7. Операции и диагностика
- `bootstrap` — компактный дайджест для восстановления координатора вручную (`--json`, `--limit`).
- `init` — автогенерация `.swarmer.json` с определением вложенного `git_repo` и тестовой команды (`--dry-run`, `--with-gate`, `--force`).
- `doctor` — проверка файлов плагина, хуков, `agy plugin validate --strict`, RPC, `git`, локального pre-flight, cooldown, гигиены worktree и опциональных SSH-таргетов (`--all-targets`).
- `stats` — агрегированная телеметрия по задачам, доле успеха, задержкам, токенам, компакциям и классам ошибок (`quota_429`, `enospc`, `timeout`, `permission_wait`, `cancelled`, `budget_limit`, `dependency_failed`, `dependency_merge_failed`, `runtime_error`, `idle_no_report`).
- Гигиена worktree (`uncleaned_count`, `uncleaned_mb`, предупреждение при `>= 3` неубранных worktree или `>= 500 MB`), `cleanup --done`, общий 429 cooldown с `--fallback-model` (`gemini-4-neon-xhigh`) и `resume --reuse-worktree`.

---

## Метрики dogfooding (сделано с помощью Swarmer)

Начиная с `v1.3.0`, сам Swarmer разрабатывался, ревьюился и выпускался через собственные Swarm-сессии с кросс-модельным `@verifier` (`gemini-4-neon-xhigh`):

| Релиз | Время | Воркеры | Компакции | Результат кросс-модельной проверки `@verifier` |
| :--- | ---: | ---: | ---: | :--- |
| **v1.3.0 Wave 1** | 601 с | 7 | 0 | Поймано 4 дефекта до мерджа → исправлено & PASS |
| **v1.3.0 Wave 2** | 742 с | 6 | 0 | Поймано 4 дефекта до мерджа → исправлено & PASS |
| **v1.3.1** | 459 с | 5 | 0 | PASS (0.014 мс no-op, 1.40 мс offline inject) |
| **v1.4.0** | 795 с | 5 | 0 | Поймано 9 дефектов до мерджа + 5 пробелов в тестах → исправлено & PASS |
| **v1.5.0** | 1035 с | 6 | 0 | Поймано 10 дефектов до мерджа → исправлено & PASS |
| **v1.6.0** | 571 с | 5 | 0 | Поймано 2 функциональных дефекта + 2 замечания по полировке → исправлено & PASS |

**Итого (`swarmer.py stats`):**
- **6 / 6** волн успешно (**100.0%**)
- **0** компакций во всех сессиях
- Медианная длительность волны: **671.5 с**
- Пиковый контекст одной сессии: **245 221** токенов
- **29** реальных дефектов поймано до мерджа кросс-модельным `@verifier` (`4 + 4 + 0 + 9 + 10 + 2 = 29`, плюс **5** пробелов в тестах и **2** замечания по полировке)
- **70** unit-тестов (`python3 -m unittest discover -s tests -v`), **0** неубранных worktree

---

## Примеры использования

### 1. Изолированный Swarm с кросс-модельным верификатором и бюджетом

```bash
python3 scripts/swarmer.py spawn \
  --title "Auth refactor" \
  --mode swarm \
  --worktree \
  --cross-verify \
  --fallback-model neon-xhigh \
  --max-runtime 1800 \
  --max-tokens 250000 \
  --max-compactions 1 \
  --budget-action pause \
  --brief "Отрефакторить модуль авторизации и прогнать все тесты."

python3 scripts/swarmer.py wait <task_id> --stall-timeout 600
```

### 2. Однострочный DAG fan-out из встроенного шаблона

```bash
# Проверка слоёв, шагов и бюджетов без запуска
python3 scripts/swarmer.py chain run \
  --template fanout-integrate \
  --var goal="Добавить экспорт метрик" \
  --var tracks="api,cli,docs" \
  --var verify_cmd="pytest -q" \
  --auto-merge \
  --merge-strategy ff-only \
  --max-runtime 2400 \
  --budget-action pause \
  --dry-run

# Боевой запуск с ожиданием всех шагов
python3 scripts/swarmer.py chain run \
  --template fanout-integrate \
  --var goal="Добавить экспорт метрик" \
  --var tracks="api,cli,docs" \
  --var verify_cmd="pytest -q" \
  --auto-merge \
  --merge-strategy ff-only \
  --max-runtime 2400 \
  --budget-action pause \
  --wait
```

### 3. Безопасный dry-run, мердж и уборка worktree

```bash
python3 scripts/swarmer.py merge <task_id> --dry-run
python3 scripts/swarmer.py merge <task_id> --squash
python3 scripts/swarmer.py cleanup --done --dry-run
```

---

## Конфигурация (`.swarmer.json`)

<details>
<summary>Развернуть пример опционального <code>.swarmer.json</code> в корне проекта</summary>

```json
{
  "schema_version": 1,
  "auto_archive": "ok",
  "auto_archive_on_resume": true,
  "auto_archive_keep_last": 10,
  "auto_bootstrap_after_compact": true,
  "default_mode": "swarm",
  "enforce_swarm": true,
  "default_model": "gemini-helium-xhigh",
  "default_fallback_model": "gemini-4-neon-xhigh",
  "default_verifier_model": "",
  "default_cross_verify": false,
  "budgets": {
    "max_runtime": 0,
    "max_tokens": 0,
    "max_compactions": 0,
    "action": "pause"
  },
  "git_repo": "server",
  "worktree_create_cmd": "./scripts/wt-create.sh {task_id} {branch}",
  "worktree_cleanup_cmd": "./scripts/wt-remove.sh {worktree_path} {branch}",
  "pulse_cmd": "./scripts/workspace-pulse.sh",
  "complete_gate_cmd": "pytest -q",
  "preflight": {
    "min_free_disk_gb": 2.0,
    "min_avail_ram_gb": 0.5,
    "max_load_per_cpu": 4.0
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
      "health_cmd": "uptime"
    }
  }
}
```

Для быстрого создания конфигурации используйте `python3 scripts/swarmer.py init --dry-run --with-gate`.

</details>

---

## Полный справочник CLI

<details>
<summary>Развернуть все команды <code>scripts/swarmer.py</code> по группам</summary>

### Оркестрация
```bash
python3 scripts/swarmer.py spawn --title "..." [--mode swarm|single] [--allow-single] [--access rw|ro] [--worktree] [--model ...] [--fallback-model ...] [--no-fallback] [--verifier-model ...] [--cross-verify|--no-cross-verify] [--depends-on id1,id2] [--auto-merge-deps] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run] [--compute-target NAME] [--target NAME] [--max-runtime S] [--max-tokens N] [--max-compactions N] [--budget-action warn|pause|cancel] [--auto-archive ok|all|off] [--keep-open] [--strict-sync] [--skip-preflight] [--force] --brief "..."
python3 scripts/swarmer.py wait <task_id> [task_id2 ...] [--any] [--poll 2] [--timeout 3600] [--stall-timeout 600] [--archive-wait 15] [--idle-grace S] [--no-archive] [--no-pull] [--max-runtime S] [--max-tokens N] [--max-compactions N] [--budget-action warn|pause|cancel]
python3 scripts/swarmer.py cancel <task_id> [--reason "..."] [--keep-open] [--force]
python3 scripts/swarmer.py merge <task_id> [--ff-only | --squash] [--no-cleanup] [--dry-run] [--force]
python3 scripts/swarmer.py complete <task_id> --status ok|partial|blocked|failed --summary "..." [--verification "..."] [--files "a,b"] [--decisions "..."] [--open-questions "..."] [--report-file PATH] [--archive|--no-archive] [--require-clean] [--allow-dirty] [--allow-unverified] [--allow-no-workers] [--skip-gate]
python3 scripts/swarmer.py resume <task_id> [--reuse-worktree] [--note "..."] [--title "..."] [--mode swarm|single] [--allow-single] [--model ...] [--fallback-model ...] [--no-fallback] [--verifier-model ...] [--cross-verify|--no-cross-verify] [--compute-target NAME] [--target NAME] [--auto-archive ok|all|off] [--keep-open] [--keep-old] [--skip-preflight] [--force]
python3 scripts/swarmer.py cleanup [task_id] [--done] [--dry-run] [--force] [--all-projects]
```

### Цепочки и шаблоны
```bash
python3 scripts/swarmer.py chain run <spec.json|-> [--mode swarm|single] [--allow-single] [--auto-merge] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run] [--max-runtime S] [--max-tokens N] [--max-compactions N] [--budget-action warn|pause|cancel] [--dry-run] [--wait] [--no-archive] [--no-pull]
python3 scripts/swarmer.py chain run --template <name> [--var KEY=VALUE ...] [--mode swarm|single] [--allow-single] [--auto-merge] [--merge-strategy default|ff-only|squash] [--on-dep-failure cancel|run] [--max-runtime S] [--max-tokens N] [--max-compactions N] [--budget-action warn|pause|cancel] [--dry-run] [--wait]
python3 scripts/swarmer.py chain status <chain_id>
python3 scripts/swarmer.py chain list [--limit N] [--all-projects] [--cwd DIR] [--project-id ID]
python3 scripts/swarmer.py chain wait <chain_id> [--poll 2] [--timeout 3600] [--stall-timeout 600] [--archive-wait 20] [--idle-grace S] [--no-archive] [--no-pull]
python3 scripts/swarmer.py chain cancel <chain_id> [--reason "..."]
python3 scripts/swarmer.py template list [--cwd DIR]
python3 scripts/swarmer.py template show <name> [--cwd DIR]
python3 scripts/swarmer.py template render <name> [--var KEY=VALUE ...] [--output PATH] [--cwd DIR]
```

### Операции и гигиена
```bash
python3 scripts/swarmer.py bootstrap [--json] [--limit 5] [--cwd DIR] [--project-id ID]
python3 scripts/swarmer.py init [--dry-run] [--with-gate] [--force] [--cwd DIR]
python3 scripts/swarmer.py doctor [--all-targets] [--cwd DIR]
python3 scripts/swarmer.py stats [--days 0] [--all-projects] [--cwd DIR] [--project-id ID]
python3 scripts/swarmer.py status [--limit N] [--all-projects] [--all-targets] [--cwd DIR] [--project-id ID]
python3 scripts/swarmer.py inspect <task_id>
python3 scripts/swarmer.py archive [task_id] [--done|--stopped|--all] [--keep-last 10] [--older-than HOURS] [--dry-run] [--force] [--all-projects]
```

### Удалённые таргеты
```bash
python3 scripts/swarmer.py targets [--target NAME] [--cwd DIR]
python3 scripts/swarmer.py targets sync <target_name> [--dry-run] [--files f1,f2] [--cwd DIR]
```

### Конфиг и память
```bash
python3 scripts/swarmer.py models [--cwd DIR]
python3 scripts/swarmer.py config show [--cwd DIR]
python3 scripts/swarmer.py config set <key> <value>
python3 scripts/swarmer.py config reset
python3 scripts/swarmer.py memory show|add|pin|unpin|clear [note] [--include-invariants] [--cwd DIR]
python3 scripts/swarmer.py cooldown show|clear [--model MODEL]
```

</details>

---

## Структура репозитория

```text
swarmer/
├── .github/workflows/ci.yml   # CI: py_compile, AST stdlib-аудит, валидация бандла, privacy guard, unittest, doctor, MCP smoke
├── .gitignore
├── LICENSE                    # Лицензия MIT
├── README.md                  # Документация (English)
├── README.ru.md               # Документация (Русский)
├── CHANGELOG.md               # История релизов
├── CONTRIBUTING.md            # Гайд для контрибьюторов и сборка дашборда
├── plugin.json                # Манифест плагина Antigravity v1.7.0
├── hooks.json                 # Хуки жизненного цикла (Stop + PreInvocation)
├── mcp_config.json            # Конфигурация MCP-сервера Swarmer Mission Control
├── assets/
│   ├── logo.svg               # Логотип плагина
│   └── dashboard.html         # Самодостаточный бандл MCP App (304 200 байт / 297.1 KiB)
├── scripts/                   # 10 Python stdlib-модулей (ноль внешних зависимостей)
│   ├── swarmer.py             # Главный CLI оркестратора
│   ├── swarmer_chain.py       # Очередь зависимостей, .launch.lock, merge lock и DAG-пайплайны
│   ├── swarmer_common.py      # Конфигурация, бюджеты, RPC, телеметрия, таксономия ошибок и 429 cooldown
│   ├── swarmer_git.py         # Nested git repo, worktree-хуки, гигиена, pre-flight, complete_gate_cmd и pulse.md
│   ├── swarmer_mcp.py         # MCP stdio-сервер Swarmer Mission Control (ui://swarmer/dashboard.html)
│   ├── swarmer_ops.py         # Реализация bootstrap, init, doctor и stats
│   ├── swarmer_remote.py      # Удалённые SSH-таргеты, targets sync, pull_artifacts и удалённая git-аттестация
│   ├── swarmer_templates.py   # Обнаружение, валидация и рендеринг 4 встроенных + пользовательских DAG-шаблонов
│   ├── post_compact_hook.py   # PreInvocation-хук автовосстановления координатора после компакции (offline, zero-RPC)
│   └── stop_guard.py          # Stop-хук безопасности и классификации сбоев для дочерних сессий
├── skills/
│   ├── swarmer/SKILL.md       # Скилл Мега-координатора (/swarmer)
│   └── swarmer-runner/SKILL.md # Скилл исполнения для дочерних сессий
├── tests/
│   └── test_swarmer.py        # 70 unit-тестов (v1.1–v1.6)
└── ui/                        # Исходники дашборда Swarmer Mission Control (esbuild + @modelcontextprotocol/ext-apps)
    ├── build.mjs
    ├── package.json
    ├── package-lock.json
    └── src/
        ├── main.js
        ├── styles.css
        └── template.html
```

---

## Контрибьютинг и лицензия

- Как устроен проект, как запускать полный набор проверок и пересобирать `assets/dashboard.html`, описано в [`CONTRIBUTING.md`](CONTRIBUTING.md).
- Хронология изменений по версиям `v1.1.0`–`v1.7.0` — в [`CHANGELOG.md`](CHANGELOG.md).
- Проект распространяется под лицензией **MIT** — подробности в [`LICENSE`](LICENSE).
