import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const apiTarget = process.env.VITE_DASHBOARD_API_BASE_URL || 'http://127.0.0.1:2024'

export default defineConfig({
  plugins: [react(), {
    name: 'arh-ui-readiness',
    configureServer(server) {
      server.middlewares.use('/__arh_ui_health', (_req, res) => {
        res.setHeader('Content-Type', 'application/json')
        res.end(JSON.stringify({ name: 'ARH', frontend: 'react', backend: apiTarget }))
      })
    },
  }],
  server: {
    host: '127.0.0.1',
    port: 3000,
    strictPort: true,
    proxy: {
      '/health': {
        target: apiTarget,
        changeOrigin: true,
      },
      '/dashboard/api': {
        target: apiTarget,
        changeOrigin: true,
      },
    },
  },
})
