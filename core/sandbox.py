"""Песочница run_python: запуск Python-кода агента в workspace/ (v2).

Инструмент агента run_python(code, timeout=15):
- cwd = workspace/ (относительные пути читаются от корня workspace);
- PYTHONPATH = workspace/ + workspace/tools/ (там лежит fetch_rss.py);
- окружение минимальное: PATH/SYSTEMROOT/TEMP/TMP + PYTHONIOENCODING=utf-8;
- stdout и stderr обрезаются до SANDBOX_MAX_OUTPUT_CHARS (4000) каждый;
- timeout по умолчанию SANDBOX_TIMEOUT_SEC (15с), потолок SANDBOX_MAX_TIMEOUT_SEC (60с).

run_python() возвращает dict {"ok", "exit_code", "stdout", "stderr"} или {"ok": False, "error"}.
run_python_tool() — строковая обёртка для TOOL_REGISTRY (агент видит её в истории).

Опасные импорты (os.system, subprocess, socket) намеренно НЕ блокируются:
модель не злонамеренна, ограничение только по времени.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

import config

DEFAULT_TIMEOUT_SEC = int(getattr(config, "SANDBOX_TIMEOUT_SEC", 15))
MAX_TIMEOUT_SEC = int(getattr(config, "SANDBOX_MAX_TIMEOUT_SEC", 60))
MAX_OUTPUT_CHARS = int(getattr(config, "SANDBOX_MAX_OUTPUT_CHARS", 4000))


def _clamp_timeout(timeout: Any) -> int:
    """Привести timeout к целому в диапазоне [1, MAX_TIMEOUT_SEC] (мусор → default)."""
    try:
        seconds = int(timeout)
    except (TypeError, ValueError):
        seconds = DEFAULT_TIMEOUT_SEC
    if seconds <= 0:
        seconds = DEFAULT_TIMEOUT_SEC
    return max(1, min(seconds, MAX_TIMEOUT_SEC))


def _sandbox_env() -> dict[str, str]:
    """Минимальное окружение подпроцесса: без секретов и пользовательских переменных."""
    workspace = str(config.WORKSPACE_DIR)
    tools_dir = str(config.WORKSPACE_DIR / "tools")
    return {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONPATH": workspace + os.pathsep + tools_dir,
    }


def run_python(code: str, timeout: int = DEFAULT_TIMEOUT_SEC) -> dict:
    """Запустить Python-код в workspace/. Вернуть dict с ok/exit_code/stdout/stderr или error."""
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "error": "пустой code"}
    seconds = _clamp_timeout(timeout)
    try:
        config.WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"workspace недоступен: {exc}"}
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(config.WORKSPACE_DIR),
            env=_sandbox_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=seconds,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {seconds}s"}
    except Exception as exc:  # OSError и прочее — не роняем агента
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": (proc.stdout or "")[:MAX_OUTPUT_CHARS],
        "stderr": (proc.stderr or "")[:MAX_OUTPUT_CHARS],
    }


def run_python_tool(code: str, timeout: int = DEFAULT_TIMEOUT_SEC) -> str:
    """Инструмент агента run_python: dict из run_python() → строка для истории."""
    result = run_python(code, timeout)
    if "error" in result:
        return f"ERROR: run_python: {result['error']}"
    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    parts = [f"exit_code: {result.get('exit_code')}"]
    if stdout:
        parts.append(f"stdout:\n{stdout.rstrip()}")
    if stderr:
        parts.append(f"stderr:\n{stderr.rstrip()}")
    if not stdout and not stderr:
        parts.append("(пустой вывод)")
    text = "\n".join(parts)
    if result.get("ok"):
        return f"ok: {text}"
    return f"ERROR: run_python: {text}"


__all__ = ["run_python", "run_python_tool", "DEFAULT_TIMEOUT_SEC", "MAX_TIMEOUT_SEC",
           "MAX_OUTPUT_CHARS"]
