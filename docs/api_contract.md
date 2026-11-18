# JSON-контракт отчёта (срез S1)

Контракт описывает ответ API с результатом расчёта потенциальных углеродных
единиц. Источник истины — Pydantic-модели в `app/api/schemas/report.py`;
`app/api/schemas/report.schema.json` — сгенерированная из них JSON Schema
(draft 2020-12). Образец — `tests/fixtures/sample_report.json`.

Текущая версия контракта — **1.1** (`SCHEMA_VERSION`).

## Корневой объект `Report`

| Поле | Тип | Назначение |
| --- | --- | --- |
| `calc_id` | UUID | Идентификатор расчёта |
| `status` | `ok` \| `partial` \| `failed` | Итоговый статус |
| `status_reason` | string \| null | Причина статуса; обязательна при `partial`/`failed`. При `ok` может быть `null` или содержать причину нулевых единиц (`Q=0`) |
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
- **`StockInfo`**: `current_tc_ha` (т C/га) или `null`, если наблюдаемых
  данных нет (ноль — не измерение), `year` (по умолчанию 2024),
  `pool` (по умолчанию `AGB`), необязательный агрегат `total_tc` (т C) и
  разбивка `by_aoi[]` (`aoi_id`, `current_tc_ha`, `area_ha`, `total_tc`).
- **`UncertaintyInfo`**: `lower`, `upper` (т CO2-экв.), `label`
  (по умолчанию `"сценарный"`), `is_scenario`, `unit`.
- **`UnitsInfo`**: подписи единиц (`agb`, `stock`, `emissions`, `area`,
  `unit`) и результат (`potential_units`, `buffer_t_co2e`, `r_adj_t_co2e`).
- **`YearlySeries`**: `points[]` (`year`, `stock_tc_ha`, `delta_tc_ha`,
  `emissions_t_co2e`), а также отдельные `cumulative_delta_tc_ha` и
  `cumulative_emissions_t_co2e`. Годовые и накопленные величины не смешиваются.
  Без наблюдаемых данных `points` пуст — фиктивные годы не подставляются.
- **`ChangesFeatureCollection`**: `type="FeatureCollection"`, `features[]`.
  Каждый `Feature` содержит необязательную `geometry` (по умолчанию `null`,
  если реальной геометрии события нет) и `properties` с полями `area_ha`,
  `date_min`, `date_max`, `delta_c_tc`, `share_of_total` (0…1),
  `cause_status` (`confirmed` \| `not_established`), `evidence[]`.
  Площадь события читается из `properties.area_ha`, а не из геометрии.
- **`SourceInfo`**: `name`, `version`, `sha256` (64 hex), `date`,
  необязательный `uri`.
- **`DatesInfo`**: `computed_at`, `history_start_year`, `history_end_year`,
  `scenario_end_year`.
- **`ParamsInfo`**: `c_to_co2`, `unc_threshold`, `buffer_share`,
  `issue_share`, `cf_agb`, `unc_stop_ratio`, `lk`, `price_low`, `price_base`,
  `price_high` (провенанс параметров методики виден в отчёте).

## Строгость

- `extra="forbid"`: неизвестные поля отвергаются на любом уровне.
- Обязательные поля перечислены в `required` JSON Schema.
- Enum'ы `status` и `cause_status` фиксированы.
- `status_reason`: при `status="partial"` или `status="failed"` причина
  обязательна (непустая строка). При `status="ok"` поле может быть `null`,
  но также может содержать причину `Q=0` (`R ≤ 0`, `H/R ≥ 1`, `H < 0`).
- При `status="failed"` отчёт не подставляет фиктивные измерения: если
  наблюдений нет вовсе, то `stock.current_tc_ha = null`, `yearly.points = []`,
  `uncertainty.is_scenario = false`, `uncertainty.label = "нет данных"`.
  Если же наблюдения CCI есть, а недоступна только базовая линия (период вне
  покрытия `baseline.csv`) или единицы, `status="failed"` может содержать
  реальные `stock` и `yearly` (наблюдаемые годы) — они не фиктивны, причина
  отказа остаётся в `status_reason`. Площадь входа (`input.area_ha`) по
  контракту `> 0`, поэтому при неизвестной площади остаётся заглушка `1.0`.
- Кросс-полевые правила (например, `lower <= upper`, возрастание годов)
  проверяются моделью; в JSON Schema они не выражаются и должны дублироваться
  на стороне сервиса.

## Версионирование

- `schema_version` имеет вид `major.minor` и хранится в `SCHEMA_VERSION`
  (`app/api/schemas/report.py`).
- **Любое изменение контракта — только по согласованию с Андреем.**
- Обратно совместимые добавления необязательных полей — повышение `minor`.
  Ослабление обязательности (поле перестало быть обязательным) или допуск
  `null` у существующего поля — тоже `minor`: старые клиенты продолжают
  читать ответ, новые получают больше свободы.
- Удаление/переименование полей, смена типов или enum'ов — повышение `major`.
- При изменении моделей обязательно перегенерировать
  `app/api/schemas/report.schema.json` и обновить
  `tests/fixtures/sample_report.json`; тест `test_committed_schema_matches_model`
  ловит расхождение.

## История версий

- **1.1** — `status_reason` разрешён при `status="ok"`; `ChangeFeature.geometry`
  стала необязательной (площадь события — в `properties`); `StockInfo.current_tc_ha`
  (тип `float | null`) может быть `null`; `YearlySeries.points` может быть
  пустым; в `ParamsInfo` добавлены `cf_agb`, `unc_stop_ratio`, `lk`.
  Это `minor`, а не `major`: обязательность ослаблена, поля не удалены и
  не переименованы.
