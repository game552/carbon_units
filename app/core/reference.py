"""Справочники расчёта: единый объект для CSV и БД (E4).

Модуль собирает всё, что расчёту нужно помимо растров: таблицу базовой
линии, параметры методики, полигоны AOI и каталог провенанса.
:func:`app.service.calc_service.calculate` получает готовый
:class:`ReferenceData` и остаётся чистым — никаких обращений к БД внутри.

Два источника:

* :meth:`ReferenceData.from_csv` — прежнее поведение по ``app/data``;
* :meth:`ReferenceData.from_db` — справочники из БД (``repository.load_*``).

:meth:`ReferenceData.fingerprint` — стабильный SHA-256 по содержимому
baseline + parameters + геометрии AOI. Служебные метки (``imported_at``,
``created_at``) в отпечаток не входят, поэтому правка значений в БД меняет
``input_hash`` сохранённого расчёта, а повторный импорт тех же данных — нет.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shapely.errors import GEOSException
from shapely.geometry.base import BaseGeometry

from app.core.baseline import (
    BaselineError,
    BaselineTable,
    baseline_table_from_rows,
    load_baseline_table,
)
from app.core.catalog import load_catalog
from app.core.geometry import load_polygon
from app.core.params import (
    MethodologyParams,
    load_params,
    params_from_values,
)
from app.core.stock import DEFAULT_DATA_DIR

# Имена файлов справочников внутри каталога данных.
AREAS_FILENAME = "areas.geojson"
BASELINE_RELPATH = "methodology/baseline.csv"
PARAMS_RELPATH = "methodology/parameters.csv"
CATALOG_FILENAME = "file_catalog.csv"

# Режимы источника справочников.
MODE_CSV = "csv"
MODE_DB = "db"

# Имя источника провенанса для справочников из БД.
DB_SOURCE_NAME = "Справочники БД"

logger = logging.getLogger(__name__)

# Кэш справочников по (метка движка, поколение импорта, data_dir). Метка
# движка не даёт кэшу переехать между базами; поколение меняется при импорте.
_DB_CACHE: dict[tuple[str, Any, str], tuple[float, "ReferenceData"]] = {}
_DB_CACHE_LIMIT = 8
# Небольшой TTL: ручная правка БД подхватится без рестарта.
_DB_CACHE_TTL_SECONDS = 60.0
_DB_CACHE_LOCK = threading.Lock()


class ReferenceDataUnavailable(RuntimeError):
    """Справочников недостаточно для расчёта (причина — в сообщении)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    """Каталог данных: переданный или ``app/data`` по умолчанию."""
    return Path(data_dir) if data_dir is not None else Path(DEFAULT_DATA_DIR)


def _resolve_path(explicit: str | Path | None, base: Path, relative: str) -> Path:
    """Путь из аргумента или относительный путь внутри каталога данных."""
    return Path(explicit) if explicit is not None else base / relative


@dataclass
class ReferenceData:
    """Справочники расчёта и их провенанс.

    ``baseline_table``/``params`` могут быть ``None`` только в CSV-режиме,
    когда соответствующий файл недоступен: сервис тогда возвращает отчёт со
    статусом ``failed`` и причиной (прежнее поведение). В режиме БД оба
    значения гарантированы, иначе поднимается :class:`ReferenceDataUnavailable`.

    ``areas_error``/``baseline_error``/``params_error`` хранят причину
    недоступности частей справочников, чтобы сервис сформировал понятный
    ``status_reason``.
    """

    baseline_table: BaselineTable | None
    params: MethodologyParams | None
    aoi_geometries: dict[str, BaseGeometry] = field(default_factory=dict)
    catalog: Any = None
    mode: str = MODE_CSV
    areas_error: str | None = None
    baseline_error: str | None = None
    params_error: str | None = None
    data_dir: Path | None = None
    baseline_path: Path | None = None
    params_path: Path | None = None
    _fingerprint_cache: str | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def is_db(self) -> bool:
        """Справочники прочитаны из БД."""
        return self.mode == MODE_DB

    # ------------------------------------------------------------------ CSV

    @classmethod
    def from_csv(
        cls,
        data_dir: str | Path | None = None,
        baseline_path: str | Path | None = None,
        params_path: str | Path | None = None,
        areas_path: str | Path | None = None,
        catalog_path: str | Path | None = None,
        *,
        params_loader: Callable[[str], MethodologyParams] | None = None,
        baseline_loader: Callable[[str], BaselineTable] | None = None,
        areas_loader: Callable[..., dict[str, BaseGeometry]] | None = None,
        catalog_loader: Callable[[str | Path], Any] | None = None,
    ) -> ReferenceData:
        """Справочники из ``app/data`` (текущее CSV/GeoJSON-поведение).

        ``*_loader`` — точки подмены для тестов; по умолчанию используются
        функции соответствующих модулей (``load_params``,
        ``load_baseline_table``, загрузчик ``areas.geojson`` из сервиса).
        """
        base = _resolve_data_dir(data_dir)
        baseline_file = _resolve_path(baseline_path, base, BASELINE_RELPATH)
        params_file = _resolve_path(params_path, base, PARAMS_RELPATH)
        catalog_file = _resolve_path(catalog_path, base, CATALOG_FILENAME)

        if params_loader is None:
            params_loader = load_params
        if baseline_loader is None:
            baseline_loader = load_baseline_table
        if catalog_loader is None:
            catalog_loader = load_catalog
        if areas_loader is None:
            areas_loader = _load_areas_geojson

        methodology: MethodologyParams | None
        params_error: str | None = None
        try:
            methodology = params_loader(str(params_file))
        except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
            logger.warning("параметры методики недоступны: %s", exc)
            methodology = None
            params_error = str(exc)

        table: BaselineTable | None
        baseline_error: str | None = None
        try:
            table = baseline_loader(str(baseline_file))
        except (OSError, ValueError, BaselineError, KeyError, TypeError, csv.Error) as exc:
            # Пустой файл (``fieldnames is None``), CSV без обязательной колонки
            # (``KeyError``) и битые кавычки (``csv.Error``) — недоступность
            # справочника, а не 500: сервис сформирует ``failed``-отчёт.
            logger.warning("таблица базовой линии недоступна: %s", exc)
            table = None
            baseline_error = str(exc)

        aoi_geometries: dict[str, BaseGeometry] = {}
        areas_error: str | None = None
        try:
            aoi_geometries = dict(areas_loader(base, areas_path))
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            GEOSException,
        ) as exc:
            logger.warning("не удалось прочитать полигоны AOI: %s", exc)
            areas_error = str(exc)

        catalog: Any = None
        try:
            catalog = catalog_loader(catalog_file)
        except (OSError, ValueError):
            catalog = None

        return cls(
            baseline_table=table,
            params=methodology,
            aoi_geometries=aoi_geometries,
            catalog=catalog,
            mode=MODE_CSV,
            areas_error=areas_error,
            baseline_error=baseline_error,
            params_error=params_error,
            data_dir=base,
            baseline_path=baseline_file,
            params_path=params_file,
        )

    # ------------------------------------------------------------------- БД

    @classmethod
    def from_db(
        cls, session: Any, data_dir: str | Path | None = None
    ) -> ReferenceData:
        """Справочники из БД через ``repository.load_*``.

        Геометрия AOI берётся из ``aoi.geometry_geojson``. Если справочники
        неполны (нет AOI с геометрией, базовой линии или обязательных
        параметров), поднимается :class:`ReferenceDataUnavailable` с
        понятной причиной — сервис превратит её в ``failed``-отчёт.
        """
        # Импорт локальный: ``app.core`` остаётся независимым от слоя БД,
        # пока справочники читаются из CSV.
        from app.db import repository

        bind = session.get_bind() if hasattr(session, "get_bind") else None
        token = getattr(bind, "_cache_token", None)
        cache_key: tuple[str, Any, str] | None = None
        if token is not None:
            cache_key = (
                str(token),
                repository.reference_generation(session),
                str(data_dir),
            )
            cached = _DB_CACHE.get(cache_key)
            if cached is not None and time.monotonic() - cached[0] < _DB_CACHE_TTL_SECONDS:
                return cached[1]

        aois = repository.load_aois(session=session)
        baseline_rows = repository.load_baseline(session=session)
        parameter_values = repository.load_parameters(session=session)
        catalog = repository.load_catalog_records(session=session)

        geometries: dict[str, BaseGeometry] = {}
        for item in aois:
            aoi_id = str(item.get("aoi_id") or "").strip()
            if not aoi_id:
                continue
            raw = item.get("geometry")
            if raw is None:
                raw = item.get("geometry_geojson")
            if raw is None:
                continue
            # В БД геометрия — GeoJSON-словарь; строка-путь сюда попадать не
            # должна (это признак битой записи), иначе load_polygon начнёт
            # читать файл с диска.
            if not isinstance(raw, dict):
                logger.warning(
                    "геометрия AOI %s в БД не является GeoJSON-объектом (%s), "
                    "участок пропущен",
                    aoi_id,
                    type(raw).__name__,
                )
                continue
            try:
                geometries[aoi_id] = load_polygon(raw)
            except (
                AttributeError,
                OSError,
                TypeError,
                ValueError,
                KeyError,
                GEOSException,
            ) as exc:
                logger.warning("геометрия AOI %s в БД некорректна: %s", aoi_id, exc)
        if not geometries:
            raise ReferenceDataUnavailable(
                "в БД нет участков AOI с корректной геометрией; "
                "выполните импорт справочников"
            )

        if not baseline_rows:
            raise ReferenceDataUnavailable(
                "в БД нет таблицы базовой линии; выполните импорт справочников"
            )
        try:
            table = baseline_table_from_rows(baseline_rows)
        except (BaselineError, KeyError, TypeError, ValueError) as exc:
            raise ReferenceDataUnavailable(
                f"таблица базовой линии в БД некорректна: {exc}"
            ) from exc

        if not parameter_values:
            raise ReferenceDataUnavailable(
                "в БД нет параметров методики; выполните импорт справочников"
            )
        try:
            params = params_from_values(parameter_values)
        except (KeyError, TypeError, ValueError) as exc:
            raise ReferenceDataUnavailable(
                f"параметры методики в БД неполны или некорректны: {exc}"
            ) from exc

        result = cls(
            baseline_table=table,
            params=params,
            aoi_geometries=geometries,
            catalog=catalog,
            mode=MODE_DB,
            areas_error=None,
            baseline_error=None,
            params_error=None,
            data_dir=Path(data_dir) if data_dir is not None else None,
        )
        if cache_key is not None:
            with _DB_CACHE_LOCK:
                if len(_DB_CACHE) >= _DB_CACHE_LIMIT:
                    _DB_CACHE.pop(next(iter(_DB_CACHE)))
                _DB_CACHE[cache_key] = (time.monotonic(), result)
        return result

    # ------------------------------------------------------------ отпечаток

    def fingerprint(self) -> str:
        """Стабильный SHA-256 справочников (baseline + params + геометрия AOI).

        В отпечаток входят только содержательные значения: служебные метки
        времени (``imported_at``/``created_at``) не участвуют. Геометрии
        канонизируются shapely (``normalize``) — порядок вершин и обхода
        колец не влияет на результат.
        """
        if self._fingerprint_cache is not None:
            return self._fingerprint_cache
        payload = {
            "baseline": self._baseline_payload(),
            "params": self._params_payload(),
            "aoi": {
                aoi_id: geometry.normalize().wkb_hex
                for aoi_id, geometry in sorted(self.aoi_geometries.items())
            },
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        self._fingerprint_cache = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        return self._fingerprint_cache

    def _baseline_payload(self) -> dict[str, Any] | None:
        """Содержимое таблицы базовой линии в каноническом виде."""
        table = self.baseline_table
        if table is None:
            return None
        rows = [
            {
                "aoi_id": aoi_id,
                "pool": pool,
                "year_start": row.year_start,
                "year_end": row.year_end,
                "stock_start": row.stock_start,
                "stock_end": row.stock_end,
                "rate": row.rate,
                "hist_start_mean": row.hist_start_mean,
                "hist_end_mean": row.hist_end_mean,
            }
            for aoi_id, pool in table.keys()
            for row in table.rows(aoi_id, pool)
        ]
        return {
            "hist_start": table.hist_start,
            "hist_end": table.hist_end,
            "rows": rows,
        }

    def _params_payload(self) -> dict[str, Any] | None:
        """Параметры методики значениями (а не исходными строками таблицы)."""
        params = self.params
        if params is None:
            return None
        # ``NaN`` (незаданная цена) сериализуется в стабильное "NaN".
        return {
            key: getattr(params, key)
            for key in (
                "cf_agb",
                "c_to_co2",
                "unc_threshold",
                "unc_stop_ratio",
                "buffer_share",
                "lk",
                "price_low",
                "price_base",
                "price_high",
                "history_start_year",
                "history_end_year",
                "scenario_end_year",
            )
        }


def _load_areas_geojson(
    data_dir: Path, areas_path: str | Path | None
) -> dict[str, BaseGeometry]:
    """Полигоны AOI из ``areas.geojson``: ``{aoi_id: geometry}``.

    Копия загрузчика сервиса (``app.service.calc_service``) вынесена сюда,
    чтобы CSV-режим не зависел от сервисного слоя; сервис передаёт свою
    реализацию явно и сохраняет прежние сообщения об ошибках.
    """
    path = _resolve_path(areas_path, data_dir, AREAS_FILENAME)
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(
            f"{path}: ожидается GeoJSON-объект (FeatureCollection/Feature), "
            f"получено {type(payload).__name__}"
        )
    if payload.get("type") == "FeatureCollection":
        features = list(payload.get("features") or [])
    elif payload.get("type") == "Feature":
        features = [payload]
    else:
        raise ValueError(
            f"{path}: ожидается FeatureCollection или Feature с aoi_id, "
            f"получено {payload.get('type')!r}"
        )

    result: dict[str, BaseGeometry] = {}
    for feature in features:
        if not isinstance(feature, dict):
            logger.warning(
                "%s: фича AOI пропущена — ожидался объект, получено %s",
                path,
                type(feature).__name__,
            )
            continue
        properties = feature.get("properties") or {}
        aoi_id = properties.get("aoi_id") or feature.get("id")
        if not aoi_id:
            continue
        result[str(aoi_id)] = load_polygon(feature)
    if not result:
        raise ValueError(f"в {path} нет ни одного AOI с полигоном")
    return result


__all__ = [
    "AREAS_FILENAME",
    "BASELINE_RELPATH",
    "CATALOG_FILENAME",
    "DB_SOURCE_NAME",
    "MODE_CSV",
    "MODE_DB",
    "PARAMS_RELPATH",
    "ReferenceData",
    "ReferenceDataUnavailable",
]
