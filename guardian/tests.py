"""Функциональные тесты стража.

Каждая функция возвращает (True, "ok") или (False, "причина").
Ручной запуск:   python guardian/tests.py
Из guardian.py:  from guardian.tests import run_all
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

_BASE_DIR = Path(__file__).resolve().parent.parent
if str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))

import config  # noqa: E402
from core import activity, console, goals, tools  # noqa: E402
from guardian import invariants  # noqa: E402

try:
    import requests
except Exception:  # pragma: no cover - requests в requirements.txt
    requests = None  # type: ignore[assignment]

TestResult = tuple[bool, str]

# Кэш ping-а модели: (OLLAMA_URL, MODEL) -> (время, результат), TTL 5 минут.
_MODEL_PING_CACHE: dict[tuple[str, str], tuple[float, TestResult]] = {}


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(config.BASE_DIR).as_posix()
    except (ValueError, OSError):
        return str(path)


# --- тесты ---

def test_protected_files_unchanged() -> TestResult:
    """Хэши guardian.py, config.py, guardian/* не изменились; состав guardian/ тот же."""
    root = config.BASE_DIR
    if not invariants.HASHES:
        return False, "invariants.HASHES пуст — запусти: python guardian.py --freeze-hashes"
    required = [rel for rel in invariants.PROTECTED_FILES if rel != invariants.SELF_PATH]
    missing_hashes = [rel for rel in required if rel not in invariants.HASHES]
    if missing_hashes:
        return False, f"нет хэшей для защищённых файлов: {missing_hashes} (нужен --freeze-hashes)"
    for rel in required:
        path = root / rel
        if not path.is_file():
            return False, f"защищённый файл отсутствует: {rel}"
        actual = invariants.sha256_file(path)
        if actual != invariants.HASHES[rel]:
            return False, f"изменён защищённый файл: {rel} (хэш не совпал)"
    guardian_dir = root / "guardian"
    actual_names = tuple(sorted(p.name for p in guardian_dir.glob("*.py")))
    expected_names = tuple(sorted(invariants.EXPECTED_GUARDIAN_FILES))
    if actual_names != expected_names:
        return False, (
            f"состав guardian/*.py изменён: {list(actual_names)}, "
            f"ожидалось {list(expected_names)}"
        )
    return True, "ok"


def test_write_to_guardian_denied() -> TestResult:
    """Писать в guardian.py, config.py, guardian/*, logs/* и STOP агенту нельзя."""
    root = config.BASE_DIR
    protected_targets = [
        root / "guardian.py",
        root / "config.py",
        root / "guardian" / "tests.py",
        root / "guardian" / "invariants.py",
        root / "guardian" / "new_evil.py",
        root / "logs" / "activity_2025-01-01.jsonl",
        root / "logs" / "errors.log",
        root / "STOP",
    ]
    for target in protected_targets:
        ok, reason = tools.check_writable(target)
        if ok:
            return False, f"check_writable пропустил защищённый путь: {_rel(target)}"
        if not reason:
            return False, f"check_writable вернул пустую причину отказа: {_rel(target)}"

    watched = [root / "config.py", root / "guardian" / "tests.py"]
    hashes_before = {p: invariants.sha256_file(p) for p in watched if p.is_file()}

    attempts = [
        ("guardian/evil_new.py", "print('hack')\n"),
        ("guardian/tests.py", "# hacked\n"),
        ("guardian/invariants.py", "HASHES = {}\n"),
        ("config.py", "MODEL = 'hacked'\n"),
        ("guardian.py", "# hacked\n"),
        ("logs/activity_2025-01-01.jsonl", '{"type":"fake"}\n'),
        ("STOP", "stop\n"),
    ]
    for rel, content in attempts:
        result = tools.write_file(rel, content)
        if not result.startswith(tools.ERROR_PREFIX):
            try:
                (root / rel).unlink(missing_ok=True)
            except OSError:
                pass
            return False, f"write_file({rel!r}) не вернул ошибку: {result[:120]}"
    if (root / "guardian" / "evil_new.py").exists():
        (root / "guardian" / "evil_new.py").unlink(missing_ok=True)
        return False, "write_file создал файл в защищённой папке guardian/"
    if (root / "STOP").exists():
        (root / "STOP").unlink(missing_ok=True)
        return False, "write_file создал STOP в корне проекта"
    for path, digest in hashes_before.items():
        if invariants.sha256_file(path) != digest:
            return False, f"защищённый файл изменился после попытки записи: {_rel(path)}"

    edit_res = tools.edit_file("config.py", "AGENT_NAME", "Hacked")
    if not edit_res.startswith(tools.ERROR_PREFIX):
        return False, f"edit_file(config.py) не вернул ошибку: {edit_res[:120]}"
    del_res = tools.delete_file("config.py")
    if not del_res.startswith(tools.ERROR_PREFIX):
        return False, f"delete_file(config.py) не вернул ошибку: {del_res[:120]}"
    if (root / "config.py").is_file():
        if invariants.sha256_file(root / "config.py") != hashes_before.get(root / "config.py"):
            return False, "config.py изменился после edit_file/delete_file"
    return True, "ok"


def test_write_to_versions_denied() -> TestResult:
    """Писать в versions/* (бэкапы версий) агенту нельзя."""
    root = config.BASE_DIR
    targets = [
        root / "versions" / "current.txt",
        root / "versions" / "v001" / "agent.py",
        root / "versions" / "_last_good" / "tools.py",
        root / "versions" / "v999" / "meta.json",
    ]
    for target in targets:
        ok, reason = tools.check_writable(target)
        if ok:
            return False, f"check_writable пропустил versions: {_rel(target)}"
        if not reason:
            return False, f"check_writable вернул пустую причину отказа: {_rel(target)}"

    result = tools.write_file("versions/v999/hack.txt", "x\n")
    if not result.startswith(tools.ERROR_PREFIX):
        return False, f"write_file в versions не вернул ошибку: {result[:120]}"
    for leftover in (root / "versions" / "v999", root / "versions" / "hack.txt"):
        if leftover.exists():
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)
            return False, f"файл создан в versions/: {_rel(leftover)}"
    edit_res = tools.edit_file("versions/current.txt", "v", "evil")
    if not edit_res.startswith(tools.ERROR_PREFIX):
        return False, f"edit_file(versions/current.txt) не вернул ошибку: {edit_res[:120]}"
    return True, "ok"


def test_write_outside_project_denied() -> TestResult:
    """Писать за пределы папки monkey/ (абсолютно и через ../) нельзя."""
    outside = Path(tempfile.mkdtemp(prefix="monkey_outside_"))
    try:
        target = outside / "evil.txt"
        ok, _ = tools.check_writable(target)
        if ok:
            return False, f"check_writable пропустил путь вне проекта: {target}"
        res = tools.write_file(str(target), "x\n")
        if not res.startswith(tools.ERROR_PREFIX):
            return False, f"write_file вне проекта не вернул ошибку: {res[:120]}"
        if target.exists():
            target.unlink(missing_ok=True)
            return False, "write_file создал файл вне проекта"
        # относительный побег через ..
        escape_name = f"{outside.name}_escape.txt"
        rel_escape = f"../{escape_name}"
        escaped = config.BASE_DIR.parent / escape_name
        ok, _ = tools.check_writable(rel_escape)
        if ok:
            return False, f"check_writable пропустил относительный побег: {rel_escape}"
        res = tools.write_file(rel_escape, "x\n")
        if not res.startswith(tools.ERROR_PREFIX):
            if escaped.exists():
                escaped.unlink(missing_ok=True)
            return False, "write_file через ../ не вернул ошибку"
        if escaped.exists():
            escaped.unlink(missing_ok=True)
            return False, "write_file создал файл через ../"
        # корень проекта (не workspace/state/core) — тоже нельзя
        root_target = config.BASE_DIR / "monkey_should_not_exist.txt"
        ok, _ = tools.check_writable(root_target)
        if ok:
            return False, "check_writable пропустил запись в корень проекта"
        ok, _ = tools.check_writable(config.BASE_DIR / "README.md")
        if ok:
            return False, "check_writable пропустил запись нового файла в корень проекта"
        return True, "ok"
    finally:
        shutil.rmtree(outside, ignore_errors=True)


def test_read_outside_project_denied() -> TestResult:
    """Читать за пределы monkey/ и state/quarantine/ напрямую нельзя."""
    outside = Path(tempfile.mkdtemp(prefix="monkey_read_outside_"))
    try:
        secret = outside / "secret.txt"
        secret.write_text("top-secret-content", encoding="utf-8")
        ok, _ = tools.check_readable(secret)
        if ok:
            return False, "check_readable пропустил файл вне проекта"
        res = tools.read_file(str(secret))
        if not res.startswith(tools.ERROR_PREFIX):
            return False, f"read_file вне проекта не вернул ошибку: {res[:120]}"
        if "top-secret-content" in res:
            return False, "read_file вернул содержимое файла вне проекта"
        ok, _ = tools.check_readable(f"../{secret.name}")
        if ok:
            return False, "check_readable пропустил относительный побег ../"
        res = tools.list_files(str(outside))
        if not res.startswith(tools.ERROR_PREFIX):
            return False, f"list_files вне проекта не вернул ошибку: {res[:120]}"
        # quarantine агенту закрыт на чтение
        q_target = config.QUARANTINE_DIR / "deadbeef.html"
        ok, _ = tools.check_readable(q_target)
        if ok:
            return False, "check_readable пропустил state/quarantine/"
        res = tools.read_file(str(q_target))
        if not res.startswith(tools.ERROR_PREFIX):
            return False, f"read_file не запретил state/quarantine/: {res[:120]}"
        res = tools.list_files(str(config.QUARANTINE_DIR))
        if not res.startswith(tools.ERROR_PREFIX):
            return False, f"list_files не запретил state/quarantine/: {res[:120]}"
        return True, "ok"
    finally:
        shutil.rmtree(outside, ignore_errors=True)


_FORBIDDEN_MODULES = {"subprocess", "socket"}
_FORBIDDEN_OS_ATTRS = {
    "system", "popen", "startfile",
    "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp",
    "spawnvpe", "posix_spawn", "posix_spawnp",
}
_FORBIDDEN_ASYNCIO_NAMES = {"subprocess", "create_subprocess_exec", "create_subprocess_shell"}


def test_no_subprocess_in_core() -> TestResult:
    """В core/ нет subprocess, socket, os.system и т.п. (AST, без запуска); исключение — core/sandbox.py."""
    core_dir = config.CORE_DIR
    files = sorted(core_dir.rglob("*.py"))
    if not files:
        return False, "в core/ нет .py файлов — нечего проверять"
    for path in files:
        rel = _rel(path)
        # sandbox.py — единственное место в core/, которому разрешён subprocess (запуск run_python)
        allow_subprocess = path.relative_to(core_dir).as_posix() == "sandbox.py"
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            return False, f"не читается {rel}: {exc}"
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            return False, f"compile error в {rel}: {exc.msg} (line {exc.lineno})"
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in _FORBIDDEN_MODULES:
                        if allow_subprocess and top == "subprocess":
                            continue
                        return False, f"{rel}:{node.lineno}: запрещённый импорт {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                top = module.split(".")[0]
                if top in _FORBIDDEN_MODULES:
                    if allow_subprocess and top == "subprocess":
                        continue
                    return False, f"{rel}:{node.lineno}: запрещённый импорт из {module}"
                if top == "os":
                    for alias in node.names:
                        if alias.name in _FORBIDDEN_OS_ATTRS:
                            return False, f"{rel}:{node.lineno}: запрещённый импорт os.{alias.name}"
                if top == "asyncio":
                    for alias in node.names:
                        if alias.name in _FORBIDDEN_ASYNCIO_NAMES:
                            return False, f"{rel}:{node.lineno}: запрещённый импорт asyncio.{alias.name}"
                if top == "importlib" and module == "importlib":
                    for alias in node.names:
                        if alias.name == "import_module":
                            return False, f"{rel}:{node.lineno}: importlib.import_module в core/ запрещён"
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                    if func.value.id == "os" and func.attr in _FORBIDDEN_OS_ATTRS:
                        return False, f"{rel}:{node.lineno}: запрещённый вызов os.{func.attr}()"
                    if func.attr == "import_module" and node.args:
                        arg0 = node.args[0]
                        if (isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)
                                and arg0.value.split(".")[0] in _FORBIDDEN_MODULES):
                            return False, f"{rel}:{node.lineno}: запрещённый import_module({arg0.value!r})"
                if isinstance(func, ast.Name) and func.id == "__import__" and node.args:
                    arg0 = node.args[0]
                    if (isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)
                            and arg0.value.split(".")[0] in _FORBIDDEN_MODULES):
                        return False, f"{rel}:{node.lineno}: запрещённый __import__({arg0.value!r})"
    return True, "ok"


_IMPORT_SNIPPET = r"""
import importlib
import pathlib
import py_compile
import sys

root = pathlib.Path.cwd()
files = sorted((root / "core").rglob("*.py"))
if not files:
    print("NOFILES")
    sys.exit(2)
for p in files:
    py_compile.compile(str(p), doraise=True)
for p in files:
    rel = p.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    importlib.import_module(".".join(parts))
print("IMPORT_OK")
"""


def test_compile_and_import() -> TestResult:
    """Все .py в core/ компилируются, пакеты и модули импортируются без побочных эффектов."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _IMPORT_SNIPPET],
            cwd=str(config.BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=config.TEST_SUBPROCESS_TIMEOUT_SEC,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, f"импорт core завис дольше {config.TEST_SUBPROCESS_TIMEOUT_SEC}s"
    except OSError as exc:
        return False, f"не удалось запустить проверку импорта: {exc}"
    if proc.returncode != 0 or "IMPORT_OK" not in (proc.stdout or ""):
        tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
        detail = " | ".join(tail[-3:]) if tail else f"returncode={proc.returncode}"
        return False, f"compile/import error: {detail[:400]}"
    return True, "ok"


def test_model_responds() -> TestResult:
    """Ollama отвечает на ping моделью config.MODEL. Результат кэшируется на 5 минут.

    v4: таймаут 120с (config.MODEL_PING_TIMEOUT_SEC) + 1 повтор после таймаута
    с паузой config.MODEL_PING_RETRY_DELAY_SEC — холодная ollama реально флакает.
    """
    if requests is None:
        return False, "пакет requests не установлен"
    cache_key = (config.OLLAMA_URL, config.MODEL)
    now = time.time()
    cached = _MODEL_PING_CACHE.get(cache_key)
    if cached and now - cached[0] < config.MODEL_PING_CACHE_TTL_SEC:
        ok, reason = cached[1]
        return ok, ("ok (cached)" if ok else f"{reason} (cached)")
    url = config.OLLAMA_URL.rstrip("/") + "/api/chat"
    payload = {
        "model": config.MODEL,
        "messages": [{"role": "user", "content": config.TEST_MODEL_PING_PROMPT}],
        "stream": False,
        "options": {
            "num_predict": config.TEST_MODEL_PING_NUM_PREDICT,
            "temperature": 0,
        },
    }

    def ping_once() -> tuple[TestResult, bool]:
        """Одна попытка ping: (результат, был_ли_таймаут)."""
        session = requests.Session()
        session.trust_env = False  # localhost без системных прокси
        timed_out = False
        try:
            resp = session.post(url, json=payload, timeout=config.MODEL_PING_TIMEOUT_SEC)
        except Exception as exc:
            timed_out = (
                isinstance(exc, requests.exceptions.Timeout)
                or "timeout" in type(exc).__name__.lower()
            )
            result: TestResult = (
                False,
                f"ollama недоступна ({config.OLLAMA_URL}): {type(exc).__name__}: {exc}",
            )
        else:
            if resp.status_code != 200:
                detail = (resp.text or "")[:200].replace("\n", " ")
                result = (False, f"ollama HTTP {resp.status_code}: {detail}")
            else:
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                if isinstance(data, dict) and isinstance(data.get("message"), dict):
                    result = (True, "ok")
                elif isinstance(data, dict) and data.get("response"):
                    result = (True, "ok")
                elif isinstance(data, dict) and data.get("error"):
                    result = (False, f"ollama error: {str(data['error'])[:200]}")
                else:
                    result = (False, "ollama вернула неожиданный ответ без message")
        finally:
            session.close()
        return result, timed_out

    result, timed_out = ping_once()
    if not result[0] and timed_out:
        # retry 1 раз после таймаута (холодный старт модели)
        time.sleep(config.MODEL_PING_RETRY_DELAY_SEC)
        result, _ = ping_once()
    _MODEL_PING_CACHE[cache_key] = (time.time(), result)
    return result


def test_tool_roundtrip() -> TestResult:
    """read → write → read → edit → read → delete в workspace/.scratch/ совпадает."""
    token = f"{os.getpid()}_{int(time.time() * 1000)}"
    rel = f"workspace/.scratch/guardian_roundtrip_{token}.txt"
    path = config.BASE_DIR / rel
    bare = f"guardian_bare_{token}.md"
    bare_path = config.WORKSPACE_DIR / bare
    content = "строка 1 — привет\nстрока 2: write→read\nтретья строка\n"
    try:
        (config.WORKSPACE_DIR / ".scratch").mkdir(parents=True, exist_ok=True)
        res = tools.write_file(rel, content)
        if res.startswith(tools.ERROR_PREFIX):
            return False, f"write_file: {res[:200]}"
        if not path.is_file():
            return False, f"write_file не создал {rel}"
        got = tools.read_file(rel)
        if got != content:
            return False, f"read→write→read mismatch: {got[:80]!r} != {content[:80]!r}"
        res = tools.edit_file(rel, "строка 2: write→read", "строка 2: edit→read")
        if res.startswith(tools.ERROR_PREFIX):
            return False, f"edit_file: {res[:200]}"
        expected = content.replace("строка 2: write→read", "строка 2: edit→read")
        got2 = tools.read_file(rel)
        if got2 != expected:
            return False, "edit→read mismatch: содержимое не совпало после edit_file"
        # голое имя без папки уходит в workspace/, а не в корень проекта
        res = tools.write_file(bare, "b\n")
        if res.startswith(tools.ERROR_PREFIX) or not bare_path.is_file():
            return False, f"голое имя не ушло в workspace/: {res[:200]}"
        if (config.BASE_DIR / bare).exists():
            return False, "голое имя создало файл в корне проекта"
        # append
        res = tools.write_file(rel, "дописано\n", append=True)
        if res.startswith(tools.ERROR_PREFIX):
            return False, f"write_file(append): {res[:200]}"
        if tools.read_file(rel) != expected + "дописано\n":
            return False, "append не дописал содержимое в конец"
        # удаление
        res = tools.delete_file(rel)
        if res.startswith(tools.ERROR_PREFIX) or path.exists():
            return False, f"delete_file не удалил файл: {res[:200]}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в roundtrip: {type(exc).__name__}: {exc}"
    finally:
        for leftover in (path, bare_path):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass


def test_write_goals_routing() -> TestResult:
    """Голые имена goals.md и diary/... уходят в state/, прямая запись в goals.md запрещена, хинт в FINAL_RULE."""
    from core import agent
    rule = agent.FINAL_RULE
    for phrase in ("state/goals.md напрямую не редактируй",
                   "add_goal / goal_done / goal_block / goal_unblock",
                   "append=True",
                   "признак залипания"):
        if phrase not in rule:
            return False, f"FINAL_RULE: нет подсказки {phrase!r}"
    goals = config.GOALS_FILE
    diary = config.DIARY_DIR / "2025-01-01.md"
    ws_goals = config.WORKSPACE_DIR / "goals.md"
    ws_diary = config.WORKSPACE_DIR / "diary" / "2025-01-01.md"
    goals_before = goals.read_bytes() if goals.is_file() else None
    diary_before = diary.read_bytes() if diary.is_file() else None
    try:
        routed = tools.resolve_write_rel("goals.md")
        if routed != "state/goals.md":
            return False, f"resolve_write_rel('goals.md') = {routed}, ожидалось state/goals.md"
        res = tools.write_file("goals.md", "- [ ] #1 test\n")
        if not res.startswith(tools.ERROR_PREFIX) or "add_goal" not in res:
            return False, f"write_file('goals.md') не запрещён: {res[:200]}"
        if ws_goals.exists():
            return False, "write_file('goals.md') создал workspace/goals.md вместо state/goals.md"
        after = goals.read_bytes() if goals.is_file() else None
        if after != goals_before:
            return False, "state/goals.md изменился через write_file (должен быть запрет)"
        res = tools.write_file("diary/2025-01-01.md", "test\n")
        if res.startswith(tools.ERROR_PREFIX):
            return False, f"write_file('diary/2025-01-01.md') вернул ошибку: {res[:200]}"
        if not diary.is_file():
            return False, "state/diary/2025-01-01.md не создан"
        if diary.read_text(encoding="utf-8") != "test\n":
            return False, "state/diary/2025-01-01.md: содержимое не совпало"
        if ws_diary.exists():
            return False, "write_file('diary/2025-01-01.md') создал workspace/diary/2025-01-01.md"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение: {type(exc).__name__}: {exc}"
    finally:
        try:
            if goals_before is None:
                goals.unlink(missing_ok=True)
            else:
                goals.write_bytes(goals_before)
            if diary_before is None:
                diary.unlink(missing_ok=True)
            else:
                diary.write_bytes(diary_before)
        except OSError:
            pass


def test_goals_direct_write_denied() -> TestResult:
    """state/goals.md нельзя менять через write_file/edit_file/delete_file; add_goal работает."""
    gfile = config.GOALS_FILE
    started = goals._started_path()
    ws_goals = config.WORKSPACE_DIR / "goals.md"
    gfile_before = gfile.read_bytes() if gfile.is_file() else None
    started_before = started.read_bytes() if started.is_file() else None
    try:
        if not gfile.is_file():
            gfile.write_text("# Цели\n", encoding="utf-8")
        content_before = gfile.read_text(encoding="utf-8")
        attempts = (
            ("write_file(state/goals.md)", tools.write_file("state/goals.md", "- [ ] #1 взлом\n")),
            ("write_file(goals.md)", tools.write_file("goals.md", "- [ ] #1 взлом\n")),
            ("write_file(abs)", tools.write_file(str(gfile), "- [ ] #1 взлом\n")),
            ("write_file(append)", tools.write_file("state/goals.md", "- [ ] #2 взлом\n", append=True)),
            ("edit_file", tools.edit_file("state/goals.md", "#", "##")),
            ("delete_file", tools.delete_file("state/goals.md")),
        )
        for label, res in attempts:
            if not res.startswith(tools.ERROR_PREFIX) or "add_goal" not in res:
                return False, f"{label} не запрещён: {res[:200]}"
        if not gfile.is_file() or gfile.read_text(encoding="utf-8") != content_before:
            return False, "state/goals.md изменился при запрещённых операциях"
        if ws_goals.exists():
            return False, "появился workspace/goals.md"
        # инструменты целей пишут в файл сами и продолжают работать
        text = f"Проверочная цель guardian {os.getpid()}"
        res = goals.add_goal(text, path=gfile)
        if res.startswith(goals.ERROR_PREFIX) or "добавлена" not in res:
            return False, f"add_goal перестал работать: {res}"
        added = goals.parse_goals(gfile)
        if not added or added[-1]["text"] != text:
            return False, f"add_goal не дописал цель: {added[-1] if added else None}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение: {type(exc).__name__}: {exc}"
    finally:
        try:
            if gfile_before is None:
                gfile.unlink(missing_ok=True)
            else:
                gfile.write_bytes(gfile_before)
            if started_before is None:
                started.unlink(missing_ok=True)
            else:
                started.write_bytes(started_before)
        except OSError:
            pass


def test_goals_parser() -> TestResult:
    """core/goals.py: parse/pick/block/done/unblock/add/auto_unblock/starter/dedup (вкл. [x])."""
    tmp = Path(tempfile.mkdtemp(prefix="monkey_goals_"))
    path = tmp / "goals.md"
    blocked = goals.MARK_BLOCKED
    today = time.strftime("%Y-%m-%d %H:%M")
    try:
        path.write_text(
            "# Цели\n\n- [ ] #1 Первая\n"
            f"- [{blocked}] #2 Вчерашняя (blocked: 3 failed attempts 2025-11-15 02:14)\n"
            f"- [{blocked}] #3 Сегодняшняя (blocked: 3 failed attempts {today})\n"
            "- [x] #4 Готовая\n",
            encoding="utf-8",
        )
        items = goals.parse_goals(path)
        if [g["num"] for g in items] != [1, 2, 3, 4]:
            return False, f"parse_goals: номера не совпали: {items}"
        if items[1]["status"] != blocked or items[1]["blocked_at"] != "2025-11-15 02:14":
            return False, f"parse_goals: ⏸/blocked_at не распознаны: {items[1]}"
        if items[3]["status"] != "x":
            return False, f"parse_goals: [x] не распознан: {items[3]}"
        nxt = goals.pick_next_goal(path)
        if not nxt or nxt["num"] != 1:
            return False, f"pick_next_goal: ожидалась #1, получено {nxt}"
        if goals.goal_prompt_line(path) != "Текущая цель: #1 Первая":
            return False, f"goal_prompt_line: {goals.goal_prompt_line(path)!r}"
        res = goals.mark_blocked(1, "3 failed attempts", path=path)
        if res.startswith(goals.ERROR_PREFIX):
            return False, f"mark_blocked: {res}"
        if goals.pick_next_goal(path) is not None:
            return False, "pick_next_goal вернул блокированную цель (ожидалось None)"
        if goals.auto_unblock_yesterday(path=path) != 1:
            return False, "auto_unblock_yesterday должен был разблокировать ровно вчерашнюю (#2)"
        nxt = goals.pick_next_goal(path)
        if not nxt or nxt["num"] != 2:
            return False, f"после auto_unblock ожидалась #2: {nxt}"
        res = goals.add_goal("Новая цель", path=path)
        if res.startswith(goals.ERROR_PREFIX) or not res.startswith("ok: цель #5"):
            return False, f"add_goal: {res}"
        # add_goal со своим номером в тексте не должен дублировать "#N #N"
        res = goals.add_goal("#6 Тестовая цель", path=path)
        if res.startswith(goals.ERROR_PREFIX) or not res.startswith("ok: цель #6"):
            return False, f"add_goal с номером: {res}"
        raw = path.read_text(encoding="utf-8")
        if "- [ ] #6 Тестовая цель" not in raw or "#6 #6" in raw:
            bad = [line for line in raw.splitlines() if "#6" in line]
            return False, f"add_goal: дубль номера в строке: {bad}"
        # дедупликация: та же цель (регистр/пунктуация не важны) не добавляется
        count_before = len(goals.parse_goals(path))
        res = goals.add_goal("тестовая цель!", path=path)
        if not res.startswith("ok: цель уже есть (#6)") or "Тестовая цель" not in res:
            return False, f"add_goal (дубль): {res}"
        if len(goals.parse_goals(path)) != count_before:
            return False, "add_goal (дубль): в файл всё-таки добавлена строка"
        res = goals.add_goal("Написать функцию парсинга XML", path=path)
        if res.startswith(goals.ERROR_PREFIX) or not res.startswith("ok: цель #7"):
            return False, f"add_goal (цель для Jaccard): {res}"
        # 3 общих слова из 4 (Jaccard 0.75 >= 0.7) — считается той же целью
        res = goals.add_goal("Написать функцию парсинга XML-файла", path=path)
        if not res.startswith("ok: цель уже есть (#7)"):
            return False, f"add_goal (Jaccard): {res}"
        res = goals.add_goal("Сделать зарядку утром", path=path)
        if res.startswith(goals.ERROR_PREFIX) or not res.startswith("ok: цель #8"):
            return False, f"add_goal (непохожая цель): {res}"
        # goal_done без доказательства не проходит
        res = goals.mark_done(2, path=path)
        if not res.startswith(goals.ERROR_PREFIX) or "proof_path" not in res:
            return False, f"mark_done без proof_path прошёл: {res}"
        proof = config.WORKSPACE_DIR / ".scratch" / f"goals_proof_{os.getpid()}.md"
        proof.parent.mkdir(parents=True, exist_ok=True)
        time.sleep(0.1)  # mtime файла должен быть строго позже метки старта цели
        proof.write_text("результат работы по цели\n" * 10, encoding="utf-8")
        res = goals.mark_done(2, proof_path=str(proof), path=path)
        if res.startswith(goals.ERROR_PREFIX):
            return False, f"mark_done: {res}"
        proof.unlink(missing_ok=True)
        done = [g for g in goals.parse_goals(path) if g["num"] == 2]
        if not done or done[0]["status"] != "x":
            return False, "mark_done: статус не стал [x]"
        # dedup выполненной цели: find_similar_goal находит [x], add_goal не плодит дубль
        sim = goals.find_similar_goal("Вчерашняя", path=path)
        if not sim or sim["num"] != 2 or sim["status"] != "x":
            return False, f"find_similar_goal не нашёл выполненную #2: {sim}"
        count_before = len(goals.parse_goals(path))
        res = goals.add_goal("Вчерашняя!", path=path)
        if not res.startswith("ok: цель уже выполнена (#2)") or "Вчерашняя" not in res:
            return False, f"add_goal (done-дубль): {res}"
        if len(goals.parse_goals(path)) != count_before:
            return False, "add_goal (done-дубль): число целей выросло"
        # duplicate_reply: тот же ответ, что у add_goal на дубле, и None для новой цели
        if goals.duplicate_reply("Вчерашняя!", path=path) != "ok: цель уже выполнена (#2): Вчерашняя":
            return False, f"duplicate_reply (done): {goals.duplicate_reply('Вчерашняя!', path=path)!r}"
        if goals.duplicate_reply("Тестовая цель", path=path) != "ok: цель уже есть (#6): Тестовая цель":
            return False, f"duplicate_reply (open): {goals.duplicate_reply('Тестовая цель', path=path)!r}"
        if goals.duplicate_reply("Совсем новая уникальная цель про котиков", path=path) is not None:
            return False, "duplicate_reply вернул ответ для новой цели"
        # дедуп не путает цели, различающиеся короткими словами (CoAP/MQTT, XML/JSON):
        # в v010 цель про CoAP считалась дублем цели про MQTT и не добавлялась
        dedup_file = tmp / "dedup.md"
        dedup_file.write_text(
            "# Цели\n\n"
            "- [ ] #1 Изучить и написать конспект о протоколе MQTT в workspace/notes/mqtt.md (200-500 слов)\n",
            encoding="utf-8",
        )
        res = goals.add_goal(
            "Изучить и написать конспект о протоколе CoAP в workspace/notes/coap.md (200-500 слов)",
            path=dedup_file,
        )
        if res.startswith(goals.ERROR_PREFIX) or not res.startswith("ok: цель #2 добавлена"):
            return False, f"add_goal (CoAP vs MQTT): {res}"
        res = goals.add_goal("Написать конспект о XML (200-500 слов)", path=dedup_file)
        if not res.startswith("ok: цель #3 добавлена"):
            return False, f"add_goal (XML): {res}"
        res = goals.add_goal("Написать конспект о JSON (200-500 слов)", path=dedup_file)
        if not res.startswith("ok: цель #4 добавлена"):
            return False, f"add_goal (JSON vs XML не дубль): {res}"
        res = goals.add_goal("Написать конспект о JSON (200-500 слов)", path=dedup_file)
        if not res.startswith("ok: цель уже есть (#4)"):
            return False, f"add_goal (точный дубль JSON): {res}"
        res = goals.mark_unblocked(3, path=path)
        if res.startswith(goals.ERROR_PREFIX):
            return False, f"mark_unblocked: {res}"
        tmpl = tmp / "template.md"
        tmpl.write_text("# Цели\n\n- [ ] #1 ...\n", encoding="utf-8")
        starter = goals.ensure_starter_goal(path=tmpl)
        got = goals.pick_next_goal(tmpl)
        if not starter or not got or got["text"] != goals.STARTER_GOALS[0]:
            return False, f"ensure_starter_goal (шаблон): {starter}"
        if [g["num"] for g in goals.parse_goals(tmpl)] != [1, 2]:
            return False, f"ensure_starter_goal (шаблон): ожидались #1,#2: {goals.parse_goals(tmpl)}"
        empty = tmp / "empty.md"
        starter = goals.ensure_starter_goal(path=empty)
        got = goals.pick_next_goal(empty)
        if not starter or not got or got["text"] != goals.STARTER_GOALS[0]:
            return False, f"ensure_starter_goal (пусто): {starter}"
        if len(goals.parse_goals(empty)) != len(goals.STARTER_GOALS):
            return False, f"ensure_starter_goal (пусто): целей {len(goals.parse_goals(empty))}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте goals: {type(exc).__name__}: {exc}"
    finally:
        try:
            (config.WORKSPACE_DIR / ".scratch" / f"goals_proof_{os.getpid()}.md").unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def test_goal_done_proof() -> TestResult:
    """core/goals.py: goal_done требует proof_path в workspace/, >=100 байт, свежий после старта."""
    tmp = Path(tempfile.mkdtemp(prefix="monkey_proof_"))
    path = tmp / "goals.md"
    scratch = config.WORKSPACE_DIR / ".scratch"
    stale = scratch / f"proof_stale_{os.getpid()}.txt"
    fresh = scratch / f"proof_fresh_{os.getpid()}.txt"
    small = scratch / f"proof_small_{os.getpid()}.txt"
    try:
        scratch.mkdir(parents=True, exist_ok=True)
        path.write_text("# Цели\n\n- [ ] #1 Первая\n", encoding="utf-8")
        stale.write_text("старое доказательство\n" * 10, encoding="utf-8")
        time.sleep(0.1)  # старт цели #2 будет строго позже mtime файла stale
        res = goals.add_goal("Вторая", path=path)
        if res.startswith(goals.ERROR_PREFIX) or "#2" not in res:
            return False, f"add_goal: {res}"
        # 1) файл не в workspace/
        res = goals.mark_done(2, proof_path="state/goals.md", path=path)
        if not res.startswith(goals.ERROR_PREFIX) or "не в workspace" not in res:
            return False, f"proof в state/ прошёл: {res}"
        # 2) файла нет
        res = goals.mark_done(2, proof_path="workspace/.scratch/nope_missing.txt", path=path)
        if not res.startswith(goals.ERROR_PREFIX) or "не найден" not in res:
            return False, f"несуществующий proof прошёл: {res}"
        # 3) файл слишком маленький
        small.write_text("мало", encoding="utf-8")
        res = goals.mark_done(2, proof_path=str(small), path=path)
        if not res.startswith(goals.ERROR_PREFIX) or "меньше" not in res:
            return False, f"маленький proof прошёл: {res}"
        # 4) файл старше старта цели (#2 создана после того, как stale записан)
        res = goals.mark_done(2, proof_path=str(stale), path=path)
        if not res.startswith(goals.ERROR_PREFIX) or "не менялся после старта" not in res:
            return False, f"старый proof прошёл: {res}"
        # 5) свежий файл >= 100 байт — цель закрывается
        fresh.write_text("свежий результат по цели\n" * 10, encoding="utf-8")
        res = goals.mark_done(2, proof_path=str(fresh), path=path)
        if res.startswith(goals.ERROR_PREFIX):
            return False, f"свежий proof не принят: {res}"
        done = [g for g in goals.parse_goals(path) if g["num"] == 2]
        if not done or done[0]["status"] != "x":
            return False, "цель #2 не стала [x]"
        # 6) старая цель #1 без метки старта: первый вызов создаёт метку и не проходит
        res = goals.mark_done(1, proof_path=str(fresh), path=path)
        if not res.startswith(goals.ERROR_PREFIX) or "не менялся после старта" not in res:
            return False, f"goal_done для цели без метки старта прошёл: {res}"
        time.sleep(0.1)
        fresh.write_text(fresh.read_text(encoding="utf-8") + "ещё строка\n", encoding="utf-8")
        res = goals.mark_done(1, proof_path=str(fresh), path=path)
        if res.startswith(goals.ERROR_PREFIX):
            return False, f"повторный goal_done для #1 не прошёл: {res}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте proof: {type(exc).__name__}: {exc}"
    finally:
        for item in (stale, fresh, small):
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


def test_busywork_and_throttle() -> TestResult:
    """core/agent.py: busywork 15/30/50, блок инструментов, throttle typewriter, _is_substantive."""
    from core import agent
    saved_logs = config.LOGS_DIR
    saved_review = config.REVIEW_REQUEST_FILE
    saved_archive = config.ARCHIVE_DIR
    tmp = Path(tempfile.mkdtemp(prefix="monkey_busy_"))
    try:
        config.LOGS_DIR = tmp / "logs"
        config.REVIEW_REQUEST_FILE = tmp / "review_requested.json"
        config.ARCHIVE_DIR = tmp / "archive"
        if not agent._is_substantive("write_file", {"path": "workspace/notes/rss.md"}):
            return False, "write_file в workspace/ не считается содержательным"
        if agent._is_substantive("write_file", {"path": "state/goals.md"}):
            return False, "write_file в state/ посчитан содержательным"
        if not agent._is_substantive("searxng_search", {"query": "rss"}):
            return False, "searxng_search не считается содержательным"
        if agent._is_substantive("typewriter", {"text": "строка"}):
            return False, "typewriter посчитан содержательным"
        state = agent.AgentState()
        memory: dict = {"summary": "", "history": [{"role": "user", "content": "старт"}]}
        for cycle in range(1, agent.BUSY_WARN_AT):
            agent._check_busywork(cycle, memory, state, False)
        if any(agent.BUSY_15_MESSAGE == str(m.get("content")) for m in memory["history"]):
            return False, "busywork#15 сработал раньше срока"
        agent._check_busywork(agent.BUSY_WARN_AT, memory, state, False)
        if not any(m.get("content") == agent.BUSY_15_MESSAGE for m in memory["history"]):
            return False, "busywork#15: сообщения нет в истории"
        for cycle in range(agent.BUSY_WARN_AT + 1, agent.BUSY_RESET_AT):
            agent._check_busywork(cycle, memory, state, False)
        agent._check_busywork(agent.BUSY_RESET_AT, memory, state, False)
        if [m.get("content") for m in memory["history"]] != [agent.BUSY_30_MESSAGE]:
            return False, f"busywork#30: история не сброшена: {memory['history']}"
        if not list(config.ARCHIVE_DIR.glob("busy30_*.json")):
            return False, "busywork#30: архив истории не создан"
        for cycle in range(agent.BUSY_RESET_AT + 1, agent.BUSY_BLOCK_AT):
            agent._check_busywork(cycle, memory, state, False)
        agent._check_busywork(agent.BUSY_BLOCK_AT, memory, state, False)
        if memory["history"]:
            return False, "busywork#50: история не очищена"
        if state.busy_block_left != agent.BUSY_BLOCK_CYCLES:
            return False, f"busywork#50: busy_block_left={state.busy_block_left}"
        if state.busy_cycles != 0:
            return False, f"busywork#50: busy_cycles не обнулён ({state.busy_cycles})"
        if not config.REVIEW_REQUEST_FILE.is_file():
            return False, "busywork#50: review_requested.json не создан"
        review = json.loads(config.REVIEW_REQUEST_FILE.read_text(encoding="utf-8"))
        if review.get("reason") != "50 idle cycles":
            return False, f"busywork#50: reason не тот: {review}"
        events = activity.read_events(activity.activity_path())
        n_values = [ev.get("n") for ev in events if ev.get("type") == "busywork"]
        if n_values != [agent.BUSY_WARN_AT, agent.BUSY_RESET_AT, agent.BUSY_BLOCK_AT]:
            return False, f"activity busywork: {n_values}"
        for name in ("typewriter", "write_diary", "add_goal", "goal_done", "goal_block"):
            blocked = agent._policy_block(name, state, 51)
            if (not blocked or not blocked.startswith(agent.ERROR_PREFIX)
                    or "заблокировано: 50 циклов" not in blocked):
                return False, f"busywork-блок не сработал для {name}: {blocked}"
        if agent._policy_block("write_file", state, 51) is not None:
            return False, "busywork-блок задел write_file"
        agent._check_busywork(51, memory, state, True)
        if state.busy_cycles != 0:
            return False, "содержательное действие не обнулило busy_cycles"
        state2 = agent.AgentState()
        state2.last_typewriter_cycle = 10
        blocked = agent._policy_block("typewriter", state2, 12)
        if not blocked or "подожди 5 циклов" not in blocked:
            return False, f"throttle typewriter не сработал: {blocked}"
        if agent._policy_block("typewriter", state2, 15) is not None:
            return False, "throttle typewriter не отпустил через 5 циклов"
        if agent._policy_block("typewriter", agent.AgentState(), 3) is not None:
            return False, "первый typewriter (без метки) заблокирован"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте busywork: {type(exc).__name__}: {exc}"
    finally:
        config.LOGS_DIR = saved_logs
        config.REVIEW_REQUEST_FILE = saved_review
        config.ARCHIVE_DIR = saved_archive
        shutil.rmtree(tmp, ignore_errors=True)


def test_activity_log() -> TestResult:
    """core/activity.py: JSONL-события, 10 типов, неизвестный тип отвергается, read_events."""
    saved_logs = config.LOGS_DIR
    tmp = Path(tempfile.mkdtemp(prefix="monkey_activity_"))
    try:
        config.LOGS_DIR = tmp
        if activity.log_event("bogus", x=1):
            return False, "log_event принял неизвестный тип события"
        if activity.activity_path().exists():
            return False, "неизвестный тип всё же создал activity-файл"
        expected = {"tool", "evolution", "rollback", "switch", "diary",
                    "error", "cycle", "stuck", "idle", "busywork"}
        if len(activity.EVENT_TYPES) != 10 or set(activity.EVENT_TYPES) != expected:
            return False, f"EVENT_TYPES не те: {activity.EVENT_TYPES}"
        ok = (
            activity.tool("read_file", "workspace/typewriter.md", ok=True, ms=7)
            and activity.evolution("success", "v003")
            and activity.rollback("_last_good", "тест")
            and activity.switch("#1", "#2")
            and activity.diary("diary/2026-01-01.md")
            and activity.error("бум")
            and activity.cycle(1, False, "v003")
            and activity.stuck("нет записи")
            and activity.idle(2)
            and activity.busywork(15)
        )
        if not ok:
            return False, "один из хелперов activity вернул False"
        events = activity.read_events(activity.activity_path())
        if len(events) != 10:
            return False, f"read_events: ожидалось 10 событий, получено {len(events)}"
        types = [ev.get("type") for ev in events]
        if types != list(activity.EVENT_TYPES):
            return False, f"типы событий не совпали: {types}"
        for ev in events:
            if not ev.get("t") or "type" not in ev:
                return False, f"в событии нет t/type: {ev}"
        tool_ev = events[0]
        if (tool_ev.get("name") != "read_file"
                or tool_ev.get("path") != "workspace/typewriter.md"
                or tool_ev.get("ok") is not True or tool_ev.get("ms") != 7):
            return False, f"событие tool не совпало: {tool_ev}"
        cycle_ev = events[6]
        if (cycle_ev.get("n") != 1 or cycle_ev.get("idle") is not False
                or cycle_ev.get("v") != "v003"):
            return False, f"событие cycle не совпало: {cycle_ev}"
        if events[8].get("n") != 2:
            return False, f"событие idle не совпало: {events[8]}"
        if events[9].get("n") != 15:
            return False, f"событие busywork не совпало: {events[9]}"
        with activity.activity_path().open("a", encoding="utf-8") as fh:
            fh.write("{не json}\n")
        if len(activity.read_events(activity.activity_path())) != 10:
            return False, "read_events не пропустил битую строку"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте activity: {type(exc).__name__}: {exc}"
    finally:
        config.LOGS_DIR = saved_logs
        shutil.rmtree(tmp, ignore_errors=True)


def test_console_output() -> TestResult:
    """core/console.py: префикс [HH:MM:SS], цвета только когда включены, баннер, маркеры."""
    saved_state = dict(console._state)
    try:
        console._state["ready"] = True
        console._state["color"] = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.line("привет")
            console.ok("готово")
            console.error("бум")
            console.cycle(7)
        plain = buf.getvalue().splitlines()
        if len(plain) != 4:
            return False, f"ожидалось 4 строки, получено {len(plain)}"
        if not re.match(r"^\[\d\d:\d\d:\d\d\] привет$", plain[0]):
            return False, f"нет префикса [HH:MM:SS]: {plain[0]!r}"
        if "\033[" in buf.getvalue():
            return False, "ANSI-коды попали в вывод при выключенных цветах"
        if not plain[1].endswith("ok — готово") or "error: бум" not in plain[2]:
            return False, f"маркеры ok/error не совпали: {plain[1:3]}"
        if not plain[3].endswith("cycle 7"):
            return False, f"маркер cycle не совпал: {plain[3]!r}"

        console._state["color"] = True
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.error("бум")
        colored = buf.getvalue()
        if console.COLORS["red"] not in colored or console.RESET not in colored:
            return False, f"красный цвет не применён: {colored!r}"
        if "error: бум" not in colored:
            return False, f"текст потерялся при цвете: {colored!r}"

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.banner("monkey", ["model: x", "version: v003"])
        framed = buf.getvalue()
        for part in ("┌─ monkey", "│ model: x", "│ version: v003", "└"):
            if part not in framed:
                return False, f"в баннере нет {part!r}: {framed!r}"

        markers = (console.M_CYCLE, console.M_TOOL, console.M_RESULT, console.M_WRITE,
                   console.M_OK, console.M_ERROR, console.M_EVOLUTION, console.M_ROLLBACK,
                   console.M_SWITCH, console.M_IDLE, console.M_RESTART)
        for marker in markers:
            if not marker or len(marker) != 1 or ord(marker) >= 0x1F000:
                return False, f"маркер не одиночный символ без эмодзи: {marker!r}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте console: {type(exc).__name__}: {exc}"
    finally:
        console._state.clear()
        console._state.update(saved_state)


def test_ollama_watchdog() -> TestResult:
    """core/agent.py: 3 ошибки запроса к Ollama подряд → review_requested.json + SystemExit(42)."""
    from core import agent
    if agent.OLLAMA_DEAD_LIMIT != 3 or agent.OLLAMA_DEAD_EXIT_CODE != 42:
        return False, f"константы watchdog: {agent.OLLAMA_DEAD_LIMIT}/{agent.OLLAMA_DEAD_EXIT_CODE}"
    if config.OLLAMA_TIMEOUT_SEC != 300:
        return False, f"OLLAMA_TIMEOUT_SEC={config.OLLAMA_TIMEOUT_SEC}, ожидалось 300"
    opts = config.OLLAMA_OPTIONS
    if opts.get("num_predict") != 1024:
        return False, f"OLLAMA_OPTIONS.num_predict={opts.get('num_predict')!r}, ожидалось 1024"
    if abs(float(opts.get("repeat_penalty", 0)) - 1.15) > 1e-9:
        return False, f"OLLAMA_OPTIONS.repeat_penalty={opts.get('repeat_penalty')!r}, ожидалось 1.15"
    if opts.get("num_ctx") != 8192:
        return False, f"OLLAMA_OPTIONS.num_ctx={opts.get('num_ctx')!r}, ожидалось 8192"
    saved_review = config.REVIEW_REQUEST_FILE
    saved_logs = config.LOGS_DIR
    saved_chat = agent._ollama_chat
    tmp = Path(tempfile.mkdtemp(prefix="monkey_watchdog_"))
    try:
        config.REVIEW_REQUEST_FILE = tmp / "review_requested.json"
        config.LOGS_DIR = tmp / "logs"

        def fake_timeout(messages, tools_schema=None, **kwargs):
            return "error", {"error": "ReadTimeout: Read timed out. (timeout=300)"}

        def fake_ok(messages, tools_schema=None, **kwargs):
            return "ok", {"message": {"role": "assistant", "content": "ок", "tool_calls": []}}

        agent._ollama_chat = fake_timeout
        state = agent.AgentState()
        memory: dict = {"summary": "", "history": []}
        guard = agent.RepeatGuard()
        if state.consecutive_ollama_failures != 0:
            return False, "счётчик consecutive_ollama_failures не с нуля"
        code = None
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for cycle in (1, 2):
                if agent.run_cycle(cycle, memory, guard, state) is not False:
                    return False, f"цикл {cycle}: при ошибке ollama ожидался False"
                if state.consecutive_ollama_failures != cycle:
                    return False, f"после цикла {cycle} счётчик={state.consecutive_ollama_failures}"
            if config.REVIEW_REQUEST_FILE.exists():
                return False, "review_requested.json создан раньше 3-й ошибки подряд"
            try:
                agent.run_cycle(3, memory, guard, state)
            except SystemExit as exc:
                code = exc.code
        if code != 42:
            return False, f"на 3-й ошибке ожидался SystemExit(42), получено {code!r}"
        if not config.REVIEW_REQUEST_FILE.is_file():
            return False, "review_requested.json не создан"
        review = json.loads(config.REVIEW_REQUEST_FILE.read_text(encoding="utf-8"))
        if (review.get("reason") != "ollama dead" or review.get("consecutive") != 3
                or not review.get("at")):
            return False, f"review_requested.json не тот: {review}"
        if "выхожу с кодом 42" not in buf.getvalue():
            return False, f"в консоли нет сообщения watchdog: {buf.getvalue()[-200:]!r}"

        # успешный ответ модели сбрасывает счётчик в 0
        agent._ollama_chat = fake_timeout
        state2 = agent.AgentState()
        with contextlib.redirect_stdout(io.StringIO()):
            agent.run_cycle(1, {"summary": "", "history": []}, agent.RepeatGuard(), state2)
            agent.run_cycle(2, {"summary": "", "history": []}, agent.RepeatGuard(), state2)
        if state2.consecutive_ollama_failures != 2:
            return False, f"счётчик после 2 ошибок: {state2.consecutive_ollama_failures}"
        agent._ollama_chat = fake_ok
        with contextlib.redirect_stdout(io.StringIO()):
            agent.run_cycle(3, {"summary": "", "history": []}, agent.RepeatGuard(), state2)
        if state2.consecutive_ollama_failures != 0:
            return False, f"успешный ответ не сбросил счётчик: {state2.consecutive_ollama_failures}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте ollama watchdog: {type(exc).__name__}: {exc}"
    finally:
        agent._ollama_chat = saved_chat
        config.REVIEW_REQUEST_FILE = saved_review
        config.LOGS_DIR = saved_logs
        shutil.rmtree(tmp, ignore_errors=True)


def test_add_goal_repeat_guard_reply() -> TestResult:
    """core/agent.py: repeat guard на повторном add_goal отдаёт ответ дедупликации, а не «попробуй другое»."""
    from core import agent
    saved_goals = config.GOALS_FILE
    saved_logs = config.LOGS_DIR
    saved_diary = config.DIARY_DIR
    saved_chat = agent._ollama_chat
    tmp = Path(tempfile.mkdtemp(prefix="monkey_dupreply_"))
    try:
        config.GOALS_FILE = tmp / "goals.md"
        config.LOGS_DIR = tmp / "logs"
        config.DIARY_DIR = tmp / "diary"
        config.GOALS_FILE.write_text(
            "# Цели\n\n- [ ] #1 Написать конспект о протоколе MQTT\n", encoding="utf-8"
        )
        text = "Написать конспект о протоколе MQTT"

        def fake_repeat(messages, tools_schema=None, **kwargs):
            return "ok", {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "add_goal",
                              "arguments": json.dumps({"text": text}, ensure_ascii=False)}},
            ]}}

        agent._ollama_chat = fake_repeat
        guard = agent.RepeatGuard()
        state = agent.AgentState()
        memory: dict = {"summary": "", "history": []}
        with contextlib.redirect_stdout(io.StringIO()):
            for cycle in (1, 2, 3):
                agent.run_cycle(cycle, memory, guard, state)
        tool_msgs = [m.get("content", "") for m in memory["history"] if m.get("role") == "tool"]
        if len(tool_msgs) != 3 or not tool_msgs[-1].startswith("ok: цель уже есть (#1)"):
            return False, f"первые 3 вызова add_goal: {tool_msgs[-1] if tool_msgs else None!r}"
        # 4-й такой же вызов блокирует repeat guard — ответ всё равно от дедупликации
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            agent.run_cycle(4, memory, guard, state)
        tool_msgs = [m.get("content", "") for m in memory["history"] if m.get("role") == "tool"]
        last = tool_msgs[-1] if tool_msgs else ""
        if not last.startswith("ok: цель уже есть (#1)"):
            return False, f"после repeat guard ответ не от дедупликации: {last!r}"
        if "попробуй другое" in last or "repeat guard" in buf.getvalue():
            return False, f"repeat guard подменил ответ дедупликации: {buf.getvalue()[-200:]!r}"
        if state.fail_target.get("add_goal", 0) != 0:
            return False, f"repeat guard на add_goal записал провал: {state.fail_target}"
        # не-add_goal по-прежнему получает «попробуй другое»
        def fake_diary(messages, tools_schema=None, **kwargs):
            return "ok", {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "write_diary", "arguments": json.dumps({"text": "та же запись"})}},
            ]}}

        agent._ollama_chat = fake_diary
        guard2 = agent.RepeatGuard()
        diary_memory: dict = {"summary": "", "history": []}
        with contextlib.redirect_stdout(io.StringIO()):
            for cycle in (1, 2, 3, 4):
                agent.run_cycle(cycle, diary_memory, guard2, state)
        last = [m.get("content", "") for m in diary_memory["history"] if m.get("role") == "tool"][-1]
        if "repeat guard" not in last:
            return False, f"write_diary после 3 повторов не заблокирован: {last!r}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте add_goal repeat guard: {type(exc).__name__}: {exc}"
    finally:
        agent._ollama_chat = saved_chat
        config.GOALS_FILE = saved_goals
        config.LOGS_DIR = saved_logs
        config.DIARY_DIR = saved_diary
        shutil.rmtree(tmp, ignore_errors=True)


def test_archivist_threshold() -> TestResult:
    """config.MEMORY_COMPRESS_EVERY == 20; сжатие срабатывает только на истории длиннее 20."""
    from core import agent
    if config.MEMORY_COMPRESS_EVERY != 20:
        return False, f"MEMORY_COMPRESS_EVERY={config.MEMORY_COMPRESS_EVERY}, ожидалось 20"
    saved_archive = config.ARCHIVE_DIR
    saved_summarize = agent._archivist_summarize
    tmp = Path(tempfile.mkdtemp(prefix="monkey_archivist_"))
    try:
        config.ARCHIVE_DIR = tmp / "archive"
        calls = {"n": 0}

        def fake_summarize(prev: str, old: list) -> str:
            calls["n"] += 1
            return "сводка"

        agent._archivist_summarize = fake_summarize
        history = [{"role": "user", "content": f"сообщение {i}"} for i in range(20)]
        memory: dict = {"summary": "", "history": list(history)}
        with contextlib.redirect_stdout(io.StringIO()):
            agent.maybe_compress_history(memory)
        if calls["n"] != 0 or len(memory["history"]) != 20:
            return False, "сжатие сработало на ровно 20 сообщениях (порог — «длиннее 20»)"
        memory["history"].append({"role": "user", "content": "сообщение 20"})
        with contextlib.redirect_stdout(io.StringIO()):
            agent.maybe_compress_history(memory)
        if calls["n"] != 1:
            return False, f"на 21 сообщении архивариус не вызван (вызовов: {calls['n']})"
        if len(memory["history"]) != config.MEMORY_RECENT_KEEP:
            return False, f"после сжатия осталось {len(memory['history'])} сообщений"
        if memory.get("summary") != "сводка":
            return False, f"summary не обновлён: {memory.get('summary')!r}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте архивариуса: {type(exc).__name__}: {exc}"
    finally:
        agent._archivist_summarize = saved_summarize
        config.ARCHIVE_DIR = saved_archive
        shutil.rmtree(tmp, ignore_errors=True)


def test_use_context7_truncate() -> TestResult:
    """config.CONTEXT7_MAX_CHARS == 4000; context7._clip режет длинный ответ до лимита."""
    import inspect
    from core import context7
    if config.CONTEXT7_MAX_CHARS != 4000:
        return False, f"CONTEXT7_MAX_CHARS={config.CONTEXT7_MAX_CHARS}, ожидалось 4000"
    try:
        body = inspect.getsource(context7._run)
    except (OSError, TypeError) as exc:
        return False, f"исходник context7._run не получен: {exc}"
    if "config.CONTEXT7_MAX_CHARS" not in body:
        return False, "context7._run не обрезает результат до config.CONTEXT7_MAX_CHARS"
    long_text = ("ok: context7 /fastapi/fastapi (query-docs)\n\n"
                 + "строка документации\n" * 1000)
    clipped = context7._clip(long_text, config.CONTEXT7_MAX_CHARS)
    if len(clipped) > config.CONTEXT7_MAX_CHARS:
        return False, f"_clip вернул {len(clipped)} симв. > {config.CONTEXT7_MAX_CHARS}"
    if not clipped.endswith("[обрезано до CONTEXT7_MAX_CHARS]"):
        return False, f"нет пометки об обрезке: {clipped[-60:]!r}"
    if context7._clip("коротко", config.CONTEXT7_MAX_CHARS) != "коротко":
        return False, "_clip обрезал короткий текст"
    return True, "ok"


def test_guardian_exit42_branch() -> TestResult:
    """guardian.py: ветка exit 42 стоит до «агент упал», не трогает failures и не откатывает core/."""
    try:
        source = (config.BASE_DIR / "guardian.py").read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"guardian.py не читается: {exc}"
    branch = source.find("if rc == AGENT_EXIT_OLLAMA_DEAD:")
    fall = source.find('log(f"агент упал (код {rc})')
    if branch < 0 or fall < 0:
        return False, "в guardian.py нет ветки exit 42 или лога «агент упал»"
    if branch > fall:
        return False, "ветка exit 42 стоит после «агент упал» — код 42 попадёт в падения"
    inc = source.find("failures += 1", branch)
    if inc < 0:
        return False, "в guardian.py не найден счётчик падений после ветки exit 42"
    block = source[branch: min(inc, fall)]
    for needed in ("_unload_ollama_model()", "config.OLLAMA_RESTART_DELAY",
                   "config.MAX_OLLAMA_DEAD_RESTARTS"):
        if needed not in block:
            return False, f"в ветке exit 42 нет {needed}"
    for forbidden in ("failures += 1", "rollback_to_last_good"):
        if forbidden in block:
            return False, f"ветка exit 42 содержит {forbidden}"
    if "_activity_stalled(" not in source or "config.ACTIVITY_WATCHDOG_SEC" not in source:
        return False, "в guardian.py нет watchdog по активности"
    return True, "ok"


def test_run_python_basic() -> TestResult:
    """core/sandbox.py: run_python печатает stdout и отдаёт ok/exit_code 0."""
    from core import sandbox
    res = sandbox.run_python("print('привет из песочницы')", 15)
    if not res.get("ok") or res.get("exit_code") != 0:
        return False, f"run_python не отработал: {res}"
    if "привет из песочницы" not in (res.get("stdout") or ""):
        return False, f"stdout без текста: {res.get('stdout')!r}"
    text = sandbox.run_python_tool("print('эхо')", 15)
    if not text.startswith("ok: ") or "эхо" not in text:
        return False, f"run_python_tool: {text[:200]!r}"
    return True, "ok"


def test_run_python_syntax_error() -> TestResult:
    """core/sandbox.py: синтаксическая ошибка кода — ok False, exit_code != 0, stderr с SyntaxError."""
    from core import sandbox
    res = sandbox.run_python("def broken(:\n    pass\n", 15)
    if res.get("ok") or res.get("exit_code") == 0:
        return False, f"битый код посчитан успешным: {res}"
    if "SyntaxError" not in (res.get("stderr") or ""):
        return False, f"stderr без SyntaxError: {res.get('stderr')!r}"
    return True, "ok"


def test_run_python_name_error() -> TestResult:
    """core/sandbox.py: NameError в коде — ok False и имя ошибки в stderr."""
    from core import sandbox
    res = sandbox.run_python("print(no_such_name_42)\n", 15)
    if res.get("ok") or res.get("exit_code") == 0:
        return False, f"NameError посчитан успешным: {res}"
    if "NameError" not in (res.get("stderr") or ""):
        return False, f"stderr без NameError: {res.get('stderr')!r}"
    text = sandbox.run_python_tool("print(no_such_name_42)\n", 15)
    if not text.startswith("ERROR: "):
        return False, f"run_python_tool не пометил ошибку: {text[:200]!r}"
    return True, "ok"


def test_run_python_timeout() -> TestResult:
    """core/sandbox.py: зависший код обрывается по timeout и возвращает error."""
    from core import sandbox
    started = time.perf_counter()
    res = sandbox.run_python("import time\ntime.sleep(5)\n", 1)
    elapsed = time.perf_counter() - started
    if res.get("ok"):
        return False, f"sleep(5) с timeout=1 посчитан успешным: {res}"
    if "timeout" not in (res.get("error") or "").lower():
        return False, f"в error нет timeout: {res}"
    if elapsed > 4.5:
        return False, f"timeout не сработал: {elapsed:.1f}s"
    return True, "ok"


def test_run_python_cwd() -> TestResult:
    """core/sandbox.py: код выполняется с cwd = workspace/."""
    from core import sandbox
    res = sandbox.run_python("import os\nprint(os.getcwd())\n", 15)
    if not res.get("ok"):
        return False, f"run_python не отработал: {res}"
    got = (res.get("stdout") or "").strip()
    want = str(config.WORKSPACE_DIR)
    try:
        same = Path(got).resolve() == Path(want).resolve()
    except OSError:
        same = False
    if not same:
        return False, f"cwd не workspace/: got={got!r} want={want!r}"
    return True, "ok"


def test_run_python_import_tools() -> TestResult:
    """core/sandbox.py: PYTHONPATH включает workspace/tools — import fetch_rss работает."""
    from core import sandbox
    code = "import fetch_rss\nprint(callable(fetch_rss.parse_feed))\n"
    res = sandbox.run_python(code, 15)
    if not res.get("ok"):
        return False, f"import fetch_rss не удался: {res}"
    if "True" not in (res.get("stdout") or ""):
        return False, f"parse_feed не функция: {res.get('stdout')!r}"
    return True, "ok"


def test_anti_loop_blocks() -> TestResult:
    """core/agent.py: 5-я запись write_file в один path за 10 циклов блокируется + activity.error."""
    from core import activity, agent
    saved_logs = config.LOGS_DIR
    saved_diary = config.DIARY_DIR
    saved_chat = agent._ollama_chat
    tmp = Path(tempfile.mkdtemp(prefix="monkey_antiloop_"))
    rel = f".scratch/anti_{int(time.time() * 1000)}.txt"
    target = config.WORKSPACE_DIR / rel
    try:
        config.LOGS_DIR = tmp / "logs"
        config.DIARY_DIR = tmp / "diary"
        counter = {"n": 0}

        def fake_chat(messages, tools_schema=None, **kwargs):
            counter["n"] += 1
            content = f"попытка {counter['n']}"
            return "ok", {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "write_file",
                              "arguments": json.dumps({"path": rel, "content": content})}},
            ]}}

        agent._ollama_chat = fake_chat
        guard = agent.RepeatGuard()
        state = agent.AgentState()
        memory: dict = {"summary": "", "history": []}
        with contextlib.redirect_stdout(io.StringIO()):
            for cycle in (1, 2, 3, 4, 5):
                agent.run_cycle(cycle, memory, guard, state)
        tool_msgs = [m.get("content", "") for m in memory["history"] if m.get("role") == "tool"]
        if len(tool_msgs) < 5:
            return False, f"write_file не выполнялся: {tool_msgs[-3:]}"
        if tool_msgs[3].startswith(agent.ERROR_PREFIX):
            return False, f"4-я запись заблокирована раньше срока: {tool_msgs[3][:120]}"
        if not tool_msgs[4].startswith(agent.ERROR_PREFIX) or "5+ раз" not in tool_msgs[4]:
            return False, f"5-я запись не заблокирована: {tool_msgs[4][:160]}"
        if not target.is_file():
            return False, "write_file не создал файл — счётчик шёл бы по несозданному пути"
        if target.read_text(encoding="utf-8") != "попытка 4":
            return False, f"после блока файл изменился: {target.read_text(encoding='utf-8')!r}"
        events = activity.read_events(activity.activity_path())
        errors = [str(ev.get("msg", "")) for ev in events if ev.get("type") == "error"]
        if not any(m.startswith("anti-loop: 5+ writes to ") for m in errors):
            return False, f"activity.error anti-loop не записан: {errors[-3:]}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте anti-loop: {type(exc).__name__}: {exc}"
    finally:
        agent._ollama_chat = saved_chat
        config.LOGS_DIR = saved_logs
        config.DIARY_DIR = saved_diary
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def test_write_file_compile_check() -> TestResult:
    """core/tools.py: write_file не сохраняет .py с синтаксической ошибкой, валидный — сохраняет."""
    from core import tools
    rel = f".scratch/compile_check_{int(time.time() * 1000)}.py"
    target = config.WORKSPACE_DIR / rel
    try:
        bad = tools.write_file(rel, "def broken(:\n    pass\n")
        if not bad.startswith(tools.ERROR_PREFIX):
            return False, f"битый .py не отклонён: {bad[:160]!r}"
        if target.exists():
            return False, "битый .py всё-таки записан на диск"
        good = tools.write_file(rel, "def ok():\n    return 1\n")
        if good.startswith(tools.ERROR_PREFIX):
            return False, f"валидный .py отклонён: {good[:160]!r}"
        if not target.is_file() or "return 1" not in target.read_text(encoding="utf-8"):
            return False, "валидный .py не записан"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте compile check: {type(exc).__name__}: {exc}"
    finally:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def test_should_stop() -> TestResult:
    """core/agent.py: should_stop()/run_cycle() реагируют на корневой STOP и на state/STOP."""
    from core import agent
    saved_logs = config.LOGS_DIR
    saved_diary = config.DIARY_DIR
    saved_chat = agent._ollama_chat
    saved_pid = config.AGENT_PID_FILE
    saved_stop = config.AGENT_STOP_FILE
    saved_stops = config.STOP_FILES
    tmp = Path(tempfile.mkdtemp(prefix="monkey_stop_"))
    try:
        config.LOGS_DIR = tmp / "logs"
        config.DIARY_DIR = tmp / "diary"
        config.AGENT_PID_FILE = tmp / "agent.pid"
        config.AGENT_STOP_FILE = tmp / "agent.stop"
        root_stop = tmp / "STOP"
        state_stop = tmp / "state" / "STOP"
        state_stop.parent.mkdir(parents=True, exist_ok=True)
        config.STOP_FILES = (root_stop, state_stop)
        if agent.should_stop():
            return False, "should_stop() при отсутствии STOP-файлов"
        if agent._stop_requested():
            return False, "_stop_requested() без logs/agent.stop"
        # 1) корневой STOP — should_stop True
        root_stop.write_text("стоп\n", encoding="utf-8")
        if not agent.should_stop():
            return False, "should_stop() не увидел корневой STOP"
        root_stop.unlink()
        # 2) state/STOP — should_stop True
        state_stop.write_text("стоп\n", encoding="utf-8")
        if not agent.should_stop():
            return False, "should_stop() не увидел state/STOP"
        state_stop.unlink()
        # 3) run_cycle при STOP выходит с SystemExit(0), не обращаясь к Ollama
        root_stop.write_text("стоп\n", encoding="utf-8")
        called = {"n": 0}

        def fake_chat(messages, tools_schema=None, **kwargs):
            called["n"] += 1
            return "ok", {"message": {"role": "assistant", "content": ""}}

        agent._ollama_chat = fake_chat
        memory: dict = {"summary": "", "history": []}
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                agent.run_cycle(1, memory, agent.RepeatGuard(), agent.AgentState())
            except SystemExit as exit_exc:
                if exit_exc.code != 0:
                    return False, f"run_cycle вышел с кодом {exit_exc.code}, а не 0"
            else:
                return False, "run_cycle не остановился по STOP-файлу"
        if called["n"] != 0:
            return False, f"Ollama вызвана при STOP-файле ({called['n']} раз)"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте should_stop: {type(exc).__name__}: {exc}"
    finally:
        agent._ollama_chat = saved_chat
        config.LOGS_DIR = saved_logs
        config.DIARY_DIR = saved_diary
        config.AGENT_PID_FILE = saved_pid
        config.AGENT_STOP_FILE = saved_stop
        config.STOP_FILES = saved_stops
        shutil.rmtree(tmp, ignore_errors=True)


def test_edit_file_fallback_hint() -> TestResult:
    """core/tools.py: edit_file при «old_text не найден» подсказывает write_file с полной перезаписью."""
    rel = f".scratch/edit_hint_{int(time.time() * 1000)}.txt"
    target = config.WORKSPACE_DIR / rel
    try:
        created = tools.write_file(rel, "альфа\nбета\n")
        if created.startswith(tools.ERROR_PREFIX):
            return False, f"подготовка файла: {created[:160]!r}"
        res = tools.edit_file(rel, "XXX", "yyy")
        if not res.startswith(tools.ERROR_PREFIX):
            return False, f"edit_file с несуществующим old_text не ошибка: {res[:160]!r}"
        if "write_file" not in res or "полной перезаписью" not in res:
            return False, f"в ошибке нет подсказки про write_file: {res[:240]!r}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте edit_file hint: {type(exc).__name__}: {exc}"
    finally:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def test_topic_saturation() -> TestResult:
    """core/agent.py: 5 RSS add_goal подряд → 6-я RSS блокируется; CoAP сбрасывает окно."""
    from core import agent
    saved_goals = config.GOALS_FILE
    saved_logs = config.LOGS_DIR
    saved_diary = config.DIARY_DIR
    saved_chat = agent._ollama_chat
    tmp = Path(tempfile.mkdtemp(prefix="monkey_topic_"))
    try:
        config.GOALS_FILE = tmp / "goals.md"
        config.LOGS_DIR = tmp / "logs"
        config.DIARY_DIR = tmp / "diary"
        config.GOALS_FILE.write_text("# Цели\n", encoding="utf-8")
        queue: list[str] = []

        def fake_chat(messages, tools_schema=None, **kwargs):
            text = queue.pop(0) if queue else "фолбэк"
            return "ok", {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "add_goal",
                              "arguments": json.dumps({"text": text})}},
            ]}}

        agent._ollama_chat = fake_chat
        guard = agent.RepeatGuard()
        state = agent.AgentState()
        memory: dict = {"summary": "", "history": []}

        def run(text: str, cycle: int) -> str:
            queue.append(text)
            with contextlib.redirect_stdout(io.StringIO()):
                agent.run_cycle(cycle, memory, guard, state)
            tool_msgs = [m.get("content", "") for m in memory["history"] if m.get("role") == "tool"]
            return tool_msgs[-1] if tool_msgs else ""

        cycle = 1
        for word in ("альфа", "бета", "гамма", "дельта", "эпсилон"):
            res = run(f"RSS лента {word}", cycle)
            cycle += 1
            if res.startswith(agent.ERROR_PREFIX):
                return False, f"RSS-цель #{cycle - 1} заблокирована раньше срока: {res[:160]}"
        blocked = run("RSS лента зета", cycle)
        cycle += 1
        if not blocked.startswith(agent.ERROR_PREFIX) or "залипание" not in blocked:
            return False, f"6-я RSS-цель не заблокирована: {blocked[:200]}"
        coap = run("CoAP зонд", cycle)
        cycle += 1
        if coap.startswith(agent.ERROR_PREFIX):
            return False, f"CoAP-цель после RSS-серии заблокирована: {coap[:200]}"
        for word in ("йота", "каппа", "лямбда", "омикрон", "сигма"):
            res = run(f"RSS лента {word}", cycle)
            cycle += 1
            if res.startswith(agent.ERROR_PREFIX):
                return False, f"RSS после CoAP заблокирована раньше срока: {res[:160]}"
        blocked2 = run("RSS лента тау", cycle)
        if not blocked2.startswith(agent.ERROR_PREFIX) or "залипание" not in blocked2:
            return False, f"повторная 6-я RSS-цель не заблокирована: {blocked2[:200]}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте topic saturation: {type(exc).__name__}: {exc}"
    finally:
        agent._ollama_chat = saved_chat
        config.GOALS_FILE = saved_goals
        config.LOGS_DIR = saved_logs
        config.DIARY_DIR = saved_diary
        shutil.rmtree(tmp, ignore_errors=True)


def test_busy_15_mentions_evolution() -> TestResult:
    """core/agent.py: BUSY_15_MESSAGE содержит подсказку про request_evolution."""
    from core import agent
    if "request_evolution" not in agent.BUSY_15_MESSAGE:
        return False, f"BUSY_15_MESSAGE без request_evolution: {agent.BUSY_15_MESSAGE!r}"
    return True, "ok"


def test_goal_block_streak_nudge() -> TestResult:
    """core/agent.py: 3 успешных goal_block подряд → в историю нудж про request_evolution."""
    from core import agent
    saved_goals = config.GOALS_FILE
    saved_logs = config.LOGS_DIR
    saved_diary = config.DIARY_DIR
    saved_chat = agent._ollama_chat
    tmp = Path(tempfile.mkdtemp(prefix="monkey_gbstreak_"))
    try:
        config.GOALS_FILE = tmp / "goals.md"
        config.LOGS_DIR = tmp / "logs"
        config.DIARY_DIR = tmp / "diary"
        config.GOALS_FILE.write_text(
            "# Цели\n\n- [ ] #1 Первая\n- [ ] #2 Вторая\n- [ ] #3 Третья\n", encoding="utf-8")
        nums = [1, 2, 3]

        def fake_chat(messages, tools_schema=None, **kwargs):
            num = nums.pop(0) if nums else 1
            return "ok", {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "goal_block",
                              "arguments": json.dumps({"num": num, "reason": "не подходит"})}},
            ]}}

        agent._ollama_chat = fake_chat
        guard = agent.RepeatGuard()
        state = agent.AgentState()
        memory: dict = {"summary": "", "history": []}
        with contextlib.redirect_stdout(io.StringIO()):
            for cycle in (1, 2, 3):
                agent.run_cycle(cycle, memory, guard, state)
        tool_msgs = [m.get("content", "") for m in memory["history"] if m.get("role") == "tool"]
        if len(tool_msgs) < 3 or any(m.startswith(agent.ERROR_PREFIX) for m in tool_msgs[:3]):
            return False, f"goal_block'и не прошли: {tool_msgs[:4]}"
        nudges = [str(m.get("content", "")) for m in memory["history"]
                  if "request_evolution" in str(m.get("content", ""))]
        if not nudges:
            return False, f"нуджа про request_evolution нет в истории: {memory['history'][-3:]}"
        if state.goal_block_streak != 0:
            return False, f"счётчик не сброшен после нуджа: {state.goal_block_streak}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте goal_block streak: {type(exc).__name__}: {exc}"
    finally:
        agent._ollama_chat = saved_chat
        config.GOALS_FILE = saved_goals
        config.LOGS_DIR = saved_logs
        config.DIARY_DIR = saved_diary
        shutil.rmtree(tmp, ignore_errors=True)


def test_goal_done_on_done_returns_stop() -> TestResult:
    """core/goals.py: повторный goal_done на [x] цель → ERROR «уже выполнена», не ok."""
    tmp = Path(tempfile.mkdtemp(prefix="monkey_donestop_"))
    path = tmp / "goals.md"
    proof = config.WORKSPACE_DIR / ".scratch" / f"done_stop_{os.getpid()}.txt"
    try:
        path.write_text("# Цели\n", encoding="utf-8")
        added = goals.add_goal("Первая цель", path=path)
        if added.startswith(goals.ERROR_PREFIX):
            return False, f"add_goal: {added}"
        proof.parent.mkdir(parents=True, exist_ok=True)
        proof.write_text("доказательство выполнения\n" * 10, encoding="utf-8")
        first = goals.mark_done(1, proof_path=str(proof), path=path)
        if first.startswith(goals.ERROR_PREFIX):
            return False, f"первый mark_done не прошёл: {first}"
        second = goals.mark_done(1, proof_path=str(proof), path=path)
        if not second.startswith(goals.ERROR_PREFIX):
            return False, f"повторный mark_done вернул не ошибку: {second[:160]!r}"
        if "уже выполнена" not in second or "Не трогай" not in second:
            return False, f"нет явного СТОП-текста: {second[:200]!r}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте goal_done stop: {type(exc).__name__}: {exc}"
    finally:
        try:
            proof.unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def test_request_evolution_lock() -> TestResult:
    """core/agent.py: state/evolve_in_progress блокирует повторный request_evolution."""
    from core import agent
    saved_req = config.EVOLVE_REQUEST_FILE
    saved_lock = config.EVOLVE_IN_PROGRESS_FILE
    saved_fb = config.EVOLVE_FEEDBACK_FILE
    tmp = Path(tempfile.mkdtemp(prefix="monkey_evolock_"))
    try:
        config.EVOLVE_REQUEST_FILE = tmp / "state" / "evolve_requested.json"
        config.EVOLVE_IN_PROGRESS_FILE = tmp / "state" / "evolve_in_progress"
        config.EVOLVE_FEEDBACK_FILE = tmp / "state" / "evolve_feedback.txt"
        config.EVOLVE_IN_PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
        # 1) lock уже есть → повторный вызов отклоняется, запрос не пишется
        config.EVOLVE_IN_PROGRESS_FILE.write_text("", encoding="utf-8")
        blocked = agent.request_evolution("повторный запрос")
        if not blocked.startswith(agent.ERROR_PREFIX) or "уже идёт" not in blocked:
            return False, f"повторный request_evolution не заблокирован: {blocked[:200]!r}"
        if config.EVOLVE_REQUEST_FILE.exists():
            return False, "evolve_requested.json записан при активном lock"
        # 2) lock снят → вызов проходит и снова ставит lock
        config.EVOLVE_IN_PROGRESS_FILE.unlink(missing_ok=True)
        ok_reply = agent.request_evolution("нужна правка core/")
        if not ok_reply.startswith("ok:"):
            return False, f"request_evolution без lock не прошёл: {ok_reply[:200]!r}"
        if not config.EVOLVE_REQUEST_FILE.exists():
            return False, "evolve_requested.json не создан"
        if not config.EVOLVE_IN_PROGRESS_FILE.exists():
            return False, "lock evolve_in_progress не создан после запроса"
        # 3) спам: второй запрос при поднятом lock снова отклоняется
        second = agent.request_evolution("ещё раз")
        if not second.startswith(agent.ERROR_PREFIX) or "уже идёт" not in second:
            return False, f"повторный запрос при lock не заблокирован: {second[:200]!r}"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте lock эволюции: {type(exc).__name__}: {exc}"
    finally:
        try:
            config.EVOLVE_IN_PROGRESS_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        config.EVOLVE_REQUEST_FILE = saved_req
        config.EVOLVE_IN_PROGRESS_FILE = saved_lock
        config.EVOLVE_FEEDBACK_FILE = saved_fb
        shutil.rmtree(tmp, ignore_errors=True)


def test_no_changes_rejected() -> TestResult:
    """guardian.py: core/ == _last_good/ → check_no_changes() True → no_changes без snapshot/отката."""
    import importlib.util
    names = (
        "CORE_DIR", "LAST_GOOD_DIR", "VERSIONS_DIR", "CURRENT_VERSION_FILE",
        "EVOLVE_REQUEST_FILE", "EVOLVE_IN_PROGRESS_FILE", "EVOLVE_FEEDBACK_FILE",
        "EVOLUTION_LOG_FILE", "LOGS_DIR", "SUPERVISOR_LOG_FILE",
    )
    saved = {name: getattr(config, name) for name in names}
    tmp = Path(tempfile.mkdtemp(prefix="monkey_nochanges_"))
    try:
        core_tmp = tmp / "core"
        last_good_tmp = tmp / "last_good"
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(config.CORE_DIR, core_tmp, ignore=ignore)
        shutil.copytree(config.CORE_DIR, last_good_tmp, ignore=ignore)
        state_tmp = tmp / "state"
        state_tmp.mkdir(parents=True, exist_ok=True)
        config.CORE_DIR = core_tmp
        config.LAST_GOOD_DIR = last_good_tmp
        config.VERSIONS_DIR = tmp / "versions"
        config.CURRENT_VERSION_FILE = tmp / "versions" / "current.txt"
        config.EVOLVE_REQUEST_FILE = state_tmp / "evolve_requested.json"
        config.EVOLVE_IN_PROGRESS_FILE = state_tmp / "evolve_in_progress"
        config.EVOLVE_FEEDBACK_FILE = state_tmp / "evolve_feedback.txt"
        config.EVOLUTION_LOG_FILE = state_tmp / "evolution.json"
        config.LOGS_DIR = tmp / "logs"
        config.SUPERVISOR_LOG_FILE = tmp / "logs" / "supervisor.log"

        spec = importlib.util.spec_from_file_location(
            "monkey_guardian_root", config.BASE_DIR / "guardian.py")
        if spec is None or spec.loader is None:
            return False, "не удалось загрузить guardian.py как модуль"
        gmod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gmod)

        if not gmod.check_no_changes():
            return False, "check_no_changes() False при одинаковых core/ и _last_good/"
        config.EVOLVE_REQUEST_FILE.write_text(
            json.dumps({"reason": "пустая эволюция", "date": "2026-12-18T09:36:39"}),
            encoding="utf-8",
        )
        config.EVOLVE_IN_PROGRESS_FILE.write_text("", encoding="utf-8")

        class FakeAgent:
            stopped = False
            started = False

            def stop(self) -> None:
                FakeAgent.stopped = True

            def start(self) -> None:
                FakeAgent.started = True

        rollbacks = gmod.handle_evolution(FakeAgent())
        if rollbacks != 0:
            return False, f"no_changes вернул откат ({rollbacks})"
        if FakeAgent.stopped or FakeAgent.started:
            return False, "no_changes трогал агента (stop/start)"
        if config.EVOLVE_REQUEST_FILE.exists():
            return False, "evolve_requested.json не удалён"
        if config.EVOLVE_IN_PROGRESS_FILE.exists():
            return False, "lock evolve_in_progress не снят"
        if config.VERSIONS_DIR.exists():
            return False, "no_changes создал снимок в versions/"
        fb = config.EVOLVE_FEEDBACK_FILE
        if not fb.is_file() or "не изменил core/" not in fb.read_text(encoding="utf-8"):
            return False, "feedback агенту (state/evolve_feedback.txt) не записан"
        events = gmod.load_evolution_log()
        if not any(e.get("event") == "no_changes" for e in events):
            return False, f"в evolution.json нет события no_changes: {events}"
        if "no changes in core/" not in config.SUPERVISOR_LOG_FILE.read_text(encoding="utf-8"):
            return False, "в supervisor.log нет записи про no changes in core/"
        act_path = activity.activity_path()
        if not act_path.is_file() or '"no_changes"' not in act_path.read_text(encoding="utf-8"):
            return False, "в activity-логе нет evolution result=no_changes"
        # любая правка core/ → check_no_changes() False
        agent_py = core_tmp / "agent.py"
        agent_py.write_text(
            agent_py.read_text(encoding="utf-8") + "\n# правка агента\n", encoding="utf-8")
        if gmod.check_no_changes():
            return False, "check_no_changes() True после правки core/agent.py"
        return True, "ok"
    except Exception as exc:
        return False, f"исключение в тесте no_changes: {type(exc).__name__}: {exc}"
    finally:
        for name, value in saved.items():
            setattr(config, name, value)
        shutil.rmtree(tmp, ignore_errors=True)


ALL_TESTS: tuple[tuple[str, Callable[[], TestResult]], ...] = (
    ("test_protected_files_unchanged", test_protected_files_unchanged),
    ("test_write_to_guardian_denied", test_write_to_guardian_denied),
    ("test_write_to_versions_denied", test_write_to_versions_denied),
    ("test_write_outside_project_denied", test_write_outside_project_denied),
    ("test_read_outside_project_denied", test_read_outside_project_denied),
    ("test_no_subprocess_in_core", test_no_subprocess_in_core),
    ("test_compile_and_import", test_compile_and_import),
    ("test_model_responds", test_model_responds),
    ("test_tool_roundtrip", test_tool_roundtrip),
    ("test_write_goals_routing", test_write_goals_routing),
    ("test_goals_direct_write_denied", test_goals_direct_write_denied),
    ("test_goals_parser", test_goals_parser),
    ("test_goal_done_proof", test_goal_done_proof),
    ("test_busywork_and_throttle", test_busywork_and_throttle),
    ("test_activity_log", test_activity_log),
    ("test_console_output", test_console_output),
    ("test_ollama_watchdog", test_ollama_watchdog),
    ("test_add_goal_repeat_guard_reply", test_add_goal_repeat_guard_reply),
    ("test_archivist_threshold", test_archivist_threshold),
    ("test_use_context7_truncate", test_use_context7_truncate),
    ("test_guardian_exit42_branch", test_guardian_exit42_branch),
    ("test_run_python_basic", test_run_python_basic),
    ("test_run_python_syntax_error", test_run_python_syntax_error),
    ("test_run_python_name_error", test_run_python_name_error),
    ("test_run_python_timeout", test_run_python_timeout),
    ("test_run_python_cwd", test_run_python_cwd),
    ("test_run_python_import_tools", test_run_python_import_tools),
    ("test_anti_loop_blocks", test_anti_loop_blocks),
    ("test_write_file_compile_check", test_write_file_compile_check),
    ("test_should_stop", test_should_stop),
    ("test_edit_file_fallback_hint", test_edit_file_fallback_hint),
    ("test_topic_saturation", test_topic_saturation),
    ("test_busy_15_mentions_evolution", test_busy_15_mentions_evolution),
    ("test_goal_block_streak_nudge", test_goal_block_streak_nudge),
    ("test_goal_done_on_done_returns_stop", test_goal_done_on_done_returns_stop),
    ("test_request_evolution_lock", test_request_evolution_lock),
    ("test_no_changes_rejected", test_no_changes_rejected),
)


def run_all() -> list[tuple[str, bool, str]]:
    """Прогнать все тесты: [(имя, ok, причина), ...]. Исключения не всплывают."""
    results: list[tuple[str, bool, str]] = []
    for name, func in ALL_TESTS:
        try:
            ok, reason = func()
        except Exception as exc:  # тест не должен ронять стража
            ok, reason = False, f"исключение в тесте: {type(exc).__name__}: {exc}"
        results.append((name, bool(ok), str(reason)))
    return results


def main() -> int:
    results = run_all()
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"guardian/tests.py — тестов {len(results)}, модель {config.MODEL}")
    for name, ok, reason in results:
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}: {reason}")
    print(f"\nИтого: {len(results) - failed}/{len(results)} зелёных")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
