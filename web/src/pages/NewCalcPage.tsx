import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import MapView from '../components/MapView';
import ReportView from '../components/ReportView';
import { Card, Seg } from '../components/ui';
import {
  fetchCoverage,
  fetchCoverageGeometry,
  postCalculate,
  type CoverageDto,
} from '../lib/api';
import { displayAoiId, fmt, shortId } from '../lib/format';
import {
  bboxPolygon,
  geometryAreaHa,
  geometryBbox,
  isGeometry,
  isValidBbox,
} from '../lib/geometry';
import { useAois } from '../lib/useAois';
import { AOI_IDS } from '../mocks/reports';
import type { Geometry, Position, Report } from '../types';

type Mode = 'aoi' | 'manual';
type Tool = 'rectangle' | 'polygon';

const DEFAULT_GEOMETRY_OBJ: Geometry = {
  type: 'Polygon',
  coordinates: [
    [
      [30.0, 56.0],
      [40.0, 56.0],
      [40.0, 60.0],
      [30.0, 60.0],
      [30.0, 56.0],
    ],
  ],
};

const DEFAULT_GEOMETRY = `{
  "type": "Polygon",
  "coordinates": [
    [[30.0, 56.0], [40.0, 56.0], [40.0, 60.0], [30.0, 60.0], [30.0, 56.0]]
  ]
}`;

// Порог предупреждения о площади, га. Не блокирует отправку.
const MAX_AREA_HA = 2000;

// Задержка запроса /coverage при изменении геометрии.
const COVERAGE_DEBOUNCE_MS = 400;

export default function NewCalcPage() {
  const { aois, loading: aoiLoading, error: aoiError } = useAois();

  const aoiList = useMemo(
    () => (aois.length > 0 ? aois.map((aoi) => aoi.properties.aoi_id) : AOI_IDS),
    [aois],
  );

  const [yearStart, setYearStart] = useState(2019);
  const [yearEnd, setYearEnd] = useState(2029);
  const [selected, setSelected] = useState<string[]>(['RU_TVER_01', 'RU_VOLOGDA_02']);
  const [mode, setMode] = useState<Mode>('aoi');
  const [tool, setTool] = useState<Tool>('rectangle');
  const [manualText, setManualText] = useState(DEFAULT_GEOMETRY);
  const [manualGeometry, setManualGeometry] = useState<Geometry | null>(DEFAULT_GEOMETRY_OBJ);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  // Отчёт храним вместе с ключом входа: при смене геометрии/годов прошлый
  // отчёт перестаёт соответствовать запросу и не показывается.
  const [reportState, setReportState] = useState<{ report: Report; key: string } | null>(null);
  const [coverage, setCoverage] = useState<CoverageDto | null>(null);
  // Первый вход в «Свой полигон» сеет контур из AOI. Повторные переключения
  // режима не должны затирать уже нарисованную геометрию.
  const manualSeededRef = useRef(false);

  useEffect(() => {
    setSelected((current) => {
      const valid = current.filter((id) => aoiList.includes(id));
      return valid.length > 0 ? valid : aoiList.slice(0, 1);
    });
  }, [aoiList]);

  const selectedAois = useMemo(
    () => aois.filter((aoi) => selected.includes(aoi.properties.aoi_id)),
    [aois, selected],
  );

  const selectedArea = selectedAois.reduce(
    (sum, aoi) => sum + aoi.properties.area_ha,
    0,
  );

  // Геометрия расчёта в режиме «По AOI» — MultiPolygon выбранных участков.
  const aoiGeometry = useMemo<Geometry | null>(() => {
    if (selectedAois.length === 0) return null;
    const polygons: Position[][][] = [];
    for (const aoi of selectedAois) {
      if (aoi.geometry.type === 'Polygon') {
        polygons.push(aoi.geometry.coordinates);
      } else {
        polygons.push(...aoi.geometry.coordinates);
      }
    }
    return { type: 'MultiPolygon', coordinates: polygons };
  }, [selectedAois]);

  const effectiveGeometry = mode === 'aoi' ? aoiGeometry : manualGeometry;

  // Площадь контура для предупреждения: у AOI — сумма площадей, у своего полигона — по геометрии.
  const manualArea = useMemo(() => geometryAreaHa(manualGeometry), [manualGeometry]);
  const effectiveArea = mode === 'aoi' ? selectedArea : manualArea;
  const areaWarning = effectiveArea !== null && effectiveArea > MAX_AREA_HA;
  const yearsInvalid = yearEnd <= yearStart;

  // Ключ входа расчёта: геометрия + годы. Пока он совпадает с ключом
  // последнего успешного расчёта, отчёт актуален; иначе — сбрасывается.
  const reportInputKey = useMemo(
    () => JSON.stringify([effectiveGeometry, yearStart, yearEnd]),
    [effectiveGeometry, yearStart, yearEnd],
  );
  const report = reportState && reportState.key === reportInputKey ? reportState.report : null;

  // Покрытие считаем по фактической отправляемой геометрии, а не по bbox:
  // bbox мульти-AOI захватывает промежутки между участками и даёт ложный clipped.
  const coverageKey = useMemo(
    () => (effectiveGeometry ? JSON.stringify(effectiveGeometry) : null),
    [effectiveGeometry],
  );

  // Debounce: запрос покрытия при изменении геометрии.
  // Ошибки (404/сеть) молча скрывают превью — UI не падает.
  useEffect(() => {
    // Новая геометрия делает прежний ответ неактуальным — сразу скрываем превью.
    setCoverage(null);
    if (!effectiveGeometry) return;
    const geometry = effectiveGeometry;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      // Резервный GET по bbox допустим только для прямоугольника, где bbox
      // совпадает с геометрией; в остальных случаях превью просто скрываем.
      const fallbackBbox =
        mode === 'manual' && tool === 'rectangle' ? geometryBbox(geometry) : null;
      fetchCoverageGeometry(geometry, controller.signal)
        .catch((reason: unknown) => {
          if (controller.signal.aborted) return null;
          if (reason instanceof DOMException && reason.name === 'AbortError') return null;
          return fallbackBbox ? fetchCoverage(fallbackBbox, controller.signal) : null;
        })
        .then((data) => {
          // Ответ устаревшего запроса не должен перетирать актуальный.
          if (controller.signal.aborted) return;
          setCoverage(data ?? null);
        })
        .catch((reason: unknown) => {
          if (controller.signal.aborted) return;
          if (reason instanceof DOMException && reason.name === 'AbortError') return;
          setCoverage(null);
        });
    }, COVERAGE_DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [coverageKey]);

  // Стабильный объект превью покрытия для MapView: иначе новый литерал
  // на каждом рендере перезапускал бы source.setData.
  const coveragePreview = useMemo(
    () =>
      coverage
        ? {
            requested: coverage.requested_bbox,
            effective: coverage.effective_bbox,
            clipped: coverage.clipped,
          }
        : null,
    [coverage],
  );

  const toggleAoi = (aoi: string) => {
    setSelected((current) =>
      current.includes(aoi) ? current.filter((item) => item !== aoi) : [...current, aoi],
    );
    setError(null);
  };

  const switchMode = (next: Mode) => {
    // Сеем ручной контур из AOI только при первом входе в режим «Свой полигон»:
    // повторные переключения не должны затирать нарисованную геометрию.
    if (next === 'manual' && !manualSeededRef.current) {
      manualSeededRef.current = true;
      const seed = aoiGeometry ?? manualGeometry;
      if (seed) {
        // В прямоугольном инструменте стартуем с чистого bbox вокруг AOI.
        const initial =
          tool === 'rectangle'
            ? (() => {
                const bbox = geometryBbox(seed);
                return bbox ? bboxPolygon(bbox) : seed;
              })()
            : seed;
        setManualGeometry(initial);
        setManualText(JSON.stringify(initial, null, 2));
      }
    }
    setMode(next);
    setError(null);
  };

  const switchTool = (next: Tool) => {
    setTool(next);
    if (next === 'rectangle' && manualGeometry) {
      // Свободный полигон превращаем в описанный прямоугольник.
      const bbox = geometryBbox(manualGeometry);
      if (bbox) {
        const rect = bboxPolygon(bbox);
        setManualGeometry(rect);
        setManualText(JSON.stringify(rect, null, 2));
      }
    }
    setError(null);
  };

  const handleGeometryText = (text: string) => {
    setManualText(text);
    try {
      const parsed = JSON.parse(text);
      if (isGeometry(parsed)) setManualGeometry(parsed);
    } catch {
      // Невалидный JSON: карта остаётся на последней корректной геометрии.
    }
  };

  const handleMapChange = (next: Geometry | null) => {
    // В режиме AOI контур задаётся выбором участков, ручная правка не применяется.
    if (mode !== 'manual') return;
    setManualGeometry(next);
    setManualText(next ? JSON.stringify(next, null, 2) : '');
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (yearEnd <= yearStart) {
      // Ошибка уже показана под полями года; отправку не выполняем.
      setError(null);
      return;
    }

    let geometry: Geometry;
    if (mode === 'aoi') {
      if (selected.length === 0) {
        setError('Выберите хотя бы один участок AOI.');
        return;
      }
      if (!aoiGeometry) {
        setError('Не удалось построить геометрию по выбранным AOI.');
        return;
      }
      geometry = aoiGeometry;
    } else {
      let parsed: unknown;
      try {
        parsed = JSON.parse(manualText);
      } catch {
        setError(
          'Геометрия: некорректный JSON. Ожидается GeoJSON Polygon/MultiPolygon с массивом coordinates.',
        );
        return;
      }
      if (!isGeometry(parsed)) {
        setError(
          'Геометрия должна быть корректным GeoJSON Polygon/MultiPolygon: coordinates — массив колец (от 4 точек [lon, lat]) с конечными числами.',
        );
        return;
      }
      geometry = parsed;
    }

    setError(null);
    setSubmitting(true);
    try {
      const result = await postCalculate({
        geometry,
        year_start: yearStart,
        year_end: yearEnd,
        // AOI отправляем только в режиме выбора участков. В ручном/прямоугольном
        // режиме контур сам задаёт расчёт: иначе произвольная геометрия вне
        // выбранных AOI получает серверный status=failed.
        aoi_ids: mode === 'aoi' ? selected : undefined,
      });
      // Отчёт показываем справа на этой же странице, без перехода на /calc/:id.
      setReportState({ report: result, key: reportInputKey });
    } catch (reason) {
      setError(
        `Не удалось выполнить расчёт: ${reason instanceof Error ? reason.message : String(reason)}`,
      );
    } finally {
      setSubmitting(false);
    }
  };

  // «Использовано» берём из отчёта (реальная площадь после обрезки данными),
  // «запрошено» — фактическая площадь отправляемой геометрии, не bbox.
  const usedAreaHa = report ? report.input.area_ha : null;

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1 className="page-title">Новый расчёт</h1>
          <p className="page-sub">POST /calculate · геометрия, годы и участки AOI</p>
        </div>
      </div>

      <div className="calc-split">
        <div className="calc-split-left">
          <form onSubmit={submit}>
            <Card title="Параметры запроса" subtitle="поля CalculateRequest">
              <div className="form-grid">
                <div className="field">
                  <label htmlFor="year-start">Начальный год</label>
                  <input
                    id="year-start"
                    type="number"
                    min={1900}
                    max={2100}
                    value={yearStart}
                    onChange={(event) => setYearStart(Number(event.target.value))}
                  />
                </div>
                <div className="field">
                  <label htmlFor="year-end">Конечный год</label>
                  <input
                    id="year-end"
                    type="number"
                    min={1900}
                    max={2100}
                    value={yearEnd}
                    onChange={(event) => setYearEnd(Number(event.target.value))}
                  />
                </div>
              </div>

              {yearsInvalid && (
                <p className="form-error">Конечный год должен быть больше начального.</p>
              )}

              <div className="field field-block">
                <label>Геометрия расчёта</label>
                <Seg
                  options={[
                    { key: 'aoi', label: 'По выбранным AOI' },
                    { key: 'manual', label: 'Свой полигон' },
                  ]}
                  value={mode}
                  onChange={switchMode}
                />
                <p className="hint">
                  {mode === 'aoi'
                    ? 'Площадь и единицы меняются сразу при выборе участков — геометрия собирается из их полигонов.'
                    : 'Задайте прямоугольник перетаскиванием или нарисуйте полигон кликами; выбранные AOI вне контура в расчёт не попадут.'}
                </p>
              </div>

              {mode === 'manual' && (
                <div className="field field-block">
                  <label>Инструмент на карте</label>
                  <Seg
                    options={[
                      { key: 'rectangle', label: 'Прямоугольник' },
                      { key: 'polygon', label: 'Полигон' },
                    ]}
                    value={tool}
                    onChange={switchTool}
                  />
                  <p className="hint">
                    {tool === 'rectangle'
                      ? 'Потяните по карте от угла к противоположному; затем углы можно двигать, площадь считается сразу.'
                      : 'Клики добавляют вершины, «Завершить» замыкает контур.'}
                  </p>
                </div>
              )}

              <div className="field field-block">
                <label>Участки AOI</label>
                <div className="chips">
                  {aoiList.map((aoi) => (
                    <button
                      key={aoi}
                      type="button"
                      className={`chip${selected.includes(aoi) ? ' on' : ''}`}
                      onClick={() => toggleAoi(aoi)}
                    >
                      {displayAoiId(aoi)}
                    </button>
                  ))}
                </div>
                <p className="hint">
                  Выбрано: {selected.length} AOI
                  {selectedArea > 0 ? ` · ${fmt(selectedArea, 1)} га` : ''}
                  {aoiLoading
                    ? ' · загрузка списка…'
                    : aoiError
                      ? ` · GET /aoi недоступен (${aoiError})`
                      : ''}
                </p>
              </div>

              <div className="field field-block">
                <label htmlFor="geometry">
                  {mode === 'aoi'
                    ? 'Геометрия (MultiPolygon выбранных AOI)'
                    : 'Геометрия участка (GeoJSON)'}
                </label>
                <textarea
                  id="geometry"
                  value={
                    mode === 'aoi'
                      ? aoiGeometry
                        ? JSON.stringify(aoiGeometry, null, 2)
                        : ''
                      : manualText
                  }
                  readOnly={mode === 'aoi'}
                  spellCheck={false}
                  onChange={(event) => handleGeometryText(event.target.value)}
                />
                <p className="hint">
                  {mode === 'aoi'
                    ? 'Заполняется автоматически; для рисования переключитесь на «Свой полигон».'
                    : 'Polygon или MultiPolygon в EPSG:4326. Рисование на карте обновляет это поле.'}
                </p>
              </div>

              {error && <p className="form-error">{error}</p>}

              <div className="form-actions">
                <button className="btn" type="submit" disabled={submitting}>
                  {submitting ? 'Считаем…' : 'Рассчитать'}
                </button>
                <Link className="btn ghost" to="/calc/demo-partial">
                  Демо-отчёт
                </Link>
                <span className="hint">Запрос уйдёт в API; пример отчёта доступен без сервера.</span>
              </div>
            </Card>

            <Card
              title="Карта участков"
              subtitle={
                mode === 'aoi'
                  ? 'клик по AOI переключает участок'
                  : tool === 'rectangle'
                    ? 'потяните по карте — прямоугольник; углы можно двигать'
                    : 'клик — вершина полигона, «Завершить» — готово'
              }
            >
              <MapView
                aois={aois}
                value={effectiveGeometry}
                onChange={handleMapChange}
                readOnly={mode === 'aoi'}
                selectableAois={mode === 'aoi'}
                onAoiToggle={toggleAoi}
                selectedIds={selected}
                tool={tool}
                coverage={coveragePreview}
              />
              {areaWarning && (
                <p className="note">
                  <b>Площадь контура больше {fmt(MAX_AREA_HA)} га.</b> Расчёт возможен, но проверьте
                  корректность геометрии: крупный контур даёт сценарный результат.
                </p>
              )}
              <dl className="kv kv-top">
                <dt>Площадь</dt>
                <dd>
                  {mode === 'aoi'
                    ? `${fmt(selectedArea, 1)} га`
                    : manualArea === null
                      ? '—'
                      : `${fmt(manualArea, 1)} га`}
                </dd>
                <dt>Выбрано AOI</dt>
                <dd>{selected.length}</dd>
                <dt>Период</dt>
                <dd>{yearStart}–{yearEnd}</dd>
                <dt>Наблюдения CCI</dt>
                <dd>2019–2024</dd>
                <dt>Прогноз</dt>
                <dd>{yearEnd > 2024 ? 'сценарный, status=partial' : 'внутри наблюдений'}</dd>
              </dl>
            </Card>
          </form>
        </div>

        <div className="calc-split-right report-panel">
          {coverage?.clipped && (
            <div className="banner warn">
              <div className="banner-icon">!</div>
              <div>
                <b>Источники покрывают не всю область</b>
                <p>
                  Запрошено {effectiveArea === null ? '—' : `${fmt(effectiveArea, 1)} га`}, использовано{' '}
                  {usedAreaHa === null ? '—' : `${fmt(usedAreaHa, 1)} га`}.
                  {report
                    ? ' Итоговые площади — в отчёте ниже.'
                    : isValidBbox(coverage.effective_bbox)
                      ? ' Пунктиром на карте показан эффективный контур.'
                      : ''}
                </p>
                {coverage.warnings.length > 0 && (
                  <ul className="clean-list">
                    {coverage.warnings.map((warning, index) => (
                      <li key={`coverage-warning-${index}`}>{warning}</li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          )}

          {report ? (
            <>
              <div className="report-panel-head">
                <div>
                  <h2 className="card-title">Отчёт</h2>
                  <p className="card-sub">
                    {report.input.year_start}–{report.input.year_end} ·{' '}
                    {fmt(report.input.area_ha, 1)} га · schema {report.schema_version}
                  </p>
                </div>
                <Link className="btn ghost" to={`/calc/${report.calc_id}`}>
                  Открыть /calc/{shortId(report.calc_id)}
                </Link>
              </div>
              <ReportView report={report} aois={aois} />
            </>
          ) : (
            <Card title="Отчёт" subtitle="появится после расчёта">
              <div className="empty">
                <b>Отчёта пока нет</b>
                Задайте геометрию и нажмите «Рассчитать» — результат появится здесь, без перехода
                на отдельную страницу.
              </div>
            </Card>
          )}
        </div>
      </div>
    </div>
  );
}
