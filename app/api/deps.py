"""Зависимости API: in-memory хранилище отчётов (срез S2).

Хранилище — обычный словарь в памяти процесса: оно нужно только для
каркаса и тестов, пока не подключены БД (срез S9/S10). После перезапуска
отчёты исчезают.

Ограничения: хранилище пригодно только для одного процесса/воркера — при
нескольких воркерах у каждого будет своя копия. Eviction (вытеснения) нет:
записи живут до перезапуска или явной очистки.
"""

from __future__ import annotations

from uuid import UUID

from app.api.schemas.report import Report

# Отчёты по calc_id; ключ — идентификатор расчёта.
_REPORTS: dict[UUID, Report] = {}


def save_report(report: Report) -> None:
    """Сохраняет отчёт по его ``calc_id``."""
    _REPORTS[report.calc_id] = report


def get_report(calc_id: UUID) -> Report | None:
    """Возвращает сохранённый отчёт или ``None``, если его нет."""
    return _REPORTS.get(calc_id)


def clear_reports() -> None:
    """Очищает хранилище (используется в тестах)."""
    _REPORTS.clear()
