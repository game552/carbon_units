"""JSON-контракт отчёта о расчёте потенциальных углеродных единиц.

Модуль фиксирует структуру ответа API (срез S1). Модели описывают только
форму данных: расчёт и эндпоинты живут в других срезах.

Соглашения:
- все величины — в единицах, явно перечисленных в ``UnitsInfo``;
- ``extra="forbid"``: неизвестные поля отвергаются, чтобы контракт не
  «расползался» молча;
- ``status_reason`` обязателен при ``status != "ok"``; при ``status == "ok"``
  он может быть ``None`` или содержать причину (например, почему ``Q = 0``);
- ``schema_version`` меняется только по согласованию (см. docs/api_contract.md).
"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Версия JSON-контракта. Меняется только по согласованию с Андреем.
# 1.1: status_reason допустим при status="ok"; geometry у ChangeFeature
# необязательна (площадь события — в properties); stock.current_tc_ha может
# быть null при отсутствии данных; YearlySeries.points может быть пустым;
# в ParamsInfo добавлены cf_agb/unc_stop_ratio/lk.
# 1.2 (аддитивно): в UnitsInfo добавлены технические величины (E, ΔC, R, H,
# H/R, доля неопределённости, стоимости), в StockInfo — пригодная площадь и
# доля пригодных данных, в корне — warnings и methodology (MethodologyInfo).
# Новые поля необязательны, поэтому payload'ы 1.1 остаются валидными.
SCHEMA_VERSION = "1.2"

# Ссылка на мета-схему, которую кладём в сгенерированный JSON Schema.
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"

# Предел числа вершин геометрии для входных API-запросов.
MAX_GEOMETRY_POINTS = 200_000


def count_geometry_points(value: object) -> int:
    """Число координатных пар в произвольно вложенном GeoJSON-массиве."""
    if not isinstance(value, list):
        return 0
    if len(value) >= 2 and all(
        isinstance(item, (int, float)) and not isinstance(item, bool)
        for item in value[:2]
    ):
        return 1
    return sum(count_geometry_points(item) for item in value)


class _StrictModel(BaseModel):
    """Базовая модель: запрет лишних полей и проверка при присваивании."""

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        str_strip_whitespace=True,
    )


class ReportStatus(str, Enum):
    """Итоговый статус расчёта."""

    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class CauseStatus(str, Enum):
    """Установленность причины изменения запаса."""

    CONFIRMED = "confirmed"
    NOT_ESTABLISHED = "not_established"


class GeoJsonGeometry(_StrictModel):
    """Геометрия GeoJSON (полигон или мультиполигон)."""

    type: Literal["Polygon", "MultiPolygon"]
    coordinates: list[Any]


class InputInfo(_StrictModel):
    """Входные данные расчёта: участки, площадь, годы, полигон."""

    aoi_ids: list[str] = Field(min_length=1)
    area_ha: float = Field(gt=0)
    year_start: int
    year_end: int
    geometry: GeoJsonGeometry | None = None

    @model_validator(mode="after")
    def _check_years(self) -> "InputInfo":
        if self.year_end < self.year_start:
            raise ValueError("year_end должен быть не меньше year_start")
        return self


class AoiStock(_StrictModel):
    """Запас по одному участку на отчётный год."""

    aoi_id: str
    current_tc_ha: float = Field(ge=0)
    area_ha: float = Field(gt=0)
    total_tc: float = Field(ge=0)


class StockInfo(_StrictModel):
    """Текущая масса на отчётный год (по умолчанию 2024) в т C/га.

    ``current_tc_ha`` равен ``None``, если наблюдаемых данных нет: нулевой
    запас в этом случае был бы фиктивной величиной, а не измерением.
    ``suitable_area_ha`` — площадь, по которой есть пригодные данные;
    ``suitable_data_share`` — её доля от ``input.area_ha`` (0..1).
    """

    current_tc_ha: float | None = Field(ge=0)
    year: int = 2024
    pool: str = "AGB"
    total_tc: float | None = Field(default=None, ge=0)
    by_aoi: list[AoiStock] = Field(default_factory=list)
    suitable_area_ha: float | None = Field(default=None, ge=0)
    suitable_data_share: float | None = Field(default=None, ge=0, le=1)


class UncertaintyInfo(_StrictModel):
    """Диапазон [lower, upper] для E и признак сценарности."""

    lower: float
    upper: float
    label: str = "сценарный"
    is_scenario: bool = True
    unit: str = "т CO2-экв."

    @model_validator(mode="after")
    def _check_range(self) -> "UncertaintyInfo":
        if self.lower > self.upper:
            raise ValueError("lower не может быть больше upper")
        return self


class UnitsInfo(_StrictModel):
    """Единицы измерения и результат в потенциальных единицах.

    Технические величины (срез 1.2) необязательны: старые отчёты их не
    содержат. ``e_t_co2e_ha_yr`` — годовые удельные выбросы;
    ``delta_c_tc_total``/``delta_c_tc_ha`` — изменение запаса всего и на гектар;
    ``r_t_co2e``/``h_t_co2e`` — выбросы и поправка на неопределённость (т CO2-экв.);
    ``h_over_r`` — их отношение; ``unc_share`` — доля неопределённости;
    ``v_*_rub`` — стоимость единиц по низкому/базовому/высокому сценарию, ₽.
    """

    agb: str = "т C"
    stock: str = "т C/га"
    emissions: str = "т CO2-экв."
    area: str = "га"
    unit: str = "потенциальная единица"
    potential_units: int = Field(ge=0)
    buffer_t_co2e: float | None = None
    r_adj_t_co2e: float | None = None
    e_t_co2e_ha_yr: float | None = None
    delta_c_tc_total: float | None = None
    delta_c_tc_ha: float | None = None
    r_t_co2e: float | None = None
    h_t_co2e: float | None = None
    h_over_r: float | None = None
    unc_share: float | None = None
    v_low_rub: float | None = None
    v_base_rub: float | None = None
    v_high_rub: float | None = None


class YearlyPoint(_StrictModel):
    """Значения одного года годового ряда."""

    year: int
    stock_tc_ha: float = Field(ge=0)
    delta_tc_ha: float
    emissions_t_co2e: float


class YearlySeries(_StrictModel):
    """Годовой ряд и отдельно накопленное изменение (не смешиваются).

    ``points`` может быть пустым, если наблюдений нет: подставлять фиктивные
    нулевые годы запрещено.
    """

    points: list[YearlyPoint] = Field(default_factory=list)
    cumulative_delta_tc_ha: float
    cumulative_emissions_t_co2e: float

    @model_validator(mode="after")
    def _check_years(self) -> "YearlySeries":
        years = [p.year for p in self.points]
        if years != sorted(set(years)):
            raise ValueError("годы в points должны быть уникальны и возрастать")
        return self


class ChangeProperties(_StrictModel):
    """Атрибуты одного изменения в GeoJSON FeatureCollection."""

    area_ha: float = Field(gt=0)
    date_min: date
    date_max: date
    delta_c_tc: float
    share_of_total: float = Field(ge=0, le=1)
    cause_status: CauseStatus
    evidence: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_dates(self) -> "ChangeProperties":
        if self.date_max < self.date_min:
            raise ValueError("date_max не может быть раньше date_min")
        return self


class ChangeFeature(_StrictModel):
    """GeoJSON Feature с атрибутами изменения.

    ``geometry`` необязательна: если источники дают только атрибуты события
    (площадь, даты, ΔC), геометрия остаётся ``None``. Площадь события и все
    прочие величины — в ``properties``; подменять геометрию всей части запроса
    нельзя, иначе карта будет вводить в заблуждение.
    """

    type: Literal["Feature"] = "Feature"
    geometry: GeoJsonGeometry | None = None
    properties: ChangeProperties


class ChangesFeatureCollection(_StrictModel):
    """GeoJSON FeatureCollection изменений."""

    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[ChangeFeature] = Field(default_factory=list)


class SourceInfo(_StrictModel):
    """Источник данных: имя, версия, sha256 и дата."""

    name: str
    version: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    date: date
    uri: str | None = None


class DatesInfo(_StrictModel):
    """Ключевые даты и годы расчёта."""

    computed_at: datetime
    history_start_year: int
    history_end_year: int
    scenario_end_year: int


class ParamsInfo(_StrictModel):
    """Параметры расчёта (синхронны с parameters.csv)."""

    c_to_co2: float = Field(gt=0)
    unc_threshold: float = Field(ge=0, le=1)
    buffer_share: float = Field(ge=0, le=1)
    issue_share: float = Field(ge=0, le=1)
    cf_agb: float = Field(gt=0)
    unc_stop_ratio: float = Field(ge=0)
    lk: float = Field(ge=0)
    price_low: float | None = Field(default=None, ge=0)
    price_base: float | None = Field(default=None, ge=0)
    price_high: float | None = Field(default=None, ge=0)


class MethodologyInfo(_StrictModel):
    """Оговорки методики: допущения, ограничения и дисклеймер.

    ``method`` необязателен — краткое имя методики. Списки допускаются
    пустыми: отчёт может их не детализировать.
    """

    assumptions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    disclaimer: str
    method: str | None = None


class Report(_StrictModel):
    """Корневой отчёт о расчёте потенциальных углеродных единиц."""

    calc_id: UUID
    status: ReportStatus
    status_reason: str | None = None
    input: InputInfo
    stock: StockInfo
    uncertainty: UncertaintyInfo
    units: UnitsInfo
    yearly: YearlySeries
    changes_geojson: ChangesFeatureCollection
    sources: list[SourceInfo] = Field(min_length=1)
    dates: DatesInfo
    params: ParamsInfo
    schema_version: str = Field(pattern=r"^\d+\.\d+$")
    warnings: list[str] = Field(default_factory=list)
    methodology: MethodologyInfo | None = None

    @model_validator(mode="after")
    def _check_status_reason(self) -> "Report":
        # Причина обязательна для любого статуса, кроме «ok».
        # При «ok» причина допустима: например, данные полные, но Q = 0.
        if self.status is not ReportStatus.OK and not (
            self.status_reason and self.status_reason.strip()
        ):
            raise ValueError("status_reason обязателен при status != 'ok'")
        return self


def report_json_schema() -> dict[str, Any]:
    """JSON Schema (draft 2020-12) корневого отчёта с мета-ссылкой."""
    schema = Report.model_json_schema()
    return {"$schema": JSON_SCHEMA_DIALECT, **schema}
