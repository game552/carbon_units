import { useEffect, useState } from 'react';
import { fetchAoi } from './api';
import type { AoiFeature } from '../types';

interface AoiState {
  aois: AoiFeature[];
  loading: boolean;
  error: string | null;
}

/** Загружает AOI с геометрией для карты; при ошибке отдаёт пустой список. */
export function useAois(): AoiState {
  const [state, setState] = useState<AoiState>({ aois: [], loading: true, error: null });

  useEffect(() => {
    let alive = true;
    fetchAoi()
      .then((data) => {
        if (!alive) return;
        const features: AoiFeature[] = data.items
          .filter((item) => item.geometry !== null)
          .map((item) => ({
            type: 'Feature',
            properties: {
              aoi_id: item.aoi_id,
              area_ha: item.area_ha,
            },
            geometry: item.geometry!,
          }));
        setState({ aois: features, loading: false, error: null });
      })
      .catch((reason: unknown) => {
        if (!alive) return;
        setState({
          aois: [],
          loading: false,
          error: reason instanceof Error ? reason.message : String(reason),
        });
      });
    return () => {
      alive = false;
    };
  }, []);

  return state;
}
