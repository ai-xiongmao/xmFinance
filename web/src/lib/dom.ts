/** DOM 小工具与全局提示。 */

/**
 * 查询单个元素。页面结构固定写在 index.html 里，缺元素属于开发期错误，
 * 因此这里直接断言非空，避免调用点到处写 `!`。
 */
export function $<T extends Element = HTMLElement>(selector: string): T {
  const node = document.querySelector(selector);
  if (!node) throw new Error(`缺少 DOM 节点: ${selector}`);
  return node as T;
}

export function $$<T extends Element = HTMLElement>(selector: string): T[] {
  return Array.from(document.querySelectorAll<T>(selector));
}

export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  cls?: string | null,
  text?: string | number | null,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = String(text);
  return node;
}

export function fillList(node: Element, rows: Node[]): void {
  node.textContent = '';
  const frag = document.createDocumentFragment();
  rows.forEach((row) => frag.append(row));
  node.append(frag);
}

export function debounce<A extends unknown[]>(fn: (...args: A) => void, wait: number): (...args: A) => void {
  let timer = 0;
  return (...args: A) => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => fn(...args), wait);
  };
}

let toastTimer = 0;

export function toast(message: string): void {
  const node = $<HTMLDivElement>('#toast');
  node.textContent = message;
  node.classList.remove('hidden');
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => node.classList.add('hidden'), 4200);
}
