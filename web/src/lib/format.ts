export const fmt = (value: number | null | undefined, digits = 0): string => {
  if (value === null || value === undefined || Number.isNaN(value)) return 'н/д';
  return new Intl.NumberFormat('ru-RU', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(value);
};

export const fmtDate = (iso: string): string => {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleDateString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
  });
};

export const fmtDateTime = (iso: string): string => {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
};

export const shortId = (id: string): string =>
  id.length > 16 ? `${id.slice(0, 8)}…` : id;

export const shortHash = (hash: string): string =>
  hash.length > 18 ? `${hash.slice(0, 18)}…` : hash;

// Синтетическая область «остатка» вне AOI приходит как RECT_<hash>.
// Для человека показываем «Вне AOI · <короткий хеш>», исходный id не меняем.
export const displayAoiId = (id: string): string => {
  if (!id.startsWith('RECT_')) return id;
  const hash = id.slice('RECT_'.length);
  return hash ? `Вне AOI · ${hash.slice(0, 6)}` : 'Вне AOI';
};

export const pct = (value: number): string =>
  new Intl.NumberFormat('ru-RU', {
    style: 'percent',
    maximumFractionDigits: 0,
  }).format(value);
