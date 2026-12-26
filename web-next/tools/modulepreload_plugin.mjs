import fs from 'node:fs';
import path from 'node:path';

const HEAD_END_RE = /<\/head\s*>/i;
const MODULE_SCRIPT_RE = /<script\b[^>]*\btype=["']module["'][^>]*>/i;

function resolveMode(options) {
  const raw = process.env.CTAMAP_PRELOAD || options.mode;
  if (!process.env.CTAMAP_PRELOAD && options.enabled === false) return 'off';
  if (!raw) return options.includeRoute ? 'entry+route' : 'entry';
  if (['0', 'false', 'off'].includes(raw)) return 'off';
  if (['entry+route', 'home', 'route'].includes(raw)) return 'entry+route';
  if (['entry+map', 'entry+route+map', 'map', 'home+map'].includes(raw)) return 'entry+map';
  return 'entry';
}

export function readHomeFirstYear(vueSource) {
  const match = vueSource.match(/^const\s+year\s*=\s*ref\(\s*(\d{4})\s*\)/m);
  return match ? Number(match[1]) : null;
}

export function resolveHomeMapHint({ year, roots }) {
  if (!Number.isInteger(year) || year < 1949 || year > 2026) return null;
  for (const root of roots.filter(Boolean)) {
    const file = path.join(root, `${year}.json`);
    try {
      if (!fs.statSync(file).isFile()) continue;
      const map = JSON.parse(fs.readFileSync(file, 'utf8'));
      if (map?.year === year && Array.isArray(map.provinces) && map.provinces.length) {
        return `/home/map/${year}.json`;
      }
    } catch {
      // The static map is optional in standalone builds.
    }
  }
  return null;
}

export function modulepreloadPlugin(options = {}) {
  const mode = resolveMode(options);
  const view = options.view || 'Home';
  const homeMapHref = options.homeMapHref;
  const modulePath = (id) => {
    const normalized = path.normalize(id);
    return process.platform === 'win32' ? normalized.toLowerCase() : normalized;
  };
  let mainPath;
  return {
    name: 'ctamap:modulepreload',
    apply: 'build',
    enforce: 'post',
    configResolved(config) {
      mainPath = modulePath(path.resolve(config.root, 'src/main.js'));
    },
    transform(source, id) {
      if (mode !== 'entry+map' || !homeMapHref || modulePath(id) !== mainPath) return;
      // The Worker serves the root shell for deep links too. Start the map
      // request in the existing entry before Vue discovers the Home chunk.
      return `
if (/^\\/(?:index\\.html)?\\/*$/i.test(location.pathname)) {
  const href = ${JSON.stringify(homeMapHref)};
  if (!document.querySelector('link[rel="preload"][as="fetch"][href="' + href + '"]')) {
    const link = document.createElement('link');
    link.rel = 'preload';
    link.as = 'fetch';
    link.crossOrigin = 'anonymous';
    link.href = href;
    document.head.appendChild(link);
  }
}
${source}`;
    },
    transformIndexHtml: {
      order: 'post',
      handler(html, ctx) {
        if (mode === 'off' || !ctx.bundle) return html;
        const chunks = Object.values(ctx.bundle).filter(({ type }) => type === 'chunk');
        const entry = chunks.find(({ isEntry }) => isEntry);
        if (!entry) return html;
        const files = new Set([entry.fileName]);
        if (mode === 'entry+route') {
          const byName = new Map(chunks.map(chunk => [chunk.fileName, chunk]));
          const walk = (chunk) => {
            if (!chunk || files.has(chunk.fileName)) return;
            files.add(chunk.fileName);
            for (const dep of chunk.imports) walk(byName.get(dep));
          };
          walk(chunks.find(({ facadeModuleId }) => facadeModuleId?.replace(/\\/g, '/')
            .endsWith(`/src/views/${view}.vue`)));
        }
        const tags = [...files].sort().flatMap(file => {
          const href = '/' + file;
          return html.includes(`href="${href}"`) || html.includes(`href='${href}'`)
            ? [] : [`<link rel="modulepreload" crossorigin href="${href}">`];
        });
        const at = MODULE_SCRIPT_RE.exec(html)?.index ?? HEAD_END_RE.exec(html)?.index;
        if (!tags.length || at === undefined) return html;
        return html.slice(0, at) + tags.join('\n    ') + '\n    ' + html.slice(at);
      }
    }
  };
}
