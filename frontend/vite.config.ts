import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

/**
 * Binah frontend build.
 *
 * The API target is one environment variable, `VITE_API_PROXY_TARGET`, used in
 * both the dev server and `vite preview`: the app always calls same-origin
 * `/api/` paths, so the browser carries the Django session and
 * CSRF cookies exactly as it will behind the production nginx.
 */
const apiTarget = process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000';

const proxy = {
  '/api': { target: apiTarget, changeOrigin: false, xfwd: true },
};

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(import.meta.dirname, './src'),
    },
  },
  server: {
    port: 5173,
    host: true,
    proxy,
  },
  preview: {
    port: 5173,
    host: true,
    proxy,
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
  },
});
