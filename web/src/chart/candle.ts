/**
 * 手写 canvas K 线图：蜡烛 + 成交量 + 均线 + 十字光标。
 *
 * 这是本项目刻意保留的自研部分——不依赖任何图表库，离线可用、样式完全可控。
 * 一个 canvas 一个实例，两个视图各持一份，互不干扰。
 */

import type { Adjust, Candle } from '../api/types';
import { fmt, cls } from '../lib/format';

const PAD = { l: 10, r: 68, t: 12, b: 22 };
const MA_PERIODS = [5, 10, 20, 60] as const;
const MA_COLORS: Record<number, string> = {
  5: '#ffd166',
  10: '#4f8cff',
  20: '#c77dff',
  60: '#6ee7c7',
};
const C_UP = '#f0475f';
const C_DOWN = '#16b97f';
const C_GRID = 'rgba(255,255,255,.055)';
const C_AXIS = 'rgba(130,150,179,.85)';

export const ADJUST_LABEL: Record<Adjust, string> = { none: '不复权', qfq: '前复权', hfq: '后复权' };

const MIN_BARS = 20;
const DEFAULT_WINDOW = 120;

export interface CandleChart {
  /**
   * 换数据。
   * @param keepView 保留当前缩放/位置（同一标的仅换口径时用），默认回到最近一段。
   */
  setBars(bars: Candle[], minuteMode?: boolean, keepView?: boolean): void;
  clear(message?: string): void;
  resetView(): void;
  draw(): void;
  focus(): void;
  setVolumeUnit(unit: string): void;
  /** 价格口径标记：只影响价格轴角标与 tooltip 的原始价对照，不改动数据。 */
  setAdjust(mode: Adjust): void;
}

interface Geometry {
  W: number;
  H: number;
  plotL: number;
  plotW: number;
  priceTop: number;
  priceBottom: number;
  volTop: number;
  volBottom: number;
}

type MASeries = Record<number, Array<number | null>>;

function computeMA(bars: Candle[], period: number): Array<number | null> {
  const out: Array<number | null> = new Array(bars.length).fill(null);
  let sum = 0;
  for (let i = 0; i < bars.length; i += 1) {
    sum += bars[i].close;
    if (i >= period) sum -= bars[i - period].close;
    if (i >= period - 1) out[i] = sum / period;
  }
  return out;
}

export function createChart(
  canvas: HTMLCanvasElement,
  tooltipEl: HTMLElement,
  emptyEl: HTMLElement,
): CandleChart {
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('无法获取 2D 绘图上下文');

  const c = {
    bars: [] as Candle[],
    ma: {} as MASeries,
    minuteMode: false,
    volumeUnit: '',
    adjust: 'none' as Adjust,
    /** 数据里确实带因子时才画口径角标，避免通达信视图出现「不复权」的噪音。 */
    hasFactor: false,
    view: { start: 0, count: DEFAULT_WINDOW },
    hover: -1,
    hoverY: 0,
    drag: null as { x: number; start: number } | null,
    width: 0,
    height: 0,
  };

  function geom(): Geometry {
    const W = c.width;
    const H = c.height;
    const volH = Math.max(38, Math.round((H - PAD.t - PAD.b) * 0.2));
    const gap = 12;
    return {
      W,
      H,
      plotL: PAD.l,
      plotW: Math.max(10, W - PAD.l - PAD.r),
      priceTop: PAD.t,
      priceBottom: Math.max(PAD.t + 40, H - PAD.b - volH - gap),
      volTop: H - PAD.b - volH,
      volBottom: H - PAD.b,
    };
  }

  function clampView(): void {
    const total = c.bars.length;
    const minCount = Math.min(MIN_BARS, total);
    c.view.count = Math.max(minCount, Math.min(c.view.count, total));
    c.view.start = Math.max(0, Math.min(c.view.start, total - c.view.count));
  }

  function barLabel(iso: string): string {
    if (!iso) return '';
    const text = String(iso);
    const day = text.slice(0, 10);
    return c.minuteMode ? `${day.slice(5)} ${text.slice(11, 16)}` : day;
  }

  function labelBox(xRight: number, y: number, text: string, top: number, bottom: number): void {
    const w = ctx!.measureText(text).width + 10;
    const h = 16;
    const yPos = Math.min(Math.max(y - h / 2, top), bottom - h);
    ctx!.fillStyle = '#2a3a56';
    ctx!.fillRect(xRight - w, yPos, w, h);
    ctx!.fillStyle = '#dbe6f7';
    ctx!.textAlign = 'center';
    ctx!.textBaseline = 'middle';
    ctx!.fillText(text, xRight - w / 2, yPos + h / 2);
  }

  function draw(): void {
    if (!ctx) return;
    const g = geom();
    ctx.clearRect(0, 0, g.W, g.H);
    const bars = c.bars;
    if (!bars.length) return;

    clampView();
    const { start, count } = c.view;
    const cw = g.plotW / count;
    const xOf = (i: number): number => g.plotL + (i - start + 0.5) * cw;

    // ---- 价格区间（含均线，避免均线画出框外）----
    let hi = -Infinity;
    let lo = Infinity;
    for (let i = start; i < start + count; i += 1) {
      if (bars[i].high > hi) hi = bars[i].high;
      if (bars[i].low < lo) lo = bars[i].low;
    }
    MA_PERIODS.forEach((p) => {
      const arr = c.ma[p];
      if (!arr) return;
      for (let i = start; i < start + count; i += 1) {
        const v = arr[i];
        if (v == null) continue;
        if (v > hi) hi = v;
        if (v < lo) lo = v;
      }
    });
    if (!Number.isFinite(hi) || !Number.isFinite(lo)) return;
    if (hi === lo) {
      hi += 1;
      lo -= 1;
    }
    const span = hi - lo;
    hi += span * 0.06;
    lo -= span * 0.06;

    const yOf = (v: number): number =>
      g.priceBottom - ((v - lo) / (hi - lo)) * (g.priceBottom - g.priceTop);

    // ---- 价格网格与坐标 ----
    ctx.font = '11px "Segoe UI", "Microsoft YaHei", sans-serif';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'right';
    const rows = 4;
    for (let k = 0; k <= rows; k += 1) {
      const price = lo + ((hi - lo) * k) / rows;
      const y = Math.round(yOf(price)) + 0.5;
      ctx.strokeStyle = C_GRID;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(g.plotL, y);
      ctx.lineTo(g.plotL + g.plotW, y);
      ctx.stroke();
      ctx.fillStyle = C_AXIS;
      ctx.fillText(price.toFixed(2), g.W - 6, y);
    }

    // ---- 日期网格 ----
    const step = Math.max(1, Math.ceil(count / 6));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let i = start + ((step - (start % step)) % step); i < start + count; i += step) {
      const x = Math.round(xOf(i)) + 0.5;
      ctx.strokeStyle = C_GRID;
      ctx.beginPath();
      ctx.moveTo(x, g.priceTop);
      ctx.lineTo(x, g.priceBottom);
      ctx.stroke();
      if (x - 30 < g.plotL || x + 30 > g.plotL + g.plotW) continue;
      ctx.fillStyle = C_AXIS;
      ctx.fillText(barLabel(bars[i].datetime), x, g.volBottom + 6);
    }

    // ---- 蜡烛 ----
    const bodyW = Math.max(1, Math.min(14, cw * 0.62));
    const thin = bodyW < 3;
    for (let i = start; i < start + count; i += 1) {
      const bar = bars[i];
      const up = bar.close >= bar.open;
      const color = up ? C_UP : C_DOWN;
      const x = xOf(i);
      const yHigh = yOf(bar.high);
      const yLow = yOf(bar.low);
      const yOpen = yOf(bar.open);
      const yClose = yOf(bar.close);

      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(Math.round(x) + 0.5, yHigh);
      ctx.lineTo(Math.round(x) + 0.5, yLow);
      ctx.stroke();

      if (thin) {
        ctx.fillRect(x - 0.5, Math.min(yOpen, yClose), 1.4, Math.max(1, Math.abs(yClose - yOpen)));
      } else {
        const top = Math.min(yOpen, yClose);
        const height = Math.max(1, Math.abs(yClose - yOpen));
        ctx.fillRect(Math.round(x - bodyW / 2), Math.round(top), Math.round(bodyW), Math.round(height));
      }
    }

    // ---- 均线 ----
    MA_PERIODS.forEach((p) => {
      const arr = c.ma[p];
      if (!arr) return;
      ctx.strokeStyle = MA_COLORS[p];
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      let started = false;
      for (let i = start; i < start + count; i += 1) {
        const v = arr[i];
        if (v == null) {
          started = false;
          continue;
        }
        const px = xOf(i);
        const py = yOf(v);
        if (!started) {
          ctx.moveTo(px, py);
          started = true;
        } else {
          ctx.lineTo(px, py);
        }
      }
      ctx.stroke();
    });

    // ---- 成交量 ----
    let maxVol = 0;
    for (let i = start; i < start + count; i += 1) {
      if (bars[i].volume > maxVol) maxVol = bars[i].volume;
    }
    const volRange = g.volBottom - g.volTop;
    for (let i = start; i < start + count; i += 1) {
      const bar = bars[i];
      const up = bar.close >= bar.open;
      const h = maxVol ? Math.max(1, (bar.volume / maxVol) * (volRange - 4)) : 1;
      ctx.fillStyle = up ? 'rgba(240,71,95,.6)' : 'rgba(22,185,127,.6)';
      const x = xOf(i);
      const w = Math.max(1, Math.min(14, cw * 0.62));
      ctx.fillRect(Math.round(x - w / 2), Math.round(g.volBottom - h), Math.round(w), Math.round(h));
    }
    ctx.strokeStyle = C_GRID;
    ctx.beginPath();
    ctx.moveTo(g.plotL, Math.round(g.volTop) + 0.5);
    ctx.lineTo(g.plotL + g.plotW, Math.round(g.volTop) + 0.5);
    ctx.stroke();
    ctx.fillStyle = C_AXIS;
    ctx.textAlign = 'right';
    ctx.textBaseline = 'top';
    ctx.fillText(`量 ${fmt.big(maxVol)}${c.volumeUnit}`, g.W - 6, g.volTop + 3);

    // ---- 均线图例 ----
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    let lx = g.plotL + 4;
    const lastIdx = start + count - 1;
    MA_PERIODS.forEach((p) => {
      const value = c.ma[p] ? c.ma[p][lastIdx] : null;
      const text = `MA${p} ${value == null ? '—' : value.toFixed(2)}`;
      ctx.fillStyle = MA_COLORS[p];
      ctx.fillText(text, lx, g.priceTop + 2);
      lx += ctx.measureText(text).width + 14;
    });

    // ---- 价格口径角标（右对齐；和均线图例挤在一起时下移一行）----
    if (c.hasFactor) {
      const label = ADJUST_LABEL[c.adjust];
      const w = ctx.measureText(label).width;
      const right = g.plotL + g.plotW - 4;
      const y = lx > right - w - 10 ? g.priceTop + 17 : g.priceTop + 2;
      ctx.textAlign = 'right';
      ctx.fillStyle = c.adjust === 'none' ? 'rgba(130,150,179,.7)' : 'rgba(199,125,255,.85)';
      ctx.fillText(label, right, y);
    }

    // ---- 十字光标 ----
    if (c.hover >= start && c.hover < start + count) {
      const hx = Math.round(xOf(c.hover)) + 0.5;
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = 'rgba(200,215,240,.45)';
      ctx.beginPath();
      ctx.moveTo(hx, g.priceTop);
      ctx.lineTo(hx, g.volBottom);
      ctx.stroke();

      if (c.hoverY > g.priceTop && c.hoverY < g.priceBottom) {
        const hy = Math.round(c.hoverY) + 0.5;
        ctx.beginPath();
        ctx.moveTo(g.plotL, hy);
        ctx.lineTo(g.plotL + g.plotW, hy);
        ctx.stroke();
        const price = lo + ((g.priceBottom - hy) / (g.priceBottom - g.priceTop)) * (hi - lo);
        labelBox(g.W - 4, hy, price.toFixed(2), g.priceTop, g.priceBottom);
      }
      ctx.setLineDash([]);

      const text = barLabel(bars[c.hover].datetime);
      const w = ctx.measureText(text).width + 12;
      ctx.fillStyle = '#2a3a56';
      ctx.fillRect(hx - w / 2, g.volBottom + 2, w, 16);
      ctx.fillStyle = '#dbe6f7';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(text, hx, g.volBottom + 10);
    }
  }

  function resize(): void {
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    c.width = rect.width;
    c.height = rect.height;
    canvas.width = Math.max(1, Math.round(rect.width * dpr));
    canvas.height = Math.max(1, Math.round(rect.height * dpr));
    ctx!.setTransform(dpr, 0, 0, dpr, 0, 0);
    draw();
  }

  function showTooltip(index: number, mx: number, my: number, width: number, height: number): void {
    const bar = c.bars[index];
    if (!bar) return;
    const prev = c.bars[index - 1];
    const change = prev ? bar.close - prev.close : null;
    const pct = prev && prev.close ? (bar.close / prev.close - 1) * 100 : null;
    const amountText = bar.amount == null ? '—' : `${fmt.big(bar.amount)}元`;
    // 复权口径下补一行原始价：看盘时既要知道连续收益，也要能对上真实成交价
    const factorNote =
      c.adjust !== 'none' && bar.factor != null && bar.rawClose != null
        ? `<div style="opacity:.66">原始收盘 ${fmt.price(bar.rawClose)}　因子 ${bar.factor.toFixed(3)}</div>`
        : '';
    tooltipEl.innerHTML = `
      <div><b>${barLabel(bar.datetime)}</b></div>
      <div>开 ${fmt.price(bar.open)}　高 ${fmt.price(bar.high)}</div>
      <div>低 ${fmt.price(bar.low)}　收 <span class="${cls(change)}">${fmt.price(bar.close)}</span></div>
      <div>涨跌 <span class="${cls(change)}">${fmt.signed(change)}　${fmt.pct(pct)}</span></div>
      <div>量 ${fmt.big(bar.volume)}${c.volumeUnit || ''}　额 ${amountText}</div>${factorNote}`;
    tooltipEl.classList.remove('hidden');
    const w = tooltipEl.offsetWidth;
    const h = tooltipEl.offsetHeight;
    let left = mx + 16;
    if (left + w > width - 8) left = mx - w - 16;
    let top = my - h - 12;
    if (top < 4) top = my + 16;
    tooltipEl.style.left = `${Math.max(4, left)}px`;
    tooltipEl.style.top = `${Math.max(4, Math.min(top, height - h - 4))}px`;
  }

  function hideTooltip(): void {
    tooltipEl.classList.add('hidden');
  }

  function resetView(): void {
    c.view.count = Math.min(c.bars.length, DEFAULT_WINDOW);
    c.view.start = Math.max(0, c.bars.length - c.view.count);
    draw();
  }

  function setBars(bars: Candle[], minuteMode = false, keepView = false): void {
    const prev = { start: c.view.start, count: c.view.count };
    c.bars = bars;
    c.minuteMode = minuteMode;
    // 只有确实存在除权（因子≠1）才标注口径；指数因子恒为 1，标了反而多余
    c.hasFactor = bars.some((bar) => bar.factor != null && Math.abs(bar.factor - 1) > 1e-9);
    c.ma = {};
    MA_PERIODS.forEach((p) => {
      c.ma[p] = computeMA(bars, p);
    });
    c.hover = -1;
    if (keepView && prev.count > 0) {
      // 只换价格口径时保持视窗，否则用户放大到某段历史再切口径会被弹回最新
      c.view.count = prev.count;
      c.view.start = prev.start;
      clampView();
    } else {
      c.view.count = Math.min(bars.length, DEFAULT_WINDOW);
      c.view.start = Math.max(0, bars.length - c.view.count);
    }
    emptyEl.classList.add('hidden');
    draw();
    hideTooltip();
  }

  function clear(message?: string): void {
    c.bars = [];
    c.ma = {};
    c.hover = -1;
    draw();
    hideTooltip();
    emptyEl.textContent = message || '暂无可显示的数据';
    emptyEl.classList.remove('hidden');
  }

  // ---------------------- 交互绑定（一次性） ----------------------
  new ResizeObserver(resize).observe(canvas);

  canvas.addEventListener('mouseleave', () => {
    c.hover = -1;
    hideTooltip();
    draw();
  });

  canvas.addEventListener('mousemove', (event: MouseEvent) => {
    const rect = canvas.getBoundingClientRect();
    const mx = event.clientX - rect.left;
    const my = event.clientY - rect.top;
    const g = geom();
    if (c.drag) {
      const delta = Math.round((c.drag.x - mx) / (g.plotW / c.view.count));
      c.view.start = Math.max(0, Math.min(c.bars.length - c.view.count, c.drag.start + delta));
      draw();
      return;
    }
    const idx = c.view.start + Math.floor((mx - g.plotL) / (g.plotW / c.view.count));
    c.hover = idx >= c.view.start && idx < c.view.start + c.view.count ? idx : -1;
    c.hoverY = my;
    draw();
    if (c.hover >= 0) showTooltip(idx, mx, my, rect.width, rect.height);
    else hideTooltip();
  });

  canvas.addEventListener('mousedown', (event: MouseEvent) => {
    if (event.button !== 0) return;
    c.drag = { x: event.clientX - canvas.getBoundingClientRect().left, start: c.view.start };
    canvas.style.cursor = 'grabbing';
  });

  window.addEventListener('mouseup', () => {
    if (c.drag) {
      c.drag = null;
      canvas.style.cursor = 'crosshair';
    }
  });

  canvas.addEventListener('dblclick', () => resetView());

  canvas.addEventListener(
    'wheel',
    (event: WheelEvent) => {
      if (!c.bars.length) return;
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const g = geom();
      const mx = event.clientX - rect.left;
      const cw = g.plotW / c.view.count;
      const anchor = c.view.start + (mx - g.plotL) / cw;
      const ratio = (mx - g.plotL) / g.plotW;
      const factor = event.deltaY > 0 ? 1.15 : 1 / 1.15;
      const total = c.bars.length;
      const nextCount = Math.max(Math.min(MIN_BARS, total), Math.min(total, Math.round(c.view.count * factor)));
      let nextStart = Math.round(anchor - ratio * nextCount);
      nextStart = Math.max(0, Math.min(total - nextCount, nextStart));
      c.view.count = nextCount;
      c.view.start = nextStart;
      draw();
    },
    { passive: false },
  );

  return {
    setBars,
    clear,
    resetView,
    draw,
    focus: resize,
    setVolumeUnit: (unit: string) => {
      c.volumeUnit = unit || '';
    },
    setAdjust: (mode: Adjust) => {
      c.adjust = mode;
      draw();
    },
  };
}
