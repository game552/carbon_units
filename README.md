# Потенциальные углеродные единицы

Сервис расчёта базовой линии и потенциальных углеродных единиц по методике
проекта: ESA CCI Biomass и Sentinel-2, эталонные годы 2015/2019, горизонт
2019–2029. Расчёт оформлен как HTTP API и сохраняет отчёты в SQLite.

## Архитектура

- **`app/api`** — FastAPI-приложение: `GET /health`, `POST /calculate`,
  `GET /calc/{calc_id}`; Pydantic-модели отчёта и запроса.
- **`app/service/calc_service.py`** — оркестратор расчёта: чистая функция
  `calculate` и обёртка `calculate_and_save`, которая пишет отчёт в БД.
- **`app/core`** — расчётные «кирпичи»: геометрия, запасы, базовая линия,
  изменения, неопределённость, каталог данных, параметры и отчёт.
  Формулы методики — в `scripts/carbon_units.py`.
- **`app/db`** — SQLAlchemy-модели, репозиторий и сессии; миграции Alembic.
  URL БД берётся из `DATABASE_URL`, по умолчанию — `var/app.db`.
- **`web`** — SPA на React + TypeScript + Vite: история расчётов, форма нового
  расчёта и отчёт. В dev-режиме Vite проксирует `/api` на `127.0.0.1:8000`.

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

Данные лежат в `app/data`: `areas.geojson`, `areas.csv`, `events.csv`,
`file_catalog.csv`, таблицы методики в `methodology/` и растры по AOI.
**В git данные не входят** (`*.csv`, `*.json`, `*.tif`, `*.geojson`
исключены). Перед запуском положите каталог данных на место.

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

## Docker

Образ основан на `python:3.14-slim`: версия совпадает с проверенным
окружением, а `rasterio`/`pyproj`/`shapely` ставятся из wheel'ов, поэтому
системные пакеты не нужны (добавлен только `libgomp1`). Контейнер работает
от непривилегированного пользователя; миграции выполняются при старте.

```bash
docker compose build
docker compose up -d
docker compose ps
curl http://127.0.0.1:8000/health
```

`app/data` монтируется в контейнер **только для чтения**
(`./app/data:/app/app/data:ro`), а БД пишется в named volume `var_data`.
Без `app/data` API поднимется, но расчёты вернут статус `failed`.

Подробности деплоя на VDS, переменные окружения, healthcheck и бэкап БД —
в `docs/deploy.md`.

## Эндпоинты

| Метод | Путь | Назначение |
| --- | --- | --- |
| `GET` | `/health` | Проверка живости: `{"status": "ok"}` |
| `POST` | `/calculate` | Расчёт отчёта и сохранение в БД |
| `GET` | `/calc/{calc_id}` | Сохранённый отчёт по UUID |
| `GET` | `/calcs` | История расчётов: `limit`, `offset`, `status` |
| `GET` | `/aoi` | Доступные участки AOI и их площадь |

Формат запроса — `app/api/schemas/request.py`, ответа —
`app/api/schemas/report.py`; описание контракта — `docs/api_contract.md`.

## Ограничения

- Поддержаны 4 AOI: `RU_TVER_01`, `RU_VOLOGDA_02`, `RU_MORDOVIA_03`,
  `RU_MORDOVIA_04`.
- Нет аутентификации и авторизации — API рассчитан на доверенный контур.
- Нет внешней загрузки данных: провижн выполняется вручную, скрипт только
  проверяет провенанс.
- SQLite и один экземпляр приложения; горизонтальное масштабирование и
  конкурентная запись в БД не предусмотрены.
