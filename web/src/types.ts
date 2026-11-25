export type Status = 'ok' | 'partial' | 'failed';

export type Position = [number, number];

// Ось-ориентированный bbox в WGS84: [запад, юг, восток, север].
export type Bbox = [number, number, number, number];

export interface PolygonGeometry {
  type: 'Polygon';
  coordinates: Position[][];
}

export interface MultiPolygonGeometry {
  type: 'MultiPolygon';
  coordinates: Position[][][];
}

export type Geometry = PolygonGeometry | MultiPolygonGeometry;

export interface AoiFeature {
  type: 'Feature';
  properties: { aoi_id: string; name?: string; area_ha: number };
  geometry: Geometry;
}

export interface AoiStock {
  aoi_id: string;
  // В контракте 1.2 поля обязательны и не равны null (непустой запас по AOI).
  current_tc_ha: number;
  area_ha: number;
  total_tc: number;
}

export interface YearlyPoint {
  year: number;
  stock_tc_ha: number;
  delta_tc_ha: number;
  emissions_t_co2e: number;
}

export interface ChangeProps {
  area_ha: number;
  date_min: string;
  date_max: string;
  delta_c_tc: number;
  share_of_total: number;
  cause_status: 'confirmed' | 'not_established';
  evidence: string[];
}

export interface ChangeFeature {
  type: 'Feature';
  // Контракт 1.2: геометрия необязательна — событие может быть только в атрибутах.
  geometry: Geometry | null;
  properties: ChangeProps;
}

export interface SourceInfo {
  name: string;
  version: string;
  sha256: string;
  date: string;
  uri?: string | null;
}

export interface InputInfo {
  aoi_ids: string[];
  area_ha: number;
  year_start: number;
  year_end: number;
  geometry?: Geometry | null;
}

export interface StockInfo {
  current_tc_ha: number | null;
  year: number;
  pool: string;
  total_tc: number | null;
  by_aoi: AoiStock[];
  // Контракт 1.2: площадь с пригодными данными и её доля от input.area_ha.
  suitable_area_ha?: number | null;
  suitable_data_share?: number | null;
}

export interface UncertaintyInfo {
  lower: number;
  upper: number;
  label: string;
  is_scenario: boolean;
  unit: string;
}

export interface UnitsInfo {
  agb: string;
  stock: string;
  emissions: string;
  area: string;
  unit: string;
  potential_units: number;
  buffer_t_co2e: number | null;
  r_adj_t_co2e: number | null;
  // Контракт 1.2: технические величины, необязательные для старых отчётов.
  e_t_co2e_ha_yr?: number | null;
  delta_c_tc_total?: number | null;
  delta_c_tc_ha?: number | null;
  r_t_co2e?: number | null;
  h_t_co2e?: number | null;
  h_over_r?: number | null;
  unc_share?: number | null;
  v_low_rub?: number | null;
  v_base_rub?: number | null;
  v_high_rub?: number | null;
}

export interface MethodologyInfo {
  method?: string | null;
  assumptions: string[];
  limitations: string[];
  disclaimer: string;
}

export interface Report {
  calc_id: string;
  status: Status;
  status_reason: string | null;
  input: InputInfo;
  stock: StockInfo;
  uncertainty: UncertaintyInfo;
  units: UnitsInfo;
  yearly: {
    points: YearlyPoint[];
    cumulative_delta_tc_ha: number;
    cumulative_emissions_t_co2e: number;
  };
  changes_geojson: {
    type: 'FeatureCollection';
    features: ChangeFeature[];
  };
  sources: SourceInfo[];
  dates: {
    computed_at: string;
    history_start_year: number;
    history_end_year: number;
    scenario_end_year: number;
  };
  params: {
    c_to_co2: number;
    unc_threshold: number;
    buffer_share: number;
    issue_share: number;
    price_low: number | null;
    price_base: number | null;
    price_high: number | null;
    cf_agb: number;
    unc_stop_ratio: number;
    lk: number;
  };
  schema_version: string;
  // Контракт 1.2: предупреждения и оговорки методики (необязательны).
  warnings?: string[];
  methodology?: MethodologyInfo | null;
}
