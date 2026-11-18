import sample from './sample_report.json';
import type { Report, Status } from '../types';

// Демо-данные: валидный отчёт контракта v1.1 из tests/fixtures.
const base = sample as unknown as Report;

const points2024 = base.yearly.points.filter((point) => point.year <= 2024);
const cumulativeDelta2024 =
  points2024.length > 0
    ? points2024[points2024.length - 1].stock_tc_ha - points2024[0].stock_tc_ha
    : 0;
const cumulativeEmissions2024 = points2024.reduce(
  (sum, point) => sum + point.emissions_t_co2e,
  0,
);

export const reportPartial: Report = {
  ...base,
  calc_id: 'demo-partial',
};

export const reportOk: Report = {
  ...base,
  calc_id: 'demo-ok',
  status: 'ok',
  status_reason: null,
  input: { ...base.input, year_end: 2024 },
  yearly: {
    points: points2024,
    cumulative_delta_tc_ha: cumulativeDelta2024,
    cumulative_emissions_t_co2e: cumulativeEmissions2024,
  },
  dates: { ...base.dates, scenario_end_year: 2024 },
};

export const reportFailed: Report = {
  ...base,
  calc_id: 'demo-failed',
  status: 'failed',
  status_reason:
    "не удалось прочитать полигоны AOI: [Errno 2] No such file or directory: '/app/app/data/areas.geojson'",
  stock: {
    current_tc_ha: null,
    year: 2024,
    pool: 'AGB',
    total_tc: null,
    by_aoi: [],
  },
  uncertainty: {
    lower: 0,
    upper: 0,
    label: 'нет данных',
    is_scenario: false,
    unit: 'т CO2-экв.',
  },
  units: {
    ...base.units,
    potential_units: 0,
    buffer_t_co2e: null,
    r_adj_t_co2e: null,
  },
  yearly: {
    points: [],
    cumulative_delta_tc_ha: 0,
    cumulative_emissions_t_co2e: 0,
  },
  changes_geojson: { type: 'FeatureCollection', features: [] },
  sources: [
    {
      name: 'Данные расчёта недоступны',
      version: 'н/д',
      sha256: '0'.repeat(64),
      date: base.dates.computed_at.slice(0, 10),
    },
  ],
};

export const reportFor = (status: Status): Report => {
  if (status === 'ok') return reportOk;
  if (status === 'failed') return reportFailed;
  return reportPartial;
};

export interface HistoryRow {
  id: string;
  status: Status;
  date: string;
  aois: string[];
  area: number;
  units: number;
  years: string;
}

// История в демо-режиме: реальный GET /calcs в API пока не реализован.
export const history: HistoryRow[] = [
  {
    id: 'demo-partial',
    status: 'partial',
    date: '2026-11-18T12:00:00Z',
    aois: ['RU_TVER_01', 'RU_VOLOGDA_02', 'RU_MORDOVIA_03', 'RU_MORDOVIA_04'],
    area: 2751.5,
    units: 25529,
    years: '2019–2029',
  },
  {
    id: 'demo-ok',
    status: 'ok',
    date: '2026-11-12T09:40:00Z',
    aois: ['RU_TVER_01', 'RU_VOLOGDA_02'],
    area: 2180.75,
    units: 18420,
    years: '2019–2024',
  },
  {
    id: 'demo-failed',
    status: 'failed',
    date: '2026-11-05T16:15:00Z',
    aois: ['RU_MORDOVIA_03'],
    area: 450,
    units: 0,
    years: '2029–2031',
  },
  {
    id: 'demo-tver-2024',
    status: 'partial',
    date: '2026-10-28T11:05:00Z',
    aois: ['RU_TVER_01'],
    area: 1200.5,
    units: 9210,
    years: '2019–2024',
  },
  {
    id: 'demo-vologda-2024',
    status: 'partial',
    date: '2026-10-21T14:30:00Z',
    aois: ['RU_VOLOGDA_02'],
    area: 980.25,
    units: 7450,
    years: '2019–2024',
  },
  {
    id: 'demo-mordovia-2024',
    status: 'ok',
    date: '2026-10-14T10:20:00Z',
    aois: ['RU_MORDOVIA_03', 'RU_MORDOVIA_04'],
    area: 570.75,
    units: 4110,
    years: '2019–2024',
  },
];

export const AOI_IDS = [
  'RU_TVER_01',
  'RU_VOLOGDA_02',
  'RU_MORDOVIA_03',
  'RU_MORDOVIA_04',
];
