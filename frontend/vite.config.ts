import path from 'node:path';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

declare const process: { env: Record<string, string | undefined> };

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(process.cwd(), './src'),
    },
  },
  server: {
    host: '0.0.0.0',
    port: 5173,
    strictPort: true,
    allowedHosts: ['.localhost'],
    watch: {
      usePolling: true,
    },
    proxy: {
      '/api': {
        // `backend` is the compose service name. Override when running the
        // dev server outside Docker, e.g. API_PROXY_TARGET=http://127.0.0.1:8000
        target: process.env.API_PROXY_TARGET || 'http://backend:8000',
        changeOrigin: true,
      },
    },
  },
});
