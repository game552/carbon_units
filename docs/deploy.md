# Деплой на VDS через Docker

Инструкция для одного сервера с Docker Engine и плагином Docker Compose.
Поднимаются два сервиса: `api` (FastAPI) на порту `8000` и `web` (nginx
со собранным SPA) на порту `8080`. Данные монтируются только для чтения,
БД хранится в отдельном томе.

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
git clone <URL-репозитория> /opt/carbon-units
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
| `HISTORY_RETENTION_DAYS` | `0` | Глубина хранения истории, дни (`0` — retention выключен) |
| `REMOTE_MAX_AREA_HA_ASYNC` | `2000000` | Лимит площади части для async |
| `REMOTE_MAX_PARTS_ASYNC` | `16` | Лимит числа частей для async |
| `REMOTE_MAX_TILES_ASYNC` | `256` | Лимит тайлов на продукт для async |
| `REMOTE_MAX_TILES` | `64` | Лимит тайлов на продукт для sync |

По умолчанию оба порта публикуются только на loopback (`127.0.0.1`): снаружи
сервисы недоступны, пока не задан `BIND_ADDR=0.0.0.0`. Публиковать порты в
интернет без reverse-proxy с TLS не рекомендуется. Лучше оставить биндинг на
loopback и проксировать nginx/Caddy снаружи.

`DATABASE_URL` задан прямо в `docker-compose.yml`. Если меняете путь, он должен
быть абсолютным внутри контейнера и указывать в записываемый том (`/app/var`
или другой смонтированный каталог). Секретов и внешних ключей приложению не
требуется. Файл `.env` в git не попадает (исключён `.gitignore`), в репозитории
лежит только `.env.example`.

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
`/api/` (`web/nginx.conf`) таймауты чтения/записи — 300 с: расчёт по
произвольной территории с сетевыми источниками может идти несколько минут.

Проверить итоговую конфигурацию без запуска (раскрытые значения переменных,
порты, тома):

```bash
docker compose config
```

При старте `api` выполняет `alembic upgrade head`, затем запускает
`uvicorn` на `0.0.0.0:8000`. Схема БД создаётся в томе `var_data`
(внутри контейнера — `/app/var/app.db`).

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
трогаются, дочерние `calc_*` удаляются каскадом. По умолчанию `0` — удаление
выключено. Операция best-effort: сбой логируется и не мешает старту.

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

### Миграции 0002–0005 на существующем томе

`0002_calc_normalization` переименовывает `calc_results` → `calc`,
нормализует сохранённые отчёты в дочерние `calc_*`-таблицы и расширяет
справочники. `0003_data_fragments` добавляет таблицу `data_fragment` с
уникальным ключом `(source_id, tile_key, role, request_hash)` — журнал
провенанса скачанных фрагментов растров (source_id ссылается на `sources`).
`0004_jobs` добавляет таблицу `job` для async-заданий. `0005_drop_cache_manifest`
удаляет устаревшую таблицу `cache_manifest` (модель `CacheManifest` больше не
используется; `downgrade` создаёт только пустую таблицу). Миграции применяются
автоматически при старте нового образа на существующем томе `var_data`
(контейнер выполняет `alembic upgrade head`). Перед обновлением обязательно
сделайте бэкап (см. раздел 6): миграции переписывают схему, а downgrade
восстанавливает только схему предыдущей ревизии.

Проверки после обновления:

```bash
docker compose exec api alembic current          # ожидается 0005 (head)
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

Оба сервиса используют драйвер логирования `json-file` с ротацией:
`max-size: 10m`, `max-file: 3` (не более ~30 МБ логов на сервис). Для `api`
задан `stop_grace_period: 20s`, чтобы uvicorn успел завершить активные запросы
при `docker compose stop`/пересоздании контейнера.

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
- `var_data` → `/app/var` — **запись**, здесь лежит `app.db` и служебные
  файлы. Это named volume, а не bind-mount, чтобы права непривилегированного
  пользователя сохранялись между пересозданиями контейнера.

При необходимости дополнительно запретите запись на хосте:
`chmod -R a-w /opt/carbon-units/app/data` (верните права перед обновлением
данных).

## 6. Бэкап и восстановление `var/app.db`

Бэкап на работающем сервисе через SQLite Backup API (консистентная копия):

```bash
mkdir -p backups
docker compose exec -T api python - <<'PY'
import sqlite3

src = sqlite3.connect("/app/var/app.db")
dst = sqlite3.connect("/app/var/app.db.backup")
src.backup(dst)
dst.close()
src.close()
PY
docker compose cp api:/app/var/app.db.backup "./backups/app-$(date +%F).db"
docker compose exec -T api rm -f /app/var/app.db.backup
```

Храните бэкапы вне сервера и настройте ротацию (например, cron + удаление
копий старше 30 дней).

Восстановление:

```bash
docker compose stop api
docker compose cp ./backups/app-YYYY-MM-DD.db api:/app/var/app.db
docker compose start api
```

После восстановления проверьте `docker compose ps` и `/health`.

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

## 8. Ограничения эксплуатации

- Нет аутентификации: не публикуйте порты `8000` и `8080` в интернет без
  reverse-proxy с TLS и ограничением доступа. По умолчанию compose биндит их
  на `127.0.0.1`; `BIND_ADDR=0.0.0.0` открывает порты наружу — включайте
  осознанно.
- Один экземпляр приложения и SQLite: конкурентная запись и горизонтальное
  масштабирование не поддерживаются.
- Подложка карты грузится с внешнего CDN (OpenFreeMap, стиль `liberty`):
  браузеру пользователя нужен доступ в интернет к `tiles.openfreemap.org`,
  иначе карта останется без тайлов (полигоны и расчёт работают).
- Внешняя загрузка данных не реализована: данные готовятся и проверяются
  вручную.
