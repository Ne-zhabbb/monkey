"""Страж агента Обезьяна (шаг 4; шаг 6 — снимки, чистота, отчёт).

Запуск:
    python guardian.py                    — основной цикл наблюдения за агентом
    python guardian.py --freeze-hashes    — пересчитать хэши защищённых файлов
                                            (только если logs/agent.pid отсутствует)
    python guardian.py --snapshot "зачем" — снимок core/ → versions/vNNN + current.txt
                                            + _last_good (только без logs/agent.pid)
    python guardian.py --check-clean      — проверить чистоту проекта перед запуском
    python guardian.py --report [YYYY-MM-DD] — отчёт logs/report_YYYY-MM-DD.md

Что делает страж:
- готовит versions/: init (снимок исходного core/), v001, _last_good, current.txt;
- создаёт state/goals.md с шаблоном, если файла нет;
- git init в workspace/ при первом старте;
- запускает агента подпроцессом (python -m core.agent): его цветной вывод идёт
  прямо в консоль, свой лог страж пишет в logs/supervisor.log;
- раз в GUARDIAN_POLL_SEC проверяет STOP-файл и state/evolve_requested.json;
- evolve_requested.json → если core/ не менялся (no changes) — отклоняет без
  тестов/снимка и пишет feedback агенту (state/evolve_feedback.txt); иначе
  мягко останавливает агента → guardian/tests.py → принимает новую версию
  (versions/vNNN + current.txt + _last_good) или откатывает core/ к _last_good/
  → перезапускает агента;
- STOP-файл → мягкая остановка агента + отчёт logs/report_YYYY-MM-DD.md + git commit → выход;
- Ctrl+C → мягкая остановка агента + git commit → выход;
- MAX_CONSECUTIVE_FAILURES падений агента подряд или MAX_ROLLBACKS откатов → останов;
- события стража (эволюции, откаты, снимки) пишутся в logs/activity_YYYY-MM-DD.jsonl.

Этот файл защищён: его хэш лежит в guardian/invariants.HASHES, а tools.check_writable
не даёт агенту в него писать.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_BASE_DIR = Path(__file__).resolve().parent
if str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))

import config  # noqa: E402
from core import activity, console  # noqa: E402
from guardian import invariants  # noqa: E402

GOALS_TEMPLATE = "# Цели\n\n- [ ] #1 ...\n"
VERSION_DIR_RE = re.compile(r"^v(\d{3})$")


# --- время, лог, атомарная запись ---

def _now_iso() -> str:
    """ISO-время с точностью до секунды."""
    return _dt.datetime.now().isoformat(timespec="seconds")


def _ts() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str, color: str | None = None) -> None:
    """Строка в logs/supervisor.log и в stdout (сначала файл — консоль может замереть)."""
    line = f"[{_ts()}] {msg}"
    try:
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with config.SUPERVISOR_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    console.line(msg, color)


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


def _tail_lines(path: Path, count: int) -> str:
    """Последние count строк текстового файла (или пустая строка)."""
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[-count:]) if lines and count > 0 else ""


# --- версии core/ (versions/init, vNNN, _last_good, current.txt) ---

def _ignore_pycache() -> Any:
    return shutil.ignore_patterns("__pycache__", "*.pyc")


def _version_dirs() -> list[Path]:
    """Все версии вида vNNN в versions/ (отсортированы по имени)."""
    if not config.VERSIONS_DIR.is_dir():
        return []
    return sorted(
        p for p in config.VERSIONS_DIR.iterdir()
        if p.is_dir() and VERSION_DIR_RE.match(p.name)
    )


def current_version() -> str | None:
    """Имя текущей версии из versions/current.txt (или None)."""
    try:
        text = config.CURRENT_VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _write_current_version(name: str) -> None:
    _atomic_write_text(config.CURRENT_VERSION_FILE, name + "\n")


def _next_version_name() -> str:
    """Следующее имя версии: v001 → v002 → ..."""
    nums = [int(VERSION_DIR_RE.match(p.name).group(1)) for p in _version_dirs()]  # type: ignore[union-attr]
    return f"v{max(nums, default=0) + 1:03d}"


def snapshot_core(version_name: str, reason: str = "", parent: str = "") -> Path:
    """Сделать снимок core/ в versions/<version_name>/ (+ meta.json)."""
    dest = config.VERSIONS_DIR / version_name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(config.CORE_DIR, dest, ignore=_ignore_pycache())
    meta = {
        "version": version_name,
        "created": _now_iso(),
        "reason": reason,
        "parent": parent or "",
    }
    _atomic_write_text(dest / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return dest


def _replace_core_from(version_dir: Path) -> None:
    """Полностью заменить содержимое core/ копией из версии (кроме __pycache__)."""
    core = config.CORE_DIR
    if core.is_dir():
        for child in list(core.iterdir()):
            if child.name == "__pycache__":
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    shutil.copytree(
        version_dir, core, dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "meta.json"),
    )


def init_versions() -> None:
    """Первичная раскладка versions/: init, v001, _last_good, current.txt."""
    config.VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    dirs = _version_dirs()
    if not dirs:
        log("versions: первичная инициализация (init, v001, _last_good, current.txt)")
        snapshot_core("init", reason="снимок исходного core/ при первом запуске стража")
        snapshot_core("v001", reason="первая версия core/")
        snapshot_core("_last_good", reason="последняя заведомо рабочая версия")
        _write_current_version("v001")
        return
    ver = current_version()
    if ver is None or not (config.VERSIONS_DIR / ver).is_dir():
        ver = dirs[-1].name
        _write_current_version(ver)
        log(f"versions: current.txt восстановлен → {ver}")
    if not config.LAST_GOOD_DIR.is_dir():
        log(f"versions: _last_good/ отсутствует — копирую из {ver}")
        shutil.copytree(config.VERSIONS_DIR / ver, config.LAST_GOOD_DIR, ignore=_ignore_pycache())


def _tree_digest(root: Path) -> dict[str, str]:
    """{относительный путь: sha256} для всех .py дерева (без __pycache__)."""
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        out[path.relative_to(root).as_posix()] = invariants.sha256_file(path)
    return out


def core_matches_last_good() -> bool:
    """Совпадает ли текущий core/ с versions/_last_good/ по .py-файлам."""
    if not config.LAST_GOOD_DIR.is_dir():
        return True
    return _tree_digest(config.CORE_DIR) == _tree_digest(config.LAST_GOOD_DIR)


def check_no_changes() -> bool:
    """True — агент не менял core/ (core/*.py совпадают с versions/_last_good/).

    Если _last_good/ отсутствует — сравнивать не с чем, считаем «есть изменения»
    (False): страж идёт прежним путём (тесты → accept/rollback).
    """
    if not config.LAST_GOOD_DIR.is_dir():
        return False
    return core_matches_last_good()


def _tree_diff(left: Path, right: Path) -> list[str]:
    """Отличия .py-деревьев: ['file.py (изменён)', 'x.py (только в core/)', ...]."""
    dl, dr = _tree_digest(left), _tree_digest(right)
    out: list[str] = []
    for name in sorted(set(dl) | set(dr)):
        if dl.get(name) == dr.get(name):
            continue
        if name not in dr:
            out.append(f"{name} (только в {left.name}/)")
        elif name not in dl:
            out.append(f"{name} (только в {right.name}/)")
        else:
            out.append(f"{name} (изменён)")
    return out


def rollback_to_last_good(reason: str) -> None:
    """Вернуть core/ к копии из versions/_last_good/."""
    if not config.LAST_GOOD_DIR.is_dir():
        log("откат невозможен: versions/_last_good/ отсутствует")
        return
    _replace_core_from(config.LAST_GOOD_DIR)
    log(f"core/ восстановлен из _last_good/ ({reason})")


# --- state/goals.md, state/evolution.json, git в workspace/ ---

def ensure_goals() -> None:
    """Создать state/goals.md с шаблоном, если файла нет."""
    if config.GOALS_FILE.exists():
        return
    try:
        _atomic_write_text(config.GOALS_FILE, GOALS_TEMPLATE)
        log("создан state/goals.md с шаблоном")
    except OSError as exc:
        log(f"не удалось создать state/goals.md: {exc}")


def load_evolution_log() -> list[dict]:
    """Прочитать state/evolution.json (список событий)."""
    try:
        if config.EVOLUTION_LOG_FILE.is_file():
            data = json.loads(config.EVOLUTION_LOG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [e for e in data if isinstance(e, dict)]
    except (OSError, ValueError):
        pass
    return []


def append_evolution_event(event: str, **fields: Any) -> None:
    """Дописать событие в state/evolution.json (атомарно)."""
    events = load_evolution_log()
    entry: dict[str, Any] = {"ts": _now_iso(), "event": event}
    entry.update(fields)
    events.append(entry)
    try:
        _atomic_write_text(
            config.EVOLUTION_LOG_FILE,
            json.dumps(events, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError as exc:
        log(f"evolution.json не записан: {exc}")


def _git_exe() -> str:
    """Путь к git (на Windows subprocess не всегда находит git по PATH → полный путь)."""
    return shutil.which("git") or "git"


def _git(args: list[str]) -> subprocess.CompletedProcess | None:
    """Выполнить git-команду в workspace/ (ошибки не всплывают)."""
    try:
        return subprocess.run(
            [_git_exe(), *args],
            cwd=str(config.WORKSPACE_DIR),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"git {' '.join(args)}: {type(exc).__name__}: {exc} "
            f"(which={shutil.which('git')!r}, cwd_exists={config.WORKSPACE_DIR.is_dir()})")
        return None


def git_init_workspace() -> None:
    """git init в workspace/ при первом старте (+ локальные user.name/email)."""
    try:
        config.WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log(f"workspace/ не создан: {exc}")
        return
    if not (config.WORKSPACE_DIR / ".git").exists():
        if _git(["init"]) is None:
            return
        log("git: инициализирован репозиторий в workspace/")
    _git(["config", "user.name", "Monkey Guardian"])
    _git(["config", "user.email", "guardian@monkey.local"])


def git_commit(message: str) -> None:
    """Закоммитить всё содержимое workspace/ (если есть изменения)."""
    if not (config.WORKSPACE_DIR / ".git").exists():
        git_init_workspace()
    if _git(["add", "-A"]) is None:
        return
    res = _git(["commit", "-m", message])
    if res is not None and res.returncode == 0:
        log(f"git: коммит «{message}»")


# --- тесты стража ---

def run_tests() -> tuple[bool, str]:
    """Прогнать guardian/tests.py подпроцессом. (ok, хвост вывода)."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [sys.executable, str(config.GUARDIAN_DIR / "tests.py")],
            cwd=str(config.BASE_DIR),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=config.TEST_SUBPROCESS_TIMEOUT_SEC,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, f"таймаут тестов > {config.TEST_SUBPROCESS_TIMEOUT_SEC}s"
    except OSError as exc:
        return False, f"не удалось запустить guardian/tests.py: {exc}"
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    lines = [ln for ln in out.strip().splitlines() if ln.strip()]
    tail = "\n".join(lines[-15:])
    return proc.returncode == 0, tail


# --- pid-файл агента ---

def _read_agent_pid() -> int | None:
    """pid из logs/agent.pid (или None)."""
    try:
        text = config.AGENT_PID_FILE.read_text(encoding="utf-8").strip()
        return int(text) if text else None
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс с таким pid. На Windows — через OpenProcess (не os.kill!)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _remove_pid_file() -> None:
    try:
        config.AGENT_PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _remove_stop_flag() -> None:
    """Убрать logs/agent.stop (флаг мягкой остановки агента)."""
    try:
        config.AGENT_STOP_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def active_stop_file() -> Path | None:
    """Первый найденный STOP-файл (корень проекта или state/STOP) или None."""
    for path in config.STOP_FILES:
        try:
            if path.exists():
                return path
        except OSError:
            continue
    return None


def _stop_rel(path: Path) -> str:
    """Относительный путь STOP-файла для логов и отчёта."""
    try:
        return path.relative_to(config.BASE_DIR).as_posix()
    except ValueError:
        return str(path)


def cleanup_stale_pid() -> bool:
    """Убрать протухший logs/agent.pid. True — можно стартовать (живого агента нет)."""
    pid = _read_agent_pid()
    if pid is None:
        if config.AGENT_PID_FILE.exists():
            _remove_pid_file()
        return True
    if _pid_alive(pid):
        log(f"отказ: logs/agent.pid указывает на живой процесс pid={pid} — агент уже запущен")
        return False
    log(f"logs/agent.pid протух (pid={pid} не жив) — удаляю")
    _remove_pid_file()
    return True


# --- подпроцесс агента ---

class AgentProcess:
    """Агент под стражем: запуск, мягкая остановка (CTRL_BREAK/SIGINT), перезапуск."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None

    def poll(self) -> int | None:
        """Код возврата, если агент завершился (иначе None)."""
        if self.proc is None:
            return None
        return self.proc.poll()

    def start(self) -> None:
        """Запустить python -m core.agent; его цветной вывод идёт прямо в консоль."""
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        _remove_stop_flag()
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "core.agent"],
            cwd=str(config.BASE_DIR),
            stdin=subprocess.DEVNULL,
            env=env, **kwargs,
        )
        try:
            _atomic_write_text(config.AGENT_PID_FILE, str(self.proc.pid))
        except OSError as exc:
            log(f"logs/agent.pid не записан: {exc}")
        log(f"агент запущен, pid={self.proc.pid}")

    @staticmethod
    def _send_stop_signal(proc: subprocess.Popen) -> None:
        """Мягкий сигнал остановки: CTRL_BREAK_EVENT (Windows) / SIGINT (POSIX).

        Отправка идёт в отдельном потоке с ожиданием 3s: GenerateConsoleCtrlEvent
        на Windows может заблокироваться, а страж не должен из-за этого зависать.
        """
        def _send() -> None:
            try:
                if os.name == "nt":
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    proc.send_signal(signal.SIGINT)
                return
            except (OSError, ValueError):
                pass
            try:
                proc.terminate()
            except OSError:
                pass

        sender = threading.Thread(target=_send, name="agent-stop-signal", daemon=True)
        sender.start()
        sender.join(timeout=3.0)

    def stop(self, timeout: float | None = None) -> None:
        """Мягко остановить агента; если не успел — terminate()/kill()."""
        proc = self.proc
        if proc is None:
            _remove_pid_file()
            return
        if proc.poll() is None:
            # 1) мягкий файл-флаг logs/agent.stop — работает без консоли
            try:
                _atomic_write_text(config.AGENT_STOP_FILE, "stop\n")
            except OSError:
                pass
            deadline = time.time() + (timeout or config.AGENT_STOP_TIMEOUT_SEC)
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.2)
            # 2) сигнал CTRL_BREAK_EVENT/SIGINT — если есть общая консоль
            if proc.poll() is None:
                self._send_stop_signal(proc)
                grace = time.time() + 3.0
                while time.time() < grace and proc.poll() is None:
                    time.sleep(0.2)
            # 3) жёстко: terminate(), затем kill()
            if proc.poll() is None:
                log(f"агент не остановился за {config.AGENT_STOP_TIMEOUT_SEC:.0f}s — terminate()")
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                    except OSError:
                        pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        log(f"агент остановлен (код {proc.returncode})")
        self.proc = None
        _remove_pid_file()
        _remove_stop_flag()

    def restart(self) -> None:
        """Остановить агента, подождать AGENT_RESTART_DELAY_SEC и запустить снова."""
        self.stop()
        time.sleep(config.AGENT_RESTART_DELAY_SEC)
        self.start()

    def forget(self) -> None:
        """Забыть завершившийся процесс и убрать pid-файл."""
        self.proc = None
        _remove_pid_file()


# --- watchdog'и главного цикла: ollama dead (exit 42) и застой активности ---

AGENT_EXIT_OLLAMA_DEAD = 42       # core/agent.py: 3 ошибки запроса к Ollama подряд


def _now_iso_ms() -> str:
    """ISO-время с миллисекундами — тот же формат, что поле t в activity.jsonl."""
    return _dt.datetime.now().isoformat(timespec="milliseconds")


def _write_review_request(reason: str) -> None:
    """Создать state/review_requested.json: {"reason", "at"} — просьба о разборе человеком."""
    try:
        _atomic_write_text(
            config.REVIEW_REQUEST_FILE,
            json.dumps({"reason": reason, "at": _now_iso()}, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError as exc:
        log(f"review_requested.json не записан: {exc}")


def _latest_activity_file() -> Path | None:
    """Самый свежий logs/activity_*.jsonl по mtime (None — файлов нет)."""
    best: Path | None = None
    best_mtime = -1.0
    for path in config.LOGS_DIR.glob("activity_*.jsonl"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def _activity_mtime() -> float | None:
    """mtime самого свежего activity-лога (None — логов нет)."""
    path = _latest_activity_file()
    if path is None:
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _ollama_ok_since(since_iso: str) -> bool:
    """True, если после since_iso агент прожил цикл, а «ollama недоступна» в activity не было."""
    path = _latest_activity_file()
    if path is None:
        return False
    events = [ev for ev in activity.read_events(path)
              if isinstance(ev.get("t"), str) and ev["t"] >= since_iso]
    has_cycle = any(ev.get("type") == "cycle" and int(ev.get("n") or 0) >= 1 for ev in events)
    ollama_error = any(ev.get("type") == "error" and "ollama недоступна" in str(ev.get("msg") or "")
                       for ev in events)
    return has_cycle and not ollama_error


def _unload_ollama_model() -> None:
    """`ollama stop <модель>` — выгрузить модель из памяти. Любые ошибки игнорируются."""
    exe = shutil.which("ollama")
    if not exe:
        log("ollama stop: бинарь ollama не найден в PATH — пропускаю", "yellow")
        return
    try:
        res = subprocess.run([exe, "stop", config.MODEL], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"ollama stop {config.MODEL}: не вышло ({type(exc).__name__}: {exc}) — игнорирую", "yellow")
        return
    log(f"ollama stop {config.MODEL}: код {res.returncode}")


def _terminate_agent(agent: AgentProcess) -> None:
    """Жёстко погасить зависшего агента: terminate(), через AGENT_TERMINATE_GRACE_SEC — kill()."""
    proc = agent.proc
    if proc is None:
        agent.forget()
        return
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        deadline = time.time() + config.AGENT_TERMINATE_GRACE_SEC
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.2)
        if proc.poll() is None:
            log(f"watchdog: агент жив через {config.AGENT_TERMINATE_GRACE_SEC:.0f}s после terminate — kill()")
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    log(f"watchdog: агент снят принудительно (код {proc.returncode})")
    agent.forget()


def _activity_stalled(agent: AgentProcess, started_at: float, now: float | None = None) -> bool:
    """Застой: агент жив и работает дольше ACTIVITY_WATCHDOG_SEC, а activity.jsonl не растёт."""
    if agent.proc is None or agent.poll() is not None:
        return False
    now = time.time() if now is None else now
    limit = config.ACTIVITY_WATCHDOG_SEC
    if now - started_at <= limit:
        return False
    mtime = _activity_mtime()
    if mtime is None:
        return True  # activity-лога нет вообще, хотя агент живёт дольше порога
    return now - mtime > limit


# --- отчёт logs/report_YYYY-MM-DD.md ---

def _workspace_stats(limit: int) -> list[tuple[str, int]]:
    """Топ файлов workspace/ по размеру (без .git): [(путь, байт)]."""
    rows: list[tuple[str, int]] = []
    if not config.WORKSPACE_DIR.is_dir():
        return rows
    for path in config.WORKSPACE_DIR.rglob("*"):
        if not path.is_file():
            continue
        if ".git" in path.parts or "__pycache__" in path.parts:
            continue
        try:
            rows.append((path.relative_to(config.WORKSPACE_DIR).as_posix(), path.stat().st_size))
        except OSError:
            continue
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows[:limit]


DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _human_size(size: int) -> str:
    """Размер в человекочитаемом виде: 512 B / 1.2 KB / 3.4 MB."""
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _workspace_totals() -> tuple[int, int]:
    """(файлов, байт) в workspace/ без .git и __pycache__."""
    files = 0
    total = 0
    try:
        for path in config.WORKSPACE_DIR.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            files += 1
            try:
                total += path.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return files, total


def _short_time(value: Any) -> str:
    """'2026-12-17T08:41:04.123' → '08:41:04' (для строк Timeline)."""
    text = str(value or "")
    if "T" in text:
        return text.split("T", 1)[1][:8]
    return text[-8:] or "?"


def _latest_diary_file() -> Path | None:
    """Самый свежий файл дневника state/diary/*.md (или None)."""
    try:
        files = sorted(p for p in config.DIARY_DIR.glob("*.md") if p.is_file())
    except OSError:
        return None
    return files[-1] if files else None


def last_diary_entry() -> str:
    """Последняя запись (блок «## ...») последнего файла дневника — дословно."""
    path = _latest_diary_file()
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    blocks = [b.strip() for b in re.split(r"(?m)^(?=## )", text) if b.strip()]
    return blocks[-1] if blocks else ""


def _unique_errors(events: list[dict]) -> list[tuple[str, int]]:
    """Уникальные тексты ошибок из activity: [(msg, сколько раз)] — частые сверху."""
    counts: dict[str, int] = {}
    for ev in events:
        if ev.get("type") != "error":
            continue
        msg = str(ev.get("msg") or "").strip() or "(без текста)"
        counts[msg] = counts.get(msg, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


REPORT_SUBSTANTIVE_FILE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})
REPORT_SUBSTANTIVE_OTHER_TOOLS = frozenset(
    {"searxng_search", "fetch_url", "use_context7", "request_evolution"}
)


def _action_stats(events: list[dict]) -> tuple[int, int]:
    """(содержательных, пустых) действий по tool-событиям activity.

    Содержательное: запись в workspace/ (write/edit/delete) или web/context7/эволюция.
    Пустое: всё остальное (typewriter, diary, read_file, goals, list_files, ...).
    """
    total = 0
    substantive = 0
    for ev in events:
        if ev.get("type") != "tool":
            continue
        total += 1
        name = str(ev.get("name") or "")
        path = str(ev.get("path") or "").replace("\\", "/").lower()
        if name in REPORT_SUBSTANTIVE_FILE_TOOLS and path.startswith("workspace/"):
            substantive += 1
        elif name in REPORT_SUBSTANTIVE_OTHER_TOOLS:
            substantive += 1
    return substantive, total - substantive


# --- запись отчёта ---

def _timeline_lines(events: list[dict]) -> list[str]:
    """Строки Timeline: все события activity, кроме служебных cycle."""
    out: list[str] = []
    for ev in events:
        kind = str(ev.get("type") or "")
        if kind == "cycle":
            continue
        ts = _short_time(ev.get("t"))
        if kind == "tool":
            mark = "ok" if ev.get("ok", True) else "FAIL"
            out.append(f"- {ts} tool {ev.get('name', '?')} {ev.get('path', '')} "
                       f"[{mark}, {ev.get('ms', 0)} ms]")
        elif kind == "diary":
            out.append(f"- {ts} diary {ev.get('file', '')}")
        elif kind == "switch":
            out.append(f"- {ts} switch: {ev.get('from', '')} → {ev.get('to', '')}")
        elif kind == "stuck":
            out.append(f"- {ts} stuck: {ev.get('reason', '')}")
        elif kind == "idle":
            out.append(f"- {ts} idle #{ev.get('n', '')}")
        elif kind == "busywork":
            out.append(f"- {ts} busywork #{ev.get('n', '')}")
        elif kind == "error":
            out.append(f"- {ts} error: {ev.get('msg', '')}")
        elif kind == "evolution":
            ver = f" {ev.get('version')}" if ev.get("version") else ""
            out.append(f"- {ts} evolution: {ev.get('result', '')}{ver}")
        elif kind == "rollback":
            out.append(f"- {ts} rollback: → {ev.get('to', '')} ({ev.get('reason', '')})")
        else:
            out.append(f"- {ts} {kind or '?'}")
    return out


def _report_stats(events: list[dict]) -> list[str]:
    """Сводка по activity: циклы, инструменты, дневник, переключения, ошибки, эволюции."""
    def of(kind: str) -> list[dict]:
        return [ev for ev in events if ev.get("type") == kind]

    cycles = of("cycle")
    idle = [ev for ev in cycles if ev.get("idle")]
    tools = of("tool")
    tool_fail = [ev for ev in tools if not ev.get("ok", True)]
    errors = of("error")
    substantive, empty = _action_stats(events)
    stop_path = active_stop_file()
    return [
        f"- Циклов: {len(cycles)} (холостых: {len(idle)})",
        f"- Вызовов инструментов: {len(tools)} (ошибок: {len(tool_fail)})",
        f"- Содержательных действий: {substantive} (write/edit workspace, web, context7, evolution)",
        f"- Пустых действий: {empty} (typewriter, diary, read_file, goals)",
        f"- Записей в дневник: {len(of('diary'))}",
        f"- Переключений цели: {len(of('switch'))}, застреваний: {len(of('stuck'))}",
        f"- Ошибок: {len(errors)} (уникальных: {len(_unique_errors(events))})",
        f"- Эволюций: {len(of('evolution'))}, откатов: {len(of('rollback'))}",
        f"- STOP-файл: {('есть (' + _stop_rel(stop_path) + ')') if stop_path else 'нет'}",
    ]


def _notes_for_human(events: list[dict] | None = None) -> list[str]:
    """Заметки для человека: что требует внимания перед следующим запуском."""
    notes: list[str] = []
    substantive, empty = _action_stats(events or [])
    total = substantive + empty
    if total and substantive * 10 < total:
        notes.append(f"ВНИМАНИЕ: мало содержательных действий ({substantive} из {total}). "
                     f"Возможна busywork loop.")
    stop_path = active_stop_file()
    if stop_path:
        notes.append(f"STOP-файл на месте ({_stop_rel(stop_path)}) — удали его перед следующим запуском.")
    if config.AGENT_PID_FILE.exists():
        notes.append("logs/agent.pid на месте — агент или страж мог остаться запущенным.")
    if config.EVOLVE_REQUEST_FILE.exists():
        notes.append("state/evolve_requested.json ждёт обработки стражем.")
    if config.REVIEW_REQUEST_FILE.exists():
        notes.append("state/review_requested.json ждёт взгляда человека.")
    if config.LAST_GOOD_DIR.is_dir() and not core_matches_last_good():
        notes.append("core/ отличается от versions/_last_good/ — сделай --snapshot или откатись.")
    _, total = _workspace_totals()
    if total > int(config.WORKSPACE_REPORT_WARN_MB) * 1024 * 1024:
        notes.append(f"workspace/ больше {config.WORKSPACE_REPORT_WARN_MB} MB "
                     f"(сейчас {_human_size(total)}).")
    if memory_nonempty():
        notes.append("state/memory.json не пуст — для чистого старта убери его в .bak.")
    return notes


# --- запись отчёта (продолжение) ---

def _git_log_oneline(limit: int = 10) -> list[str]:
    """'git log --oneline' в workspace/ или [] (нет репозитория / нет git / ошибка)."""
    if not (config.WORKSPACE_DIR / ".git").exists():
        return []
    res = _git(["log", "--oneline", f"-{limit}"])
    if res is None or res.returncode != 0:
        return []
    return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]


def build_report(reason: str = "", day: str | None = None) -> str:
    """Текст отчёта за день: секции в фиксированном порядке, пустые — «—»."""
    now = _dt.datetime.now()
    day = day or now.strftime("%Y-%m-%d")
    events = activity.read_events(activity.activity_path(day))
    lines: list[str] = [
        f"# Отчёт Обезьяны — {day}",
        "",
        f"- Причина остановки: {reason or '—'}",
        f"- Время отчёта: {now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- Версия: {current_version() or '—'}",
    ]
    lines.extend(_report_stats(events))
    lines.append("")

    lines += ["## Timeline", ""]
    lines.extend(_timeline_lines(events) or ["—"])
    lines.append("")

    lines += [f"## Файлы (топ {config.REPORT_FILES_TOP} по размеру)", ""]
    stats = _workspace_stats(config.REPORT_FILES_TOP)
    lines.extend([f"- {rel} ({_human_size(size)})" for rel, size in stats] or ["—"])
    lines.append("")

    lines += ["## Дневник — последняя запись", ""]
    diary_path = _latest_diary_file()
    entry = last_diary_entry()
    if entry:
        lines.append(f"Файл: state/diary/{diary_path.name if diary_path else '?'}")
        lines.append("")
        lines.append(entry)
    else:
        lines.append("—")
    lines.append("")

    lines += ["## Ошибки (уникальные)", ""]
    unique = _unique_errors(events)
    lines.extend([f"- [{count}×] {msg}" for msg, count in unique] or ["—"])
    lines.append("")

    lines += ["## Эволюции", ""]
    evolution = load_evolution_log()
    if evolution:
        for ev in evolution[-10:]:
            extra = " ".join(str(ev[k]) for k in ("version", "parent", "reason") if ev.get(k))
            lines.append(f"- {ev.get('ts', '?')} {ev.get('event', '?')} {extra}".rstrip())
    else:
        lines.append("—")
    lines.append("")

    lines += ["## Заметки для человека", ""]
    lines.extend([f"- {note}" for note in _notes_for_human(events)] or ["—"])
    lines.append("")

    lines += [f"## {config.TYPEWRITER_FILE.name} — последние "
              f"{config.TYPWRITER_REPORT_TAIL_LINES} строк", ""]
    tail = _tail_lines(config.TYPEWRITER_FILE, config.TYPWRITER_REPORT_TAIL_LINES)
    if tail:
        lines.append("```")
        lines.extend(tail.splitlines())
        lines.append("```")
    else:
        lines.append("—")
    lines.append("")

    lines += ["## Workspace", ""]
    files_n, total = _workspace_totals()
    lines.append(f"- Файлов: {files_n}, суммарно: {_human_size(total)} "
                 f"(порог предупреждения: {config.WORKSPACE_REPORT_WARN_MB} MB)")
    commits = _git_log_oneline()
    if commits:
        lines.append("- git log --oneline:")
        lines.extend(f"  - {commit}" for commit in commits)
    else:
        lines.append("- git log --oneline: — (репозитория нет или git недоступен)")
    lines.append("")
    return "\n".join(lines)


def write_report(reason: str = "", day: str | None = None) -> Path | None:
    """Записать отчёт logs/report_YYYY-MM-DD.md. None — не удалось."""
    day = day or _dt.datetime.now().strftime("%Y-%m-%d")
    if not DAY_RE.match(day):
        log(f"отчёт не записан: неверная дата {day!r} (нужно YYYY-MM-DD)", "red")
        return None
    path = config.LOGS_DIR / f"report_{day}.md"
    try:
        _atomic_write_text(path, build_report(reason, day))
        log(f"отчёт записан: {path.relative_to(config.BASE_DIR).as_posix()}", "green")
        return path
    except OSError as exc:
        log(f"отчёт не записан: {exc}", "red")
        return None



# --- эволюция: evolve_requested.json → тесты → версия/откат → рестарт ---

EVOLVE_NO_CHANGES_LOG = (
    "эволюция отклонена: no changes in core/ — агент должен сам изменить core/ перед вызовом"
)
EVOLVE_NO_CHANGES_FEEDBACK = (
    "request_evolution: ты не изменил core/. Guardian не эволюционирует без изменений. "
    "Сначала write_file или edit_file в core/ — потом снова request_evolution."
)


def _clear_evolve_in_progress() -> None:
    """Снять LOCK request_evolution (state/evolve_in_progress), если существует."""
    try:
        config.EVOLVE_IN_PROGRESS_FILE.unlink(missing_ok=True)
    except OSError as exc:
        log(f"evolve_in_progress не удалён: {exc}")


def _write_evolve_feedback(message: str) -> None:
    """Записать state/evolve_feedback.txt — сообщение агенту (прочитает в начале цикла)."""
    try:
        _atomic_write_text(config.EVOLVE_FEEDBACK_FILE, message + "\n")
    except OSError as exc:
        log(f"evolve_feedback.txt не записан: {exc}")


def handle_evolution(agent: AgentProcess) -> int:
    """Обработать state/evolve_requested.json.

    Порядок: прочитать и удалить запрос → если core/ совпадает с _last_good/
    (no changes) — отклонить без snapshot, тестов и отката, вернуть агенту
    feedback через state/evolve_feedback.txt → иначе git commit → мягко
    остановить агента → guardian/tests.py → принять (versions/vNNN +
    current.txt + _last_good) или откатить core/ к _last_good/ → перезапустить
    агента. LOCK state/evolve_in_progress снимается в finally (в т.ч. при
    исключениях). Возвращает число откатов (0 или 1).
    """
    try:
        return _handle_evolution_inner(agent)
    finally:
        _clear_evolve_in_progress()


def _handle_evolution_inner(agent: AgentProcess) -> int:
    """Тело handle_evolution; LOCK state/evolve_in_progress снимает внешний finally."""
    path = config.EVOLVE_REQUEST_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        log(f"evolve_requested.json не прочитан: {exc}")
        return 0
    try:
        request = json.loads(raw)
        if not isinstance(request, dict):
            request = {}
    except ValueError:
        request = {}
    reason = str(request.get("reason") or "").strip()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log(f"evolve_requested.json не удалён: {exc}")

    log(f"запрос эволюции: {reason[:200] or '(без причины)'}")
    append_evolution_event("request", reason=reason)
    activity.evolution("requested")

    if check_no_changes():
        # агент ничего не менял в core/ — не снимаем snapshot, не гоним тесты,
        # не откатываем; возвращаем feedback агенту и продолжаем работу
        log(EVOLVE_NO_CHANGES_LOG, "yellow")
        append_evolution_event("no_changes", reason=reason)
        activity.evolution("no_changes")
        _write_evolve_feedback(EVOLVE_NO_CHANGES_FEEDBACK)
        return 0

    git_commit(f"перед эволюцией: {reason[:60] or 'без причины'}")

    log("останавливаю агента для тестирования и версионирования...")
    agent.stop()

    ok, tail = run_tests()
    if ok:
        name = _next_version_name()
        parent = current_version() or ""
        snapshot_core(name, reason=reason, parent=parent)
        _write_current_version(name)
        snapshot_core("_last_good", reason=f"{name} прошла тесты", parent=parent)
        append_evolution_event("accept", version=name, reason=reason, tests=tail[-1500:])
        activity.evolution("success", name)
        console.evolution(name)
        log(f"эволюция принята: {name} (тесты зелёные), current.txt → {name}", "magenta")
        time.sleep(config.AGENT_RESTART_DELAY_SEC)
        _clear_evolve_in_progress()  # LOCK снимаем до старта агента (и ещё раз в finally)
        agent.start()
        return 0

    log("тесты красные — откат core/ к _last_good/", "yellow")
    log(tail[-1200:])
    rejected = f"rejected_{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    try:
        snapshot_core(rejected, reason=f"отклонено: {reason[:100]}")
        log(f"снимок отклонённого core/ сохранён: versions/{rejected}")
    except OSError as exc:
        log(f"снимок отклонённого core/ не сохранён: {exc}")
    rollback_to_last_good(f"тесты красные после запроса: {reason[:80] or 'без причины'}")
    append_evolution_event("rollback", reason=reason, rejected=rejected, tests=tail[-1500:])
    activity.evolution("rollback")
    activity.rollback("_last_good", f"тесты красные: {reason[:80] or 'без причины'}")
    console.rollback("_last_good")
    time.sleep(config.AGENT_RESTART_DELAY_SEC)
    _clear_evolve_in_progress()  # LOCK снимаем до старта агента (и ещё раз в finally)
    agent.start()
    return 1


# --- --freeze-hashes ---

def freeze_hashes() -> int:
    """Пересчитать HASHES в guardian/invariants.py. Только без logs/agent.pid."""
    if config.AGENT_PID_FILE.exists():
        print(
            "отказ: logs/agent.pid существует — агент (или страж) запущен. "
            "Останови его и повтори: python guardian.py --freeze-hashes",
            flush=True,
        )
        return 1
    hashes = invariants.compute_hashes(config.BASE_DIR)
    path = config.GUARDIAN_DIR / "invariants.py"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"ошибка: guardian/invariants.py не прочитан: {exc}", flush=True)
        return 1
    body = "HASHES: dict[str, str] = {\n" + "".join(
        f'    "{rel}": "{digest}",\n' for rel, digest in hashes.items()
    ) + "}"
    new_text, count = re.subn(
        r"HASHES: dict\[str, str\] = \{.*?\n\}",
        lambda _m: body,
        text,
        count=1,
        flags=re.DOTALL,
    )
    if count != 1:
        print("ошибка: в guardian/invariants.py не найден блок HASHES", flush=True)
        return 1
    try:
        path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        print(f"ошибка: guardian/invariants.py не записан: {exc}", flush=True)
        return 1
    print("хэши обновлены (guardian/invariants.py):", flush=True)
    for rel, digest in hashes.items():
        print(f"  {rel}: {digest}", flush=True)
    return 0


# --- --snapshot, --check-clean ---

def memory_nonempty() -> bool:
    """state/memory.json существует и содержит что-то кроме пустого {} / []."""
    try:
        text = config.MEMORY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return text not in ("", "{}", "[]", "null")


def make_snapshot(reason: str) -> int:
    """--snapshot: снимок core/ → versions/vNNN (+ meta.json) → current.txt и _last_good/.

    Только без logs/agent.pid: на ходу можно поймать полузаписанный core/.
    """
    if config.AGENT_PID_FILE.exists():
        console.error("logs/agent.pid существует — агент (или страж) запущен, --snapshot отменён")
        return 1
    if not config.CORE_DIR.is_dir():
        console.error("core/ не найден — снимать нечего")
        return 1
    parent = current_version() or ""
    name = _next_version_name()
    try:
        snapshot_core(name, reason=reason, parent=parent)
        _write_current_version(name)
        snapshot_core("_last_good", reason=f"{name}: закреплено вручную (--snapshot)",
                      parent=parent)
    except OSError as exc:
        console.error(f"снимок не создан: {exc}")
        return 1
    append_evolution_event("snapshot", version=name, reason=reason, parent=parent)
    activity.evolution("success", name)
    console.evolution(name)
    console.ok(f"current.txt → {name}, _last_good обновлён")
    return 0


def check_clean() -> int:
    """--check-clean: всё ли готово к запуску. 0 — чисто, 1 — есть проблемы."""
    problems: list[str] = []
    warnings: list[str] = []
    blocked = (
        (config.AGENT_PID_FILE, "logs/agent.pid"),
        (config.EVOLVE_REQUEST_FILE, "state/evolve_requested.json"),
        (config.REVIEW_REQUEST_FILE, "state/review_requested.json"),
    ) + tuple((stop_path, f"STOP-файл ({_stop_rel(stop_path)})")
              for stop_path in config.STOP_FILES)
    for path, label in blocked:
        try:
            rel = path.relative_to(config.BASE_DIR).as_posix()
        except ValueError:
            rel = str(path)
        if path.exists():
            problems.append(f"{label} на месте: {rel}")
        else:
            console.ok(f"нет: {label}")

    if config.LAST_GOOD_DIR.is_dir():
        if core_matches_last_good():
            console.ok("core/ совпадает с versions/_last_good/")
        else:
            diff = _tree_diff(config.CORE_DIR, config.LAST_GOOD_DIR)
            problems.append("core/ отличается от versions/_last_good/: "
                            + (", ".join(diff[:10]) or "?"))
    else:
        warnings.append("versions/_last_good/ отсутствует")

    if memory_nonempty():
        warnings.append("state/memory.json не пуст — перед чистым стартом убери его в .bak")

    for warning in warnings:
        console.line(f"⚠ {warning}", "yellow")
    for problem in problems:
        console.error(problem)
    if problems:
        console.error(f"не чисто: проблем {len(problems)} — исправь перед запуском")
        return 1
    console.ok("чисто — можно запускать (python guardian.py)")
    return 0


# --- CLI и главный цикл стража ---

def _parse_cli(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python guardian.py",
        description="Страж агента Обезьяна: запуск, версии, эволюция, STOP.",
    )
    parser.add_argument(
        "--freeze-hashes",
        action="store_true",
        help="пересчитать хэши защищённых файлов в guardian/invariants.py",
    )
    parser.add_argument(
        "--snapshot",
        nargs="?", const="", default=None, metavar="REASON",
        help="снимок core/ → versions/vNNN + current.txt + _last_good (без запущенного агента)",
    )
    parser.add_argument(
        "--check-clean",
        action="store_true",
        help="проверить чистоту проекта перед запуском (STOP, pid, запросы, core/ = _last_good)",
    )
    parser.add_argument(
        "--report",
        nargs="?", const="", default=None, metavar="YYYY-MM-DD",
        help="записать отчёт logs/report_YYYY-MM-DD.md (по умолчанию — за сегодня)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа стража. 0 — штатный выход, 1 — авария/отказ."""
    args = _parse_cli(argv)
    console.setup()
    if args.freeze_hashes:
        return freeze_hashes()
    if args.snapshot is not None:
        return make_snapshot(args.snapshot.strip() or "ручной снимок (--snapshot)")
    if args.check_clean:
        return check_clean()
    if args.report is not None:
        day = args.report.strip() or _dt.datetime.now().strftime("%Y-%m-%d")
        return 0 if write_report("отчёт запрошен вручную (--report)", day) else 1

    if not cleanup_stale_pid():
        return 1

    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    log("страж запущен")
    stop_path = active_stop_file()
    if stop_path is not None:
        log(f"STOP-файл существует ({_stop_rel(stop_path)}) — не запускаю агента")
        write_report(f"STOP-файл ({_stop_rel(stop_path)}): агент не запускался")
        return 0
    ensure_goals()
    init_versions()
    git_init_workspace()
    _clear_evolve_in_progress()  # страж стартует — незавершённой эволюции нет, lock не нужен

    agent = AgentProcess()
    agent.start()
    failures = 0
    rollbacks = 0
    ollama_dead = 0                      # exit 42 (ollama dead) подряд
    agent_started_iso = _now_iso_ms()
    agent_started_at = time.time()

    try:
        while True:
            time.sleep(config.GUARDIAN_POLL_SEC)

            stop_path = active_stop_file()
            if stop_path is not None:
                log(f"найден STOP-файл ({_stop_rel(stop_path)}) — мягкая остановка агента")
                agent.stop()
                git_commit(f"STOP: остановка агента ({_stop_rel(stop_path)})")
                write_report(f"STOP-файл ({_stop_rel(stop_path)})")
                log("STOP-файл не удалён — удали вручную перед следующим запуском")
                return 0

            if config.EVOLVE_REQUEST_FILE.exists():
                rollbacks += handle_evolution(agent)
                failures = 0
                agent_started_iso, agent_started_at = _now_iso_ms(), time.time()
                if rollbacks > config.MAX_ROLLBACKS:
                    log(f"откатов больше {config.MAX_ROLLBACKS} — аварийная остановка")
                    agent.stop()
                    git_commit("авария: исчерпаны откаты")
                    write_report("аварийная остановка: исчерпаны откаты")
                    return 1

            rc = agent.poll()
            if rc is not None:
                agent.forget()
                if rc == 0:
                    # штатный выход агента (в т.ч. по STOP-файлу) — отчёт и выход, без перезапуска
                    stop_path = active_stop_file()
                    what = "агент вышел штатно (код 0)"
                    if stop_path is not None:
                        what += f", STOP-файл ({_stop_rel(stop_path)})"
                    log(f"{what} — пишу отчёт и выхожу")
                    git_commit(what)
                    write_report(what)
                    return 0
                if rc == AGENT_EXIT_OLLAMA_DEAD:
                    ollama_dead += 1
                    if ollama_dead >= config.MAX_OLLAMA_DEAD_RESTARTS:
                        log(f"ollama dead {ollama_dead} раза подряд — нужен человек", "red")
                        write_report("ollama dead: модель не отвечает, нужен человек")
                        return 1
                    log(f"агент вышел с кодом 42 (ollama dead) — выгружаю модель и перезапускаю "
                        f"через {config.OLLAMA_RESTART_DELAY:.0f}s "
                        f"(ollama dead подряд: {ollama_dead}/{config.MAX_OLLAMA_DEAD_RESTARTS})", "yellow")
                    _unload_ollama_model()
                    time.sleep(config.OLLAMA_RESTART_DELAY)
                    agent_started_iso, agent_started_at = _now_iso_ms(), time.time()
                    agent.start()
                    continue
                failures += 1
                log(f"агент упал (код {rc}), падений подряд: "
                    f"{failures}/{config.MAX_CONSECUTIVE_FAILURES}")
                if failures >= config.MAX_CONSECUTIVE_FAILURES:
                    failures = 0
                    if core_matches_last_good():
                        log("core/ совпадает с _last_good/ — откатывать нечего")
                    else:
                        log("откат core/ к _last_good/ после серии падений")
                        rollback_to_last_good("серия падений агента")
                        append_evolution_event("rollback", reason="серия падений агента")
                        activity.rollback("_last_good", "серия падений агента")
                        console.rollback("_last_good")
                        rollbacks += 1
                    if rollbacks > config.MAX_ROLLBACKS:
                        log(f"откатов больше {config.MAX_ROLLBACKS} — аварийная остановка")
                        git_commit("авария: исчерпаны откаты")
                        write_report("аварийная остановка: исчерпаны откаты")
                        return 1
                time.sleep(config.AGENT_RESTART_DELAY_SEC)
                agent.start()
                agent_started_iso, agent_started_at = _now_iso_ms(), time.time()
                continue

            # счётчик ollama dead сбрасывается, если после рестарта модель ответила
            if ollama_dead > 0 and _ollama_ok_since(agent_started_iso):
                log(f"модель ответила после рестарта — счётчик ollama dead сброшен ({ollama_dead} → 0)")
                ollama_dead = 0

            # watchdog активности: агент жив, но activity.jsonl не растёт дольше ACTIVITY_WATCHDOG_SEC
            if _activity_stalled(agent, agent_started_at):
                minutes = config.ACTIVITY_WATCHDOG_SEC // 60
                log(f"watchdog: активность не растёт {minutes} мин — агент завис, "
                    f"terminate + restart", "yellow")
                _write_review_request(f"no activity {minutes}m")
                _terminate_agent(agent)
                agent_started_iso, agent_started_at = _now_iso_ms(), time.time()
                agent.start()
    except KeyboardInterrupt:
        log("Ctrl+C — мягкая остановка агента")
        try:
            agent.stop()
        except KeyboardInterrupt:
            # повторный Ctrl+C во время остановки: не висим — terminate() и выход
            log("повторный Ctrl+C — terminate() агента и выход", "yellow")
            _terminate_agent(agent)
        git_commit("остановка по Ctrl+C")
        write_report("Ctrl+C")
        return 0


if __name__ == "__main__":
    sys.exit(main())
