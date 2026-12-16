"""Параметры методики из app/data/methodology/parameters.csv.

Модуль читает таблицу параметров (stdlib csv, `utf-8-sig` — в файле BOM),
разбирает числа и отношение `CO2_per_C="44/12"`, а также сверяет ключевые
значения с `Params` из scripts/carbon_units.py, чтобы код и CSV не расходились.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List

import csv

from scripts.carbon_units import Params

# Путь к parameters.csv по умолчанию: app/core/params.py -> app/data/methodology.
DEFAULT_PARAMS_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "methodology" / "parameters.csv"
)


@dataclass(frozen=True)
class MethodologyParams:
    """Разобранные параметры методики (значения — числа, не строки)."""

    cf_agb: float
    c_to_co2: float
    unc_threshold: float
    unc_stop_ratio: float
    buffer_share: float
    lk: float
    price_low: float
    price_base: float
    price_high: float
    history_start_year: int
    history_end_year: int
    scenario_end_year: int


def parse_number(value) -> float:
    """Число из ячейки CSV: обычное число или отношение вида «44/12».

    Деление на ноль (``"44/0"``) и нечисловые операнды отношения дают
    ``ValueError`` с понятным текстом: наружу не должен уходить
    ``ZeroDivisionError``/``ArithmeticError``.
    """
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", ".")
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        try:
            return float(numerator) / float(denominator)
        except ArithmeticError as exc:
            raise ValueError(
                f"значение {value!r}: деление на ноль в отношении"
            ) from exc
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"значение {value!r} не является числом или отношением"
            ) from exc
    return float(text)


def load_params(path: str) -> MethodologyParams:
    """Загружает parameters.csv в `MethodologyParams`."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = set(reader.fieldnames or [])
        if "parameter" not in columns or "value" not in columns:
            raise ValueError(
                f"в {path} нет обязательных колонок parameter/value"
            )
        values = {}
        for row in reader:
            name = str(row.get("parameter") or "").strip()
            if name:
                values[name] = row.get("value")
    return params_from_values(values)


# Обязательные параметры методики: без них расчёт невозможен.
REQUIRED_PARAMETERS = (
    "CF_AGB",
    "CO2_per_C",
    "UNC_allowance",
    "UNC_stop_ratio",
    "BUF",
    "LK",
    "history_start_year",
    "history_end_year",
    "scenario_end_year",
)

# Ценовые сценарии: не влияют на Q, поэтому их отсутствие не блокирует расчёт.
OPTIONAL_PRICE_PARAMETERS = ("price_low", "price_base", "price_high")


def _value_number(values: Mapping[str, Any], name: str) -> float:
    """Число из значения параметра с понятной ошибкой на пустое/битое."""
    raw = values.get(name)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ValueError(f"параметр {name!r} пуст или отсутствует")
    try:
        number = parse_number(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"параметр {name!r}={raw!r} не является числом"
        ) from exc
    if not math.isfinite(number):
        raise ValueError(f"параметр {name!r}={raw!r} не является конечным числом")
    return number


def _value_year(values: Mapping[str, Any], name: str) -> int:
    """Год из значения параметра: положительное целое число без дробной части."""
    number = _value_number(values, name)
    if number != int(number):
        raise ValueError(f"параметр {name!r}={number!r} должен быть целым годом")
    year = int(number)
    if year <= 0:
        raise ValueError(f"параметр {name!r}={year} должен быть положительным годом")
    return year


def _optional_price(values: Mapping[str, Any], name: str) -> float:
    """Необязательная цена сценария: всё некорректное означает «не задано».

    Пустое значение, пробелы, ``NaN``/``±inf``, отрицательное или нечисловое
    значение не роняют параметры: цена просто не задана (``NaN``, в отчёте —
    ``None``). Отрицательная цена не имеет смысла для сценария продажи.
    """
    raw = values.get(name)
    if raw is None:
        return float("nan")
    if isinstance(raw, str) and not raw.strip():
        return float("nan")
    try:
        number = parse_number(raw)
    except (TypeError, ValueError, ArithmeticError):
        return float("nan")
    if not math.isfinite(number) or number < 0:
        return float("nan")
    return number


def params_from_values(values: Mapping[str, Any]) -> MethodologyParams:
    """`MethodologyParams` из отображения «параметр -> сырое значение».

    Источник не важен: строки ``parameters.csv`` или таблицы ``parameters``
    в БД (например, ``CO2_per_C="44/12"``). Обязательные параметры
    проверяются; цены сценария необязательны (``NaN`` означает «не задана»,
    отчёт отдаёт по ним ``None``).
    """
    missing = [name for name in REQUIRED_PARAMETERS if name not in values]
    if missing:
        raise KeyError(
            "нет обязательных параметров методики: " + ", ".join(missing)
        )

    cf_agb = _value_number(values, "CF_AGB")
    c_to_co2 = _value_number(values, "CO2_per_C")
    unc_threshold = _value_number(values, "UNC_allowance")
    unc_stop_ratio = _value_number(values, "UNC_stop_ratio")
    buffer_share = _value_number(values, "BUF")
    lk = _value_number(values, "LK")

    if c_to_co2 <= 0:
        raise ValueError("CO2_per_C должно быть > 0")
    if not 0.0 <= buffer_share <= 1.0:
        raise ValueError("BUF должна быть в диапазоне 0..1")
    if not 0.0 <= unc_threshold <= 1.0:
        raise ValueError("UNC_allowance должна быть в диапазоне 0..1")
    if unc_stop_ratio <= 0:
        raise ValueError("UNC_stop_ratio должно быть > 0")
    if cf_agb <= 0:
        raise ValueError("CF_AGB должно быть > 0")
    if lk < 0:
        raise ValueError("LK не может быть отрицательной")

    history_start_year = _value_year(values, "history_start_year")
    history_end_year = _value_year(values, "history_end_year")
    scenario_end_year = _value_year(values, "scenario_end_year")
    if history_end_year <= history_start_year:
        raise ValueError("history_end_year должен быть больше history_start_year")
    if scenario_end_year < history_end_year:
        raise ValueError("scenario_end_year не может быть раньше history_end_year")

    prices = {
        name: _optional_price(values, name) for name in OPTIONAL_PRICE_PARAMETERS
    }

    return MethodologyParams(
        cf_agb=cf_agb,
        c_to_co2=c_to_co2,
        unc_threshold=unc_threshold,
        unc_stop_ratio=unc_stop_ratio,
        buffer_share=buffer_share,
        lk=lk,
        price_low=prices["price_low"],
        price_base=prices["price_base"],
        price_high=prices["price_high"],
        history_start_year=history_start_year,
        history_end_year=history_end_year,
        scenario_end_year=scenario_end_year,
    )


def check_sync(params: MethodologyParams | None = None,
               ref: Params = Params(),
               tol: float = 1e-9) -> List[str]:
    """Сверяет ключевые параметры CSV с `Params` в коде.

    Без аргумента `params` читает `app/data/methodology/parameters.csv`.
    Возвращает список расхождений; пустой список означает синхронность.
    """
    if params is None:
        params = load_params(str(DEFAULT_PARAMS_PATH))
    issues = []
    for name, got, expected in (
        ("cf_agb", params.cf_agb, ref.cf_agb),
        ("c_to_co2", params.c_to_co2, ref.c_to_co2),
        ("unc_threshold", params.unc_threshold, ref.unc_threshold),
        ("unc_stop_ratio", params.unc_stop_ratio, ref.unc_stop_ratio),
        ("buffer_share", params.buffer_share, ref.buffer_share),
        ("lk", params.lk, ref.lk),
    ):
        if abs(got - expected) > tol:
            issues.append(f"{name}: parameters.csv={got}, Params={expected}")
    return issues
