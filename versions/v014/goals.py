"""Цели агента (state/goals.md): парсер, выбор следующей, блокировка/выполнение.

Формат строк:
    - [ ] #1 Текст цели
    - [⏸] #2 Другая (blocked: 3 failed attempts 2025-11-15 02:14)
    - [x] #3 Готовая

Статусы (символ в скобках): " " — открыта, "⏸" — заблокирована, "x" — выполнена.
mark_done требует доказательство: proof_path — файл в workspace/ (не state/),
существующий, >= config.GOAL_PROOF_MIN_BYTES байт и изменённый ПОСЛЕ старта цели.
Время старта цели хранится рядом с goals.md в goals_started.json ({"1": ISO, ...}).

Все функции по умолчанию работают с config.GOALS_FILE; path можно передать
(для тестов). Возвращают строку "ok: ..." или "ERROR: ...", исключений наружу нет.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import tempfile
from pathlib import Path

import config
from core import tools

ERROR_PREFIX = "ERROR: "

MARK_TODO = " "
MARK_BLOCKED = "⏸"
MARK_DONE = "x"

# Стартовые цели: конкретный артефакт в workspace/, который легко проверить через goal_done.
STARTER_GOALS: tuple[str, ...] = (
    "Написать конспект workspace/notes/rss.md (200-500 слов): что такое RSS, как выглядит XML, "
    "как парсить через xml.etree.ElementTree. Используй searxng_search или fetch_url для примеров.",
    'Написать workspace/tools/fetch_rss.py: функция parse_feed(xml_text) → list[{"title","link"}], '
    "через xml.etree.ElementTree. Не запускать — write_file сам проверит синтаксис.",
)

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


# --- старт целей и доказательство выполнения ---

def _started_path(path: Path | str | None = None) -> Path:
    """Побочный файл со временем старта целей (рядом с goals.md)."""
    return _path(path).parent / "goals_started.json"


def _load_started(path: Path | str | None = None) -> dict[str, str]:
    """{"1": "2026-12-17T10:00:00.123456", ...} — когда стартовала цель (ISO)."""
    try:
        target = _started_path(path)
        if not target.is_file():
            return {}
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def _save_started(data: dict[str, str], path: Path | str | None = None) -> bool:
    """Записать побочный файл старта целей. False — не удалось (не критично)."""
    try:
        _atomic_write(_started_path(path), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return True
    except Exception:
        return False


def _mark_started(number: int, path: Path | str | None = None) -> str:
    """Запомнить старт цели #number (если ещё не было). Возвращает ISO-метку."""
    started = _load_started(path)
    key = str(number)
    if key not in started:
        started[key] = _now().isoformat()
        _save_started(started, path)
    return started[key]


def _proof_problem(proof_path: str, started: str | None) -> str | None:
    """Проверить файл-доказательство цели. None — ок, иначе причина для ERROR."""
    raw = str(proof_path or "").strip()
    if not raw:
        return "пустой proof_path — нужен файл в workspace/"
    rel = tools.resolve_write_rel(raw).replace("\\", "/")
    if not rel.lower().startswith("workspace/"):
        return f"не в workspace/ (получилось {rel})"
    target = config.BASE_DIR / rel
    if not target.is_file():
        return f"файл не найден: {rel}"
    try:
        stat = target.stat()
    except OSError as exc:
        return f"файл не читается: {exc}"
    if stat.st_size < config.GOAL_PROOF_MIN_BYTES:
        return f"файл меньше {config.GOAL_PROOF_MIN_BYTES} байт ({stat.st_size})"
    if started:
        try:
            started_ts = _dt.datetime.fromisoformat(started).timestamp()
        except ValueError:
            started_ts = None
        if started_ts is not None and stat.st_mtime <= started_ts:
            mtime = _dt.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            return (f"файл не менялся после старта цели "
                    f"(mtime {mtime} <= старт {started[:19].replace('T', ' ')})")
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


def mark_done(num, proof_path: str = "", path: Path | str | None = None) -> str:
    """Отметить цель выполненной: [x] #N текст. Нужен proof_path — файл-результат в workspace/.

    Файл должен существовать, быть >= config.GOAL_PROOF_MIN_BYTES байт и быть изменён
    ПОСЛЕ старта цели (started_at). Если метки старта ещё не было (старая цель) —
    она создаётся сейчас, и такой первый вызов goal_done не проходит.
    """
    number = _to_int(num)
    if number is None:
        return _err(f"goal_done: некорректный номер цели: {num!r}")
    goal = next((g for g in parse_goals(path) if g["num"] == number), None)
    if goal is None:
        return _err(f"цель #{number} не найдена в goals.md")
    if goal["status"] == MARK_DONE:
        return _err(
            f"цель #{number} уже выполнена. Не трогай её больше. "
            "Возьми другую цель или add_goal для новой."
        )
    started = _mark_started(number, path)
    problem = _proof_problem(proof_path, started)
    if problem:
        return _err(f"goal_done: proof_path {proof_path!r} — {problem}")
    if not _replace_line(path, number, _goal_line(number, goal["text"], MARK_DONE)):
        return _err(f"цель #{number} не найдена в goals.md")
    proof_rel = tools.resolve_write_rel(str(proof_path))
    return f"ok: цель #{number} выполнена: {goal['text']} (proof: {proof_rel})"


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


# --- дедупликация add_goal: похожие цели (любой статус, включая [x]) не плодим ---

DEDUP_THRESHOLD = 0.8        # Jaccard по множеству слов >= 80% = та же цель
DEDUP_MIN_WORD_LEN = 3       # слова короче не участвуют; 3-4 буквы — это как раз CoAP/MQTT/XML/JSON:
                             # с порогом 0.7 и длиной 5 цели «про CoAP» и «про MQTT» считались дублем
                             # (общие слова шаблона давали Jaccard 1.0) и новая цель не добавлялась


def _norm_goal_text(text) -> str:
    """Нормализация текста цели: lower, один пробел, без '#N' и хвостовой пунктуации."""
    s = " ".join(str(text or "").lower().split())
    s = re.sub(r"^#\d+\s*", "", s)
    s = re.sub(r"[\s\W_]+$", "", s, flags=re.UNICODE)
    return s.strip()


def _goal_words(text) -> set[str]:
    """Множество слов цели длиной >= DEDUP_MIN_WORD_LEN (только буквы)."""
    return {
        w for w in re.findall(r"[^\W\d_]+", _norm_goal_text(text))
        if len(w) >= DEDUP_MIN_WORD_LEN
    }


def _jaccard(one: set[str], two: set[str]) -> float:
    if not one or not two:
        return 0.0
    return len(one & two) / len(one | two)


def find_similar_goal(text, path: Path | str | None = None) -> dict | None:
    """Похожая цель (любой статус, включая [x]) с тем же смыслом: тот же текст или Jaccard >= порога.

    Открытые ([ ] / [⏸]) ищутся первыми — если нашлась открытая, возвращается она;
    иначе первая из выполненных [x]. Статус нужен add_goal, чтобы отличить
    «цель уже есть» от «цель уже выполнена».
    """
    norm = _norm_goal_text(text)
    words = _goal_words(text)
    done: dict | None = None
    for goal in parse_goals(path):
        if _norm_goal_text(goal["text"]) != norm and \
                _jaccard(words, _goal_words(goal["text"])) < DEDUP_THRESHOLD:
            continue
        if goal["status"] in (MARK_TODO, MARK_BLOCKED):
            return goal
        if done is None and goal["status"] == MARK_DONE:
            done = goal
    return done


def _clean_goal_body(text) -> str:
    """Текст цели в том виде, как он попадёт в файл: один пробел, без ведущего '#N '."""
    body = " ".join(str(text or "").split())
    return re.sub(r"^#\d+\s*", "", body).strip()


def duplicate_reply(text, path: Path | str | None = None) -> str | None:
    """Готовый ответ add_goal для дубля или None, если похожей цели нет.

    "ok: цель уже есть (#N): ..." для открытой/заблокированной ([ ] / [⏸]) и
    "ok: цель уже выполнена (#N): ..." для выполненной ([x]). Тот же текст, что
    вернёт add_goal; core/agent.py зовёт это, когда repeat guard заблокировал
    повторный add_goal — модели полезнее увидеть «цель уже есть (#N)», чем
    «попробуй другое».
    """
    body = _clean_goal_body(text)
    if not body:
        return None
    dup = find_similar_goal(body, path)
    if dup is None:
        return None
    if dup["status"] == MARK_DONE:
        return f"ok: цель уже выполнена (#{dup['num']}): {dup['text']}"
    return f"ok: цель уже есть (#{dup['num']}): {dup['text']}"


def add_goal(text, path: Path | str | None = None) -> str:
    """Добавить цель в конец файла: номер = max(num) + 1.

    Ведущий "#N " в тексте срезается: агент часто передаёт "#3 Написать ...",
    а номер точка сама добавляет — иначе получается "- [ ] #3 #3 ...".
    Если такая (или почти такая же) цель уже есть — не добавляем: файл не меняется,
    номер не растёт. Ответ: "ok: цель уже есть (#N): ..." для открытой/заблокированной
    ([ ] или [⏸]) и "ok: цель уже выполнена (#N): ..." для выполненной ([x]).
    """
    body = _clean_goal_body(text)
    if not body:
        return _err("add_goal: пустой текст цели")
    dup_msg = duplicate_reply(body, path)
    if dup_msg is not None:
        return dup_msg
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
    _mark_started(number, path)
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
    """Если целей нет (файл пуст / только шапка / шаблон '...') — добавить стартовые.

    Стартовых целей несколько (STARTER_GOALS): все они — конкретные артефакты
    в workspace/ с проверяемым proof_path. Возвращает строку результата или None.
    """
    items = parse_goals(path)
    if not items:
        results = [add_goal(text, path=path) for text in STARTER_GOALS]
        return "; ".join(results)
    template = [g for g in items if g["text"].strip() in ("", "...")]
    if len(template) == len(items):
        # единственные цели — шаблонные строки "...": заменяем первую на стартовую, остальные добавляем
        first = template[0]
        line = _goal_line(first["num"], STARTER_GOALS[0], MARK_TODO)
        if _replace_line(path, first["num"], line):
            _mark_started(first["num"], path)
            results = [f"ok: цель #{first['num']} заменена на стартовую: {STARTER_GOALS[0]}"]
            results.extend(add_goal(text, path=path) for text in STARTER_GOALS[1:])
            return "; ".join(results)
    return None

