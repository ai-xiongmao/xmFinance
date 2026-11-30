/** 左侧「行情快照」面板：全市场最新价 + 涨跌幅，可排序、可点选。 */

import { request } from '../../api/client';
import type { SnapshotItem, SnapshotResponse } from '../../api/types';
import { $, $$, el, toast } from '../../lib/dom';
import { cls, fmt } from '../../lib/format';
import { state } from '../../state';

const SNAP_LIMIT = 400;

export interface SnapshotPanel {
  load(force?: boolean): Promise<void>;
  render(tradeDay?: string): void;
  nameOf(symbol: string): string;
  highlight(symbol: string | null): void;
  bind(): void;
}

export function createSnapshotPanel(opts: {
  onSelect: (symbol: string, name: string) => void;
}): SnapshotPanel {
  function key(): string {
    return `${$<HTMLSelectElement>('#snapMarket').value}|${$<HTMLSelectElement>('#snapType').value}`;
  }

  function sortedRows(): SnapshotItem[] {
    const { sort, dir } = state.tdx.snapshot;
    const rows = state.tdx.snapshot.rows.slice();
    rows.sort((a, b) => {
      if (sort === 'code') return dir * a.symbol.localeCompare(b.symbol);
      const av = a[sort];
      const bv = b[sort];
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return dir * (av - bv);
    });
    return rows;
  }

  function render(tradeDay?: string): void {
    const list = $('#snapList');
    const rows = sortedRows();
    const frag = document.createDocumentFragment();
    rows.slice(0, SNAP_LIMIT).forEach((row) => {
      const item = el('div', 'list-row');
      item.dataset.symbol = row.symbol;
      item.dataset.name = row.name || '';
      if (row.symbol === state.tdx.symbol) item.classList.add('active');
      item.append(
        el('span', 'code', row.code),
        el('span', 'nm', row.name || '—'),
        el('span', 'num', fmt.price(row.close)),
        el('span', `num ${cls(row.change_pct)}`, fmt.pct(row.change_pct)),
      );
      frag.append(item);
    });
    list.textContent = '';
    list.append(frag);

    // 快照里带了名称，可补全从搜索/自定义代码进入时缺失的名称
    if (state.tdx.symbol && !state.tdx.name) {
      const found = nameOf(state.tdx.symbol);
      if (found) {
        state.tdx.name = found;
        $('#qName').textContent = found;
      }
    }
    highlight(state.tdx.symbol);

    const day = tradeDay || (rows[0] ? rows[0].datetime.slice(0, 10) : '—');
    $('#snapFoot').textContent =
      `共 ${rows.length} 只 · 交易日 ${day} · 显示前 ${Math.min(rows.length, SNAP_LIMIT)} 条`;
  }

  async function load(force = false): Promise<void> {
    const current = key();
    const foot = $('#snapFoot');
    if (!force && state.tdx.snapshot.key === current && state.tdx.snapshot.rows.length) {
      render();
      return;
    }
    foot.textContent = force ? '重新扫描全市场日线…' : '加载中…';
    if (!state.tdx.snapshot.rows.length) {
      $('#snapList').innerHTML = `<div class="skeleton">${
        force ? '正在重新扫描本地日线文件（约 10 秒）…' : '正在读取本地日线数据…'
      }</div>`;
    }
    try {
      const data = await request<SnapshotResponse>('/snapshot', {
        market: $<HTMLSelectElement>('#snapMarket').value || undefined,
        type: $<HTMLSelectElement>('#snapType').value || undefined,
        only_latest: 'true',
        force: force ? 'true' : undefined,
        limit: 8000,
      });
      state.tdx.snapshot.key = current;
      state.tdx.snapshot.rows = data.items || [];
      render(data.trade_day ?? undefined);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      foot.textContent = `加载失败：${message}`;
      toast(`快照加载失败：${message}`);
    }
  }

  /** 用当前快照反查名称（支持裸代码与带市场前缀两种写法）。 */
  function nameOf(symbol: string): string {
    const query = String(symbol || '').toLowerCase();
    if (!query) return '';
    const row = state.tdx.snapshot.rows.find(
      (item) => item.symbol === query || item.code === query || item.symbol.endsWith(query),
    );
    return row ? row.name : '';
  }

  function highlight(symbol: string | null): void {
    if (!symbol) return;
    const query = String(symbol).toLowerCase();
    $$('#snapList .list-row').forEach((row) => {
      const el0 = row as HTMLElement;
      const value = el0.dataset.symbol || '';
      const hit = value === query || value.endsWith(query) || query.endsWith(value);
      row.classList.toggle('active', hit);
    });
  }

  function bind(): void {
    $('#snapMarket').addEventListener('change', () => void load(false));
    $('#snapType').addEventListener('change', () => void load(false));
    $('#snapRefresh').addEventListener('click', () => void load(true));

    $('#snapList').addEventListener('click', (event) => {
      const target = event.target as HTMLElement;
      const row = target.closest('.list-row') as HTMLElement | null;
      if (!row) return;
      opts.onSelect(row.dataset.symbol || '', row.dataset.name || '');
    });

    // 只绑定快照面板里的排序按钮，避免和 AKShare 页签的排序串台
    $$('#pane-snap .th-sort[data-sort]').forEach((node) => {
      const btn = node as HTMLButtonElement;
      btn.addEventListener('click', () => {
        const sortKey = btn.dataset.sort as 'close' | 'change_pct' | 'code';
        if (state.tdx.snapshot.sort === sortKey) state.tdx.snapshot.dir *= -1;
        else {
          state.tdx.snapshot.sort = sortKey;
          state.tdx.snapshot.dir = sortKey === 'code' ? 1 : -1;
        }
        $$('#pane-snap .th-sort[data-sort]').forEach((other) => {
          const b = other as HTMLButtonElement;
          const active = b.dataset.sort === state.tdx.snapshot.sort;
          b.classList.toggle('active', active);
          const icon = b.querySelector('i');
          if (icon) icon.textContent = active ? (state.tdx.snapshot.dir > 0 ? '↑' : '↓') : '';
        });
        render();
      });
    });
  }

  return { load, render, nameOf, highlight, bind };
}
