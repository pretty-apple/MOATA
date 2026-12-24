import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

export default defineConfig({
  base: '/admin/', // api 서버가 이 주소로 보여 준다 (services/api.py)
  plugins: [react()],
  server: { proxy: { '/api': 'http://localhost:8000' } },
})
