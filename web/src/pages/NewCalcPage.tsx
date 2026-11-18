import { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import MapView from '../components/MapView';
import { Card, Seg } from '../components/ui';
import { postCalculate } from '../lib/api';
import { fmt } from '../lib/format';
import { geometryAreaHa, isGeometry } from '../lib/geometry';
import { useAois } from '../lib/useAois';
import { AOI_IDS } from '../mocks/reports';
import type { Geometry, Position } from '../types';

type Mode = 'aoi' | 'manual';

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

export default function NewCalcPage() {
  const navigate = useNavigate();
  const { aois, loading: aoiLoading, error: aoiError } = useAois();

  const aoiList = useMemo(
    () => (aois.length > 0 ? aois.map((aoi) => aoi.properties.aoi_id) : AOI_IDS),
    [aois],
  );

  const [yearStart, setYearStart] = useState(2019);
  const [yearEnd, setYearEnd] = useState(2029);
  const [selected, setSelected] = useState<string[]>(['RU_TVER_01', 'RU_VOLOGDA_02']);
  const [mode, setMode] = useState<Mode>('aoi');
  const [manualText, setManualText] = useState(DEFAULT_GEOMETRY);
  const [manualGeometry, setManualGeometry] = useState<Geometry | null>(DEFAULT_GEOMETRY_OBJ);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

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

  const toggleAoi = (aoi: string) => {
    setSelected((current) =>
      current.includes(aoi) ? current.filter((item) => item !== aoi) : [...current, aoi],
    );
    setError(null);
  };

  const switchMode = (next: Mode) => {
    if (next === 'manual') {
      const seed = aoiGeometry ?? manualGeometry;
      if (seed) {
        setManualGeometry(seed);
        setManualText(JSON.stringify(seed, null, 2));
      }
    }
    setMode(next);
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
      const report = await postCalculate({
        geometry,
        year_start: yearStart,
        year_end: yearEnd,
        // В режиме «Свой полигон» AOI необязателен: контур сам задаёт расчёт.
        aoi_ids: selected.length > 0 ? selected : undefined,
      });
      navigate(`/calc/${report.calc_id}`);
    } catch (reason) {
      setError(
        `Не удалось выполнить расчёт: ${reason instanceof Error ? reason.message : String(reason)}`,
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1 className="page-title">Новый расчёт</h1>
          <p className="page-sub">POST /calculate · геометрия, годы и участки AOI</p>
        </div>
      </div>

      <form onSubmit={submit}>
        <div className="grid-2">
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
                  : 'Нарисуйте контур на карте или вставьте GeoJSON; выбранные AOI вне контура в расчёт не попадут.'}
              </p>
            </div>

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
                    {aoi}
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
        </div>
      </form>
    </div>
  );
}
