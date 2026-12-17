"""Общая очистка текстов причин: пути, подписанные URL и дедупликация.

Один модуль на весь сервис, чтобы маскирование не разъезжалось между
расчётным оркестратором и сетевым конвейером.
"""

from __future__ import annotations

import re
from typing import Sequence

# Абсолютные пути в текстах исключений: в отчёт попадает только имя файла.
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s;,'\"()]+")
_POSIX_PATH_RE = re.compile(r"(?<![:/\w])/(?:[^\s;,'\"()]+/)+[^\s;,'\"()]+")
# Подпись/SAS в query удалённого URL не должна попадать в отчёт.
_URL_QUERY_RE = re.compile(r"(?P<base>https?://[^\s\"'<>?]+)\?[^\s\"'<>]*")


def _basename(match: re.Match[str]) -> str:
    """Оставляет от абсолютного пути только имя файла.

    Путь разбирается вручную по обоим разделителям (``/`` и ``\\``),
    чтобы результат не зависел от ОС: на Linux ``Path`` не считает
    обратный слэш разделителем.
    """
    value = match.group(0).rstrip(".,:;")
    name = re.split(r"[\\/]", value)[-1]
    return name or value


def mask_query(text: str) -> str:
    """Маскирует query у http(s)-URL: ``?...`` → ``?…`` (без SAS/подписи)."""
    return _URL_QUERY_RE.sub(r"\g<base>?…", text)


def short_reason(text: str) -> str:
    """Убирает абсолютные пути и подписанные query из причины статуса.

    Полный текст исключения пишется в лог; в отчёте путь и SAS-параметры
    раскрывать незачем и небезопасно.
    """
    shortened = _WINDOWS_PATH_RE.sub(_basename, str(text))
    shortened = _POSIX_PATH_RE.sub(_basename, shortened)
    return mask_query(shortened)


def dedupe(values: Sequence[str]) -> list[str]:
    """Стабильная дедупликация строк с сохранением порядка."""
    return list(dict.fromkeys(value for value in values if value))


__all__ = ["dedupe", "mask_query", "short_reason"]
