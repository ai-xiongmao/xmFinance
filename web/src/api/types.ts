/** 后端出参的类型定义（与 api/schemas/tdx.py、api/routers/ak.py 一一对应）。 */

export type Freq = 'day' | 'week' | 'month' | '1min' | '5min';
export type Adjust = 'none' | 'qfq' | 'hfq';
export type Market = '' | 'sh' | 'sz' | 'bj';

/** 图表内部统一用这根结构，两个数据源都转成它。 */
export interface Candle {
  datetime: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  amount: number | null;
  /** 后复权乘数（``hfq_close = close × factor``）。AKShare 视图带，通达信视图不带。 */
  factor?: number;
  /** 原始（不复权）收盘。切到复权口径时仍能对照真实成交价。 */
  rawClose?: number;
}

/** 后端 /kline 与 /minute 返回的 bar。 */
export interface ApiBar {
  datetime: string;
  open: number;
  high: number;
  low: number;
  close: number;
  amount: number;
  volume: number;
}

export interface KlineMeta {
  symbol: string;
  code: string;
  market: string;
  market_label?: string | null;
  freq: string;
  adjust: string;
  count: number;
  start?: string | null;
  end?: string | null;
  adjust_events?: number;
  change_pct?: number | null;
}

export interface KlineResponse {
  meta: KlineMeta;
  bars: ApiBar[];
}

export interface MinuteResponse {
  meta: {
    symbol: string;
    code: string;
    market: string;
    freq: string;
    count: number;
    start?: string | null;
    end?: string | null;
  };
  bars: ApiBar[];
}

export interface SecurityItem {
  symbol: string;
  code: string;
  market: string;
  market_label?: string | null;
  name: string;
  pinyin?: string;
  type: string;
  type_label?: string;
  has_day?: boolean;
}

export interface SecurityListResponse {
  total: number;
  count: number;
  items: SecurityItem[];
}

export interface SnapshotItem {
  symbol: string;
  code: string;
  market: string;
  market_label?: string | null;
  name: string;
  type: string;
  type_label?: string;
  datetime: string;
  open: number;
  high: number;
  low: number;
  close: number;
  amount: number;
  volume: number;
  prev_close: number;
  change: number;
  change_pct: number | null;
}

export interface SnapshotResponse {
  count: number;
  trade_day: string | null;
  items: SnapshotItem[];
}

export interface BlockInfo {
  name: string;
  source: string;
  file: string;
  count: number;
  header?: string;
  updated_at?: string | null;
}

export interface BlockDetail {
  block: BlockInfo;
  members: Array<{ symbol: string; code: string; market: string; name: string }>;
}

export interface XdxrItem {
  date: string;
  dividend: number;
  songzhuan: number;
  peigu: number;
  peigujia: number;
  dividend_per_10: number;
}

export interface HealthResponse {
  status: string;
  tdx: { root?: string } & Record<string, unknown>;
  markets: Record<string, Record<string, number>>;
  latest_trade_day: string | null;
  gbbq: Record<string, unknown>;
  blocks: number;
}

/* ---------------------------- AKShare 侧 ---------------------------- */

/** stock_sync 表的一行（后端 `SYMBOL_COLUMNS` 全字段）。 */
export interface AkSymbol {
  id: number;
  symbol: string;
  code: string;
  market: string;
  sec_type: string;
  name: string | null;
  list_date: string | null;
  is_delisted: boolean;
  delist_date: string | null;
  daily_start: string | null;
  daily_end: string | null;
  cursor_date: string | null;
  remaining_days: number | null;
  loaded_bars: number;
  status: string;
  is_completed: boolean;
  volume_unit: string | null;
  source: string | null;
  retry_count: number;
  last_error: string | null;
  last_sync_at: string | null;
  progress: number;
}

export interface AkSymbolResponse {
  total: number;
  count: number;
  summary: {
    symbols: number;
    completed: number;
    incomplete: number;
    errors: number;
    bars: number;
  };
  items: AkSymbol[];
}

export interface AkBarRow {
  symbol: string;
  trade_date: string;
  open: number | null;
  high: number | null;
  low: number | null;
  close: number | null;
  volume: number | null;
  amount: number | null;
  adj_factor: number | null;
  hfq_close: number | null;
  volume_unit: string | null;
  source: string | null;
  fetched_at: string | null;
}

export interface TdxCompare {
  available: boolean;
  matched?: boolean;
  reason?: string;
  date?: string;
  ak_close?: number;
  tdx_close?: number;
  tdx_last_close?: number;
  tdx_last_date?: string;
  diff?: number;
  diff_pct?: number | null;
  shared_days?: number;
}

export interface AkBarsResponse {
  meta: AkSymbol & { volume_unit: string };
  count: number;
  bars: AkBarRow[];
  tdx: TdxCompare;
}

export interface RunItem {
  id: number;
  started_at: string | null;
  finished_at: string | null;
  trigger: string;
  symbols: number;
  bars_written: number;
  requests: number;
  status: string;
  detail: string | null;
}

/** 手动执行一轮同步的状态（后端 `data/akshare/manual.py` 的 payload）。 */
export interface ManualState {
  running: boolean;
  status: string | null;
  pid: number | null;
  started_at: string | null;
  finished_at: string | null;
  /** 已运行/总耗时（秒） */
  elapsed: number | null;
  /** 本轮已完成只数 / 计划只数 */
  done: number;
  total: number;
  symbols: number;
  bars_written: number;
  requests: number;
  error: string | null;
  /** 本次执行上限：null=按配置，0=不限（全部待同步），>0=指定只数 */
  limit?: number | null;
  stop_requested: boolean;
  /** 调度进程此刻正在跑本轮（也可以被「停止」） */
  scheduler_busy: boolean;
  log_path: string | null;
}

export interface TaskState {
  enabled: boolean;
  running: boolean;
  pid: number | null;
  started_at: string | null;
  stopped_at: string | null;
  heartbeat: string | null;
  heartbeat_age: number | null;
  next_run_at: string | null;
  cron: string;
  timezone: string;
  last_skipped_at: string | null;
  last_error: string | null;
  state_file: string;
  last_run: RunItem | null;
  manual: ManualState;
  /** 非空表示现在不能点「立即执行」，内容即原因 */
  busy_reason: string | null;
}

export interface TaskConfig {
  root: string;
  db_path: string;
  parquet_dir: string;
  storage: string;
  cron: string;
  timezone: string;
  enabled: boolean;
  interval: number;
  cooldown: number;
  chunk_days: number;
  max_symbols_per_run: number;
  max_retries: number;
  retry_backoff: number;
  close_at: string;
  seed_indices: string[];
  seed_stocks: boolean;
  export_csv: boolean;
}

export interface OverviewResponse {
  available: boolean;
  config: TaskConfig;
  task: TaskState;
  counts: {
    symbols: number;
    completed: number;
    pending: number;
    no_data: number;
    errors: number;
    bars: number;
  };
  calendar: {
    start: string | null;
    end: string | null;
    days: number;
    latest_trade_day: string | null;
    next_trade_day: string | null;
  };
  bars: {
    start: string | null;
    end: string | null;
    symbols: number;
    rows: number;
    partitions: number;
    size_mb: number;
  };
  db: { path: string; size_mb: number | null };
}

export interface TaskResponse {
  config: TaskConfig;
  task: TaskState;
  note?: string;
  stopped?: { stopped: boolean; graceful?: boolean; pid?: number; reason?: string };
}

/* ---------------------------- 指标目录 ---------------------------- */

export interface IndicatorItem {
  name: string;
  aliases: string[];
  category: string;
  module: string;
  params: Record<string, unknown>;
  lines: string[];
  doc: string;
}

export interface IndicatorsResponse {
  source: string;
  version: string;
  count: number;
  count_with_aliases: number;
  indicators: IndicatorItem[];
}
