"""Тесты среза S2: тексты методики и порог предупреждения по площади.

Модуль ``app.core.methodology`` должен быть чистым: импорт без I/O, вызовы
возвращают новые объекты. Тексты проверяются по структуре ``MethodologyInfo``
и по ключевым смысловым маркерам, а не дословно — формулировки могут
уточняться без изменения контракта.
"""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path

from app.api.schemas.report import MethodologyInfo
from app.core.methodology import (
    AREA_WARNING_HA,
    area_warnings,
    methodology_info,
)

ROOT = Path(__file__).resolve().parents[1]


def test_area_warning_constant_is_20_km2() -> None:
    """Порог — 20 км², то есть 2000 га."""
    assert AREA_WARNING_HA == 2000.0


def test_methodology_info_has_required_keys() -> None:
    """Словарь содержит метод, допущения, ограничения и дисклеймер."""
    info = methodology_info()
    assert set(info) == {"method", "assumptions", "limitations", "disclaimer"}
    assert isinstance(info["method"], str) and info["method"].strip()
    assert isinstance(info["assumptions"], list) and info["assumptions"]
    assert isinstance(info["limitations"], list) and info["limitations"]
    assert isinstance(info["disclaimer"], str) and info["disclaimer"].strip()
    assert all(isinstance(item, str) and item.strip() for item in info["assumptions"])
    assert all(isinstance(item, str) and item.strip() for item in info["limitations"])


def test_methodology_info_matches_contract_model() -> None:
    """Структура валидна как ``MethodologyInfo`` контракта 1.2."""
    parsed = MethodologyInfo(**methodology_info())
    assert parsed.method
    assert parsed.assumptions
    assert parsed.limitations
    assert parsed.disclaimer


def test_disclaimer_mentions_case_not_certified_units() -> None:
    """Дисклеймер прямо говорит: расчёт по кейсу, не сертифицированные единицы."""
    disclaimer = methodology_info()["disclaimer"]
    assert "не сертифицированными" in disclaimer
    assert "условиям кейса" in disclaimer


def test_methodology_info_returns_independent_lists() -> None:
    """Правка результата не влияет на следующий вызов."""
    first = methodology_info()
    first["assumptions"].append("посторонняя запись")
    first["limitations"].clear()
    second = methodology_info()
    assert "посторонняя запись" not in second["assumptions"]
    assert second["limitations"]


def test_area_warnings_threshold_boundaries() -> None:
    """1999 и 2000 га — без предупреждения, 2001 га — одно предупреждение."""
    assert area_warnings(1999.0) == []
    assert area_warnings(2000.0) == []
    warnings = area_warnings(2001.0)
    assert len(warnings) == 1
    assert "20 км²" in warnings[0]
    assert "2000 га" in warnings[0]


def test_area_warnings_does_not_refuse_large_area() -> None:
    """Крупная площадь даёт предупреждение, но не отказ и не исключение."""
    warnings = area_warnings(50_000.0)
    assert len(warnings) == 1
    assert "осторожностью" in warnings[0]


def test_area_warnings_tolerates_missing_and_invalid_area() -> None:
    """None, отрицательная, нулевая и нечисловая площадь не роняют функцию."""
    assert area_warnings(None) == []
    assert area_warnings(-1.0) == []
    assert area_warnings(0.0) == []
    assert area_warnings(math.nan) == []
    assert area_warnings(math.inf) == []


def test_methodology_info_uses_actual_cf_and_years() -> None:
    """CF и годы подставляются в тексты, а 0,47 не закреплён жёстко."""
    info = methodology_info(
        cf_agb=0.5,
        history_start_year=2001,
        history_end_year=2015,
        scenario_end_year=2040,
    )
    text = " ".join([info["method"], *info["assumptions"]])
    assert "CF = 0,5" in text
    assert "0,47" not in text
    assert "2001–2015" in info["method"]
    assert "2015–2040" in info["method"]


def test_methodology_info_reflects_lk_and_actual_coverage() -> None:
    """LK и покрытие в текстах отражают фактические значения, без старых заглушек."""
    info = methodology_info(lk=0.1)
    assumptions = " ".join(info["assumptions"])
    assert "0,1" in assumptions
    assert "равными нулю" not in assumptions
    text = " ".join([*info["assumptions"], *info["limitations"]])
    assert "Внешняя загрузка данных не реализована" not in text
    assert "четырьмя AOI" not in text
    assert "footprint" in text
    assert text.count("CCI:") == 1


def test_methodology_info_defaults_still_reference_csv() -> None:
    """Без аргументов тексты совпадают со значениями parameters.csv."""
    info = methodology_info()
    text = " ".join([info["method"], *info["assumptions"]])
    assert "CF = 0,47" in text
    assert "2015–2019" in info["method"]
    assert "2019–2029" in info["method"]


def test_import_has_no_io_side_effects() -> None:
    """Импорт модуля не открывает файлов и не создаёт сокетов."""
    code = (
        "import builtins, socket\n"
        "def _forbidden(*args, **kwargs):\n"
        "    raise AssertionError('I/O при импорте модуля')\n"
        "builtins.open = _forbidden\n"
        "socket.socket = _forbidden\n"
        "import app.core.methodology\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
