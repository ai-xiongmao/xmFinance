/**
 * 「指标目录」视图：展示 backtrader 全部技术指标的结构化目录。
 *
 * 数据来自后端 `/api/ak/indicators`（静态 JSON，由
 * `python -m data.backtest.gen_indicators` 生成）。按分类分组展示，
 * 支持按名字/别名过滤，点开某指标看参数与输出线。
 */

import { request } from '../api/client';
import type { IndicatorItem, IndicatorsResponse } from '../api/types';
import { $ } from '../lib/dom';

export interface IndicatorsView {
  bind(): void;
  enter(): void;
  leave(): void;
}

export function createIndicatorsView(): IndicatorsView {
  let items: IndicatorItem[] = [];
  let loaded = false;

  async function load(): Promise<void> {
    const meta = $('#indMeta');
    try {
      const data = await request<IndicatorsResponse>('/ak/indicators');
      items = data.indicators;
      meta.textContent = `${data.count} 个主指标 · 含别名共 ${data.count_with_aliases} 个名字 · ${data.source} ${data.version}`;
      loaded = true;
      render();
    } catch (err) {
      meta.textContent = '指标目录加载失败';
      const wrap = $('#indList');
      wrap.textContent = '';
      const tip = document.createElement('p');
      tip.className = 'muted';
      tip.textContent = err instanceof Error ? err.message : String(err);
      wrap.appendChild(tip);
    }
  }

  function render(): void {
    const wrap = $('#indList');
    const keyword = ($<HTMLInputElement>('#indFilter').value || '').trim().toLowerCase();
    wrap.textContent = '';

    const filtered = keyword
      ? items.filter((it) => `${it.name} ${it.aliases.join(' ')} ${it.category}`.toLowerCase().includes(keyword))
      : items;

    if (filtered.length === 0) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = '没有匹配的指标';
      wrap.appendChild(p);
      return;
    }

    const groups = new Map<string, IndicatorItem[]>();
    for (const it of filtered) {
      const arr = groups.get(it.category) ?? [];
      arr.push(it);
      groups.set(it.category, arr);
    }

    for (const [category, list] of [...groups.entries()].sort()) {
      const section = document.createElement('section');
      section.className = 'ind-group';

      const head = document.createElement('h3');
      head.className = 'ind-group-title';
      head.textContent = `${category}（${list.length}）`;
      section.appendChild(head);

      const grid = document.createElement('div');
      grid.className = 'ind-grid';
      for (const it of list) grid.appendChild(card(it));
      section.appendChild(grid);
      wrap.appendChild(section);
    }
  }

  function card(it: IndicatorItem): HTMLElement {
    const el = document.createElement('div');
    el.className = 'ind-card';

    const name = document.createElement('div');
    name.className = 'ind-name';
    name.textContent = it.name;
    if (it.aliases.length) {
      const alias = document.createElement('span');
      alias.className = 'ind-alias';
      alias.textContent = it.aliases.join(' · ');
      name.appendChild(alias);
    }
    el.appendChild(name);

    if (it.doc) {
      const doc = document.createElement('div');
      doc.className = 'ind-doc';
      doc.textContent = it.doc;
      el.appendChild(doc);
    }

    if (Object.keys(it.params).length) {
      const params = document.createElement('div');
      params.className = 'ind-params';
      params.textContent = Object.entries(it.params)
        .map(([k, v]) => `${k}=${v}`)
        .join('，');
      el.appendChild(params);
    }

    if (it.lines.length) {
      const lines = document.createElement('div');
      lines.className = 'ind-lines';
      lines.textContent = '输出：' + it.lines.join(' / ');
      el.appendChild(lines);
    }

    return el;
  }

  return {
    bind(): void {
      $<HTMLInputElement>('#indFilter').addEventListener('input', render);
    },
    enter(): void {
      if (!loaded) void load();
    },
    leave(): void {},
  };
}
