import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'
import { existsSync } from 'fs'
import { resolve } from 'path'

// https://vite.dev/config/
export default defineConfig({
  plugins: [vue()],
  // In local dev, read ../.env (root project). In Docker, .env won't exist
  // at '../' so fall back to default (current dir / process.env).
  envDir: existsSync(resolve(import.meta.dirname, '../.env')) ? '../' : '.',
  define: {
    // Forward OS-level VITE_* env vars (injected by docker-compose env_file)
    // so they are available via import.meta.env even without a .env file on disk.
    ...(process.env.VITE_API_URL
      ? { 'import.meta.env.VITE_API_URL': JSON.stringify(process.env.VITE_API_URL) }
      : {}),
    ...(process.env.VITE_API_BASE_URL
      ? { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify(process.env.VITE_API_BASE_URL) }
      : {}),
  },
  server: {
    host: '0.0.0.0',
    port: 5173,
    // Reachable under any hostname / IP (LAN, Tailscale, tunnels).
    allowedHosts: true,
    watch: {
      usePolling: true,
    },
    // Same-origin API: the browser calls /api/... on whatever address served
    // the page; the dev server forwards it to the backend. Only this port has
    // to be reachable, so login works from any network / IP. Target: the
    // compose service inside Docker, localhost:8000 otherwise (override with
    // API_PROXY_TARGET).
    proxy: {
      '/api': {
        target: process.env.API_PROXY_TARGET
          || (existsSync('/.dockerenv') ? 'http://backend:8000' : 'http://localhost:8000'),
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
})
