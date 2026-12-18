# Потенциальные углеродные единицы

Веб-сервис и HTTP API для оценки потенциальных углеродных единиц на участках
интереса (AOI). Сервис строит базовую линию по ESA CCI Biomass и Sentinel-2
(эталонные годы 2015/2019, горизонт 2019–2029), учитывает изменения покрова
и неопределённость, а готовые отчёты сохраняет в базе данных SQLite.

Проект состоит из трёх частей:

- **API** (`app/`) — расчёты и хранение данных (Python 3.14, FastAPI);
- **веб-интерфейс** (`web/`) — карта, история расчётов и отчёт (React + Vite);
- **база данных** — файл SQLite `var/app.db`, создаётся автоматически.

## Что нужно для запуска

1. **Docker Desktop** (рекомендуется) — чтобы запустить всё одной командой.
   Без Docker понадобятся Python 3.14 и Node.js (LTS).
2. **Каталог с исходными данными `app/data`.** В репозиторий он не входит:
   файлы данных большие и распространяются отдельно. Без них сервис
   запустится, но список AOI будет пуст, а расчёты вернут статус `failed`.

Что должно лежать в `app/data`:

| Файлы | Зачем нужны |
| --- | --- |
| `areas.csv`, `areas.geojson` | Список AOI и их границы (без них AOI не появятся в интерфейсе) |
| `sources.csv`, `file_catalog.csv` | Реестр источников и файлов данных |
| `methodology/parameters.csv`, `methodology/baseline.csv` | Параметры методики и базовая линия |
| `scenes.csv`, `events.csv` | Данные для анализа изменений покрова |
| Каталоги `RU_TVER_01/`, `RU_VOLOGDA_02/`, ... | Растры CCI, Sentinel-2, GFC/MODIS по участкам |

Скопируйте каталог данных в `app/data/` в корне проекта. Проверить его
полноту и целостность можно скриптом `scripts/provision_data.py` (см. раздел
«Данные и служебные скрипты»).

## Быстрый старт в Docker

```bash
# 1. Убедитесь, что Docker Desktop запущен

# 2. Соберите образы
docker compose build

# 3. Запустите сервисы (API, веб-интерфейс и автобэкап БД)
docker compose up -d

# 4. Проверьте состояние: api и web должны стать healthy, backup — Up
docker compose ps
```

Откройте в браузере:

- **веб-интерфейс** — http://127.0.0.1:8080
- **документация API (Swagger)** — http://127.0.0.1:8000/docs
- проверка API — http://127.0.0.1:8000/health (ответ `{"status":"ok"}`)

Проверить, что AOI загрузились:

```bash
curl http://127.0.0.1:8000/aoi
```

Должен вернуться список участков. Если ответ `{"items":[]}` — смотрите
раздел «Если AOI не загружаются».

Что делает каждый контейнер:

- `api` — сервер приложения (порт 8000);
- `web` — веб-интерфейс и прокси `/api` (порт 8080);
- `backup` — раз в сутки сохраняет резервную копию БД в `var/backups/`.

Остановить: `docker compose down`. Посмотреть логи:
`docker compose logs -f api web backup`.

Если вы положили или обновили данные, когда контейнеры уже запущены,
перезапустите API — при старте он загрузит справочники:

```bash
docker compose restart api
```

## Если AOI не загружаются или расчёт возвращает `failed`

Самая частая причина — нет каталога `app/data` или в нём не хватает файлов.
Проверьте по порядку:

1. Есть ли в корне проекта каталог `app/data` с файлами `areas.csv`,
   `areas.geojson`, `sources.csv`, `file_catalog.csv`,
   `methodology/parameters.csv`, `methodology/baseline.csv`?
   В Docker этот каталог подключается из проекта, поэтому он должен быть
   заполнен на вашем компьютере.
2. Посмотрите логи API: `docker compose logs api | tail -30`. Если
   справочники не загрузились, там будет строка
   `не удалось автоматически загрузить справочники` и список недостающих файлов.
3. Загрузите справочники вручную и проверьте результат:

   ```bash
   docker compose exec api python scripts/load_reference_data.py --data-dir app/data
   docker compose exec api python scripts/load_reference_data.py --check --data-dir app/data
   ```

   Код выхода `0` у `--check` означает, что справочники полны.
4. Проверьте ещё раз: `curl http://127.0.0.1:8000/aoi`.

Другие частые случаи:

- **Порт уже занят** (`8000` или `8080`): измените `API_PORT` и `WEB_PORT`
  в файле `.env` в корне проекта (шаблон — `.env.example`).
- **Расчёт вернул `failed`**: причина всегда описана в поле `status_reason`
  в ответе API.
- **Не открывается `/api/docs` через nginx**: так задумано, документация
  доступна напрямую на http://127.0.0.1:8000/docs.

## Запуск без Docker (для разработки)

Понадобятся Python 3.14 и Node.js (LTS).

Бэкенд:

```bash
python -m venv .venv

# Windows (cmd / PowerShell):
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
mkdir var
alembic upgrade head
uvicorn app.api.main:app --host 127.0.0.1 --port 8000
```

Схема БД создаётся в `var/app.db`; каталог `var` нужно создать заранее.
Документация API — http://127.0.0.1:8000/docs.

Веб-интерфейс (во втором терминале):

```bash
cd web
npm install
npm run dev
```

Откройте http://127.0.0.1:5173. Интерфейс обращается к API на порту 8000;
если API не запущен, показываются демо-данные из `web/src/mocks`. Сборка:
`npm run build`.

## Тесты

```bash
pytest -q
```

(в активированном виртуальном окружении; без активации на Windows:
`.venv\Scripts\python.exe -m pytest -q`).

Тесты, которым нужны реальные данные из `app/data`, помечены `requires_data`
и пропускаются, если каталога данных нет. CI (GitHub Actions) запускает
`ruff` и `pytest` на Python 3.14, а также сборку фронтенда `npm run build`.

## Настройки

Все параметры задаются переменными окружения. Для Docker их удобно хранить в
файле `.env` рядом с `docker-compose.yml` — скопируйте шаблон:

```bash
cp .env.example .env
```

Часто используемые переменные:

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `BIND_ADDR` | `127.0.0.1` | Адрес, на котором слушают порты (для внешнего доступа — `0.0.0.0`) |
| `API_PORT`, `WEB_PORT` | `8000`, `8080` | Порты API и веб-интерфейса |
| `DOWNLOAD_ENABLED` | `0` | Разрешить скачивание данных из интернета (по умолчанию выключено) |
| `CCI_LICENSE_ACCEPTED` | `0` | Согласие с лицензией ESA CCI (нужно для загрузки CCI) |
| `API_AUTH_USER`, `API_AUTH_PASSWORD` | — | Включить вход в API по логину и паролю (HTTP Basic) |
| `SESSION_SECRET` | — | Секрет подписи cookie; для прода задайте длинную случайную строку |
| `HISTORY_RETENTION_DAYS` | `30` | Сколько дней хранить историю расчётов (`0` — не удалять) |
| `BACKUP_INTERVAL_SECONDS`, `BACKUP_KEEP_DAYS` | `86400`, `14` | Как часто делать бэкап БД и сколько дней его хранить |

Полный список — в `.env.example` и [`docs/deploy.md`](docs/deploy.md).

## Данные и служебные скрипты

Данные в git не входят: `.gitignore` исключает `*.csv`, `*.json`, `*.tif`,
`*.geojson` (кроме нескольких явно разрешённых файлов). Лицензии источников
данных и обязательные атрибуции — в [`docs/licenses.md`](docs/licenses.md).

Скрипты запускаются локально (`python scripts/...`) или в Docker
(`docker compose exec api python scripts/...`):

- `scripts/provision_data.py` — проверить наличие файлов и их контрольные
  суммы (SHA-256), ничего не скачивает;
- `scripts/check_providers.py` — проверить доступность внешних источников
  (CEDA / GCS / Planetary Computer / NASA) с вашего компьютера;
- `scripts/load_reference_data.py` — загрузить справочники из `app/data` в БД
  (обычно это происходит автоматически при старте API);
- `scripts/prune_history.py --days N [--apply]` — удалить старые расчёты и
  задания (без `--apply` — только посчитать, ничего не удаляя);
- `scripts/backup_db.py` — сделать резервную копию БД
  (`--verify-backup PATH` — проверить существующую копию);
- `scripts/restore_db.py --backup PATH --force --stop-services-confirmed` —
  восстановить БД из копии (сервисы `api` и `backup` должны быть остановлены,
  подробности — в [`docs/deploy.md`](docs/deploy.md));
- `scripts/check_runtime.py` — проверить состояние сервиса: свободное место,
  размер кэша, зависшие задания.

Демонстрация формул без запуска API: `python main.py` (без данных просто
сообщит, что таблица не найдена).

## Как устроен проект (для разработчиков)

- `app/api/` — HTTP-маршруты FastAPI и Pydantic-схемы запросов и ответов.
- `app/service/` — оркестратор расчёта (`calc_service.py`), сетевой конвейер
  (`remote_part.py`), загрузка AOI (`aoi_service.py`).
- `app/core/` — расчётное ядро: геометрия, запасы, базовая линия, изменения,
  неопределённость, каталог, покрытие, работа с растрами.
- `app/db/` — модели SQLAlchemy, репозиторий, нормализация отчёта,
  SQL-аналитика; миграции Alembic — в `alembic/`.
- `web/` — веб-интерфейс (React + TypeScript + Vite), исходники в `web/src/`.
- `scripts/` — служебные скрипты и формулы методики (`scripts/carbon_units.py`).
- `docs/` — документация: контракт API ([`docs/api_contract.md`](docs/api_contract.md)),
  структура проекта ([`docs/project_structure.md`](docs/project_structure.md)),
  деплой ([`docs/deploy.md`](docs/deploy.md)), архитектурные решения (`docs/adr/`).

Как устроены данные:

- справочники (`aoi`, `sources`, `parameters`, `baseline`, `catalog`) хранятся
  в БД и импортируются из `app/data`; при старте API они догружаются
  автоматически, если неполны (отключается переменной `AUTO_SEED_REFERENCE=0`);
- отчёты хранятся в таблице `calc` и нормализованных таблицах `calc_*`;
- SQL-аналитика доступна по `GET /analytics/summary`, `/analytics/aoi`,
  `/analytics/yearly`, `/analytics/changes`;
- миграции применяются командой `alembic upgrade head` (в Docker — сами при
  старте контейнера `api`).

## API

| Метод | Путь | Назначение |
| --- | --- | --- |
| `GET` | `/health` | Проверка живости сервиса |
| `POST` | `/calculate` | Синхронный расчёт и сохранение отчёта |
| `POST` | `/calculate/async` | Поставить расчёт в очередь (ответ `202` + `job_id`) |
| `GET` | `/jobs`, `/jobs/{job_id}` | Список заданий и статус задания |
| `GET` | `/calc/{calc_id}` | Сохранённый отчёт по идентификатору |
| `GET` | `/calcs` | История расчётов |
| `GET` | `/aoi` | Список доступных участков AOI |
| `GET`, `POST` | `/coverage` | Покрытие источников для области или геометрии |
| `GET` | `/analytics/*` | Аналитика по сохранённым расчётам |

Формат запроса — `app/api/schemas/request.py`, ответа —
`app/api/schemas/report.py`; полное описание — в
[`docs/api_contract.md`](docs/api_contract.md). Период расчёта должен быть
непустым: `year_end > year_start`, иначе API вернёт ошибку `422`.

## Ограничения

- Поддержаны 4 именованных AOI: `RU_TVER_01`, `RU_VOLOGDA_02`,
  `RU_MORDOVIA_03`, `RU_MORDOVIA_04`. Произвольный полигон вне AOI
  рассчитывается через сетевой конвейер (в пределах покрытия источников).
- По умолчанию сеть выключена (`DOWNLOAD_ENABLED=0`,
  `CCI_LICENSE_ACCEPTED=0`): включайте осознанно и только при согласии с
  лицензией ESA CCI. Зеркала источников задаются переменными
  `CCI_URL_MIRRORS`, `GFC_URL_MIRRORS`, `MODIS_STAC_URLS`,
  `MODIS_SIGN_URLS`.
- Аутентификации по умолчанию нет — сервис рассчитан на доверенный контур.
  Для прода включите HTTP Basic (`API_AUTH_USER`/`API_AUTH_PASSWORD`) и/или
  закройте доступ прокси с TLS.
- При `R ≤ 0` расчёт даёт `Q = 0` (причина указывается в `status_reason`).
- Используются SQLite и один экземпляр приложения: горизонтальное
  масштабирование и конкурентная запись в БД не поддерживаются.

## Деплой на сервер

Пошаговая инструкция для VDS (Docker Compose, переменные окружения,
healthcheck, резервные копии и восстановление БД) — в
[`docs/deploy.md`](docs/deploy.md).
