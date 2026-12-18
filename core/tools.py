"""Файловые инструменты агента и проверка прав.

Правила:
- пути нормализуются через Path.resolve(); побег из папки monkey/ запрещён;
- check_writable / check_readable возвращают (bool, причина);
- инструменты возвращают строку; ошибка — строка "ERROR: ...", исключений наружу нет;
- писать можно только в workspace/, state/, core/;
- читать можно внутри monkey/, кроме state/quarantine/ (её пишет только web.py);
- голое имя (plan.md), которого нет в корне, уводится в workspace/.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import config

ERROR_PREFIX = "ERROR: "

# state/goals.md — только через инструменты целей (core/goals.py пишет файл сам,
# в обход check_writable): иначе агент стирает список целей через write_file.
GOALS_WRITE_DENIED = (
    "state/goals.md меняется только через add_goal / goal_done / goal_block / goal_unblock"
)

_WRITABLE = tuple(d.lower() for d in config.WRITABLE_DIRS)
_PROTECTED_DIRS = tuple(d.lower() for d in config.PROTECTED_DIRS)
_PROTECTED_FILES = tuple(f.lower() for f in config.PROTECTED_ROOT_FILES)
_READ_DENIED = tuple(p.lower() for p in config.READ_DENIED_PREFIXES)
_SKIP_DIRS = set(config.IGNORED_DIR_NAMES)

# Голые имена, которые всегда принадлежат state/ (даже пока файла там нет).
_DEFAULT_STATE_PATHS: dict[str, Path] = {
    "goals.md": config.GOALS_FILE,
    "memory.json": config.MEMORY_FILE,
    "evolution.json": config.EVOLUTION_LOG_FILE,
    "diary": config.DIARY_DIR,
}


def _err(msg: str) -> str:
    return f"{ERROR_PREFIX}{msg}"


def _norm(path: Path) -> str:
    """Нормализованная строка пути для сравнений (регистр не важен на Windows)."""
    return os.path.normcase(str(path))


def _inside(path: Path, root: Path) -> bool:
    sp, sr = _norm(path), _norm(root)
    if sp == sr:
        return True
    if not sr.endswith(os.sep):
        sr += os.sep
    return sp.startswith(sr)


def _rel(path: Path) -> str:
    """Относительный posix-путь внутри проекта (или путь с ../ для внешних)."""
    try:
        return path.resolve().relative_to(config.BASE_DIR).as_posix()
    except (ValueError, OSError):
        try:
            return Path(os.path.relpath(str(path), str(config.BASE_DIR))).as_posix()
        except (ValueError, OSError):
            return str(path)


def _parts(path: Path) -> list[str]:
    """Компоненты пути относительно корня проекта, в нижнем регистре."""
    try:
        rel = Path(os.path.relpath(_norm(path), _norm(config.BASE_DIR)))
    except ValueError:
        return []
    return [part.lower() for part in rel.parts if part not in (".",)]


def _has_prefix(parts: list[str], prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        need = prefix.split("/")
        if len(parts) >= len(need) and parts[: len(need)] == need:
            return True
    return False


def _resolve_raw(raw: str | Path) -> Path:
    """Простое разрешение пути относительно корня проекта (без эвристик)."""
    p = Path(str(raw).strip()).expanduser()
    if not p.is_absolute():
        p = config.BASE_DIR / p
    try:
        return p.resolve()
    except OSError:
        return p


def check_writable(path: str | Path) -> tuple[bool, str]:
    """Можно ли агенту писать в path. (True, 'ok') или (False, причина)."""
    try:
        p = _resolve_raw(path)
    except (OSError, ValueError) as exc:
        return False, f"некорректный путь: {exc}"
    if not _inside(p, config.BASE_DIR):
        return False, "запрещено: путь за пределами папки monkey/"
    if _norm(p) == _norm(config.BASE_DIR):
        return False, "запрещено: корень проекта менять нельзя"
    for name in _PROTECTED_FILES:
        if _norm(p) == _norm(config.BASE_DIR / name):
            return False, f"запрещено: {name} — защищённый файл"
    if _norm(p) == _norm(config.GOALS_FILE):
        return False, GOALS_WRITE_DENIED
    for stop_path in getattr(config, "STOP_FILES", (config.STOP_FILE,)):
        if _norm(p) == _norm(stop_path):
            return False, f"запрещено: {_rel(stop_path)} — STOP-файл создаёт только человек"
    parts = _parts(p)
    if parts and parts[0] in _PROTECTED_DIRS:
        return False, f"запрещено: папка {parts[0]}/ защищена"
    if not parts or parts[0] not in _WRITABLE:
        return False, "запрещено: писать можно только в workspace/, state/, core/"
    if _has_prefix(parts, _READ_DENIED):
        return False, "запрещено: state/quarantine/ пишет только web.py"
    return True, "ok"


def check_readable(path: str | Path) -> tuple[bool, str]:
    """Можно ли агенту читать path. (True, 'ok') или (False, причина)."""
    try:
        p = _resolve_raw(path)
    except (OSError, ValueError) as exc:
        return False, f"некорректный путь: {exc}"
    if not _inside(p, config.BASE_DIR):
        return False, "запрещено: чтение только внутри папки monkey/"
    parts = _parts(p)
    if _has_prefix(parts, _READ_DENIED):
        return False, "запрещено: state/quarantine/ агенту читать нельзя (только через fetch_url)"
    return True, "ok"


def _resolve_read(raw: str) -> Path:
    """Куда смотрит read_file(path): корень проекта, затем workspace/, затем state/."""
    p = Path(str(raw).strip()).expanduser()
    if p.is_absolute():
        return p.resolve()
    for base in (config.BASE_DIR, config.WORKSPACE_DIR, config.STATE_DIR):
        cand = base / p
        try:
            if cand.exists():
                return cand.resolve()
        except OSError:
            continue
    return (config.BASE_DIR / p).resolve()


def _resolve_write(raw: str) -> Path:
    """Куда смотрит write_file(path).

    - абсолютный путь — как есть (права проверит check_writable);
    - голое имя из _DEFAULT_STATE_PATHS (goals.md, memory.json, evolution.json, diary)
      и путь diary/... — всегда в state/, даже если файла там ещё нет;
    - путь с явным корнем проекта (workspace/, state/, core/, guardian/...) — от корня;
    - голое имя: корень (если существует) -> state/ (если существует) -> workspace/;
    - путь с папками, которых нет в корне: ищем в workspace/, затем в state/,
      иначе workspace/.
    """
    p = Path(str(raw).strip()).expanduser()
    if p.is_absolute():
        return p.resolve()
    key = str(p).lower().replace("\\", "/")
    if key in _DEFAULT_STATE_PATHS:
        return _DEFAULT_STATE_PATHS[key].resolve()
    if p.parts and p.parts[0].lower() == "diary":
        if len(p.parts) == 1:
            return config.DIARY_DIR.resolve()
        return (config.DIARY_DIR / Path(*p.parts[1:])).resolve()
    exact = (config.BASE_DIR / p).resolve()
    first = p.parts[0].lower() if p.parts else ""
    known_top = set(_WRITABLE) | set(_PROTECTED_DIRS) | set(_PROTECTED_FILES)
    if first in known_top:
        return exact
    if len(p.parts) <= 1:
        if exact.exists():
            return exact
        for base in (config.STATE_DIR, config.WORKSPACE_DIR):
            cand = base / p
            if cand.exists():
                return cand.resolve()
        return (config.WORKSPACE_DIR / p).resolve()
    for base in (config.WORKSPACE_DIR, config.STATE_DIR):
        cand = base / p
        try:
            if cand.exists() or cand.parent.exists():
                return cand.resolve()
        except OSError:
            continue
    return (config.WORKSPACE_DIR / p).resolve()


# --- внутренние помощники чтения/записи ---

def _read_text(path: Path) -> str:
    """Читает текст без трансляции переводов строк (newline='')."""
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        return fh.read()


def _atomic_write(target: Path, content: str) -> None:
    """Атомарная запись: временный файл рядом + os.replace."""
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _syntax_error(target: Path, text: str) -> str | None:
    """Текст SyntaxError для .py (compile) или None.

    Проверяем ДО записи на диск: битый .py не сохраняется вообще (v2).
    compile() ловит синтаксис, а ValueError — например, нулевые байты в исходнике.
    """
    if target.suffix.lower() != ".py":
        return None
    try:
        compile(text, str(target), "exec")
    except SyntaxError as exc:
        return f"SyntaxError: {exc.msg} (line {exc.lineno})"
    except ValueError as exc:
        return f"SyntaxError: {exc}"
    return None


def _check_parent(target: Path) -> str | None:
    """Проверяет, что родительская папка внутри разрешённой зоны записи."""
    parent = target.parent
    if parent == config.BASE_DIR:
        return None
    ok, reason = check_writable(parent)
    if ok:
        return None
    return reason


# --- инструменты агента ---

def read_file(path: str, start_line: int = 1, max_lines: int | None = None) -> str:
    """Прочитать текстовый файл. Содержимое отдаётся как есть, без заголовков."""
    try:
        target = _resolve_read(path)
        ok, reason = check_readable(target)
        if not ok:
            return _err(reason)
        if not target.exists():
            return _err(f"файл не найден: {path}")
        if target.is_dir():
            return _err(
                f"{_rel(target)} — это папка, а не файл. Используй list_files(\"{_rel(target)}\")"
            )
        text = _read_text(target)
        lines = text.splitlines(keepends=True)
        total = len(lines)
        if total == 0:
            return ""
        start = max(1, int(start_line or 1))
        limit = int(max_lines or config.READ_FILE_MAX_LINES)
        if limit <= 0:
            limit = config.READ_FILE_MAX_LINES
        chunk = lines[start - 1 : start - 1 + limit]
        out = "".join(chunk)
        kept_lines = len(chunk)
        truncated_chars = False
        if len(out) > config.MAX_FILE_READ_CHARS:
            out = out[: config.MAX_FILE_READ_CHARS]
            truncated_chars = True
        more_lines = start - 1 + kept_lines < total
        if more_lines or truncated_chars:
            next_line = start + kept_lines
            out += (
                f"\n... [обрезано; всего строк {total}, прочитано до строки {next_line - 1}."
                f" Дальше: read_file(path, start_line={next_line})]"
            )
        return out
    except Exception as exc:
        return _err(f"read_file: {type(exc).__name__}: {exc}")


def write_file(path: str, content: str, append: bool = False) -> str:
    """Записать файл (атомарно) или дописать в конец при append=True."""
    try:
        if not isinstance(content, str):
            return _err("content должен быть строкой")
        target = _resolve_write(path)
        ok, reason = check_writable(target)
        if not ok:
            return _err(reason)
        if target.exists() and target.is_dir():
            return _err(f"{_rel(target)} — это папка, а не файл")
        parent_reason = _check_parent(target)
        if parent_reason:
            return _err(parent_reason)
        data = content.encode("utf-8")
        if len(data) > config.MAX_FILE_WRITE_BYTES:
            return _err(
                f"слишком большой файл: {len(data)} байт (лимит {config.MAX_FILE_WRITE_BYTES})"
            )
        existed = target.exists()
        if append and existed:
            # если файл не кончается переводом строки — добавляем его перед вставкой,
            # иначе строки склеиваются: "...fetch_xml.py.[2026-12-17 11:35] Написала..."
            prefix = ""
            try:
                with target.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() > 0:
                        fh.seek(-1, os.SEEK_END)
                        if fh.read(1) != b"\n":
                            prefix = "\n"
            except OSError:
                prefix = ""
            try:
                old_text = _read_text(target)
            except OSError as exc:
                return _err(f"не удалось прочитать {_rel(target)} для append: {exc}")
            compile_err = _syntax_error(target, old_text + prefix + content)
            if compile_err:
                return _err(f"{compile_err} — {_rel(target)} НЕ записан; исправь синтаксис .py")
            with target.open("a", encoding="utf-8", newline="") as fh:
                fh.write(prefix + content)
                fh.flush()
            mode = "append"
        else:
            compile_err = _syntax_error(target, content)
            if compile_err:
                return _err(
                    f"{compile_err} — {_rel(target)} НЕ записан; исправь синтаксис .py "
                    "и повтори write_file (проверить код можно через run_python)"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(target, content)
            mode = "overwrite" if existed else "new"
        lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        return f"ok: {_rel(target)} ({mode}, {len(data)} байт, строк {lines})"
    except Exception as exc:
        return _err(f"write_file: {type(exc).__name__}: {exc}")


def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Заменить old_text на new_text в существующем файле (атомарно)."""
    try:
        if not isinstance(old_text, str) or not old_text:
            return _err("old_text пуст — edit_file нечем заменять")
        if not isinstance(new_text, str):
            return _err("new_text должен быть строкой")
        target = _resolve_write(path)
        ok, reason = check_writable(target)
        if not ok:
            return _err(reason)
        if not target.exists():
            return _err(f"файл не найден: {path} (создавай через write_file)")
        if target.is_dir():
            return _err(f"{_rel(target)} — это папка, а не файл")
        text = _read_text(target)
        count = text.count(old_text)
        if count == 0:
            return _err(
                f"old_text не найден в {_rel(target)} — прочитай файл заново "
                "через read_file. Если нужно много правок — используй write_file(path, "
                "полный_новый_контент) с полной перезаписью файла (append=False)."
            )
        if count > 1 and not replace_all:
            return _err(
                f"old_text встречается {count} раз в {_rel(target)} — уточни фрагмент "
                "или передай replace_all=true"
            )
        if replace_all:
            new_full = text.replace(old_text, new_text)
            replaced = count
        else:
            new_full = text.replace(old_text, new_text, 1)
            replaced = 1
        if len(new_full.encode("utf-8")) > config.MAX_FILE_WRITE_BYTES:
            return _err(
                f"результат слишком большой: {len(new_full.encode('utf-8'))} байт "
                f"(лимит {config.MAX_FILE_WRITE_BYTES})"
            )
        compile_err = _syntax_error(target, new_full)
        if compile_err:
            return _err(
                f"{compile_err} — {_rel(target)} НЕ изменён; исправь синтаксис .py "
                "(проверить код можно через run_python)"
            )
        _atomic_write(target, new_full)
        return f"ok: {_rel(target)} — заменено вхождений: {replaced}"
    except Exception as exc:
        return _err(f"edit_file: {type(exc).__name__}: {exc}")


def delete_file(path: str) -> str:
    """Удалить файл (только файл, не папку)."""
    try:
        target = _resolve_write(path)
        ok, reason = check_writable(target)
        if not ok:
            return _err(reason)
        if not target.exists():
            return _err(f"файл не найден: {path}")
        if target.is_dir():
            return _err(f"{_rel(target)} — это папка; delete_file удаляет только файлы")
        target.unlink()
        return f"ok: удалён {_rel(target)}"
    except Exception as exc:
        return _err(f"delete_file: {type(exc).__name__}: {exc}")


def _walk(dir_path: Path, depth: int, out: list[str], budget: dict) -> None:
    """Рекурсивный обход папки с лимитами; quarantine и служебные папки пропускаются."""
    if budget["left"] <= 0:
        return
    try:
        children = sorted(dir_path.iterdir(), key=lambda c: (c.is_file(), c.name.lower()))
    except OSError as exc:
        out.append(f"{_rel(dir_path)}: ошибка чтения: {exc}")
        return
    for child in children:
        if budget["left"] <= 0:
            budget["truncated"] = True
            return
        try:
            is_dir = child.is_dir()
        except OSError:
            continue
        if is_dir:
            if child.name in _SKIP_DIRS:
                continue
            ok, _ = check_readable(child)
            if not ok:
                continue
            out.append(f"{_rel(child)}/")
            budget["left"] -= 1
            if depth < config.LIST_FILES_MAX_DEPTH:
                _walk(child, depth + 1, out, budget)
        else:
            try:
                size = child.stat().st_size
            except OSError:
                size = -1
            out.append(f"{_rel(child)}  ({size} B)")
            budget["left"] -= 1


def list_files(path: str = ".") -> str:
    """Показать папку рекурсивно (до LIST_FILES_MAX_DEPTH уровней)."""
    try:
        target = _resolve_read(path)
        ok, reason = check_readable(target)
        if not ok:
            return _err(reason)
        if not target.exists():
            return _err(f"путь не найден: {path}")
        if not target.is_dir():
            return _err(f"{_rel(target)} — файл, а не папка. Используй read_file")
        out: list[str] = []
        budget = {"left": config.LIST_FILES_MAX_ENTRIES, "truncated": False}
        _walk(target, 1, out, budget)
        if not out:
            return f"{_rel(target)}: (пусто)"
        text = "\n".join(out)
        if budget["truncated"]:
            text += f"\n... [список обрезан: максимум {config.LIST_FILES_MAX_ENTRIES} записей]"
        return text
    except Exception as exc:
        return _err(f"list_files: {type(exc).__name__}: {exc}")


def create_directory(path: str) -> str:
    """Создать папку (вместе с родителями) в разрешённой зоне."""
    try:
        target = _resolve_write(path)
        ok, reason = check_writable(target)
        if not ok:
            return _err(reason)
        if target.exists():
            if target.is_dir():
                return f"ok: папка уже существует: {_rel(target)}/"
            return _err(f"{_rel(target)} — уже существует как файл")
        parent_reason = _check_parent(target)
        if parent_reason:
            return _err(parent_reason)
        target.mkdir(parents=True, exist_ok=True)
        return f"ok: создана папка {_rel(target)}/"
    except Exception as exc:
        return _err(f"create_directory: {type(exc).__name__}: {exc}")


def resolve_write_rel(path: str) -> str:
    """Куда реально попадёт write_file(path): относительный posix-путь от корня проекта.

    Нужно для activity-журнала и отчёта (канонический путь вместо сырого аргумента).
    """
    try:
        return _rel(_resolve_write(str(path)))
    except Exception:
        return str(path)


def resolve_read_rel(path: str) -> str:
    """Куда реально смотрит read_file(path): относительный posix-путь от корня проекта."""
    try:
        return _rel(_resolve_read(str(path)))
    except Exception:
        return str(path)


__all__ = [
    "ERROR_PREFIX",
    "GOALS_WRITE_DENIED",
    "check_writable",
    "check_readable",
    "read_file",
    "write_file",
    "edit_file",
    "delete_file",
    "list_files",
    "create_directory",
    "resolve_write_rel",
    "resolve_read_rel",
]
