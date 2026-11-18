import type { ReactNode } from 'react';
import type { Status } from '../types';

export function Card({
  title,
  subtitle,
  action,
  children,
  className = '',
}: {
  title?: string;
  subtitle?: string;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`card ${className}`}>
      {(title || action) && (
        <header className="card-head">
          <div>
            {title && <h2 className="card-title">{title}</h2>}
            {subtitle && <p className="card-sub">{subtitle}</p>}
          </div>
          {action}
        </header>
      )}
      {children}
    </section>
  );
}

export function Kpi({
  label,
  value,
  hint,
  muted = false,
}: {
  label: string;
  value: string;
  hint?: string;
  muted?: boolean;
}) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className={`kpi-value${muted ? ' muted' : ''}`}>{value}</div>
      {hint && <div className="kpi-hint">{hint}</div>}
    </div>
  );
}

const STATUS_META: Record<Status, { label: string; cls: string }> = {
  ok: { label: 'Успешно', cls: 'ok' },
  partial: { label: 'Частично', cls: 'warn' },
  failed: { label: 'Ошибка', cls: 'danger' },
};

export function StatusBadge({ status }: { status: Status }) {
  const meta = STATUS_META[status];
  return <span className={`pill ${meta.cls}`}>{meta.label}</span>;
}

export function Seg<T extends string>({
  options,
  value,
  onChange,
}: {
  options: Array<{ key: T; label: string }>;
  value: T;
  onChange: (value: T) => void;
}) {
  return (
    <div className="seg" role="tablist">
      {options.map((option) => (
        <button
          key={option.key}
          type="button"
          role="tab"
          aria-selected={option.key === value}
          className={option.key === value ? 'on' : ''}
          onClick={() => onChange(option.key)}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

export function Empty({ title, text }: { title: string; text?: string }) {
  return (
    <div className="empty">
      <b>{title}</b>
      {text}
    </div>
  );
}

export function LeafMark() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
      <path d="M5 19c8 0 13-5 14-14-9 1-14 6-14 14Z" strokeLinejoin="round" />
      <path d="M5 19c2.5-5.5 6.5-9.5 11-11" strokeLinecap="round" />
    </svg>
  );
}
