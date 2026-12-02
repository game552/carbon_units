"""Декларативные модели слоя персистентности (SQLAlchemy 2.0).

Таблицы-справочники:
- ``aoi`` — участки (AOI): регион, годы анализа, роль выборки, геометрия;
- ``sources`` — источники данных/методик (DOI, лицензия, атрибуция);
- ``parameters`` — параметры методики (сырые значения, например ``44/12``);
- ``baseline`` — базовая линия по участку и пулу (референсные годы/средние);
- ``catalog`` — каталог файлов данных с провенансом (SHA-256, CRS, dtype);
- ``cache_manifest`` — манифест кеша скачанных/производных данных;
- ``reference_import`` — журнал импорта справочников (путь, SHA-256, строки);
- ``data_fragment`` — провенанс скачанных фрагментов растров (E1/E2).

Таблицы расчёта:
- ``calc`` — сохранённые отчёты расчётов (идемпотентность по хешу входа);
- ``calc_stock``, ``calc_stock_by_aoi``, ``calc_yearly``, ``calc_units``,
  ``calc_uncertainty``, ``calc_change``, ``calc_source``, ``calc_input_aoi``,
  ``calc_warning`` — нормализованные срезы отчёта (``calc_id`` -> CASCADE).

JSON-поля хранятся как ``TEXT``: сериализация/десериализация — на границе
репозитория/нормализатора. Импорт модуля не создаёт соединений и файлов БД.
Метки времени (``created_at``) хранятся как naive UTC (см. :func:`utcnow`).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def utcnow() -> datetime:
    """Текущее время в UTC без ``tzinfo`` (в БД хранится naive UTC).

    SQLite не хранит часовой пояс, поэтому на границе слоя БД все метки
    времени нормализуются к naive UTC — сравнение значений предсказуемо.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------------- справочники -------------------------------


class Aoi(Base):
    """Участок анализа (area of interest) и его проектные атрибуты."""

    __tablename__ = "aoi"

    aoi_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    area_ha: Mapped[float | None] = mapped_column(Float)
    description: Mapped[str | None] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(String(255))
    analysis_start_year: Mapped[int | None] = mapped_column(Integer)
    analysis_end_year: Mapped[int | None] = mapped_column(Integer)
    selection_role: Mapped[str | None] = mapped_column(String(64))
    project_status: Mapped[str | None] = mapped_column(String(64))
    stand_age: Mapped[float | None] = mapped_column(Float)
    dominant_species: Mapped[str | None] = mapped_column(String(255))
    site_class: Mapped[str | None] = mapped_column(String(64))
    bbox_west: Mapped[float | None] = mapped_column(Float)
    bbox_south: Mapped[float | None] = mapped_column(Float)
    bbox_east: Mapped[float | None] = mapped_column(Float)
    bbox_north: Mapped[float | None] = mapped_column(Float)
    baseline_id: Mapped[str | None] = mapped_column(String(64))
    # GeoJSON геометрии участка (TEXT).
    geometry_geojson: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now()
    )


class Source(Base):
    """Источник данных или методики (IPCC, ESA CCI и т. п.)."""

    __tablename__ = "sources"

    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    product: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str | None] = mapped_column(String(64))
    primary_url: Mapped[str | None] = mapped_column(Text)
    doi: Mapped[str | None] = mapped_column(String(255))
    license_url: Mapped[str | None] = mapped_column(Text)
    redistribution_basis: Mapped[str | None] = mapped_column(Text)
    required_attribution: Mapped[str | None] = mapped_column(Text)
    access_date: Mapped[str | None] = mapped_column(String(10))
    limitations: Mapped[str | None] = mapped_column(Text)


class Parameter(Base):
    """Параметр методики: сырое значение, единица, вид, источник."""

    __tablename__ = "parameters"

    parameter: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(128))
    kind: Mapped[str | None] = mapped_column(String(128))
    source_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("sources.source_id")
    )
    locator: Mapped[str | None] = mapped_column(Text)
    applicability: Mapped[str | None] = mapped_column(Text)


class Baseline(Base):
    """Строка базовой линии: запасы на границах лет и референсные средние."""

    __tablename__ = "baseline"
    __table_args__ = (
        UniqueConstraint(
            "aoi_id", "pool", "year_start", name="uq_baseline_aoi_pool_year"
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    baseline_id: Mapped[str | None] = mapped_column(String(64))
    aoi_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("aoi.aoi_id"), nullable=False, index=True
    )
    pool: Mapped[str] = mapped_column(String(32), nullable=False, default="AGB")
    year_start: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    year_end: Mapped[int] = mapped_column(Integer, nullable=False)
    stock_start_tc_ha: Mapped[float] = mapped_column(Float, nullable=False)
    stock_end_tc_ha: Mapped[float] = mapped_column(Float, nullable=False)
    rate_tc_ha_yr: Mapped[float] = mapped_column(Float, nullable=False)
    reference_mean_start_year: Mapped[int | None] = mapped_column(Integer)
    reference_mean_start_tc_ha: Mapped[float | None] = mapped_column(Float)
    reference_mean_end_year: Mapped[int | None] = mapped_column(Integer)
    reference_mean_end_tc_ha: Mapped[float | None] = mapped_column(Float)
    baseline_delta_tc_ha: Mapped[float | None] = mapped_column(Float)
    history_product: Mapped[str | None] = mapped_column(String(64))
    clipped_at_zero: Mapped[bool | None] = mapped_column(Boolean)
    kind: Mapped[str | None] = mapped_column(String(128))
    source_start: Mapped[str | None] = mapped_column(Text)
    source_end: Mapped[str | None] = mapped_column(Text)


class Catalog(Base):
    """Каталог файлов данных с провенансом (SHA-256, размер, CRS, dtype)."""

    __tablename__ = "catalog"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    relative_path: Mapped[str] = mapped_column(
        Text, nullable=False, unique=True, index=True
    )
    aoi_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("aoi.aoi_id"), index=True
    )
    # JSON-массив идентификаторов источников (TEXT).
    source_ids: Mapped[str | None] = mapped_column(Text)
    product_version: Mapped[str | None] = mapped_column(String(64))
    observation_or_scenario_period: Mapped[str | None] = mapped_column(String(64))
    data_kind: Mapped[str | None] = mapped_column(String(64))
    bands_or_fields: Mapped[str | None] = mapped_column(Text)
    units: Mapped[str | None] = mapped_column(String(128))
    scale_and_offset: Mapped[str | None] = mapped_column(Text)
    dtype: Mapped[str | None] = mapped_column(String(64))
    shape_rows_cols_bands: Mapped[str | None] = mapped_column(String(64))
    crs: Mapped[str | None] = mapped_column(String(64))
    pixel_size_native_units: Mapped[float | None] = mapped_column(Float)
    nodata: Mapped[float | None] = mapped_column(Float)
    processing: Mapped[str | None] = mapped_column(Text)
    original_urls_or_inputs: Mapped[str | None] = mapped_column(Text)
    license_source_ids: Mapped[str | None] = mapped_column(Text)
    retrieved_or_created_date: Mapped[str | None] = mapped_column(String(32))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)


class CacheManifest(Base):
    """Запись манифеста кеша: какой файл какой версии источника получен."""

    __tablename__ = "cache_manifest"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str | None] = mapped_column(String(64), index=True)
    aoi_id: Mapped[str | None] = mapped_column(String(64), index=True)
    version: Mapped[str | None] = mapped_column(String(64))
    path: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now()
    )


class ReferenceImport(Base):
    """Журнал импорта справочников: путь, вид, SHA-256, размер, число строк."""

    __tablename__ = "reference_import"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    relative_path: Mapped[str] = mapped_column(
        Text, nullable=False, unique=True, index=True
    )
    kind: Mapped[str | None] = mapped_column(String(64))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    row_count: Mapped[int | None] = mapped_column(Integer)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now()
    )


class DataFragment(Base):
    """Провенанс скачанного фрагмента растра (E1/E2).

    Идемпотентность задаёт уникальный ключ
    ``(source_id, tile_key, role, request_hash)``: повторная загрузка того же
    фрагмента обновляет запись, а не создаёт дубль.
    """

    __tablename__ = "data_fragment"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "tile_key",
            "role",
            "request_hash",
            name="uq_data_fragment_identity",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sources.source_id"), nullable=False
    )
    product: Mapped[str | None] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    tile_key: Mapped[str] = mapped_column(String(128), nullable=False)
    bbox_west: Mapped[float | None] = mapped_column(Float)
    bbox_south: Mapped[float | None] = mapped_column(Float)
    bbox_east: Mapped[float | None] = mapped_column(Float)
    bbox_north: Mapped[float | None] = mapped_column(Float)
    crs: Mapped[str | None] = mapped_column(String(64))
    resolution_m: Mapped[float | None] = mapped_column(Float)
    sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    local_path: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ok")
    license_accepted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now()
    )


# --------------------------------- расчёт ---------------------------------


class Calc(Base):
    """Сохранённый расчёт: отчёт в JSON и денормализованные поля для выборок.

    ``CalcResult`` — исторический алиас (:data:`CalcResult`) для обратной
    совместимости импортов; сама таблица называется ``calc``.
    """

    __tablename__ = "calc"

    calc_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    input_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    status_reason: Mapped[str | None] = mapped_column(Text)
    schema_version: Mapped[str] = mapped_column(String(8), nullable=False)
    area_ha: Mapped[float] = mapped_column(Float, nullable=False)
    year_start: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    year_end: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    # GeoJSON входной геометрии (TEXT).
    input_geometry_json: Mapped[str | None] = mapped_column(Text)
    computed_at: Mapped[str | None] = mapped_column(String(40))
    history_start_year: Mapped[int | None] = mapped_column(Integer)
    history_end_year: Mapped[int | None] = mapped_column(Integer)
    scenario_end_year: Mapped[int | None] = mapped_column(Integer)
    cumulative_delta_tc_ha: Mapped[float] = mapped_column(
        Float, nullable=False, default=0, server_default="0"
    )
    cumulative_emissions_t_co2e: Mapped[float] = mapped_column(
        Float, nullable=False, default=0, server_default="0"
    )
    # JSON-объекты параметров и методики (TEXT).
    params_json: Mapped[str | None] = mapped_column(Text)
    methodology_json: Mapped[str | None] = mapped_column(Text)
    # Полный отчёт контракта, сериализованный в JSON (TEXT).
    report_json: Mapped[str] = mapped_column(Text, nullable=False)
    # Момент нормализации отчёта в дочерние таблицы (naive UTC).
    normalized_at: Mapped[datetime | None] = mapped_column(DateTime())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now(), index=True
    )


# Исторический алиас: код и внешние импорты продолжают работать.
CalcResult = Calc


class CalcStock(Base):
    """Сводный запас отчёта (``stock``) на отчётный год."""

    __tablename__ = "calc_stock"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    current_tc_ha: Mapped[float | None] = mapped_column(Float)
    year: Mapped[int | None] = mapped_column(Integer)
    pool: Mapped[str | None] = mapped_column(String(32))
    total_tc: Mapped[float | None] = mapped_column(Float)
    suitable_area_ha: Mapped[float | None] = mapped_column(Float)
    suitable_data_share: Mapped[float | None] = mapped_column(Float)


class CalcStockByAoi(Base):
    """Запас по одному участку в рамках расчёта."""

    __tablename__ = "calc_stock_by_aoi"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    aoi_id: Mapped[str] = mapped_column(String(64), primary_key=True, index=True)
    ordinal: Mapped[int | None] = mapped_column(Integer)
    current_tc_ha: Mapped[float | None] = mapped_column(Float)
    area_ha: Mapped[float | None] = mapped_column(Float)
    total_tc: Mapped[float | None] = mapped_column(Float)


class CalcYearly(Base):
    """Точка годового ряда расчёта."""

    __tablename__ = "calc_yearly"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    year: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    stock_tc_ha: Mapped[float | None] = mapped_column(Float)
    delta_tc_ha: Mapped[float | None] = mapped_column(Float)
    emissions_t_co2e: Mapped[float | None] = mapped_column(Float)


class CalcUnits(Base):
    """Единицы измерения и результат в потенциальных единицах."""

    __tablename__ = "calc_units"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    agb: Mapped[str | None] = mapped_column(String(64))
    stock: Mapped[str | None] = mapped_column(String(64))
    emissions: Mapped[str | None] = mapped_column(String(64))
    area: Mapped[str | None] = mapped_column(String(64))
    unit: Mapped[str | None] = mapped_column(String(64))
    potential_units: Mapped[int | None] = mapped_column(Integer)
    buffer_t_co2e: Mapped[float | None] = mapped_column(Float)
    r_adj_t_co2e: Mapped[float | None] = mapped_column(Float)
    e_t_co2e_ha_yr: Mapped[float | None] = mapped_column(Float)
    delta_c_tc_total: Mapped[float | None] = mapped_column(Float)
    delta_c_tc_ha: Mapped[float | None] = mapped_column(Float)
    r_t_co2e: Mapped[float | None] = mapped_column(Float)
    h_t_co2e: Mapped[float | None] = mapped_column(Float)
    h_over_r: Mapped[float | None] = mapped_column(Float)
    unc_share: Mapped[float | None] = mapped_column(Float)
    v_low_rub: Mapped[float | None] = mapped_column(Float)
    v_base_rub: Mapped[float | None] = mapped_column(Float)
    v_high_rub: Mapped[float | None] = mapped_column(Float)


class CalcUncertainty(Base):
    """Диапазон неопределённости результата."""

    __tablename__ = "calc_uncertainty"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    lower: Mapped[float | None] = mapped_column(Float)
    upper: Mapped[float | None] = mapped_column(Float)
    label: Mapped[str | None] = mapped_column(String(64))
    is_scenario: Mapped[bool | None] = mapped_column(Boolean)
    unit: Mapped[str | None] = mapped_column(String(64))


class CalcChange(Base):
    """Одно изменение запаса из ``changes_geojson`` отчёта."""

    __tablename__ = "calc_change"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    area_ha: Mapped[float | None] = mapped_column(Float)
    date_min: Mapped[str | None] = mapped_column(String(10))
    date_max: Mapped[str | None] = mapped_column(String(10))
    delta_c_tc: Mapped[float | None] = mapped_column(Float)
    share_of_total: Mapped[float | None] = mapped_column(Float)
    cause_status: Mapped[str | None] = mapped_column(String(16), index=True)
    # JSON-массив строк-обоснований (TEXT).
    evidence_json: Mapped[str | None] = mapped_column(Text)
    # GeoJSON геометрии изменения (TEXT); может отсутствовать.
    geometry_json: Mapped[str | None] = mapped_column(Text)


class CalcSource(Base):
    """Источник данных, использованный в расчёте."""

    __tablename__ = "calc_source"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(Text)
    version: Mapped[str | None] = mapped_column(String(64))
    sha256: Mapped[str | None] = mapped_column(String(64))
    date: Mapped[str | None] = mapped_column(String(10))
    uri: Mapped[str | None] = mapped_column(Text)


class CalcInputAoi(Base):
    """Участок из входных данных расчёта (``input.aoi_ids``)."""

    __tablename__ = "calc_input_aoi"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Без FK: вход может ссылаться на AOI, ещё не загруженный в справочник.
    aoi_id: Mapped[str] = mapped_column(String(64), index=True)


class Job(Base):
    """Асинхронное задание расчёта (E4).

    ``request_json`` — исходное тело ``CalculateRequest``; воркер разбирает
    его и вызывает расчёт. Статусы: ``queued`` -> ``running`` ->
    ``ok``/``failed``. ``calc_id`` заполняется при успехе, ``error`` — при
    сбое. Один воркер обрабатывает задания по одному (SQLite).
    """

    __tablename__ = "job"

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    request_json: Mapped[str] = mapped_column(Text, nullable=False)
    calc_id: Mapped[str | None] = mapped_column(String(36))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now(), index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime())


class CalcWarning(Base):
    """Предупреждение расчёта (``warnings`` отчёта)."""

    __tablename__ = "calc_warning"

    calc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("calc.calc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str | None] = mapped_column(Text)


__all__ = [
    "Aoi",
    "Baseline",
    "CacheManifest",
    "Calc",
    "CalcChange",
    "CalcInputAoi",
    "CalcResult",
    "CalcSource",
    "CalcStock",
    "CalcStockByAoi",
    "CalcUncertainty",
    "CalcUnits",
    "CalcWarning",
    "CalcYearly",
    "Catalog",
    "DataFragment",
    "Job",
    "Parameter",
    "ReferenceImport",
    "Source",
    "utcnow",
]
