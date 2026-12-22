import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { relationsPublicGuardPlugin } from './tools/relations_public_guard.mjs'

// 开发端口 8910（仅本机回环）；/api /data /legacy-api /relations 转发到本地数据服务 8911。
// 正式本地预览由另一代理在 8912 托管 dist。
// /relations 需由 `server/serve.py --port 8911 --relations-root <dir>
// --relations-source-version-id <64-hex>` 提供；数据根不得放 public/。
export default defineConfig({
  plugins: [vue(), relationsPublicGuardPlugin()],
  // 公开父属关系数据不入库、不放 public/：本地预览由 serve.py 从
  // CTAMAP_RELATIONS_ROOT 读取，发布包由 package_site.py --relations-root 显式复制。
  // 若 public/relations 存在未审核分片，relationsPublicGuardPlugin 会拒绝 dev/build，
  // 且绝不清理原树。
  publicDir: 'public',
  server: {
    host: '127.0.0.1',
    port: 8910,
    strictPort: true,
    proxy: {
      '/relations': {
        target: 'http://127.0.0.1:8911',
        changeOrigin: false
      },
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
    copyPublicDir: true,
    // 不清理 dist：其中保留旧站静态页与 /years/ 年度页，避免打包误删。
    emptyOutDir: false
  }
})
