import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Во время разработки /api проксируется на локальный FastAPI,
// поэтому CORS фронту не нужен.
const apiProxy = {
  '/api': {
    target: 'http://127.0.0.1:8000',
    changeOrigin: true,
    rewrite: (path: string) => path.replace(/^\/api/, ''),
  },
};

export default defineConfig({
  plugins: [react()],
  // MapLibre сам создаёт worker по import.meta.url; пред-сборка esbuild
  // ломает этот URL, поэтому пакет отдаём как есть.
  optimizeDeps: {
    exclude: ['maplibre-gl'],
  },
  server: {
    port: 5173,
    proxy: apiProxy,
  },
  preview: {
    port: 4173,
    proxy: apiProxy,
  },
});
