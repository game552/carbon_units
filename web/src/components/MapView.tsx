import { useEffect, useRef, useState } from 'react';
import {
  Map as MapLibreMap,
  Marker,
  NavigationControl,
  ScaleControl,
  setWorkerUrl,
  type GeoJSONSource,
  type MapMouseEvent,
  type StyleSpecification,
} from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
// Воркер бандлится Vite'ом в отдельный ассет сборки: в прод-сборке пути
// внутрь node_modules нет, и без явного URL воркер уходил бы в 404.
import maplibreWorkerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url';
import {
  bboxPolygon,
  centroid,
  geometryAreaHa,
  geometryBbox,
  isValidBbox,
} from '../lib/geometry';
import type { AoiFeature, Bbox, ChangeFeature, Geometry, Position } from '../types';

// URL воркера задаём до создания карты: иначе MapLibre строит его из
// import.meta.url бандла и в проде просит несуществующий файл рядом с ним.
setWorkerUrl(maplibreWorkerUrl);

// Подложка — спутниковые снимки Esri World Imagery (растровые тайлы).
// Стиль собираем локально, поэтому сама карта и оверлеи работают и без сети:
// недоступны будут только тайлы, а после таймаута включается пустой стиль.
const ESRI_SOURCE_ID = 'esri-world-imagery';
const ESRI_TILE_URL =
  'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}';
const BASEMAP_ATTRIBUTION =
  'Powered by Esri — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community';

// Порядок отрисовки собственных слоёв поверх растровой подложки.
// Массив задаёт stacking снизу вверх: он же используется, чтобы вернуть
// оверлеи над подложкой, если из-за гонки style.load/load они оказались под ней.
const OVERLAY_LAYER_IDS = [
  'aois-fill',
  'aois-line',
  'aoi-centers-halo',
  'aoi-centers-dot',
  'changes-fill',
  'changes-line',
  'query-envelope-fill',
  'query-envelope-line',
  'query-fill',
  'query-line',
  'coverage-requested-line',
  'coverage-effective-line',
  'draft-fill',
  'draft-line-layer',
  'draft-points-layer',
  'rect-preview-fill',
  'rect-preview-line',
] as const;

const basemapStyle = (): StyleSpecification => ({
  version: 8,
  sources: {
    [ESRI_SOURCE_ID]: {
      type: 'raster',
      tiles: [ESRI_TILE_URL],
      tileSize: 256,
      maxzoom: 19,
      attribution: BASEMAP_ATTRIBUTION,
    },
  },
  layers: [{ id: ESRI_SOURCE_ID, type: 'raster', source: ESRI_SOURCE_ID }],
});

// Пустой стиль-заглушка: карта остаётся рабочей без подложки (нет интернета,
// блокировка провайдера) — полигоны и расчёт от тайлов не зависят.
// Возвращаем новый объект на каждый вызов: стиль мутируется экземпляром карты.
const emptyStyle = (): StyleSpecification => ({ version: 8, sources: {}, layers: [] });

// Сколько ждём тайлы подложки, прежде чем показать карту без неё.
const STYLE_TIMEOUT_MS = 12000;

const EMPTY = { type: 'FeatureCollection', features: [] } as const;
const NO_CHANGES: ChangeFeature[] = [];

// Минимальный размер прямоугольника в градусах (~55 м), чтобы случайный
// клик не создавал вырожденную геометрию.
const MIN_RECT_DEG = 0.0005;

// Цвета полигонов изменений: красный — причина подтверждена, янтарный — нет.
const CHANGE_COLORS = {
  confirmed: '#b5372c',
  not_established: '#c98a24',
} as const;

// Углы прямоугольника: ЮЗ, ЮВ, СВ, СЗ. Порядок важен для редактирования.
const cornersOfBbox = (bbox: Bbox): Position[] => {
  const [west, south, east, north] = bbox;
  return [
    [west, south],
    [east, south],
    [east, north],
    [west, north],
  ];
};

const bboxFromCorners = (a: Position, b: Position): Bbox => [
  Math.min(a[0], b[0]),
  Math.min(a[1], b[1]),
  Math.max(a[0], b[0]),
  Math.max(a[1], b[1]),
];

/**
 * Новый bbox при перетаскивании угла: противоположный угол фиксирован,
 * прямоугольник остаётся ось-ориентированным. null — размер меньше guard'а.
 */
const resizeBbox = (bbox: Bbox, index: number, lng: number, lat: number): Bbox | null => {
  const [west, south, east, north] = bbox;
  let next: Bbox;
  switch (index) {
    case 0: // ЮЗ — фиксирован СВ
      next = [Math.min(lng, east), Math.min(lat, north), east, north];
      break;
    case 1: // ЮВ — фиксирован СЗ
      next = [west, Math.min(lat, north), Math.max(lng, west), north];
      break;
    case 2: // СВ — фиксирован ЮЗ
      next = [west, south, Math.max(lng, west), Math.max(lat, south)];
      break;
    default: // СЗ — фиксирован ЮВ
      next = [Math.min(lng, east), south, east, Math.max(lat, south)];
      break;
  }
  if (next[2] - next[0] < MIN_RECT_DEG || next[3] - next[1] < MIN_RECT_DEG) return null;
  return next;
};

const featureOfBbox = (bbox: Bbox) => ({
  type: 'FeatureCollection' as const,
  features: [{ type: 'Feature' as const, properties: {}, geometry: bboxPolygon(bbox) }],
});

const setRectPreview = (map: MapLibreMap, bbox: Bbox | null): void => {
  const source = map.getSource('rect-preview') as GeoJSONSource | undefined;
  if (!source) return;
  source.setData((bbox ? featureOfBbox(bbox) : EMPTY) as never);
};

const setDraftSources = (map: MapLibreMap, points: Position[]): void => {
  const polygon = map.getSource('draft-polygon') as GeoJSONSource | undefined;
  const line = map.getSource('draft-line') as GeoJSONSource | undefined;
  const vertices = map.getSource('draft-points') as GeoJSONSource | undefined;
  if (polygon) {
    // Заливка черновика появляется при ≥3 вершинах: замыкаем кольцо.
    polygon.setData(
      (points.length >= 3
        ? {
            type: 'FeatureCollection',
            features: [
              {
                type: 'Feature',
                properties: {},
                geometry: {
                  type: 'Polygon',
                  coordinates: [[...points, points[0]]],
                },
              },
            ],
          }
        : EMPTY) as never,
    );
  }
  if (line) {
    const features =
      points.length >= 2
        ? [
            {
              type: 'Feature',
              properties: {},
              geometry: { type: 'LineString', coordinates: points },
            },
          ]
        : [];
    line.setData({ type: 'FeatureCollection', features } as never);
  }
  if (vertices) {
    vertices.setData({
      type: 'FeatureCollection',
      features: points.map((point) => ({
        type: 'Feature',
        properties: {},
        geometry: { type: 'Point', coordinates: point },
      })),
    } as never);
  }
};

const boundsOf = (geometries: Geometry[]): [[number, number], [number, number]] | null => {
  const points: Position[] = [];
  const walk = (value: unknown): void => {
    if (!Array.isArray(value)) return;
    if (
      typeof value[0] === 'number' &&
      Number.isFinite(value[0]) &&
      typeof value[1] === 'number' &&
      Number.isFinite(value[1])
    ) {
      points.push([value[0], value[1]]);
      return;
    }
    value.forEach(walk);
  };
  geometries.forEach((geometry) => walk(geometry.coordinates));
  if (points.length === 0) return null;

  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const [x, y] of points) {
    minX = Math.min(minX, x);
    minY = Math.min(minY, y);
    maxX = Math.max(maxX, x);
    maxY = Math.max(maxY, y);
  }
  return [
    [minX, minY],
    [maxX, maxY],
  ];
};

// Отступы авто-фита с учётом панелей: слева на десктопе/планшете
// находится панель управления, поэтому зона не должна уходить под неё.
const fitPadding = (): { top: number; bottom: number; left: number; right: number } =>
  window.innerWidth <= 720
    ? { top: 40, bottom: 40, left: 24, right: 24 }
    : window.innerWidth <= 1024
      ? { top: 60, bottom: 60, left: 340, right: 40 }
      : { top: 70, bottom: 70, left: 380, right: 40 };

export default function MapView({
  aois,
  value,
  onChange,
  readOnly = false,
  selectedIds = [],
  selectableAois = false,
  onAoiToggle,
  changes = NO_CHANGES,
  tool = 'polygon',
  coverage = null,
  focusKey = null,
}: {
  aois: AoiFeature[];
  value: Geometry | null;
  onChange?: (geometry: Geometry | null) => void;
  readOnly?: boolean;
  selectedIds?: string[];
  selectableAois?: boolean;
  onAoiToggle?: (aoiId: string) => void;
  changes?: ChangeFeature[] | null;
  tool?: 'polygon' | 'rectangle';
  coverage?: { requested: Bbox; effective: Bbox; clipped: boolean } | null;
  // Смена ключа явно центрирует карту на текущей геометрии (например, при
  // открытии другого отчёта из истории). null/undefined — без авто-фита.
  focusKey?: string | number | null;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const markersRef = useRef<Marker[]>([]);
  const cornerMarkersRef = useRef<Marker[]>([]);
  const rectBboxRef = useRef<Bbox | null>(null);
  const drawRef = useRef<{ active: boolean; start: Position; current: Position } | null>(null);
  const draftRef = useRef<Position[]>([]);
  const valueRef = useRef(value);
  const onChangeRef = useRef(onChange);
  const readOnlyRef = useRef(readOnly);
  const selectableRef = useRef(selectableAois);
  const onAoiToggleRef = useRef(onAoiToggle);
  const rectModeRef = useRef(tool === 'rectangle');
  // Инструмент, для которого уже выполнен авто-фит. Смена инструмента или
  // первое появление геометрии центрируют карту, последующие правки — нет,
  // иначе перетаскивание углов «прыгало» бы на каждый onChange.
  const autoFitToolRef = useRef<string | null>(null);
  // Последний обработанный focusKey: повторный рендер с тем же ключом камеру не двигает.
  const focusRef = useRef<string | number | null | undefined>(undefined);
  const [ready, setReady] = useState(false);
  // Растёт при каждой перезагрузке стиля (например, офлайн-fallback),
  // чтобы эффекты заново заполнили источники после сброса стиля.
  const [styleVersion, setStyleVersion] = useState(0);
  const [draft, setDraft] = useState<Position[]>([]);
  const [previewArea, setPreviewArea] = useState<number | null>(null);

  valueRef.current = value;
  onChangeRef.current = onChange;
  readOnlyRef.current = readOnly;
  selectableRef.current = selectableAois;
  onAoiToggleRef.current = onAoiToggle;
  rectModeRef.current = tool === 'rectangle';

  useEffect(() => {
    if (!containerRef.current) return;

    const map = new MapLibreMap({
      container: containerRef.current,
      style: basemapStyle(),
      center: [40, 57],
      zoom: 3,
      attributionControl: { compact: true, customAttribution: BASEMAP_ATTRIBUTION },
    });
    mapRef.current = map;
    // Карта доступна в dev и по ?debugMap — для диагностики прод-сборки.
    if (
      import.meta.env.DEV ||
      new URLSearchParams(window.location.search).has('debugMap')
    ) {
      (window as unknown as { __carbonMap?: MapLibreMap }).__carbonMap = map;
    }
    map.addControl(new NavigationControl({ showCompass: false }), 'top-right');
    map.addControl(new ScaleControl({ unit: 'metric' }), 'bottom-right');

    map.on('error', (event) => {
      // Недоступная подложка (тайлы) не должна ронять страницу:
      // полигоны и расчёт от тайлов не зависят — только предупреждаем.
      console.warn(
        'MapLibre: ошибка загрузки подложки —',
        event.error?.message ?? 'неизвестная ошибка',
      );
    });

    // Возвращает оверлеи над растровой подложкой, сохраняя их взаимный порядок.
    // Идемпотентно: если порядок уже верный, moveLayer не вызывается — это
    // важно, т.к. функция висит на частом событии 'idle'.
    const ensureOverlaysOnTop = (): void => {
      const layers = map.getStyle()?.layers ?? [];
      // Растра нет (офлайн-заглушка) — понятие «над подложкой» неприменимо.
      if (!layers.some((layer) => layer.type === 'raster' && layer.source === ESRI_SOURCE_ID)) {
        return;
      }
      // Как только встречаем оверлей под растром, переставляем и все следующие:
      // так блок оверлеев остаётся слитным и сохраняет stacking из массива.
      let reorder = false;
      for (const id of OVERLAY_LAYER_IDS) {
        const current = map.getStyle()?.layers ?? [];
        const index = current.findIndex((layer) => layer.id === id);
        if (index === -1) continue;
        const rasterIndex = current.findIndex(
          (layer) => layer.type === 'raster' && layer.source === ESRI_SOURCE_ID,
        );
        if (rasterIndex === -1) return;
        if (index < rasterIndex) reorder = true;
        if (reorder) map.moveLayer(id);
      }
    };

    // Свои источники и слои живут в стиле карты, поэтому добавляем их после
    // загрузки стиля и повторно — если стиль будет заменён.
    const addOverlays = (): void => {
      // Источники уже есть (дубль load после style.load) — только проверим порядок.
      if (map.getSource('aois')) {
        ensureOverlaysOnTop();
        return;
      }

      map.addSource('aois', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'aois-fill',
        type: 'fill',
        source: 'aois',
        paint: {
          // Выбранные AOI — полупрозрачный оранжевый, остальные — нейтральный серый.
          'fill-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#f59e0b',
            '#9aa7a0',
          ],
          'fill-opacity': [
            'case',
            ['boolean', ['get', 'selected'], false],
            0.35,
            0.08,
          ],
        } as never,
      });
      map.addLayer({
        id: 'aois-line',
        type: 'line',
        source: 'aois',
        paint: {
          'line-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#f59e0b',
            '#9aa7a0',
          ],
          'line-width': [
            'case',
            ['boolean', ['get', 'selected'], false],
            3,
            1.2,
          ],
        } as never,
      });

      // Точки-маркеры AOI: на обзорном зуме сами полигоны занимают пару пикселей.
      map.addSource('aoi-centers', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'aoi-centers-halo',
        type: 'circle',
        source: 'aoi-centers',
        paint: {
          'circle-radius': 16,
          'circle-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#f59e0b',
            '#9aa7a0',
          ],
          'circle-opacity': [
            'case',
            ['boolean', ['get', 'selected'], false],
            0.3,
            0.1,
          ],
        } as never,
      });
      map.addLayer({
        id: 'aoi-centers-dot',
        type: 'circle',
        source: 'aoi-centers',
        paint: {
          // Центры AOI — белые круги с оранжевой (у выбранных) обводкой.
          'circle-radius': 6,
          'circle-color': '#ffffff',
          'circle-stroke-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#f59e0b',
            '#9aa7a0',
          ],
          'circle-stroke-width': 2,
        } as never,
      });

      // Полигоны изменений покрова: рисуем поверх AOI, под контуром запроса.
      // У событий без геометрии остаются только атрибуты — на карту они не попадают.
      map.addSource('changes', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'changes-fill',
        type: 'fill',
        source: 'changes',
        paint: {
          'fill-color': [
            'case',
            ['==', ['get', 'cause_status'], 'confirmed'],
            CHANGE_COLORS.confirmed,
            CHANGE_COLORS.not_established,
          ],
          'fill-opacity': 0.38,
        } as never,
      });
      map.addLayer({
        id: 'changes-line',
        type: 'line',
        source: 'changes',
        paint: {
          'line-color': [
            'case',
            ['==', ['get', 'cause_status'], 'confirmed'],
            CHANGE_COLORS.confirmed,
            CHANGE_COLORS.not_established,
          ],
          'line-width': 1.6,
        } as never,
      });

      map.addSource('query', { type: 'geojson', data: EMPTY });
      // Оболочка выделения для MultiPolygon (несколько AOI): bbox-рамка под
      // точной заливкой. Для одиночного полигона/прямоугольника не нужна.
      map.addSource('query-envelope', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'query-envelope-fill',
        type: 'fill',
        source: 'query-envelope',
        paint: { 'fill-color': '#f59e0b', 'fill-opacity': 0.24 },
      });
      map.addLayer({
        id: 'query-envelope-line',
        type: 'line',
        source: 'query-envelope',
        paint: {
          'line-color': '#f59e0b',
          'line-opacity': 0.85,
          'line-width': 2,
          'line-dasharray': [4, 3],
        },
      });
      map.addLayer({
        id: 'query-fill',
        type: 'fill',
        source: 'query',
        paint: { 'fill-color': '#f59e0b', 'fill-opacity': 0.28 },
      });
      map.addLayer({
        id: 'query-line',
        type: 'line',
        source: 'query',
        paint: { 'line-color': '#f97316', 'line-width': 2 },
      });

      // Превью покрытия источников: запрошенный bbox — полупрозрачный оранжевый,
      // эффективный (после обрезки) — пунктир тёмно-оранжевый.
      map.addSource('coverage-requested', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'coverage-requested-line',
        type: 'line',
        source: 'coverage-requested',
        paint: { 'line-color': '#f59e0b', 'line-width': 2, 'line-opacity': 0.75 },
      });
      map.addSource('coverage-effective', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'coverage-effective-line',
        type: 'line',
        source: 'coverage-effective',
        paint: { 'line-color': '#b45309', 'line-width': 2, 'line-dasharray': [3, 2] },
      });

      // Заливка черновика контура — ниже пунктира и вершин, чтобы они были сверху.
      map.addSource('draft-polygon', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'draft-fill',
        type: 'fill',
        source: 'draft-polygon',
        paint: { 'fill-color': '#f59e0b', 'fill-opacity': 0.28 },
      });
      map.addSource('draft-line', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'draft-line-layer',
        type: 'line',
        source: 'draft-line',
        paint: { 'line-color': '#f97316', 'line-width': 2, 'line-dasharray': [2, 2] },
      });
      map.addSource('draft-points', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'draft-points-layer',
        type: 'circle',
        source: 'draft-points',
        paint: {
          // Вершины свободного контура — белые круги с оранжевой обводкой.
          'circle-radius': 6,
          'circle-color': '#ffffff',
          'circle-stroke-color': '#f97316',
          'circle-stroke-width': 2,
        },
      });

      // Превью прямоугольника при рисовании/перетаскивании углов.
      map.addSource('rect-preview', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'rect-preview-fill',
        type: 'fill',
        source: 'rect-preview',
        paint: { 'fill-color': '#f59e0b', 'fill-opacity': 0.28 },
      });
      map.addLayer({
        id: 'rect-preview-line',
        type: 'line',
        source: 'rect-preview',
        paint: { 'line-color': '#f97316', 'line-width': 2, 'line-dasharray': [2, 2] },
      });

      // Гарантируем, что оверлеи легли над растром уже при первом добавлении.
      ensureOverlaysOnTop();
      setReady(true);
      setStyleVersion((version) => version + 1);
    };

    map.on('style.load', addOverlays);
    map.on('load', addOverlays);
    // Подстраховка от гонки style.load/load: на 'idle' возвращаем порядок,
    // если подложка успела перекрыть оверлеи. При верном порядке — no-op.
    map.on('idle', ensureOverlaysOnTop);

    // Если тайлы подложки не пришли за отведённое время (нет интернета,
    // блокировка провайдера), показываем карту без подложки — оверлеи
    // пересоздадутся на style.load, данные эффекты заполнят заново.
    let basemapTileLoaded = false;
    map.on('sourcedata', (event) => {
      if (event.sourceId === ESRI_SOURCE_ID && event.tile) basemapTileLoaded = true;
    });
    const fallbackTimer = window.setTimeout(() => {
      if (basemapTileLoaded) return;
      console.warn('MapLibre: тайлы подложки не загрузились, карта показана без подложки');
      map.setStyle(emptyStyle(), { diff: false });
    }, STYLE_TIMEOUT_MS);

    // Рисование прямоугольника: drag от угла к противоположному.
    const finishDraw = (): void => {
      const draw = drawRef.current;
      if (!draw?.active) return;
      drawRef.current = null;
      const bbox = bboxFromCorners(draw.start, draw.current);
      setRectPreview(map, null);
      setPreviewArea(null);
      if (bbox[2] - bbox[0] < MIN_RECT_DEG || bbox[3] - bbox[1] < MIN_RECT_DEG) return;
      onChangeRef.current?.(bboxPolygon(bbox));
    };

    map.on('mousedown', (event: MapMouseEvent) => {
      if (!rectModeRef.current || readOnlyRef.current) return;
      if (event.originalEvent.button !== 0) return;
      const point: Position = [event.lngLat.lng, event.lngLat.lat];
      drawRef.current = { active: true, start: point, current: point };
      setPreviewArea(null);
    });

    map.on('mousemove', (event: MapMouseEvent) => {
      const draw = drawRef.current;
      if (!draw?.active) return;
      draw.current = [event.lngLat.lng, event.lngLat.lat];
      const bbox = bboxFromCorners(draw.start, draw.current);
      if (bbox[2] - bbox[0] < MIN_RECT_DEG || bbox[3] - bbox[1] < MIN_RECT_DEG) {
        setRectPreview(map, null);
        setPreviewArea(null);
        return;
      }
      setRectPreview(map, bbox);
      setPreviewArea(geometryAreaHa(bboxPolygon(bbox)));
    });

    map.on('mouseup', (event: MapMouseEvent) => {
      const draw = drawRef.current;
      if (!draw?.active) return;
      draw.current = [event.lngLat.lng, event.lngLat.lat];
      finishDraw();
    });
    // Отпускание мыши вне канваса тоже завершает рисование.
    window.addEventListener('mouseup', finishDraw);

    map.on('click', (event: MapMouseEvent) => {
      // В режиме выбора AOI клик по полигону переключает участок,
      // а не добавляет вершину ручного контура.
      if (selectableRef.current) {
        // Слой появляется только после загрузки стиля — без него клик игнорируем.
        if (!map.getLayer('aois-fill')) return;
        const features = map.queryRenderedFeatures(event.point, {
          layers: ['aois-fill'],
        });
        const aoiId = features[0]?.properties?.aoi_id;
        if (aoiId) onAoiToggleRef.current?.(String(aoiId));
        return;
      }
      // В прямоугольном режиме клик не добавляет вершины свободного контура.
      if (readOnlyRef.current || rectModeRef.current) return;
      const point: Position = [
        Number(event.lngLat.lng.toFixed(6)),
        Number(event.lngLat.lat.toFixed(6)),
      ];
      draftRef.current = [...draftRef.current, point];
      setDraft(draftRef.current);
      setDraftSources(map, draftRef.current);
    });

    return () => {
      window.clearTimeout(fallbackTimer);
      window.removeEventListener('mouseup', finishDraw);
      markersRef.current.forEach((marker) => marker.remove());
      markersRef.current = [];
      cornerMarkersRef.current.forEach((marker) => marker.remove());
      cornerMarkersRef.current = [];
      map.remove();
      mapRef.current = null;
      // setReady(false) намеренно не вызываем: обновление состояния после
      // размонтирования — no-op, а повторный setReady(true) при перезагрузке
      // стиля остаётся источником истины.
    };
  }, []);

  // В прямоугольном режиме drag рисует bbox, поэтому штатный dragPan
  // отключаем; масштабирование колесом и кнопки навигации остаются.
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    if (tool === 'rectangle' && !readOnly) {
      map.dragPan.disable();
    } else {
      map.dragPan.enable();
    }
  }, [tool, readOnly, ready]);

  useEffect(() => {
    const map = mapRef.current;
    if (!ready || !map) return;
    const source = map.getSource('aois') as GeoJSONSource | undefined;
    if (!source) return;

    source.setData({
      type: 'FeatureCollection',
      features: aois.map((aoi) => ({
        type: 'Feature',
        properties: {
          aoi_id: aoi.properties.aoi_id,
          selected: selectedIds.includes(aoi.properties.aoi_id),
        },
        geometry: aoi.geometry,
      })),
    } as never);

    const centers = map.getSource('aoi-centers') as GeoJSONSource | undefined;
    centers?.setData({
      type: 'FeatureCollection',
      // Геометрия без корректных координат центр не получает — пропускаем.
      features: aois.flatMap((aoi) => {
        const point = centroid(aoi.geometry);
        return point
          ? [
              {
                type: 'Feature',
                properties: {
                  aoi_id: aoi.properties.aoi_id,
                  selected: selectedIds.includes(aoi.properties.aoi_id),
                },
                geometry: { type: 'Point', coordinates: point },
              },
            ]
          : [];
      }),
    } as never);

    markersRef.current.forEach((marker) => marker.remove());
    markersRef.current = aois.flatMap((aoi) => {
      const point = centroid(aoi.geometry);
      if (!point) return [];
      const element = document.createElement('div');
      const isSelected = selectedIds.includes(aoi.properties.aoi_id);
      element.className = `map-aoi-label${isSelected ? '' : ' off'}`;
      element.textContent = aoi.properties.aoi_id.replace('RU_', '');
      return [
        new Marker({ element, anchor: 'center' })
          .setLngLat(point)
          .addTo(map),
      ];
    });

    if (!valueRef.current) {
      const bounds = boundsOf(aois.map((aoi) => aoi.geometry));
      if (bounds) {
        map.fitBounds(bounds, { padding: fitPadding(), duration: 0 });
      }
    }
  }, [aois, selectedIds, ready, styleVersion]);

  useEffect(() => {
    const map = mapRef.current;
    if (!ready || !map) return;
    const source = map.getSource('query') as GeoJSONSource | undefined;
    if (!source) return;

    source.setData(
      value
        ? {
            type: 'FeatureCollection',
            features: [
              { type: 'Feature', properties: {}, geometry: value },
            ],
          }
        : EMPTY,
    );

    // Оболочка выделения нужна только для MultiPolygon (несколько AOI):
    // для одиночного полигона/прямоугольника точная заливка уже видна.
    const envelope = map.getSource('query-envelope') as GeoJSONSource | undefined;
    if (envelope) {
      const bbox = value?.type === 'MultiPolygon' ? geometryBbox(value) : null;
      envelope.setData((bbox ? featureOfBbox(bbox) : EMPTY) as never);
    }

    if (value) {
      // Авто-фит только при первом появлении геометрии или смене инструмента:
      // правки контура (drag углов) не должны каждый раз переснимать камеру.
      if (autoFitToolRef.current !== tool) {
        const bounds = boundsOf([value]);
        if (bounds) {
          autoFitToolRef.current = tool;
          map.fitBounds(bounds, { padding: fitPadding(), duration: 400, maxZoom: 13 });
        }
      }
    }
  }, [value, tool, ready, styleVersion]);

  // Явное центрирование при смене focusKey (например, открыли другой отчёт):
  // правки контура (drag углов) focusKey не меняют, поэтому камера не прыгает.
  useEffect(() => {
    const map = mapRef.current;
    if (!ready || !map) return;
    if (focusKey === null || focusKey === undefined) {
      focusRef.current = focusKey;
      return;
    }
    if (focusRef.current === focusKey) return;
    focusRef.current = focusKey;
    const geometry = valueRef.current;
    const bounds = geometry ? boundsOf([geometry]) : null;
    if (bounds) map.fitBounds(bounds, { padding: fitPadding(), duration: 400, maxZoom: 13 });
  }, [focusKey, ready, styleVersion]);

  useEffect(() => {
    const map = mapRef.current;
    if (!ready || !map) return;
    const source = map.getSource('changes') as GeoJSONSource | undefined;
    if (!source) return;
    // geometry === null — событие без полигона: не падаем, показываем его в таблице.
    const features = (changes ?? []).flatMap((feature) =>
      feature.geometry
        ? [
            {
              type: 'Feature',
              properties: { cause_status: feature.properties.cause_status },
              geometry: feature.geometry,
            },
          ]
        : [],
    );
    source.setData({ type: 'FeatureCollection', features } as never);
  }, [changes, ready, styleVersion]);

  // Контуры покрытия: запрошенный (сплошной) и эффективный (пунктир).
  useEffect(() => {
    const map = mapRef.current;
    if (!ready || !map) return;
    const requested = map.getSource('coverage-requested') as GeoJSONSource | undefined;
    const effective = map.getSource('coverage-effective') as GeoJSONSource | undefined;
    if (!requested || !effective) return;
    // Вырожденный bbox (нулевая площадь, битые числа) не рисуем.
    requested.setData(
      (coverage && isValidBbox(coverage.requested) ? featureOfBbox(coverage.requested) : EMPTY) as never,
    );
    effective.setData(
      (coverage && isValidBbox(coverage.effective) ? featureOfBbox(coverage.effective) : EMPTY) as never,
    );
  }, [coverage, ready, styleVersion]);

  // Четыре draggable-угла прямоугольника. Перетаскивание угла меняет bbox
  // (противоположный угол фиксирован), после dragend значение уходит наверх.
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;

    cornerMarkersRef.current.forEach((marker) => marker.remove());
    cornerMarkersRef.current = [];
    rectBboxRef.current = null;
    if (!ready || tool !== 'rectangle' || readOnly) return;

    const bbox = geometryBbox(value);
    if (!bbox) return;
    rectBboxRef.current = bbox;

    const apply = (marker: Marker, index: number, commit: boolean): void => {
      const base = rectBboxRef.current;
      if (!base) return;
      const { lng, lat } = marker.getLngLat();
      const next = resizeBbox(base, index, lng, lat);
      if (!next) {
        if (commit) {
          // Слишком маленький bbox: возвращаем угол на прежнее место.
          marker.setLngLat(cornersOfBbox(base)[index]);
          setRectPreview(map, null);
          setPreviewArea(null);
        }
        return;
      }
      rectBboxRef.current = next;
      const nextCorners = cornersOfBbox(next);
      cornerMarkersRef.current.forEach((other, otherIndex) => {
        if (otherIndex === index) return;
        other.setLngLat(nextCorners[otherIndex]);
      });
      if (commit) {
        setRectPreview(map, null);
        setPreviewArea(null);
        onChangeRef.current?.(bboxPolygon(next));
      } else {
        setRectPreview(map, next);
        setPreviewArea(geometryAreaHa(bboxPolygon(next)));
      }
    };

    cornerMarkersRef.current = cornersOfBbox(bbox).map((corner, index) => {
      const element = document.createElement('div');
      element.className = 'map-corner';
      element.title = 'Перетащите угол';
      const marker = new Marker({ element, draggable: true, anchor: 'center' })
        .setLngLat(corner)
        .addTo(map);
      marker.on('drag', () => apply(marker, index, false));
      marker.on('dragend', () => apply(marker, index, true));
      return marker;
    });
  }, [value, tool, readOnly, ready, styleVersion]);

  const finish = () => {
    if (draftRef.current.length < 3) return;
    const ring: Position[] = [...draftRef.current, draftRef.current[0]];
    onChangeRef.current?.({ type: 'Polygon', coordinates: [ring] });
    draftRef.current = [];
    setDraft([]);
    const map = mapRef.current;
    if (map) setDraftSources(map, []);
  };

  const clear = () => {
    draftRef.current = [];
    setDraft([]);
    drawRef.current = null;
    setPreviewArea(null);
    const map = mapRef.current;
    if (map) {
      setDraftSources(map, []);
      setRectPreview(map, null);
    }
    onChangeRef.current?.(null);
  };

  const changePolygons = (changes ?? []).filter((feature) => feature.geometry !== null).length;
  const rectangleArea = tool === 'rectangle' ? (previewArea ?? geometryAreaHa(value)) : null;

  return (
    <div className="map-wrap">
      <div className="map3d" ref={containerRef} />
      {!readOnly && (
        <div className="map-toolbar">
          {tool === 'rectangle' ? (
            <>
              <button
                type="button"
                className="map-btn"
                onClick={clear}
                disabled={!value && draft.length === 0}
              >
                Очистить
              </button>
              <span className="map-hint">перетащите по карте — прямоугольник; углы можно двигать</span>
            </>
          ) : (
            <>
              <button
                type="button"
                className="map-btn"
                onClick={finish}
                disabled={draft.length < 3}
              >
                Завершить
              </button>
              <button
                type="button"
                className="map-btn"
                onClick={clear}
                disabled={!value && draft.length === 0}
              >
                Очистить
              </button>
              <span className="map-hint">клик по карте — вершина</span>
            </>
          )}
        </div>
      )}
      {!readOnly && tool === 'polygon' && draft.length > 0 && (
        <div className="map-status">вершин: {draft.length}</div>
      )}
      {!readOnly && tool === 'rectangle' && rectangleArea !== null && (
        <div className="map-status">
          площадь: {rectangleArea.toFixed(1)} га · углов: {value ? 4 : 0}
        </div>
      )}
      {changePolygons > 0 && (
        <div className="map-legend">
          <span>
            <i style={{ background: CHANGE_COLORS.confirmed }} />
            изменение (причина подтверждена)
          </span>
          <span>
            <i style={{ background: CHANGE_COLORS.not_established }} />
            причина не установлена
          </span>
        </div>
      )}
    </div>
  );
}
