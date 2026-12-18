"""Главный цикл агента Обезьяна (минимальный, шаг 3).

Один цикл:
    build_system_prompt() → POST /api/chat (Ollama, stream=false, tools=[...])
    → выполнить tool_calls (до MAX_TOOL_CALLS_PER_CYCLE) → сохранить memory.json → пауза.

Пока без goals-парсера, дневника, анти-застревания (шаг 5) и без activity.jsonl /
цветной консоли (шаг 6) — но точки расширения под них заложены.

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
from core import context7, tools, web

ERROR_PREFIX = tools.ERROR_PREFIX
LOGGER_NAME = "monkey"

BOOTSTRAP_MESSAGE = (
    "прочитай goals.md, выбери одну цель, сделай один шаг. "
    "Если пусто — придумай цель."
)
CONTINUE_NUDGE = "вызови инструмент — просто текста недостаточно"

MAX_404_RETRIES = 2              # сколько раз за цикл пробуем, если модель не скачана (404)
MAX_EXCEPTION_STREAK = 3         # столько исключений подряд — выходим с кодом 1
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


def _hms() -> str:
    """Время для строк в stdout: HH:MM:SS."""
    return _now().strftime("%H:%M:%S")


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
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    "read_file": "Прочитать текстовый файл (частями по start_line/max_lines).",
    "write_file": "Записать файл целиком или дописать в конец (append=true).",
    "edit_file": "Заменить фрагмент old_text на new_text в существующем файле.",
    "delete_file": "Удалить файл.",
    "list_files": "Показать содержимое папки рекурсивно.",
    "create_directory": "Создать папку (вместе с родителями).",
    "searxng_search": "Поиск в интернете через локальный SearXNG.",
    "fetch_url": "Скачать страницу из allowlist (http/https), вернуть краткое содержание и путь к файлу.",
    "use_context7": "Документация библиотеки через Context7 — актуальные примеры кода.",
    "request_evolution": "Попросить стража выпустить новую версию себя (после правок в core/).",
}

# Короткие строки для системного промпта (одна строка на инструмент).
TOOL_BRIEF_LINES: tuple[str, ...] = (
    "- read_file(path, start_line?, max_lines?) — прочитать файл",
    "- write_file(path, content, append?) — записать файл или дописать",
    "- edit_file(path, old_text, new_text, replace_all?) — заменить фрагмент",
    "- delete_file(path) — удалить файл",
    '- list_files(path=".") — список файлов',
    "- create_directory(path) — создать папку",
    "- searxng_search(query) — поиск в интернете (SearXNG)",
    "- fetch_url(url) — скачать страницу из allowlist и получить краткое содержание",
    '- use_context7(library, question="") — документация библиотеки (Context7)',
    "- request_evolution(reason) — попросить стража о новой версии себя",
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


# --- заглушка request_evolution (страж появится в шаге 4) ---

def request_evolution(reason: str) -> str:
    """Заглушка: пишет state/evolve_requested.json и ничего не перезапускает.

    Страж (шаг 4) увидит файл, прогонит тесты и откатит/примет новую версию core/.
    """
    try:
        payload = {"reason": str(reason or "").strip(), "date": _now_iso()}
        _atomic_write_text(
            config.EVOLVE_REQUEST_FILE,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
        return "ok: эволюция запрошена, жди стража"
    except Exception as exc:
        return _err(f"request_evolution: {type(exc).__name__}: {exc}")


TOOL_REGISTRY: dict[str, Callable[..., str]] = {
    "read_file": tools.read_file,
    "write_file": tools.write_file,
    "edit_file": tools.edit_file,
    "delete_file": tools.delete_file,
    "list_files": tools.list_files,
    "create_directory": tools.create_directory,
    "searxng_search": web.searxng_search,
    "fetch_url": web.fetch_url,
    "use_context7": context7.use_context7,
    "request_evolution": request_evolution,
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


def build_system_prompt(memory: dict | None = None) -> str:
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
        "Файлы состояния: state/goals.md (цели), state/diary/ (дневник), state/memory.json (память)."
    )
    parts.append("Инструменты (вызывай через tool_calls):\n" + "\n".join(TOOL_BRIEF_LINES))
    parts.append(f"Версия: {_current_version()}")
    summary = str((memory or {}).get("summary") or "").strip()
    if summary:
        parts.append("Память (сводка):\n" + summary)
    goals = _goals_excerpt()
    if goals:
        parts.append("Цели (state/goals.md):\n" + goals)
    diary = _last_diary_excerpt()
    if diary:
        parts.append("Последняя запись дневника:\n" + diary)
    errors = _errors_excerpt()
    if errors:
        parts.append("Последние ошибки (logs/errors.log):\n" + errors)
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
    print(f"[{_hms()}] история сжата архивариусом: {len(old)} сообщений → сводка {len(summary)} симв.", flush=True)

# --- repeat guard (простой; полноценный анти-затык — в шаге 5) ---

WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete_file", "create_directory"})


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
        sig = _signature(name, args)
        seen = self.window.count(sig)
        if self.streak_sig == sig:
            seen = max(seen, self.streak)
        if seen >= config.REPEAT_GUARD_LIMIT:
            return False, f"repeat guard: этот вызов уже был {seen} раз — попробуй другое"
        return True, ""

    def note(self, name: str, args: dict, result: str) -> None:
        """Запомнить выполненный вызов (вызывать ПОСЛЕ выполнения)."""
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

# --- один цикл ---

def run_cycle(cycle_no: int, memory: dict, guard: RepeatGuard) -> bool:
    """Один проход: промпт → запрос к Ollama → выполнить tool_calls → история в память.

    Возвращает True, если модель вернула tool_calls (иначе цикл «холостой»).
    memory.json сохраняет вызывающий (main) — здесь только мутируем memory["history"].
    """
    history: list = memory.setdefault("history", [])
    if not history:
        # первый запуск или сброс истории — бутстрап-сообщение
        history.append({"role": "user", "content": BOOTSTRAP_MESSAGE})
    messages = [{"role": "system", "content": build_system_prompt(memory)}] + history

    data: dict | None = None
    for attempt in range(1, MAX_404_RETRIES + 1):
        status, payload = _ollama_chat(messages, TOOL_SCHEMAS)
        if status == "404":
            logger.error("cycle %s: ollama 404 — модель %s не скачана? %s",
                         cycle_no, config.MODEL, payload.get("error"))
            print(f"[{_hms()}] cycle {cycle_no}: модель {config.MODEL} не найдена (HTTP 404), "
                  f"жду {config.LOOP_DELAY_SEC * 2:.0f}s (попытка {attempt}/{MAX_404_RETRIES})",
                  flush=True)
            time.sleep(config.LOOP_DELAY_SEC * 2)
            continue
        if status == "400_tools":
            logger.error("cycle %s: модель не поддерживает tools: %s", cycle_no, payload.get("error"))
            print(f"[{_hms()}] cycle {cycle_no}: модель {config.MODEL} не поддерживает tools — выходим",
                  flush=True)
            sys.exit(1)
        if status != "ok":
            logger.error("cycle %s: ollama недоступна: %s", cycle_no, payload.get("error"))
            print(f"[{_hms()}] cycle {cycle_no}: ollama недоступна ({_short(payload.get('error'), 120)})",
                  flush=True)
            return False
        data = payload
        break
    if data is None:
        logger.error("cycle %s: модель %s недоступна — цикл пропущен", cycle_no, config.MODEL)
        print(f"[{_hms()}] cycle {cycle_no}: idle (модель не скачана)", flush=True)
        return False

    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
    content = str(msg.get("content") or "")
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list):
        tool_calls = []

    if not tool_calls:
        history.append({"role": "assistant", "content": content})
        history.append({"role": "user", "content": CONTINUE_NUDGE})
        print(f"[{_hms()}] cycle {cycle_no}: idle (no tool_calls)", flush=True)
        return False

    # assistant-сообщение с tool_calls — как пришло от Ollama
    history.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
    executed = 0
    for call in tool_calls:
        func = (call.get("function") if isinstance(call, dict) else None) or {}
        name = str(func.get("name") or "").strip()
        args = _parse_args(func.get("arguments"))
        if executed >= config.MAX_TOOL_CALLS_PER_CYCLE:
            result = _err(f"{name}: пропущено — лимит {config.MAX_TOOL_CALLS_PER_CYCLE} вызовов за цикл")
            print(f"[{_hms()}] cycle {cycle_no}: tool {name} → пропущен (лимит вызовов)", flush=True)
        elif not name or name not in TOOL_REGISTRY:
            result = _err(f"неизвестный инструмент: {name or '(пусто)'}")
            print(f"[{_hms()}] cycle {cycle_no}: tool {name or '?'} → error (неизвестный инструмент)",
                  flush=True)
        else:
            allowed, blocked = guard.check(name, args)
            if not allowed:
                result = blocked
                print(f"[{_hms()}] cycle {cycle_no}: tool {name}({_short_args(args)}) → {blocked}",
                      flush=True)
            else:
                result = _execute_tool(name, args)
                executed += 1
                guard.note(name, args, result)
                mark = "error" if result.startswith(ERROR_PREFIX) else "ok"
                print(f"[{_hms()}] cycle {cycle_no}: tool {name}({_short_args(args)}) → {mark}",
                      flush=True)
        history.append({"role": "tool", "tool_name": name or "?", "content": _clip_result(result)})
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


def _stop_requested() -> bool:
    """Страж просит мягкой остановки (logs/agent.stop)."""
    try:
        return config.AGENT_STOP_FILE.exists()
    except OSError:
        return False


def _sleep_interruptible(seconds: float) -> bool:
    """Спать seconds шагами по 0.5s, проверяя logs/agent.stop.

    True — пора выходить (страж просит остановки). Нужно потому, что
    time.sleep() на Windows не прерывается сигналом без исключения (PEP 475),
    а CTRL_BREAK_EVENT доходит не из всякого окружения.
    """
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if _stop_requested():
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
    memory = load_memory()
    guard = RepeatGuard()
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
    print(f"[{_hms()}] старт: модель {config.MODEL}, ollama {config.OLLAMA_URL}, "
          f"циклов: {max_cycles or 'бесконечно'}", flush=True)
    cycle_no = 0
    exception_streak = 0
    idle_streak = 0

    while not stop["flag"] and not _stop_requested():
        if max_cycles and cycle_no >= max_cycles:
            break
        cycle_no += 1
        try:
            had_tool_calls = run_cycle(cycle_no, memory, guard)
            exception_streak = 0
        except SystemExit:
            _save_quiet(memory)
            raise
        except KeyboardInterrupt:
            break
        except Exception as exc:
            exception_streak += 1
            logger.exception("cycle %s: исключение", cycle_no)
            print(f"[{_hms()}] cycle {cycle_no}: EXCEPTION {type(exc).__name__}: {exc}", flush=True)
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
        if max_cycles and cycle_no >= max_cycles:
            break
        print(f"[{_hms()}] cycle {cycle_no}: пауза {delay:.0f}s", flush=True)
        try:
            if _sleep_interruptible(delay):
                break
        except KeyboardInterrupt:
            break

    _save_quiet(memory)
    print(f"[{_hms()}] стоп (циклов {cycle_no}), memory.json сохранён", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
