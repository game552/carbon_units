import type { YearlyPoint } from '../types';
import { fmt } from '../lib/format';

type Mode = 'stock' | 'emissions';

const niceStep = (raw: number): number => {
  if (raw <= 0) return 1;
  const exp = Math.floor(Math.log10(raw));
  const base = 10 ** exp;
  const fraction = raw / base;
  const multiplier = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 2.5 ? 2.5 : fraction <= 5 ? 5 : 10;
  return multiplier * base;
};

export default function YearlyChart({
  points,
  mode,
}: {
  points: YearlyPoint[];
  mode: Mode;
}) {
  if (points.length === 0) {
    return (
      <div className="chart">
        <div className="empty">
          <b>Годовой ряд пуст</b>
          Наблюдений CCI нет — график не строится, фиктивные годы не подставляются.
        </div>
      </div>
    );
  }

  const W = 760;
  const H = 300;
  const pad = { l: 64, r: 22, t: 20, b: 36 };

  const values = points.map((point) =>
    mode === 'stock' ? point.stock_tc_ha : point.emissions_t_co2e,
  );
  const rawMax = Math.max(...values, 0);
  const rawMin = mode === 'stock' ? Math.min(...values) : 0;
  const step = niceStep((rawMax - rawMin || 1) / 4);
  const max = Math.ceil(rawMax / step) * step;
  const min = Math.floor(rawMin / step) * step;
  const span = max - min || 1;

  const x = (index: number) =>
    pad.l + (index * (W - pad.l - pad.r)) / Math.max(1, points.length - 1);
  const y = (value: number) =>
    pad.t + ((max - value) / span) * (H - pad.t - pad.b);

  const line = points
    .map((point, index) => {
      const value = mode === 'stock' ? point.stock_tc_ha : point.emissions_t_co2e;
      return `${index === 0 ? 'M' : 'L'}${x(index).toFixed(1)},${y(value).toFixed(1)}`;
    })
    .join(' ');
  const area = `${line} L${x(points.length - 1).toFixed(1)},${y(min).toFixed(1)} L${x(0).toFixed(1)},${y(min).toFixed(1)} Z`;

  const ticks: number[] = [];
  for (let value = min; value <= max + step * 0.001; value += step) {
    ticks.push(Number(value.toFixed(6)));
  }

  const labelEvery = points.length > 8 ? 2 : 1;
  const unit = mode === 'stock' ? 'т C/га' : 'т CO₂-экв.';
  const barWidth = Math.max(8, ((W - pad.l - pad.r) / points.length) * 0.52);

  return (
    <div className="chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`График: ${unit}`}>
        {ticks.map((tick) => (
          <g key={tick}>
            <line
              x1={pad.l}
              x2={W - pad.r}
              y1={y(tick)}
              y2={y(tick)}
              stroke="#e8ede8"
              strokeWidth="1"
            />
            <text x={pad.l - 10} y={y(tick) + 4} textAnchor="end">
              {fmt(tick, Number.isInteger(tick) ? 0 : 1)}
            </text>
          </g>
        ))}

        {mode === 'stock' ? (
          <>
            <path d={area} fill="rgba(30, 107, 74, 0.10)" />
            <path d={line} fill="none" stroke="#1e6b4a" strokeWidth="2.2" strokeLinejoin="round" />
            {points.map((point, index) => (
              <circle
                key={point.year}
                cx={x(index)}
                cy={y(point.stock_tc_ha)}
                r="3.4"
                fill="#fff"
                stroke="#1e6b4a"
                strokeWidth="2"
              >
                <title>{`${point.year}: ${fmt(point.stock_tc_ha, 3)} т C/га`}</title>
              </circle>
            ))}
          </>
        ) : (
          <>
            <line x1={pad.l} x2={W - pad.r} y1={y(0)} y2={y(0)} stroke="#cdd8ce" strokeWidth="1" />
            {points.map((point, index) => {
              const value = point.emissions_t_co2e;
              const top = Math.min(y(value), y(0));
              const height = Math.abs(y(0) - y(value));
              return (
                <rect
                  key={point.year}
                  x={x(index) - barWidth / 2}
                  y={top}
                  width={barWidth}
                  height={Math.max(height, 1)}
                  rx="3"
                  fill="rgba(47, 138, 99, 0.55)"
                >
                  <title>{`${point.year}: ${fmt(value)} т CO₂-экв.`}</title>
                </rect>
              );
            })}
          </>
        )}

        {points.map((point, index) =>
          index % labelEvery === 0 ? (
            <text key={point.year} x={x(index)} y={H - 12} textAnchor="middle">
              {point.year}
            </text>
          ) : null,
        )}

        <text x={pad.l} y={12} className="chart-unit">
          {unit}
        </text>
      </svg>
    </div>
  );
}
