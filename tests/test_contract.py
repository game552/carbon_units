"""Тесты JSON-контракта отчёта (срез S1).

Проверяем, что образец отчёта валиден и моделью, и сгенерированной
JSON Schema, а также что контракт остаётся строгим: обязательные поля,
enum'ы и запрет неизвестных полей.

Пакет ``jsonschema`` в окружении не установлен, поэтому здесь используется
минимальный валидатор подмножества draft 2020-12, которого достаточно для
схемы этого модуля (``$ref``/``$defs``, ``type``, ``required``,
``properties``, ``additionalProperties``, ``enum``, ``const``, ``anyOf``,
``items`` и числовые/строковые ограничения).
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.api.schemas.report import Report, report_json_schema

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "app" / "api" / "schemas" / "report.schema.json"
SAMPLE_PATH = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"


# ----------------------- минимальный JSON Schema валидатор -----------------------

def _resolve(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    """Раскрывает локальные ``$ref`` вида ``#/$defs/Name``."""
    while "$ref" in schema:
        ref = schema["$ref"]
        assert ref.startswith("#/"), f"поддерживаются только локальные $ref: {ref}"
        node: Any = root
        for part in ref[2:].split("/"):
            node = node[part]
        schema = node
    return schema


def _check_number(value: Any, schema: dict[str, Any], path: str) -> None:
    if "minimum" in schema:
        assert value >= schema["minimum"], f"{path}: {value} < minimum {schema['minimum']}"
    if "maximum" in schema:
        assert value <= schema["maximum"], f"{path}: {value} > maximum {schema['maximum']}"
    if "exclusiveMinimum" in schema:
        assert value > schema["exclusiveMinimum"], f"{path}: {value} <= exclusiveMinimum"
    if "exclusiveMaximum" in schema:
        assert value < schema["exclusiveMaximum"], f"{path}: {value} >= exclusiveMaximum"


def validate_json(instance: Any, schema: dict[str, Any], root: dict[str, Any] | None = None,
                  path: str = "$") -> None:
    """Проверяет ``instance`` по подмножеству JSON Schema; бросает AssertionError."""
    root = root if root is not None else schema
    schema = _resolve(schema, root)

    if "anyOf" in schema:
        errors = []
        for sub in schema["anyOf"]:
            try:
                validate_json(instance, sub, root, path)
                return
            except AssertionError as exc:  # noqa: PERF203 — нужен перебор вариантов
                errors.append(str(exc))
        raise AssertionError(f"{path}: не подходит ни один вариант anyOf: {errors}")

    if "const" in schema:
        assert instance == schema["const"], f"{path}: ожидалось const {schema['const']!r}"
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} не входит в enum"

    expected = schema.get("type")
    if expected == "object":
        assert isinstance(instance, dict), f"{path}: ожидался object"
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            assert name in instance, f"{path}: отсутствует обязательное поле {name!r}"
        if schema.get("additionalProperties") is False:
            extra = set(instance) - set(props)
            assert not extra, f"{path}: неизвестные поля {sorted(extra)}"
        for name, value in instance.items():
            if name in props:
                validate_json(value, props[name], root, f"{path}.{name}")
    elif expected == "array":
        assert isinstance(instance, list), f"{path}: ожидался array"
        if "minItems" in schema:
            assert len(instance) >= schema["minItems"], f"{path}: меньше minItems"
        if "maxItems" in schema:
            assert len(instance) <= schema["maxItems"], f"{path}: больше maxItems"
        items = schema.get("items")
        if items:
            for index, value in enumerate(instance):
                validate_json(value, items, root, f"{path}[{index}]")
    elif expected == "string":
        assert isinstance(instance, str), f"{path}: ожидалась строка"
        if "minLength" in schema:
            assert len(instance) >= schema["minLength"], f"{path}: короче minLength"
        if "maxLength" in schema:
            assert len(instance) <= schema["maxLength"], f"{path}: длиннее maxLength"
        if "pattern" in schema:
            assert re.search(schema["pattern"], instance), f"{path}: не совпало с pattern"
    elif expected == "integer":
        assert isinstance(instance, int) and not isinstance(instance, bool), f"{path}: ожидался integer"
        _check_number(instance, schema, path)
    elif expected == "number":
        assert isinstance(instance, (int, float)) and not isinstance(instance, bool), f"{path}: ожидался number"
        _check_number(instance, schema, path)
    elif expected == "boolean":
        assert isinstance(instance, bool), f"{path}: ожидался boolean"
    elif expected == "null":
        assert instance is None, f"{path}: ожидался null"
    # type отсутствует — ограничений нет


# ----------------------- фикстуры -----------------------

@pytest.fixture(scope="module")
def sample() -> dict[str, Any]:
    """Образец отчёта из tests/fixtures/sample_report.json."""
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    """Сгенерированная JSON Schema из app/api/schemas/report.schema.json."""
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


# ----------------------- тесты -----------------------

def test_sample_validates_with_model(sample: dict[str, Any]) -> None:
    """Образец проходит валидацию корневой Pydantic-моделью."""
    report = Report.model_validate(sample)
    assert report.schema_version == "1.1"
    # Образец — сценарный прогноз до 2029: статус partial и причина прогноза.
    assert report.status.value == "partial"
    assert "CCI" in (report.status_reason or "")
    assert len(report.input.aoi_ids) == 4


def test_sample_validates_with_json_schema(sample: dict[str, Any], schema: dict[str, Any]) -> None:
    """Образец проходит валидацию по JSON Schema (draft 2020-12)."""
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    validate_json(sample, schema)


def test_committed_schema_matches_model(schema: dict[str, Any]) -> None:
    """Файл схемы не расходится с моделью (защита от дрейфа)."""
    assert schema == report_json_schema()


@pytest.mark.parametrize("field", Report.model_json_schema()["required"])
def test_required_fields(sample: dict[str, Any], field: str) -> None:
    """Каждое обязательное поле корня действительно обязательно."""
    broken = copy.deepcopy(sample)
    broken.pop(field)
    with pytest.raises(ValidationError):
        Report.model_validate(broken)


def test_status_enum(sample: dict[str, Any]) -> None:
    """Поле status принимает только ok|partial|failed."""
    for value in ("ok", "partial", "failed"):
        candidate = copy.deepcopy(sample)
        candidate["status"] = value
        if value != "ok":
            candidate["status_reason"] = "причина"
        assert Report.model_validate(candidate).status.value == value

    broken = copy.deepcopy(sample)
    broken["status"] = "unknown"
    with pytest.raises(ValidationError):
        Report.model_validate(broken)


def test_cause_status_enum(sample: dict[str, Any]) -> None:
    """cause_status принимает только confirmed|not_established."""
    for value in ("confirmed", "not_established"):
        candidate = copy.deepcopy(sample)
        candidate["changes_geojson"]["features"][0]["properties"]["cause_status"] = value
        assert Report.model_validate(candidate).changes_geojson.features[0].properties.cause_status.value == value

    broken = copy.deepcopy(sample)
    broken["changes_geojson"]["features"][0]["properties"]["cause_status"] = "unknown"
    with pytest.raises(ValidationError):
        Report.model_validate(broken)


def test_unknown_fields_rejected(sample: dict[str, Any], schema: dict[str, Any]) -> None:
    """Неизвестные поля отвергаются и моделью, и JSON Schema."""
    broken = copy.deepcopy(sample)
    broken["unexpected"] = 1
    with pytest.raises(ValidationError):
        Report.model_validate(broken)
    with pytest.raises(AssertionError):
        validate_json(broken, schema)

    nested = copy.deepcopy(sample)
    nested["stock"]["unexpected"] = 1
    with pytest.raises(ValidationError):
        Report.model_validate(nested)
    with pytest.raises(AssertionError):
        validate_json(nested, schema)


def test_status_reason_none_allowed_only_for_ok(sample: dict[str, Any]) -> None:
    """status_reason=None допустим при ok и недопустим при partial/failed."""
    ok = copy.deepcopy(sample)
    ok["status"] = "ok"
    ok["status_reason"] = None
    assert Report.model_validate(ok).status_reason is None

    for value in ("partial", "failed"):
        broken = copy.deepcopy(sample)
        broken["status"] = value
        broken["status_reason"] = None
        with pytest.raises(ValidationError):
            Report.model_validate(broken)

        fixed = copy.deepcopy(broken)
        fixed["status_reason"] = "нет данных по части участков"
        assert Report.model_validate(fixed).status_reason


def test_status_reason_allowed_for_ok(sample: dict[str, Any]) -> None:
    """При ok причина допустима: контракт объясняет, почему Q = 0."""
    candidate = copy.deepcopy(sample)
    candidate["status"] = "ok"
    candidate["status_reason"] = "R ≤ 0, H/R не вычисляется"
    report = Report.model_validate(candidate)
    assert report.status.value == "ok"
    assert "R ≤ 0" in report.status_reason


def test_change_feature_geometry_optional(sample: dict[str, Any]) -> None:
    """Геометрия изменения необязательна: площадь брать из properties."""
    report = Report.model_validate(sample)
    assert report.changes_geojson.features
    assert all(feature.geometry is None for feature in report.changes_geojson.features)

    # Пустой yearly.points допустим, когда наблюдений нет.
    empty = copy.deepcopy(sample)
    empty["yearly"]["points"] = []
    empty["yearly"]["cumulative_delta_tc_ha"] = 0.0
    empty["yearly"]["cumulative_emissions_t_co2e"] = 0.0
    assert Report.model_validate(empty).yearly.points == []


def test_uncertainty_range_order(sample: dict[str, Any]) -> None:
    """lower не может быть больше upper."""
    broken = copy.deepcopy(sample)
    broken["uncertainty"]["lower"] = 100.0
    broken["uncertainty"]["upper"] = -100.0
    with pytest.raises(ValidationError):
        Report.model_validate(broken)


def test_yearly_years_increasing(sample: dict[str, Any]) -> None:
    """Годы годового ряда уникальны и возрастают."""
    broken = copy.deepcopy(sample)
    broken["yearly"]["points"][1]["year"] = broken["yearly"]["points"][0]["year"]
    with pytest.raises(ValidationError):
        Report.model_validate(broken)


def test_schema_version_pattern(sample: dict[str, Any]) -> None:
    """schema_version имеет вид «major.minor»."""
    broken = copy.deepcopy(sample)
    broken["schema_version"] = "v1"
    with pytest.raises(ValidationError):
        Report.model_validate(broken)
