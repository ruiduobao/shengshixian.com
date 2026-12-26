import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { relationsPublicGuardPlugin } from './tools/relations_public_guard.mjs'
import {
  modulepreloadPlugin,
  readHomeFirstYear,
  resolveHomeMapHint
} from './tools/modulepreload_plugin.mjs'

const ROOT = path.dirname(fileURLToPath(import.meta.url))
// CTAMAP_HOME_MAP_ROOT 指向将随最终发布包提供的首页静态地图目录。
const homeYear = readHomeFirstYear(fs.readFileSync(path.join(ROOT, 'src/views/Home.vue'), 'utf8'))
const homeMapHref = resolveHomeMapHint({
  year: homeYear,
  roots: [process.env.CTAMAP_HOME_MAP_ROOT, path.join(ROOT, 'public/home/map')]
})

// 开发端口 8910（仅本机回环）；/api /data /legacy-api /relations 转发到本地数据服务 8911。
// 正式本地预览由另一代理在 8912 托管 dist。
// /relations 需由 `server/serve.py --port 8911 --relations-root <dir>
// --relations-source-version-id <64-hex>` 提供；数据根不得放 public/。
export default defineConfig({
  // Worker 共用根 HTML。入口先按路径触发首页地图预载，再挂载 Vue。
  // CTAMAP_PRELOAD=entry 只保留 HTML 里的入口提示，off 关闭全部自定义提示。
  plugins: [
    vue(),
    relationsPublicGuardPlugin(),
    modulepreloadPlugin({ mode: 'entry+map', homeMapHref })
  ],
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
    // 注意由此带来的既有问题（本次重构未改动该行为，避免破坏
    // `npm run build:pages` 由 tools/build_year_pages.py 生成的
    // dist/years/* 与 dist/changes/*）：每次 build 只新增 dist/assets 下
    // 带新哈希的产物，旧哈希文件会残留累积（历史审计记录中曾达 278 个孤儿）。
    // 安全的清理策略（集成阶段执行，不在配置里自动化）：
    //   1. 以 dist/index.html 引用的 assets 文件名为准，形成白名单；
    //   2. 同时保留 dist/assets/ctamap-legacy-comments/（旧站评论组件）与
    //      tools/add_local_errata_entry.py 依赖的 assets 目录；
    //   3. 仅删除 assets/ 下不在白名单、且不是上述保留目录的旧哈希文件；
    //   4. 绝不删除 dist/years、dist/changes、dist/img 等脚本生成目录。
    // 若在此处直接改 emptyOutDir:true，会连带清空上述脚本产物，因此保持 false。
    emptyOutDir: false,
    // 以下两项为 Vite 默认值，显式写出以便集成阶段确认语义（不改变产物）。
    cssCodeSplit: true,
    sourcemap: false,
    // 关于 manualChunks：本次刻意不加。理由（供集成阶段参考）：
    //   - 入口已通过 import.meta.glob + defineAsyncComponent 天然分包，
    //     每个视图/编辑器/jsts/fflate 各自成为独立 chunk，首屏不会连带加载；
    //   - 再加一个 “vendor” 分组反而可能把只被懒加载视图使用的依赖提前拉进入口
    //     依赖图，或触发 rollup 的循环 chunk 警告；
    //   - 由于本环境禁止执行 npm run build，无法在真实构建中验证分组结果，
    //     故只做“记录建议”而不改配置，避免引入不可验证的构建行为。
  }
})
