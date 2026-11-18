"""Справочник участков AOI для фронтенда.

Читает ``areas.geojson`` тем же способом, что и расчётное ядро, но не
поднимает исключений: отсутствие данных означает пустой список. API на
доверенном контуре, путь к данным наружу не выставляется.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.core.geometry import load_polygon, polygon_area_ha

# Каталог данных по умолчанию: app/service -> app/data.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"
AREAS_FILENAME = "areas.geojson"


def list_aois(
    data_dir: str | Path | None = None,
    areas_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Список ``{aoi_id, area_ha}`` из ``areas.geojson`` (или пустой список)."""
    path = (
        Path(areas_path)
        if areas_path is not None
        else Path(data_dir if data_dir is not None else DEFAULT_DATA_DIR) / AREAS_FILENAME
    )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    if payload.get("type") == "FeatureCollection":
        features = list(payload.get("features") or [])
    elif payload.get("type") == "Feature":
        features = [payload]
    else:
        return []

    result: list[dict[str, Any]] = []
    for feature in features:
        properties = feature.get("properties") or {}
        aoi_id = properties.get("aoi_id") or feature.get("id")
        if not aoi_id:
            continue
        try:
            area_ha = polygon_area_ha(load_polygon(feature))
        except (ValueError, TypeError, KeyError):
            # Битый полигон не должен ломать справочник: пропускаем запись.
            continue
        geometry = feature.get("geometry")
        if not isinstance(geometry, dict) or geometry.get("type") not in (
            "Polygon",
            "MultiPolygon",
        ):
            geometry = None
        result.append(
            {"aoi_id": str(aoi_id), "area_ha": round(area_ha, 4), "geometry": geometry}
        )

    return sorted(result, key=lambda item: item["aoi_id"])


__all__ = ["DEFAULT_DATA_DIR", "list_aois"]
