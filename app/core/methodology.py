"""Тексты методики, допущений, ограничений и порог предупреждения по площади.

Модуль чистый: при импорте не читает файлы, не открывает БД и не делает
сетевых вызовов. Все значения — константы и функции, возвращающие новые
объекты, поэтому вызывающий код не может испортить общие тексты.

Назначение — наполнить ``MethodologyInfo`` в отчёте (контракт 1.2) и дать
сервису единый порог предупреждения о крупной площади. Предупреждение не
отменяет расчёт: это оговорка для интерпретации результата.
"""

from __future__ import annotations

import math
from typing import Any

# Порог предупреждения о крупной площади: 20 км² = 2000 га.
AREA_WARNING_HA = 2000.0

# Годы горизонта по умолчанию (синхронны с parameters.csv).
DEFAULT_HISTORY_START_YEAR = 2015
DEFAULT_HISTORY_END_YEAR = 2019
DEFAULT_SCENARIO_END_YEAR = 2029

# CF_AGB по умолчанию (синхронен с parameters.csv и Params).
DEFAULT_CF_AGB = 0.47

# Краткое описание методики расчёта: CF и годы подставляются вызовом.
_METHOD_TEMPLATE = (
    "Метод разности запасов (stock-difference) по надземной биомассе (AGB): "
    "ESA CCI Biomass с полосой SD, коэффициент содержания углерода CF = {cf}, "
    "базовая линия {history_start}–{history_end} → "
    "{history_end}–{scenario_end}, изменения — по GFC/MODIS/Sentinel-2."
)

# Допущения методики с динамическим CF. Кортеж, чтобы наружу всегда
# отдавался новый список.
_ASSUMPTIONS_HEAD: tuple[str, ...] = (
    "Учитывается только надземная биомасса (AGB); подземная и мёртвая "
    "биомасса, а также почвенный углерод не входят в расчёт.",
)
_CF_ASSUMPTION_TEMPLATE = (
    "Коэффициент CF = {cf} применяется к данным CCI, а не к запасу "
    "baseline_stock."
)
_SD_HORIZON_TEMPLATE = (
    "SD прогноза масштабируется линейно по числу лет горизонта "
    "({history_end}–{scenario_end}): это сценарное допущение, а не "
    "наблюдаемый тренд."
)
_LK_ZERO_ASSUMPTION = "Потери от землепользования (LK) приняты равными нулю."
_LK_ASSUMPTION_TEMPLATE = "Потери от землепользования (LK) приняты равными {lk}."
_ASSUMPTIONS_TAIL: tuple[str, ...] = (
    "Причина изменения запаса помечается «не установлена», если нет "
    "подтверждающих данных; догадки в качестве причины не подставляются.",
)

# Ограничения методики.
_LIMITATIONS_HEAD: tuple[str, ...] = (
    "Нет наземной валидации: результаты не сверены с полевыми измерениями.",
    "SD каналов CCI не агрегируется как набор независимых наблюдений.",
    "Q — расчёт по условиям кейса, а не сертифицированные углеродные единицы.",
)
_LIMITATIONS_TAIL: tuple[str, ...] = (
    "Прогноз после 2024 года является сценарным.",
)

# Дисклеймер отчёта.
_DISCLAIMER = (
    "Результат является расчётом по условиям кейса, а не сертифицированными "
    "углеродными единицами."
)


def _format_cf(cf_agb: float | None) -> str:
    """CF в русской записи (запятая) без лишних нулей: 0,47 / 0,5."""
    try:
        value = DEFAULT_CF_AGB if cf_agb is None else float(cf_agb)
    except (TypeError, ValueError):
        value = DEFAULT_CF_AGB
    if not math.isfinite(value) or value <= 0.0:
        value = DEFAULT_CF_AGB
    return f"{value:g}".replace(".", ",")


def _format_lk(lk: float | None) -> str:
    """LK в русской записи без лишних нулей: 0 / 0,1 / 0,25."""
    try:
        value = 0.0 if lk is None else float(lk)
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value) or value <= 0.0:
        return "0"
    return f"{value:g}".replace(".", ",")


def _coverage_limitation() -> str:
    """Ограничение покрытия из фактических footprint источников."""
    from app.core import tiles

    labels: list[str] = []
    for source_id, name in (
        (tiles.CCI_SOURCE_ID, "CCI"),
        (tiles.GFC_SOURCE_ID, "GFC"),
        (tiles.MODIS_SOURCE_ID, "MODIS"),
    ):
        footprint = tiles.PRODUCT_FOOTPRINTS.get(source_id)
        if footprint is None:
            continue
        _west, south, _east, north = footprint
        if south <= -90.0 and north >= 90.0:
            span = "весь мир"
        else:
            span = f"широта {south:g}…{north:g}°"
        labels.append(f"{name}: {span}")
    if not labels:
        return ""
    return (
        "Покрытие ограничено footprint спутниковых источников ("
        + "; ".join(labels)
        + ")."
    )


def methodology_info(
    cf_agb: float | None = None,
    *,
    lk: float | None = None,
    history_start_year: int | None = None,
    history_end_year: int | None = None,
    scenario_end_year: int | None = None,
) -> dict[str, Any]:
    """Тексты методики под ``MethodologyInfo``: метод, допущения, ограничения.

    ``cf_agb`` и годы подставляются в тексты, чтобы отчёт не закреплял
    значения по умолчанию (``parameters.csv`` может задавать другие).
    Возвращает новый словарь со списками на каждый вызов, поэтому правки
    результата не влияют на последующие вызовы.
    """
    history_start = (
        DEFAULT_HISTORY_START_YEAR
        if history_start_year is None
        else int(history_start_year)
    )
    history_end = (
        DEFAULT_HISTORY_END_YEAR
        if history_end_year is None
        else int(history_end_year)
    )
    scenario_end = (
        DEFAULT_SCENARIO_END_YEAR
        if scenario_end_year is None
        else int(scenario_end_year)
    )
    cf_text = _format_cf(cf_agb)
    method = _METHOD_TEMPLATE.format(
        cf=cf_text,
        history_start=history_start,
        history_end=history_end,
        scenario_end=scenario_end,
    )
    lk_text = _format_lk(lk)
    lk_assumption = (
        _LK_ZERO_ASSUMPTION
        if lk_text in ("0", "0,0")
        else _LK_ASSUMPTION_TEMPLATE.format(lk=lk_text)
    )
    assumptions = [
        *_ASSUMPTIONS_HEAD,
        _CF_ASSUMPTION_TEMPLATE.format(cf=cf_text),
        lk_assumption,
        _SD_HORIZON_TEMPLATE.format(
            history_end=history_end,
            scenario_end=scenario_end,
        ),
        *_ASSUMPTIONS_TAIL,
    ]
    limitations = [
        *_LIMITATIONS_HEAD,
        _coverage_limitation(),
        *_LIMITATIONS_TAIL,
    ]
    return {
        "method": method,
        "assumptions": assumptions,
        "limitations": [item for item in limitations if item],
        "disclaimer": _DISCLAIMER,
    }


def area_warnings(area_ha: float | None) -> list[str]:
    """Предупреждения по площади: одно, если площадь больше 20 км².

    ``None``, нечисловые и неположительные значения не дают предупреждения:
    это не задача проверки входа, а порог интерпретации результата. Расчёт
    при крупной площади не отменяется — предупреждение лишь просит
    осторожности.
    """
    if area_ha is None:
        return []
    try:
        value = float(area_ha)
    except (TypeError, ValueError):
        return []
    if not math.isfinite(value) or value <= 0.0:
        return []
    if value > AREA_WARNING_HA:
        return [
            f"Площадь участка {value:g} га превышает 20 км² (2000 га): "
            "результат по крупному участку следует интерпретировать "
            "с осторожностью."
        ]
    return []
