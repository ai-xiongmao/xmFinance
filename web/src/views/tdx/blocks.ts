/** 左侧「板块」页签：板块清单 → 成分股 → 直达 K 线。 */

import { request } from '../../api/client';
import type { BlockDetail, BlockInfo } from '../../api/types';
import { $, $$, debounce, el } from '../../lib/dom';
import { state } from '../../state';

export interface BlockPanel {
  load(): Promise<void>;
  bind(): void;
}

export function createBlockPanel(opts: {
  onSelect: (symbol: string, name: string) => void;
}): BlockPanel {
  async function load(): Promise<void> {
    const body = $('#blockList');
    if (state.tdx.blocks.length) {
      render();
      return;
    }
    body.innerHTML = '<div class="skeleton">加载板块清单…</div>';
    try {
      const data = await request<{ items: BlockInfo[] }>('/blocks');
      state.tdx.blocks = (data.items || []).slice().sort((a, b) => b.count - a.count);
      render();
    } catch (err) {
      body.innerHTML = `<div class="skeleton">加载失败：${err instanceof Error ? err.message : err}</div>`;
    }
  }

  function render(): void {
    const body = $('#blockList');
    const keyword = ($<HTMLInputElement>('#blockFilter').value || '').trim().toLowerCase();
    const rows = state.tdx.blocks.filter((b) => !keyword || b.name.toLowerCase().includes(keyword));
    const frag = document.createDocumentFragment();
    rows.slice(0, 2000).forEach((block) => {
      const item = el('div', 'block-row');
      item.dataset.name = block.name;
      const left = el('div');
      left.append(el('span', null, block.name));
      if (block.source === 'custom') left.append(el('span', 'badge custom', '自定义'));
      else if (block.source) {
        left.append(el('span', 'badge', block.source === 'hq_cache' ? '客户端' : block.source));
      }
      item.append(left, el('span', 'cnt', `${block.count} 只`));
      frag.append(item);
    });
    body.textContent = '';
    body.append(frag);
    $('#blockFoot').textContent = `共 ${state.tdx.blocks.length} 个板块，非空 ${
      state.tdx.blocks.filter((b) => b.count > 0).length
    } 个`;
  }

  async function loadMembers(name: string): Promise<void> {
    const body = $('#blockList');
    body.innerHTML = '<div class="skeleton">读取板块成分…</div>';
    try {
      const data = await request<BlockDetail>(`/blocks/${encodeURIComponent(name)}`);
      state.tdx.blockMembers = data;
      body.textContent = '';
      const bar = el('div', 'back-bar');
      const back = el('button', null, '‹ 返回板块列表');
      back.addEventListener('click', () => {
        state.tdx.blockMembers = null;
        render();
      });
      bar.append(back, el('span', 'muted', `${data.block.name} · ${data.members.length} 只`));
      body.append(bar);

      const frag = document.createDocumentFragment();
      (data.members || []).forEach((member) => {
        const item = el('div', 'list-row mem');
        item.dataset.symbol = member.symbol;
        item.dataset.name = member.name || '';
        item.append(el('span', 'code', member.code), el('span', 'nm', member.name || '—'));
        frag.append(item);
      });
      body.append(frag);
      $('#blockFoot').textContent = `板块「${data.block.name}」成分 ${data.members.length} 只，点击查看行情`;
    } catch (err) {
      body.innerHTML = `<div class="skeleton">读取失败：${err instanceof Error ? err.message : err}</div>`;
    }
  }

  function bind(): void {
    $$('.tab').forEach((node) => {
      const tab = node as HTMLButtonElement;
      tab.addEventListener('click', () => {
        $$('.tab').forEach((t) => t.classList.toggle('active', t === tab));
        $('#pane-snap').classList.toggle('hidden', tab.dataset.tab !== 'snap');
        $('#pane-blocks').classList.toggle('hidden', tab.dataset.tab !== 'blocks');
        if (tab.dataset.tab === 'blocks') void load();
      });
    });

    $('#blockFilter').addEventListener(
      'input',
      debounce(() => {
        if (!state.tdx.blockMembers) render();
      }, 150),
    );

    $('#blockList').addEventListener('click', (event) => {
      const target = event.target as HTMLElement;
      const member = target.closest('.list-row.mem') as HTMLElement | null;
      if (member) {
        opts.onSelect(member.dataset.symbol || '', member.dataset.name || '');
        return;
      }
      const block = target.closest('.block-row') as HTMLElement | null;
      if (block) void loadMembers(block.dataset.name || '');
    });
  }

  return { load, bind };
}
