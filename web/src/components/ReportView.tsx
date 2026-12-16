import { useState } from 'react';
import MapView from './MapView';
import YearlyChart from './YearlyChart';
import { Card, Empty, Kpi, Seg } from './ui';
import { displayAoiId, fmt, fmtDate, fmtDateTime, pct, shortHash } from '../lib/format';
import type { AoiFeature, Report } from '../types';

// Необязательные поля контракта 1.2: при null/undefined показываем прочерк.
const dash = (value: number | null | undefined, digits = 1): string =>
  value === null || value === undefined || Number.isNaN(value) ? '—' : fmt(value, digits);

const dashPct = (value: number | null | undefined): string =>
  value === null || value === undefined || Number.isNaN(value) ? '—' : pct(value);

/**
 * Тело отчёта без обвязки страницы (хлебные крошки, заголовок, демо-переключатели).
 * Используется и на `/calc/:id`, и в inline-панели `/new` после расчёта.
 */
export default function ReportView({
  report,
  aois,
  showMap = true,
}: {
  report: Report;
  aois: AoiFeature[];
  // В рабочем столе карта уже основная: встроенную карточку с картой не дублируем.
  showMap?: boolean;
}) {
  const [chartMode, setChartMode] = useState<'stock' | 'emissions'>('stock');

  const status = report.status;
  const features = report.changes_geojson.features;
  const warnings = report.warnings ?? [];
  const methodology = report.methodology ?? null;

  return (
    <>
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

      <div className={showMap ? 'grid-2' : 'grid-1'}>
        {showMap && (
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
        )}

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
                      <td>{displayAoiId(aoi.aoi_id)}</td>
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
        <div className="note" style={{ marginTop: 12 }}>
          <b>Атрибуция источников данных</b>
          <ul className="clean-list">
            <li>
              ESA CCI Biomass: Santoro M.; Cartus O. (2026), ESA Biomass CCI, v7.0,
              NERC EDS CEDA. Acknowledge ESA Climate Change Initiative and Biomass CCI
              team; DOI 10.5285/6429d1aafe1e43b9b414e4a5a7f8b903.
            </li>
            <li>
              Contains modified Copernicus Sentinel data 2019–2024. Access via
              Element 84 Earth Search.
            </li>
            <li>
              Hansen et al. (2013), High-Resolution Global Maps of 21st-Century Forest
              Cover Change; data update 2025 v1.13, University of Maryland / GLAD
              (CC BY 4.0; native-grid crops and band stack).
            </li>
            <li>
              MODIS MCD64A1: Giglio L.; Justice C.; Boschetti L.; Roy D., NASA LP DAAC,
              DOI 10.5067/MODIS/MCD64A1.061 (Access via Microsoft Planetary Computer).
            </li>
            <li>
              IPCC (2006), Guidelines for National Greenhouse Gas Inventories,
              Volume 4, Chapters 2 and 4.
            </li>
          </ul>
        </div>
      </Card>
    </>
  );
}
