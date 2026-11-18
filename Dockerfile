# syntax=docker/dockerfile:1.7
# Образ API проекта. Python 3.14 выбран потому, что проект и зафиксированные
# в requirements.txt версии проверены на 3.14 (локальный .venv — 3.14.5).
# Тег python:3.14-slim — ближайший официальный slim-образ для этой версии.
FROM python:3.14-slim

# Не писать .pyc, не буферизовать stdout, не кешировать wheel'ы в образе.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Rasterio/pyproj/shapely ставятся из manylinux-wheel'ов и несут GDAL/PROJ/GEOS
# внутри; из системных пакетов нужен только libgomp1 (OpenMP для numpy/rasterio).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Зависимости отдельным слоем: меняются реже исходников.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Непривилегированный пользователь и записываемый каталог БД.
RUN groupadd --system app \
    && useradd --system --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /app/var \
    && touch /app/var/.keep \
    && chown -R app:app /app/var

# Код и миграции. app/data в образ не копируется: данные монтируются
# в docker-compose.yml только для чтения.
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts

USER app

EXPOSE 8000

# Миграции при старте + uvicorn. exec важен: uvicorn получает сигналы Docker.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.api.main:app --host 0.0.0.0 --port 8000"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).read()"
