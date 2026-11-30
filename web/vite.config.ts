import { defineConfig } from 'vite';

/**
 * 开发态：`npm run dev` 起 5173，`/api` 代理到后端 8000。
 * 生产态：`npm run build` 出 dist/，由后端 FIN_STATIC_DIR 托管（可选）。
 */
export default defineConfig({
  // 产物要能挂在任意子路径下（后端 /ui/、静态托管 /finance/ 都可以），
  // 所以用相对路径而不是绝对 /assets/。
  base: './',
  server: {
    port: 5173,
    strictPort: false,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
      '/docs': { target: 'http://127.0.0.1:8000', changeOrigin: true },
      '/openapi.json': { target: 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    target: 'es2022',
    sourcemap: false,
  },
});
