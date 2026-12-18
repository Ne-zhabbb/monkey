"""Главный цикл агента Обезьяна (шаги 3-5: инструменты, память, цели, дневник, анти-затык).

Один цикл:
    build_system_prompt() → POST /api/chat (Ollama, stream=false, tools=[...])
    → выполнить tool_calls (до MAX_TOOL_CALLS_PER_CYCLE) → сохранить memory.json → пауза.

Шаг 5: цели (core/goals.py) в промпте, diary/typewriter, защита от застревания
(fail_target / switch, fail_hour 5/10/15, stuck hint 20 мин, нудж каждые 10 циклов)
и фикс idle: текст без tool_calls в историю НЕ кладётся, вместо него жёсткий нудж,
на idle#3 — архив истории + аварийный нудж, на idle#5 — полный сброс до bootstrap.

Шаг 6: activity-журнал (logs/activity_YYYY-MM-DD.jsonl, core/activity.py —
события tool/cycle/idle/switch/stuck/error/diary) и цветная консоль с маркерами
(core/console.py: [HH:MM:SS], ▸ → ← ✎ ✓ ✖ ⚠ ⏸, баннер при старте).

Анти-busywork: цикл без содержательного действия (workspace-запись, web, context7,
эволюция) копит busy_cycles; 15 → сообщение агенту, 30 → архив истории, 50 → сброс
истории + блок typewriter/goals/дневника на 20 циклов + review_requested.json.
typewriter — не чаще раза в 5 циклов; goal_done(num, proof_path) требует файл в
workspace/ (>= 100 байт, изменён после старта цели).

Отладка: MONKEY_FORCE_IDLE_CYCLES=N — первые N циклов слать запрос без tools
(провокация idle).

Запуск:  python -m core.agent [--cycles N]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import requests

import config
from core import activity, console, context7, goals, sandbox, tools, web

ERROR_PREFIX = tools.ERROR_PREFIX
LOGGER_NAME = "monkey"

BOOTSTRAP_MESSAGE = (
    "прочитай goals.md, выбери одну цель, сделай один шаг. "
    "Если пусто — придумай цель."
)

# --- idle (цикл без tool_calls): текст не кладём в историю, жмём нуджами ---
IDLE_HARD_NUDGE = (
    "СТОП. Ты написала текст без инструмента — это не работа. "
    "Ты — Обезьяна, ты работаешь ТОЛЬКО через инструменты. "
    "Вызови ОДИН инструмент прямо сейчас. Пример: "
    "read_file(path='state/goals.md') Никаких текстов. Один вызов."
)
IDLE_EMERGENCY_NUDGE = (
    "Аварийный режим. История очищена — ты застряла в текстовом режиме. "
    "Сделай ОДИН шаг. Начни с read_file('state/goals.md')."
)
IDLE_SOFT_RESET_AT = 3           # idle подряд → архив истории + аварийный нудж
IDLE_HARD_RESET_AT = 5           # idle подряд → полный сброс истории до bootstrap
IDLE_ARCHIVE_MESSAGES = 15       # сколько последних сообщений архивировать при idle#3

# --- шаг 5: анти-застревание ---
FINAL_RULE = (
    "ПРАВИЛО: каждый цикл вызывай ровно ОДИН инструмент. Текстовый ответ без инструмента = "
    "сломанный цикл. Работа = результат в workspace/: write_file в workspace/ по текущей цели. "
    "Не знаешь что делать — read_file('state/goals.md') и сразу write_file в workspace/. "
    "Когда файл по текущей цели готов и >= 100 байт в workspace/ — сразу вызови "
    "goal_done(num, proof_path='workspace/...'). Не оставляй готовую цель открытой. "
    "Если хочешь добавить себе новый инструмент — допиши функцию в core/tools.py "
    "(или core/agent.py), зарегистрируй её в TOOL_REGISTRY (имя + схема + описание) "
    "и вызови request_evolution('причина'). Страж проверит тесты и подменит версию. "
    "state/goals.md напрямую не редактируй (write_file/edit_file запрещены) — только "
    "add_goal / goal_done / goal_block / goal_unblock. write_file перезаписывает файл целиком — "
    "если файл уже существует и ты не дописываешь (append=True), сначала read_file и убедись, "
    "что не стираешь уже написанные функции. "
    "Если три раза подряд пишешь одно и то же в typewriter/diary/file — остановись, смени тему "
    "или закрой цель через goal_done / goal_block. Повтор одной и той же фразы — признак залипания. "
    "После write_file для .py файла — обязательно вызови run_python: например, "
    "run_python('import fetch_rss') или run_python('exec(open(\"fetch_rss.py\").read())'). "
    "Битый .py write_file не сохраняет (SyntaxError). Если run_python вернул ошибку — "
    "почини файл и запусти снова."
)
TYPEWRITER_HINT = (
    "typewriter.md: после осмысленного шага добавь строку через typewriter(text) — "
    "коротко, от первого лица (не чаще раза в 5 циклов)."
)
SWITCH_BLOCK = (
    "Стоп. Ты 3 раза пыталась сделать {key} и не вышла. Это тупик, НЕ повторяй подход. "
    "Открой goals.md, выбери ДРУГУЮ цель (не {key}), сделай ОДИН шаг. Напиши в typewriter "
    "строку: '[время] бросила {key}, взяла <новая>'."
)
NUDGE_EVERY_MESSAGE = (
    "10 циклов прошло. Если есть что записать — write_diary. "
    "Обнови goals.md если нужно. Затем продолжай."
)
STUCK_HINT_MESSAGE = (
    "Ты не меняла файлы 20 минут. Возьми новую цель из goals.md, сделай ОДИН шаг "
    "(измени файл или вызови инструмент который что-то меняет)."
)
FAIL_TEXT_MARKERS = ("не получилось", "не удалось", "не смогла")
FAIL_HOUR_MESSAGES: dict[int, str] = {
    config.FAIL_PER_HOUR_5: (
        "Ты в петле (5+ провалов/час). Брось текущую цель, write_diary что не вышло, начни новую."
    ),
    config.FAIL_PER_HOUR_10: (
        "10+ провалов/час. Запиши разбор в diary: почему не выходит."
    ),
}

# --- анти-busywork: циклы подряд без содержательных действий ---
# Содержательное действие = write_file/edit_file/delete_file в workspace/ (не state/, не core/)
# либо searxng_search / fetch_url / use_context7 / request_evolution. Всё остальное
# (typewriter, goals, diary, read_file, list_files) работой по существу не считается.
SUBSTANTIVE_FILE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})
SUBSTANTIVE_OTHER_TOOLS = frozenset({"searxng_search", "fetch_url", "use_context7", "request_evolution"})
SUBSTANTIVE_PREFIX = "workspace/"
BUSY_WARN_AT = 15                 # сообщение агенту в историю
BUSY_RESET_AT = 30                # архив последних 20 сообщений + аварийное сообщение
BUSY_BLOCK_AT = 50                # полный сброс истории + блок инструментов + review_requested
BUSY_ARCHIVE_MESSAGES = 20
BUSY_BLOCK_CYCLES = 20            # на сколько циклов блокировать typewriter/goals/дневник
BUSY_BLOCKED_TOOLS = frozenset({"write_diary", "typewriter", "add_goal", "goal_done", "goal_block"})
BUSY_15_MESSAGE = (
    "Ты 15 циклов пишешь в typewriter и goals, но НЕ делаешь ничего по существу. STOP. "
    "Открой state/goals.md, прочитай текущую цель. Первый следующий вызов — write_file в "
    "workspace/ (не state/) ИЛИ searxng_search ИЛИ use_context7. typewriter и goals в этом "
    "цикле ЗАПРЕЩЕНЫ. Если ты застрял на одной теме — возможно, тебе не хватает "
    "инструмента. Попробуй request_evolution('что добавить и зачем')."
)
BUSY_30_MESSAGE = (
    "Аварийный режим: 30 циклов пустой работы. История очищена. Один шаг: "
    "read_file('state/goals.md'), потом сразу write_file в workspace/ по цели."
)
BUSY_BLOCKED_MSG = "заблокировано: 50 циклов пустой работы, делай что-то в workspace/"
TYPEWRITER_MIN_CYCLES = 5         # минимум циклов между вызовами typewriter
TYPEWRITER_THROTTLE_MSG = "typewriter: подожди 5 циклов, пиши в workspace/ вместо этого"

# --- отладка: MONKEY_FORCE_IDLE_CYCLES=N — первые N циклов слать запрос БЕЗ tools ---

MAX_404_RETRIES = 2              # сколько раз за цикл пробуем, если модель не скачана (404)
MAX_EXCEPTION_STREAK = 3         # столько исключений подряд — выходим с кодом 1
OLLAMA_DEAD_LIMIT = 3            # столько ошибок запроса к Ollama подряд — watchdog, выход с кодом 42
OLLAMA_DEAD_EXIT_CODE = 42       # магический код «ollama dead» — guardian.py ловит его отдельно
BACKOFF_IDLE_AFTER = 3           # столько циклов подряд без tool_calls — начинаем backoff
ARCHIVIST_NUM_CTX = 8192
ARCHIVIST_INPUT_CHARS = 12_000   # сколько JSON истории отдаём архивариусу
ARCHIVIST_COMPRESS_PROMPT = (
    "Ты — архивариус. Сожми историю работы агента в 5-10 строк на русском: "
    "что было сделано, что получилось, что осталось. Верни только текст сводки."
)

logger = logging.getLogger(LOGGER_NAME)


# --- время и прочие мелочи ---

def _now() -> _dt.datetime:
    return _dt.datetime.now()


def _now_iso() -> str:
    """ISO-время с точностью до секунды (для memory.json / evolve_requested.json)."""
    return _now().isoformat(timespec="seconds")


def _err(msg: str) -> str:
    return f"{ERROR_PREFIX}{msg}"


def setup_logging() -> None:
    """logging → logs/errors.log (append), формат с датой и уровнем."""
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger(LOGGER_NAME)
    root_logger.setLevel(logging.INFO)
    if not any(isinstance(h, logging.FileHandler) for h in root_logger.handlers):
        handler = logging.FileHandler(config.ERRORS_LOG_FILE, mode="a", encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        ))
        root_logger.addHandler(handler)


def _atomic_write_text(target: Path, text: str) -> None:
    """Атомарная запись: временный файл рядом + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_text_safe(path: Path) -> str:
    """Текст файла или пустая строка, если файла нет / не читается."""
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# --- инструменты: схемы (OpenAI-формат для Ollama /api/chat → tools) ---

TOOL_PARAMS: dict[str, dict] = {
    "read_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "путь к файлу (относительно проекта / workspace / state)"},
            "start_line": {"type": "integer", "description": "с какой строки читать (по умолчанию 1)"},
            "max_lines": {"type": "integer", "description": "сколько строк прочитать (по умолчанию 400)"},
        },
        "required": ["path"],
    },
    "write_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "путь к файлу"},
            "content": {"type": "string", "description": "полный текст файла"},
            "append": {"type": "boolean", "description": "true — дописать в конец, иначе перезаписать"},
        },
        "required": ["path", "content"],
    },
    "edit_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "путь к существующему файлу"},
            "old_text": {"type": "string", "description": "точный фрагмент, который надо заменить"},
            "new_text": {"type": "string", "description": "на что заменить"},
            "replace_all": {"type": "boolean", "description": "true — заменить все вхождения"},
        },
        "required": ["path", "old_text", "new_text"],
    },
    "delete_file": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "путь к файлу"},
        },
        "required": ["path"],
    },
    "list_files": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "папка (по умолчанию корень проекта)"},
        },
        "required": [],
    },
    "create_directory": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "путь к новой папке"},
        },
        "required": ["path"],
    },
    "run_python": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python-код для запуска в workspace/"},
            "timeout": {
                "type": "integer",
                "description": "лимит секунд (по умолчанию 15, максимум 60)",
            },
        },
        "required": ["code"],
    },
    "searxng_search": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "поисковый запрос"},
        },
        "required": ["query"],
    },
    "fetch_url": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "http/https ссылка с домена из allowlist"},
        },
        "required": ["url"],
    },
    "use_context7": {
        "type": "object",
        "properties": {
            "library": {"type": "string", "description": "имя библиотеки (например fastapi) или /org/project"},
            "question": {"type": "string", "description": "что именно нужно из документации"},
        },
        "required": ["library"],
    },
    "request_evolution": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "зачем нужна новая версия себя"},
        },
        "required": ["reason"],
    },
    "add_goal": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "текст новой цели"}},
        "required": ["text"],
    },
    "goal_done": {
        "type": "object",
        "properties": {
            "num": {"type": "integer", "description": "номер цели, например 1"},
            "proof_path": {
                "type": "string",
                "description": "путь к файлу-результату в workspace/ (не state/), например notes/rss.md",
            },
        },
        "required": ["num", "proof_path"],
    },
    "goal_block": {
        "type": "object",
        "properties": {
            "num": {"type": "integer", "description": "номер цели"},
            "reason": {"type": "string", "description": "почему цель заблокирована"},
        },
        "required": ["num"],
    },
    "goal_unblock": {
        "type": "object",
        "properties": {"num": {"type": "integer", "description": "номер цели"}},
        "required": ["num"],
    },
    "write_diary": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "запись в дневник за сегодня"}},
        "required": ["text"],
    },
    "typewriter": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "короткая строка в typewriter.md"}},
        "required": ["text"],
    },
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    "read_file": "Прочитать текстовый файл (частями по start_line/max_lines).",
    "write_file": "Записать файл целиком или дописать в конец (append=true).",
    "edit_file": "Заменить фрагмент old_text на new_text в существующем файле.",
    "delete_file": "Удалить файл.",
    "list_files": "Показать содержимое папки рекурсивно.",
    "create_directory": "Создать папку (вместе с родителями).",
    "run_python": (
        "Запустить Python-код в workspace/ (песочница: cwd=workspace, PYTHONPATH=workspace:"
        "workspace/tools, timeout 15с, вывод до 4000 символов). Используй после write_file "
        "для .py файлов: run_python('import fetch_rss; print(fetch_rss.parse_feed(xml))'). "
        "SyntaxError/NameError в ответе — почини файл и запусти снова."
    ),
    "searxng_search": "Поиск в интернете через локальный SearXNG.",
    "fetch_url": "Скачать страницу из allowlist (http/https), вернуть краткое содержание и путь к файлу.",
    "use_context7": "Документация библиотеки через Context7 — актуальные примеры кода.",
    "request_evolution": "Попросить стража выпустить новую версию себя (после правок в core/).",
    "add_goal": "Добавить новую цель в state/goals.md (получит следующий номер).",
    "goal_done": ("Пометить цель выполненной. proof_path = путь в workspace/ (не state/) с результатом "
                  "работы по цели. Без файла цель не закрывается."),
    "goal_block": "Заблокировать цель ([⏸] #N) с причиной.",
    "goal_unblock": "Разблокировать цель ([ ] #N).",
    "write_diary": "Добавить запись в дневник за сегодня (state/diary/YYYY-MM-DD.md).",
    "typewriter": "Добавить строку в workspace/typewriter.md (коротко, от первого лица).",
}

# Короткие строки для системного промпта (одна строка на инструмент).
TOOL_BRIEF_LINES: tuple[str, ...] = (
    "- read_file(path, start_line?, max_lines?) — прочитать файл",
    "- write_file(path, content, append?) — записать файл или дописать",
    "- edit_file(path, old_text, new_text, replace_all?) — заменить фрагмент",
    "- delete_file(path) — удалить файл",
    '- list_files(path=".") — список файлов',
    "- create_directory(path) — создать папку",
    "- run_python(code, timeout?) — запустить Python-код в workspace/ (песочница, timeout 15с)",
    "- searxng_search(query) — поиск в интернете (SearXNG)",
    "- fetch_url(url) — скачать страницу из allowlist и получить краткое содержание",
    '- use_context7(library, question="") — документация библиотеки (Context7)',
    "- request_evolution(reason) — попросить стража о новой версии себя",
    "- add_goal(text) — добавить цель в goals.md",
    "- goal_done(num, proof_path) — отметить цель выполненной (proof_path — файл с результатом в workspace/)",
    "- goal_block(num, reason) — заблокировать цель",
    "- goal_unblock(num) — разблокировать цель",
    "- write_diary(text) — запись в дневник за сегодня",
    "- typewriter(text) — строка в workspace/typewriter.md",
)

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": TOOL_DESCRIPTIONS[name],
            "parameters": TOOL_PARAMS[name],
        },
    }
    for name in TOOL_PARAMS
]


# --- request_evolution (запрос к стражу) + канал feedback от стража ---

def _consume_evolve_feedback() -> str:
    """Прочитать и удалить state/evolve_feedback.txt (сообщение стража агенту).

    Страж пишет туда причину отклонения эволюции (например, no changes in core/).
    Текст подставляется в историю как system-сообщение в начале следующего цикла.
    """
    path = config.EVOLVE_FEEDBACK_FILE
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return text


def request_evolution(reason: str) -> str:
    """Попросить стража выпустить новую версию core/ (после правок в core/).

    LOCK (v4): пока state/evolve_in_progress существует (первый запрос уже
    принят в работу), повторные вызовы отклоняются — агент не спамит запросами,
    пока страж не прогнал тесты. Страж снимает lock в finally после обработки
    (accept / rollback / no_changes).
    """
    lock = config.EVOLVE_IN_PROGRESS_FILE
    try:
        if lock.exists():
            return _err("эволюция уже идёт, жди стража — не вызывай повторно")
        payload = {"reason": str(reason or "").strip(), "date": _now_iso()}
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("", encoding="utf-8")
        try:
            _atomic_write_text(
                config.EVOLVE_REQUEST_FILE,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            )
        except Exception:
            lock.unlink(missing_ok=True)
            raise
        return "ok: эволюция запрошена, жди стража"
    except Exception as exc:
        return _err(f"request_evolution: {type(exc).__name__}: {exc}")


def write_diary(text: str) -> str:
    """Дописать запись в state/diary/YYYY-MM-DD.md: '## YYYY-MM-DD HH:MM\\n\\n<text>\\n\\n'."""
    try:
        body = str(text or "").strip()
        if not body:
            return _err("write_diary: пустой текст")
        now = _now()
        target = config.DIARY_DIR / f"{now.strftime('%Y-%m-%d')}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        entry = f"## {now.strftime('%Y-%m-%d %H:%M')}\n\n{body}\n\n"
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(entry)
        activity.diary(f"diary/{target.name}")
        return f"ok: diary {target.name} (+{len(entry)} симв.)"
    except Exception as exc:
        return _err(f"write_diary: {type(exc).__name__}: {exc}")


def typewriter(text: str) -> str:
    """Дописать строку в workspace/typewriter.md: '[YYYY-MM-DD HH:MM] <text>'."""
    try:
        body = " ".join(str(text or "").split())
        if not body:
            return _err("typewriter: пустой текст")
        line = f"[{_now().strftime('%Y-%m-%d %H:%M')}] {body}"
        if not line.endswith("\n"):
            line += "\n"
        return tools.write_file(str(config.TYPEWRITER_FILE), line, append=True)
    except Exception as exc:
        return _err(f"typewriter: {type(exc).__name__}: {exc}")


TOOL_REGISTRY: dict[str, Callable[..., str]] = {
    "read_file": tools.read_file,
    "write_file": tools.write_file,
    "edit_file": tools.edit_file,
    "delete_file": tools.delete_file,
    "list_files": tools.list_files,
    "create_directory": tools.create_directory,
    "run_python": sandbox.run_python_tool,
    "searxng_search": web.searxng_search,
    "fetch_url": web.fetch_url,
    "use_context7": context7.use_context7,
    "request_evolution": request_evolution,
    "add_goal": goals.add_goal,
    "goal_done": goals.mark_done,
    "goal_block": goals.mark_blocked,
    "goal_unblock": goals.mark_unblocked,
    "write_diary": write_diary,
    "typewriter": typewriter,
}

# --- системный промпт (собирается заново перед каждым запросом) ---

def _current_version() -> str:
    """Текущая версия из versions/current.txt (или 'none', если файла нет)."""
    text = _read_text_safe(config.CURRENT_VERSION_FILE).strip()
    return text or "none"


def _goals_excerpt() -> str:
    """Первые GOALS_PROMPT_LINES строк state/goals.md."""
    text = _read_text_safe(config.GOALS_FILE)
    if not text.strip():
        return ""
    lines = text.splitlines()[: config.GOALS_PROMPT_LINES]
    return "\n".join(lines).strip()


def _last_diary_excerpt() -> str:
    """Хвост последней записи state/diary/*.md (DIARY_LAST_ENTRY_CHARS символов)."""
    try:
        files = sorted(config.DIARY_DIR.glob("*.md"))
    except OSError:
        return ""
    if not files:
        return ""
    text = _read_text_safe(files[-1]).strip()
    if not text:
        return ""
    return f"({files[-1].name})\n{text[-config.DIARY_LAST_ENTRY_CHARS:]}"


def _errors_excerpt() -> str:
    """Последние ERRORS_PROMPT_LINES строк logs/errors.log."""
    text = _read_text_safe(config.ERRORS_LOG_FILE)
    if not text.strip():
        return ""
    lines = text.splitlines()[-config.ERRORS_PROMPT_LINES:]
    return "\n".join(lines).strip()


def _banner_rows() -> list[str]:
    """Строки баннера при старте: модель, версия, workspace (файлы) и цели."""
    files_n = 0
    try:
        for path in config.WORKSPACE_DIR.rglob("*"):
            if path.is_file() and ".git" not in path.parts and "__pycache__" not in path.parts:
                files_n += 1
    except OSError:
        pass
    try:
        goals_n = len(goals.parse_goals())
    except Exception:
        goals_n = 0
    return [
        f"model: {config.MODEL}",
        f"version: {_current_version()}",
        f"workspace: {files_n} files, {goals_n} goals",
    ]


def build_system_prompt(memory: dict | None = None, state: "AgentState | None" = None) -> str:
    """Собрать системный промпт. Вызывать перед КАЖДЫМ запросом — время должно быть свежим."""
    if memory is None:
        memory = load_memory()
    parts: list[str] = []
    parts.append(f"Текущее системное время: {_now().strftime('%Y-%m-%d %H:%M:%S')}")
    parts.append(
        "Ты — Обезьяна, автономный агент, печатающая на машинке. Ты живёшь в папке проекта "
        f"{config.BASE_DIR.name}/: сама решаешь, что делать, сама правишь свои файлы в core/ "
        "и просишь стража выпустить новую версию (request_evolution).\n"
        "Правила: каждый цикл — хотя бы один вызов инструмента; просто текст без tool_calls "
        "делом не считается. Пиши по-русски и кратко. Не трогай защищённые файлы "
        "(guardian.py, config.py, guardian/, versions/, logs/) — их менять нельзя.\n"
        "Файлы состояния: state/goals.md (цели), state/diary/ (дневник), state/memory.json (память), "
        "workspace/typewriter.md (машинка)."
    )
    parts.append("Инструменты (вызывай через tool_calls):\n" + "\n".join(TOOL_BRIEF_LINES))
    parts.append(f"Версия: {_current_version()}")
    summary = str((memory or {}).get("summary") or "").strip()
    if summary:
        parts.append("Память (сводка):\n" + summary)
    goals_text = _goals_excerpt()
    if goals_text:
        parts.append("Цели (state/goals.md):\n" + goals_text)
    parts.append(goals.goal_prompt_line())
    diary = _last_diary_excerpt()
    if diary:
        parts.append("Последняя запись дневника:\n" + diary)
    errors = _errors_excerpt()
    if errors:
        parts.append("Последние ошибки (logs/errors.log):\n" + errors)
    parts.append(TYPEWRITER_HINT)
    if state is not None and state.switch_block:
        parts.append(state.switch_block)
    parts.append(FINAL_RULE)
    return "\n\n".join(parts)


# --- память (state/memory.json): {"summary": "", "history": [...], "updated": ISO} ---

def _empty_memory() -> dict:
    return {"summary": "", "history": [], "updated": _now_iso()}


def load_memory() -> dict:
    """Прочитать state/memory.json или вернуть пустую структуру."""
    empty = _empty_memory()
    try:
        if not config.MEMORY_FILE.is_file():
            return empty
        data = json.loads(config.MEMORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("memory.json не прочитан (%s) — начинаю с пустой памяти", exc)
        return empty
    if not isinstance(data, dict):
        return empty
    out = _empty_memory()
    out["summary"] = str(data.get("summary") or "")
    history = data.get("history")
    out["history"] = history if isinstance(history, list) else []
    out["updated"] = str(data.get("updated") or out["updated"])
    return out


def save_memory(memory: dict) -> None:
    """Атомарно записать state/memory.json (tmp + os.replace)."""
    memory["updated"] = _now_iso()
    _atomic_write_text(
        config.MEMORY_FILE,
        json.dumps(memory, ensure_ascii=False, indent=2) + "\n",
    )

# --- HTTP к Ollama ---

def _ollama_chat(messages: list[dict], tools_schema: list[dict] | None, *,
                 model: str | None = None, options: dict | None = None,
                 timeout: float | None = None) -> tuple[str, dict]:
    """POST /api/chat (stream=false, trust_env=False — без системных прокси).

    Возвращает (статус, данные):
      "ok"        — data = JSON ответа Ollama;
      "404"       — модель не скачана;
      "400_tools" — модель не поддерживает tools;
      "error"     — сеть / таймаут / прочий HTTP.
    """
    session = requests.Session()
    session.trust_env = False
    payload: dict[str, Any] = {
        "model": model or config.MODEL,
        "messages": messages,
        "stream": False,
        "options": dict(options if options is not None else config.OLLAMA_OPTIONS),
    }
    if tools_schema:
        payload["tools"] = tools_schema
    url = config.OLLAMA_URL.rstrip("/") + "/api/chat"
    try:
        resp = session.post(url, json=payload, timeout=timeout or config.OLLAMA_TIMEOUT_SEC)
    except Exception as exc:
        return "error", {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        session.close()
    text = resp.text or ""
    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            return "error", {"error": f"невалидный JSON от ollama: {text[:200]}"}
        if not isinstance(data, dict):
            return "error", {"error": "ollama вернула не объект JSON"}
        return "ok", data
    if resp.status_code == 404:
        return "404", {"error": text[:300]}
    if resp.status_code == 400 and "does not support tools" in text.lower():
        return "400_tools", {"error": text[:300]}
    return "error", {"error": f"HTTP {resp.status_code}: {text[:300]}"}


# --- архивариус: сжатие истории ---

def _archivist_summarize(prev_summary: str, old_messages: list) -> str | None:
    """Сводка старой истории через модель-архивариуса (без tools). None — не вышло."""
    try:
        blob = json.dumps(old_messages, ensure_ascii=False)
    except (TypeError, ValueError):
        blob = str(old_messages)
    if len(blob) > ARCHIVIST_INPUT_CHARS:
        blob = blob[:ARCHIVIST_INPUT_CHARS] + "…[обрезано]"
    messages = [
        {"role": "system", "content": ARCHIVIST_COMPRESS_PROMPT},
        {"role": "user", "content": (
            f"Прежняя сводка:\n{prev_summary or '(пусто)'}\n\n"
            f"Сообщения (JSON):\n{blob}"
        )},
    ]
    status, data = _ollama_chat(
        messages, None,
        model=config.ARCHIVIST_MODEL,
        options={"temperature": 0.2, "num_ctx": ARCHIVIST_NUM_CTX},
    )
    if status != "ok":
        logger.error("архивариус недоступен: %s", data.get("error"))
        return None
    msg = data.get("message")
    text = str(msg.get("content") or "").strip() if isinstance(msg, dict) else ""
    return text or None


def maybe_compress_history(memory: dict) -> None:
    """Если история длиннее MEMORY_COMPRESS_EVERY — архивировать старое и сжать в summary."""
    history = memory.get("history") or []
    if len(history) <= config.MEMORY_COMPRESS_EVERY:
        return
    keep = max(0, int(config.MEMORY_RECENT_KEEP))
    cut = len(history) - keep if keep else len(history)
    old, recent = history[:cut], history[cut:]
    ts = _now().strftime("%Y%m%d_%H%M%S")
    try:
        _atomic_write_text(
            config.ARCHIVE_DIR / f"messages_{ts}.json",
            json.dumps(old, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError as exc:
        logger.error("архив сообщений не записан: %s", exc)
    summary = _archivist_summarize(str(memory.get("summary") or ""), old)
    if summary is None:
        logger.error("сжатие истории без сводки: оставлены последние %s сообщений", keep)
        memory["history"] = recent
        return
    memory["summary"] = summary
    memory["history"] = recent
    console.line(f"история сжата архивариусом: {len(old)} сообщений → сводка {len(summary)} симв.", "dim")

# --- repeat guard (простой; полноценный анти-затык — в шаге 5) ---

WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete_file", "create_directory"})
# Чтение идемпотентно и безопасно: repeat guard его не блокирует (нуджи сами зовут read_file(goals.md))
READ_ONLY_TOOLS = frozenset({"read_file", "list_files"})

# --- анти-петля write_file (v2): 5+ записей в один path за последние 10 циклов ---
ANTI_LOOP_WRITES = 5               # столько попыток записи в один path за окно — блок
ANTI_LOOP_WINDOW_CYCLES = 10       # скользящее окно в циклах
ANTI_LOOP_MESSAGE = (
    "Ты переписываешь {path} {limit}+ раз за последние {window} циклов — закрой текущую "
    "цель через goal_done/goal_block и смени тему."
)
ANTI_LOOP_ACTIVITY = "anti-loop: {limit}+ writes to {path}"

# --- топик-сатурация add_goal (v3): 5+ целей подряд про одну тему ---
TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "RSS": ("rss", "feedparser"),
    "XML": ("xml", "elementtree", "xml.etree"),
    "CoAP": ("coap",),
    "MQTT": ("mqtt",),
    "WebSocket": ("websocket", "websockets"),
    "JSON": ("json", "jq"),
    "HTTP": ("http", "rest", "api"),
}
TOPIC_WINDOW = 5                  # столько последних успешных add_goal смотрим
TOPIC_SATURATION_MESSAGE = (
    "add_goal: {limit}+ целей подряд про {topic}. Это залипание. Либо закрой текущие цели "
    "через goal_block с причиной 'залип в теме', либо вызови request_evolution"
    "('нужен инструмент для чего-то другого') — страж может добавить новое."
)
TOPIC_SATURATION_ACTIVITY = "anti-loop: topic saturation {topic}"

# --- нудж после 3 goal_block подряд (v3) ---
GOAL_BLOCK_STREAK_LIMIT = 3
GOAL_BLOCK_STREAK_MESSAGE = (
    "Ты заблокировал 3 цели подряд. Возможно, тебе нужен другой подход. Смени тему "
    "(search/conspect про другое) или вызови request_evolution('нужен инструмент для ...')."
)


def _signature(name: str, args: dict) -> str:
    """Подпись вызова: имя + JSON аргументов (ключи отсортированы)."""
    try:
        payload = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload = str(args)
    return f"{name}|{payload}"


class RepeatGuard:
    """Скользящее окно последних REPEAT_GUARD_WINDOW подписей вызовов.

    Если подпись встречается REPEAT_GUARD_LIMIT раз (или серия одинаковых вызовов
    дошла до лимита) — вызов не выполняется. Серия сбрасывается при смене
    инструмента или успешной записи.
    """

    def __init__(self) -> None:
        self.window: list[str] = []
        self.last_tool: str = ""
        self.streak_sig: str = ""
        self.streak: int = 0

    def check(self, name: str, args: dict) -> tuple[bool, str]:
        """Разрешён ли вызов: (True, "") или (False, сообщение для агента)."""
        if name in READ_ONLY_TOOLS:
            return True, ""
        sig = _signature(name, args)
        seen = self.window.count(sig)
        if self.streak_sig == sig:
            seen = max(seen, self.streak)
        if seen >= config.REPEAT_GUARD_LIMIT:
            return False, f"repeat guard: этот вызов уже был {seen} раз — попробуй другое"
        return True, ""

    def note(self, name: str, args: dict, result: str) -> None:
        """Запомнить выполненный вызов (вызывать ПОСЛЕ выполнения)."""
        if name in READ_ONLY_TOOLS:
            return
        sig = _signature(name, args)
        self.window.append(sig)
        if len(self.window) > config.REPEAT_GUARD_WINDOW:
            self.window = self.window[-config.REPEAT_GUARD_WINDOW:]
        ok_write = name in WRITE_TOOLS and not str(result).startswith(ERROR_PREFIX)
        if ok_write or name != self.last_tool or sig != self.streak_sig:
            self.streak_sig = sig
            self.streak = 1
        else:
            self.streak += 1
        self.last_tool = name


# --- состояние запуска и анти-застревание (шаг 5) ---

class AgentState:
    """Изменяемое состояние одного запуска: idle-счётчик, провалы, подсказки.

    В memory.json не пишется: рестарт агента (стражем) обнуляет всё это.
    """

    def __init__(self) -> None:
        self.consecutive_idle: int = 0                 # циклов без tool_calls подряд
        self.fail_target: dict[str, int] = {}          # key -> провалов подряд
        self.fail_hour: list[float] = []               # метки времени провалов (окно час)
        self.fail_hour_notified: dict[int, float] = {}  # порог -> когда уже срабатывал
        self.switch_block: str | None = None           # блок в промпт на 1 цикл
        self.last_write_at: float = time.time()        # последняя успешная запись в файлы
        self.stuck_hint_at: float | None = None        # когда подсказывали про 20 минут
        self.cycles_since_nudge: int = 0               # циклов с tool_calls с прошлого нуджа
        self.review_pause_left: int = 0                # циклов паузы после review_requested
        self.busy_cycles: int = 0                      # циклов подряд без содержательных действий
        self.busy_block_left: int = 0                  # сколько ещё циклов заблокированы typewriter/goals/дневник
        self.last_typewriter_cycle: int | None = None  # цикл последнего успешного typewriter
        self.consecutive_ollama_failures: int = 0      # запросов к Ollama с ошибкой подряд (watchdog → exit 42)
        self.write_cycle_paths: list[tuple[int, str]] = []  # (цикл, путь) — анти-петля write_file
        self.add_goal_topics: list[str | None] = []    # темы последних успешных add_goal (окно TOPIC_WINDOW)
        self.goal_block_streak: int = 0                # успешных goal_block подряд (нудж на 3)


def _force_idle_cycles() -> int:
    """Отладка idle: MONKEY_FORCE_IDLE_CYCLES=N — первые N циклов слать запрос БЕЗ tools."""
    try:
        return max(0, int(os.environ.get("MONKEY_FORCE_IDLE_CYCLES", "0")))
    except ValueError:
        return 0


def _goal_key() -> str | None:
    """Ключ текущей цели 'goal#N' (первая открытая) или None."""
    try:
        goal = goals.pick_next_goal()
    except Exception:
        return None
    return f"goal#{goal['num']}" if goal else None


def _file_key(args: dict) -> str:
    """Ключ провала для файловых инструментов: путь из аргументов."""
    raw = str(args.get("path") or "").strip().replace("\\", "/").lower()
    return f"file:{raw}" if raw else "file:?"


def _failure_keys(name: str, args: dict) -> list[str]:
    """Ключи провала: путь файла (write/edit/delete) или имя инструмента + 'goal#N'."""
    base = _file_key(args) if name in ("write_file", "edit_file", "delete_file") else name
    keys = [base]
    goal_key = _goal_key()
    if goal_key and goal_key not in keys:
        keys.append(goal_key)
    return keys


def _note_failure(state: AgentState, keys: list[str]) -> None:
    """Учесть провал: +1 к каждому ключу и метка времени в окно fail_hour."""
    for key in keys:
        state.fail_target[key] = state.fail_target.get(key, 0) + 1
    state.fail_hour.append(time.time())


def _write_path_key(args: dict) -> str:
    """Канонический путь write_file для анти-петли: 'workspace/...' от корня проекта."""
    raw = str(args.get("path") or "").strip()
    if not raw:
        return "?"
    try:
        return tools.resolve_write_rel(raw).replace("\\", "/").lower()
    except Exception:
        return raw.replace("\\", "/").lower()


def _prune_write_cycles(state: AgentState, cycle_no: int) -> None:
    """Выбросить из окна анти-петли записи старше ANTI_LOOP_WINDOW_CYCLES циклов."""
    floor = cycle_no - ANTI_LOOP_WINDOW_CYCLES
    state.write_cycle_paths = [
        (c, p) for (c, p) in state.write_cycle_paths if floor < c <= cycle_no
    ]


def _anti_loop_check(name: str, args: dict, state: AgentState, cycle_no: int) -> tuple[bool, str]:
    """Анти-петля: 5-я запись write_file в тот же path за 10 циклов блокируется.

    (True, сообщение ERROR) — вызов не выполнять. Счётчик скользящий по циклам:
    10 циклов без записи в path — он «забывается».
    """
    if name != "write_file":
        return False, ""
    _prune_write_cycles(state, cycle_no)
    rel = _write_path_key(args)
    prior = sum(1 for (_, p) in state.write_cycle_paths if p == rel)
    if prior + 1 >= ANTI_LOOP_WRITES:
        msg = ANTI_LOOP_MESSAGE.format(path=rel, limit=ANTI_LOOP_WRITES,
                                       window=ANTI_LOOP_WINDOW_CYCLES)
        return True, _err(msg)
    return False, ""


def _note_write_cycle(name: str, args: dict, state: AgentState, cycle_no: int) -> None:
    """Запомнить успешную запись write_file для анти-петли."""
    if name != "write_file":
        return
    _prune_write_cycles(state, cycle_no)
    state.write_cycle_paths.append((cycle_no, _write_path_key(args)))


def _extract_topic(text: Any) -> str | None:
    """Тема цели по ключевым словам (первая совпавшая тема из TOPIC_KEYWORDS) или None."""
    if not isinstance(text, str) or not text.strip():
        return None
    lowered = text.lower()
    for topic, keywords in TOPIC_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            return topic
    return None


def _topic_saturation_check(name: str, args: dict, state: AgentState) -> tuple[bool, str, str | None]:
    """Топик-сатурация add_goal: блок, если все последние TOPIC_WINDOW целей про ту же тему.

    (True, сообщение ERROR, тема) — вызов не выполнять. Тема из текста args["text"].
    """
    if name != "add_goal":
        return False, "", None
    topic = _extract_topic(args.get("text"))
    if topic is None or len(state.add_goal_topics) < TOPIC_WINDOW:
        return False, "", None
    if all(t == topic for t in state.add_goal_topics[-TOPIC_WINDOW:]):
        msg = _err(TOPIC_SATURATION_MESSAGE.format(limit=TOPIC_WINDOW, topic=topic))
        return True, msg, topic
    return False, "", None


def _note_add_goal_topic(args: dict, state: AgentState) -> None:
    """Запомнить тему успешного add_goal в скользящем окне топик-сатурации."""
    state.add_goal_topics.append(_extract_topic(args.get("text")))
    if len(state.add_goal_topics) > TOPIC_WINDOW:
        del state.add_goal_topics[:-TOPIC_WINDOW]


def _prune_fail_hour(state: AgentState) -> int:
    """Выкинуть из окна провалы старше FAIL_WINDOW_SEC. Возвращает размер окна."""
    now = time.time()
    state.fail_hour = [t for t in state.fail_hour if now - t <= config.FAIL_WINDOW_SEC]
    return len(state.fail_hour)


def _archive_messages(messages: list, prefix: str) -> "Path | None":
    """Сохранить сообщения в state/archive/<prefix>_<время>.json."""
    ts = _now().strftime("%Y%m%d_%H%M%S")
    target = config.ARCHIVE_DIR / f"{prefix}_{ts}.json"
    try:
        _atomic_write_text(target, json.dumps(messages, ensure_ascii=False, indent=2) + "\n")
        return target
    except OSError as exc:
        logger.error("архив %s не записан: %s", target.name, exc)
        return None


def _write_review_request(reason: str) -> None:
    """Создать state/review_requested.json — просьба о разборе (15+ провалов/час)."""
    try:
        _atomic_write_text(
            config.REVIEW_REQUEST_FILE,
            json.dumps({"date": _now_iso(), "reason": reason}, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError as exc:
        logger.error("review_requested.json не записан: %s", exc)


def _ollama_dead(cycle_no: int, state: AgentState) -> None:
    """Watchdog: Ollama не ответила OLLAMA_DEAD_LIMIT раз подряд — review_requested.json и exit 42.

    Код 42 читает guardian.py: падением не считает, делает `ollama stop <модель>`,
    ждёт config.OLLAMA_RESTART_DELAY и перезапускает агента (3 таких выхода — стоп).
    """
    limit = state.consecutive_ollama_failures
    logger.error("ollama_watchdog: %s таймаута подряд, выхожу с кодом %s", limit, OLLAMA_DEAD_EXIT_CODE)
    console.error(f"ollama_watchdog: {limit} таймаута подряд, выхожу с кодом {OLLAMA_DEAD_EXIT_CODE}")
    activity.error(f"ollama_watchdog: {limit} таймаутов подряд (cycle {cycle_no}), exit {OLLAMA_DEAD_EXIT_CODE}")
    try:
        _atomic_write_text(
            config.REVIEW_REQUEST_FILE,
            json.dumps({"reason": "ollama dead", "at": _now_iso(), "consecutive": limit},
                       ensure_ascii=False, indent=2) + "\n",
        )
    except OSError as exc:
        logger.error("review_requested.json не записан: %s", exc)
    sys.exit(OLLAMA_DEAD_EXIT_CODE)


# --- разбор аргументов и выполнение вызова ---

def _parse_args(raw: Any) -> dict:
    """Аргументы tool_call: dict (или JSON-строка) → dict."""
    if isinstance(raw, dict):
        raw = json.dumps(raw, ensure_ascii=False)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _clip_result(text: str) -> str:
    """Обрезать результат инструмента до MAX_TOOL_RESULT_CHARS с пометкой."""
    if len(text) <= config.MAX_TOOL_RESULT_CHARS:
        return text
    return text[: config.MAX_TOOL_RESULT_CHARS] + "\n...[обрезано]"


def _execute_tool(name: str, args: dict) -> str:
    """Выполнить инструмент из реестра; лишние аргументы отбросить, ошибки — строкой."""
    func = TOOL_REGISTRY[name]
    schema = TOOL_PARAMS.get(name, {})
    props = schema.get("properties") or {}
    required = schema.get("required") or []
    missing = [key for key in required if key not in args or args[key] is None]
    if missing:
        return _err(f"{name}: не хватает аргументов {missing}")
    kwargs = {key: value for key, value in args.items() if key in props}
    try:
        result = func(**kwargs)
    except TypeError as exc:
        return _err(f"{name}: неверные аргументы: {exc}")
    except Exception as exc:
        return _err(f"{name}: {type(exc).__name__}: {exc}")
    return result if isinstance(result, str) else str(result)


def _short(text: Any, limit: int = 70) -> str:
    """Короткое однострочное представление значения для консоли."""
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _short_args(args: dict) -> str:
    """Аргументы вызова одной строкой для лога в stdout."""
    parts = [f"{key}={_short(value, 40)}" for key, value in args.items()]
    out = ", ".join(parts)
    return out if len(out) <= 160 else out[:159] + "…"


def _elapsed_ms(started: float) -> int:
    """Сколько миллисекунд прошло с started (time.perf_counter)."""
    return int(round((time.perf_counter() - started) * 1000))


def _strip_error(result: str) -> str:
    """Текст результата без префикса 'ERROR: '."""
    text = str(result or "")
    return text[len(ERROR_PREFIX):] if text.startswith(ERROR_PREFIX) else text


FILE_TOOLS = frozenset({"read_file", "write_file", "edit_file", "delete_file",
                        "list_files", "create_directory"})
WRITE_FILE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})


def _tool_target(name: str, args: dict) -> str:
    """Цель вызова для activity.jsonl и консоли: путь (файловые) или ключевой аргумент."""
    raw = args.get("path")
    if raw is not None and name in FILE_TOOLS:
        if name in ("read_file", "list_files"):
            return tools.resolve_read_rel(str(raw))
        return tools.resolve_write_rel(str(raw))
    for key in ("query", "url", "library", "text", "reason", "num"):
        if args.get(key) is not None:
            return _short(args.get(key), 80)
    return ""


# --- idle, switch, fail_hour, stuck, нудж (шаг 5) ---

def _handle_idle(cycle_no: int, memory: dict, state: AgentState, content: str) -> None:
    """Цикл без tool_calls: текст НЕ в историю, жёсткие нуджи, сбросы на 3 и 5."""
    history: list = memory.setdefault("history", [])
    state.consecutive_idle += 1
    idle_n = state.consecutive_idle
    logger.warning("idle#%s цикл %s: ответ без tool_calls (текст %s симв. отброшен)",
                   idle_n, cycle_no, len(content or ""))
    console.idle(idle_n)
    activity.idle(idle_n)
    if idle_n >= IDLE_HARD_RESET_AT:
        _archive_messages(list(history), f"idle{idle_n}")
        history.clear()
        state.consecutive_idle = 0
        logger.warning("idle#%s reset: история сброшена до bootstrap", idle_n)
        console.restart(f"idle#{idle_n} reset — полный сброс истории до bootstrap")
    elif idle_n == IDLE_SOFT_RESET_AT:
        _archive_messages(list(history)[-IDLE_ARCHIVE_MESSAGES:], f"idle{idle_n}")
        history.clear()
        history.append({"role": "user", "content": IDLE_EMERGENCY_NUDGE})
        # счётчик НЕ обнуляем: если idle продолжится (4, 5), на пятом будет полный сброс
        logger.warning("idle#%s reset: история очищена до аварийного нуджа", idle_n)
        console.restart(f"idle#{idle_n} reset — аварийный нудж")
    else:
        history.append({"role": "user", "content": IDLE_HARD_NUDGE})


def _check_switch(cycle_no: int, memory: dict, state: AgentState, keys: list[str]) -> None:
    """Если какой-то ключ набрал FAIL_SAME_TARGET_LIMIT провалов — смена темы."""
    triggered = [k for k in keys if state.fail_target.get(k, 0) >= config.FAIL_SAME_TARGET_LIMIT]
    if not triggered:
        return
    # конкретный ключ (файл/инструмент) важнее, чем goal#N
    triggered = sorted(dict.fromkeys(triggered), key=lambda k: k.startswith("goal#"))
    key = triggered[0]
    for k in triggered:
        state.fail_target[k] = 0
    history: list = memory.setdefault("history", [])
    _archive_messages(list(history)[-config.SWITCH_ARCHIVE_MESSAGES:], "switch")
    for k in triggered:
        if k.startswith("goal#"):
            goals.mark_blocked(k.split("#", 1)[1], "3 failed attempts")
    state.switch_block = SWITCH_BLOCK.format(key=key)
    state.consecutive_idle = 0
    next_key = _goal_key() or "нет цели"
    logger.warning("SWITCH %s → %s (цикл %s)", key, next_key, cycle_no)
    console.switch(key, next_key)
    activity.switch(key, next_key)


def _check_fail_hour(cycle_no: int, state: AgentState) -> list[str]:
    """Пороги провалов/час: 5 и 10 → сообщения агенту, 15 → review_requested.json + пауза."""
    count = _prune_fail_hour(state)
    now = time.time()
    out: list[str] = []
    for threshold, message in FAIL_HOUR_MESSAGES.items():
        if count < threshold:
            continue
        last = state.fail_hour_notified.get(threshold)
        if last is not None and now - last < config.FAIL_WINDOW_SEC:
            continue
        state.fail_hour_notified[threshold] = now
        out.append(message)
        logger.warning("fail_hour: %s провалов/час (порог %s, цикл %s)", count, threshold, cycle_no)
        console.line(f"fail_hour {count} ≥ {threshold} — сообщение агенту", "yellow")
    if count >= config.FAIL_PER_HOUR_15:
        last = state.fail_hour_notified.get(config.FAIL_PER_HOUR_15)
        if last is None or now - last >= config.FAIL_WINDOW_SEC:
            state.fail_hour_notified[config.FAIL_PER_HOUR_15] = now
            _write_review_request("15+ failures/hour")
            state.review_pause_left = config.REVIEW_PAUSE_CYCLES
            logger.warning("fail_hour: %s провалов/час → review_requested.json, пауза %s циклов",
                           count, config.REVIEW_PAUSE_CYCLES)
            console.line(f"fail_hour {count} ≥ {config.FAIL_PER_HOUR_15} — review_requested.json, "
                         f"пауза {config.REVIEW_PAUSE_CYCLES} циклов", "yellow")
    return out


def _check_stuck(cycle_no: int, state: AgentState) -> str | None:
    """20 минут без записи в файлы → одна подсказка за окно."""
    silent = time.time() - state.last_write_at
    if silent < config.NO_WRITE_HINT_MIN * 60:
        return None
    if state.stuck_hint_at is not None:
        return None
    state.stuck_hint_at = time.time()
    reason = f"нет записи {silent / 60.0:.0f} мин"
    logger.warning("stuck hint: файлы не менялись %.0f мин (цикл %s)", silent / 60.0, cycle_no)
    console.stuck(reason)
    activity.stuck(reason)
    return STUCK_HINT_MESSAGE


def _after_tools(cycle_no: int, memory: dict, state: AgentState, failed_keys: list[str]) -> None:
    """После tool_calls: switch по провалам, пороги fail_hour, stuck hint, нудж 10 циклов."""
    history: list = memory.setdefault("history", [])
    _check_switch(cycle_no, memory, state, failed_keys)
    for message in _check_fail_hour(cycle_no, state):
        history.append({"role": "user", "content": message})
    stuck = _check_stuck(cycle_no, state)
    if stuck:
        history.append({"role": "user", "content": stuck})
    if state.goal_block_streak >= GOAL_BLOCK_STREAK_LIMIT:
        # 3 успешных goal_block подряд — нудж про смену подхода/эволюцию (один раз)
        state.goal_block_streak = 0
        history.append({"role": "user", "content": GOAL_BLOCK_STREAK_MESSAGE})
        console.line(f"goal_block {GOAL_BLOCK_STREAK_LIMIT} подряд — нудж про request_evolution",
                     "dim")
    state.cycles_since_nudge += 1
    if state.cycles_since_nudge >= config.NUDGE_EVERY_CYCLES:
        state.cycles_since_nudge = 0
        history.append({"role": "user", "content": NUDGE_EVERY_MESSAGE})
        console.line(f"нудж ({config.NUDGE_EVERY_CYCLES} циклов)", "dim")


# --- анти-busywork и throttle typewriter ---

def _is_substantive(name: str, args: dict) -> bool:
    """Содержательное действие: запись в workspace/ или web/context7/эволюция."""
    if name in SUBSTANTIVE_FILE_TOOLS:
        rel = tools.resolve_write_rel(str(args.get("path") or "")).replace("\\", "/").lower()
        return rel.startswith(SUBSTANTIVE_PREFIX)
    return name in SUBSTANTIVE_OTHER_TOOLS


def _goal_dup_reply(name: str, args: dict) -> str | None:
    """Ответ дедупликации для заблокированного repeat guard add_goal (или None).

    Та же строка, что вернул бы goals.add_goal: "ok: цель уже есть (#N): ..." /
    "ok: цель уже выполнена (#N): ...". Нужно, чтобы при повторе одного и того же
    add_goal модель видела причину («цель уже есть»), а не «попробуй другое».
    """
    if name != "add_goal":
        return None
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        return goals.duplicate_reply(text)
    except Exception:
        return None


def _policy_block(name: str, state: AgentState, cycle_no: int) -> str | None:
    """Запреты-политики (не провал инструмента): busywork-блок и throttle typewriter."""
    if state.busy_block_left > 0 and name in BUSY_BLOCKED_TOOLS:
        return _err(BUSY_BLOCKED_MSG)
    last = state.last_typewriter_cycle
    if name == "typewriter" and last is not None and (cycle_no - last) < TYPEWRITER_MIN_CYCLES:
        return _err(TYPEWRITER_THROTTLE_MSG)
    return None


def _check_busywork(cycle_no: int, memory: dict, state: AgentState, substantive: bool) -> None:
    """Анти-busywork: 15 → сообщение, 30 → архив истории, 50 → сброс + блок + review_requested."""
    history: list = memory.setdefault("history", [])
    if state.busy_block_left > 0:
        state.busy_block_left -= 1
    if substantive:
        state.busy_cycles = 0
        return
    state.busy_cycles += 1
    n = state.busy_cycles
    if n == BUSY_WARN_AT:
        history.append({"role": "user", "content": BUSY_15_MESSAGE})
        logger.warning("busywork#%s: %s циклов без содержательных действий (цикл %s)",
                       BUSY_WARN_AT, n, cycle_no)
        console.line(f"busywork #{n} — сообщение агенту", "yellow")
        activity.busywork(n)
    elif n == BUSY_RESET_AT:
        _archive_messages(list(history)[-BUSY_ARCHIVE_MESSAGES:], f"busy{n}")
        history.clear()
        history.append({"role": "user", "content": BUSY_30_MESSAGE})
        logger.warning("busywork#%s reset: история очищена до аварийного сообщения (цикл %s)",
                       BUSY_RESET_AT, cycle_no)
        console.restart(f"busywork#{n} reset — история очищена")
        activity.busywork(n)
    elif n == BUSY_BLOCK_AT:
        _archive_messages(list(history), f"busy{n}")
        history.clear()
        state.busy_block_left = BUSY_BLOCK_CYCLES
        state.busy_cycles = 0  # эскалация 15/30/50 начнётся заново, если работа так и не пошла
        _write_review_request("50 idle cycles")
        logger.warning("busywork#%s block: история сброшена, инструменты заблокированы на %s циклов, "
                       "review_requested.json (цикл %s)", BUSY_BLOCK_AT, BUSY_BLOCK_CYCLES, cycle_no)
        console.restart(f"busywork#{n} block — история сброшена, typewriter/goals заблокированы "
                        f"на {BUSY_BLOCK_CYCLES} циклов")
        activity.busywork(n)


# --- один цикл ---

def run_cycle(cycle_no: int, memory: dict, guard: RepeatGuard,
              state: AgentState | None = None) -> bool:
    """Один проход: промпт → запрос к Ollama → выполнить tool_calls → история в память.

    Возвращает True, если модель вернула tool_calls (иначе цикл «холостой»).
    memory.json сохраняет вызывающий (main) — здесь только мутируем memory["history"].
    state — состояние запуска (None → новое, для одиночных вызовов).
    """
    if should_stop():
        # STOP-файл (корень проекта или state/STOP) — штатный выход до запроса к Ollama
        activity.log_event("cycle", msg="STOP найден, выхожу")
        console.line("STOP найден, выхожу", "yellow")
        raise SystemExit(0)
    if state is None:
        state = AgentState()
    console.cycle(cycle_no)
    history: list = memory.setdefault("history", [])
    if not history:
        # первый запуск или сброс истории — бутстрап-сообщение
        history.append({"role": "user", "content": BOOTSTRAP_MESSAGE})
    evolve_feedback = _consume_evolve_feedback()
    if evolve_feedback:
        # канал страж → агент: например, эволюция отклонена (no changes in core/)
        history.append({"role": "system", "content": evolve_feedback})
        console.line(f"страж: {_short(evolve_feedback, 120)}", "yellow")
        activity.log_event("cycle", msg=f"feedback стража: {_short(evolve_feedback, 200)}")
    messages = [{"role": "system", "content": build_system_prompt(memory, state)}] + history
    state.switch_block = None  # блок смены темы действует ровно один цикл

    data: dict | None = None
    force_idle = cycle_no <= _force_idle_cycles()  # отладка: провокация idle без tools
    for attempt in range(1, MAX_404_RETRIES + 1):
        status, payload = _ollama_chat(messages, None if force_idle else TOOL_SCHEMAS)
        if status == "404":
            logger.error("cycle %s: ollama 404 — модель %s не скачана? %s",
                         cycle_no, config.MODEL, payload.get("error"))
            msg = (f"модель {config.MODEL} не найдена (HTTP 404), жду {config.LOOP_DELAY_SEC * 2:.0f}s "
                   f"(попытка {attempt}/{MAX_404_RETRIES})")
            console.error(msg)
            activity.error(f"cycle {cycle_no}: {msg}")
            time.sleep(config.LOOP_DELAY_SEC * 2)
            continue
        if status == "400_tools":
            logger.error("cycle %s: модель не поддерживает tools: %s", cycle_no, payload.get("error"))
            console.error(f"модель {config.MODEL} не поддерживает tools — выходим")
            sys.exit(1)
        if status != "ok":
            logger.error("cycle %s: ollama недоступна: %s", cycle_no, payload.get("error"))
            console.error(f"ollama недоступна ({_short(payload.get('error'), 120)})")
            activity.error(f"ollama недоступна: {_short(payload.get('error'), 200)}")
            state.consecutive_ollama_failures += 1
            if state.consecutive_ollama_failures >= OLLAMA_DEAD_LIMIT:
                _ollama_dead(cycle_no, state)
            return False
        data = payload
        state.consecutive_ollama_failures = 0  # модель ответила — счётчик таймаутов сброшен
        break
    if data is None:
        logger.error("cycle %s: модель %s недоступна — цикл пропущен", cycle_no, config.MODEL)
        console.error(f"модель {config.MODEL} недоступна — цикл пропущен")
        activity.error(f"модель {config.MODEL} недоступна (404)")
        return False

    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
    content = str(msg.get("content") or "")
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list):
        tool_calls = []

    if not tool_calls:
        _handle_idle(cycle_no, memory, state, content)
        _check_busywork(cycle_no, memory, state, False)
        return False

    state.consecutive_idle = 0
    # assistant-сообщение с tool_calls — как пришло от Ollama
    history.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
    failed_keys: list[str] = []
    lowered = content.lower()
    if any(marker in lowered for marker in FAIL_TEXT_MARKERS):
        # «не получилось / не удалось / не смогла» в тексте — тоже провал
        goal_key = _goal_key() or "text"
        _note_failure(state, [goal_key])
        failed_keys.append(goal_key)

    executed = 0
    substantive = False
    for call in tool_calls:
        func = (call.get("function") if isinstance(call, dict) else None) or {}
        name = str(func.get("name") or "").strip()
        args = _parse_args(func.get("arguments"))
        is_failure = False
        target = _tool_target(name, args)
        started = time.perf_counter()
        console.tool(name or "?", _short_args(args))
        if executed >= config.MAX_TOOL_CALLS_PER_CYCLE:
            # лимит вызовов за цикл — это не провал инструмента, fail_target не трогаем
            result = _err(f"{name}: пропущено — лимит {config.MAX_TOOL_CALLS_PER_CYCLE} вызовов за цикл")
            console.line(f"пропущено — лимит {config.MAX_TOOL_CALLS_PER_CYCLE} вызовов за цикл", "dim")
            activity.tool(name, target, False, _elapsed_ms(started))
        elif not name or name not in TOOL_REGISTRY:
            result = _err(f"неизвестный инструмент: {name or '(пусто)'}")
            console.error("неизвестный инструмент")
            activity.tool(name or "?", target, False, _elapsed_ms(started))
            activity.error(f"неизвестный инструмент: {name or '(пусто)'}")
        else:
            allowed, blocked = guard.check(name, args)
            policy = _policy_block(name, state, cycle_no) if allowed else None
            loop_blocked = False
            loop_msg = ""
            if allowed and not policy:
                loop_blocked, loop_msg = _anti_loop_check(name, args, state, cycle_no)
            topic_blocked = False
            topic_msg = ""
            topic_name: str | None = None
            if allowed and not policy and not loop_blocked:
                topic_blocked, topic_msg, topic_name = _topic_saturation_check(name, args, state)
            if not allowed:
                dup_reply = _goal_dup_reply(name, args)
                if dup_reply:
                    # repeat guard на повторном add_goal: вместо «попробуй другое» отдаём
                    # ответ дедупликации — «цель уже есть (#N)» / «уже выполнена (#N)»
                    result = dup_reply
                    console.line(_short(dup_reply, 160), "yellow")
                    activity.tool(name, target, True, _elapsed_ms(started))
                else:
                    # repeat guard — предохранитель, а не провал: fail_target не трогаем
                    result = blocked
                    console.line(blocked, "yellow")
                    activity.tool(name, target, False, _elapsed_ms(started))
                    activity.error(f"{name}: {blocked}")
            elif policy:
                # политика (busywork-блок / throttle typewriter) — не провал: fail_target не трогаем
                result = policy
                console.line(_strip_error(policy), "yellow")
                activity.tool(name, target, False, _elapsed_ms(started))
            elif loop_blocked:
                # анти-петля write_file: блок — это провал (3 блока → switch темы)
                result = loop_msg
                is_failure = True
                console.line(_strip_error(loop_msg), "yellow")
                activity.tool(name, target, False, _elapsed_ms(started))
                activity.error(ANTI_LOOP_ACTIVITY.format(
                    limit=ANTI_LOOP_WRITES, path=target or _write_path_key(args)))
            elif topic_blocked:
                # топик-сатурация add_goal: 5+ целей подряд про одну тему — блок
                result = topic_msg
                is_failure = True
                console.line(_strip_error(topic_msg), "yellow")
                activity.tool(name, target, False, _elapsed_ms(started))
                activity.error(TOPIC_SATURATION_ACTIVITY.format(topic=topic_name or "?"))
            else:
                result = _execute_tool(name, args)
                executed += 1
                guard.note(name, args, result)
                is_failure = result.startswith(ERROR_PREFIX)
                if not is_failure and _is_substantive(name, args):
                    substantive = True
                if name == "typewriter" and not is_failure:
                    state.last_typewriter_cycle = cycle_no
                console.result(len(result))
                if is_failure:
                    console.error(_short(_strip_error(result), 160))
                else:
                    if name in WRITE_FILE_TOOLS and target:
                        console.write(name, target)
                    console.ok()
                activity.tool(name, target, not is_failure, _elapsed_ms(started))
                if is_failure:
                    activity.error(f"{name}: {_short(_strip_error(result), 200)}")
        history.append({"role": "tool", "tool_name": name or "?", "content": _clip_result(result)})
        if is_failure:
            keys = _failure_keys(name, args)
            _note_failure(state, keys)
            failed_keys.extend(keys)
        elif name in WRITE_TOOLS and not result.startswith(ERROR_PREFIX):
            state.last_write_at = time.time()
            state.stuck_hint_at = None
            if name in ("write_file", "edit_file"):
                state.fail_target[_file_key(args)] = 0
            _note_write_cycle(name, args, state, cycle_no)
            state.goal_block_streak = 0
        elif name == "add_goal" and not result.startswith(ERROR_PREFIX):
            _note_add_goal_topic(args, state)
            state.goal_block_streak = 0
        if name == "goal_block" and not result.startswith(ERROR_PREFIX):
            state.goal_block_streak += 1
        elif name == "goal_block":
            state.goal_block_streak = 0
        elif name not in WRITE_TOOLS and name != "add_goal" and not result.startswith(ERROR_PREFIX):
            state.goal_block_streak = 0
    _after_tools(cycle_no, memory, state, failed_keys)
    _check_busywork(cycle_no, memory, state, substantive)
    return True

# --- main ---

def _parse_cli(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m core.agent",
        description="Обезьяна: главный цикл (шаг 3 — инструменты + память).",
    )
    parser.add_argument(
        "--cycles", type=int, default=0,
        help="сколько циклов выполнить и выйти (0 = бесконечно)",
    )
    return parser.parse_args(argv)


def _active_stop_file() -> Path | None:
    """Первый найденный STOP-файл (корень проекта или state/STOP) или None."""
    for path in config.STOP_FILES:
        try:
            if path.exists():
                return path
        except OSError:
            continue
    return None


def should_stop() -> bool:
    """STOP-файл (корень проекта STOP или state/STOP) — агенту пора штатно выходить."""
    return _active_stop_file() is not None


def _stop_requested() -> bool:
    """Страж просит мягкой остановки (logs/agent.stop)."""
    try:
        return config.AGENT_STOP_FILE.exists()
    except OSError:
        return False


def _sleep_interruptible(seconds: float) -> bool:
    """Спать seconds шагами по 0.5s, проверяя logs/agent.stop и STOP-файл.

    True — пора выходить (страж просит остановки). Нужно потому, что
    time.sleep() на Windows не прерывается сигналом без исключения (PEP 475),
    а CTRL_BREAK_EVENT доходит не из всякого окружения.
    """
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if _stop_requested() or should_stop():
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(0.5, left))


def _save_quiet(memory: dict) -> None:
    """Сохранить память, не роняя процесс (для выхода по SIGINT / исключению)."""
    try:
        save_memory(memory)
    except Exception as exc:
        logger.error("memory.json не сохранён при выходе: %s", exc)


def main(argv: list[str] | None = None) -> int:
    """Главный цикл: run_cycle в try/except, backoff, SIGINT → сохранить память и выйти."""
    args = _parse_cli(argv)
    setup_logging()
    console.setup()
    memory = load_memory()
    guard = RepeatGuard()
    state = AgentState()
    stop = {"flag": False}

    def _on_stop_signal(signum: int, frame: Any) -> None:
        """SIGINT/SIGBREAK (страж шлёт CTRL_BREAK_EVENT): мягкая остановка.

        Флага недостаточно: на Windows sleep() не прерывается сигналом без
        исключения (PEP 475), поэтому поднимаем KeyboardInterrupt.
        """
        stop["flag"] = True
        raise KeyboardInterrupt

    for _sig_name in ("SIGINT", "SIGBREAK"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is None:
            continue
        try:
            signal.signal(_sig, _on_stop_signal)
        except (ValueError, OSError):
            pass

    max_cycles = max(0, int(args.cycles or 0))
    if should_stop():
        # STOP-файл до старта: ничего не трогаем (ни goals, ни ollama) — штатный выход
        activity.log_event("cycle", msg="STOP найден, выхожу")
        console.line("STOP найден — выхожу", "yellow")
        _save_quiet(memory)
        return 0
    # старт: разблокировать вчерашние ⏸ и убедиться, что в goals.md есть хоть одна цель
    try:
        unblocked = goals.auto_unblock_yesterday()
        if unblocked:
            logger.info("auto_unblock_yesterday: разблокировано целей: %s", unblocked)
    except Exception as exc:
        logger.error("auto_unblock_yesterday: %s", exc)
    try:
        starter = goals.ensure_starter_goal()
    except Exception as exc:
        starter = None
        logger.error("ensure_starter_goal: %s", exc)
    console.banner("monkey", _banner_rows())
    console.line(f"старт: модель {config.MODEL}, ollama {config.OLLAMA_URL}, "
                 f"циклов: {max_cycles or 'бесконечно'}")
    if starter:
        console.line(f"цели: {starter}")
    cycle_no = 0
    exception_streak = 0
    idle_streak = 0

    while not stop["flag"] and not _stop_requested() and not should_stop():
        if max_cycles and cycle_no >= max_cycles:
            break
        cycle_no += 1
        try:
            had_tool_calls = run_cycle(cycle_no, memory, guard, state)
            exception_streak = 0
        except SystemExit:
            _save_quiet(memory)
            raise
        except KeyboardInterrupt:
            break
        except Exception as exc:
            exception_streak += 1
            logger.exception("cycle %s: исключение", cycle_no)
            console.error(f"cycle {cycle_no}: {type(exc).__name__}: {exc}")
            activity.error(f"cycle {cycle_no}: {type(exc).__name__}: {exc}")
            if exception_streak >= MAX_EXCEPTION_STREAK:
                logger.error("%s исключений подряд — выходим с кодом 1", exception_streak)
                _save_quiet(memory)
                return 1
            try:
                if _sleep_interruptible(config.LOOP_DELAY_SEC):
                    break
            except KeyboardInterrupt:
                break
            continue

        # история могла вырасти — сжать архивариусом (если пора) и сохранить память
        activity.cycle(cycle_no, not had_tool_calls, _current_version())
        try:
            maybe_compress_history(memory)
        except Exception as exc:
            logger.exception("сжатие истории: %s", exc)
        try:
            save_memory(memory)
        except Exception as exc:
            logger.error("memory.json не сохранён: %s", exc)

        if had_tool_calls:
            idle_streak = 0
            delay = config.LOOP_DELAY_SEC
        else:
            idle_streak += 1
            delay = config.LOOP_DELAY_SEC
            if idle_streak >= BACKOFF_IDLE_AFTER:
                delay = min(
                    config.LOOP_DELAY_SEC * (2 ** (idle_streak - (BACKOFF_IDLE_AFTER - 1))),
                    config.BACKOFF_MAX_SEC,
                )
        if state.review_pause_left > 0:
            # 15+ провалов/час: пауза REVIEW_PAUSE_CYCLES циклов с backoff × REVIEW_PAUSE_BACKOFF_MULT
            state.review_pause_left -= 1
            delay = config.LOOP_DELAY_SEC * config.REVIEW_PAUSE_BACKOFF_MULT
            console.line(f"review pause (осталось циклов: {state.review_pause_left})", "yellow")
        if max_cycles and cycle_no >= max_cycles:
            break
        console.line(f"пауза {delay:.0f}s", "dim")
        try:
            if _sleep_interruptible(delay):
                break
        except KeyboardInterrupt:
            break

    _save_quiet(memory)
    console.line(f"стоп (циклов {cycle_no}), memory.json сохранён", "dim")
    return 0


if __name__ == "__main__":
    sys.exit(main())
