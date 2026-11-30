/** 主图：K 线加载、报价区、除权除息表、周期与复权切换。 */

import { request } from '../../api/client';
import type { ApiBar, Candle, KlineMeta, KlineResponse, MinuteResponse, XdxrItem } from '../../api/types';
import type { CandleChart } from '../../chart/candle';
import { $, $$, el, toast } from '../../lib/dom';
import { cls, fmt } from '../../lib/format';
import { state } from '../../state';
import { syncUrl } from '../../lib/url';

export const FREQ_OPTIONS = ['day', 'week', 'month', '1min', '5min'] as const;
export const ADJUST_OPTIONS = ['none', 'qfq', 'hfq'] as const;

export function freqLabel(freq: string): string {
  return { day: '日线', week: '周线', month: '月线', '1min': '1分钟', '5min': '5分钟' }[freq] || freq;
}

export function isMinuteFreq(freq: string): boolean {
  return freq === '1min' || freq === '5min';
}

export interface KlineView {
  load(): Promise<void>;
  loadXdxr(): Promise<void>;
  clear(message?: string): void;
  setFreq(freq: string, silent?: boolean): void;
  setAdjust(adjust: string, silent?: boolean): void;
  bindToolbar(): void;
}

export function createKlineView(
  chart: CandleChart,
  deps: { nameOf: (symbol: string) => string; highlight: (symbol: string | null) => void },
): KlineView {
  function writeQuoteCells(cells: Array<[string, string]>): void {
    const grid = $('#qGrid');
    grid.textContent = '';
    cells.forEach(([label, value]) => {
      const cell = el('div');
      cell.append(el('span', null, label), el('span', null, value));
      grid.append(cell);
    });
  }

  function resetQuote(): void {
    $<HTMLElement>('#qClose').textContent = '—';
    $<HTMLElement>('#qClose').className = 'flat';
    $<HTMLElement>('#qChange').textContent = '—';
    $<HTMLElement>('#qChange').className = 'chg flat';
    writeQuoteCells(
      ['日期', '开盘', '最高', '最低', '成交量', '成交额', '数据根数', '复权/周期'].map(
        (label) => [label, '—'] as [string, string],
      ),
    );
  }

  function updateQuote(bars: ApiBar[], meta: KlineMeta): void {
    const last = bars[bars.length - 1];
    const prev = bars[bars.length - 2];
    if (!last) return;
    const change = prev ? last.close - prev.close : null;
    const pct =
      meta.change_pct != null
        ? meta.change_pct
        : prev && prev.close
          ? (last.close / prev.close - 1) * 100
          : null;

    const closeEl = $<HTMLElement>('#qClose');
    closeEl.textContent = fmt.price(last.close);
    closeEl.className = cls(change);

    const chg = $<HTMLElement>('#qChange');
    chg.textContent = `${fmt.signed(change)}　${fmt.pct(pct)}`;
    chg.className = `chg ${cls(change)}`;

    const minute = isMinuteFreq(state.tdx.freq);
    writeQuoteCells([
      ['日期', last.datetime.slice(0, 10)],
      ['开盘', fmt.price(last.open)],
      ['最高', fmt.price(last.high)],
      ['最低', fmt.price(last.low)],
      ['成交量', fmt.big(last.volume)],
      ['成交额', fmt.big(last.amount)],
      ['数据根数', meta.count != null ? `${meta.count}` : '—'],
      minute ? ['周期', freqLabel(state.tdx.freq)] : ['除权次数', `${meta.adjust_events || 0} 次`],
    ]);
  }

  function clear(message?: string): void {
    chart.clear(message);
    resetQuote();
  }

  async function load(): Promise<void> {
    if (!state.tdx.symbol) return;
    const reqId = ++state.tdx.reqId;
    const minute = isMinuteFreq(state.tdx.freq);

    try {
      let bars: ApiBar[];
      let meta: KlineMeta;

      if (minute) {
        const data = await request<MinuteResponse>(`/minute/${state.tdx.symbol}`, {
          freq: state.tdx.freq === '1min' ? 1 : 5,
          limit: state.tdx.freq === '1min' ? 1200 : 1000,
        });
        bars = data.bars || [];
        meta = {
          ...data.meta,
          adjust: 'none',
          adjust_events: 0,
        };
      } else {
        const data = await request<KlineResponse>(`/kline/${state.tdx.symbol}`, {
          freq: state.tdx.freq,
          adjust: state.tdx.adjust,
          limit: state.tdx.range || undefined,
        });
        bars = data.bars || [];
        meta = data.meta;
      }

      // 快速连点时丢弃过期响应，避免旧标的的图盖住新标的
      if (reqId !== state.tdx.reqId) return;

      if (!bars.length) {
        clear(`该证券没有${freqLabel(state.tdx.freq)}数据`);
        return;
      }

      chart.setVolumeUnit('');
      chart.setBars(bars as Candle[], minute);

      // 用后端解析出的标准 symbol（如 sh600000）纠正用户输入（600000）
      const actual = meta.symbol || state.tdx.symbol;
      if (actual !== state.tdx.symbol) {
        state.tdx.symbol = actual;
        if (!state.tdx.name) state.tdx.name = deps.nameOf(actual);
        $('#qName').textContent = state.tdx.name || '—';
        $('#qSymbol').textContent = actual.toUpperCase();
      }
      deps.highlight(state.tdx.symbol);
      syncUrl();

      updateQuote(bars, { ...meta, count: meta.count != null ? meta.count : bars.length });
    } catch (err) {
      if (reqId !== state.tdx.reqId) return;
      const message = err instanceof Error ? err.message : String(err);
      clear(`加载失败：${message}`);
      toast(`读取失败：${message}`);
    }
  }

  async function loadXdxr(): Promise<void> {
    if (!state.tdx.symbol) return;
    const body = $('#xdxrBody');
    const countLabel = $('#xdxrCount');
    body.innerHTML = '<div class="skeleton">读取中…</div>';
    countLabel.textContent = '';
    try {
      const data = await request<{ symbol: string; count: number; items: XdxrItem[] }>(
        `/xdxr/${state.tdx.symbol}`,
      );
      const items = (data.items || []).slice().reverse();
      countLabel.textContent = items.length ? `${items.length} 次` : '无记录';
      body.textContent = '';
      if (!items.length) {
        body.innerHTML = '<div class="skeleton">该证券没有除权除息记录</div>';
        return;
      }
      const table = el('table');
      const thead = el('thead');
      const headRow = el('tr');
      ['除权除息日', '每股分红(元)', '每10股分红(元)', '每股送转(股)', '每股配股(股)', '配股价(元)'].forEach(
        (text) => headRow.append(el('th', null, text)),
      );
      thead.append(headRow);
      const tbody = el('tbody');
      items.forEach((item) => {
        const tr = el('tr');
        tr.append(
          el('td', null, item.date),
          el('td', null, item.dividend.toFixed(3)),
          el('td', null, item.dividend_per_10.toFixed(2)),
          el('td', null, item.songzhuan ? item.songzhuan.toFixed(2) : '—'),
          el('td', null, item.peigu ? item.peigu.toFixed(3) : '—'),
          el('td', null, item.peigu ? item.peigujia.toFixed(2) : '—'),
        );
        tbody.append(tr);
      });
      table.append(thead, tbody);
      body.append(table);
    } catch (err) {
      body.innerHTML = `<div class="skeleton">读取失败：${err instanceof Error ? err.message : err}</div>`;
    }
  }

  /** 切换周期（同时同步按钮态与复权可用性）。 */
  function setFreq(freq: string, silent = false): void {
    if (!freq) return;
    state.tdx.freq = freq;
    const minute = isMinuteFreq(freq);
    $$('#freqSeg button').forEach((node) => {
      const btn = node as HTMLButtonElement;
      btn.classList.toggle('active', btn.dataset.freq === freq);
    });
    $$('#adjustSeg button').forEach((node) => {
      const btn = node as HTMLButtonElement;
      btn.disabled = minute;
      btn.style.opacity = minute ? '.45' : '';
    });
    $<HTMLSelectElement>('#rangeSel').disabled = minute;
    if (!silent) void load();
  }

  /** 切换复权方式（分钟线无复权概念）。 */
  function setAdjust(adjust: string, silent = false): void {
    if (!adjust || isMinuteFreq(state.tdx.freq)) return;
    state.tdx.adjust = adjust;
    $$('#adjustSeg button').forEach((node) => {
      const btn = node as HTMLButtonElement;
      btn.classList.toggle('active', btn.dataset.adjust === adjust);
    });
    if (!silent) void load();
  }

  function bindToolbar(): void {
    $('#freqSeg').addEventListener('click', (event) => {
      const btn = (event.target as HTMLElement).closest('button[data-freq]') as HTMLButtonElement | null;
      if (btn) setFreq(btn.dataset.freq || '');
    });

    $('#adjustSeg').addEventListener('click', (event) => {
      const btn = (event.target as HTMLElement).closest('button[data-adjust]') as HTMLButtonElement | null;
      if (btn) setAdjust(btn.dataset.adjust || '');
    });

    $<HTMLSelectElement>('#rangeSel').addEventListener('change', () => {
      state.tdx.range = Number($<HTMLSelectElement>('#rangeSel').value);
      void load();
    });
  }

  return { load, loadXdxr, clear, setFreq, setAdjust, bindToolbar };
}
