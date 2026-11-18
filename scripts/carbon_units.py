"""
Универсальный расчёт базовой линии и потенциальных углеродных единиц.

Таблица baseline.csv читается как есть: одна строка = один участок (aoi_id),
пул (pool) и один год (year_start -> year_end). Годы исторического периода
(в файле 2015 и 2019) определяются по названиям колонок reference_mean_<год>_tc_ha,
поэтому код не привязан к конкретным годам.

    python carbon_units.py case.json --baseline baseline.csv [--text]

case.json:
{
  "parts": [{"aoi_id": "RU_TVER_01", "area_ha": 100, "y_start": 2023, "y_end": 2026}],
  "E_proj": -689.33, "LK": 0, "L": -800, "U": -600, "dt": 3,
  "A": 100,            // необязательно: по умолчанию сумма площадей частей
  "E_base": -123.4,    // необязательно: если задан, таблица не нужна
  "params": {"unc_threshold": 0.10, "buffer_share": 0.15}
}
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
from dataclasses import dataclass, asdict
from typing import Dict, Iterable, List, Optional, Tuple


# ======================= Параметры методики =======================

@dataclass(frozen=True)
class Params:
    c_to_co2: float = 44 / 12        # т C -> т CO2-экв.
    unc_threshold: float = 0.10      # порог вычета за неопределённость
    buffer_share: float = 0.15       # доля резерва
    cf_agb: float = 0.47             # доля углерода в сухой биомассе, т C/т
    unc_stop_ratio: float = 1.0      # порог H/R, при котором единиц нет
    lk: float = 0.0                  # утечка по умолчанию, т CO2-экв.

    @property
    def issue_share(self) -> float:
        return 1 - self.buffer_share


@dataclass(frozen=True)
class CsvColumns:
    """Названия колонок baseline.csv."""
    aoi: str = "aoi_id"
    pool: str = "pool"
    year_start: str = "year_start"
    year_end: str = "year_end"
    stock_start: str = "baseline_stock_start_tc_ha"
    stock_end: str = "baseline_stock_end_tc_ha"
    rate: str = "historical_rate_tc_ha_yr"
    mean_pattern: str = r"reference_mean_(\d{4})_tc_ha"   # колонки со средними


class BaselineError(ValueError):
    pass


# ======================= Таблица базовой линии =======================

@dataclass
class Row:
    year_start: int
    year_end: int
    stock_start: float
    stock_end: float
    rate: float
    hist_start_mean: float
    hist_end_mean: float


class BaselineTable:
    def __init__(self, hist_start: int, hist_end: int):
        self.hist_start = hist_start
        self.hist_end = hist_end
        self._rows: Dict[Tuple[str, str], List[Row]] = {}

    def add(self, aoi: str, pool: str, row: Row) -> None:
        self._rows.setdefault((aoi, pool), []).append(row)

    def keys(self) -> List[Tuple[str, str]]:
        return sorted(self._rows)

    def rows(self, aoi: str, pool: str) -> List[Row]:
        try:
            return sorted(self._rows[(aoi, pool)], key=lambda r: r.year_start)
        except KeyError:
            raise BaselineError(
                f"Участок {aoi!r}, пул {pool!r} отсутствует в таблице: "
                "расчёт за пределами покрытия недоступен") from None

    def coverage(self, aoi: str, pool: str) -> Tuple[int, int]:
        rs = self.rows(aoi, pool)
        return rs[0].year_start, rs[-1].year_end

    def stock(self, aoi: str, pool: str, year: int) -> float:
        """Сценарный запас на начало года `year`, т C/га (прямо из таблицы).

        Сначала ищем строку, начинающуюся в `year` (берём `stock_start`),
        затем строку, заканчивающуюся в `year` (берём `stock_end`). Если год
        внутри покрытия, но ни одна строка его не покрывает (разрыв годов),
        это ошибка данных, а не повод вернуть устаревшее значение.
        """
        rows = self.rows(aoi, pool)
        for r in rows:
            if r.year_start == year:
                return r.stock_start
        for r in rows:
            if r.year_end == year:
                return r.stock_end
        lo, hi = self.coverage(aoi, pool)
        if lo <= year <= hi:
            raise BaselineError(
                f"Год {year} не покрыт ни одной строкой таблицы для "
                f"{aoi}/{pool} ({lo}–{hi})")
        raise BaselineError(
            f"Год {year} вне покрытия таблицы для {aoi}/{pool} ({lo}–{hi})")


def load_baseline_table(path: str, cols: CsvColumns = CsvColumns(),
                        delimiter: str = ",") -> BaselineTable:
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f, delimiter=delimiter)
        mean_cols = sorted(
            (int(m.group(1)), name) for name in reader.fieldnames
            if (m := re.fullmatch(cols.mean_pattern, name)))
        if len(mean_cols) != 2:
            raise BaselineError("Не найдены две колонки со средними запасами")
        (h0, c0), (h1, c1) = mean_cols
        table = BaselineTable(h0, h1)
        for row in reader:
            table.add(row[cols.aoi].strip(), row[cols.pool].strip(), Row(
                int(row[cols.year_start]), int(row[cols.year_end]),
                float(row[cols.stock_start]), float(row[cols.stock_end]),
                float(row[cols.rate]), float(row[c0]), float(row[c1])))
    return table


def series(table: BaselineTable, aoi: str, pool: str,
           y0: int, y1: int) -> Dict[int, float]:
    """Запасы на начало года для каждого года из [y0, y1], т C/га.

    Ключи идут по возрастанию лет. Год `y1` включается, если он покрыт
    таблицей (например, конечный `year_end` последней строки). Выход за
    покрытие или `y1 < y0` — `BaselineError`.
    """
    if y1 < y0:
        raise BaselineError(
            f"Конечный год ряда {y1} меньше начального {y0} для {aoi}/{pool}")
    lo, hi = table.coverage(aoi, pool)
    if y0 < lo or y1 > hi:
        raise BaselineError(
            f"Ряд {y0}–{y1} выходит за покрытие таблицы для {aoi}/{pool} "
            f"({lo}–{hi})")
    return {year: table.stock(aoi, pool, year) for year in range(y0, y1 + 1)}


# ======================= Формулы базовой линии =======================

def c_from_biomass(b: float, cf: float = 0.47) -> float:
    """Запас углерода, т C/га, из сухой биомассы `b`, т/га (доля `cf`)."""
    return b * cf


def e_from_delta_c(delta_c: float, area_ha: float) -> float:
    """Выбросы, т CO2-экв., из изменения запаса `delta_c`, т C/га, на площади."""
    return -delta_c * area_ha * (44 / 12)


def e_per_ha_per_year(e: float, area_ha: float, dt: float) -> float:
    """Удельные выбросы, т CO2-экв./(га·год), за `dt` лет на площади."""
    return e / (area_ha * dt)


def trend(c_hist_start: float, c_hist_end: float,
          hist_start: int, hist_end: int) -> float:
    """g — историческое изменение запаса, т C/га/год."""
    if hist_end <= hist_start:
        raise ValueError("hist_end должен быть больше hist_start")
    return (c_hist_end - c_hist_start) / (hist_end - hist_start)


def c_base(c_hist_end: float, g: float, year: int, hist_end: int) -> float:
    """c_base,y = max(0, c_hist_end + g * (y - hist_end))."""
    return max(0.0, c_hist_end + g * (year - hist_end))


@dataclass
class Part:
    """Часть запроса на одном участке."""
    aoi_id: str
    area_ha: float
    y_start: int
    y_end: int
    pool: str = "AGB"


def _check_part(part: Part) -> None:
    if part.area_ha <= 0:
        raise BaselineError(f"Площадь части {part.aoi_id!r} должна быть > 0")
    if part.y_end < part.y_start:
        raise BaselineError(f"{part.aoi_id}: год конца меньше года начала")


def baseline_emissions(parts: Iterable[Part], table: BaselineTable,
                       p: Params = Params()) -> float:
    """E_base, т CO2-экв.: запасы берутся из таблицы, суммирование по частям."""
    total = 0.0
    for part in parts:
        _check_part(part)
        dc = (table.stock(part.aoi_id, part.pool, part.y_end)
              - table.stock(part.aoi_id, part.pool, part.y_start))
        total += -part.area_ha * dc * p.c_to_co2
    return total


def baseline_emissions_formula(parts: Iterable[Part], table: BaselineTable,
                               p: Params = Params()) -> float:
    """То же, но по формулам g и c_base из средних значений (для сверки)."""
    total = 0.0
    for part in parts:
        _check_part(part)
        r = table.rows(part.aoi_id, part.pool)[0]
        g = trend(r.hist_start_mean, r.hist_end_mean,
                  table.hist_start, table.hist_end)
        dc = (c_base(r.hist_end_mean, g, part.y_end, table.hist_end)
              - c_base(r.hist_end_mean, g, part.y_start, table.hist_end))
        total += -part.area_ha * dc * p.c_to_co2
    return total


def verify_table(table: BaselineTable, tol: float = 1e-6) -> List[str]:
    """Сверяет запасы и скорости в таблице с формулами. Возвращает список расхождений."""
    issues = []
    for aoi, pool in table.keys():
        for r in table.rows(aoi, pool):
            g = trend(r.hist_start_mean, r.hist_end_mean,
                      table.hist_start, table.hist_end)
            for name, year, got in (("start", r.year_start, r.stock_start),
                                    ("end", r.year_end, r.stock_end)):
                exp = c_base(r.hist_end_mean, g, year, table.hist_end)
                if abs(exp - got) > tol:
                    issues.append(f"{aoi}/{pool} {year} {name}: "
                                  f"таблица={got}, формула={exp}")
            if abs(g - r.rate) > tol:
                issues.append(f"{aoi}/{pool} {r.year_start}: rate={r.rate}, g={g}")
    return issues




@dataclass
class Result:
    Q: int
    B: float = 0.0
    R: Optional[float] = None
    H: Optional[float] = None
    HR: Optional[float] = None
    UNC: Optional[float] = None
    R_adj: Optional[float] = None
    note: str = ""

    def report(self, digits: int = 3) -> str:
        rows = [
            ("R (результат отн. базовой линии), т CO2-экв.", self.R),
            ("H (расстояние до границы диапазона), т CO2-экв.", self.H),
            ("H/R", self.HR),
            ("UNC (доля вычета)", self.UNC),
            ("R_adj (после вычета), т CO2-экв.", self.R_adj),
        ]
        lines = [f"{n}: {round(v, digits)}" for n, v in rows if v is not None]
        lines.append(f"B (резерв), т CO2-экв.: {round(self.B, digits)}")
        lines.append(f"Q (число единиц): {self.Q}")
        if self.note:
            lines.append(f"Примечание: {self.note}")
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.report()


def _finite(*xs) -> bool:
    return all(isinstance(x, (int, float)) and math.isfinite(x) for x in xs)


def calc_units(A, dt, E_base, E_proj, LK, L, U, p: Params = Params()) -> Result:
    """Все величины в т CO2-экв. (A — площадь, dt — длительность периода)."""
    if not _finite(A, dt, E_base, E_proj, LK, L, U):
        return Result(0, note="Нет данных или значения не конечные")
    if A <= 0 or dt <= 0:
        return Result(0, note="A и Δt должны быть > 0")

    R = E_base - E_proj - LK
    H = max(E_proj - L, U - E_proj)

    if H < 0:
        return Result(0, R=R, H=H, note="H < 0: недопустимый диапазон")
    if R <= 0:
        return Result(0, R=R, H=H, note="R ≤ 0, H/R не вычисляется")

    hr = H / R
    if hr >= p.unc_stop_ratio:
        return Result(0, R=R, H=H, HR=hr, note="H/R ≥ 1")

    unc = min(1.0, max(0.0, hr - p.unc_threshold))
    r_adj = R * (1 - unc)
    return Result(Q=math.floor(r_adj * p.issue_share), B=r_adj * p.buffer_share,
                  R=R, H=H, HR=hr, UNC=unc, R_adj=r_adj)


# ======================= Сквозной расчёт =======================

def run_case(case: dict, baseline_path: Optional[str] = None) -> Result:
    p = Params(**case.get("params", {}))
    parts = [Part(**x) for x in case.get("parts", [])]

    if "E_base" in case:
        e_base = case["E_base"]
    else:
        if not baseline_path:
            raise BaselineError("Нужен E_base в кейсе или путь к baseline.csv")
        e_base = baseline_emissions(parts, load_baseline_table(baseline_path), p)

    area = case.get("A", sum(x.area_ha for x in parts))
    return calc_units(area, case.get("dt"), e_base, case.get("E_proj"),
                      case.get("LK", p.lk), case.get("L"), case.get("U"), p)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("case", help="JSON-файл с описанием кейса")
    ap.add_argument("--baseline", help="путь к baseline.csv")
    ap.add_argument("--text", action="store_true", help="текстовый отчёт вместо JSON")
    args = ap.parse_args()

    with open(args.case, encoding="utf-8") as f:
        case = json.load(f)
    try:
        res = run_case(case, args.baseline)
    except BaselineError as e:
        res = Result(0, note=str(e))
    print(res if args.text else json.dumps(asdict(res), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()