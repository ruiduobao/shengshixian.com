import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发端口 8910（仅本机回环）；/api /data /legacy-api 转发到本地数据服务 8911。
// 正式本地预览由另一代理在 8912 托管 dist。
export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 8910,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8911',
        changeOrigin: false
      },
      '/data': {
        target: 'http://127.0.0.1:8911',
        changeOrigin: false
      },
      '/legacy-api': {
        target: 'http://127.0.0.1:8911',
        changeOrigin: false
      }
    }
  },
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    // 不清理 dist：其中保留旧站静态页与 /years/ 年度页，避免打包误删。
    emptyOutDir: false
  }
})
