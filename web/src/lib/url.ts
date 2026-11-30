/** URL 与状态同步：刷新/分享后能回到同一视图与同一只票。 */

import { state } from '../state';

export function syncUrl(): void {
  try {
    const url = new URL(location.href);
    url.searchParams.set('view', state.view);
    if (state.view === 'tdx' && state.tdx.symbol) {
      url.searchParams.set('symbol', state.tdx.symbol);
      url.searchParams.set('freq', state.tdx.freq);
      url.searchParams.set('adjust', state.tdx.adjust);
    } else if (state.view === 'ak' && state.ak.symbol) {
      url.searchParams.set('symbol', state.ak.symbol);
      url.searchParams.set('adjust', state.ak.adjust);
    }
    history.replaceState(null, '', url);
  } catch {
    /* file:// 等场景忽略 */
  }
}
