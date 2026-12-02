import type { Bbox, Geometry, Report, Status } from '../types';

export interface CalcSummaryDto {
  calc_id: string;
  status: string;
  status_reason: string | null;
  created_at: string | null;
  area_ha: number | null;
  aoi_ids: string[];
  year_start: number | null;
  year_end: number | null;
  potential_units: number;
}

export interface CalcListDto {
  items: CalcSummaryDto[];
  total: number;
  limit: number;
  offset: number;
}

export interface JobCreatedDto {
  job_id: string;
  status: string;
}

export interface JobInfoDto {
  job_id: string;
  status: 'queued' | 'running' | 'ok' | 'failed';
  calc_id: string | null;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface AoiDto {
  aoi_id: string;
  area_ha: number;
  geometry: Geometry | null;
}

export interface CalculatePayload {
  geometry: Geometry;
  year_start: number;
  year_end: number;
  aoi_ids?: string[];
}

export interface CoverageProductDto {
  source_id: string;
  available: boolean;
  // Бэкенд (/coverage) всегда отдаёт 4 числа [w, s, e, n] — null не бывает.
  bbox: Bbox;
}

// Ответ /coverage (GET по bbox и POST по геометрии). Если эндпоинт ещё не
// реализован (404), клиент просто скрывает превью обрезки — интерфейс не падает.
export interface CoverageDto {
  requested_bbox: Bbox;
  effective_bbox: Bbox;
  clipped: boolean;
  products: CoverageProductDto[];
  warnings: string[];
}

const BASE = '/api';

async function errorMessage(response: Response): Promise<string> {
  try {
    const body = await response.json();
    const detail = body?.detail;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      return detail
        .map((item) => (typeof item?.msg === 'string' ? item.msg : JSON.stringify(item)))
        .join('; ');
    }
  } catch {
    // тело не JSON — остаётся код ответа
  }
  return `HTTP ${response.status}`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    headers: { Accept: 'application/json', ...(init?.body ? { 'Content-Type': 'application/json' } : {}) },
    ...init,
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response));
  }
  return (await response.json()) as T;
}

export const fetchCalcs = (limit = 50): Promise<CalcListDto> =>
  request<CalcListDto>(`/calcs?limit=${limit}`);

export const fetchAoi = (): Promise<{ items: AoiDto[] }> =>
  request<{ items: AoiDto[] }>('/aoi');

export const fetchReport = (calcId: string): Promise<Report> =>
  request<Report>(`/calc/${calcId}`);

export const postCalculate = (
  payload: CalculatePayload,
  signal?: AbortSignal,
): Promise<Report> =>
  request<Report>('/calculate', { method: 'POST', body: JSON.stringify(payload), signal });

export const postCalculateAsync = (
  payload: CalculatePayload,
): Promise<JobCreatedDto> =>
  request<JobCreatedDto>('/calculate/async', {
    method: 'POST',
    body: JSON.stringify(payload),
  });

export const fetchJob = (jobId: string, signal?: AbortSignal): Promise<JobInfoDto> =>
  request<JobInfoDto>(`/jobs/${jobId}`, { signal });

// Покрытие источников по фактической геометрии (POST /coverage). В отличие от
// bbox, мульти-AOI не даёт ложного clipped из-за промежутков между участками.
// Ошибки (404/сеть) обрабатывает вызывающая сторона.
export const fetchCoverageGeometry = (
  geometry: Geometry,
  signal?: AbortSignal,
): Promise<CoverageDto> =>
  request<CoverageDto>('/coverage', {
    method: 'POST',
    body: JSON.stringify({ geometry }),
    signal,
  });

// Покрытие источников по bbox (GET /coverage) — резервный путь для
// прямоугольника, где bbox совпадает с геометрией. Ошибки (404/сеть)
// обрабатывает вызывающая сторона: превью обрезки в этом случае не показывается.
export const fetchCoverage = (bbox: Bbox, signal?: AbortSignal): Promise<CoverageDto> => {
  const [west, south, east, north] = bbox;
  const query = new URLSearchParams({
    west: String(west),
    south: String(south),
    east: String(east),
    north: String(north),
  });
  return request<CoverageDto>(`/coverage?${query.toString()}`, { signal });
};

export const isStatus = (value: string): value is Status =>
  value === 'ok' || value === 'partial' || value === 'failed';
