"""Красивая консоль (шаг 6): ANSI, префикс [HH:MM:SS], маркеры, баннер.

Один и тот же формат у core/agent.py и guardian.py. Маркеры — НЕ эмодзи
(кодировка консоли их ломает): ▸ → ← ✎ ✓ ✖ ★ ↺ ⚠ ⏸ ↻.

Цвета включаются только для настоящего терминала (sys.stdout.isatty()) и
только если удалось включить ANSI (на Windows — SetConsoleMode +
ENABLE_VIRTUAL_TERMINAL_PROCESSING). Не получилось — тот же текст без цветов.
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import os
import sys

STD_OUTPUT_HANDLE = -11
STD_INPUT_HANDLE = -10
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080

RESET = "\033[0m"
COLORS: dict[str, str] = {
    "dim": "\033[2m",
    "blue": "\033[34m",
    "green": "\033[32m",
    "red": "\033[31m",
    "yellow": "\033[33m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
}

# Маркеры (НЕ эмодзи).
M_CYCLE = "▸"
M_TOOL = "→"
M_RESULT = "←"
M_WRITE = "✎"
M_OK = "✓"
M_ERROR = "✖"
M_EVOLUTION = "★"
M_ROLLBACK = "↺"
M_SWITCH = "⚠"
M_IDLE = "⏸"
M_RESTART = "↻"

_state: dict[str, bool] = {"ready": False, "color": False}


def _enable_ansi_windows() -> bool:
    """Включить обработку ANSI-последовательностей в консоли Windows (ctypes)."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetStdHandle.argtypes = [ctypes.c_int]
        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if not handle or handle == ctypes.c_void_p(-1).value:
            return False
        kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            return False
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(
            ctypes.c_void_p(handle), mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        ))
    except Exception:
        return False


def _disable_quickedit_windows() -> bool:
    """Выключить QuickEdit в консоли Windows.

    С включённым QuickEdit случайный клик мышью по окну останавливает вывод
    (консоль уходит в режим выделения) — и агент, и страж «зависают» на печати.
    Best-effort: при любой ошибке просто возвращаем False.
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetStdHandle.argtypes = [ctypes.c_int]
        handle = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        if not handle or handle == ctypes.c_void_p(-1).value:
            return False
        kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            return False
        if not mode.value & ENABLE_QUICK_EDIT_MODE:
            return True
        new_mode = (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
        return bool(kernel32.SetConsoleMode(ctypes.c_void_p(handle), new_mode))
    except Exception:
        return False


def setup() -> bool:
    """Настроить stdout (utf-8), консоль Windows и решить, можно ли печатать цвета."""
    if _state["ready"]:
        return _state["color"]
    _state["ready"] = True
    _state["color"] = False
    try:
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if os.environ.get("NO_COLOR"):
        return _state["color"]
    try:
        if not sys.stdout.isatty():
            return _state["color"]
    except Exception:
        return _state["color"]
    if os.name == "nt":
        _disable_quickedit_windows()
        _state["color"] = _enable_ansi_windows()
    else:
        _state["color"] = os.environ.get("TERM", "") not in ("", "dumb")
    return _state["color"]


def colors_enabled() -> bool:
    """Включены ли цвета (с ленивой инициализацией)."""
    return setup()


def _stamp() -> str:
    """Префикс времени [HH:MM:SS] для каждой строки."""
    return f"[{_dt.datetime.now().strftime('%H:%M:%S')}]"


def line(text: str, color: str | None = None) -> None:
    """Напечатать строку '[HH:MM:SS] text' (с цветом, если он доступен)."""
    setup()
    body = f"{_stamp()} {text}"
    code = COLORS.get(color or "")
    if _state["color"] and code:
        print(f"{code}{body}{RESET}", flush=True)
    else:
        print(body, flush=True)


# --- маркеры ---

def cycle(n: int) -> None:
    """▸ cycle N (тусклый)."""
    line(f"{M_CYCLE} cycle {n}", "dim")


def tool(name: str, args: str = "") -> None:
    """→ tool name(args) (синий)."""
    line(f"{M_TOOL} tool {name}({args})", "blue")


def result(chars: int) -> None:
    """← result (N chars) (тусклый)."""
    line(f"{M_RESULT} result ({int(chars)} chars)", "dim")


def write(name: str, path: str) -> None:
    """✎ write_file(path) (зелёный)."""
    line(f"{M_WRITE} {name}({path})", "green")


def ok(text: str = "") -> None:
    """✓ ok (зелёный)."""
    line(f"{M_OK} ok{(' — ' + text) if text else ''}", "green")


def error(msg: str) -> None:
    """✖ error: ... (красный)."""
    line(f"{M_ERROR} error: {msg}", "red")


def evolution(version: str) -> None:
    """★ EVOLUTION v004 (пурпурный)."""
    line(f"{M_EVOLUTION} EVOLUTION {version}", "magenta")


def rollback(version: str) -> None:
    """↺ ROLLBACK v003 (жёлтый)."""
    line(f"{M_ROLLBACK} ROLLBACK {version}", "yellow")


def switch(from_: str, to: str) -> None:
    """⚠ SWITCH: from → to (жёлтый)."""
    line(f"{M_SWITCH} SWITCH: {from_} → {to}", "yellow")


def stuck(reason: str) -> None:
    """⚠ stuck: reason (жёлтый)."""
    line(f"{M_SWITCH} stuck: {reason}", "yellow")


def idle(n: int | None = None) -> None:
    """⏸ idle (тусклый)."""
    line(f"{M_IDLE} idle{(' #' + str(n)) if n else ''}", "dim")


def restart(text: str = "") -> None:
    """↻ restart (тусклый)."""
    line(f"{M_RESTART} restart{(' — ' + text) if text else ''}", "dim")


def banner(title: str, rows: list[str]) -> None:
    """Рамка при старте агента:
    ┌─ monkey ──────────────────────┐
    │ model: qwen2.5:7b             │
    │ version: v003                 │
    │ workspace: 12 files, 3 goals  │
    └───────────────────────────────┘
    """
    setup()
    clean = [str(row) for row in rows] or [""]
    width = max([len(title) + 7] + [len(row) + 4 for row in clean] + [24])
    top = "┌─ " + title + " " + "─" * max(0, width - 5 - len(title)) + "┐"
    bottom = "└" + "─" * (width - 2) + "┘"
    out = [top] + ["│ " + row.ljust(width - 4) + " │" for row in clean] + [bottom]
    print("\n".join(out), flush=True)


__all__ = [
    "COLORS",
    "RESET",
    "M_CYCLE", "M_TOOL", "M_RESULT", "M_WRITE", "M_OK", "M_ERROR",
    "M_EVOLUTION", "M_ROLLBACK", "M_SWITCH", "M_IDLE", "M_RESTART",
    "setup", "colors_enabled", "line", "cycle", "tool", "result", "write",
    "ok", "error", "evolution", "rollback", "switch", "stuck", "idle",
    "restart", "banner",
]
