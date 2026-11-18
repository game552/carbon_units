"""Параметры методики из app/data/methodology/parameters.csv.

Модуль читает таблицу параметров (pandas, `utf-8-sig` — в файле BOM),
разбирает числа и отношение `CO2_per_C="44/12"`, а также сверяет ключевые
значения с `Params` из scripts/carbon_units.py, чтобы код и CSV не расходились.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List

import pandas as pd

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
    """Число из ячейки CSV: обычное число или отношение вида «44/12»."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", ".")
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        return float(numerator) / float(denominator)
    return float(text)


def load_params(path: str) -> MethodologyParams:
    """Загружает parameters.csv в `MethodologyParams`."""
    df = pd.read_csv(path, encoding="utf-8-sig")
    values = dict(zip(df["parameter"].astype(str).str.strip(), df["value"]))

    def num(name: str) -> float:
        if name not in values:
            raise KeyError(f"В parameters.csv нет параметра {name!r}")
        return parse_number(values[name])

    return MethodologyParams(
        cf_agb=num("CF_AGB"),
        c_to_co2=num("CO2_per_C"),
        unc_threshold=num("UNC_allowance"),
        unc_stop_ratio=num("UNC_stop_ratio"),
        buffer_share=num("BUF"),
        lk=num("LK"),
        price_low=num("price_low"),
        price_base=num("price_base"),
        price_high=num("price_high"),
        history_start_year=int(num("history_start_year")),
        history_end_year=int(num("history_end_year")),
        scenario_end_year=int(num("scenario_end_year")),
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
