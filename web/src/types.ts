export type Status = 'ok' | 'partial' | 'failed';

export type Position = [number, number];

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
  current_tc_ha: number | null;
  area_ha: number;
  total_tc: number | null;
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

export interface SourceInfo {
  name: string;
  version: string;
  sha256: string;
  date: string;
  uri?: string | null;
}

export interface Report {
  calc_id: string;
  status: Status;
  status_reason: string | null;
  input: {
    aoi_ids: string[];
    area_ha: number;
    year_start: number;
    year_end: number;
    geometry?: Geometry | null;
  };
  stock: {
    current_tc_ha: number | null;
    year: number;
    pool: string;
    total_tc: number | null;
    by_aoi: AoiStock[];
  };
  uncertainty: {
    lower: number;
    upper: number;
    label: string;
    is_scenario: boolean;
    unit: string;
  };
  units: {
    potential_units: number;
    buffer_t_co2e: number | null;
    r_adj_t_co2e: number | null;
  };
  yearly: {
    points: YearlyPoint[];
    cumulative_delta_tc_ha: number;
    cumulative_emissions_t_co2e: number;
  };
  changes_geojson: {
    type: 'FeatureCollection';
    features: Array<{ geometry: unknown; properties: ChangeProps }>;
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
}
