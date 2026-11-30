/** 全局状态与本地记忆。 */

import type { Adjust, AkSymbol, OverviewResponse, SnapshotItem } from './api/types';

export type ViewName = 'tdx' | 'ak' | 'task' | 'ind';

export interface TdxState {
  symbol: string | null;
  name: string;
  freq: string;
  adjust: string;
  range: number;
  snapshot: {
    key: string;
    rows: SnapshotItem[];
    sort: 'code' | 'close' | 'change_pct';
    dir: number;
  };
  blocks: import('./api/types').BlockInfo[];
  blockMembers: import('./api/types').BlockDetail | null;
  /** 递增的请求序号，用于丢弃过期响应（快速连点时不显示旧数据）。 */
  reqId: number;
}

export interface AkState {
  symbol: string | null;
  keyword: string;
  limit: number;
  /** K 线复权口径：none 原始价 / qfq 前复权 / hfq 后复权。 */
  adjust: Adjust;
  sort: { key: 'progress' | 'code' | 'name'; dir: number };
  rows: AkSymbol[];
  summary: { symbols: number; completed: number; incomplete: number; errors: number; bars: number } | null;
  total: number;
  reqId: number;
}

export interface AppState {
  view: ViewName;
  tdx: TdxState;
  ak: AkState;
  task: OverviewResponse | null;
  taskTimer: number;
}

const ADJUSTS: readonly string[] = ['none', 'qfq', 'hfq'];

/** 从本地记忆恢复上次的复权口径，非法值回落前复权。 */
function readAdjust(key: string): Adjust {
  const value = storageGet(key);
  return value && ADJUSTS.includes(value) ? (value as Adjust) : 'qfq';
}

export const state: AppState = {
  view: 'tdx',
  tdx: {
    symbol: null,
    name: '',
    freq: 'day',
    adjust: 'qfq',
    range: 750,
    snapshot: { key: '', rows: [], sort: 'change_pct', dir: -1 },
    blocks: [],
    blockMembers: null,
    reqId: 0,
  },
  ak: {
    symbol: null,
    keyword: '',
    limit: 750,
    adjust: readAdjust('ak.adjust'),
    sort: { key: 'progress', dir: -1 },
    rows: [],
    summary: null,
    total: 0,
    reqId: 0,
  },
  task: null,
  taskTimer: 0,
};

/** localStorage 在隐私模式下会抛异常，统一吞掉。 */
export function storageGet(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function storageSet(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* 忽略 */
  }
}
