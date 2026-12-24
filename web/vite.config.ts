import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

export default defineConfig({
  base: '/admin/',
  plugins: [react()],
  build: { rolldownOptions: { input: ['index.html', 'share.html'] } },
  server: { proxy: { '/api': 'http://localhost:8000' } },
})
