/** 顶栏搜索：代码 / 名称 / 拼音首字母联想，两个视图行为不同。 */

import { request } from '../../api/client';
import type { SecurityItem, SecurityListResponse } from '../../api/types';
import { $, $$, debounce, el } from '../../lib/dom';
import { state } from '../../state';

export interface SearchBox {
  bind(): void;
  hide(): void;
  reset(value?: string): void;
}

export function createSearch(opts: {
  onSelect: (symbol: string, name: string) => void;
  onAkFilter: (keyword: string) => void;
}): SearchBox {
  let items: SecurityItem[] = [];
  let activeIndex = -1;

  function hide(): void {
    $('#suggest').classList.add('hidden');
    items = [];
    activeIndex = -1;
  }

  function renderSuggest(next: SecurityItem[]): void {
    const box = $('#suggest');
    box.textContent = '';
    items = next;
    activeIndex = -1;
    if (!next.length) {
      hide();
      return;
    }
    next.forEach((item) => {
      const row = el('div', 'suggest-item');
      row.append(
        el('span', 'sym', item.symbol.toUpperCase()),
        el('span', null, item.name || '—'),
        el('span', 'tag', item.type_label || ''),
      );
      row.addEventListener('mousedown', (event) => {
        event.preventDefault();
        opts.onSelect(item.symbol, item.name);
        hide();
        $<HTMLInputElement>('#search').value = '';
      });
      box.append(row);
    });
    box.classList.remove('hidden');
  }

  function bind(): void {
    const input = $<HTMLInputElement>('#search');

    input.addEventListener(
      'input',
      debounce(() => {
        const keyword = input.value.trim();
        if (state.view === 'ak') {
          state.ak.keyword = keyword;
          opts.onAkFilter(keyword);
          return;
        }
        if (state.view !== 'tdx') return;
        if (!keyword) {
          hide();
          return;
        }
        void request<SecurityListResponse>('/securities', { keyword, limit: 12, only_local: 'true' })
          .then((data) => renderSuggest(data.items || []))
          .catch(() => hide());
      }, 220),
    );

    input.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        hide();
        return;
      }

      if (state.view === 'ak') {
        if (event.key === 'Enter') {
          event.preventDefault();
          const row = $('#akList').querySelector('.ak-row') as HTMLElement | null;
          if (row) opts.onSelect(row.dataset.symbol || '', row.dataset.name || '');
        }
        return;
      }
      if (state.view !== 'tdx') return;

      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        const rows = $$('#suggest .suggest-item');
        if (!rows.length) return;
        event.preventDefault();
        activeIndex = (activeIndex + (event.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length;
        rows.forEach((row, i) => row.classList.toggle('active', i === activeIndex));
        return;
      }

      if (event.key === 'Enter') {
        event.preventDefault();
        if (activeIndex >= 0 && items[activeIndex]) {
          opts.onSelect(items[activeIndex].symbol, items[activeIndex].name);
        } else if (items.length) {
          opts.onSelect(items[0].symbol, items[0].name);
        } else {
          const raw = input.value.trim();
          if (raw) opts.onSelect(raw, '');
        }
        hide();
        input.blur();
      }
    });

    document.addEventListener('click', (event) => {
      const target = event.target as HTMLElement | null;
      if (!target?.closest('.search-wrap')) hide();
    });
  }

  function reset(value = ''): void {
    const input = $<HTMLInputElement>('#search');
    input.value = value;
    hide();
  }

  return { bind, hide, reset };
}
