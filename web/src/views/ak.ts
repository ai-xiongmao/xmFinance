/** 视图二「AKShare 数据」：同步表清单 + 已落库日线 + 同步明细。 */

import { ApiError, request } from '../api/client';
import type {
  Adjust,
  AkBarRow,
  AkBarsResponse,
  AkSymbol,
  AkSymbolResponse,
  Candle,
  TdxCompare,
} from '../api/types';
import { ADJUST_LABEL, type CandleChart } from '../chart/candle';
import { $, $$, el, toast } from '../lib/dom';
import { cls, fmt } from '../lib/format';
import { syncUrl } from '../lib/url';
import { state, storageSet } from '../state';

const LIST_LIMIT = 800;

export interface AkView {
  bind(): void;
  enter(): void;
  select(symbol: string): Promise<void>;
  setFilter(keyword: string): void;
}

function statusLabel(row: AkSymbol): string {
  if (row.status === 'error') return '异常';
  if (row.status === 'no_data') return '源无数据';
  if (row.is_completed) return '已完成';
  if (row.status === 'syncing') return '同步中';
  return '待同步';
}

export function createAkView(chart: CandleChart): AkView {
  // 最近一次接口返回：切复权口径时在本地重算，不再打一次接口
  let rawRows: AkBarRow[] = [];
  let rawMeta: AkBarsResponse['meta'] | null = null;
  let rawTdx: TdxCompare | undefined;

  function factorOf(bar: AkBarRow): number {
    const factor = bar.adj_factor;
    return factor != null && Number.isFinite(factor) && factor > 0 ? factor : 1;
  }

  /**
   * 原始日线 → 图表蜡烛。
   *
   * 库里存的是不复权价 + 后复权因子 ``adj_factor``（``hfq_close = close × factor``），
   * 三种口径都从同一份数据折算，避免前后复权各存一套：
   * * 不复权：原样；
   * * 后复权：``p × f``，首根为基准；
   * * 前复权：``p × f / f_最新``，最新一根不动，历史价按比例缩小。
   *
   * 复权后除权日不再跳空，涨跌幅是真收益——这是看趋势、算收益率的正确口径。
   */
  function buildCandles(rows: AkBarRow[], mode: Adjust): Candle[] {
    const clean = rows.filter((bar) => Number.isFinite(bar.close) && Number.isFinite(bar.open));
    if (!clean.length) return [];
    const base = mode === 'qfq' ? factorOf(clean[clean.length - 1]) : 1;
    return clean.map((bar) => {
      const factor = factorOf(bar);
      const scale = mode === 'none' ? 1 : mode === 'hfq' ? factor : factor / base;
      const close = (bar.close as number) * scale;
      // high/low 缺失或复权后越界时都夹到收盘价，保证蜡烛画得出来
      const extent = (value: number | null, isHigh: boolean): number => {
        const scaled = Number.isFinite(value) ? (value as number) * scale : close;
        return isHigh ? Math.max(scaled, close) : Math.min(scaled, close);
      };
      return {
        datetime: bar.trade_date,
        open: Number.isFinite(bar.open) ? (bar.open as number) * scale : close,
        high: extent(bar.high, true),
        low: extent(bar.low, false),
        close,
        volume: bar.volume == null ? 0 : bar.volume,
        amount: bar.amount,
        factor,
        rawClose: bar.close as number,
      };
    });
  }

  /** 因子阶梯概况：首末值与除权事件次数（相邻因子变化即一次除权）。 */
  function factorSummary(rows: AkBarRow[]): { first: number; last: number; events: number } | null {
    if (!rows.length) return null;
    const first = factorOf(rows[0]);
    let last = first;
    let events = 0;
    for (let i = 1; i < rows.length; i += 1) {
      const factor = factorOf(rows[i]);
      if (Math.abs(factor - last) > 1e-9) events += 1;
      last = factor;
    }
    return { first, last, events };
  }

  function syncAdjustButtons(): void {
    $$('#akAdjustSeg button').forEach((node) => {
      node.classList.toggle('active', (node as HTMLElement).dataset.adjust === state.ak.adjust);
    });
  }

  function sortedRows(): AkSymbol[] {
    const { key, dir } = state.ak.sort;
    const rows = state.ak.rows.slice();
    rows.sort((a, b) => {
      if (key === 'progress') {
        const diff = (a.progress || 0) - (b.progress || 0);
        return diff === 0 ? a.id - b.id : dir * diff;
      }
      if (key === 'code') return dir * String(a.code).localeCompare(String(b.code));
      return dir * String(a.name || '').localeCompare(String(b.name || ''), 'zh');
    });
    return rows;
  }

  function renderList(): void {
    const list = $('#akList');
    const rows = sortedRows();
    const frag = document.createDocumentFragment();
    rows.slice(0, LIST_LIMIT).forEach((row) => {
      const item = el('div', 'list-row ak-row');
      item.dataset.symbol = row.symbol;
      item.dataset.name = row.name || '';
      const delistNote = row.is_delisted ? ` · 已退市${row.delist_date ? `（${row.delist_date}）` : ''}` : '';
      item.title = `${row.name || '—'}（${row.symbol}）· ${row.daily_start || '—'} ~ ${
        row.daily_end || '—'
      } · ${statusLabel(row)}${delistNote}`;
      if (row.symbol === state.ak.symbol) item.classList.add('active');
      if (row.is_delisted) item.classList.add('delisted');

      // 名称与标签分开放：名称自己吃省略号，退市标签固定宽度不被挤掉
      const nameCell = el('span', 'nm');
      nameCell.append(el('span', 'nm-txt', row.name || '—'));
      if (row.is_delisted) {
        const tag = el('span', 'tag-mini', '退市');
        tag.title = row.delist_date ? `已退市，摘牌日 ${row.delist_date}` : '已退市';
        nameCell.append(tag);
      }

      const pct = Math.round((row.progress || 0) * 100);
      item.append(el('span', 'code', row.code), nameCell, el('span', 'pct', `${pct}%`));
      const meter = el('i', 'meter');
      meter.style.width = `${Math.max(2, pct)}%`;
      item.append(meter);
      frag.append(item);
    });
    list.textContent = '';
    list.append(frag);

    const summary = state.ak.summary || { completed: 0, incomplete: 0, bars: 0 };
    const shown = Math.min(rows.length, LIST_LIMIT);
    $('#akFoot').textContent =
      `共 ${state.ak.total} 只 · 已完成 ${summary.completed ?? '—'} · 未完成 ${
        summary.incomplete ?? '—'
      } · 日线 ${fmt.int(summary.bars)} 行` + (rows.length > shown ? ` · 显示前 ${shown} 条` : '');
    highlight(state.ak.symbol);
  }

  function highlight(symbol: string | null): void {
    if (!symbol) return;
    $$('#akList .ak-row').forEach((row) => {
      const node = row as HTMLElement;
      row.classList.toggle('active', node.dataset.symbol === symbol);
    });
  }

  async function loadList(): Promise<void> {
    const foot = $('#akFoot');
    if (!state.ak.rows.length) {
      $('#akList').innerHTML = '<div class="skeleton">读取同步表…</div>';
    }
    foot.textContent = '读取同步表…';
    try {
      const data = await request<AkSymbolResponse>('/ak/symbols', {
        keyword: state.ak.keyword || undefined,
        sec_type: $<HTMLSelectElement>('#akType').value || undefined,
        status: $<HTMLSelectElement>('#akStatus').value || undefined,
        limit: 2000,
        order: 'id',
      });
      state.ak.rows = data.items || [];
      state.ak.summary = data.summary || null;
      state.ak.total = data.total || 0;
      renderList();
    } catch (err) {
      if (err instanceof ApiError && err.status === 503) {
        $('#akList').innerHTML =
          '<div class="skeleton">尚未初始化 AKShare 数据，请先执行：<br><b>python -m data init &amp;&amp; python -m data universe</b></div>';
      } else {
        const message = err instanceof Error ? err.message : String(err);
        $('#akList').innerHTML = `<div class="skeleton">读取失败：${message}</div>`;
      }
      foot.textContent = '同步表不可用';
      return;
    }

    // 已有选中标的就别再抢焦点：列表只加载前 2000 条，URL/记忆里的票很可能不在其中
    if (!state.ak.symbol && state.ak.rows.length) {
      await select(state.ak.rows[0].symbol);
    } else if (state.ak.symbol) {
      highlight(state.ak.symbol);
    }
  }

  /** 顶部名称区统一入口：名称 + 退市徽标 + 代码，避免两处调用各写一遍。 */
  function setHeader(name: string | null | undefined, symbol: string, delisted: boolean, delistDate?: string | null): void {
    const nameEl = $<HTMLElement>('#akName');
    nameEl.textContent = name || '—';
    nameEl.title = delisted
      ? `${name || '—'} · 已退市${delistDate ? `（摘牌日 ${delistDate}）` : ''}`
      : name || '';

    const badge = $<HTMLElement>('#akDelisted');
    badge.classList.toggle('hidden', !delisted);
    badge.title = delisted ? (delistDate ? `摘牌日 ${delistDate}` : '已退市') : '';

    $<HTMLElement>('#akSymbol').textContent = symbol.toUpperCase();
  }

  function writeQuoteCells(cells: Array<[string, string]>): void {
    const grid = $('#akGrid');
    grid.textContent = '';
    cells.forEach(([label, value]) => {
      const cell = el('div');
      cell.append(el('span', null, label), el('span', null, value));
      grid.append(cell);
    });
  }

  function resetQuote(): void {
    $<HTMLElement>('#akClose').textContent = '—';
    $<HTMLElement>('#akClose').className = 'flat';
    $<HTMLElement>('#akChange').textContent = '—';
    $<HTMLElement>('#akChange').className = 'chg flat';
    writeQuoteCells(
      ['最新日期', '开盘', '最高', '最低', '成交量', '成交额', '原始收盘', '复权因子'].map(
        (label) => [label, '—'] as [string, string],
      ),
    );
  }

  function updateQuote(bars: Candle[], meta: AkBarsResponse['meta']): void {
    const last = bars[bars.length - 1];
    const prev = bars[bars.length - 2];
    if (!last) return;
    const change = prev ? last.close - prev.close : null;
    const pct = prev && prev.close ? (last.close / prev.close - 1) * 100 : null;
    const mode = state.ak.adjust;

    const closeEl = $<HTMLElement>('#akClose');
    closeEl.textContent = fmt.price(last.close);
    closeEl.className = cls(change);
    // 复权口径下的价格和券商行情对不上是正常的，鼠标悬停时给出说明
    closeEl.title =
      mode === 'none' || last.rawClose == null
        ? '不复权收盘价'
        : `${ADJUST_LABEL[mode]} ${fmt.price(last.close)}（原始收盘 ${fmt.price(
            last.rawClose,
          )}，因子 ${last.factor == null ? '—' : last.factor.toFixed(3)}）`;

    const chg = $<HTMLElement>('#akChange');
    chg.textContent = `${fmt.signed(change)}　${fmt.pct(pct)}`;
    chg.className = `chg ${cls(change)}`;

    writeQuoteCells([
      ['最新日期', last.datetime],
      ['开盘', fmt.price(last.open)],
      ['最高', fmt.price(last.high)],
      ['最低', fmt.price(last.low)],
      ['成交量', `${fmt.big(last.volume)}${meta.volume_unit || ''}`],
      ['成交额', last.amount == null ? '—' : fmt.big(last.amount)],
      ['原始收盘', last.rawClose == null ? '—' : fmt.price(last.rawClose)],
      ['复权因子', last.factor == null ? '—' : last.factor.toFixed(3)],
    ]);
  }

  function renderDetail(meta: AkBarsResponse['meta'], compare: TdxCompare | undefined, count: number): void {
    const body = $('#akDetailBody');
    const flag = $('#akDetailFlag');

    const statusText = meta.is_completed ? '已同步完成' : meta.status === 'error' ? '同步异常' : '同步中';
    flag.textContent = `${statusText} · ${Math.round((meta.progress || 0) * 100)}%`;

    const adj = factorSummary(rawRows);
    const source = rawRows.length ? rawRows[rawRows.length - 1].source : null;
    const items: Array<[string, string]> = [
      ['标的代码', `${meta.symbol || '—'}（${meta.market || '—'}）`],
      ['证券类型', meta.sec_type === 'index' ? '指数' : '股票'],
      ['上市时间', meta.list_date || '—'],
      ['是否退市', meta.is_delisted ? `是（${meta.delist_date || '—'}）` : '否'],
      ['日线开始', meta.daily_start || '—'],
      ['日线结束', meta.daily_end || '—'],
      ['已同步行数', fmt.int(meta.loaded_bars)],
      ['剩余未同步', meta.remaining_days == null ? '—' : `${meta.remaining_days} 个交易日`],
      ['下次同步日', meta.cursor_date || '—'],
      ['成交量单位', meta.volume_unit || '—'],
      ['价格口径', ADJUST_LABEL[state.ak.adjust]],
      ['复权因子', adj ? `${adj.first.toFixed(3)} → ${adj.last.toFixed(3)}` : '—'],
      ['窗口内除权', adj ? `${adj.events} 次` : '—'],
      ['数据来源', source || '—'],
      ['最近同步时间', fmt.time(meta.last_sync_at)],
      ['本次加载根数', fmt.int(count)],
    ];

    body.textContent = '';
    const grid = el('div', 'detail-grid');
    items.forEach(([label, value]) => {
      const cell = el('div');
      cell.append(el('span', null, label), el('span', null, value));
      grid.append(cell);
    });
    body.append(grid);

    const notes: string[] = [];
    if (compare && compare.available && compare.matched) {
      const diff = compare.diff ?? 0;
      const pct = compare.diff_pct;
      notes.push(
        `与通达信对比（${compare.date}）：AKShare ${fmt.price(compare.ak_close)} / 通达信 ${fmt.price(
          compare.tdx_close,
        )}，偏差 ${diff >= 0 ? '+' : ''}${diff.toFixed(4)}（${pct == null ? '—' : `${pct.toFixed(3)}%`}）`,
      );
    } else if (compare && compare.available) {
      notes.push(
        `通达信最近收盘 ${fmt.price(compare.tdx_last_close)}（${compare.tdx_last_date}），两源无重叠交易日`,
      );
    } else if (compare && compare.reason) {
      notes.push(`未做通达信比对：${compare.reason}`);
    }
    if (meta.last_error) notes.push(`最近错误：${meta.last_error}`);
    if (notes.length) body.append(el('p', 'detail-note', notes.join('　|　')));
  }

  /** 用缓存下来的原始行重画（切口径走这里，keepView 保持缩放位置）。 */
  function renderChart(keepView = false): void {
    const meta = rawMeta;
    if (!meta) return;
    const mode = state.ak.adjust;
    chart.setAdjust(mode);
    $('#akSrcHint').textContent = `日线 · ${ADJUST_LABEL[mode]}`;

    const bars = buildCandles(rawRows, mode);
    if (!bars.length) {
      chart.clear('该标的尚无已同步的日线，等待定时任务回补');
      resetQuote();
      renderDetail(meta, rawTdx, 0);
      return;
    }

    chart.setVolumeUnit(meta.volume_unit === '股' ? '股' : meta.volume_unit || '');
    chart.setBars(bars, false, keepView);
    updateQuote(bars, meta);
    renderDetail(meta, rawTdx, bars.length);
  }

  async function loadBars(): Promise<void> {
    if (!state.ak.symbol) return;
    const reqId = ++state.ak.reqId;
    const limit = state.ak.limit > 0 ? state.ak.limit : 20000;
    try {
      const data = await request<AkBarsResponse>(`/ak/bars/${state.ak.symbol}`, { limit });
      if (reqId !== state.ak.reqId) return;

      const meta = data.meta;
      rawRows = data.bars || [];
      rawMeta = meta;
      rawTdx = data.tdx;

      setHeader(meta.name, meta.symbol || state.ak.symbol, meta.is_delisted, meta.delist_date);
      $('#akUnitHint').textContent = `成交量单位：${meta.volume_unit || '—'}`;
      renderChart();
    } catch (err) {
      if (reqId !== state.ak.reqId) return;
      const message = err instanceof Error ? err.message : String(err);
      chart.clear(`加载失败：${message}`);
      resetQuote();
      toast(`读取 AKShare 数据失败：${message}`);
    }
  }

  async function select(symbol: string): Promise<void> {
    if (!symbol) return;
    state.ak.symbol = symbol;
    const row = state.ak.rows.find((item) => item.symbol === symbol);
    if (row) {
      setHeader(row.name, symbol, row.is_delisted, row.delist_date);
    }
    highlight(symbol);
    storageSet('ak.symbol', symbol);
    await loadBars();
    syncUrl();
  }

  /** 切价格口径：只在本地重算，不发请求（750 根重算 <1ms）。 */
  function setAdjust(mode: Adjust): void {
    if (!ADJUST_LABEL[mode]) return;
    state.ak.adjust = mode;
    storageSet('ak.adjust', mode);
    syncAdjustButtons();
    renderChart(true);
  }

  function bind(): void {
    $('#akType').addEventListener('change', () => void loadList());
    $('#akStatus').addEventListener('change', () => void loadList());
    $('#akRefresh').addEventListener('click', () => void loadList());

    $('#akAdjustSeg').addEventListener('click', (event) => {
      const btn = (event.target as HTMLElement).closest('button[data-adjust]') as HTMLButtonElement | null;
      if (btn) setAdjust((btn.dataset.adjust || '') as Adjust);
    });

    $('#akList').addEventListener('click', (event) => {
      const row = (event.target as HTMLElement).closest('.ak-row') as HTMLElement | null;
      if (row) void select(row.dataset.symbol || '');
    });

    $('#akRangeSeg').addEventListener('click', (event) => {
      const btn = (event.target as HTMLElement).closest('button[data-limit]') as HTMLButtonElement | null;
      if (!btn) return;
      $$('#akRangeSeg button').forEach((b) => b.classList.toggle('active', b === btn));
      state.ak.limit = Number(btn.dataset.limit);
      void loadBars();
    });

    const sortBtn = $('.ak-sort') as HTMLButtonElement;
    sortBtn.addEventListener('click', () => {
      if (state.ak.sort.key === 'progress') state.ak.sort.dir *= -1;
      else state.ak.sort = { key: 'progress', dir: -1 };
      const icon = sortBtn.querySelector('i');
      if (icon) icon.textContent = state.ak.sort.dir > 0 ? '↑' : '↓';
      renderList();
    });
  }

  function enter(): void {
    syncAdjustButtons();
    void loadList();
    requestAnimationFrame(() => chart.focus());
  }

  function setFilter(keyword: string): void {
    state.ak.keyword = keyword;
    void loadList();
  }

  return { bind, enter, select, setFilter };
}
