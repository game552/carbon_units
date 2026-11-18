"""Декларативные модели слоя персистентности (срез S9, SQLAlchemy 2.0).

Таблицы:
- ``aoi`` — участки (AOI) и их площадь;
- ``sources`` — источники данных/методик;
- ``parameters`` — параметры методики (сырые значения, например ``44/12``);
- ``baseline`` — базовая линия по участку и пулу;
- ``catalog`` — каталог файлов данных с провенансом (SHA-256);
- ``calc_results`` — сохранённые отчёты расчётов (идемпотентность по хешу входа);
- ``cache_manifest`` — манифест кеша скачанных/производных данных.

JSON-поля хранятся как ``TEXT``: сериализация/десериализация — в
``app.db.repository``. Импорт модуля не создаёт соединений и файлов БД.
Метки времени (``created_at``) хранятся как naive UTC (см. :func:`utcnow`).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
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


class Aoi(Base):
    """Участок анализа (area of interest)."""

    __tablename__ = "aoi"

    aoi_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    area_ha: Mapped[float | None] = mapped_column(Float)
    description: Mapped[str | None] = mapped_column(Text)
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
    # JSON-массив URL (TEXT).
    urls: Mapped[str | None] = mapped_column(Text)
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
    """Строка базовой линии: запасы на границах лет и исторический темп."""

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
    # JSON-объект «год -> историческое среднее» (TEXT).
    hist_means_json: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(String(128))
    source_start: Mapped[str | None] = mapped_column(Text)
    source_end: Mapped[str | None] = mapped_column(Text)


class Catalog(Base):
    """Каталог файлов данных с провенансом (SHA-256, размер)."""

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
    period: Mapped[str | None] = mapped_column(String(64))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)


class CalcResult(Base):
    """Сохранённый расчёт: отчёт в JSON и хеш входа для идемпотентности."""

    __tablename__ = "calc_results"

    calc_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    status_reason: Mapped[str | None] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    # Полный отчёт контракта S1, сериализованный в JSON (TEXT).
    report_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), default=utcnow, server_default=func.now()
    )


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


__all__ = [
    "Aoi",
    "Baseline",
    "CacheManifest",
    "CalcResult",
    "Catalog",
    "Parameter",
    "Source",
    "utcnow",
]
