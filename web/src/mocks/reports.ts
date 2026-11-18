import sample from './sample_report.json';
import type { MethodologyInfo, Report, Status } from '../types';

// Демо-данные: валидный отчёт контракта v1.2 (как в tests/fixtures).
const base = sample as unknown as Report;

// Оговорки методики общие для демо-отчётов; в 1.2 поле необязательное.
const baseMethodology: MethodologyInfo = base.methodology ?? {
  method: null,
  assumptions: [],
  limitations: [],
  disclaimer:
    'Оценка носит сценарный характер и не является отчётом по стандарту VCS.',
};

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
  warnings: base.warnings ?? [],
  methodology: baseMethodology,
};

export const reportOk: Report = {
  ...base,
  calc_id: 'demo-ok',
  status: 'ok',
  status_reason: null,
  input: { ...base.input, year_end: 2024 },
  units: {
    ...base.units,
    // Горизонт 2019–2024: те же ставки, но без экстраполяции на 2029 год.
    potential_units: 13095,
    buffer_t_co2e: 2310.946,
    r_adj_t_co2e: 15406.31,
    delta_c_tc_total: -4001.65,
    delta_c_tc_ha: -1.45435,
    r_t_co2e: 14672.676,
    h_t_co2e: 733.634,
    h_over_r: 0.05,
    unc_share: 0.05,
    v_low_rub: 6547500,
    v_base_rub: 19642500,
    v_high_rub: 52380000,
  },
  yearly: {
    points: points2024,
    cumulative_delta_tc_ha: cumulativeDelta2024,
    cumulative_emissions_t_co2e: cumulativeEmissions2024,
  },
  dates: { ...base.dates, scenario_end_year: 2024 },
  warnings: [],
  methodology: baseMethodology,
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
    suitable_area_ha: null,
    suitable_data_share: null,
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
    e_t_co2e_ha_yr: null,
    delta_c_tc_total: null,
    delta_c_tc_ha: null,
    r_t_co2e: null,
    h_t_co2e: null,
    h_over_r: null,
    unc_share: null,
    v_low_rub: null,
    v_base_rub: null,
    v_high_rub: null,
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
  warnings: ['расчёт не выполнен: исходные данные AOI недоступны'],
  methodology: {
    ...baseMethodology,
    limitations: [
      ...baseMethodology.limitations,
      'без данных AOI запас и потенциальные единицы не рассчитываются',
    ],
  },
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

// История в демо-режиме: демонстрационные строки вместо ответа GET /calcs.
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
