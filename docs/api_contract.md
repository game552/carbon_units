# JSON-контракт отчёта (срез S1)

Контракт описывает ответ API с результатом расчёта потенциальных углеродных
единиц. Источник истины — Pydantic-модели в `app/api/schemas/report.py`;
`app/api/schemas/report.schema.json` — сгенерированная из них JSON Schema
(draft 2020-12). Образец — `tests/fixtures/sample_report.json`.

## Корневой объект `Report`

| Поле | Тип | Назначение |
| --- | --- | --- |
| `calc_id` | UUID | Идентификатор расчёта |
| `status` | `ok` \| `partial` \| `failed` | Итоговый статус |
| `status_reason` | string \| null | Причина статуса; `null`/отсутствие допустимо только при `status="ok"` |
| `input` | `InputInfo` | Участки, площадь, годы, полигон |
| `stock` | `StockInfo` | Текущая масса на 2024, т C/га, и разбивка по AOI |
| `uncertainty` | `UncertaintyInfo` | Диапазон `[lower, upper]` для E и признак сценарности |
| `units` | `UnitsInfo` | Единицы измерения и результат в потенциальных единицах |
| `yearly` | `YearlySeries` | Годовой ряд и отдельно накопленное изменение |
| `changes_geojson` | `ChangesFeatureCollection` | GeoJSON FeatureCollection изменений |
| `sources` | `SourceInfo[]` | Источники: имя, версия, sha256, дата |
| `dates` | `DatesInfo` | Дата расчёта и ключевые годы |
| `params` | `ParamsInfo` | Параметры расчёта (синхронны с `parameters.csv`) |
| `schema_version` | string `major.minor` | Версия контракта |

## Вложенные структуры

- **`InputInfo`**: `aoi_ids[]`, `area_ha`, `year_start`, `year_end`,
  необязательная `geometry` (GeoJSON `Polygon`/`MultiPolygon`).
- **`StockInfo`**: `current_tc_ha` (т C/га), `year` (по умолчанию 2024),
  `pool` (по умолчанию `AGB`), необязательный агрегат `total_tc` (т C) и
  разбивка `by_aoi[]` (`aoi_id`, `current_tc_ha`, `area_ha`, `total_tc`).
- **`UncertaintyInfo`**: `lower`, `upper` (т CO2-экв.), `label`
  (по умолчанию `"сценарный"`), `is_scenario`, `unit`.
- **`UnitsInfo`**: подписи единиц (`agb`, `stock`, `emissions`, `area`,
  `unit`) и результат (`potential_units`, `buffer_t_co2e`, `r_adj_t_co2e`).
- **`YearlySeries`**: `points[]` (`year`, `stock_tc_ha`, `delta_tc_ha`,
  `emissions_t_co2e`), а также отдельные `cumulative_delta_tc_ha` и
  `cumulative_emissions_t_co2e`. Годовые и накопленные величины не смешиваются.
- **`ChangesFeatureCollection`**: `type="FeatureCollection"`, `features[]`.
  Каждый `Feature` содержит `geometry` и `properties` с полями `area_ha`,
  `date_min`, `date_max`, `delta_c_tc`, `share_of_total` (0…1),
  `cause_status` (`confirmed` \| `not_established`), `evidence[]`.
- **`SourceInfo`**: `name`, `version`, `sha256` (64 hex), `date`,
  необязательный `uri`.
- **`DatesInfo`**: `computed_at`, `history_start_year`, `history_end_year`,
  `scenario_end_year`.
- **`ParamsInfo`**: `c_to_co2`, `unc_threshold`, `buffer_share`,
  `issue_share`, `price_low`, `price_base`, `price_high`.

## Строгость

- `extra="forbid"`: неизвестные поля отвергаются на любом уровне.
- Обязательные поля перечислены в `required` JSON Schema.
- Enum'ы `status` и `cause_status` фиксированы.
- `status_reason`: `null` или отсутствие поля допустимо только при
  `status="ok"`; при `status="partial"` или `status="failed"` причина
  обязательна по смыслу (непустая строка).
- Кросс-полевые правила (например, `lower <= upper`, возрастание годов)
  проверяются моделью; в JSON Schema они не выражаются и должны дублироваться
  на стороне сервиса.

## Версионирование

- `schema_version` имеет вид `major.minor` и хранится в `SCHEMA_VERSION`
  (`app/api/schemas/report.py`).
- **Любое изменение контракта — только по согласованию с Андреем.**
- Обратно совместимые добавления необязательных полей — повышение `minor`.
- Удаление/переименование полей, смена типов или enum'ов — повышение `major`.
- При изменении моделей обязательно перегенерировать
  `app/api/schemas/report.schema.json` и обновить
  `tests/fixtures/sample_report.json`; тест `test_committed_schema_matches_model`
  ловит расхождение.
