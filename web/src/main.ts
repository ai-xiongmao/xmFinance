/**
 * 前端入口：创建三个视图，负责视图切换与地址栏同步。
 *
 * 分层约定：
 *   api/   —— 只认 HTTP，不碰 DOM
 *   chart/ —— 只认 canvas 与 Candle[]，不认业务
 *   views/ —— 只认各自视图的 DOM 与 api/，视图之间不互相 import
 *   main   —— 唯一知道「有三个视图」的地方
 */

import { resolveApi, request } from './api/client';
import type { Adjust, HealthResponse } from './api/types';
import { createChart } from './chart/candle';
import { $, $$ } from './lib/dom';
import { syncUrl } from './lib/url';
import { state, storageGet, storageSet, type ViewName } from './state';
import { createAkView } from './views/ak';
import { createSearch } from './views/tdx/search';
import { createTaskView } from './views/task';
import { createIndicatorsView } from './views/indicators';
import { ADJUST_OPTIONS, FREQ_OPTIONS } from './views/tdx/kline';
import { createTdxView } from './views/tdx';

const SEARCH_PLACEHOLDER: Record<'tdx' | 'ak', string> = {
  tdx: '代码 / 名称 / 拼音首字母，如 600000、浦发、PFYH',
  ak: '过滤已同步标的（代码 / 名称），回车选中第一条',
};

const VIEWS: ViewName[] = ['tdx', 'ak', 'task', 'ind'];

function main(): void {
  const tdxChart = createChart(
    $<HTMLCanvasElement>('#chart'),
    $<HTMLDivElement>('#tooltip'),
    $<HTMLDivElement>('#chartEmpty'),
  );
  const akChart = createChart(
    $<HTMLCanvasElement>('#akChart'),
    $<HTMLDivElement>('#akTooltip'),
    $<HTMLDivElement>('#akEmpty'),
  );

  const tdx = createTdxView(tdxChart);
  const ak = createAkView(akChart);
  const task = createTaskView();
  const ind = createIndicatorsView();

  const search = createSearch({
    onSelect: (symbol, name) => {
      if (state.view === 'ak') void ak.select(symbol);
      else tdx.selectSymbol(symbol, name);
    },
    onAkFilter: (keyword) => ak.setFilter(keyword),
  });

  async function loadHealth(): Promise<void> {
    const dot = $('#dot');
    const text = $('#statusText');
    try {
      const data = await request<HealthResponse>('/health');
      dot.className = 'dot ok';
      text.textContent = `就绪 · 最新交易日 ${data.latest_trade_day || '—'} · 板块 ${data.blocks}`;
      const root = data.tdx && data.tdx.root ? data.tdx.root : '';
      $('#brandSub').textContent = `只读数据源 ${root}`;
    } catch (err) {
      dot.className = 'dot err';
      text.textContent = `数据服务异常：${err instanceof Error ? err.message : err}`;
    }
  }

  function switchView(next: ViewName): void {
    const view: ViewName = VIEWS.includes(next) ? next : 'tdx';
    state.view = view;

    $$('#mainNav button').forEach((node) => {
      const btn = node as HTMLButtonElement;
      btn.classList.toggle('active', btn.dataset.view === view);
    });
    VIEWS.forEach((name) => {
      $(`#view-${name}`).classList.toggle('hidden', name !== view);
    });

    const wrap = $('#searchWrap');
    const input = $<HTMLInputElement>('#search');
    if (view === 'task' || view === 'ind') {
      wrap.classList.add('hidden');
      task.leave();
      ind.leave();
    } else {
      wrap.classList.remove('hidden');
      input.placeholder = SEARCH_PLACEHOLDER[view];
      search.reset(view === 'ak' ? state.ak.keyword : '');
    }

    storageSet('tdx.view', view);
    syncUrl();

    if (view === 'tdx') tdx.enter();
    else if (view === 'ak') ak.enter();
    else if (view === 'ind') ind.enter();
    else task.enter();
  }

  function readInitialView(params: URLSearchParams): ViewName {
    const fromUrl = params.get('view');
    const saved = storageGet('tdx.view');
    const candidate = fromUrl || saved;
    return VIEWS.includes(candidate as ViewName) ? (candidate as ViewName) : 'tdx';
  }

  async function init(): Promise<void> {
    tdx.bind();
    ak.bind();
    task.bind();
    ind.bind();
    search.bind();

    $$('#mainNav button').forEach((node) => {
      const btn = node as HTMLButtonElement;
      btn.addEventListener('click', () => switchView(btn.dataset.view as ViewName));
    });

    const online = await resolveApi();
    if (!online) {
      // 后端没起时先给一句人话，比一堆红色 toast 有用
      $('#dot').className = 'dot err';
      $('#statusText').textContent = '后端未连接 · 请先运行 start_all.bat';
      $('#brandSub').textContent = '等待数据服务';
    }
    void loadHealth();

    const params = new URLSearchParams(location.search);
    const view = readInitialView(params);

    // 通达信侧：周期 / 复权 先静默应用，避免初始化时连发三次请求
    const qFreq = params.get('freq');
    if (qFreq && (FREQ_OPTIONS as readonly string[]).includes(qFreq)) tdx.setFreq(qFreq, true);
    const qAdjust = params.get('adjust');
    if (qAdjust && (ADJUST_OPTIONS as readonly string[]).includes(qAdjust)) tdx.setAdjust(qAdjust, true);

    const savedSymbol = storageGet('tdx.symbol');
    const savedName = storageGet('tdx.name') || '';
    const savedAk = storageGet('ak.symbol');
    const qSymbol = params.get('symbol');

    // 通达信视图的标的先准备好，切回该页签时立刻有图
    const startSymbol = qSymbol || savedSymbol || 'sh000001';
    const startName = savedName || (startSymbol === 'sh000001' ? '上证指数' : '');
    tdx.selectSymbol(startSymbol, startName);

    if (view === 'ak') {
      state.ak.symbol = qSymbol || savedAk || null;
      // AKShare 视图的口径单独恢复：默认前复权，URL 显式指定时以 URL 为准
      if (qAdjust && (ADJUST_OPTIONS as readonly string[]).includes(qAdjust)) {
        state.ak.adjust = qAdjust as Adjust;
      }
      switchView('ak');
      if (state.ak.symbol) void ak.select(state.ak.symbol);
    } else {
      switchView(view);
    }

    // 页面比后端早打开是常态（浏览器恢复标签页、或先开页面再双击 bat）。
    // 一次性探测失败后就再也不重试，会让页面永久停在「后端未连接」：
    // 列表是空的、点哪儿都没反应，只能手动刷新。这里补一层自动恢复。
    if (!online) void waitForApi();
  }

  /**
   * 后端起来之后自动恢复页面。
   *
   * 每 3 秒探一次，最长 2 分钟；探到就整页重载一次 —— 状态都在 URL 与
   * localStorage 里（view / symbol / adjust），重载后正好回到原处，
   * 比逐个视图手工补数据可靠。
   */
  async function waitForApi(): Promise<void> {
    for (let i = 0; i < 40; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 3000));
      if (!document.hidden && (await resolveApi())) {
        location.reload();
        return;
      }
    }
  }

  void init();
}

main();
