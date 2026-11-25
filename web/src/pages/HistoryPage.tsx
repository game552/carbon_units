import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Card, Empty, Kpi, StatusBadge } from '../components/ui';
import { fetchCalcs, isStatus, type CalcSummaryDto } from '../lib/api';
import { displayAoiId, fmt, fmtDate, plural, shortId } from '../lib/format';
import { history } from '../mocks/reports';
import type { Status } from '../types';

type Filter = 'all' | Status;
type Source = 'api' | 'mock';

const FILTERS: Array<{ key: Filter; label: string }> = [
  { key: 'all', label: 'Все' },
  { key: 'ok', label: 'Успешные' },
  { key: 'partial', label: 'Частичные' },
  { key: 'failed', label: 'С ошибкой' },
];

interface Row {
  id: string;
  status: Status;
  date: string;
  aois: string[];
  area: number;
  units: number;
  years: string;
}

const toRow = (item: CalcSummaryDto): Row => ({
  id: item.calc_id,
  status: isStatus(item.status) ? item.status : 'failed',
  date: item.created_at ?? new Date().toISOString(),
  aois: item.aoi_ids,
  area: item.area_ha ?? 0,
  units: item.potential_units,
  years: `${item.year_start ?? '—'}–${item.year_end ?? '—'}`,
});

export default function HistoryPage() {
  const navigate = useNavigate();
  const [filter, setFilter] = useState<Filter>('all');
  const [rows, setRows] = useState<Row[]>(history);
  const [total, setTotal] = useState<number | null>(null);
  const [source, setSource] = useState<Source>('mock');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    fetchCalcs()
      .then((data) => {
        if (!alive) return;
        setRows(data.items.map(toRow));
        // total — общее число записей в БД, а не длина текущей страницы.
        setTotal(data.total);
        setSource('api');
        setError(null);
      })
      .catch((reason: unknown) => {
        if (!alive) return;
        setError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const filtered = useMemo(
    () => (filter === 'all' ? rows : rows.filter((row) => row.status === filter)),
    [filter, rows],
  );

  const counts = useMemo(
    () => ({
      ok: rows.filter((row) => row.status === 'ok').length,
      partial: rows.filter((row) => row.status === 'partial').length,
      failed: rows.filter((row) => row.status === 'failed').length,
    }),
    [rows],
  );

  const totalUnits = rows.reduce((sum, row) => sum + row.units, 0);
  // При наличии ответа API показываем общее число записей (CalcList.total),
  // иначе — длину демо-набора.
  const recordsTotal = total ?? rows.length;

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1 className="page-title">История расчётов</h1>
          <p className="page-sub">
            {source === 'api'
              ? `Данные из SQLite · ${recordsTotal} ${plural(recordsTotal, ['запись', 'записи', 'записей'])}`
              : loading
                ? 'Загрузка из API…'
                : 'API недоступен — показаны демо-данные'}
          </p>
        </div>
        <button className="btn" type="button" onClick={() => navigate('/new')}>
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2">
            <path d="M12 5v14M5 12h14" strokeLinecap="round" />
          </svg>
          Новый расчёт
        </button>
      </div>

      <div className="kpis">
        <Kpi label="Всего расчётов" value={fmt(recordsTotal)} hint="в базе" />
        <Kpi label="Потенциальные единицы" value={fmt(totalUnits)} hint="сумма по сохранённым отчётам" />
        <Kpi label="Частичных" value={fmt(counts.partial)} hint="прогноз или неполные данные" />
        <Kpi label="С ошибкой" value={fmt(counts.failed)} hint="расчёт не выполнен" muted={counts.failed === 0} />
      </div>

      <Card
        title="Сохранённые отчёты"
        subtitle="GET /calcs · новые сверху"
        action={
          <div className="chips">
            {FILTERS.map((item) => (
              <button
                key={item.key}
                type="button"
                className={`chip${filter === item.key ? ' on' : ''}`}
                onClick={() => setFilter(item.key)}
              >
                {item.label}
              </button>
            ))}
          </div>
        }
      >
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Расчёт</th>
                <th>Дата</th>
                <th>Участки</th>
                <th className="num">Площадь, га</th>
                <th className="num">Единицы</th>
                <th>Статус</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {filtered.length === 0 && (
                <tr>
                  <td colSpan={7}>
                    <Empty
                      title="Ничего не найдено"
                      text={
                        rows.length === 0
                          ? 'В базе пока нет расчётов — создайте первый.'
                          : 'Измените фильтр по статусу.'
                      }
                    />
                  </td>
                </tr>
              )}
              {filtered.map((row) => (
                <tr key={row.id} className="row-link" onClick={() => navigate(`/calc/${row.id}`)}>
                  <td>
                    <div className="cell-main">{shortId(row.id)}</div>
                    <div className="cell-sub">{row.years}</div>
                  </td>
                  <td>{fmtDate(row.date)}</td>
                  <td>
                    <div className="cell-main">{row.aois.length} AOI</div>
                    <div className="cell-sub">{row.aois.map(displayAoiId).join(', ')}</div>
                  </td>
                  <td className="num">{fmt(row.area, 1)}</td>
                  <td className="num">{fmt(row.units)}</td>
                  <td><StatusBadge status={row.status} /></td>
                  <td className="num"><span className="go">→</span></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>

      <p className="footnote">
        {source === 'api'
          ? 'Источник: GET /calcs (SQLite: calc + нормализованные calc_*).'
          : `Демо-режим: API на :8000 недоступен${error ? ` (${error})` : ''}. Показаны фикстуры.`}
      </p>
    </div>
  );
}
