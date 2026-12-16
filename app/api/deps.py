"""Зависимости API: сессия SQLAlchemy для слоя персистентности (срез S10).

FastAPI-зависимость :func:`get_session` открывает сессию от фабрики по
умолчанию и коммитит её после успешной обработки запроса. В тестах
зависимость подменяется фабрикой поверх in-memory SQLite, поэтому боевая
БД (``var/app.db``) не создаётся.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Iterator
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.core import settings
from app.db.session import get_default_session_factory

# Имя cookie анонимной сессии и допустимый формат токена.
SESSION_COOKIE_NAME = "bu_session"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_PROCESS_SECRET = secrets.token_bytes(32)


def session_token_hash(token: str) -> str:
    """SHA-256 токена сессии: в БД хранится только хэш."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_session_token() -> str:
    """Случайный токен сессии (≥256 бит энтропии)."""
    return secrets.token_urlsafe(32)


def _secret() -> bytes:
    """Секрет подписи cookie: env или случайный секрет процесса."""
    raw = settings.session_secret()
    return raw.encode("utf-8") if raw else _PROCESS_SECRET


def _sign(token: str, expiry: int) -> str:
    """HMAC-подпись токена и срока действия."""
    payload = f"{token}.{expiry}".encode("utf-8")
    return hmac.new(_secret(), payload, hashlib.sha256).hexdigest()


def _encode_cookie(token: str, expiry: int) -> str:
    """Значение cookie: ``<token>.<expiry>.<signature>``."""
    return f"{token}.{expiry}.{_sign(token, expiry)}"


def _decode_cookie(value: str | None) -> str | None:
    """Проверенный токен из cookie или ``None`` (просрочен/подделан)."""
    if not value:
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return None
    token, expiry_text, signature = parts
    if not _TOKEN_RE.fullmatch(token):
        return None
    try:
        expiry = int(expiry_text)
    except ValueError:
        return None
    if expiry < int(time.time()):
        return None
    if not hmac.compare_digest(signature, _sign(token, expiry)):
        return None
    return token


def _hostname(value: str) -> str:
    """Hostname из URL или заголовка Host (без порта, в нижнем регистре)."""
    parsed = urlparse(value if "://" in value else f"//{value}")
    return (parsed.hostname or "").lower()


def get_session_hash(request: Request, response: Response) -> str:
    """Возвращает хэш анонимной сессии; при первом заходе выдаёт cookie.

    Cookie ``HttpOnly``/``SameSite=Lax`` (``Secure`` задаётся
    ``SESSION_COOKIE_SECURE=1`` для HTTPS), срок действия подписан сервером.
    Для POST с браузерным ``Origin`` сверяется hostname — защита от CSRF.
    """
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and _hostname(origin) != _hostname(request.headers.get("host", "")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="запрос с другого Origin отклонён",
            )

    token = _decode_cookie(request.cookies.get(SESSION_COOKIE_NAME))
    if token is None:
        token = _new_session_token()
        expiry = int(time.time()) + settings.session_ttl_seconds()
        response.set_cookie(
            SESSION_COOKIE_NAME,
            _encode_cookie(token, expiry),
            max_age=settings.session_ttl_seconds(),
            httponly=True,
            secure=settings.session_cookie_secure(),
            samesite="lax",
            path="/",
        )
    return session_token_hash(token)


def get_session() -> Iterator[Session]:
    """Сессия БД на время запроса: commit при успехе, rollback при ошибке."""
    session = get_default_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
