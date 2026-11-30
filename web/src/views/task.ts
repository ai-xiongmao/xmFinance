/** 视图三「同步任务」：启用开关、手动执行、配置内容、最后一次执行、运行记录。 */

import { request } from '../api/client';
import type { OverviewResponse, RunItem, TaskResponse } from '../api/types';
import { $, el, toast } from '../lib/dom';
import { fmt } from '../lib/format';
import { state } from '../state';

/** 空闲时的刷新间隔 */
const REFRESH_MS = 15_000;
/** 手动执行中的刷新间隔：进度要跟得上，但别把后端当轮询靶子 */
const RUNNING_MS = 3_000;

export interface TaskView {
  bind(): void;
  enter(): void;
  leave(): void;
}

function kvList(
  target: Element,
  pairs: Array<[string, string | number | null | undefined, boolean?]>,
): void {
  target.textContent = '';
  pairs.forEach(([label, value, mono]) => {
    target.append(
      el('dt', null, label),
      el('dd', mono ? 'mono' : null, value == null ? '—' : String(value)),
    );
  });
}

function runStatusLabel(status: string | null | undefined): string {
  return (
    {
      ok: '成功',
      running: '执行中',
      error: '失败',
      blocked: '被限流',
      empty: '无标的',
      skipped: '已跳过',
      interrupted: '已中断',
      stopped: '已停止',
      idle: '空闲',
      busy: '被占用',
    } as Record<string, string>
  )[status || ''] || status || '—';
}

/** 秒 → 「1 小时 3 分」；进度文案里用，太长的数字反而不好读 */
function fmtDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return '—';
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h) return `${h} 小时 ${m} 分`;
  if (m) return `${m} 分 ${s} 秒`;
  return `${s} 秒`;
}

function field(form: HTMLFormElement, name: string): HTMLInputElement {
  const node = form.elements.namedItem(name);
  if (!(node instanceof HTMLInputElement)) throw new Error(`表单缺少字段 ${name}`);
  return node;
}

export function createTaskView(): TaskView {
  /** 上一次用来生成选项的「单次最多标的数」，避免 3 秒轮询反复重建下拉框 */
  let limitBuiltFor = -1;

  /**
   * 「本次数量」下拉框：只影响这一次手动执行，定时任务仍按配置推进。
   *
   * 选项跟着配置走，而不是写死 500/2000——用户在配置区把上限改掉后，
   * 这里的「按配置」必须同步变化，否则页面上的数字会自相矛盾。
   */
  function fillLimitOptions(cap: number): void {
    if (cap === limitBuiltFor) return;
    limitBuiltFor = cap;
    const select = $<HTMLSelectElement>('#taskLimit');
    const keep = select.value;
    const options: Array<[string, string]> = [
      ['', `按配置（${fmt.int(cap)} 只）`],
      [String(cap * 2), `${fmt.int(cap * 2)} 只`],
      [String(cap * 4), `${fmt.int(cap * 4)} 只`],
      ['0', '全部待同步'],
    ];
    select.textContent = '';
    for (const [value, label] of options) {
      const opt = document.createElement('option');
      opt.value = value;
      opt.textContent = label;
      select.append(opt);
    }
    select.value = options.some(([v]) => v === keep) ? keep : '';
  }

  function fillCfgForm(data: OverviewResponse['config']): void {
    const form = $<HTMLFormElement>('#cfgForm');
    field(form, 'cron').value = data.cron || '';
    field(form, 'interval').value = String(data.interval);
    field(form, 'chunk_days').value = String(data.chunk_days);
    field(form, 'max_symbols_per_run').value = String(data.max_symbols_per_run);
  }

  function render(data: OverviewResponse): void {
    const config = data.config;
    const task = data.task;
    const counts = data.counts;
    const calendar = data.calendar;
    const bars = data.bars;
    const db = data.db;

    const enabled = !!task.enabled;
    const running = !!task.running;
    const lastRun = task.last_run;
    const manual = task.manual;
    const manualRunning = !!manual.running;

    // ---- 状态区：手动执行中 / 调度运行中 / 已启用未运行 / 已停用 ----
    const dot = $('#taskDot');
    const badge = $('#taskBadge');
    const stateText = $('#taskStateText');
    const stateSub = $('#taskStateSub');
    dot.className = 'dot';
    badge.className = 'badge';

    if (manualRunning) {
      dot.classList.add('ok');
      badge.classList.add('on');
      badge.textContent = '手动执行中';
      stateText.textContent = '手动同步执行中';
      stateSub.textContent =
        `pid ${manual.pid} · 已完成 ${manual.done}/${manual.total || '?'} 只 · 已运行 ${fmtDuration(manual.elapsed)}`;
    } else if (running) {
      // 调度进程活着 ≠ 正在同步：只有上轮状态还是 running 才算「正在执行」
      const busy = lastRun?.status === 'running';
      dot.classList.add('ok');
      badge.classList.add('on');
      badge.textContent = busy ? '定时执行中' : '调度运行中';
      stateText.textContent = busy ? '定时同步执行中' : '调度进程运行中';
      stateSub.textContent = busy
        ? `pid ${task.pid} · 已处理 ${lastRun?.symbols ?? 0} 只 · 开始 ${fmt.time(lastRun?.started_at || '')}`
        : `pid ${task.pid} · 心跳 ${fmt.time(task.heartbeat)}`;
    } else if (enabled) {
      dot.classList.add('warn');
      badge.classList.add('off');
      badge.textContent = '已启用 · 未运行';
      stateText.textContent = '任务已启用，但调度进程未运行';
      stateSub.textContent = '启动命令：python -m data serve';
    } else {
      badge.classList.add('off');
      badge.textContent = '已停用';
      stateText.textContent = '任务已停用';
      stateSub.textContent = '不会自动同步；可用上方「立即执行」手动补数';
    }

    // ---- 手动执行：进度条 + 按钮 ----
    const progress = $('#taskProgress');
    if (manualRunning) {
      progress.classList.remove('hidden');
      const pct = manual.total > 0 ? Math.min(100, (manual.done / manual.total) * 100) : 0;
      $<HTMLElement>('#taskProgressBar').style.width = `${pct.toFixed(1)}%`;
      $('#taskProgressText').textContent =
        `写入 ${fmt.int(manual.bars_written)} 行 · 请求 ${fmt.int(manual.requests)} 次`;
    } else {
      progress.classList.add('hidden');
    }

    const runBtn = $<HTMLButtonElement>('#taskRun');
    const stopBtn = $<HTMLButtonElement>('#taskStop');
    const runHint = $('#taskRunHint');
    // 手动任务与「调度进程正在跑的这一轮」都能停：两边读的是同一个 stop.flag
    const stoppable = manualRunning || !!manual.scheduler_busy;
    runBtn.disabled = manualRunning || !!task.busy_reason;
    runBtn.textContent = manualRunning ? '执行中…' : '立即执行';
    stopBtn.disabled = !stoppable;
    stopBtn.textContent = manual.stop_requested ? '停止中…' : '停止';

    // 「本次数量」：多选几个批次能一次补齐，但定时任务的口径不变
    const limitSel = $<HTMLSelectElement>('#taskLimit');
    fillLimitOptions(config.max_symbols_per_run);
    limitSel.disabled = manualRunning || !!task.busy_reason;
    const hint = (): string => {
      if (task.busy_reason) return task.busy_reason;
      if (limitSel.value === '0') {
        // 1 只 1 秒是限速下限，实际还要算请求与写盘，只报量级不报精确值
        return `全部 ${fmt.int(data.counts.pending)} 只待同步，约 ${fmtDuration(data.counts.pending)}`;
      }
      if (enabled && !running) return '调度进程未运行，不影响手动执行';
      return '';
    };
    runHint.textContent = hint();
    limitSel.onchange = () => {
      runHint.textContent = hint();
    };

    const toggle = $<HTMLButtonElement>('#taskToggle');
    toggle.setAttribute('aria-checked', enabled ? 'true' : 'false');
    const knob = toggle.querySelector('span');
    if (knob) knob.textContent = enabled ? '已启用' : '已停用';

    kvList($('#taskKv'), [
      ['CRON 表达式', config.cron, true],
      ['时区', config.timezone],
      ['下次执行', running ? task.next_run_at || '—' : '调度进程未运行'],
      ['最近执行开始', lastRun ? fmt.time(lastRun.started_at) : '—'],
      ['最近执行结束', lastRun ? fmt.time(lastRun.finished_at || '（未结束）') : '—'],
      [
        '最近执行结果',
        lastRun
          ? `${runStatusLabel(lastRun.status)} · 标的 ${lastRun.symbols} · 写入 ${fmt.int(lastRun.bars_written)} 行`
          : '—',
      ],
      ['最近跳过', task.last_skipped_at ? fmt.time(task.last_skipped_at) : '—'],
      [
        '手动执行',
        manualRunning
          ? `执行中 · ${manual.done}/${manual.total || '?'} 只`
          : runStatusLabel(manual.status),
      ],
      ['最新交易日', calendar.latest_trade_day || '—'],
    ]);

    let note: string;
    if (manualRunning) {
      note = `同步子进程 pid ${manual.pid} 在后台运行，页面每 3 秒刷新；点「停止」会在当前标的写完后退出。`;
    } else if (manual.status === 'error' && manual.error) {
      note = `上次手动执行失败：${manual.error}${manual.log_path ? `（日志 ${manual.log_path}）` : ''}`;
    } else if (running) {
      note = '停用后调度进程会在下一轮触发时读取配置并跳过同步；cron 表达式修改需重启调度进程才生效。';
    } else {
      note = '开关与限速保存后立即写入 config.json；调度进程启动时读取，常驻进程则在下一轮生效。';
    }
    $('#taskNote').textContent = note;

    // ---- 配置区 ----
    kvList($('#cfgKv'), [
      ['请求间隔', `${config.interval} 秒 / 次`],
      ['限流冷却', `${config.cooldown} 秒`],
      ['单次深度', config.chunk_days ? `${config.chunk_days} 个交易日` : '一次补到上市日'],
      ['单次最多标的', `${config.max_symbols_per_run} 只`],
      ['失败重试', `${config.max_retries} 次（退避 ${config.retry_backoff}s 起）`],
      ['收盘判定', `${config.close_at} 之后才算当日完整`],
      ['首批标的', (config.seed_indices || []).join('、') || '—'],
      ['纳入全部 A 股', config.seed_stocks ? '是（含退市）' : '否'],
      ['存储后端', config.storage === 'parquet' ? 'Parquet 分片 + SQLite 元数据' : 'SQLite 单库'],
      ['数据目录', config.root, true],
      ['行情目录', config.parquet_dir, true],
    ]);

    // ---- 数据区 ----
    kvList($('#dataKv'), [
      ['同步表标的', `${fmt.int(counts.symbols)} 只`],
      ['已完成', `${fmt.int(counts.completed)} 只`],
      ['未完成', `${fmt.int(counts.pending)} 只`],
      ['源无数据', `${fmt.int(counts.no_data)} 只`],
      ['异常', `${fmt.int(counts.errors)} 只`],
      ['日线行数', `${fmt.int(counts.bars)} 行`],
      ['日线区间', `${bars.start || '—'} ~ ${bars.end || '—'}`],
      ['行情分片', `${fmt.int(bars.partitions)} 个（${bars.size_mb} MB）`],
      ['交易日历', `${calendar.start || '—'} ~ ${calendar.end || '—'}（${fmt.int(calendar.days)} 天）`],
      ['元数据库大小', db.size_mb == null ? '—' : `${db.size_mb} MB`],
    ]);
    const dbPath = $('#dbPath');
    dbPath.textContent = db.path || '—';
    dbPath.title = db.path || '';

    // 编辑表单回填（避免覆盖用户正在输入的内容）
    if ($('#cfgForm').classList.contains('hidden')) fillCfgForm(config);
  }

  async function loadOverview(): Promise<void> {
    try {
      const data = await request<OverviewResponse>('/ak/overview');
      state.task = data;
      render(data);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      $('#taskStateText').textContent = `读取失败：${message}`;
      $('#taskStateSub').textContent = '请确认后端服务与数据目录可用';
      $('#taskDot').className = 'dot err';
    }
  }

  async function loadRuns(): Promise<void> {
    const tbody = $('#runsTable').querySelector('tbody');
    if (!tbody) return;
    try {
      const data = await request<{ items: RunItem[] }>('/ak/runs', { limit: 15 });
      const items = data.items || [];
      tbody.textContent = '';
      if (!items.length) {
        const tr = el('tr');
        const td = el('td', 'muted', '暂无运行记录');
        td.colSpan = 9;
        tr.append(td);
        tbody.append(tr);
        return;
      }
      items.forEach((run) => {
        const tr = el('tr');
        const statusCls =
          run.status === 'ok'
            ? 'down'
            : ['error', 'blocked', 'interrupted'].includes(run.status)
              ? 'up'
              : '';
        tr.append(
          el('td', null, String(run.id)),
          el('td', null, run.trigger === 'cron' ? '定时' : '手动'),
          el('td', null, fmt.time(run.started_at)),
          el('td', null, fmt.time(run.finished_at || '（未结束）')),
          el('td', 'num', fmt.int(run.symbols)),
          el('td', 'num', fmt.int(run.bars_written)),
          el('td', 'num', fmt.int(run.requests)),
          el('td', statusCls, runStatusLabel(run.status)),
          el('td', 'detail', run.detail || '—'),
        );
        const last = tr.lastElementChild as HTMLElement | null;
        if (last) last.title = run.detail || '';
        tbody.append(tr);
      });
    } catch (err) {
      tbody.textContent = '';
      const tr = el('tr');
      const td = el('td', 'muted', `读取失败：${err instanceof Error ? err.message : err}`);
      td.colSpan = 9;
      tr.append(td);
      tbody.append(tr);
    }
  }

  async function toggle(): Promise<void> {
    if (!state.task) return;
    const next = !state.task.task.enabled;
    const btn = $<HTMLButtonElement>('#taskToggle');
    btn.disabled = true;
    try {
      const data = await request<TaskResponse>('/ak/task', undefined, {
        method: 'PUT',
        body: { enabled: next },
      });
      state.task = { ...state.task, config: data.config, task: data.task };
      render(state.task);
      toast(next ? '任务已启用' : '任务已停用');
      if (data.note) $('#taskNote').textContent = data.note;
    } catch (err) {
      toast(`保存失败：${err instanceof Error ? err.message : err}`);
    } finally {
      btn.disabled = false;
    }
  }

  async function saveConfig(event: Event): Promise<void> {
    event.preventDefault();
    if (!state.task) return;
    const form = $<HTMLFormElement>('#cfgForm');
    const payload = {
      cron: field(form, 'cron').value.trim(),
      interval: Number(field(form, 'interval').value),
      chunk_days: Number(field(form, 'chunk_days').value),
      max_symbols_per_run: Number(field(form, 'max_symbols_per_run').value),
    };
    try {
      const data = await request<TaskResponse>('/ak/task', undefined, { method: 'PUT', body: payload });
      state.task = { ...state.task, config: data.config, task: data.task };
      render(state.task);
      form.classList.add('hidden');
      $('#cfgEditBtn').textContent = '编辑';
      toast('配置已保存');
      if (data.note) $('#taskNote').textContent = data.note;
    } catch (err) {
      toast(`保存失败：${err instanceof Error ? err.message : err}`);
    }
  }

  /** 手动执行一轮：拉起子进程后立刻返回，进度靠轮询。 */
  async function runNow(): Promise<void> {
    if (!state.task) {
      toast('还没读到任务状态，请稍后再试');
      return;
    }
    const btn = $<HTMLButtonElement>('#taskRun');
    const select = $<HTMLSelectElement>('#taskLimit');
    // 空串＝按配置（不传 limit，交给后端读 max_symbols_per_run）
    const limit = select.value === '' ? null : Number(select.value);
    btn.disabled = true;
    select.disabled = true;
    btn.textContent = '启动中…';
    try {
      const data = await request<TaskResponse>('/ak/task/run', undefined, {
        method: 'POST',
        body: { limit },
      });
      state.task = { ...state.task, config: data.config, task: data.task };
      render(state.task);
      toast(`已启动同步进程（pid ${data.task.manual.pid}）`);
      if (data.note) $('#taskNote').textContent = data.note;
      void loadRuns();
      schedule();
    } catch (err) {
      toast(`启动失败：${err instanceof Error ? err.message : err}`);
      await loadOverview();
    }
  }

  /** 停止手动同步：后端先写停止标记，最多等 12 秒才强杀。 */
  async function stopNow(): Promise<void> {
    const btn = $<HTMLButtonElement>('#taskStop');
    btn.disabled = true;
    btn.textContent = '停止中…';
    try {
      const data = await request<TaskResponse>('/ak/task/stop', undefined, { method: 'POST' });
      if (state.task) {
        state.task = { ...state.task, config: data.config, task: data.task };
        render(state.task);
      }
      toast(data.note || '已请求停止');
      if (data.note) $('#taskNote').textContent = data.note;
      void loadRuns();
      schedule();
    } catch (err) {
      toast(`停止失败：${err instanceof Error ? err.message : err}`);
      await loadOverview();
    }
  }

  function bind(): void {
    $('#taskToggle').addEventListener('click', () => void toggle());
    $('#runsRefresh').addEventListener('click', () => void loadRuns());
    $('#taskRun').addEventListener('click', () => void runNow());
    $('#taskStop').addEventListener('click', () => void stopNow());

    $('#cfgEditBtn').addEventListener('click', () => {
      const form = $('#cfgForm');
      const hidden = form.classList.toggle('hidden');
      $('#cfgEditBtn').textContent = hidden ? '编辑' : '收起';
      if (!hidden && state.task) fillCfgForm(state.task.config);
    });

    $('#cfgCancel').addEventListener('click', () => {
      $('#cfgForm').classList.add('hidden');
      $('#cfgEditBtn').textContent = '编辑';
    });

    $('#cfgForm').addEventListener('submit', (event) => void saveConfig(event));
  }

  /** 按当前状态决定下一次刷新间隔：执行中 3 秒，空闲 15 秒。 */
  function schedule(): void {
    if (state.taskTimer) window.clearTimeout(state.taskTimer);
    const busy = !!state.task?.task?.manual?.running;
    state.taskTimer = window.setTimeout(() => void tick(), busy ? RUNNING_MS : REFRESH_MS);
  }

  async function tick(): Promise<void> {
    if (state.view !== 'task') return;
    await Promise.all([loadOverview(), loadRuns()]);
    if (state.view === 'task') schedule();
  }

  function enter(): void {
    leave();
    // 先读一次状态再排刷新：执行中要立刻切到 3 秒间隔，而不是等一个 15 秒周期
    void loadOverview().then(() => schedule());
    void loadRuns();
  }

  function leave(): void {
    if (state.taskTimer) {
      window.clearTimeout(state.taskTimer);
      state.taskTimer = 0;
    }
  }

  return { bind, enter, leave };
}
