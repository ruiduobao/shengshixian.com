const DEFAULT_TITLE = 'CTAmap · 中国时序行政区划地图集'
const DEFAULT_DESCRIPTION =
  'CTAmap · 中国时序行政区划地图集。1949 年以来逐年县级行政区划数据、地图与文档。'
const DEFAULT_CANONICAL_ORIGIN = 'https://www.shengshixian.com'

// 公开页面元数据集中定义；description 随路由变化，OG/Twitter 仅在公开页面写入。
export const pageMeta = {
  '/': {
    title: DEFAULT_TITLE,
    description: DEFAULT_DESCRIPTION,
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/`
  },
  '/atlas': {
    title: '地图与变更 · CTAmap',
    description:
      '查看全国逐年行政区划地图：按年份、省市县层级缩放检索，叠加查看历史边界、协作修订与数据说明。',
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/atlas/`
  },
  '/changes': {
    title: '地图与变更 · CTAmap',
    description:
      '查看全国逐年行政区划变更记录与年度差异：按年份、层级和筛选条件检索，核对变更前后信息与依据。',
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/changes/`
  },
  '/download': {
    title: '数据下载 · CTAmap',
    description:
      '按年份、图层和格式下载已核验开放的行政区划数据；下载范围以页面当前清单为准。',
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/download/`
  },
  // Interactive editor is private (robots.txt Disallow: /edit/); noindex like
  // /review, /admin and /clues to avoid conflicting crawler signals.
  '/edit': {
    title: '协作修订 · CTAmap',
    description:
      '协作修正行政区划边界与属性：选择地区、修改内容并填写依据，提交审核后进入修订队列。',
    robots: 'noindex,nofollow'
  },
  '/guide': {
    title: '文档 · CTAmap',
    description:
      'CTAmap 数据目录、使用说明、引用与许可信息；了解各年度数据范围与正确使用方式。',
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/guide/`
  },
  '/compare': {
    title: '双年对照 · CTAmap',
    description:
      '同一视野并排比较两年行政区划边界：选择年份、省份和层级，拖动分割线查看差异。',
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/compare/`
  },
  '/ai': {
    title: 'AI 与开放数据 · CTAmap',
    description:
      '面向 AI、爬虫与 Agent 的开放数据说明：公开只读接口、数据结构、贡献提案流程与使用规范。',
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/ai/`
  },
  '/review': {
    title: '修订审核 · CTAmap',
    description: '审核协作提交的行政区划修订建议。',
    robots: 'noindex,nofollow'
  },
  '/admin': {
    title: '管理后台 · CTAmap',
    description: 'CTAmap 管理后台。',
    robots: 'noindex,nofollow'
  },
  '/clues': {
    title: '留言与线索 · CTAmap',
    description: '发表公开留言，或向审核人员提交行政区划线索和证据附件。',
    robots: 'noindex,nofollow'
  }
}

function normalizePath(pathname) {
  let p = pathname || '/'
  p = p.replace(/\/index\.html$/i, '/')
  if (p.length > 1) p = p.replace(/\/+$/, '')
  return (p || '/').toLowerCase()
}

export function metaForRoute(pathname) {
  const key = normalizePath(pathname)
  return pageMeta[key] || {
    title: DEFAULT_TITLE,
    description: DEFAULT_DESCRIPTION,
    robots: 'index,follow',
    ogType: 'website',
    ogUrl: `${DEFAULT_CANONICAL_ORIGIN}/`
  }
}

function ensureMeta(doc, attr, name) {
  if (!doc || !doc.head) return null
  let el = doc.head.querySelector(`meta[${attr}="${name}"]`)
  if (!el) {
    el = doc.createElement('meta')
    el.setAttribute(attr, name)
    doc.head.appendChild(el)
  }
  return el
}

function removeMeta(doc, attr, name) {
  if (!doc || !doc.head) return
  const existing = doc.head.querySelector(`meta[${attr}="${name}"]`)
  if (existing && typeof existing.remove === 'function') existing.remove()
}

function setMeta(doc, attr, name, content) {
  const el = ensureMeta(doc, attr, name)
  if (el) el.setAttribute('content', content)
}

function ensureCanonical(doc) {
  if (!doc || !doc.head) return null
  let el = doc.head.querySelector('link[rel="canonical"]')
  if (!el) {
    el = doc.createElement('link')
    el.setAttribute('rel', 'canonical')
    doc.head.appendChild(el)
  }
  return el
}

function removeCanonical(doc) {
  if (!doc || !doc.head) return
  const existing = doc.head.querySelector('link[rel="canonical"]')
  if (existing && typeof existing.remove === 'function') existing.remove()
}

function setCanonical(doc, href) {
  const el = ensureCanonical(doc)
  if (el) el.setAttribute('href', href)
}

export function applyRouteMeta(pathname, doc = (typeof document === 'undefined' ? null : document)) {
  if (!doc) return null
  const meta = metaForRoute(pathname)
  doc.title = meta.title
  setMeta(doc, 'name', 'description', meta.description)
  setMeta(doc, 'name', 'robots', meta.robots || 'index,follow')
  const isPublic = !meta.robots || !/noindex/i.test(meta.robots)
  if (isPublic) {
    setCanonical(doc, meta.ogUrl || `${DEFAULT_CANONICAL_ORIGIN}/`)
    setMeta(doc, 'property', 'og:type', meta.ogType || 'website')
    setMeta(doc, 'property', 'og:site_name', DEFAULT_TITLE)
    setMeta(doc, 'property', 'og:locale', 'zh_CN')
    setMeta(doc, 'property', 'og:title', meta.title)
    setMeta(doc, 'property', 'og:description', meta.description)
    setMeta(doc, 'property', 'og:url', meta.ogUrl || `${DEFAULT_CANONICAL_ORIGIN}/`)
    setMeta(doc, 'name', 'twitter:card', 'summary')
    setMeta(doc, 'name', 'twitter:title', meta.title)
    setMeta(doc, 'name', 'twitter:description', meta.description)
  } else {
    removeCanonical(doc)
    for (const [attr, name] of [
      ['property', 'og:type'], ['property', 'og:site_name'], ['property', 'og:locale'],
      ['property', 'og:title'], ['property', 'og:description'], ['property', 'og:url'],
      ['name', 'twitter:card'], ['name', 'twitter:title'], ['name', 'twitter:description']
    ]) removeMeta(doc, attr, name)
  }
  return meta
}
