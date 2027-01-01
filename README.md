# Swarmer — Mega-Coordinator Plugin for Google Antigravity (`v1.2`)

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

## Возможности `v1.2` (по результатам полевого аудита и реального использования)

1. **Безопасное авто-архивирование сайдбара (включено по умолчанию: `auto_archive: "ok"`, `auto_archive_keep_last: 10`)**:
   - В левой панели по умолчанию остаются видны **10 последних** успешно завершённых сессий проекта, а более старые (11-я и старше) автоматически и безопасно отправляются в архив только после перехода в `RUN_STATE_IDLE` (чтобы не прерывать активный ход). Кликабельные ссылки `conversation://<id>` в отчётах Мега-координатора продолжают открывать архивные Swarm-сессии в любой момент.
   - Упавшие/заблокированные сессии остаются видны в сайдбаре (и автоматически архивируются при `swarmer.py resume`, чтобы не плодить дубли).
   - Гибкая настройка глобально (`swarmer.py config set auto_archive ok|all|off`, `config set auto_archive_keep_last 10` или `0` для мгновенного архивирования), в `.swarmer.json`, через `SWARMER_AUTO_ARCHIVE` или на конкретный запуск (`--keep-open` / `--auto-archive`), плюс массовая уборка старых сессий (`swarmer.py archive --all --keep-last 10 --older-than 1 --dry-run`).
2. **Проектный `.swarmer.json`, nested git repo, lifecycle worktree и pre-flight ресурсов**:
   - Поддержка вложенных репозиториев (`git_repo`), кастомных хуков `worktree_create_cmd` / `worktree_cleanup_cmd`, безопасной уборки `swarmer.py cleanup --done` (отказывается удалять грязные или несмёрженные ветки без `--force`) и pre-flight проверки диска, RAM и load average до старта (`exit 6`).
3. **Верифицируемые SHA-bound контракты завершения (`schema_version: 1`)**:
   - Фиксация `base_sha` на старте и `head_sha` + реального `git diff` на `complete`; механическая блокировка (`exit 7`) при незакоммиченных изменениях в worktree, мутации файлов в `--access ro` сессии, пропущенном `--cross-verify` верификаторе (проверка по реальным транскриптам воркеров) и падении опционального `complete_gate_cmd`.
4. **Таксономия сбоев, общий 429 cooldown, телеметрия компакций и `swarmer.py resume`**:
   - Классификация сбоев (`quota_429`, `enospc`, `timeout`, `permission_wait`, `cancelled`, `budget_limit`, `runtime_error`, `idle_no_report`), общий файл cooldown на модель (`--fallback-model` переключает автоматически), счётчик `CHECKPOINT`-компакций и пикового контекста, а также `swarmer.py resume <task_id> --reuse-worktree` для чистого продолжения со свежим контекстом.
5. **Невытесняемые инварианты + живой `pulse.md`**:
   - Разделение постоянных архитектурных правил (`memory pin` -> `invariants.md`, никогда не вытесняется) и скользящего лога (`memory.md`), плюс автоматическая генерация `pulse.md` при каждом `spawn` (актуальный `HEAD`, свободные ресурсы, активные параллельные задачи Swarmer, опциональный `pulse_cmd` с подсветкой `STALE`/`DRIFT`).
6. **Гибридные локальные + удалённые SSH-таргеты (`targets.<name>`)**:
   - `swarmer.py targets` / `status --all-targets`: одним SSH-запросом проверяет load/RAM/диск, статус `agy server` и SHA-256 дрифт `sync_files`.
   - `--compute-target <name>`: pre-flight удалённого хоста + инъекция его снимка в `pulse.md` локального Swarm.
   - `--target <name>`: автономный запуск задачи напрямую на удалённом хосте через официальный `agy -p --server` с возвратом `DONE.json` и `report.md` в локальный `wait`.
7. **Stall watchdog в `swarmer.py wait` (`--stall-timeout`, по умолчанию `600`, `0` отключает)**:
   - Отслеживает реальный прогресс работающей локальной сессии по максимуму из `created_ts`, `updateTime` координатора и воркеров и `mtime` их транскриптов (не привязывается к старту `wait`, поэтому уже зависшая задача ловится сразу).
   - Если прогресса нет дольше `--stall-timeout`, `wait` возвращает `exit 4` со статусом `stalled_or_permission_wait` (`running_stalled_no_progress`) и кликабельной ссылкой `conversation://<id>`.
   - Безопасный контракт: watchdog **не** отменяет, **не** убивает, **не** архивирует сессию и **не** записывает постоянный `STOPPED.json` — можно открыть сессию, одобрить запрос или явно вызвать `swarmer.py cancel <task_id>`.
8. **Отмена задач `swarmer.py cancel <task_id> [--reason "..."] [--keep-open] [--force]`**:
   - Локальные задачи отменяются нативно через `UpdateConversation(archived=True)` для работающих дочерних воркеров и координатора (никогда не вызывает `DeleteConversation`, транскрипты полностью сохраняются). С `--keep-open` ждёт выхода координатора из running-состояния и возвращает его в сайдбар (`archived=False`).
   - Удалённые `--target` задачи получают `SIGTERM` в свою process group по SSH (с защитой от self-kill и сохранением удалённых файлов/транскриптов).
   - Защита: отказывается отменять вызывающую саму себя сессию (`ANTIGRAVITY_CONVERSATION_ID`) и уже завершённую задачу с `DONE.json` без `--force`; записывает `STOPPED.json` (`reason="user_cancelled"`, `error_class="cancelled"`) и обновляет `meta.json`.
9. **Безопасный мердж worktree `swarmer.py merge <task_id> [--ff-only] [--squash] [--no-cleanup] [--dry-run] [--force]`**:
   - `--dry-run` проверяет `commits_ahead`, `fast_forward_possible`, `diff_stat` и конфликты через `git merge-tree --write-tree` без изменения рабочего дерева и индекса.
   - По умолчанию требует чистый основной репозиторий, чистый worktree и `DONE.json` со статусом `ok` (иначе fail-closed `exit 7`, если не передан `--force`).
   - Поддерживает `--ff-only`, default `--no-edit` и `--squash` (с коммитом `Swarmer: <title> (<task_id>)`), автоматически откатывает конфликты (`git merge --abort` / `git reset --merge` -> `exit 7`, репозиторий остаётся чистым), обрабатывает `already_merged`, выполняет авто-уборку worktree/ветки (если не задан `--no-cleanup`) и записывает `merged_at`/`merged_commit` в `meta.json` и `DONE.json`.
10. **Мульти-задачный `swarmer.py wait <id1> [id2 ...] [--any]`**:
    - Полная обратная совместимость для одного `<task_id>`.
    - Для нескольких задач (локальных, удалённых или смешанных) опрашивает их в едином цикле без блокировки на удалённых задачах: по умолчанию ждёт все задачи и печатает сводную markdown-таблицу + отчёты с безопасным авто-архивированием (`exit 0`, если все `ok`; `exit 4`, если есть `needs_attention`/stall; `exit 5` при `--timeout`).
    - С `--any` возвращается сразу по завершении первой задачи (`exit 0` / `exit 4`), печатая компактный статус остальных ещё работающих задач.
11. **Настраиваемые дефолты моделей и кросс-верификации**:
    - Новые ключи конфигурации: `default_model` (по умолчанию `gemini-helium-xhigh`), `default_fallback_model` (по умолчанию `gemini-4-neon-xhigh`; `""` или `"none"` отключает авто-fallback), `default_verifier_model` (по умолчанию `""` — наследует модель задачи или `gemini-4-neon-xhigh` при включённом `cross_verify`), `default_cross_verify` (`false`).
    - Строгий приоритет: `CLI-флаг > .swarmer.json > user config > built-in default`. Значения `""` / `"none"` явно сбрасывают fallback/verifier, перекрывая более низкие уровни.
    - Флаги `spawn` / `resume`: `--no-fallback` (отключает автопереключение при активном 429 cooldown) и взаимоисключающие `--cross-verify` / `--no-cross-verify`.
    - Управление через `swarmer.py config show|set|reset` и просмотр встроенных/эффективных дефолтов с источниками через `swarmer.py models`.

---

## Пример опционального `.swarmer.json` в корне проекта

```json
{
  "schema_version": 1,
  "auto_archive": "ok",
  "auto_archive_on_resume": true,
  "auto_archive_keep_last": 10,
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
      "sync_files": ["scripts/dev.sh"],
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
python3 scripts/swarmer.py spawn --title "Auth refactor" --mode swarm --cross-verify --fallback-model neon-xhigh --brief "..."
python3 scripts/swarmer.py spawn --title "Quick fix" --mode single --no-fallback --no-cross-verify --brief "..."
python3 scripts/swarmer.py wait <task_id> --stall-timeout 600
python3 scripts/swarmer.py wait <id1> <id2>                 # ждать все и вывести сводную таблицу
python3 scripts/swarmer.py wait <id1> <id2> --any           # вернуться по первой завершившейся задаче
python3 scripts/swarmer.py cancel <task_id> --reason "Superseded" --keep-open
python3 scripts/swarmer.py merge <task_id> --dry-run
python3 scripts/swarmer.py merge <task_id> --squash
python3 scripts/swarmer.py resume <task_id> --reuse-worktree --note "Fix edge case"
python3 scripts/swarmer.py cleanup --done --dry-run
python3 scripts/swarmer.py status --all-targets
python3 scripts/swarmer.py targets
python3 scripts/swarmer.py models
python3 scripts/swarmer.py inspect <task_id>
python3 scripts/swarmer.py memory pin "Never commit directly to upstream"
python3 scripts/swarmer.py memory show
python3 scripts/swarmer.py cooldown show
python3 scripts/swarmer.py config show
python3 scripts/swarmer.py config set auto_archive ok         # ok | all | off
python3 scripts/swarmer.py config set auto_archive_keep_last 10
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
├── plugin.json
├── hooks.json
├── assets/logo.svg
├── scripts/
│   ├── swarmer.py          # CLI оркестрации (spawn, wait, cancel, merge, complete, resume, cleanup, status, targets, models, config, memory, cooldown)
│   ├── swarmer_common.py   # Конфиг .swarmer.json, RPC, телеметрия транскриптов, классификация сбоев, 429 cooldown
│   ├── swarmer_git.py      # Nested git repo, worktree/cleanup хуки, pre-flight ресурсов, complete_gate_cmd, pulse.md
│   ├── swarmer_remote.py   # SSH-проверка таргетов/дрифта и удалённый запуск через `agy -p --server`
│   └── stop_guard.py       # Stop-хук безопасности и классификации сбоев для дочерних сессий
├── skills/
│   ├── swarmer/SKILL.md        # Скилл Мега-координатора (/swarmer)
│   └── swarmer-runner/SKILL.md # Скилл исполнения для свежих дочерних сессий
└── tests/
    └── test_swarmer.py     # Unit-тесты всех компонентов v1.2
```
