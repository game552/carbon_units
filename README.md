# Потенциальные углеродные единицы

Сервис расчёта базовой линии и потенциальных углеродных единиц по методике
проекта: ESA CCI Biomass и Sentinel-2, эталонные годы 2015/2019, горизонт
2019–2029. Расчёт оформлен как HTTP API и сохраняет отчёты в SQLite.

## Архитектура

- **`app/api`** — FastAPI-приложение: `GET /health`, `POST /calculate`,
  `POST /calculate/async`, `GET /jobs`, `GET /jobs/{job_id}`,
  `GET /calc/{calc_id}`, `GET /aoi`, `GET /calcs`, `GET /coverage`,
  `POST /coverage`, `GET /analytics/*`;
  Pydantic-модели отчёта, запроса, списков, заданий и аналитики.
- **`app/service/calc_service.py`** — оркестратор расчёта: чистая функция
  `calculate` и обёртка `calculate_and_save`, которая пишет отчёт в БД;
  справочники приходят объектом `ReferenceData` (`app/core/reference.py`) —
  из БД (`from_db`) или из CSV (`from_csv`).
- **`app/core`** — расчётные «кирпичи»: геометрия, запасы, базовая линия,
  изменения, неопределённость, каталог данных, параметры и отчёт; тексты
  методики, допущений и дисклеймера — `app/core/methodology.py`.
  Формулы методики — в `scripts/carbon_units.py`.
- **`app/db`** — SQLAlchemy-модели, репозиторий, нормализация отчёта и
  SQL-аналитика; миграции Alembic. URL БД берётся из `DATABASE_URL`, по
  умолчанию — `var/app.db`.
- **`web`** — SPA на React + TypeScript + Vite: история расчётов, форма нового
  расчёта и отчёт с картой изменений. В dev-режиме Vite проксирует `/api` на
  `127.0.0.1:8000`; в контейнере статику отдаёт nginx (см. `web/Dockerfile`).

## Локальный запуск

Нужен Python 3.14. В репозитории используется `.venv` (Windows):

```bash
.venv/Scripts/python.exe -m pip install -r requirements.txt
mkdir -p var
.venv/Scripts/python.exe -m alembic upgrade head
.venv/Scripts/python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8000
```

Схема БД создаётся миграцией в `var/app.db` (каталог `var` нужно создать
заранее — Alembic не делает этого сам). Документация API доступна на
`http://127.0.0.1:8000/docs`.

## Веб-интерфейс

```bash
cd web
npm install
npm run dev
```

Открыть `http://127.0.0.1:5173` — API должен быть запущен на `:8000`.
Без API интерфейс покажет демо-данные из `web/src/mocks`. Сборка: `npm run build`.

## Тесты

```bash
.venv/Scripts/python.exe -m pytest -q
```

Тесты с маркером `requires_data` пропускаются, если `app/data` отсутствует
(чистый клон без данных). CI запускает тот же набор на Python 3.14.

## Данные

Лицензии источников данных и сторонних библиотек, обязательные атрибуции и
ограничения: [`docs/licenses.md`](docs/licenses.md).

Данные лежат в `app/data`: `areas.csv`, `areas.geojson`, `sources.csv`,
`scenes.csv`, `events.csv`, `file_catalog.csv`, таблицы методики в
`methodology/` и растры по AOI. Для импорта справочников в БД нужны
`areas.csv`, `areas.geojson`, `sources.csv`, `file_catalog.csv` и
`methodology/{parameters,baseline}.csv` — без них импорт падает. Для
анализа изменений нужны `scenes.csv` и `events.csv`.

**В git данные не входят** (`*.csv`, `*.json`, `*.tif`, `*.geojson`
исключены). Перед запуском положите каталог данных на место.

Проверка доступности агрегаторов с целевого хоста (CEDA/GCS/PC/NASA):

```bash
.venv/Scripts/python.exe scripts/check_providers.py
```

Проверка наличия и провенанса (размер и SHA-256 по `file_catalog.csv`,
только чтение, без скачивания):

```bash
.venv/Scripts/python.exe scripts/provision_data.py
```

Демонстрация формул без API:

```bash
.venv/Scripts/python.exe main.py
```

Без `app/data` демо сообщает об отсутствии таблицы и не падает.

## Справочники в БД и аналитика

Справочники — источник истины в БД, файлы `app/data` — только импорт.

- `aoi`, `sources`, `parameters`, `baseline`, `catalog` — справочники; их
  содержимое читает расчёт (`ReferenceData.from_db`), а `GET /aoi` отдаёт
  участки из таблицы `aoi` вместе с геометрией.
- `reference_import` — журнал импорта (путь, вид, SHA-256, размер, число
  строк); повторный импорт тех же CSV идемпотентен.
- `calc` — шапка сохранённого расчёта (статус, вход, годы, накопленные
  величины, `report_json`-снапшот, `normalized_at`); дочерние таблицы
  `calc_stock`, `calc_stock_by_aoi`, `calc_yearly`, `calc_units`,
  `calc_uncertainty`, `calc_change`, `calc_source`, `calc_input_aoi`,
  `calc_warning` — нормализованные срезы отчёта (FK на `calc.calc_id`,
  `ON DELETE CASCADE`). `report_json` остаётся снапшотом и fallback для
  старых записей.

Импорт справочников вручную (идемпотентно; `--check` — только проверка):

```bash
.venv/Scripts/python.exe scripts/load_reference_data.py --data-dir app/data
.venv/Scripts/python.exe scripts/load_reference_data.py --check --data-dir app/data
```

При старте API справочники догружаются автоматически, если они неполны.
Авто-сидинг отключается переменной окружения `AUTO_SEED_REFERENCE=0`.

Схема `0002_calc_normalization` (переименование `calc_results` → `calc`,
нормализация отчётов, расширение справочников) применяется командой
`alembic upgrade head` — в Docker это происходит при старте контейнера.
На существующем каталоге `var` миграция переносит старые `report_json`
в дочерние таблицы; перед обновлением сделайте бэкап БД.

SQL-аналитика по сохранённым расчётам — `GET /analytics/summary`,
`/analytics/aoi`, `/analytics/yearly`, `/analytics/changes` (агрегаты
считаются в БД, описание полей — `docs/api_contract.md`).

История и задания чистятся по `HISTORY_RETENTION_DAYS` (по умолчанию `30`
дней; `0` — выключено). Ручной запуск:

```bash
# без --apply — только подсчёт, удаление не выполняется
.venv/Scripts/python.exe scripts/prune_history.py --days 90
.venv/Scripts/python.exe scripts/prune_history.py --days 90 --apply
```

## Docker

Образ API основан на `python:3.14-slim`: версия совпадает с проверенным
окружением, а `rasterio`/`pyproj`/`shapely` ставятся из wheel'ов, поэтому
системные пакеты не нужны (добавлены только `libgomp1` и `libexpat1`). Контейнер работает
от непривилегированного пользователя; миграции выполняются при старте.

`docker-compose.yml` поднимает три сервиса:

- `api` — FastAPI на `http://127.0.0.1:8000` (напрямую и для диагностики);
- `web` — nginx со собранным SPA на `http://127.0.0.1:8080`; запросы
  `/api/...` проксируются на `api:8000` (префикс `/api` срезается,
  поэтому `/api/health` → `GET /health`);
- `backup` — периодический бэкап `var/app.db` в `var/backups`
  (`BACKUP_INTERVAL_SECONDS`, `BACKUP_KEEP_DAYS`), скрипт `scripts/backup_db.py`
  поддерживает `--verify-backup PATH`.

Для прода можно включить HTTP Basic аутентификацию API переменными
`API_AUTH_USER`/`API_AUTH_PASSWORD` (маршрут `/health` остаётся открытым),
задать `SESSION_SECRET` и `SESSION_COOKIE_SECURE=1` за HTTPS. Синхронный
`/calculate` ограничен `MAX_CONCURRENT_SYNC_CALCULATIONS`, а сетевой расчёт
вне AOI при `DOWNLOAD_ENABLED=1` требует `/calculate/async`.

```bash
docker compose build
docker compose up -d
docker compose ps
curl http://127.0.0.1:8000/health        # {"status":"ok"}
curl http://127.0.0.1:8080/api/health    # то же через nginx-прокси
```

`app/data` монтируется в контейнер **только для чтения**
(`./app/data:/app/app/data:ro`), а БД и кэш пишутся в `./var` рядом с
`docker-compose.yml`.
Без `app/data` API поднимется, но расчёты вернут статус `failed`.

Подробности деплоя на VDS, переменные окружения, healthcheck и бэкап БД —
в `docs/deploy.md`.

## Эндпоинты

| Метод | Путь | Назначение |
| --- | --- | --- |
| `GET` | `/health` | Проверка живости: `{"status": "ok"}` |
| `POST` | `/calculate` | Синхронный расчёт отчёта и сохранение в БД |
| `POST` | `/calculate/async` | Поставить расчёт в очередь (202 + `job_id`) |
| `GET` | `/jobs/{job_id}` | Статус задания: `queued/running/ok/failed` |
| `GET` | `/jobs` | Список заданий (`limit`, `offset`) |
| `GET` | `/calc/{calc_id}` | Сохранённый отчёт по UUID |
| `GET` | `/calcs` | История расчётов: `limit`, `offset`, `status` |
| `GET` | `/aoi` | Доступные участки AOI и их площадь (из БД) |
| `GET` | `/coverage` | Покрытие источников для bbox (`west/south/east/north`) |
| `POST` | `/coverage` | Покрытие источников для GeoJSON-геометрии |
| `GET` | `/analytics/summary` | Сводка по сохранённым расчётам |
| `GET` | `/analytics/aoi` | Статистика по AOI (`limit`, `offset`) |
| `GET` | `/analytics/yearly` | Годовой ряд по всем расчётам |
| `GET` | `/analytics/changes` | Статистика изменений по причинам |

Формат запроса — `app/api/schemas/request.py`, ответа —
`app/api/schemas/report.py`; описание контракта — `docs/api_contract.md`.
Период строгий: `year_end > year_start`, иначе запрос отклоняется с `422`.

## Контракт отчёта 1.2

Версия — `SCHEMA_VERSION = "1.2"` (аддитивное расширение). Ключевые
дополнения:

- `units`: технические величины `e_t_co2e_ha_yr`, `delta_c_tc_total`,
  `delta_c_tc_ha`, `r_t_co2e`, `h_t_co2e`, `h_over_r`, `unc_share` и стоимости
  `v_low_rub` / `v_base_rub` / `v_high_rub`;
- `stock`: `suitable_area_ha` и `suitable_data_share` — покрытие пригодными
  данными;
- корень: `warnings[]` (например, площадь > 2000 га) и `methodology`
  (допущения, ограничения, дисклеймер).

Площадь больше 2000 га не блокирует расчёт — добавляется предупреждение.
Ошибки данных отражаются в `status_reason`, а не трейсбеком.

Асинхронный расчёт нужен для больших полигонов: `POST /calculate/async`
создаёт задание, а in-process воркер считает его в фоне. Лимиты async
задаются `REMOTE_MAX_AREA_HA_ASYNC`, `REMOTE_MAX_PARTS_ASYNC`,
`REMOTE_MAX_TILES_ASYNC`; воркер отключается `JOB_WORKER_ENABLED=0`.

## Ограничения

- Поддержаны 4 именованных AOI: `RU_TVER_01`, `RU_VOLOGDA_02`, `RU_MORDOVIA_03`,
  `RU_MORDOVIA_04`; произвольный полигон считается on-demand через
  multi-tile конвейер (в пределах footprint источников).
- Аутентификации по умолчанию нет — API рассчитан на доверенный контур;
  для прода включите опциональный HTTP Basic (`API_AUTH_USER`/`API_AUTH_PASSWORD`)
  и/или закройте прокси с TLS.
- Внешняя загрузка (STAC/GFC/CCI) используется только для «остатка»
  запроса вне AOI (когда `aoi_ids` не задан). По умолчанию она **выключена**
  (`DOWNLOAD_ENABLED=0`, `CCI_LICENSE_ACCEPTED=0`); включайте осознанно.
  Источники можно продублировать зеркалами через `CCI_URL_MIRRORS`,
  `GFC_URL_MIRRORS`, `MODIS_STAC_URLS`, `MODIS_SIGN_URLS` — при сбое
  основного сервис переключится на следующее. Локальные данные из
  `app/data` остаются основой расчёта, провенанс проверяет
  `scripts/provision_data.py`.
- При `R ≤ 0` расчёт даёт `Q = 0` (причина — в `status_reason`).
- SQLite и один экземпляр приложения; горизонтальное масштабирование и
  конкурентная запись в БД не предусмотрены.
