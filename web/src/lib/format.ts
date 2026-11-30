/** 数字与时间格式化（A 股习惯：涨红跌绿）。 */

const isNil = (v: number | null | undefined): boolean => v == null || Number.isNaN(v);

export const fmt = {
  price: (v: number | null | undefined): string => (isNil(v) ? '—' : Number(v).toFixed(2)),

  signed: (v: number | null | undefined): string =>
    isNil(v) ? '—' : `${(v as number) >= 0 ? '+' : ''}${Number(v).toFixed(2)}`,

  pct: (v: number | null | undefined): string =>
    isNil(v) ? '—' : `${(v as number) >= 0 ? '+' : ''}${Number(v).toFixed(2)}%`,

  big: (v: number | null | undefined): string => {
    if (isNil(v)) return '—';
    const value = v as number;
    const abs = Math.abs(value);
    if (abs >= 1e8) return `${(value / 1e8).toFixed(2)}亿`;
    if (abs >= 1e4) return `${(value / 1e4).toFixed(2)}万`;
    return value.toFixed(0);
  },

  int: (v: number | null | undefined): string =>
    isNil(v) ? '—' : Number(v).toLocaleString('zh-CN'),

  time: (v: string | null | undefined): string => (v ? String(v).replace('T', ' ').slice(0, 19) : '—'),
};

export type TrendClass = 'up' | 'down' | 'flat';

export function cls(v: number | null | undefined): TrendClass {
  if (v == null || v === 0) return 'flat';
  return v > 0 ? 'up' : 'down';
}
