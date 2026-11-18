import type { Geometry, Report, Status } from '../types';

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

export const postCalculate = (payload: CalculatePayload): Promise<Report> =>
  request<Report>('/calculate', { method: 'POST', body: JSON.stringify(payload) });

export const isStatus = (value: string): value is Status =>
  value === 'ok' || value === 'partial' || value === 'failed';
