import type { Bbox, Geometry, PolygonGeometry, Position } from '../types';

const EARTH_RADIUS_M = 6371008.8;

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);

const toRad = (degrees: number): number => (degrees * Math.PI) / 180;

/** Точка GeoJSON: минимум два конечных числа [lon, lat]. */
export const isPosition = (value: unknown): value is Position =>
  Array.isArray(value) &&
  value.length >= 2 &&
  isFiniteNumber(value[0]) &&
  isFiniteNumber(value[1]);

/** Кольцо: минимум 4 точки, каждая — корректная позиция. */
export const isRing = (value: unknown): value is Position[] =>
  Array.isArray(value) && value.length >= 4 && value.every(isPosition);

/** Координаты полигона: непустой массив колец. */
export const isPolygonCoordinates = (value: unknown): value is Position[][] =>
  Array.isArray(value) && value.length >= 1 && value.every(isRing);

/**
 * Строгая проверка GeoJSON Polygon/MultiPolygon: одной строки `type` мало,
 * `coordinates` должна быть массивом нужной вложенности с конечными числами.
 */
export const isGeometry = (value: unknown): value is Geometry => {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as { type?: unknown; coordinates?: unknown };
  if (candidate.type === 'Polygon') {
    return isPolygonCoordinates(candidate.coordinates);
  }
  if (candidate.type === 'MultiPolygon') {
    return (
      Array.isArray(candidate.coordinates) &&
      candidate.coordinates.length >= 1 &&
      candidate.coordinates.every(isPolygonCoordinates)
    );
  }
  return false;
};

// Площадь кольца в м² по сферической формуле для координат EPSG:4326.
// Некорректные данные дают 0, а не исключение.
export const ringAreaM2 = (ring: unknown): number => {
  if (!Array.isArray(ring) || ring.length < 3 || !ring.every(isPosition)) return 0;
  const points = ring as Position[];
  let sum = 0;
  for (let i = 0; i < points.length; i += 1) {
    const [lon1, lat1] = points[i];
    const [lon2, lat2] = points[(i + 1) % points.length];
    sum += toRad(lon2 - lon1) * (2 + Math.sin(toRad(lat1)) + Math.sin(toRad(lat2)));
  }
  const area = Math.abs((sum * EARTH_RADIUS_M * EARTH_RADIUS_M) / 2);
  return Number.isFinite(area) ? area : 0;
};

// Первое кольцо — внешнее, остальные — дыры.
export const polygonAreaM2 = (rings: unknown): number => {
  if (!Array.isArray(rings) || rings.length === 0) return 0;
  const [outer, ...holes] = rings;
  if (!isRing(outer)) return 0;
  const holesArea = holes.reduce<number>(
    (total, hole) => total + (isRing(hole) ? ringAreaM2(hole) : 0),
    0,
  );
  return Math.max(0, ringAreaM2(outer) - holesArea);
};

/** Площадь геометрии в гектарах; null — если геометрия отсутствует/невалидна. */
export const geometryAreaHa = (geometry: Geometry | null): number | null => {
  if (!geometry || !isGeometry(geometry)) return null;
  const areaM2 =
    geometry.type === 'Polygon'
      ? polygonAreaM2(geometry.coordinates)
      : geometry.coordinates.reduce((total, polygon) => total + polygonAreaM2(polygon), 0);
  const ha = areaM2 / 10000;
  return Number.isFinite(ha) ? ha : 0;
};

/**
 * Средняя точка внешнего кольца. Возвращает null, если корректных
 * координат нет — вызывающая сторона пропускает такой маркер.
 */
export const centroid = (geometry: Geometry): Position | null => {
  const coords = geometry.coordinates as unknown;
  let ringCandidate: unknown;
  if (geometry.type === 'Polygon') {
    ringCandidate = Array.isArray(coords) ? coords[0] : undefined;
  } else {
    const first = Array.isArray(coords) ? coords[0] : undefined;
    ringCandidate = Array.isArray(first) ? first[0] : undefined;
  }
  if (!Array.isArray(ringCandidate)) return null;

  // Нечисловые/нефинитные точки пропускаем.
  const points = ringCandidate.filter(isPosition);
  if (points.length === 0) return null;

  // Замыкающую точку не учитываем дважды.
  const [first, last] = [points[0], points[points.length - 1]];
  const closed = points.length > 1 && first[0] === last[0] && first[1] === last[1];
  const sample = closed ? points.slice(0, -1) : points;
  if (sample.length === 0) return null;

  const sum = sample.reduce<[number, number]>(
    (acc, point) => [acc[0] + point[0], acc[1] + point[1]],
    [0, 0],
  );
  const lng = sum[0] / sample.length;
  const lat = sum[1] / sample.length;
  return Number.isFinite(lng) && Number.isFinite(lat) ? [lng, lat] : null;
};

/**
 * Корректный невырожденный bbox [w, s, e, n]: 4 конечных числа и площадь > 0.
 * Нужен, чтобы не рисовать нулевые/битые контуры покрытия.
 */
export const isValidBbox = (bbox: Bbox | null | undefined): bbox is Bbox =>
  Array.isArray(bbox) &&
  bbox.length === 4 &&
  bbox.every(isFiniteNumber) &&
  bbox[2] > bbox[0] &&
  bbox[3] > bbox[1];

/** Кольцо прямоугольника (5 точек, замкнутое) из bbox [w, s, e, n]. */
export const bboxRing = (bbox: Bbox): Position[] => {
  const [west, south, east, north] = bbox;
  return [
    [west, south],
    [east, south],
    [east, north],
    [west, north],
    [west, south],
  ];
};

/** GeoJSON Polygon прямоугольника по bbox. */
export const bboxPolygon = (bbox: Bbox): PolygonGeometry => ({
  type: 'Polygon',
  coordinates: [bboxRing(bbox)],
});

/**
 * bbox (WGS84) геометрии любого типа; null — если координат нет.
 * Используется для превью покрытия и прямоугольного инструмента.
 */
export const geometryBbox = (geometry: Geometry | null): Bbox | null => {
  if (!geometry) return null;
  const points: Position[] = [];
  const walk = (value: unknown): void => {
    if (!Array.isArray(value)) return;
    if (isPosition(value)) {
      points.push(value);
      return;
    }
    value.forEach(walk);
  };
  walk(geometry.coordinates);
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
  return Number.isFinite(minX) ? [minX, minY, maxX, maxY] : null;
};
