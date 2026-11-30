/** 视图一「通达信数据」：把快照、板块、K 线三块组装起来。 */

import type { CandleChart } from '../../chart/candle';
import { $ } from '../../lib/dom';
import { state, storageSet } from '../../state';
import { createBlockPanel } from './blocks';
import { createKlineView } from './kline';
import { createSnapshotPanel } from './snapshot';

export interface TdxView {
  bind(): void;
  enter(): void;
  selectSymbol(symbol: string, name?: string): void;
  setFreq(freq: string, silent?: boolean): void;
  setAdjust(adjust: string, silent?: boolean): void;
  refreshSnapshot(force?: boolean): Promise<void>;
}

export function createTdxView(chart: CandleChart): TdxView {
  const snapshot = createSnapshotPanel({ onSelect: (symbol, name) => selectSymbol(symbol, name) });
  const blocks = createBlockPanel({ onSelect: (symbol, name) => selectSymbol(symbol, name) });
  const kline = createKlineView(chart, {
    nameOf: (symbol) => snapshot.nameOf(symbol),
    highlight: (symbol) => snapshot.highlight(symbol),
  });

  function selectSymbol(symbol: string, name = ''): void {
    if (!symbol) return;
    const resolved = name || snapshot.nameOf(symbol) || '';
    state.tdx.symbol = symbol;
    state.tdx.name = resolved;
    $('#qName').textContent = resolved || '—';
    $('#qSymbol').textContent = symbol.toUpperCase();
    storageSet('tdx.symbol', symbol);
    storageSet('tdx.name', resolved);
    void kline.load();
    void kline.loadXdxr();
  }

  function bind(): void {
    snapshot.bind();
    blocks.bind();
    kline.bindToolbar();
  }

  function enter(): void {
    chart.focus();
    if (!state.tdx.snapshot.rows.length) void snapshot.load(false);
  }

  return {
    bind,
    enter,
    selectSymbol,
    setFreq: (freq, silent = false) => kline.setFreq(freq, silent),
    setAdjust: (adjust, silent = false) => kline.setAdjust(adjust, silent),
    refreshSnapshot: (force = false) => snapshot.load(force),
  };
}
