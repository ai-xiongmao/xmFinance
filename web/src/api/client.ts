/**
 * HTTP 客户端：全前端只有这里知道「后端在哪」。
 *
 * baseUrl 优先级：
 *   1. `VITE_API_BASE`（构建/启动时注入，用于前后端分离部署）
 *   2. 同源 `/api`（Vite dev 代理、后端托管 dist、反向代理都走这条）
 *
 * 没有写死的 `127.0.0.1:8000`：三进程模式下前后端本来就该通过代理或同源域名汇合，
 * 直连某个固定端口只会让「换端口/换机器」变成一次改代码。
 */

const ENV_BASE = (import.meta.env.VITE_API_BASE as string | undefined)?.replace(/\/+$/, '');
const SAME_ORIGIN = '/api';

const base = ENV_BASE || SAME_ORIGIN;

export function apiBase(): string {
  return base;
}

/**
 * 启动前确认后端可达，好把「服务没起」和「没有数据」区分开。
 *
 * 注意不能只看 `res.ok`：通达信目录缺失时 `/health` 会返回 503，但那仍然是
 * 我们自己的 API，不该被误判成「后端不可达」。
 *
 * 返回 false 时页面会显示「后端未连接，请运行 start_all.bat」这类提示，
 * 而不是一个空白图表。
 */
export async function resolveApi(): Promise<boolean> {
  if (ENV_BASE) return true;
  try {
    const res = await fetch(`${base}/health`, { cache: 'no-store' });
    return (res.headers.get('content-type') || '').includes('json');
  } catch {
    return false;
  }
}

type Params = Record<string, string | number | boolean | null | undefined>;

function qs(params?: Params): string {
  if (!params) return '';
  const usp = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') usp.set(key, String(value));
  }
  const text = usp.toString();
  return text ? `?${text}` : '';
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
  body?: unknown;
}

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export async function request<T>(path: string, params?: Params, opts: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  let body: BodyInit | undefined;

  if (opts.body !== undefined) {
    body = JSON.stringify(opts.body);
    headers['Content-Type'] = 'application/json';
  }

  const res = await fetch(`${base}${path}${qs(params)}`, {
    method: opts.method || 'GET',
    headers,
    body,
    cache: 'no-store',
  });

  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const payload: unknown = await res.json();
      const maybe = payload as { detail?: unknown };
      if (maybe && maybe.detail) {
        detail = typeof maybe.detail === 'string' ? maybe.detail : JSON.stringify(maybe.detail);
      }
    } catch {
      /* 非 JSON 响应，保留状态码 */
    }
    throw new ApiError(detail, res.status);
  }

  return (await res.json()) as T;
}
