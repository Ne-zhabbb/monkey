# Обезьяна

Автономный ИИ-агент, который живёт в папке на вашем компьютере: сам ставит себе цели, сам
их выполняет (читает и пишет файлы, ищет в вебе, запускает Python) и сам себя
эволюционирует — а страж рядом проверяет его тестами, сохраняет удачные версии и
откатывает неудачные. Модель — `qwen2.5:7b` через локальную Ollama, всё работает без
интернета (кроме опционального поиска).

## Что это

- **Агент** (`core/`) — цикл «подумал → вызвал инструмент → записал результат»: ведёт
  цели, дневник, память, борется с зацикливанием и пустой болтовнёй.
- **Страж** (`guardian.py`) — запускает агента подпроцессом, следит за STOP-файлом и
  watchdog-ами, а когда агент просит эволюцию — останавливает его, прогоняет
  `guardian/tests.py`, сохраняет новую версию `core/` в `versions/vNNN` или откатывает
  к `_last_good`. После 3 откатов или 3 падений подряд — аварийная остановка.
- **Эволюция** — агент правит `core/*.py` обычными инструментами (сам себе исходный код),
  просит `request_evolution(reason)`, а страж проверяет и либо принимает версию, либо
  откатывает и возвращает агенту feedback.

## Требования

- **Python 3.10+**
- **Ollama** (локально, `http://127.0.0.1:11434`) и модель **`qwen2.5:7b`** (~5 GB)
- Опционально: **SearXNG** (`http://127.0.0.1:8080/search`) — инструмент `searxng_search`;
  **Node.js/npx** — инструмент `use_context7` (MCP `@upstash/context7-mcp`)

## Установка

```powershell
ollama pull qwen2.5:7b
git clone https://github.com/Ne-zhabbb/monkey.git
cd monkey
python -m pip install -r requirements.txt
python guardian.py
```

Агент запустится и начнёт цикл. Остановить — `New-Item state\STOP -Force`
(через ~16 секунд).

Или через скрипты (Windows PowerShell):

```powershell
.\setup.ps1   # проверит Python и Ollama, скачает модель, поставит зависимости
.\start.ps1   # при необходимости поднимет ollama serve и запустит стража
```

## Как это работает

| Папка/файл | Назначение |
|---|---|
| `guardian.py` | Страж: subprocess агента, тесты, версии, откаты, аварийная остановка после 3 откатов |
| `core/` | Код агента (`agent.py`, `tools.py`, `goals.py`, `web.py`, `sandbox.py`, `context7.py`, `activity.py`, `console.py`) |
| `guardian/` | `tests.py` (37 тестов), `invariants.py` (хэши защищённых файлов) |
| `state/` | Память, цели, дневник, запросы эволюции, quarantine (создаётся при работе) |
| `workspace/` | Рабочая папка агента: `notes/`, `tests/`, `tools/`, `typewriter.md` |
| `versions/` | Снимки `core/`: `v001`…`vNNN`, `current.txt`, локальные `_last_good/`, `rejected_*/` |
| `logs/` | `supervisor.log`, `activity_*.jsonl`, `report_*.md` (локальные) |

## Остановка

```powershell
New-Item state\STOP -Force      # Windows
```

```bash
touch state/STOP                # Linux / macOS
```

`Ctrl+C` тоже работает, но STOP чище: агент и страж завершаются штатно, страж пишет отчёт
`logs/report_YYYY-MM-DD.md` и коммитит `workspace/`.

## Что умеет (v016)

- **Инструменты (17):** `read_file`, `write_file`, `edit_file`, `delete_file`, `list_files`,
  `create_directory`, `run_python`, `searxng_search`, `fetch_url`, `use_context7`,
  `request_evolution`, `add_goal`, `goal_done`, `goal_block`, `goal_unblock`, `write_diary`,
  `typewriter`.
- **Anti-loop:** повторные вызовы с теми же аргументами, 5-я запись `write_file` в один
  файл за 10 циклов — блокируются; анти-busywork на 15/30/50 циклах.
- **Topic saturation:** повторные цели на одну тему не плодятся, агенту подсказывают сменить
  тему.
- **run_python sandbox:** cwd = `workspace/`, таймаут 15 с (до 60), `PYTHONPATH` включает
  `workspace/tools`.
- **Compile check:** `write_file`/`edit_file` для `.py` проверяют синтаксис до записи.
- **STOP:** файл в корне проекта или в `state/STOP` — штатная остановка.
- **Самоэволюция с тестами:** `request_evolution` → страж → тесты → `versions/vNNN` или
  откат к `_last_good`.
- **Evolution lock:** пока запрос в работе, повторный `request_evolution` отклоняется
  (`state/evolve_in_progress`).
- **No-changes check:** если агент не изменил `core/`, страж отклоняет эволюцию без тестов
  и снимка и пишет feedback в `state/evolve_feedback.txt`.
- **Watchdog-и:** три таймаута Ollama подряд → выход с кодом 42 (страж перезапускает
  позже), застой activity-лога → перезапуск агента, сжатие истории архивариусом.

## Философия

Это не продукт, а живой организм в папке. Он может ошибаться, залипать, просить
эволюцию, получать отказ и учиться на фидбеке. Страж — не начальник, а иммунная система:
не даёт умереть проекту, откатывая то, что ломает тесты.

## Структура

```
monkey/
├── guardian.py
├── config.py
├── requirements.txt
├── setup.ps1 / start.ps1
├── core/
│   ├── agent.py        # цикл агента, инструменты, эволюция
│   ├── tools.py        # файловые операции и права доступа
│   ├── goals.py        # цели (state/goals.md)
│   ├── web.py          # SearXNG и fetch_url
│   ├── sandbox.py      # run_python
│   ├── context7.py     # документация библиотек через MCP
│   ├── activity.py     # activity-лог
│   ├── console.py      # вывод в консоль
│   ├── __init__.py
│   └── plugins/        # расширения (пока пусто)
├── guardian/
│   ├── tests.py        # 37 проверок перед принятием версии
│   ├── invariants.py   # хэши защищённых файлов
│   └── __init__.py
├── state/              # создаётся при работе (memory, goals, diary, evolution, quarantine)
├── workspace/          # файлы агента; tools/fetch_rss.py — пример-фикстура
│                       # (используется тестом test_run_python_import_tools),
│                       # агент может перезаписать её при работе
├── versions/           # снимки core/: vNNN, current.txt (+ локальные _last_good, rejected_*)
└── logs/               # supervisor.log, activity_*.jsonl, report_*.md (локальные)
```

## История

По версиям — [CHANGELOG.md](CHANGELOG.md).

## Лицензия

MIT — см. [LICENSE](LICENSE).
