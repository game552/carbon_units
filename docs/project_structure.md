# Структура проекта

Документ описывает устройство сервиса расчёта потенциальных углеродных единиц
и назначение его файлов. Схема сверена с текущим деревом проекта; Graphify
использовался как навигация по связям модулей, но его индекс может отставать
от незакоммиченных изменений. Источник истины по поведению — исходный код,
контракт API и тесты.

## 1. Назначение

Сервис рассчитывает базовую линию, наблюдаемые запасы углерода, изменения
покрова, прогнозные показатели, потенциальные единицы и диапазон
неопределённости для AOI (участков интереса). Используются локальные данные
ESA CCI Biomass, Sentinel-2, GFC и MODIS, справочники методики и геометрии
участков.

Поддерживаются четыре именованных AOI:

- `RU_TVER_01`;
- `RU_VOLOGDA_02`;
- `RU_MORDOVIA_03`;
- `RU_MORDOVIA_04`.

Произвольные полигоны считаются on-demand через multi-tile сетевой конвейер
(в пределах footprint CCI/GFC/MODIS); загрузка по умолчанию выключена.

Сервис доступен как FastAPI API; React-интерфейс использует API и отображает
карты, расчёты и историю. Расчётный отчёт следует контракту версии 1.2.

## 2. Схема прохождения запроса

```mermaid
flowchart TD
    Browser["Браузер / React SPA"]
    Vite["Vite dev proxy или nginx"]
    API["FastAPI: app/api"]
    Route["Маршрут POST /calculate или /calculate/async"]
    Request["CalculateRequest: валидация"]
    Service["calc_service.calculate_and_save()"]
    Ref["ReferenceData.from_db(): справочники из SQLite"]
    Raster["app/core: локальные растры и геометрия"]
    Formula["Расчёт базовой линии, запасов, изменений и неопределённости"]
    Report["Report 1.2"]
    Repo["db/repository.py + db/normalize.py"]
    SQLite[("SQLite: справочники и отчёты")]
    ReadAPI["GET /calc/{id}, /calcs, /aoi, /health, /coverage, /jobs, /analytics/*"]
    UI["История / форма / карта / карточка отчёта"]

    Browser --> Vite --> API
    API --> Route --> Request --> Service
    Service --> Ref --> SQLite
    Service --> Raster --> Formula
    Ref --> Formula
    Formula --> Report --> Repo --> SQLite
    SQLite --> ReadAPI --> API
    API --> Vite --> UI
```

`calculate()` — вычислительная функция, которая принимает запрос и уже
подготовленные справочники. `calculate_and_save()` подготавливает
справочники из БД, вызывает расчёт и сохраняет отчёт. Для обратной
совместимости `calculate()` без переданного объекта справочников продолжает
читать CSV/GeoJSON из `app/data`.

При старте API справочники могут автоматически импортироваться из
`app/data`; это best-effort действие. Переменная `AUTO_SEED_REFERENCE=0`
отключает автоимпорт. По умолчанию сеть выключена (`DOWNLOAD_ENABLED=0`), но
при включении произвольные полигоны вне AOI считаются on-demand через
сетевой конвейер `app/service/remote_part.py` (CCI/GFC/MODIS).

## 3. Корень репозитория и конфигурация

| Файл | Назначение |
| --- | --- |
| `README.md` | Обзор продукта, архитектура, локальный запуск, Docker, API и ограничения. |
| `Dockerfile` | Сборка Python/FastAPI контейнера; устанавливает зависимости, применяет Alembic-миграции и запускает Uvicorn. |
| `docker-compose.yml` | Совместный запуск API, web/nginx и сервиса backup (периодический бэкап SQLite), порты, healthcheck, том SQLite и read-only mount данных. |
| `.dockerignore` | Исключает ненужные файлы из контекста сборки API. |
| `.gitignore` | Исключения Git для локальных файлов, окружений, данных и результатов сборки. |
| `.env.example` | Шаблон переменных окружения для Docker-развёртывания. |
| `.env` | Локальный файл настроек; игнорируется Git, значения намеренно не описываются и не копируются в документацию. |
| `requirements.txt` | Python-зависимости приложения и тестов. |
| `pytest.ini` | Конфигурация pytest: каталог тестов, Python path и параметры вывода. |
| `alembic.ini` | Настройки инструмента миграций Alembic. |
| `eniworment.yml` | Альтернативное conda-окружение (Python 3.14 + `requirements.txt`); имя файла исторически содержит опечатку. |
| `main.py` | Демонстрационный запуск формул без старта HTTP API. |

## 4. Backend: API

| Файл | Назначение |
| --- | --- |
| `app/api/main.py` | Создаёт приложение FastAPI, подключает маршруты, при старте запускает авто-сидинг справочников, retention и in-process воркер async-заданий. |
| `app/api/deps.py` | Зависимости API: SQLAlchemy-сессия (коммит/откат), анонимная cookie-сессия и опциональная HTTP Basic аутентификация (кроме `/health`). |
| `app/api/routes/health.py` | `GET /health`: проверка доступности процесса API. |
| `app/api/routes/calculate.py` | `POST /calculate` — синхронный расчёт с ограничением параллелизма, `POST /calculate/async` — постановка в очередь, `GET /calc/{calc_id}` читает отчёт. |
| `app/api/routes/history.py` | `GET /calcs` возвращает историю, `GET /aoi` — список участков и их геометрии. |
| `app/api/routes/coverage.py` | `GET /coverage` (покрытие по bbox) и `POST /coverage` (по реальной GeoJSON-геометрии; все пересекающиеся тайлы). |
| `app/api/routes/jobs.py` | `GET /jobs` и `GET /jobs/{job_id}`: список и статус асинхронных заданий расчёта. |
| `app/api/routes/analytics.py` | SQL-аналитика: `GET /analytics/summary`, `/analytics/aoi`, `/analytics/yearly`, `/analytics/changes`. |
| `app/api/schemas/__init__.py` | Публичный экспорт схем и типов API. |
| `app/api/schemas/request.py` | Pydantic-модель и валидация запроса на расчёт. |
| `app/api/schemas/report.py` | Источник истины для отчёта версии 1.2: статусы, поля, ограничения и генерация JSON Schema. |
| `app/api/schemas/report.schema.json` | JSON Schema для внешних клиентов; должна соответствовать Pydantic-моделям. |
| `app/api/schemas/lists.py` | Схемы ответов списка AOI и истории расчётов. |
| `app/api/schemas/coverage.py` | Схемы покрытия: `CoverageRequest` (GeoJSON-геометрия) и `CoverageResponse`. |
| `app/api/schemas/jobs.py` | Схемы метаданных асинхронных заданий (контракт `Report` 1.2 не меняют). |
| `app/api/schemas/analytics.py` | Строгие схемы ответов SQL-аналитики (`extra="forbid"`). |

Основные маршруты:

| Маршрут | Роль |
| --- | --- |
| `GET /health` | Проверка живости API. |
| `POST /calculate` | Валидация входа, запуск расчёта, сохранение отчёта. |
| `GET /calc/{calc_id}` | Получение сохранённого отчёта по UUID. |
| `GET /calcs` | История с фильтром по статусу и пагинацией. |
| `GET /aoi` | Справочник участков для формы и карты. |
| `GET /coverage` | Покрытие источников для bbox по реестру тайлов. |
| `POST /coverage` | Покрытие источников для реальной GeoJSON-геометрии; все пересекающиеся тайлы. |
| `POST /calculate/async` | Постановка расчёта в очередь async-заданий (`202` + `job_id`). |
| `GET /jobs` | Список асинхронных заданий (`limit`, `offset`). |
| `GET /jobs/{job_id}` | Статус задания: `queued`/`running`/`ok`/`failed`. |
| `GET /analytics/summary` | Сводка по сохранённым расчётам. |
| `GET /analytics/aoi` | Статистика по AOI (`limit`, `offset`). |
| `GET /analytics/yearly` | Годовой ряд по всем расчётам. |
| `GET /analytics/changes` | Статистика изменений по причинам. |

## 5. Backend: сервисы и расчётное ядро

### Сервисный слой

| Файл | Назначение |
| --- | --- |
| `app/service/calc_service.py` | Оркестрация расчёта: собирает геометрию, baseline, параметры, растровые измерения, метрики, неопределённость и отчёт; поддерживает чистый режим и режим расчёта с записью в БД. Без `aoi_ids` добавляет «остаток» запроса вне AOI через сетевой конвейер. |
| `app/service/remote_part.py` | Сетевой конвейер E2b-2 для «остатка» вне AOI: проверка покрытия, материализация CCI/GFC/MODIS в `REQUESTS_DIR`, базовая линия «на лету» и провенанс `(скачано)`; ошибки — `RemotePartError` и fallback. |
| `app/service/aoi_service.py` | Возвращает список AOI; API читает его из БД, прямые вызовы без сессии могут использовать `areas.geojson` как резервный источник. |

### `app/core`

| Файл | Назначение |
| --- | --- |
| `app/core/baseline.py` | Загрузка и проверка базовой линии, построение таблицы и расчёт опорных значений. |
| `app/core/baseline_onthefly.py` | Базовая линия «на лету» (E2b-1): исторические средние CCI по произвольному полигону и таблица по формуле `baseline.csv`; используется сетевым конвейером E2b-2 для «остатка» вне AOI. |
| `app/core/stock.py` | Чтение ESA CCI Biomass по годам, маскирование по AOI, расчёт запасов и изменений запасов. |
| `app/core/changes.py` | Поиск и агрегация свидетельств изменений по GFC, MODIS и Sentinel-2; формирует признаки изменений для отчёта. |
| `app/core/uncertainty.py` | Сценарная оценка диапазона неопределённости выбросов по пиксельным SD CCI. |
| `app/core/geometry.py` | Загрузка и проверка AOI, площадь в равновеликой проекции, пересечение и разбиение геометрий. |
| `app/core/params.py` | Чтение, преобразование и сверка параметров методики. |
| `app/core/methodology.py` | Тексты методики, допущений, ограничений, дисклеймера и предупреждение для больших площадей. |
| `app/core/reference.py` | Единый объект `ReferenceData`: загрузка справочников из CSV/GeoJSON либо БД и стабильный отпечаток содержимого. |
| `app/core/catalog.py` | Чтение каталога данных и проверка наличия, размера и SHA-256 файлов. |
| `app/core/report.py` | Агрегация рядов запасов и сборка блоков отчёта. |
| `app/core/coverage.py` | Офлайновый реестр тайлов CCI/GFC/MODIS и проверка покрытия; для каждой части берутся все пересекающиеся тайлы. |
| `app/core/settings.py` | Настройки сетевого слоя из env: флаги загрузки, `REQUESTS_DIR`, лимиты remote/async, провайдеры и зеркала. |
| `app/core/download.py` | Сетевой фундамент E2a: шаблоны URL CCI/GFC/MODIS, подпись PC `/sign` с кэшем по `msft:expiry`, HTTP HEAD и открытие COG через `/vsicurl/`. |
| `app/core/clip.py` | Материализация окон растров (CCI/GFC/MODIS) в layout `stock`/`changes`; провенанс в `data_fragment`, безопасная валидация `aoi_key`. |
| `app/core/tiles.py` | Глобальный офлайн-реестр тайлов (сетка 10°×10°) и footprint продуктов CCI/GFC/MODIS; разбиение по антимеридиану. |
| `app/core/mosaic.py` | Мозаика нескольких растровых окон тайлов в один GeoTIFF (`rasterio.merge`) для сетевого конвейера «остатка». |
| `app/core/providers.py` | Провайдеры-агрегаторы источников: порядок из `*_PROVIDER_ORDER`, fallback на следующего, доменная ошибка при отказе всех. |
| `app/core/redact.py` | Очистка текстов причин: маскирование путей и подписанных URL, дедупликация. |
| `app/core/raster_utils.py` | Общие хелперы чтения растровых каналов и работы со списками URL для `stock`/`uncertainty`/`changes`/`clip`/`remote_part`. |

### Базовая линия «на лету» (E2b-1)

`app/core/baseline_onthefly.py` строит таблицу базовой линии прямо из локальных
растров CCI, без `baseline.csv` и без сети. Исторические средние
`reference_mean_2015/2019_tc_ha` — это площадно-взвешенное `AGB × CF` по
полигону (`stock.read_cci_year(...).carbon_tc_ha`); далее повторяется формула
методики: `g = (ref_hist_end - ref_hist_start) / (hist_end - hist_start)`,
`c_base(y) = max(0, ref_hist_end + g·(y - hist_end))`, строки `[y, y+1]` с
`rate = g`. Годы берутся из `MethodologyParams` (`history_start_year`,
`history_end_year`, `scenario_end_year`), поэтому смена горизонта не требует
правок кода. Метаданные (`g`, `clipped_at_zero`, `ref_start/ref_end`) отдаёт
`baseline_table_with_metadata()`/`build_metadata()`.

Модуль подключён к `calculate()` через `app/service/remote_part.py`: для
«остатка» запроса вне AOI (когда `aoi_ids` не задан) базовая линия строится
по скачанным окнам CCI. Строки синтетических частей добавляются в копию
общей таблицы, исходный `ReferenceData.baseline_table` не мутируется. На
реальных данных расчётные средние совпадают с `baseline.csv` в пределах
~1.2e-4 относительно, а при подстановке средних из CSV формула воспроизводит
все строки с точностью `≤1e-9` (допуск теста `1e-6`).

### Сетевой конвейер E2b-2: режимы `aoi_ids`

- `aoi_ids` **задан** — прежнее поведение: считаются только выбранные AOI,
  сеть не используется (даже если полигон выходит за их пределы).
- `aoi_ids` **не задан** — запрос делится на пересечения с AOI и «остаток»
  (`query − объединение AOI`). Остаток обслуживает `remote_part`:
  `coverage.coverage_for_polygon` обрезает его по покрытию источников,
  `clip.materialize_*` пишет окна CCI/GFC/MODIS в `REQUESTS_DIR`, а
  `baseline_onthefly` строит базовую линию. Крошечные осколки (< 0.01 га)
  отбрасываются. При обрезке в `report.warnings` попадает стабильный текст
  «территория обрезана до покрытия источников: запрошено X га, использовано
  Y га». Если остаток есть, но эффективная территория пустая/крошечная,
  `prepare_remote_part` поднимает `RemotePartUncovered`: сервис добавляет в
  `warnings`/`status_reason` строку «часть запроса вне покрытия источников не
  рассчитана: X га» и не теряет территорию молча (локальные части → `partial`,
  без них → `failed`). `input.area_ha` — сумма посчитанных частей и может быть
  меньше площади `input.geometry`; синтетические ключи видны в `input.aoi_ids`
  как `RECT_<hash>` (маркер «вне AOI», семантика согласуется отдельно).
- **Защита синхронного POST**: `REMOTE_MAX_AREA_HA` (по умолчанию 20000 га)
  ограничивает площадь одной части остатка, `REMOTE_MAX_PARTS` (по умолчанию 4)
  — число частей; превышение даёт доменную ошибку и `warning`/`reason`, а не
  HTTP 500. `REMOTE_CACHE_TTL_DAYS` (по умолчанию 14) — при подготовке
  best-effort удаляются подкаталоги `REQUESTS_DIR` старше TTL. `baseline`
  проверяется до сетевого конвейера: без таблицы окна не материализуются и
  `data_fragment` не пишется.
- **Fallback**: если сеть/лицензия недоступны или конвейер упал, синтетическая
  часть отбрасывается, причина пишется в `status_reason`/`warnings`, расчёт
  продолжается по локальным AOI (`partial`); если локальных частей нет —
  `failed` с причиной. MODIS/GFC — вспомогательные слои: их сбой только
  добавляет предупреждение.
- Провенанс скачанных фрагментов пишется в `data_fragment`, если в
  `calculate()` передана сессия (`calculate_and_save` передаёт её); без
  сессии расчёт не открывает БД. В `report.sources` фрагменты попадают как
  записи `... (скачано)` с не подписанным `uri` и SHA-256 файла.

### Сетевой слой E2a (`settings`/`download`/`clip`)

Флаги окружения читаются на каждом обращении (без кэша), поэтому тесты
переопределяют их через `monkeypatch.setenv`:

- `DOWNLOAD_ENABLED=0` — сетевые вызовы запрещены (`DownloadError`);
- `CCI_LICENSE_ACCEPTED=0` — загрузка CCI отключена (`LicenseNotAccepted`);
- `DOWNLOAD_TIMEOUT` — таймаут HTTP/TIFF-запросов, секунды (по умолчанию 60);
  для `open_remote` он же задаёт `GDAL_HTTP_TIMEOUT`,
  `GDAL_HTTP_CONNECTTIMEOUT` и `CPL_VSIL_CURL_*` в `rasterio.Env`;
- `REQUESTS_DIR` — корень материализованных окон под запросы (`var/requests`);
- `REMOTE_MAX_AREA_HA` / `REMOTE_MAX_PARTS` / `REMOTE_CACHE_TTL_DAYS` —
  лимиты площади/числа частей остатка и TTL кэша запросов.

`download.build_hrefs()` строит не подписанные URL по известным шаблонам
(CCI `dap.ceda.ac.uk`, GFC GCS, MODIS в контейнере `modis-061-cogs`).
`download.sign_modis()` подписывает MODIS через публичный PC и держит кэш
только в памяти процесса (подписанные URL не персистятся). `open_remote()`
читает удалённый COG окном через GDAL `/vsicurl/`.

`clip.materialize_cci/gfc/modis()` воспроизводят схему локальных клипов
(`CCI_Biomass_{year}.tif` 2×`uint16` AGB/AGB_SD; `GFC_2025_v1_13.tif`
`treecover2000`/`lossyear`/`datamask`; MODIS в нативном sinusoidal-гриде).
Провенанс (не подписанный `url`, `bbox`, `crs`, `sha256`, `size_bytes`,
`local_path`, `status="ok"`, `license_accepted`, детерминированный
`request_hash` с версией продукта) пишется в `data_fragment` через
`repository.upsert_data_fragment`. Повторный вызов переиспользует валидный
файл и не дублирует строки; при `DOWNLOAD_ENABLED=0` уже материализованные
CCI/GFC/MODIS-файлы тоже переиспользуются (флаг гейтит только реальную
загрузку). `aoi_key` проверяется `validate_aoi_id`, запись — только в
`REQUESTS_DIR`, `app/data` не изменяется. Имена источников в
отчёте включают `tile_key`; для MODIS `uri` — не подписанный href из тега
`source_url` (или `null`, если тега нет).

### Формулы и вспомогательные скрипты

| Файл | Назначение |
| --- | --- |
| `scripts/carbon_units.py` | Формульное ядро и CLI: загрузка baseline, тренд, базовые выбросы, расчёт потенциальных единиц и проверка таблицы. |
| `scripts/provision_data.py` | Проверка провенанса локального набора файлов по размеру и SHA-256; не скачивает данные. |
| `scripts/load_reference_data.py` | Импорт AOI, источников, параметров, baseline и каталога в БД; поддерживает проверку, принудительный повторный импорт и prune. |
| `scripts/backup_db.py` | Резервная копия SQLite через backup API, `PRAGMA integrity_check` и ротация копий; `--verify-backup` проверяет существующую копию. |
| `scripts/restore_db.py` | Восстановление SQLite из проверенной копии (требует остановленных `api`/`backup`, `--force --stop-services-confirmed`). |
| `scripts/prune_history.py` | Retention: удаление старых расчётов, заданий и `data_fragment` (`--days`; без `--apply` — только подсчёт). |
| `scripts/check_providers.py` | Проверка доступности агрегаторов CCI/GFC/MODIS с целевого хоста. |
| `scripts/check_runtime.py` | Проверка эксплуатационного состояния сервиса: диск, кэш запросов, failed-задания. |

## 6. База данных и миграции

### Слой БД `app/db`

| Файл | Назначение |
| --- | --- |
| `app/db/base.py` | Базовый декларативный класс SQLAlchemy и общие метаданные. |
| `app/db/models.py` | ORM-модели справочников и результатов; отчёт хранится как JSON-снимок и в связанных нормализованных таблицах. |
| `app/db/session.py` | Создание движка/сессий, выбор `DATABASE_URL`, подготовка каталога SQLite и включение внешних ключей. |
| `app/db/repository.py` | Чтение и запись справочников и расчётов, импорт CSV, upsert, история и дедупликация по отпечатку входа. |
| `app/db/normalize.py` | Преобразование отчёта в строки таблиц `calc_*`, обратная сборка и проверка полноты нормализованной записи. |
| `app/db/analytics.py` | SQL-агрегаты по `calc`/`calc_*` для `/analytics/*` без загрузки строк в Python. |

Ключевые таблицы справочников: `aoi`, `sources`, `parameters`, `baseline`,
`catalog`, `reference_import`. Результат расчёта хранится
в `calc` и дочерних таблицах `calc_*`; связанный отчёт восстанавливается из
нормализованных записей, а JSON-снимок используется как резервный источник.
Таблица `data_fragment` хранит журнал провенанса скачанных/материализованных
фрагментов растров с уникальным ключом
`(source_id, tile_key, role, request_hash)`.

### Alembic

| Файл | Назначение |
| --- | --- |
| `alembic/env.py` | Подключает модели и запускает миграции на заданном URL или переданном соединении. |
| `alembic/script.py.mako` | Шаблон для новых файлов ревизий Alembic. |
| `alembic/versions/0001_initial.py` | Начальная схема: участки, источники, параметры, baseline, каталог, результаты и манифест кеша. |
| `alembic/versions/0002_calc_normalization.py` | Миграция нормализованных таблиц отчёта и расширений справочников. |
| `alembic/versions/0003_data_fragments.py` | Таблица `data_fragment` — журнал провенанса фрагментов растров с уникальным ключом. |
| `alembic/versions/0004_jobs.py` | Таблица `job` — очередь async-заданий `POST /calculate/async`. |
| `alembic/versions/0005_drop_cache_manifest.py` | Удаляет устаревшую таблицу `cache_manifest`; `downgrade` создаёт пустую таблицу. |
| `alembic/versions/0006_sessions.py` | Добавляет `session_hash` в `calc` и `job` для изоляции анонимных сессий. |

По умолчанию локальная БД расположена в `var/app.db`; в Docker файл находится
в записываемом каталоге `/app/var` (хост `./var` рядом с compose). Для миграций каталог назначения должен быть
доступен процессу.

## 7. Frontend `web`

### Конфигурация и раздача

| Файл | Назначение |
| --- | --- |
| `web/package.json` | Зависимости и команды npm для разработки, проверки типов и сборки. |
| `web/package-lock.json` | Зафиксированные версии npm-зависимостей. |
| `web/tsconfig.json` | Настройки TypeScript. |
| `web/vite.config.ts` | Настройки Vite и прокси `/api` на локальный backend. |
| `web/index.html` | HTML-точка входа SPA. |
| `web/Dockerfile` | Multi-stage сборка React-приложения и nginx-образа для production. |
| `web/nginx.conf` | Раздача SPA, fallback для клиентских маршрутов и прокси `/api` на API-контейнер. |
| `web/.dockerignore` | Уменьшает контекст сборки web-контейнера. |
| `web/.gitignore` | Исключения Git для frontend-артефактов и локальных зависимостей. |
| `web/README.md` | Инструкция по фронтенду, экранам, карте и Docker. |

### Исходники `web/src`

| Файл | Назначение |
| --- | --- |
| `web/src/main.tsx` | Точка входа React, подключение приложения и стилей. |
| `web/src/App.tsx` | Корневой компонент и маршрутизация экранов. |
| `web/src/styles.css` | Общие стили интерфейса. |
| `web/src/types.ts` | TypeScript-типы запросов и отчёта API. |
| `web/src/lib/api.ts` | HTTP-клиент для AOI, расчёта, истории и чтения отчёта; поддерживает mock-сценарии. |
| `web/src/lib/format.ts` | Форматирование чисел, дат и единиц для отображения. |
| `web/src/lib/geometry.ts` | Преобразование, подсчёт площади и обработка GeoJSON-геометрий на фронтенде. |
| `web/src/lib/useAois.ts` | React-хук загрузки и состояния списка AOI. |
| `web/src/components/MapView.tsx` | MapLibre-карта, выбор участков, рисование полигона и отображение изменений. |
| `web/src/components/ReportView.tsx` | Тело отчёта без обвязки страницы: метрики, графики, карта, провенанс, методика и предупреждения; используется в панели рабочего стола. |
| `web/src/components/YearlyChart.tsx` | График временного ряда запасов/выбросов. |
| `web/src/components/ui.tsx` | Повторно используемые элементы интерфейса и форматированные показатели. |
| `web/src/pages/WorkspacePage.tsx` | Единый рабочий стол: карта, история и форма расчёта в плавающих панелях, inline-отчёт. |
| `web/src/mocks/reports.ts` | Mock-отчёты для просмотра frontend без API. |
| `web/src/mocks/sample_report.json` | Пример отчёта, используемый mock-режимом. |

## 8. Данные `app/data`

Данные локальные и в Git обычно не включаются. В проверенном рабочем каталоге
обнаружено 178 файлов: справочники, GeoJSON/JSON и 168 GeoTIFF. Полный каталог
файлов и метаданные провенанса ведутся в `app/data/file_catalog.csv`.

### Файлы верхнего уровня

| Файл | Назначение |
| --- | --- |
| `app/data/areas.csv` | Атрибуты и площади участков в табличном виде. |
| `app/data/areas.geojson` | Геометрии AOI, применяемые расчётным ядром и картой. |
| `app/data/events.csv` | Индекс событий: тип свидетельства, диапазон дат, поддержка причины и связанные файлы/QA. |
| `app/data/file_catalog.csv` | Реестр файлов набора: путь, версия/период, размер и контрольная сумма. |
| `app/data/sample_requests.geojson` | Примеры геометрий/запросов для демонстрации и тестирования. |
| `app/data/scenes.csv` | Индекс Sentinel-2 сцен и метаданные выбора сцены. |
| `app/data/scene_metadata.json` | Расширенные метаданные Sentinel-2 сцен. |
| `app/data/sources.csv` | Реестр источников данных и их провенанса. |
| `app/data/methodology/baseline.csv` | Базовая линия по участкам, пулам и годам, включая референсные средние. |
| `app/data/methodology/parameters.csv` | Параметры методики, коэффициенты и сценарные стоимости. |

### Растровые каталоги

В каждом AOI каталоге есть 10 файлов `CCI_Biomass_2015.tif`–`CCI_Biomass_2024.tif`
(годовые карты биомассы), `CCI_Change_2019_2020.tif` и `GFC_2025_v1_13.tif`.
Это 12 файлов на AOI.

В `[AOI]/Sentinel2/` лежат пары файлов для выбранных сцен:

- `S2A_..._L2A_reflectance.tif` / `S2B_..._L2A_reflectance.tif` — спектральные каналы;
- соответствующие `S2A_..._L2A_SCL.tif` / `S2B_..._L2A_SCL.tif` — слой классификации сцены (SCL).

В `RU_MORDOVIA_03/MODIS/` и `RU_MORDOVIA_04/MODIS/` находятся MODIS MCD64A1
слои дат/качества пожара (`Burn_Date`, `Burn_Date_Uncertainty`, `First_Day`,
`Last_Day`, `QA`) для двух сцен. В проверенном наборе 10 MODIS-файлов на
каждый из этих двух AOI.

В каждом AOI каталог содержит 36 файлов для Твери и Вологды либо 48 для
Мордовии (где присутствуют MODIS). Изменение состава, контрольных сумм и
полных путей следует сверять по `file_catalog.csv`; перечисленные выше —
структурные группы, а не перечень всех индивидуальных имён сцен.

## 9. Тесты

`tests/conftest.py` задаёт фикстуры, изоляцию и маркер `requires_data`:
проверки, которым нужны локальные данные, пропускаются, если данных нет.
`tests/fixtures/sample_report.json` — эталонный пример контракта.

| Файл | Что проверяет |
| --- | --- |
| `tests/test_api_lists.py` | API-ответы списков AOI и истории. |
| `tests/test_api_stub.py` | Поведение API на упрощённых/подменённых зависимостях. |
| `tests/test_baseline.py` | Загрузка baseline, ряды и формулы базовых выбросов. |
| `tests/test_baseline_onthefly.py` | Базовая линия «на лету»: сверка средних/строк с `baseline.csv`, синтетика (рост, падение до 0, постоянство) и доменные ошибки. |
| `tests/test_catalog.py` | Каталог данных и проверка файлов/провенанса. |
| `tests/test_changes.py` | GFC/MODIS/Sentinel-2 анализ, причины изменений и GeoJSON-фичи. |
| `tests/test_api_coverage.py` | `GET`/`POST /coverage`: контракт ответа, мультиполигон, валидация bbox и геометрии (`422`). |
| `tests/test_coverage.py` | Реестр покрытия и `coverage_for_polygon`: multi-tile выбор, обрезка, дата-линия, детерминизм. |
| `tests/test_data_fragment.py` | Материализация фрагментов, SHA-256/размер, переиспользование файлов и провенанс в `data_fragment`. |
| `tests/test_download.py` | Шаблоны URL CCI/GFC/MODIS, подпись MODIS с кэшем/обновлением, запрет сети при `DOWNLOAD_ENABLED=0`. |
| `tests/test_clip.py` | Материализация CCI/GFC/MODIS на синтетических тайлах, совместимость со `stock`/`changes`, провенанс и идемпотентность. |
| `tests/test_live_download.py` | Живой smoke материализации крошечного bbox; по умолчанию пропускается (`RUN_NETWORK_TESTS=1`). |
| `tests/test_contract.py` | Совместимость моделей, JSON Schema и образцов отчёта. |
| `tests/test_db.py` | CRUD и репозиторий справочников/расчётов. |
| `tests/test_db_normalization.py` | Round-trip нормализованного отчёта, идемпотентность и fallback на JSON-снимок. |
| `tests/test_e2e.py` | Сквозное взаимодействие API, сервиса и сохранения отчёта. |
| `tests/test_geometry.py` | Проверка геометрий, площадей, проекций и разбиения по AOI. |
| `tests/test_methodology.py` | Параметры, допущения, ограничения и тексты методики. |
| `tests/test_migration_0002.py` | Применение/откат миграции нормализации. |
| `tests/test_migration_0003.py` | Применение/откат миграции `0003` (таблица `data_fragment`). |
| `tests/test_reference.py` | Контрольный арифметический пример формул (`c_from_biomass`, `calc_units`), не тест `ReferenceData`. |
| `tests/test_params_reference.py` | Разбор параметров методики (необязательные цены, `44/0`, диапазоны), строки baseline, отпечаток справочников и битая геометрия AOI. |
| `tests/test_reference_db_source.py` | Сверка расчёта на справочниках из БД и CSV, влияние правок и неполных данных. |
| `tests/test_reference_seed.py` | Импорт, проверка полноты и идемпотентность заполнения справочников. |
| `tests/test_service.py` | Расчётный оркестратор, статусы, метрики и ошибки данных. |
| `tests/test_smoke_env.py` | Smoke-проверки импортов и базовой работоспособности окружения. |
| `tests/test_stock.py` | Чтение CCI Biomass, годовые запасы и изменение запасов. |
| `tests/test_uncertainty.py` | Сценарный диапазон неопределённости выбросов. |
| `tests/test_analytics.py` | SQL-аналитика по нормализованным таблицам на in-memory SQLite. |
| `tests/test_auth.py` | Необязательная HTTP Basic аутентификация API (кроме `/health`). |
| `tests/test_backup.py` | Резервное копирование, проверка и ротация SQLite. |
| `tests/test_calc_save_missing_source.py` | Регрессия: сохранение отчёта при сбое провенанса (отсутствующий `source_id`). |
| `tests/test_check_runtime.py` | Проверка эксплуатационного состояния `scripts/check_runtime.py`. |
| `tests/test_jobs.py` | Очередь async-заданий: жизненный цикл, `run_once`, статусы. |
| `tests/test_mosaic.py` | Мозаика тайлов (E3) на синтетических GeoTIFF. |
| `tests/test_migration_0004.py` | Миграция `0004` (таблица `job`): upgrade/downgrade. |
| `tests/test_migration_0005.py` | Миграция `0005` (удаление `cache_manifest`): upgrade/downgrade. |
| `tests/test_providers.py` | Порядок провайдеров, fallback, запрет сети при `DOWNLOAD_ENABLED=0`. |
| `tests/test_providers_rf.py` | Живая проверка провайдеров из РФ (`RUN_NETWORK_TESTS=1`). |
| `tests/test_remote_part.py` | Сетевой конвейер «остатка» вне AOI без реальной сети. |
| `tests/test_sessions.py` | Анонимные сессии и изоляция расчётов. |
| `tests/test_tiles.py` | Реестр тайлов `app.core.tiles`: сетка, границы, имена. |

## 10. CI, запуск и развёртывание

| Файл | Назначение |
| --- | --- |
| `.github/workflows/ci.yml` | CI: джоба `test` — `ruff check` и `pytest` на Python 3.14; джоба `web` — `npm ci` и `npm run build` (typecheck + бандл). |
| `docs/api_contract.md` | Подробный контракт отчёта и списковых API; синхронизируется с Pydantic-моделями. |
| `docs/deploy.md` | Развёртывание Docker Compose на VDS, переменные, healthcheck и резервное копирование SQLite. |
| `docs/project_structure.md` | Эта схема проекта и каталог файлов. |
| `docs/licenses.md` | Лицензии источников данных и сторонних библиотек, атрибуции и ограничения. |
| `docs/adr/0001-db-source-of-truth-and-normalized-report.md` | ADR: БД — источник истины справочников, нормализация отчёта в `calc_*`. |
| `docs/adr/0002-global-coverage.md` | ADR: глобальная сетка покрытия, footprint продуктов и `TileNotFound`. |
| `docs/adr/0003-retention-and-shutdown.md` | ADR: retention истории, остановка воркера и удаление `cache_manifest`. |
| `web/README.md` | Локальная разработка и сборка frontend. |

Для локальной разработки API запускается через Uvicorn, frontend — через Vite.
Для контейнерного запуска Compose поднимает API, nginx с собранной SPA и
сервис `backup`; nginx проксирует `/api` в FastAPI. Внешняя подложка карты
требует интернет, но сама расчётная логика работает с локальными данными.

## 11. Артефакты и файлы вне основной схемы

Следующие файлы/каталоги присутствуют в рабочем окружении, но не являются
исходниками приложения:

- `var/app.db`, `var/requests`, `var/backups` — локальное runtime-состояние
  SQLite, кэш сетевых запросов и резервные копии БД;
- `graphify-out/` — генерируемый граф и wiki Graphify; полезен для навигации,
  но может быть устаревшим и не является источником истины;
- `.idea/`, `.venv/`, `web/node_modules/`, `__pycache__/`, `.pytest_cache/`,
  `.ruff_cache/` — настройки IDE, Python/Node окружения и кэши;
- `.env` — локальные значения переменных окружения; в git не входит,
  шаблон — `.env.example`.

## 12. Важные ограничения

- Именованные AOI — четыре перечисленных; произвольные полигоны требуют
  сетевого конвейера (`DOWNLOAD_ENABLED=1`) и считаются через async.
- Спутниковые данные по умолчанию не скачиваются (`DOWNLOAD_ENABLED=0`,
  `CCI_LICENSE_ACCEPTED=0`); при включении загружаются окна тайлов по
  требованию, полные тайлы не скачиваются.
- Аутентификация опциональна (HTTP Basic через `API_AUTH_USER`/`API_AUTH_PASSWORD`);
  без неё API рассчитан на доверенный контур за прокси/VPN.
- Хранилище SQLite и один экземпляр приложения не предназначены для
  горизонтального масштабирования и интенсивной конкурентной записи.
- Контракт 1.2 является внешним интерфейсом: его изменение требует
  синхронного обновления схем, документации и тестов.
