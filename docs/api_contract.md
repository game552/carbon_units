# JSON-контракт отчёта и списков (версия 1.2)

Контракт описывает ответ API с результатом расчёта потенциальных углеродных
единиц. Источник истины — Pydantic-модели в `app/api/schemas/report.py`;
`app/api/schemas/report.schema.json` — сгенерированная из них JSON Schema
(draft 2020-12). Образец — `tests/fixtures/sample_report.json`.

Текущая версия контракта — **1.2** (`SCHEMA_VERSION`).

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
| `warnings` | string[] | Предупреждения расчёта (по умолчанию `[]`) |
| `methodology` | `MethodologyInfo` \| null | Допущения, ограничения и дисклеймер методики |
| `schema_version` | string `major.minor` | Версия контракта |

## Вложенные структуры

- **`InputInfo`**: `aoi_ids[]`, `area_ha`, `year_start`, `year_end`,
  необязательная `geometry` (GeoJSON `Polygon`/`MultiPolygon`).
  `area_ha` — сумма площадей **посчитанных** частей (пересечений с AOI и
  синтетических частей вне AOI), а не площадь `geometry`. При обрезке по
  покрытию источников или при нерассчитанном остатке она может быть меньше
  площади запрошенной геометрии; разница видна в `warnings` (запрошено /
  использовано). Если `aoi_ids` не задан, синтетические части вне AOI
  попадают в `aoi_ids[]` как `RECT_<hash>` — маркер «вне AOI».
  Точная семантика маркера согласуется отдельно (TODO: вопрос к Андрею);
  до согласования значение синтетического ключа внешним клиентам не гарантировано.
- **`StockInfo`**: `current_tc_ha` (т C/га) или `null`, если наблюдаемых
  данных нет (ноль — не измерение), `year` (по умолчанию 2024),
  `pool` (по умолчанию `AGB`), необязательный агрегат `total_tc` (т C) и
  разбивка `by_aoi[]` (`aoi_id`, `current_tc_ha`, `area_ha`, `total_tc`).
  Необязательные `suitable_area_ha` (га, ≥ 0) и `suitable_data_share`
  (доля пригодных данных, 0…1) описывают покрытие данными.
- **`UncertaintyInfo`**: `lower`, `upper` (т CO2-экв.), `label`
  (по умолчанию `"сценарный"`), `is_scenario`, `unit`.
- **`UnitsInfo`**: подписи единиц (`agb`, `stock`, `emissions`, `area`,
  `unit`) и результат (`potential_units`, `buffer_t_co2e`, `r_adj_t_co2e`).
  Необязательные технические величины: `e_t_co2e_ha_yr` (т CO2-экв./га·год),
  `delta_c_tc_total` (т C), `delta_c_tc_ha` (т C/га), `r_t_co2e` и `h_t_co2e`
  (т CO2-экв.), `h_over_r`, `unc_share`, а также стоимости `v_low_rub`,
  `v_base_rub`, `v_high_rub` (₽). Отсутствие значения — `null`.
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
  необязательный `uri`. В режиме БД (справочники читаются из БД) в списке
  появляется запись «Справочники БД»: `version = "db"`, `sha256` — отпечаток
  справочников (`ReferenceData.fingerprint()`), `uri = "db:reference"`.
  Правка справочников в БД меняет отпечаток, провенанс и `input_hash`;
  повторный импорт тех же CSV — нет.
- **`DatesInfo`**: `computed_at`, `history_start_year`, `history_end_year`,
  `scenario_end_year`.
- **`ParamsInfo`**: `c_to_co2`, `unc_threshold`, `buffer_share`,
  `issue_share`, `cf_agb`, `unc_stop_ratio`, `lk`, `price_low`, `price_base`,
  `price_high` (провенанс параметров методики виден в отчёте).
- **`MethodologyInfo`**: `assumptions[]`, `limitations[]`, `disclaimer`
  (обязательны; списки могут быть пустыми) и необязательный `method`.
  Отсутствие `methodology` в отчёте допустимо.

## Период расчёта

`POST /calculate` принимает `year_start` и `year_end` в диапазоне 1900…2100.
Период **строгий**: `year_end > year_start`. Нарушение (в том числе
`year_end == year_start`) отклоняется валидацией запроса с HTTP `422`,
partial-отчёт не создаётся — расчёт с `dt = 0` не имеет смысла.

## Ошибки, лимиты и доступ

- **Аутентификация**: если заданы `API_AUTH_USER` и `API_AUTH_PASSWORD`, все
  маршруты кроме `GET /health` требуют HTTP Basic. Без заголовка или с
  неверными данными — `401` и `WWW-Authenticate: Basic realm="carbon-units"`.
  Без этих переменных аутентификация выключена (доверенный контур).
- **`POST /calculate` (синхронный)**:
  - если `aoi_ids` не задан, включён `DOWNLOAD_ENABLED=1` и после вычитания
    локальных AOI остаётся удалённый остаток — `422` с требованием
    `POST /calculate/async`; расчёт только по локальным AOI синхронно
    разрешён;
  - при исчерпании `MAX_CONCURRENT_SYNC_CALCULATIONS` (по умолчанию `2`) —
    `429` с заголовком `Retry-After`;
  - конфликт `calc_id`/`input_hash` — `409`; ошибки валидации — `422`;
    неожиданный сбой — `500` без трейсбека.
- **Анонимная сессия**: cookie `bu_session` (`HttpOnly`, `SameSite=Lax`,
  `Secure` при `SESSION_COOKIE_SECURE=1`) продлевается при каждом запросе;
  `/calcs`, `/calc/{id}`, `/jobs`, `/analytics/*` фильтруются по её хэшу.
- `POST /calculate/async` дополнительно возвращает `429`, если превышены
  `MAX_QUEUED_JOBS`/`MAX_QUEUED_JOBS_PER_SESSION`, и `503`, если воркер
  выключен.

## Асинхронный расчёт (E4)

Для больших полигонов расчёт можно запустить в фоне. Контракт `Report` 1.2
при этом не меняется: асинхронные ручки отдают только метаданные задания.

- `POST /calculate/async` — тело то же, что у `POST /calculate`
  (`CalculateRequest`), валидация та же (`422` при ошибке). Создаёт задание
  `queued` и возвращает `202`; если воркер выключен — `503`:
  ```json
  {"job_id": "...", "status": "queued"}
  ```
- `GET /jobs/{job_id}` — состояние задания:
  ```json
  {
    "job_id": "...",
    "status": "queued|running|ok|failed",
    "calc_id": null,
    "error": null,
    "created_at": "...",
    "started_at": null,
    "finished_at": null
  }
  ```
  Неизвестный `job_id` → `404`. При `status = "ok"` в `calc_id` лежит
  идентификатор сохранённого отчёта (`GET /calc/{calc_id}`), при
  `status = "failed"` причина — в `error`. Отчёт со статусом `failed`
  (например, вне покрытия) переводит задание в `failed`, но `calc_id`
  сохраняется — сам отчёт можно открыть.
- `GET /jobs?limit=&offset=` — список заданий, новые сверху плюс `total`
  (`limit` по умолчанию `50`, `1…200`; `offset ≥ 0`).

Исполнение — один daemon-поток в процессе API (SQLite, одно задание за раз,
интервал опроса `JOB_POLL_SECONDS` по умолчанию `5` c). Воркер отключается
`JOB_WORKER_ENABLED=0`; при старте зависшие `running` возвращаются в
`queued`. Внешних очередей/Redis нет.

## Эндпоинты-списки

Это не часть `Report`, а вспомогательные ответы для фронтенда. Обе схемы
(`app/api/schemas/lists.py`) используют `extra="forbid"`.

### `GET /calcs` — история расчётов

Параметры запроса:

| Параметр | Тип | По умолчанию | Ограничения |
| --- | --- | --- | --- |
| `limit` | int | `50` | `1…200` (размер страницы) |
| `offset` | int | `0` | `≥ 0` |
| `status` | string \| null | `null` | `ok` \| `partial` \| `failed` |

Ответ `CalcList`: `items[]` (новые сверху), `total` (всего записей с учётом
фильтра), `limit`, `offset`. Элемент `CalcSummary`:

| Поле | Тип | Назначение |
| --- | --- | --- |
| `calc_id` | UUID | Идентификатор расчёта |
| `status` | `ok` \| `partial` \| `failed` | Статус |
| `status_reason` | string \| null | Причина статуса |
| `created_at` | datetime \| null | Время сохранения (UTC) |
| `area_ha` | float \| null | Площадь входа |
| `aoi_ids` | string[] | Участки |
| `year_start`, `year_end` | int \| null | Период |
| `potential_units` | int | Потенциальные единицы |

### `GET /aoi` — доступные участки

Параметров нет. Ответ `AoiList`: `items[]`, где `AoiInfo` содержит
`aoi_id` (string), `area_ha` (float, га) и необязательную `geometry`
(GeoJSON `Polygon`/`MultiPolygon` или `null`) для карты. Данные берутся из
таблицы `aoi` (справочник в БД, поле `geometry_geojson`); на пустой БД
список пуст (`items: []`), ошибки нет. Прежний путь чтения `areas.geojson`
остаётся резервным для вызовов без сессии (скрипты).

### `GET /coverage` — покрытие источников по bbox

Параметры запроса (EPSG:4326): `west`, `south`, `east`, `north` (float,
обязательные, конечные числа). Должно выполняться
`-180 <= west < east <= 180` и `-90 <= south < north <= 90`, а также
минимальный пролёт (`east - west` и `north - south` больше `1e-9`), иначе
`422` с понятным `detail`. Работает офлайн по реестру
`app/core/coverage.py` (без сети и без `app/data`).

### `POST /coverage` — покрытие источников по реальной геометрии

Тело запроса `CoverageRequest`:

```json
{"geometry": {"type": "Polygon|MultiPolygon", "coordinates": [...]}}
```

`geometry` — GeoJSON-геометрия в EPSG:4326 (`Polygon` или `MultiPolygon`).
Ответ — тот же `CoverageResponse`, что и у `GET`. Выбор тайлов идёт по
каждой части отдельно: для `MultiPolygon` каждая часть обрабатывается
независимо, поэтому мультиполигон на стыке тайлов (например, Тверь в
`N60E030`, Вологда в `N60E040`) не теряет дальнюю часть. Некорректная
геометрия, пустая или нулевая площадь — `422`, а не `500`.

### Ответ `CoverageResponse`

Ответ одинаков для `GET /coverage` и `POST /coverage`:

| Поле | Тип | Назначение |
| --- | --- | --- |
| `requested_bbox` | float[4] | Запрошенный bbox `[west, south, east, north]` |
| `effective_bbox` | float[4] | Объединение эффективных частей по всем продуктам |
| `clipped` | bool | Запрошенная территория выходит за используемое покрытие |
| `products` | object[] | `{source_id, available, bbox}` в порядке CCI → GFC → MODIS |
| `warnings` | string[] | Предупреждения по-русски |

Границы покрытия заданы bbox тайлов продуктов; для наклонных тайлов
MODIS bbox — приближение (синусоидальная сетка), поэтому `available` и
`products[].bbox` по bbox могут слегка отличаться от реального контура.
`products[].bbox` — покрытие продукта (`[west, south, east, north]`);
`available=true`, только если для **каждой** части запроса у продукта есть
покрывающий тайл.

Реестр тайлов генерируется офлайн (`app/core/tiles.py`): CCI и GFC —
сетка 10°×10°, MODIS — синусоидальная h/v. Для каждой части запроса
берутся **все** пересекающиеся тайлы продукта, а не один MVP-тайл.
`effective_geometry` — это `часть ∩ покрытие CCI` (CCI обязателен);
GFC/MODIS вспомогательные, их пробелы не обрезают результат, а только
влияют на `products[].available` и `warnings`. Полигон через антимеридиан
режется на части, площади и `requested_bbox` считаются по объединению
частей. Если запрос вне покрытия CCI, `effective_bbox = [0, 0, 0, 0]`,
`clipped=true`.

### Связь `/coverage` с `report.warnings`

`report.warnings` (корень отчёта) использует те же формулировки об обрезке:
«территория обрезана до покрытия источников: запрошено X га, использовано
Y га». Если синтетический остаток запроса вне AOI целиком (или почти целиком)
не покрыт источниками, в `report.warnings` и `status_reason` добавляется
стабильная строка «часть запроса вне покрытия источников не рассчитана: X га»,
а `input.area_ha` содержит только посчитанные части. При наличии локальных
AOI-частей статус отчёта — `partial`, без них — `failed`; тихого `ok` с
потерянной территорией не бывает. Предупреждения не содержат абсолютных
путей и подписанных query у URL (маскируются как `?…`).

Семантика `warnings` (порядок детерминирован):

1. при `clipped=true` — одна строка об обрезке вида «территория обрезана
   до покрытия источников: запрошено X га, использовано Y га» (площади —
   по `app/core/geometry.py`);
2. для каждого недоступного продукта — «источник `<source_id>` недоступен
   для запрошенной территории». Стыковые предупреждения старого MVP больше
   не формируются: все пересекающиеся тайлы обрабатываются, а не один.

Пример:

```json
{
  "requested_bbox": [32.9, 56.59, 32.98, 56.63],
  "effective_bbox": [32.9, 56.59, 32.98, 56.63],
  "clipped": false,
  "products": [
    {"source_id": "CCI_V7", "available": true, "bbox": [30.0, 50.0, 50.0, 60.0]},
    {"source_id": "GFC_2025_V113", "available": true, "bbox": [30.0, 50.0, 50.0, 60.0]},
    {"source_id": "MODIS_MCD64A1_061", "available": true, "bbox": [15.557238, 50.0, 80.0, 60.0]}
  ],
  "warnings": []
}
```

### Аналитика по сохранённым расчётам

Это не часть `Report`, а SQL-агрегаты по нормализованным таблицам `calc` +
`calc_*` (`app/db/analytics.py`). Схемы — `app/api/schemas/analytics.py`,
`extra="forbid"`, неизвестные поля отвергаются. На пустой БД возвращаются
нули и пустые списки (без `404`).

#### `GET /analytics/summary` — сводка

Параметров нет. Ответ `SummaryResponse`:

| Поле | Тип | Назначение |
| --- | --- | --- |
| `calcs_total` | int | Всего сохранённых расчётов |
| `by_status` | object | `{ok, partial, failed}` — счётчики расчётов |
| `potential_units_total` | int | Сумма `potential_units` по всем расчётам |
| `potential_units_by_status` | object | `{ok, partial, failed}` — единицы по статусам |
| `area_ha_total` | float | Сумма площадей входов, га |
| `area_ha_avg` | float \| null | Средняя площадь входа, га (`null` без расчётов) |
| `aoi_count` | int | Число уникальных AOI в `calc_input_aoi` |
| `first_calc_at` | datetime \| null | Время первого расчёта (UTC) |
| `last_calc_at` | datetime \| null | Время последнего расчёта (UTC) |

#### `GET /analytics/aoi` — статистика по участкам

Параметры запроса:

| Параметр | Тип | По умолчанию | Ограничения |
| --- | --- | --- | --- |
| `limit` | int | `50` | `1…200` |
| `offset` | int | `0` | `≥ 0` |

Ответ `AoiStatsResponse`: `items[]`, `total`, `limit`, `offset`. Элемент
`AoiStat`:

| Поле | Тип | Назначение |
| --- | --- | --- |
| `aoi_id` | string | Идентификатор участка |
| `calcs` | int | Число расчётов с этим AOI |
| `ok_calcs` | int | Из них со статусом `ok` |
| `partial_calcs` | int | Из них со статусом `partial` |
| `failed_calcs` | int | Из них со статусом `failed` |
| `potential_units_sum` | int | Сумма Q расчётов участка (атрибуция) |
| `observed_calcs` | int | Расчёты с наблюдаемыми данными (`ok`) |
| `observed_area_ha` | float | Площадь `ok`-расчётов участка, га |
| `total_tc_sum` | float | Сумма запаса `total_tc`, т C |
| `current_tc_ha_weighted` | float \| null | Взвешенный по площади текущий запас, т C/га |

`potential_units_sum` — атрибуция: Q расчёта с несколькими AOI
учитывается в каждом из них, поэтому сумма по AOI может превышать
`summary.potential_units_total`.

#### `GET /analytics/yearly` — годовой ряд

Параметров нет. Ответ — массив `YearlyStat`, отсортированный по году:

| Поле | Тип | Назначение |
| --- | --- | --- |
| `year` | int | Год |
| `calcs` | int | Число расчётов с точкой этого года |
| `avg_stock_tc_ha` | float \| null | Средний запас, т C/га |
| `delta_tc_ha_sum` | float | Сумма изменений запаса, т C/га |
| `emissions_t_co2e_sum` | float | Сумма выбросов, т CO2-экв. |

#### `GET /analytics/changes` — статистика изменений

Параметров нет. Ответ `ChangesStatsResponse`: `items[]` (разбивка по
`cause_status`, сначала с большим числом событий) и `totals`. Элемент
`ChangesStat`:

| Поле | Тип | Назначение |
| --- | --- | --- |
| `cause_status` | string \| null | Причина изменения: значение из данных, обычно `confirmed` \| `not_established` |
| `events` | int | Число событий |
| `calcs` | int | Число уникальных расчётов с событиями |
| `area_ha_sum` | float | Суммарная площадь событий, га |
| `delta_c_tc_sum` | float | Суммарное изменение запаса, т C |
| `share_of_total_avg` | float \| null | Средняя доля события в изменении расчёта |

`ChangesTotals`: `events`, `calcs`, `area_ha_sum`, `delta_c_tc_sum` — итоги
по всем событиям независимо от причины.

## Строгость

- `extra="forbid"`: неизвестные поля отвергаются на любом уровне.
- Обязательные поля перечислены в `required` JSON Schema.
- Enum `status` фиксирован. `cause_status` в отчёте — enum
  `confirmed` \| `not_established`; в ответах `/analytics/changes` это
  свободная строка из данных (SQL группирует фактические значения, поэтому
  схема не ограничивает их списком).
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
- Перенос справочников в БД, нормализация отчёта в `calc_*` и ручки
  `/analytics/*` **не меняли** контракт `Report`: версия остаётся **1.2**,
  модели `app/api/schemas/report.py` и `report.schema.json` не менялись.
  Провенанс в режиме БД расширяется только значением в существующем поле
  `sources` («Справочники БД»), форма ответа та же.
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

- **1.2** — аддитивное расширение: в `UnitsInfo` добавлены необязательные
  `e_t_co2e_ha_yr`, `delta_c_tc_total`, `delta_c_tc_ha`, `r_t_co2e`,
  `h_t_co2e`, `h_over_r`, `unc_share`, `v_low_rub`, `v_base_rub`,
  `v_high_rub`; в `StockInfo` — `suitable_area_ha`, `suitable_data_share`;
  в корне — `warnings` (по умолчанию `[]`) и `methodology`
  (`MethodologyInfo` или `null`). Новых обязательных полей нет, поэтому
  payload'ы 1.1 остаются валидными. Это `minor`.
- **1.1** — `status_reason` разрешён при `status="ok"`; `ChangeFeature.geometry`
  стала необязательной (площадь события — в `properties`); `StockInfo.current_tc_ha`
  (тип `float | null`) может быть `null`; `YearlySeries.points` может быть
  пустым; в `ParamsInfo` добавлены `cf_agb`, `unc_stop_ratio`, `lk`.
  Это `minor`, а не `major`: обязательность ослаблена, поля не удалены и
  не переименованы.
