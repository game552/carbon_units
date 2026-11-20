"""Справочник участков AOI для фронтенда (E4: источник — БД).

Основной путь — БД: ``repository.load_aois`` возвращает участки вместе с
геометрией из ``aoi.geometry_geojson``. Пустая БД даёт пустой список, а не
исключение. Чтение из ``areas.geojson`` сохранено как резервный путь для
прямых вызовов без сессии (скрипты, старые тесты). API на доверенном
контуре, путь к данным наружу не выставляется.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from shapely.errors import GEOSException

from app.core.geometry import load_polygon, polygon_area_ha

# Каталог данных по умолчанию: app/service -> app/data.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"
AREAS_FILENAME = "areas.geojson"

logger = logging.getLogger(__name__)


def _valid_geometry(geometry: Any) -> dict[str, Any] | None:
    """GeoJSON-геометрия полигона ``{type, coordinates}`` или ``None``.

    Лишние ключи (bbox, служебные поля) отбрасываются: ``AoiInfo`` принимает
    только ``type``/``coordinates``, а исходный dict может прийти из БД с
    произвольным набором полей.
    """
    if not isinstance(geometry, dict):
        return None
    geometry_type = geometry.get("type")
    if geometry_type not in ("Polygon", "MultiPolygon"):
        return None
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, (list, tuple)) or not coordinates:
        return None
    return {"type": geometry_type, "coordinates": coordinates}


def _aoi_item(aoi_id: str, geometry: Any, fallback_area: Any) -> dict[str, Any] | None:
    """Запись справочника ``{aoi_id, area_ha, geometry}`` (или ``None``)."""
    geometry = _valid_geometry(geometry)
    area_ha = None
    if geometry is not None:
        try:
            area_ha = polygon_area_ha(load_polygon(geometry))
        except (ValueError, TypeError, KeyError, AttributeError, OSError, GEOSException):
            # Битый полигон не должен ломать справочник: берём площадь из БД.
            logger.warning("геометрия AOI %s некорректна, площадь — из БД", aoi_id)
            area_ha = None
    if area_ha is None:
        try:
            area_ha = float(fallback_area)
        except (TypeError, ValueError):
            area_ha = 0.0
    return {
        "aoi_id": str(aoi_id),
        "area_ha": round(float(area_ha), 4),
        "geometry": geometry,
    }


def _list_aois_from_db(session: Session) -> list[dict[str, Any]]:
    """Справочник AOI из БД (пустая или битая БД — пустой список)."""
    from app.db import repository

    try:
        rows = repository.load_aois(session=session)
    except (SQLAlchemyError, OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("справочник AOI в БД недоступен: %s", exc)
        return []

    result: list[dict[str, Any]] = []
    for row in rows:
        aoi_id = row.get("aoi_id")
        if not aoi_id:
            continue
        item = _aoi_item(str(aoi_id), row.get("geometry"), row.get("area_ha"))
        if item is not None:
            result.append(item)
    return sorted(result, key=lambda item: item["aoi_id"])


def _list_aois_from_geojson(
    data_dir: str | Path | None = None,
    areas_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Справочник AOI из ``areas.geojson`` (прежнее поведение)."""
    path = (
        Path(areas_path)
        if areas_path is not None
        else Path(data_dir if data_dir is not None else DEFAULT_DATA_DIR) / AREAS_FILENAME
    )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, AttributeError):
        return []
    if not isinstance(payload, dict):
        return []

    if payload.get("type") == "FeatureCollection":
        features = list(payload.get("features") or [])
    elif payload.get("type") == "Feature":
        features = [payload]
    else:
        return []

    result: list[dict[str, Any]] = []
    for feature in features:
        if not isinstance(feature, dict):
            continue
        properties = feature.get("properties") or {}
        aoi_id = properties.get("aoi_id") or feature.get("id")
        if not aoi_id:
            continue
        item = _aoi_item(str(aoi_id), feature.get("geometry"), None)
        if item is not None:
            result.append(item)
    return sorted(result, key=lambda item: item["aoi_id"])


def list_aois(
    session: Session | None = None,
    data_dir: str | Path | None = None,
    areas_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Список ``{aoi_id, area_ha, geometry}`` из БД (или ``areas.geojson``).

    Если передана сессия — читается БД; без сессии используется GeoJSON.
    Отсутствие данных в любом режиме даёт пустой список без исключений.
    """
    if session is not None:
        return _list_aois_from_db(session)
    return _list_aois_from_geojson(data_dir=data_dir, areas_path=areas_path)


__all__ = ["DEFAULT_DATA_DIR", "list_aois"]
