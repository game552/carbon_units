"""Зависимости API: сессия SQLAlchemy для слоя персистентности (срез S10).

FastAPI-зависимость :func:`get_session` открывает сессию от фабрики по
умолчанию и коммитит её после успешной обработки запроса. В тестах
зависимость подменяется фабрикой поверх in-memory SQLite, поэтому боевая
БД (``var/app.db``) не создаётся.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterator
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.core import settings
from app.db.session import get_default_session_factory

# Имя cookie анонимной сессии и допустимый формат токена.
SESSION_COOKIE_NAME = "bu_session"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def session_token_hash(token: str) -> str:
    """SHA-256 токена сессии: в БД хранится только хэш."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_session_token() -> str:
    """Случайный токен сессии (≥256 бит энтропии)."""
    return secrets.token_urlsafe(32)


def get_session_hash(request: Request, response: Response) -> str:
    """Возвращает хэш анонимной сессии; при первом заходе выдаёт cookie.

    Cookie ``HttpOnly``/``SameSite=Lax`` (``Secure`` задаётся
    ``SESSION_COOKIE_SECURE=1`` для HTTPS). Для POST с браузерным ``Origin``
    сверяется хост — простая защита от CSRF.
    """
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="запрос с другого Origin отклонён",
            )

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token or not _TOKEN_RE.fullmatch(token):
        token = _new_session_token()
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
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
