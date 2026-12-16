import { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import MapView from '../components/MapView';
import ReportView from '../components/ReportView';
import { Empty, Seg, StatusBadge } from '../components/ui';
import {
  fetchCalcs,
  fetchCoverage,
  fetchCoverageGeometry,
  fetchJob,
  fetchReport,
  isStatus,
  postCalculate,
  postCalculateAsync,
  type CalcSummaryDto,
  type CoverageDto,
} from '../lib/api';
import { displayAoiId, fmt, fmtDate, shortId } from '../lib/format';
import {
  bboxPolygon,
  geometryAreaHa,
  geometryBbox,
  isGeometry,
  isValidBbox,
} from '../lib/geometry';
import { useAois } from '../lib/useAois';
import { AOI_IDS, history, reportFor } from '../mocks/reports';
import type { Geometry, Position, Report, Status } from '../types';

type Tab = 'history' | 'new';
type Mode = 'aoi' | 'manual';
// Вариант геометрии в компактном переключателе: AOI или прямоугольник.
type GeometryChoice = 'aoi' | 'rectangle';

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

// Порог предупреждения о площади, га. Не блокирует отправку.
const MAX_AREA_HA = 2000;

// Задержка запроса /coverage при изменении геометрии.
const COVERAGE_DEBOUNCE_MS = 400;

// ---------- ширина правой панели отчёта ----------
const REPORT_WIDTH_KEY = 'workspace-report-width';
const REPORT_WIDTH_DEFAULT = 560;
const REPORT_WIDTH_MIN = 380;
const REPORT_WIDTH_MAX = 1100;
// Шаг изменения ширины с клавиатуры, px.
const REPORT_WIDTH_STEP = 40;
// Отступ панели от правого края окна (совпадает с CSS `right: 16px`).
const REPORT_EDGE_GAP = 16;

// Приводим ширину к допустимому диапазону с учётом верхней границы.
const clampReportWidth = (value: number, max = REPORT_WIDTH_MAX): number => {
  const upper = Math.max(REPORT_WIDTH_MIN, Math.min(REPORT_WIDTH_MAX, max));
  return Math.min(upper, Math.max(REPORT_WIDTH_MIN, Math.round(value)));
};

// Предел ширины с учётом свободного места слева: не прячем карту целиком.
const maxReportWidthForViewport = (): number =>
  Math.min(REPORT_WIDTH_MAX, window.innerWidth - 120);

// Начальная ширина из localStorage (с клампом), иначе значение по умолчанию.
const readStoredReportWidth = (): number => {
  if (typeof window === 'undefined') return REPORT_WIDTH_DEFAULT;
  try {
    const raw = window.localStorage.getItem(REPORT_WIDTH_KEY);
    if (!raw) return REPORT_WIDTH_DEFAULT;
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? clampReportWidth(parsed) : REPORT_WIDTH_DEFAULT;
  } catch {
    return REPORT_WIDTH_DEFAULT;
  }
};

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

// Отчёт для демо-id и демо-строк истории: в API не ходим, берём фикстуры.
const demoReport = (calcId: string): Report => {
  const row = history.find((item) => item.id === calcId);
  const status: Status =
    calcId === 'demo-failed' ? 'failed' : calcId === 'demo-ok' ? 'ok' : row?.status ?? 'partial';
  return { ...reportFor(status), calc_id: calcId };
};

export default function WorkspacePage() {
  const { id } = useParams();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const wantNew = searchParams.get('new') === '1';

  const { aois, loading: aoiLoading, error: aoiError } = useAois();

  const aoiList = useMemo(
    () => (aois.length > 0 ? aois.map((aoi) => aoi.properties.aoi_id) : AOI_IDS),
    [aois],
  );

  // ---------- вкладки левой панели ----------
  // По умолчанию открываем форму («Новый расчёт»), чтобы карта сразу была
  // в режиме рисования. Прямая ссылка /calc/:id открывает историю с отчётом.
  const [tab, setTab] = useState<Tab>(wantNew ? 'new' : id ? 'history' : 'new');

  const selectTab = (next: Tab) => {
    setTab(next);
  };

  useEffect(() => {
    if (!wantNew) return;
    setTab('new');
  }, [wantNew]);

  // Прямой заход на /calc/:id показывает историю с открытым отчётом справа.
  useEffect(() => {
    if (!id || wantNew) return;
    setTab('history');
  }, [id, wantNew]);

  // ---------- история ----------
  const [rows, setRows] = useState<Row[]>(history);
  const [historySource, setHistorySource] = useState<'api' | 'mock'>('mock');
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyError, setHistoryError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    fetchCalcs()
      .then((data) => {
        if (!alive) return;
        setRows(data.items.map(toRow));
        setHistorySource('api');
        setHistoryError(null);
      })
      .catch((reason: unknown) => {
        if (!alive) return;
        setHistorySource('mock');
        setHistoryError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => {
        if (alive) setHistoryLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  // ---------- форма нового расчёта ----------
  const [yearStart, setYearStart] = useState(2019);
  const [yearEnd, setYearEnd] = useState(2029);
  const [background, setBackground] = useState(false);
  const [selected, setSelected] = useState<string[]>(['RU_TVER_01', 'RU_VOLOGDA_02']);
  const [mode, setMode] = useState<Mode>('aoi');
  const [manualGeometry, setManualGeometry] = useState<Geometry | null>(DEFAULT_GEOMETRY_OBJ);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  // Отчёт храним вместе с ключом входа: при смене геометрии/годов прошлый
  // отчёт становится неактуальным и прячется. key === null — внешний отчёт
  // (история / /calc/:id), не привязанный к форме.
  const [reportState, setReportState] = useState<{ report: Report; key: string | null } | null>(
    null,
  );
  const [coverage, setCoverage] = useState<CoverageDto | null>(null);
  // id отчёта, открытого справа (для подсветки активной строки истории).
  const [activeId, setActiveId] = useState<string | null>(null);
  // Загрузка/ошибка правой панели отчёта.
  const [reportLoading, setReportLoading] = useState(false);
  const [reportError, setReportError] = useState<string | null>(null);
  // Счётчик запросов: ответ устаревшего openReport не должен перетирать новый.
  const reportTokenRef = useRef(0);
  // Отмена поллинга фонового расчёта: при размонтировании и новом расчёте.
  const pollingControllerRef = useRef<AbortController | null>(null);
  // Счётчик отправок: устаревший расчёт не должен сбрасывать «Считаем…» нового.
  const submitTokenRef = useRef(0);
  // Первый вход в ручной режим сеет контур из AOI. Повторные переключения
  // не должны затирать уже нарисованную геометрию.
  const manualSeededRef = useRef(false);

  // ---------- ширина правой панели отчёта ----------
  const [reportWidth, setReportWidth] = useState<number>(readStoredReportWidth);
  // Развёрнут ли отчёт на широкую ширину (кнопка «Развернуть/Свернуть»).
  const [wide, setWide] = useState(false);
  // Ширина до разворота — к ней возвращаемся по «Свернуть».
  const restoreWidthRef = useRef(reportWidth);
  // Активная очистка слушателей drag-ресайза (на случай unmount).
  const resizeCleanupRef = useRef<(() => void) | null>(null);

  // Сохраняем ширину в localStorage с небольшой задержкой, чтобы не писать
  // на каждый pointermove во время перетаскивания.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      try {
        window.localStorage.setItem(REPORT_WIDTH_KEY, String(reportWidth));
      } catch {
        // localStorage может быть недоступен (приватный режим/квоты) — пропускаем.
      }
    }, 200);
    return () => window.clearTimeout(timer);
  }, [reportWidth]);

  // Снимаем слушатели ресайза при размонтировании.
  useEffect(() => () => resizeCleanupRef.current?.(), []);

  // Отменяем незавершённый поллинг фонового расчёта при уходе со страницы.
  useEffect(() => () => pollingControllerRef.current?.abort(), []);

  // Начало перетаскивания левой кромки отчёта.
  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    event.preventDefault();
    const target = event.currentTarget;
    const pointerId = event.pointerId;
    try {
      target.setPointerCapture(pointerId);
    } catch {
      // не критично: события всё равно ловим через window
    }

    const onMove = (moveEvent: PointerEvent) => {
      setWide(false);
      setReportWidth(
        clampReportWidth(
          window.innerWidth - moveEvent.clientX - REPORT_EDGE_GAP,
          maxReportWidthForViewport(),
        ),
      );
    };

    const cleanup = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', cleanup);
      window.removeEventListener('pointercancel', cleanup);
      try {
        target.releasePointerCapture(pointerId);
      } catch {
        // захват мог быть уже снят — игнорируем
      }
      document.body.style.userSelect = '';
      resizeCleanupRef.current = null;
    };

    // Если предыдущая сессия не завершилась — сначала снимаем её.
    resizeCleanupRef.current?.();
    resizeCleanupRef.current = cleanup;
    document.body.style.userSelect = 'none';
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', cleanup);
    window.addEventListener('pointercancel', cleanup);
  };

  // Изменение ширины с клавиатуры: ←/→ по шагу, Home/End — минимум/максимум.
  const onResizeKey = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const max = maxReportWidthForViewport();
    let next: number;
    switch (event.key) {
      case 'ArrowLeft':
        next = reportWidth - REPORT_WIDTH_STEP;
        break;
      case 'ArrowRight':
        next = reportWidth + REPORT_WIDTH_STEP;
        break;
      case 'Home':
        next = REPORT_WIDTH_MIN;
        break;
      case 'End':
        next = max;
        break;
      default:
        return;
    }
    event.preventDefault();
    setWide(false);
    setReportWidth(clampReportWidth(next, max));
  };

  // Развернуть/свернуть отчёт: запоминаем прежнюю ширину для возврата.
  const toggleWide = () => {
    if (wide) {
      setReportWidth(clampReportWidth(restoreWidthRef.current));
      setWide(false);
      return;
    }
    restoreWidthRef.current = reportWidth;
    const target = Math.min(
      REPORT_WIDTH_MAX,
      Math.max(720, Math.round(window.innerWidth * 0.62)),
    );
    setReportWidth(clampReportWidth(target));
    setWide(true);
  };

  useEffect(() => {
    setSelected((current) => {
      const valid = current.filter((item) => aoiList.includes(item));
      return valid.length > 0 ? valid : aoiList.slice(0, 1);
    });
  }, [aoiList]);

  const selectedAois = useMemo(
    () => aois.filter((aoi) => selected.includes(aoi.properties.aoi_id)),
    [aois, selected],
  );

  const selectedArea = selectedAois.reduce((sum, aoi) => sum + aoi.properties.area_ha, 0);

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
  // последнего успешного расчёта, отчёт актуален; иначе — скрывается.
  const reportInputKey = useMemo(
    () => JSON.stringify([effectiveGeometry, yearStart, yearEnd]),
    [effectiveGeometry, yearStart, yearEnd],
  );
  const report =
    reportState && (reportState.key === null || reportState.key === reportInputKey)
      ? reportState.report
      : null;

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
        mode === 'manual' ? geometryBbox(geometry) : null;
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
  }, [coverageKey, mode]);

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

  const geometryChoice: GeometryChoice = mode === 'aoi' ? 'aoi' : 'rectangle';

  const toggleAoi = (aoi: string) => {
    setSelected((current) =>
      current.includes(aoi) ? current.filter((item) => item !== aoi) : [...current, aoi],
    );
    setError(null);
  };

  // Единая точка переключения режима/инструмента. Логика та же, что и раньше:
  // первый вход в ручной режим сеет контур из AOI, прямоугольник строится по bbox.
  const chooseGeometry = (choice: GeometryChoice) => {
    setError(null);
    if (choice === 'aoi') {
      setMode('aoi');
      return;
    }

    let base = manualGeometry;
    if (!manualSeededRef.current) {
      manualSeededRef.current = true;
      base = aoiGeometry ?? manualGeometry;
    }

    let next = base;
    if (next) {
      const bbox = geometryBbox(next);
      if (bbox) next = bboxPolygon(bbox);
    }
    if (next) setManualGeometry(next);
    setMode('manual');
  };

  const handleMapChange = (next: Geometry | null) => {
    // В режиме AOI контур задаётся выбором участков, ручная правка не применяется.
    if (mode !== 'manual') return;
    setManualGeometry(next);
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
      if (!manualGeometry || !isGeometry(manualGeometry)) {
        setError('Геометрия участка не задана: нарисуйте прямоугольник на карте.');
        return;
      }
      geometry = manualGeometry;
    }

    setError(null);
    setSubmitting(true);
    // Новый расчёт отменяет поллинг предыдущего фонового расчёта.
    pollingControllerRef.current?.abort();
    const token = (submitTokenRef.current += 1);
    // Контроллер отменяет и обычный запрос, и поллинг фонового расчёта.
    const controller = new AbortController();
    pollingControllerRef.current = controller;
    // Дедлайн считаем от начала отправки, а не от первого ответа очереди.
    const deadline = Date.now() + 15 * 60 * 1000;
    try {
      const payload = {
        geometry,
        year_start: yearStart,
        year_end: yearEnd,
        // AOI отправляем только в режиме выбора участков. В ручном/прямоугольном
        // режиме контур сам задаёт расчёт: иначе произвольная геометрия вне
        // выбранных AOI получает серверный status=failed.
        aoi_ids: mode === 'aoi' ? selected : undefined,
      };
      let result: Report;
      if (background) {
        // Большие полигоны считаем в фоне, чтобы не держать HTTP-запрос.
        const created = await postCalculateAsync(payload);
        const signal = controller.signal;
        let job = await fetchJob(created.job_id, signal);
        while (
          (job.status === 'queued' || job.status === 'running') &&
          Date.now() < deadline
        ) {
          await new Promise((resolve) => setTimeout(resolve, 1500));
          if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
          job = await fetchJob(created.job_id, signal);
        }
        if (job.status === 'failed') {
          throw new Error(job.error || 'фоновый расчёт завершился ошибкой');
        }
        if (job.status !== 'ok' || !job.calc_id) {
          throw new Error(
            'фоновый расчёт не завершился за 15 минут — результат может появиться в истории расчётов',
          );
        }
        result = await fetchReport(job.calc_id);
      } else {
        result = await postCalculate(payload, controller.signal);
      }
      // Устаревший ответ не должен перезаписывать отчёт более нового расчёта.
      if (submitTokenRef.current !== token) return;
      // Новый расчёт отменяет возможную незавершённую загрузку отчёта из истории.
      reportTokenRef.current += 1;
      setReportLoading(false);
      setReportError(null);
      setReportState({ report: result, key: reportInputKey });
      setActiveId(result.calc_id);
      // Новая строка должна сразу появиться в истории без перезагрузки страницы.
      fetchCalcs()
        .then((data) => {
          setRows(data.items.map(toRow));
          setHistorySource('api');
          setHistoryError(null);
        })
        .catch(() => {});
    } catch (reason) {
      // Отмена (unmount/новый расчёт) — не ошибка, ничего не показываем.
      if (
        controller?.signal.aborted ||
        (reason instanceof DOMException && reason.name === 'AbortError')
      ) {
        return;
      }
      if (submitTokenRef.current === token) {
        setError(
          `Не удалось выполнить расчёт: ${reason instanceof Error ? reason.message : String(reason)}`,
        );
      }
    } finally {
      if (pollingControllerRef.current === controller) pollingControllerRef.current = null;
      // Устаревшая отправка не сбрасывает индикатор актуальной.
      if (submitTokenRef.current === token) setSubmitting(false);
    }
  };

  // «Использовано» берём из отчёта (реальная площадь после обрезки данными),
  // «запрошено» — фактическая площадь отправляемой геометрии, не bbox.
  // Внешний отчёт (история) к форме не относится — его площадь здесь не берём.
  const usedAreaHa =
    report && reportState?.key != null ? report.input.area_ha : null;

  // ---------- отчёт справа ----------
  const openReport = (calcId: string) => {
    if (!calcId) return;
    const token = (reportTokenRef.current += 1);
    setActiveId(calcId);
    setReportError(null);
    // Пока грузим новый отчёт, старый не показываем.
    setReportState(null);

    if (calcId.startsWith('demo-')) {
      setReportLoading(false);
      setReportState({ report: demoReport(calcId), key: null });
      return;
    }

    setReportLoading(true);
    fetchReport(calcId)
      .then((loaded) => {
        if (reportTokenRef.current !== token) return;
        setReportState({ report: loaded, key: null });
      })
      .catch((reason: unknown) => {
        if (reportTokenRef.current !== token) return;
        setReportError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => {
        if (reportTokenRef.current === token) setReportLoading(false);
      });
  };

  // Прямой заход на /calc/:id (и смена id) открывает отчёт справа.
  useEffect(() => {
    if (!id) return;
    openReport(id);
    return () => {
      reportTokenRef.current += 1;
    };
    // openReport намеренно не в зависимостях: реагируем только на смену id.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  const closeReport = () => {
    reportTokenRef.current += 1;
    setReportState(null);
    setReportError(null);
    setReportLoading(false);
    setActiveId(null);
    // Если отчёт открыт по маршруту /calc/:id — возвращаемся на рабочий стол.
    if (id) navigate('/', { replace: true });
  };

  const highlightedId = report?.calc_id ?? (reportLoading ? activeId : null);
  const showPanel = Boolean(report) || reportLoading || reportError !== null;
  // Рисование доступно только на вкладке «Новый расчёт»; в истории карта — для просмотра.
  const editing = tab === 'new';

  const changeFeatures = useMemo(
    () => report?.changes_geojson.features ?? [],
    [report],
  );

  // На вкладке истории карта показывает геометрию открытого отчёта,
  // на вкладке формы — текущую геометрию расчёта.
  const historyReport = tab === 'history' ? report : null;
  const mapValue = historyReport ? historyReport.input.geometry ?? null : effectiveGeometry;
  const mapSelectedIds = historyReport ? historyReport.input.aoi_ids : selected;
  const mapFocusKey = historyReport ? historyReport.calc_id : null;

  // Ширина панели как CSS-переменная: нужна и самой панели, и обвязке
  // (сдвиг контролов MapLibre), поэтому задаём её на общем контейнере.
  const reportStyle = { ['--report-width' as string]: `${reportWidth}px` };

  return (
    <div className={`workspace${showPanel ? ' report-open' : ''}`} style={reportStyle}>
      <div className="workspace-map">
        <MapView
          aois={aois}
          value={mapValue}
          onChange={handleMapChange}
          readOnly={mode === 'aoi' || !editing}
          selectableAois={mode === 'aoi' && editing}
          onAoiToggle={toggleAoi}
          selectedIds={mapSelectedIds}
          coverage={editing ? coveragePreview : null}
          changes={changeFeatures}
          focusKey={mapFocusKey}
        />
      </div>

      <aside className="workspace-left">
        <div className="workspace-brand">
          <span className="brand-mark">
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
            >
              <path d="M5 19c8 0 13-5 14-14-9 1-14 6-14 14Z" strokeLinejoin="round" />
              <path d="M5 19c2.5-5.5 6.5-9.5 11-11" strokeLinecap="round" />
            </svg>
          </span>
          <span>
            <span className="brand-title">Carbon Units</span>
            <span className="brand-sub">карта · расчёты · история</span>
          </span>
        </div>

        <div className="workspace-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'history'}
            className={tab === 'history' ? 'on' : ''}
            onClick={() => selectTab('history')}
          >
            История
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'new'}
            className={tab === 'new' ? 'on' : ''}
            onClick={() => selectTab('new')}
          >
            Новый расчёт
          </button>
        </div>

        <div className="workspace-left-body">
          {tab === 'history' ? (
            <>
              <p className="workspace-source">
                {historySource === 'api'
                  ? `GET /calcs · записей: ${rows.length}`
                  : historyLoading
                    ? 'Загрузка из API…'
                    : 'API недоступен — демо-данные'}
              </p>

              {rows.length === 0 ? (
                <Empty
                  title="Ничего нет"
                  text="В базе пока нет расчётов — откройте «Новый расчёт»."
                />
              ) : (
                <ul className="history-list">
                  {rows.map((row) => (
                    <li key={row.id}>
                      <button
                        type="button"
                        className={`history-item${row.id === highlightedId ? ' active' : ''}`}
                        onClick={() => openReport(row.id)}
                      >
                        <div className="history-item-top">
                          <span className="history-id">{shortId(row.id)}</span>
                          <StatusBadge status={row.status} />
                        </div>
                        <div className="history-meta">
                          {row.years} · {fmt(row.area, 1)} га · {fmt(row.units)} ед.
                        </div>
                        <div className="history-aois">
                          {row.aois.length} AOI · {row.aois.map(displayAoiId).join(', ')}
                        </div>
                        <div className="history-date">{fmtDate(row.date)}</div>
                      </button>
                    </li>
                  ))}
                </ul>
              )}

              {historySource === 'mock' && historyError && (
                <p className="footnote">Демо-режим: {historyError}</p>
              )}
            </>
          ) : (
            <form onSubmit={submit}>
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
                    { key: 'aoi', label: 'По AOI' },
                    { key: 'rectangle', label: 'Прямоугольник' },
                  ]}
                  value={geometryChoice}
                  onChange={chooseGeometry}
                />
                <p className="hint">
                  {mode === 'aoi'
                    ? 'Площадь и единицы меняются сразу при выборе участков — геометрия собирается из их полигонов.'
                    : 'Потяните по карте от угла к противоположному; затем углы можно двигать, площадь считается сразу.'}
                </p>
              </div>

              {mode === 'aoi' && (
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
                <dt>Период</dt>
                <dd>
                  {yearStart}–{yearEnd}
                </dd>
                <dt>Наблюдения CCI</dt>
                <dd>2019–2024</dd>
                <dt>Прогноз</dt>
                <dd>{yearEnd > 2024 ? 'сценарный, status=partial' : 'внутри наблюдений'}</dd>
              </dl>

              {areaWarning && (
                <p className="note">
                  <b>Площадь контура больше {fmt(MAX_AREA_HA)} га.</b> Расчёт возможен, но проверьте
                  корректность геометрии: крупный контур даёт сценарный результат.
                </p>
              )}

              {coverage?.clipped && (
                <div className="banner warn">
                  <div className="banner-icon">!</div>
                  <div>
                    <b>Источники покрывают не всю область</b>
                    <p>
                      Запрошено {effectiveArea === null ? '—' : `${fmt(effectiveArea, 1)} га`},
                      использовано {usedAreaHa === null ? '—' : `${fmt(usedAreaHa, 1)} га`}.
                      {report
                        ? ' Итоговые площади — в отчёте справа.'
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

              {error && <p className="form-error">{error}</p>}

              <div className="form-actions">
                <label className="muted" style={{ marginRight: 'auto' }}>
                  <input
                    type="checkbox"
                    checked={background}
                    onChange={(event) => setBackground(event.target.checked)}
                    disabled={submitting}
                  />{' '}
                  В фоне (для больших площадей)
                </label>
                <button className="btn" type="submit" disabled={submitting}>
                  {submitting ? 'Считаем…' : 'Рассчитать'}
                </button>
              </div>
            </form>
          )}
        </div>
      </aside>

      <section
        className={`workspace-report${showPanel ? ' open' : ''}`}
        style={reportStyle}
      >
        <div
          className="workspace-report-resize"
          role="separator"
          aria-orientation="vertical"
          aria-label="Изменить ширину отчёта"
          tabIndex={0}
          onPointerDown={startResize}
          onKeyDown={onResizeKey}
        />
        <div className="workspace-report-head">
          <div>
            <h2 className="card-title">Отчёт</h2>
            <p className="card-sub">
              {report
                ? `${report.input.year_start}–${report.input.year_end} · ${fmt(
                    report.input.area_ha,
                    1,
                  )} га · schema ${report.schema_version}`
                : reportLoading
                  ? 'Загрузка отчёта из БД…'
                  : reportError
                    ? 'Отчёт недоступен'
                    : ''}
            </p>
          </div>
          <div className="workspace-report-actions">
            <button
              type="button"
              className="workspace-expand"
              aria-label={wide ? 'Свернуть отчёт' : 'Развернуть отчёт'}
              aria-pressed={wide}
              onClick={toggleWide}
            >
              {wide ? '⤡' : '⤢'}
            </button>
            <button
              type="button"
              className="workspace-close"
              aria-label="Закрыть отчёт"
              onClick={closeReport}
            >
              ×
            </button>
          </div>
        </div>

        <div className="workspace-report-body">
          {reportLoading ? (
            <Empty title="Загрузка отчёта" text="GET /calc/{id}" />
          ) : reportError ? (
            <Empty
              title="Не удалось загрузить расчёт"
              text={`${reportError}. Проверьте, что бэкенд запущен и calc_id существует.`}
            />
          ) : report ? (
            <ReportView report={report} aois={aois} showMap={false} />
          ) : null}
        </div>
      </section>
    </div>
  );
}
