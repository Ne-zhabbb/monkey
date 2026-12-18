"""activity_YYYY-MM-DD.jsonl — журнал событий агента и стража (шаг 6).

Одна строка = одно событие. Файл на текущий день (logs/activity_YYYY-MM-DD.jsonl),
на новый день — новый файл. Пишем напрямую в logs/ (минуя check_writable):
это внутренний слой логирования, а не инструмент агента.

Типы событий ровно эти (новые не выдумывать):
    tool       {"t","type":"tool","name","path","ok","ms"}
    evolution  {"t","type":"evolution","result":"success|requested|rollback","version"}
    rollback   {"t","type":"rollback","to","reason"}
    switch     {"t","type":"switch","from","to"}
    diary      {"t","type":"diary","file"}
    error      {"t","type":"error","msg"}
    cycle      {"t","type":"cycle","n","idle","v"}
    stuck      {"t","type":"stuck","reason"}
    idle       {"t","type":"idle","n"}
    busywork   {"t","type":"busywork","n"}
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any

import config

EVENT_TYPES: tuple[str, ...] = (
    "tool", "evolution", "rollback", "switch", "diary", "error", "cycle", "stuck", "idle",
    "busywork",
)


def today() -> str:
    """Сегодняшняя дата YYYY-MM-DD (локальное время)."""
    return _dt.datetime.now().strftime("%Y-%m-%d")


def activity_path(day: str | None = None) -> Path:
    """Путь к activity-логу дня: logs/activity_YYYY-MM-DD.jsonl."""
    return config.LOGS_DIR / f"activity_{day or today()}.jsonl"


def _now_iso() -> str:
    return _dt.datetime.now().isoformat(timespec="milliseconds")


def log_event(type_: str, **fields: Any) -> bool:
    """Дописать событие в activity-файл текущего дня (append + flush).

    True — записано; False — тип не из списка или ошибка записи (агент не падает).
    """
    if type_ not in EVENT_TYPES:
        return False
    record: dict[str, Any] = {"t": _now_iso(), "type": type_}
    record.update(fields)
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
        path = activity_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
            fh.flush()
        return True
    except (OSError, TypeError, ValueError):
        return False


# --- события (по одному хелперу на тип) ---

def tool(name: str, path: str = "", ok: bool = True, ms: int = 0) -> bool:
    """Инструмент вызван: кто, куда, успех/провал, сколько миллисекунд."""
    return log_event("tool", name=str(name or "?"), path=str(path or ""),
                     ok=bool(ok), ms=int(ms))


def evolution(result: str, version: str = "") -> bool:
    """Эволюция: requested / success / rollback + имя версии."""
    return log_event("evolution", result=str(result or ""), version=str(version or ""))


def rollback(to: str, reason: str = "") -> bool:
    """Откат на версию to с причиной."""
    return log_event("rollback", to=str(to or ""), reason=str(reason or ""))


def switch(from_: str, to: str) -> bool:
    """Переключение цели: from → to."""
    return log_event("switch", **{"from": str(from_ or ""), "to": str(to or "")})


def diary(file: str) -> bool:
    """Запись дневника: file = "diary/YYYY-MM-DD.md"."""
    return log_event("diary", file=str(file or ""))


def error(msg: str) -> bool:
    """Ошибка (сообщение, до 500 символов)."""
    return log_event("error", msg=str(msg or "")[:500])


def cycle(n: int, idle: bool = False, version: str = "") -> bool:
    """Итог цикла: номер, был ли холостой (без вызовов инструментов), версия."""
    return log_event("cycle", n=int(n), idle=bool(idle), v=str(version or ""))


def stuck(reason: str) -> bool:
    """Агент застрял (долго нет записи в workspace)."""
    return log_event("stuck", reason=str(reason or ""))


def idle(n: int) -> bool:
    """Холостой цикл номер n подряд."""
    return log_event("idle", n=int(n))


def busywork(n: int) -> bool:
    """Сработал порог анти-busywork: n циклов без содержательных действий (15/30/50)."""
    return log_event("busywork", n=int(n))


# --- чтение ---

def read_events(path: Path | str) -> list[dict]:
    """Прочитать activity-файл: список событий (битые строки пропускаются)."""
    events: list[dict] = []
    try:
        target = Path(path)
        if not target.is_file():
            return events
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return events
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            events.append(data)
    return events
