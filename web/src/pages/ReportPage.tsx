import { useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import MapView from '../components/MapView';
import YearlyChart from '../components/YearlyChart';
import { Card, Empty, Kpi, Seg, StatusBadge } from '../components/ui';
import { fetchReport } from '../lib/api';
import { fmt, fmtDate, fmtDateTime, pct, shortHash, shortId } from '../lib/format';
import { useAois } from '../lib/useAois';
import { history, reportFor } from '../mocks/reports';
import type { Report, Status } from '../types';

const DEMO_PREFIX = 'demo-';
const STATUSES: Status[] = ['ok', 'partial', 'failed'];

// Необязательные поля контракта 1.2: при null/undefined показываем прочерк.
const dash = (value: number | null | undefined, digits = 1): string =>
  value === null || value === undefined || Number.isNaN(value) ? '—' : fmt(value, digits);

const dashPct = (value: number | null | undefined): string =>
  value === null || value === undefined || Number.isNaN(value) ? '—' : pct(value);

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
  const [chartMode, setChartMode] = useState<'stock' | 'emissions'>('stock');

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
  const features = report.changes_geojson.features;
  const warnings = report.warnings ?? [];
  const methodology = report.methodology ?? null;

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

      <div className={`banner ${status === 'failed' ? 'danger' : status === 'partial' ? 'warn' : 'ok'}`}>
        <div className="banner-icon">{status === 'ok' ? '✓' : '!'}</div>
        <div>
          <b>
            {status === 'failed'
              ? 'Расчёт не выполнен'
              : status === 'partial'
                ? 'Частичный результат'
                : 'Расчёт выполнен'}
          </b>
          <p>
            {report.status_reason ??
              (status === 'ok'
                ? `Данные полные: наблюдения CCI ${report.dates.history_start_year}–${report.dates.history_end_year}, единицы рассчитаны.`
                : status === 'partial'
                  ? 'Частичный результат: единицы рассчитаны по доступным данным.'
                  : 'Расчёт не выполнен; подробности не переданы.')}
          </p>
        </div>
      </div>

      {warnings.length > 0 && (
        <div className="banner warn">
          <div className="banner-icon">!</div>
          <div>
            <b>Предупреждения расчёта</b>
            <ul className="clean-list">
              {warnings.map((warning, index) => (
                <li key={`warning-${index}`}>{warning}</li>
              ))}
            </ul>
          </div>
        </div>
      )}

      <div className="kpis">
        <Kpi
          label="Площадь участка"
          value={`${fmt(report.input.area_ha, 1)} га`}
          hint={`${report.input.aoi_ids.length} AOI · ${report.input.year_start}–${report.input.year_end}`}
        />
        <Kpi
          label="Потенциальные единицы"
          value={fmt(report.units.potential_units)}
          hint="Q после вычетов"
          muted={report.units.potential_units === 0}
        />
        <Kpi
          label="Резерв"
          value={report.units.buffer_t_co2e === null ? 'н/д' : `${fmt(report.units.buffer_t_co2e)} т`}
          hint={report.units.buffer_t_co2e === null ? 'нет данных' : `${pct(report.params.buffer_share)} от R_adj`}
          muted={report.units.buffer_t_co2e === null}
        />
        <Kpi
          label="Результат R_adj"
          value={report.units.r_adj_t_co2e === null ? 'н/д' : `${fmt(report.units.r_adj_t_co2e)} т`}
          hint={report.units.r_adj_t_co2e === null ? 'нет данных' : 'после вычета неопределённости'}
          muted={report.units.r_adj_t_co2e === null}
        />
      </div>

      <div className="grid-2">
        <Card
          title="Динамика запаса углерода"
          subtitle={chartMode === 'stock' ? 'т C/га, взвешено по площади' : 'т CO₂-экв. по годам'}
          action={
            <Seg
              options={[
                { key: 'stock', label: 'Запас' },
                { key: 'emissions', label: 'Выбросы' },
              ]}
              value={chartMode}
              onChange={setChartMode}
            />
          }
        >
          <YearlyChart points={report.yearly.points} mode={chartMode} />
        </Card>

        <Card title="Параметры методики" subtitle="parameters.csv">
          <dl className="kv">
            <dt>CO₂ / C</dt>
            <dd>{report.params.c_to_co2.toFixed(3)}</dd>
            <dt>Порог неопределённости</dt>
            <dd>{pct(report.params.unc_threshold)}</dd>
            <dt>Резерв (BUF)</dt>
            <dd>{pct(report.params.buffer_share)}</dd>
            <dt>Доля к выпуску</dt>
            <dd>{pct(report.params.issue_share)}</dd>
            <dt>CF_AGB</dt>
            <dd>{report.params.cf_agb}</dd>
            <dt>LK (утечка)</dt>
            <dd>{fmt(report.params.lk, 1)}</dd>
            <dt>Цена, ₽ / ед.</dt>
            <dd>
              {fmt(report.params.price_low)} / {fmt(report.params.price_base)} /{' '}
              {fmt(report.params.price_high)}
            </dd>
          </dl>
          <div className="note">
            {report.uncertainty.label === 'нет данных' ? (
              'Диапазон E: нет данных — сценарная неопределённость не рассчитана.'
            ) : (
              <>
                Диапазон E: {fmt(report.uncertainty.lower)} … {fmt(report.uncertainty.upper)}{' '}
                {report.uncertainty.unit}
                <span className={`pill ${report.uncertainty.is_scenario ? 'warn' : 'neutral'} note-pill`}>
                  {report.uncertainty.label}
                </span>
              </>
            )}
          </div>
        </Card>
      </div>

      <div className="grid-2">
        <Card
          title="Технические величины"
          subtitle="контракт 1.2 · результат по формулам методики"
        >
          <dl className="kv">
            <dt>Удельные выбросы, т CO₂-экв./(га·год)</dt>
            <dd>{dash(report.units.e_t_co2e_ha_yr, 3)}</dd>
            <dt>ΔC всего, т C</dt>
            <dd>{dash(report.units.delta_c_tc_total)}</dd>
            <dt>ΔC на гектар, т C/га</dt>
            <dd>{dash(report.units.delta_c_tc_ha, 3)}</dd>
            <dt>Выбросы R, т CO₂-экв.</dt>
            <dd>{dash(report.units.r_t_co2e)}</dd>
            <dt>Поправка H, т CO₂-экв.</dt>
            <dd>{dash(report.units.h_t_co2e)}</dd>
            <dt>Отношение H / R</dt>
            <dd>{dashPct(report.units.h_over_r)}</dd>
            <dt>Доля неопределённости</dt>
            <dd>{dashPct(report.units.unc_share)}</dd>
          </dl>
          <div className="note">
            Стоимость единиц, ₽ (низкий / базовый / высокий): {dash(report.units.v_low_rub)} /{' '}
            {dash(report.units.v_base_rub)} / {dash(report.units.v_high_rub)}
            <span className="pill warn note-pill">сценарная оценка</span>
          </div>
        </Card>

        <Card title="Методика и оговорки" subtitle="не сертифицировано">
          <div className="note" style={{ marginTop: 0 }}>
            <b>Оценка сценарная и не является верифицированным отчётом.</b>
          </div>
          {methodology?.method && (
            <p className="hint" style={{ marginTop: 12 }}>
              <b>Метод:</b> {methodology.method}
            </p>
          )}
          {methodology && methodology.assumptions.length > 0 && (
            <div className="note">
              <b>Допущения</b>
              <ul className="clean-list">
                {methodology.assumptions.map((item, index) => (
                  <li key={`assumption-${index}`}>{item}</li>
                ))}
              </ul>
            </div>
          )}
          {methodology && methodology.limitations.length > 0 && (
            <div className="note">
              <b>Ограничения</b>
              <ul className="clean-list">
                {methodology.limitations.map((item, index) => (
                  <li key={`limitation-${index}`}>{item}</li>
                ))}
              </ul>
            </div>
          )}
          {methodology?.disclaimer && <div className="note">{methodology.disclaimer}</div>}
        </Card>
      </div>

      <div className="grid-2">
        <Card
          title="Участки расчёта"
          subtitle="геометрия запроса и AOI"
          action={<span className="muted">{report.input.aoi_ids.length} AOI</span>}
        >
          <MapView
            aois={aois}
            value={report.input.geometry ?? null}
            readOnly
            selectedIds={report.input.aoi_ids}
            changes={features}
          />
        </Card>

        <Card
          title="Запас по участкам"
          subtitle={`${report.stock.year} · пул ${report.stock.pool}${
            report.stock.total_tc == null ? '' : ` · всего ${fmt(report.stock.total_tc)} т C`
          }`}
        >
          {report.stock.by_aoi.length === 0 ? (
            <Empty
              title="Нет наблюдаемых данных"
              text="Запас по AOI не рассчитан: отсутствует ряд CCI."
            />
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>AOI</th>
                    <th className="num">Площадь, га</th>
                    <th className="num">Запас, т C/га</th>
                    <th className="num">Всего, т C</th>
                  </tr>
                </thead>
                <tbody>
                  {report.stock.by_aoi.map((aoi) => (
                    <tr key={aoi.aoi_id}>
                      <td>{aoi.aoi_id}</td>
                      <td className="num">{fmt(aoi.area_ha, 1)}</td>
                      <td className="num">{fmt(aoi.current_tc_ha, 3)}</td>
                      <td className="num">{fmt(aoi.total_tc)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <p className="hint" style={{ marginTop: 10 }}>
            Площадь с пригодными данными: {dash(report.stock.suitable_area_ha, 1)} га · доля:{' '}
            {dashPct(report.stock.suitable_data_share)}
          </p>
        </Card>
      </div>

      <Card
        title="Изменения покрова"
        subtitle="GFC · MODIS · Sentinel-2 · причина подтверждается только прямыми доказательствами"
      >
        {features.length === 0 ? (
          <Empty
            title="События не обнаружены"
            text="Для этого состояния данных нет: таблица изменений пуста."
          />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th className="num">Площадь, га</th>
                  <th>Период</th>
                  <th className="num">ΔC, т C</th>
                  <th className="num">Доля</th>
                  <th>Причина</th>
                  <th>Доказательства</th>
                </tr>
              </thead>
              <tbody>
                {features.map((feature, index) => (
                  <tr key={`change-${index}`}>
                    <td className="num">{fmt(feature.properties.area_ha, 1)}</td>
                    <td>
                      {fmtDate(feature.properties.date_min)} — {fmtDate(feature.properties.date_max)}
                    </td>
                    <td className="num">{fmt(feature.properties.delta_c_tc, 1)}</td>
                    <td className="num">{pct(feature.properties.share_of_total)}</td>
                    <td>
                      {feature.properties.cause_status === 'confirmed' ? (
                        <span className="pill ok">подтверждена</span>
                      ) : (
                        <span className="pill neutral">не установлена</span>
                      )}
                    </td>
                    <td className="cell-sub">{feature.properties.evidence.join(' · ')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <Card
        title="Провенанс и источники"
        subtitle={`schema ${report.schema_version} · расчёт ${fmtDateTime(report.dates.computed_at)}`}
      >
        <div className="prov">
          <div>
            {report.sources.map((source) => (
              <div className="source" key={source.name + source.sha256}>
                <div>
                  <div className="source-name">{source.name}</div>
                  <div className="source-meta">
                    {source.version} · {fmtDate(source.date)}
                  </div>
                </div>
                <div className="mono" title={source.sha256}>
                  {shortHash(source.sha256)}
                </div>
              </div>
            ))}
          </div>
          <dl className="kv">
            <dt>Исторический период</dt>
            <dd>
              {report.dates.history_start_year}–{report.dates.history_end_year}
            </dd>
            <dt>Горизонт сценария</dt>
            <dd>{report.dates.scenario_end_year}</dd>
            <dt>Точек в ряду</dt>
            <dd>{report.yearly.points.length}</dd>
            <dt>Накопленное ΔC</dt>
            <dd>{fmt(report.yearly.cumulative_delta_tc_ha, 3)} т C/га</dd>
            <dt>Накопленные выбросы</dt>
            <dd>{fmt(report.yearly.cumulative_emissions_t_co2e)}</dd>
          </dl>
        </div>
        <p className="hint" style={{ marginTop: 12 }}>
          Отрицательные значения выбросов означают поглощение углерода (рост запаса),
          положительные — эмиссии.
        </p>
      </Card>
    </div>
  );
}
