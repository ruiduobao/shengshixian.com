// Local Vite dev config that keeps the real Vite frontend (HMR) and points the
// API/read paths at the pure-local preview Worker instead of the legacy 8911
// service. Start the Worker first, for example:
//
//   node tools/preview-worker.mjs --port 8915 --dist <dist> \
//     [--baseline-public <public>] [--changes-dir <changes>] \
//     --allow-origin http://127.0.0.1:8916
//   npx vite --config tools/preview-vite-dev.config.mjs
//
// Vite dev listens on 127.0.0.1:8916 (CTAMAP_VITE_DEV_PORT overrides) and
// proxies /api, /changes, /home/map and /overview to the preview Worker on
// 127.0.0.1:8915 (CTAMAP_PREVIEW_PORT overrides). changeOrigin is required so
// the preview host check sees its own loopback port; the dev Origin is accepted
// only because the Worker was started with the matching --allow-origin.

import base from '../vite.config.js';

const previewPort = process.env.CTAMAP_PREVIEW_PORT || '8915';
const devPort = Number(process.env.CTAMAP_VITE_DEV_PORT || '8916');
const target = `http://127.0.0.1:${previewPort}`;

export default {
  ...base,
  server: {
    ...base.server,
    port: devPort,
    strictPort: true,
    proxy: {
      ...base.server.proxy,
      '/api': { target, changeOrigin: true },
      '/changes': { target, changeOrigin: true },
      '/home/map': { target, changeOrigin: true },
      '/overview': { target, changeOrigin: true },
      '/region-events': { target, changeOrigin: true },
    },
  },
};
