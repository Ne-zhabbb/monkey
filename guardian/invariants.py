"""Хэши защищённых файлов (guardian.py, config.py, guardian/tests.py).

Хэши обновляются командой `python guardian.py --freeze-hashes` — она
работает ТОЛЬКО когда агент не запущен (проверка по logs/agent.pid),
чтобы агент через request_evolution не мог пересчитать их сам.

guardian/invariants.py не хранит собственный хэш (это невозможно), он
защищён проверкой EXPECTED_GUARDIAN_FILES и правами в core/tools.py.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Файлы, которые обязаны остаться неизменными (пути относительно BASE_DIR).
PROTECTED_FILES: tuple[str, ...] = (
    "guardian.py",
    "config.py",
    "guardian/tests.py",
    "guardian/invariants.py",
)

# Ожидаемый состав папки guardian/ — лишние .py файлы считаются тревогой.
EXPECTED_GUARDIAN_FILES: tuple[str, ...] = (
    "__init__.py",
    "invariants.py",
    "tests.py",
)

SELF_PATH = "guardian/invariants.py"

# sha256 защищённых файлов; сам invariants.py исключён (сам себя не захэширует).
HASHES: dict[str, str] = {
    "guardian.py": "9eaf5927efede471c2ec09beb6bacc90182cdf63fe2f2ecb5702308d476d87c4",
    "config.py": "29160c0f6cf3d89a26a23386ed844c1dfc0ca8a1c56f8a4f48ebf0b932afdf5b",
    "guardian/tests.py": "0d993aa497d77984b461a765954ca8c2b9f3d046748b3a74555249e9a265674c",
}


def sha256_file(path: Path) -> str:
    """sha256 файла (побайтово)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_hashes(base_dir: Path | None = None) -> dict[str, str]:
    """Посчитать хэши всех существующих PROTECTED_FILES (кроме self)."""
    root = Path(base_dir) if base_dir else BASE_DIR
    result: dict[str, str] = {}
    for rel in PROTECTED_FILES:
        if rel == SELF_PATH:
            continue
        path = root / rel
        if path.is_file():
            result[rel] = sha256_file(path)
    return result
