import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: {
    // 開發模式將 /api 代理至後端，維持瀏覽器同來源以傳遞 Cookie 工作階段。
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
});
