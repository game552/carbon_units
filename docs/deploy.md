# Деплой на VDS через Docker

Инструкция для одного сервера с Docker Engine и плагином Docker Compose.
Поднимаются три сервиса: `api` (FastAPI) на порту `8000`, `web` (nginx
со собранным SPA) на порту `8080` и `backup` (периодический бэкап SQLite).
Данные монтируются только для чтения, БД хранится в отдельном томе.

Порты и адрес биндинга настраиваются переменными окружения `API_PORT`,
`WEB_PORT`, `BIND_ADDR` (по умолчанию `8000`, `8080`, `127.0.0.1`).

Схема запросов:

- браузер → `http://<host>:8080/` — статика SPA из nginx;
- браузер → `http://<host>:8080/api/...` — nginx проксирует на `api:8000`,
  срезая префикс `/api` (`/api/health` → `GET /health` у FastAPI);
- `http://<host>:8000/...` — прямой доступ к API (для диагностики).

## 1. Подготовка каталога и данных

Разместите репозиторий на сервере, например в `/opt/carbon-units`:

```bash
sudo mkdir -p /opt/carbon-units
sudo chown "$USER":"$USER" /opt/carbon-units
git clone https://github.com/game552/carbon_units.git /opt/carbon-units
cd /opt/carbon-units
```

Каталог `app/data` в git не входит. Скопируйте его на сервер целиком
(например, `rsync -a app/data/ user@vds:/opt/carbon-units/app/data/`).
Структура должна сохраниться: `methodology/`, `file_catalog.csv`,
`areas.geojson`, каталоги AOI с растрами.

Для импорта справочников в БД обязательны `areas.csv` (участки с
реквизитами), `areas.geojson` (полигоны), `sources.csv` (источники и
условия распространения), `file_catalog.csv` и
`methodology/parameters.csv`, `methodology/baseline.csv`: без любого из них
импорт завершится ошибкой. Для анализа изменений дополнительно нужны
`scenes.csv` (снимки Sentinel-2) и `events.csv` (события изменений).

Проверка провенанса (наличие, размер, SHA-256). Локально:

```bash
.venv/Scripts/python.exe scripts/provision_data.py
```

Или в контейнере с теми же томами, что и у сервиса:

```bash
docker compose run --rm api python scripts/provision_data.py
```

Скрипт только читает данные и не скачивает файлы. Ненулевой код выхода
означает расхождение с `file_catalog.csv`.

Данные должны быть на месте **до** `docker compose up -d`: `api` монтирует
`./app/data` read-only, а каталог `app/data` в образ не копируется.

## 2. Переменные окружения

Compose читает переменные из файла `.env` в корне репозитория (рядом с
`docker-compose.yml`) или из окружения оболочки. Шаблон — `.env.example`:

```bash
cp .env.example .env
```

| Переменная | Значение по умолчанию | Назначение |
| --- | --- | --- |
| `BIND_ADDR` | `127.0.0.1` | Адрес биндинга опубликованных портов на хосте |
| `API_PORT` | `8000` | Порт прямого доступа к API на хосте |
| `WEB_PORT` | `8080` | Порт SPA/прокси nginx на хосте |
| `DATABASE_URL` | `sqlite:////app/var/app.db` | URL SQLAlchemy для SQLite внутри контейнера |
| `AUTO_SEED_REFERENCE` | `1` | Авто-импорт справочников на старте; `0` отключает |
| `DOWNLOAD_ENABLED` | `0` | Сетевые источники; включайте явно |
| `CCI_LICENSE_ACCEPTED` | `0` | Принятие лицензии ESA CCI Biomass |
| `CCI_URL_MIRRORS` | — | Зеркала URL CCI через запятую (резерв) |
| `GFC_URL_MIRRORS` | — | Зеркала URL GFC через запятую (резерв) |
| `MODIS_STAC_URLS` | — | Конечные точки STAC MODIS через запятую |
| `MODIS_SIGN_URLS` | — | Конечные точки подписи MODIS через запятую |
| `CCI_PROVIDER_ORDER` | `ceda,custom` | Порядок агрегаторов CCI |
| `GFC_PROVIDER_ORDER` | `gcs,custom` | Порядок агрегаторов GFC |
| `MODIS_PROVIDER_ORDER` | `planetary_computer,custom,constructed` | Порядок агрегаторов MODIS |
| `JOB_WORKER_ENABLED` | `1` | In-process воркер `POST /calculate/async` |
| `JOB_POLL_SECONDS` | `5` | Пауза опроса очереди заданий |
| `JOB_SHUTDOWN_TIMEOUT` | `30` | Ожидание остановки воркера при завершении, секунды |
| `HISTORY_RETENTION_DAYS` | `30` | Глубина хранения истории, дни (`0` — retention выключен) |
| `SESSION_TTL_SECONDS` | `86400` | Время жизни анонимной сессии, секунды |
| `SESSION_COOKIE_SECURE` | `0` | `1` — cookie только по HTTPS (включите в проде) |
| `SESSION_SECRET` | — | Секрет подписи cookie; пусто — генерируется в `var/session_secret`; для прода задайте длинную случайную строку |
| `API_AUTH_USER` | — | Пользователь HTTP Basic аутентификации API; пусто — аутентификация выключена |
| `API_AUTH_PASSWORD` | — | Пароль HTTP Basic аутентификации API |
| `MAX_CONCURRENT_SYNC_CALCULATIONS` | `2` | Предел одновременных синхронных `POST /calculate` (лишние — `429`) |
| `MAX_QUEUED_JOBS` | `50` | Глобальный лимит активных async-заданий |
| `MAX_QUEUED_JOBS_PER_SESSION` | `5` | Лимит активных async-заданий на сессию |
| `BACKUP_INTERVAL_SECONDS` | `86400` | Интервал фонового бэкапа в сервисе `backup` |
| `BACKUP_KEEP_DAYS` | `14` | Сколько дней хранить копии `var/backups/app-*.db` |
| `DOWNLOAD_TIMEOUT` | `60` | Таймаут HTTP/TIFF-запросов, секунды |
| `DOWNLOAD_MAX_ATTEMPTS` | `3` | Число попыток открыть/прочитать удалённый растр при 5xx/сетевых сбоях |
| `DOWNLOAD_RETRY_DELAY` | `1` | Базовая пауза перед повтором загрузки, секунды (backoff экспоненциальный) |
| `DOWNLOAD_PARALLELISM` | `3` | Число потоков параллельной загрузки лет CCI (`1` — последовательно) |
| `REQUESTS_DIR` | `/app/var/requests` | Каталог материализованных окон сетевых запросов внутри контейнера |
| `REMOTE_CACHE_TTL_DAYS` | `14` | Срок хранения кэша окон запросов, дни |
| `REMOTE_MAX_AREA_HA` | `20000` | Лимит площади одной части «остатка» для sync, га |
| `REMOTE_MAX_PARTS` | `4` | Лимит числа частей «остатка» для sync |
| `REMOTE_MAX_TILES` | `64` | Лимит тайлов на продукт для sync |
| `REMOTE_MAX_AREA_HA_ASYNC` | `200000` | Лимит площади части для async |
| `REMOTE_MAX_PARTS_ASYNC` | `16` | Лимит числа частей для async |
| `REMOTE_MAX_TILES_ASYNC` | `256` | Лимит тайлов на продукт для async |

По умолчанию оба порта публикуются только на loopback (`127.0.0.1`): снаружи
сервисы недоступны, пока не задан `BIND_ADDR=0.0.0.0`. Публиковать порты в
интернет без reverse-proxy с TLS не рекомендуется. Лучше оставить биндинг на
loopback и проксировать nginx/Caddy снаружи.

`DATABASE_URL` задан прямо в `docker-compose.yml`. Если меняете путь, он должен
быть абсолютным внутри контейнера и указывать в записываемый том (`/app/var`
или другой смонтированный каталог). Внешних ключей источников приложению не
требуется; для прода задайте `SESSION_SECRET`, а при необходимости доступа —
`API_AUTH_USER`/`API_AUTH_PASSWORD`. Файл `.env` в git не попадает (исключён
`.gitignore`), в репозитории лежит только `.env.example`.

## 3. Сборка и запуск

```bash
cd /opt/carbon-units
docker compose build
docker compose up -d
docker compose ps
```

Собираются два образа: `api` — из корня репозитория (`Dockerfile`),
`web` — из `web/` (`web/Dockerfile`, multi-stage: `node:24-alpine` собирает
SPA, `nginx:alpine` её отдаёт). Сервис `web` стартует после успешного
healthcheck `api`, потому что проксирует запросы на `api:8000`. В прокси
`/api/` (`web/nginx.conf`) таймауты чтения/записи — 900 с (под дедлайн 15 минут
ожидания фоновых заданий в SPA); синхронный `/calculate` ограничен по
параллелизму, а сетевой расчёт вне AOI требует async.

Проверить итоговую конфигурацию без запуска (раскрытые значения переменных,
порты, тома):

```bash
docker compose config
```

При старте `api` выполняет `alembic upgrade head`, затем запускает
`uvicorn` на `0.0.0.0:8000`. Схема БД создаётся в каталоге `./var`
рядом с `docker-compose.yml` (внутри контейнера — `/app/var/app.db`).
На Linux перед первым запуском создайте каталог с правами uid контейнера:
`mkdir -p var && sudo chown -R 1000:1000 var`.

### Справочники: авто-сидинг и ручной импорт

После миграций приложение в lifespan проверяет полноту справочников
(`aoi` с геометрией, `baseline`, `parameters`) и, если они неполны,
идемпотентно импортирует их из смонтированного `app/data`:
`aoi`, `sources`, `parameters`, `baseline`, `catalog`, `reference_import`.
Авто-сидинг:

- работает только на старте приложения (не на каждый запрос);
- не роняет сервис: сбой загрузки логируется, API продолжает работать
  (расчёты без справочников вернут валидный `failed`-отчёт);
- отключается `AUTO_SEED_REFERENCE=0` в окружении контейнера.

Ручной импорт/проверка (сервис при этом можно не останавливать):

```bash
docker compose exec api python scripts/load_reference_data.py --check
docker compose exec api python scripts/load_reference_data.py
docker compose exec api python scripts/load_reference_data.py --force --prune
```

`--check` возвращает `0`, если справочники полны, и `1`, если нет; код `2` —
ошибка (нет файлов/БД). `--force` переимпортирует данные даже при свежем
журнале, `--prune` удаляет строки, которых нет в CSV.

### Retention истории

`HISTORY_RETENTION_DAYS` задаёт глубину хранения истории в днях. При старте
`api` (после авто-сидинга, до воркера) удаляются завершённые задания
(`ok`/`failed`) и расчёты старше этого срока; задания `queued`/`running` не
трогаются, дочерние `calc_*` удаляются каскадом. По умолчанию `30` дней
(`0` полностью выключает retention). Операция best-effort: сбой логируется
и не мешает старту.

Ручной запуск (сначала без `--apply` — только подсчёт):

```bash
docker compose exec api python scripts/prune_history.py --days 90
docker compose exec api python scripts/prune_history.py --days 90 --apply
```

Скрипт не создаёт таблицы: если схема не применена, он просит выполнить
`alembic upgrade head` и завершается с кодом `2`.

### Остановка воркера заданий

При остановке `api` воркер ждёт завершения текущего задания не дольше
`JOB_SHUTDOWN_TIMEOUT`. Незавершённое задание помечается `failed`
(«остановка сервиса»), а не возвращается в очередь, чтобы не выполниться
повторно. Зависшие `running`-задания после аварийного завершения
возвращаются в очередь при следующем старте.

### Миграции 0002–0006 на существующем томе

`0002_calc_normalization` переименовывает `calc_results` → `calc`,
нормализует сохранённые отчёты в дочерние `calc_*`-таблицы и расширяет
справочники. `0003_data_fragments` добавляет таблицу `data_fragment` с
уникальным ключом `(source_id, tile_key, role, request_hash)` — журнал
провенанса скачанных фрагментов растров (source_id ссылается на `sources`).
`0004_jobs` добавляет таблицу `job` для async-заданий. `0005_drop_cache_manifest`
удаляет устаревшую таблицу `cache_manifest` (модель `CacheManifest` больше не
используется; `downgrade` создаёт только пустую таблицу). `0006_sessions`
добавляет `session_hash` в `calc` и `job` для изоляции анонимных сессий. Миграции применяются
автоматически при старте нового образа на существующем каталоге `./var`
(контейнер выполняет `alembic upgrade head`). Перед обновлением обязательно
сделайте бэкап (см. раздел 6): миграции переписывают схему, а downgrade
восстанавливает только схему предыдущей ревизии.

Проверки после обновления:

```bash
docker compose exec api alembic current          # ожидается 0006 (head)
docker compose exec api python scripts/load_reference_data.py --check
docker compose logs --tail=100 api               # миграция, сидинг, нет ошибок
# число расчётов, дочерних строк и фрагментов (пример для sqlite3 внутри контейнера)
docker compose exec api python - <<'PY'
import sqlite3
c = sqlite3.connect("/app/var/app.db")
tables = (
    "calc",
    "calc_stock",
    "calc_yearly",
    "calc_change",
    "calc_units",
    "data_fragment",
)
for table in tables:
    print(table, c.execute(f"select count(*) from {table}").fetchone()[0])
PY
```

Таблица `data_fragment` создаётся пустой: строки появляются по мере
материализации фрагментов (E1/E2). Проверить её схему можно так:

```bash
docker compose exec api python - <<'PY'
import sqlite3
c = sqlite3.connect("/app/var/app.db")
print(c.execute("select sql from sqlite_master where name='data_fragment'").fetchone()[0])
PY
```

Аналитика после старта: `curl -fsS http://127.0.0.1:8000/analytics/summary`
(на пустой БД — нули, без ошибки).

Проверка API напрямую:

```bash
curl -fsS http://127.0.0.1:8000/health
# {"status":"ok"}
```

Проверка через web (то, чем пользуется браузер):

```bash
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/
# 200 — отдаётся index.html SPA
curl -fsS http://127.0.0.1:8080/api/health
# {"status":"ok"} — nginx срезал /api и проксировал на api:8000/health
```

Логи и статус:

```bash
docker compose logs -f api web
docker inspect --format '{{.State.Health.Status}}' "$(docker compose ps -q api)"
docker inspect --format '{{.State.Health.Status}}' "$(docker compose ps -q web)"
```

Сервисы используют драйвер логирования `json-file` с ротацией:
`max-size: 10m`, `max-file: 3` (не более ~30 МБ логов на сервис). Для `api`
задан `stop_grace_period: 45s`, чтобы uvicorn и воркер успели завершить
активные запросы/задания при `docker compose stop`/пересоздании контейнера.

## 4. Healthcheck

- `api`: `GET /health` внутри контейнера, интервал 30 с, таймаут 5 с,
  3 повтора, стартовое окно 20 с. Тот же healthcheck есть в `Dockerfile`.
- `web`: `GET /healthz` — статический ответ 200 из nginx (не зависит от API),
  интервал 30 с, таймаут 5 с, 3 повтора, стартовое окно 10 с.

Если healthcheck `api` не проходит, смотрите `docker compose logs api`:
частые причины — занятый порт, ошибка миграции или недоступный каталог БД.
Если `web` отвечает 502 на `/api/...`, проверьте, что контейнер `api`
в статусе `healthy` (`docker compose ps`).

## 5. Что смонтировано read-only

- `./app/data` → `/app/app/data` с флагом **`:ro`**. Контейнер не может
  изменить или удалить исходные данные; скрипт провижна тоже только читает.
- `./var` → `/app/var` — **запись**, здесь лежат `app.db`, кэш запросов и
  бэкапы. Каталог находится рядом с `docker-compose.yml`; на Linux владелец
  должен быть `1000:1000` (`mkdir -p var && sudo chown -R 1000:1000 var`).

При необходимости дополнительно запретите запись на хосте:
`chmod -R a-w /opt/carbon-units/app/data` (верните права перед обновлением
данных).

## 6. Бэкап и восстановление `var/app.db`

`docker compose up -d` запускает сервис `backup`: он раз в
`BACKUP_INTERVAL_SECONDS` (по умолчанию сутки) делает копию через SQLite
Backup API, проверяет `PRAGMA integrity_check` и чистит копии старше
`BACKUP_KEEP_DAYS` (14). Скрипт можно запускать и вручную:

```bash
# вручную (копии лягут в ./var/backups рядом с docker-compose.yml)
docker compose exec -T api python scripts/backup_db.py \
  --out-dir /app/var/backups --keep-days 14

# проверить существующую копию (integrity_check + ключевые таблицы)
docker compose exec -T api python scripts/backup_db.py \
  --verify-backup /app/var/backups/app-YYYYMMDD-HHMMSS.db
```

Копии в `./var/backups` лежат на том же диске и не защищают от потери
сервера — периодически забирайте их во внешнее хранилище.

Восстановление (останавливайте и `api`, и `backup`, иначе фоновый цикл может
писать в БД во время замены):

```bash
docker compose stop api backup
docker compose run --rm --no-deps api python scripts/restore_db.py \
  --backup /app/var/backups/app-YYYYMMDD-HHMMSS.db
docker compose start api backup
```

`restore_db.py` проверяет копию, атомарно заменяет `/app/var/app.db`,
удаляет старые `app.db-wal`/`app.db-shm` и повторно проверяет результат.
Для замены существующей БД обязательно остановите `api` и `backup` и передайте
`--force --stop-services-confirmed`; при занятой БД скрипт откажется работать.
После восстановления проверьте API:

```bash
docker compose exec -T api python scripts/backup_db.py --verify-backup /app/var/app.db
docker compose ps
curl -fsS http://127.0.0.1:8000/health
```

## 7. Обновление версии

```bash
cd /opt/carbon-units
git pull
docker compose build
docker compose up -d
```

Миграции применяются автоматически при старте. Пересборка затрагивает оба
образа: `api` и `web` (фронтенд собирается внутри `web/Dockerfile`, локальный
`node_modules` на сервере не нужен). Перед обновлением данных сделайте бэкап
БД и повторно запустите `scripts/provision_data.py`.

`api` доступен из контейнера `web` по DNS-имени `api:8000`. nginx разрешает
это имя один раз при старте, поэтому если контейнер `api` был пересоздан
(новый IP), перезапустите прокси:

```bash
docker compose up -d --force-recreate web
```

## 8. Публикация в интернет и безопасность

- Наружу публикуйте только reverse-proxy с TLS (Caddy/nginx/Traefik).
  Порты `api:8000` и `web:8080` оставляйте на `127.0.0.1`/внутри Docker-сети;
  `BIND_ADDR=0.0.0.0` для `api` не нужен.
- В приложении есть опциональная HTTP Basic аутентификация: задайте
  `API_AUTH_USER`/`API_AUTH_PASSWORD` — все маршруты кроме `/health` требуют
  логин/пароль (nginx проксирует заголовок Authorization). Без этих переменных
  любой посетитель может получить анонимную `HttpOnly` cookie-сессию и
  запускать расчёты, поэтому для прода дополнительно закройте `/api` и SPA на
  прокси (VPN/Tailscale, OAuth) и включите `SESSION_COOKIE_SECURE=1` за HTTPS.
- Синхронный `POST /calculate` ограничен `MAX_CONCURRENT_SYNC_CALCULATIONS`
  (лишние получают `429`), а расчёт вне AOI с включённой сетью (`aoi_ids` не
  задан и `DOWNLOAD_ENABLED=1`) требует `/calculate/async`.
- Мониторинг состояния (диск, размер `var/requests`, failed-задания):
  `python scripts/check_runtime.py --min-free-mb 200 --max-failed-jobs 20`
  (лимит записей при обходе кэша — `--max-requests-entries`, по умолчанию 5000;
  его превышение считается проблемой); можно запускать по cron или из
  внешнего мониторинга.
- `web/nginx.conf` уже закрывает `/api/docs`, `/api/redoc` и
  `/api/openapi.json` (404), ограничивает методы API `GET/POST` и добавляет
  базовые заголовки безопасности. HSTS имеет смысл только при терминации TLS
  на этом nginx или внешнем прокси.
- `.env` не коммитится (`.gitignore`), в git лежит только `.env.example`.
  `CCI_LICENSE_ACCEPTED=1` включайте только при осознанном согласии с
  лицензией ESA CCI; `DOWNLOAD_ENABLED` по умолчанию `0`.
- Задайте `SESSION_SECRET` длинной случайной строкой: без него секрет
  генерируется и сохраняется в `var/session_secret` (переживает рестарт
  одного экземпляра, но лежит рядом с БД — для ротации и нескольких
  экземпляров задайте env). Cookie продлевается при каждом использовании.
  Старые записи без `session_hash` после обновления скрыты от анонимных
  сессий. Лимиты очереди — `MAX_QUEUED_JOBS` и
  `MAX_QUEUED_JOBS_PER_SESSION`.
- Отчёты содержат входную геометрию, координаты событий и провенанс — решите,
  можно ли показывать их внешним пользователям, и не открывайте историю без
  авторизации.
- Следите за диском: `var/app.db`, `var/requests`, `var/backups` и логи.
  Устаревшие `var/requests` чистятся при старте API и при удалённых частях
  (`REMOTE_CACHE_TTL_DAYS`), но при публичном доступе добавьте мониторинг:
  `docker compose exec api sh -lc 'df -h /app/var; du -sh /app/var/app.db /app/var/requests /app/var/backups'`.

## 9. Ограничения эксплуатации

- Один экземпляр приложения и SQLite: конкурентная запись и горизонтальное
  масштабирование не поддерживаются.
- Подложка карты грузится из Esri World Imagery (`server.arcgisonline.com`):
  браузеру пользователя нужен доступ в интернет к этому CDN, иначе карта
  останется без тайлов (полигоны и расчёт работают).
- Внешняя загрузка данных выключена по умолчанию; включайте её осознанно
  (`DOWNLOAD_ENABLED=1`, `CCI_LICENSE_ACCEPTED=1`) после проверки лимитов и
  квот.
