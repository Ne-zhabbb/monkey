"""Цели агента (state/goals.md): парсер, выбор следующей, блокировка/выполнение.

Формат строк:
    - [ ] #1 Текст цели
    - [⏸] #2 Другая (blocked: 3 failed attempts 2025-11-15 02:14)
    - [x] #3 Готовая

Статусы (символ в скобках): " " — открыта, "⏸" — заблокирована, "x" — выполнена.
Все функции по умолчанию работают с config.GOALS_FILE; path можно передать
(для тестов). Возвращают строку "ok: ..." или "ERROR: ...", исключений наружу нет.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import tempfile
from pathlib import Path

import config

ERROR_PREFIX = "ERROR: "

MARK_TODO = " "
MARK_BLOCKED = "⏸"
MARK_DONE = "x"

STARTER_GOAL = "Научиться читать RSS-ленту"

_GOAL_RE = re.compile(r"^\s*-\s*\[(?P<mark>[ xX⏸])\]\s*#(?P<num>\d+)\s*(?P<text>.*)$")
_BLOCKED_RE = re.compile(r"\(blocked:\s*(?P<rest>.*)\)\s*$")
_DATE_RE = re.compile(r"(?P<date>\d{4}-\d{2}-\d{2})(?:[ T](?P<time>\d{2}:\d{2}))?\s*$")


def _err(msg: str) -> str:
    return f"{ERROR_PREFIX}{msg}"


def _now() -> _dt.datetime:
    return _dt.datetime.now()


def _path(path: Path | str | None = None) -> Path:
    """Файл целей: переданный path или config.GOALS_FILE."""
    return Path(path) if path is not None else config.GOALS_FILE


def _to_int(value) -> int | None:
    """Номер цели из int/строки ('3', '#3') или None."""
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _read(path: Path | str | None = None) -> str:
    """Текст goals.md или пустая строка."""
    try:
        target = _path(path)
        if not target.is_file():
            return ""
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _atomic_write(target: Path, text: str) -> None:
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


def _split_blocked(text: str) -> tuple[str, str | None]:
    """'Текст (blocked: 3 failed attempts 2025-11-15 02:14)' → ('Текст', '2025-11-15 02:14')."""
    match = _BLOCKED_RE.search(text)
    if not match:
        return text.strip(), None
    body = text[: match.start()].strip()
    rest = match.group("rest").strip()
    date_match = _DATE_RE.search(rest)
    blocked_at = None
    if date_match:
        blocked_at = date_match.group("date")
        if date_match.group("time"):
            blocked_at += " " + date_match.group("time")
    return body, blocked_at


def _blocked_date(blocked_at: str | None) -> _dt.date | None:
    """Дата блокировки из строки 'YYYY-MM-DD[ HH:MM]' или None."""
    if not blocked_at:
        return None
    try:
        return _dt.datetime.strptime(blocked_at[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


# --- парсер ---

def parse_goals(path: Path | str | None = None) -> list[dict]:
    """Список целей: {"num": int, "text": str, "status": " "|"⏸"|"x", "blocked_at": str|None}.

    Строки, не подходящие под формат "- [ ] #N текст", пропускаются.
    """
    out: list[dict] = []
    for line in _read(path).splitlines():
        match = _GOAL_RE.match(line)
        if not match:
            continue
        mark = match.group("mark")
        if mark in ("x", "X"):
            mark = MARK_DONE
        body, blocked_at = _split_blocked(match.group("text"))
        out.append({
            "num": int(match.group("num")),
            "text": body,
            "status": mark,
            "blocked_at": blocked_at,
        })
    return out


def pick_next_goal(path: Path | str | None = None) -> dict | None:
    """Первая цель со статусом [ ] (не ⏸ и не x) или None."""
    for goal in parse_goals(path):
        if goal["status"] == MARK_TODO:
            return goal
    return None


def goal_prompt_line(path: Path | str | None = None) -> str:
    """Строка для системного промпта: 'Текущая цель: #N текст' или просьба придумать."""
    goal = pick_next_goal(path)
    if goal is None:
        return "Целей нет — придумай и вызови add_goal(text)"
    return f"Текущая цель: #{goal['num']} {goal['text']}"


# --- правки файла ---

def _find_line_index(lines: list[str], num: int) -> int | None:
    """Индекс строки goals.md с целью #num (или None)."""
    for idx, line in enumerate(lines):
        match = _GOAL_RE.match(line.rstrip("\r\n"))
        if match and int(match.group("num")) == num:
            return idx
    return None


def _replace_line(path: Path | str | None, num: int, new_line: str) -> bool:
    """Заменить строку цели #num на new_line (с переводом строки). True — заменили."""
    target = _path(path)
    text = _read(path)
    lines = text.splitlines(keepends=True)
    idx = _find_line_index(lines, num)
    if idx is None:
        return False
    ending = "\n" if lines[idx].endswith("\n") else ""
    lines[idx] = new_line + ending
    _atomic_write(target, "".join(lines))
    return True


def _goal_line(num: int, text: str, status: str) -> str:
    return f"- [{status}] #{num} {text}"


# --- операции (возвращают "ok: ..." / "ERROR: ...") ---

def mark_blocked(num, reason: str = "", path: Path | str | None = None) -> str:
    """Заблокировать цель: [⏸] #N текст (blocked: <reason> YYYY-MM-DD HH:MM)."""
    number = _to_int(num)
    if number is None:
        return _err(f"goal_block: некорректный номер цели: {num!r}")
    goal = next((g for g in parse_goals(path) if g["num"] == number), None)
    if goal is None:
        return _err(f"цель #{number} не найдена в goals.md")
    if goal["status"] == MARK_DONE:
        return _err(f"цель #{number} уже выполнена — блокировать нечего")
    note = f"{str(reason or '').strip() or 'blocked'} {_now().strftime('%Y-%m-%d %H:%M')}"
    line = f"{_goal_line(number, goal['text'], MARK_BLOCKED)} (blocked: {note})"
    if not _replace_line(path, number, line):
        return _err(f"цель #{number} не найдена в goals.md")
    return f"ok: цель #{number} заблокирована ({note})"


def mark_done(num, path: Path | str | None = None) -> str:
    """Отметить цель выполненной: [x] #N текст."""
    number = _to_int(num)
    if number is None:
        return _err(f"goal_done: некорректный номер цели: {num!r}")
    goal = next((g for g in parse_goals(path) if g["num"] == number), None)
    if goal is None:
        return _err(f"цель #{number} не найдена в goals.md")
    if goal["status"] == MARK_DONE:
        return f"ok: цель #{number} уже выполнена"
    if not _replace_line(path, number, _goal_line(number, goal["text"], MARK_DONE)):
        return _err(f"цель #{number} не найдена в goals.md")
    return f"ok: цель #{number} выполнена: {goal['text']}"


def mark_unblocked(num, path: Path | str | None = None) -> str:
    """Разблокировать цель: [ ] #N текст (без пометки blocked)."""
    number = _to_int(num)
    if number is None:
        return _err(f"goal_unblock: некорректный номер цели: {num!r}")
    goal = next((g for g in parse_goals(path) if g["num"] == number), None)
    if goal is None:
        return _err(f"цель #{number} не найдена в goals.md")
    if goal["status"] == MARK_TODO:
        return f"ok: цель #{number} уже открыта"
    if goal["status"] == MARK_DONE:
        return _err(f"цель #{number} выполнена — разблокировать нечего")
    if not _replace_line(path, number, _goal_line(number, goal["text"], MARK_TODO)):
        return _err(f"цель #{number} не найдена в goals.md")
    return f"ok: цель #{number} разблокирована: {goal['text']}"


def add_goal(text, path: Path | str | None = None) -> str:
    """Добавить цель в конец файла: номер = max(num) + 1."""
    body = " ".join(str(text or "").split())
    if not body:
        return _err("add_goal: пустой текст цели")
    items = parse_goals(path)
    number = max((g["num"] for g in items), default=0) + 1
    line = _goal_line(number, body, MARK_TODO) + "\n"
    current = _read(path)
    if current and not current.endswith("\n"):
        current += "\n"
    try:
        _atomic_write(_path(path), current + line)
    except OSError as exc:
        return _err(f"add_goal: {type(exc).__name__}: {exc}")
    return f"ok: цель #{number} добавлена: {body}"


def auto_unblock_yesterday(path: Path | str | None = None) -> int:
    """⏸ с датой блокировки < сегодня → снова [ ]. Возвращает, сколько разблокировано."""
    today = _now().date()
    count = 0
    for goal in parse_goals(path):
        if goal["status"] != MARK_BLOCKED:
            continue
        blocked_on = _blocked_date(goal["blocked_at"])
        if blocked_on is not None and blocked_on < today:
            result = mark_unblocked(goal["num"], path=path)
            if not result.startswith(ERROR_PREFIX):
                count += 1
    return count


def ensure_starter_goal(path: Path | str | None = None) -> str | None:
    """Если целей нет (файл пуст / только шапка / шаблон '...') — добавить стартовую.

    Возвращает строку результата или None, если цели уже есть.
    """
    items = parse_goals(path)
    if not items:
        return add_goal(STARTER_GOAL, path=path)
    template = [g for g in items if g["text"].strip() in ("", "...")]
    if len(template) == len(items):
        # единственные цели — шаблонные строки "...": заменяем на стартовую
        first = template[0]
        line = _goal_line(first["num"], STARTER_GOAL, MARK_TODO)
        if _replace_line(path, first["num"], line):
            return f"ok: цель #{first['num']} заменена на стартовую: {STARTER_GOAL}"
    return None

