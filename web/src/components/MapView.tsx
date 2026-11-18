import { useEffect, useRef, useState } from 'react';
import {
  Map as MapLibreMap,
  Marker,
  NavigationControl,
  ScaleControl,
  type GeoJSONSource,
  type MapMouseEvent,
  type StyleSpecification,
} from 'maplibre-gl';
import 'maplibre-gl/dist/maplibre-gl.css';
import type { AoiFeature, Geometry, Position } from '../types';

const OSM_STYLE: StyleSpecification = {
  version: 8,
  sources: {
    osm: {
      type: 'raster',
      tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
      tileSize: 256,
      attribution: '© OpenStreetMap contributors',
    },
  },
  layers: [{ id: 'osm', type: 'raster', source: 'osm' }],
};

const EMPTY = { type: 'FeatureCollection', features: [] } as const;

const centroid = (geometry: Geometry): Position => {
  const ring =
    geometry.type === 'Polygon'
      ? geometry.coordinates[0] ?? []
      : geometry.coordinates[0]?.[0] ?? [];
  const points = ring.length > 1 ? ring.slice(0, -1) : ring;
  if (points.length === 0) return [0, 0];
  const [lng, lat] = points.reduce(
    (acc, point) => [acc[0] + point[0], acc[1] + point[1]],
    [0, 0],
  );
  return [lng / points.length, lat / points.length];
};

const boundsOf = (geometries: Geometry[]): [[number, number], [number, number]] | null => {
  const points: Position[] = [];
  const walk = (value: unknown): void => {
    if (!Array.isArray(value)) return;
    if (typeof value[0] === 'number' && typeof value[1] === 'number') {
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

const setDraftSources = (map: MapLibreMap, points: Position[]): void => {
  const line = map.getSource('draft-line') as GeoJSONSource | undefined;
  const vertices = map.getSource('draft-points') as GeoJSONSource | undefined;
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

export default function MapView({
  aois,
  value,
  onChange,
  readOnly = false,
  selectedIds = [],
  selectableAois = false,
  onAoiToggle,
}: {
  aois: AoiFeature[];
  value: Geometry | null;
  onChange?: (geometry: Geometry | null) => void;
  readOnly?: boolean;
  selectedIds?: string[];
  selectableAois?: boolean;
  onAoiToggle?: (aoiId: string) => void;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const markersRef = useRef<Marker[]>([]);
  const draftRef = useRef<Position[]>([]);
  const valueRef = useRef(value);
  const onChangeRef = useRef(onChange);
  const readOnlyRef = useRef(readOnly);
  const selectableRef = useRef(selectableAois);
  const onAoiToggleRef = useRef(onAoiToggle);
  const [ready, setReady] = useState(false);
  const [draft, setDraft] = useState<Position[]>([]);

  valueRef.current = value;
  onChangeRef.current = onChange;
  readOnlyRef.current = readOnly;
  selectableRef.current = selectableAois;
  onAoiToggleRef.current = onAoiToggle;

  useEffect(() => {
    if (!containerRef.current) return;

    const map = new MapLibreMap({
      container: containerRef.current,
      style: OSM_STYLE,
      center: [40, 57],
      zoom: 3,
      attributionControl: { compact: true },
    });
    mapRef.current = map;
    if (import.meta.env.DEV) {
      (window as unknown as { __carbonMap?: MapLibreMap }).__carbonMap = map;
    }
    map.addControl(new NavigationControl({ showCompass: false }), 'top-right');
    map.addControl(new ScaleControl({ unit: 'metric' }), 'bottom-right');

    map.on('load', () => {
      map.addSource('aois', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'aois-fill',
        type: 'fill',
        source: 'aois',
        paint: {
          'fill-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#2f8a63',
            '#9aa7a0',
          ],
          'fill-opacity': [
            'case',
            ['boolean', ['get', 'selected'], false],
            0.32,
            0.1,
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
            '#1e6b4a',
            '#9aa7a0',
          ],
          'line-width': [
            'case',
            ['boolean', ['get', 'selected'], false],
            2.2,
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
          'circle-radius': 11,
          'circle-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#2f8a63',
            '#9aa7a0',
          ],
          'circle-opacity': 0.16,
        } as never,
      });
      map.addLayer({
        id: 'aoi-centers-dot',
        type: 'circle',
        source: 'aoi-centers',
        paint: {
          'circle-radius': 5,
          'circle-color': [
            'case',
            ['boolean', ['get', 'selected'], false],
            '#2f8a63',
            '#9aa7a0',
          ],
          'circle-stroke-color': '#ffffff',
          'circle-stroke-width': 2,
        } as never,
      });

      map.addSource('query', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'query-fill',
        type: 'fill',
        source: 'query',
        paint: { 'fill-color': '#b7791f', 'fill-opacity': 0.16 },
      });
      map.addLayer({
        id: 'query-line',
        type: 'line',
        source: 'query',
        paint: { 'line-color': '#a8641a', 'line-width': 2 },
      });

      map.addSource('draft-line', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'draft-line-layer',
        type: 'line',
        source: 'draft-line',
        paint: { 'line-color': '#a8641a', 'line-width': 2, 'line-dasharray': [2, 2] },
      });
      map.addSource('draft-points', { type: 'geojson', data: EMPTY });
      map.addLayer({
        id: 'draft-points-layer',
        type: 'circle',
        source: 'draft-points',
        paint: {
          'circle-radius': 4,
          'circle-color': '#ffffff',
          'circle-stroke-color': '#a8641a',
          'circle-stroke-width': 2,
        },
      });

      map.on('click', (event: MapMouseEvent) => {
        // В режиме выбора AOI клик по полигону переключает участок,
        // а не добавляет вершину ручного контура.
        if (selectableRef.current) {
          const features = map.queryRenderedFeatures(event.point, {
            layers: ['aois-fill'],
          });
          const aoiId = features[0]?.properties?.aoi_id;
          if (aoiId) onAoiToggleRef.current?.(String(aoiId));
          return;
        }
        if (readOnlyRef.current) return;
        const point: Position = [
          Number(event.lngLat.lng.toFixed(6)),
          Number(event.lngLat.lat.toFixed(6)),
        ];
        draftRef.current = [...draftRef.current, point];
        setDraft(draftRef.current);
        setDraftSources(map, draftRef.current);
      });

      setReady(true);
    });

    return () => {
      markersRef.current.forEach((marker) => marker.remove());
      markersRef.current = [];
      map.remove();
      mapRef.current = null;
      setReady(false);
    };
  }, []);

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
      features: aois.map((aoi) => ({
        type: 'Feature',
        properties: {
          aoi_id: aoi.properties.aoi_id,
          selected: selectedIds.includes(aoi.properties.aoi_id),
        },
        geometry: { type: 'Point', coordinates: centroid(aoi.geometry) },
      })),
    } as never);

    markersRef.current.forEach((marker) => marker.remove());
    markersRef.current = aois.map((aoi) => {
      const element = document.createElement('div');
      const isSelected = selectedIds.includes(aoi.properties.aoi_id);
      element.className = `map-aoi-label${isSelected ? '' : ' off'}`;
      element.textContent = aoi.properties.aoi_id.replace('RU_', '');
      return new Marker({ element, anchor: 'center' })
        .setLngLat(centroid(aoi.geometry))
        .addTo(map);
    });

    if (!valueRef.current) {
      const bounds = boundsOf(aois.map((aoi) => aoi.geometry));
      if (bounds) {
        map.fitBounds(bounds, { padding: 48, duration: 0 });
      }
    }
  }, [aois, selectedIds, ready]);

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

    if (value) {
      const bounds = boundsOf([value]);
      if (bounds) {
        map.fitBounds(bounds, { padding: 60, duration: 400, maxZoom: 13 });
      }
    }
  }, [value, ready]);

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
    const map = mapRef.current;
    if (map) setDraftSources(map, []);
    onChangeRef.current?.(null);
  };

  return (
    <div className="map-wrap">
      <div className="map3d" ref={containerRef} />
      {!readOnly && (
        <div className="map-toolbar">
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
            disabled={draft.length === 0}
          >
            Очистить
          </button>
          <span className="map-hint">клик по карте — вершина</span>
        </div>
      )}
      {!readOnly && draft.length > 0 && (
        <div className="map-status">вершин: {draft.length}</div>
      )}
    </div>
  );
}
