# Деплой на VDS через Docker

Инструкция для одного сервера с Docker Engine и плагином Docker Compose.
Приложение слушает `8000`, данные монтируются только для чтения, БД хранится
в отдельном томе.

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

## 2. Переменные окружения

| Переменная | Значение по умолчанию | Назначение |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:////app/var/app.db` | URL SQLAlchemy для SQLite внутри контейнера |

В `docker-compose.yml` значение уже задано. Если меняете путь, он должен
быть абсолютным внутри контейнера и указывать в записываемый том (`/app/var`
или другой смонтированный каталог). Секретов и внешних ключей приложению не
требуется. Файл `.env` в репозиторий не добавляйте: он исключён `.gitignore`.

## 3. Сборка и запуск

```bash
cd /opt/carbon-units
docker compose build
docker compose up -d
docker compose ps
```

При старте контейнер выполняет `alembic upgrade head`, затем запускает
`uvicorn` на `0.0.0.0:8000`. Схема БД создаётся в томе `var_data`
(внутри контейнера — `/app/var/app.db`).

Проверка API:

```bash
curl -fsS http://127.0.0.1:8000/health
# {"status":"ok"}
```

Логи и статус:

```bash
docker compose logs -f api
docker inspect --format '{{.State.Health.Status}}' "$(docker compose ps -q api)"
```

## 4. Healthcheck

В `docker-compose.yml` задан healthcheck на `GET /health`: интервал 30 с,
таймаут 5 с, 3 повтора, стартовое окно 20 с. Тот же healthcheck есть в
`Dockerfile`. Если healthcheck не проходит, смотрите `docker compose logs api`:
частые причины — занятый порт, ошибка миграции или недоступный каталог БД.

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

Миграции применяются автоматически при старте. Перед обновлением данных
сделайте бэкап БД и повторно запустите `scripts/provision_data.py`.

## 8. Ограничения эксплуатации

- Нет аутентификации: не публикуйте порт `8000` в интернет без reverse-proxy
  с TLS и ограничением доступа.
- Один экземпляр приложения и SQLite: конкурентная запись и горизонтальное
  масштабирование не поддерживаются.
- Внешняя загрузка данных не реализована: данные готовятся и проверяются
  вручную.
