import { useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import ReportView from '../components/ReportView';
import { Card, StatusBadge } from '../components/ui';
import { fetchReport } from '../lib/api';
import { fmtDateTime, shortId } from '../lib/format';
import { useAois } from '../lib/useAois';
import { history, reportFor } from '../mocks/reports';
import type { Report, Status } from '../types';

const DEMO_PREFIX = 'demo-';
const STATUSES: Status[] = ['ok', 'partial', 'failed'];

export default function ReportPage() {
  const { id = 'demo-partial' } = useParams();
  const isDemo = id.startsWith(DEMO_PREFIX);
  const { aois } = useAois();
  const row = history.find((item) => item.id === id);
  const initial: Status =
    id === 'demo-failed' ? 'failed' : id === 'demo-ok' ? 'ok' : row?.status ?? 'partial';

  const [override, setOverride] = useState<Status | null>(null);
  const [remote, setRemote] = useState<Report | null>(null);
  const [loading, setLoading] = useState(!isDemo);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setOverride(null);
  }, [id]);

  useEffect(() => {
    if (isDemo) {
      setRemote(null);
      setError(null);
      setLoading(false);
      return;
    }
    let alive = true;
    setLoading(true);
    setError(null);
    fetchReport(id)
      .then((report) => {
        if (alive) setRemote(report);
      })
      .catch((reason: unknown) => {
        if (alive) setError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [id, isDemo]);

  if (loading) {
    return (
      <div className="page">
        <div className="crumbs">
          <Link to="/">История расчётов</Link>
          <span>/</span>
          <span>{shortId(id)}</span>
        </div>
        <div className="page-head">
          <div>
            <h1 className="page-title">Расчёт</h1>
            <p className="page-sub">Загрузка отчёта из БД…</p>
          </div>
        </div>
        <Card>
          <div className="empty">
            <b>Загрузка отчёта</b>
            GET /calc/{shortId(id)}
          </div>
        </Card>
      </div>
    );
  }

  if (!isDemo && (error || !remote)) {
    return (
      <div className="page">
        <div className="crumbs">
          <Link to="/">История расчётов</Link>
          <span>/</span>
          <span>{shortId(id)}</span>
        </div>
        <div className="page-head">
          <div>
            <h1 className="page-title">Отчёт недоступен</h1>
            <p className="page-sub">{error ?? 'API вернул пустой ответ'}</p>
          </div>
        </div>
        <Card>
          <div className="empty">
            <b>Не удалось загрузить расчёт</b>
            Проверьте, что бэкенд запущен и calc_id существует.
            <div className="form-actions" style={{ justifyContent: 'center' }}>
              <Link className="btn ghost" to="/">← К истории</Link>
              <Link className="btn ghost" to="/calc/demo-partial">Демо-отчёт</Link>
            </div>
          </div>
        </Card>
      </div>
    );
  }

  const report: Report = isDemo
    ? { ...reportFor(override ?? initial), calc_id: id }
    : (remote as Report);
  const status = report.status;

  return (
    <div className="page">
      <div className="crumbs">
        <Link to="/">История расчётов</Link>
        <span>/</span>
        <span>{shortId(id)}</span>
      </div>

      <div className="page-head">
        <div>
          <h1 className="page-title">Расчёт потенциальных углеродных единиц</h1>
          <p className="page-sub">
            {fmtDateTime(report.dates.computed_at)} · {report.input.year_start}–{report.input.year_end} ·{' '}
            {report.input.aoi_ids.length} AOI · schema {report.schema_version}
          </p>
        </div>
        <div className="head-actions">
          {isDemo && (
            <div className="demo">
              <span>демо:</span>
              {STATUSES.map((item) => (
                <button
                  key={item}
                  type="button"
                  className={item === status ? 'on' : ''}
                  onClick={() => setOverride(item)}
                >
                  {item}
                </button>
              ))}
            </div>
          )}
          {!isDemo && <span className="pill neutral">из БД</span>}
          <StatusBadge status={status} />
        </div>
      </div>

      <ReportView report={report} aois={aois} />
    </div>
  );
}
