import assert from 'node:assert/strict'
import { pageMeta, metaForRoute, applyRouteMeta } from '../src/routeMetadata.js'

class FakeElement {
  constructor(tag, attrs = {}) { this.tag = tag.toLowerCase(); this.attrs = { ...attrs }; this.children = []; this.parent = null }
  setAttribute(k, v) { this.attrs[k] = String(v) }
  getAttribute(k) { return this.attrs[k] ?? null }
  appendChild(child) { child.parent = this; this.children.push(child); return child }
  remove() { if (this.parent) { this.parent.children = this.parent.children.filter((c) => c !== this); this.parent = null } }
  matches(sel) {
    const m = /^(meta|link)\[(name|property|rel)="([^"]+)"\]$/.exec(sel)
    if (!m) return false
    return this.tag === m[1] && this.attrs[m[2]] === m[3]
  }
  querySelector(sel) {
    for (const child of this.children) {
      if (child.matches(sel)) return child
      const nested = child.querySelector(sel)
      if (nested) return nested
    }
    return null
  }
}

class FakeDocument {
  constructor() {
    this.title = 'old title'
    this.head = new FakeElement('head')
    const add = (tag, attrs = {}) => { const el = new FakeElement(tag, attrs); el.parent = this.head; this.head.children.push(el); return el }
    add('meta', { name: 'description', content: 'old description' })
    add('meta', { name: 'robots', content: 'index,follow' })
    add('meta', { property: 'og:title', content: 'old og' })
    add('meta', { name: 'twitter:title', content: 'old tw' })
    add('link', { rel: 'canonical', href: 'https://old.example/' })
  }
  createElement(tag) { return new FakeElement(tag) }
}

function headMap(doc) {
  const out = new Map()
  for (const el of doc.head.children) {
    const key = el.tag === 'meta' ? `${el.attrs.name ? 'name' : 'property'}:${el.attrs.name || el.attrs.property}` : `${el.tag}:${el.attrs.rel || ''}`
    out.set(key, el)
  }
  return out
}
const metaContent = (doc, attr, name) => headMap(doc).get(`${attr}:${name}`)?.attrs.content
const canonicalHref = (doc) => headMap(doc).get('link:canonical')?.attrs.href

// Public route updates title, description, canonical, OG and Twitter metadata.
let doc = new FakeDocument()
applyRouteMeta('/atlas/', doc)
assert.equal(doc.title, '地图与变更 · CTAmap')
assert.equal(metaContent(doc, 'name', 'description'), metaForRoute('/atlas').description)
assert.equal(metaContent(doc, 'name', 'robots'), 'index,follow')
assert.equal(metaContent(doc, 'property', 'og:title'), '地图与变更 · CTAmap')
assert.equal(metaContent(doc, 'property', 'og:description'), metaContent(doc, 'name', 'description'))
assert.equal(metaContent(doc, 'property', 'og:url'), 'https://www.shengshixian.com/atlas/')
assert.equal(metaContent(doc, 'property', 'og:type'), 'website')
assert.equal(metaContent(doc, 'property', 'og:site_name'), 'CTAmap · 中国时序行政区划地图集')
assert.equal(metaContent(doc, 'property', 'og:locale'), 'zh_CN')
assert.equal(metaContent(doc, 'name', 'twitter:card'), 'summary')
assert.equal(metaContent(doc, 'name', 'twitter:title'), '地图与变更 · CTAmap')
assert.equal(metaContent(doc, 'name', 'twitter:description'), metaContent(doc, 'name', 'description'))
assert.equal(canonicalHref(doc), 'https://www.shengshixian.com/atlas/')

// Trailing slash / index.html / uppercase path normalize to the same route.
const expected = metaForRoute('/atlas')
assert.equal(metaForRoute('/ATLAS/index.html').title, expected.title)
assert.equal(metaForRoute('/download/').ogUrl, 'https://www.shengshixian.com/download/')

// Every main public route has a distinct description and complete OG/Twitter URL.
const publicRoutes = ['/', '/atlas', '/changes', '/download', '/guide', '/compare', '/ai']
const descriptions = new Set()
for (const route of publicRoutes) {
  const m = metaForRoute(route)
  assert.ok(m.description.length > 20, `short description: ${route}`)
  assert.match(m.ogUrl, /^https:\/\/www\.shengshixian\.com\//)
  assert.equal(m.robots, 'index,follow')
  descriptions.add(m.description)
}
assert.equal(descriptions.size, publicRoutes.length, 'public descriptions should be unique per route')

// Private routes remove canonical and public-only OG/Twitter metadata, keep noindex robots.
for (const route of ['/edit', '/review', '/admin', '/clues']) {
  doc = new FakeDocument()
  applyRouteMeta(route + '/', doc)
  const meta = metaForRoute(route)
  assert.equal(doc.title, meta.title, route)
  assert.equal(meta.robots, 'noindex,nofollow', route)
  assert.equal(metaContent(doc, 'name', 'robots'), 'noindex,nofollow', route)
  assert.equal(metaContent(doc, 'name', 'description'), meta.description, route)
  assert.equal(canonicalHref(doc), undefined, route)
  for (const [attr, name] of [
    ['property', 'og:title'], ['name', 'twitter:title'], ['property', 'og:url']
  ]) assert.equal(metaContent(doc, attr, name), undefined, `${route} ${attr}:${name}`)
}
assert.equal(metaForRoute('/admin').title, '管理后台 · CTAmap')
assert.equal(metaForRoute('/admin').robots, 'noindex,nofollow')
assert.equal(metaForRoute('/clues/').title, '留言与线索 · CTAmap')
assert.equal(Object.hasOwn(pageMeta, '/login'), false)
assert.equal(metaForRoute('/login/').title, pageMeta['/'].title)

// Returning to a public route restores canonical and metadata.
applyRouteMeta('/', doc)
assert.equal(doc.title, 'CTAmap · 中国时序行政区划地图集')
assert.equal(metaContent(doc, 'name', 'robots'), 'index,follow')
assert.equal(canonicalHref(doc), 'https://www.shengshixian.com/')
assert.equal(metaContent(doc, 'property', 'og:title'), 'CTAmap · 中国时序行政区划地图集')

// html lang remains the static zh-CN in index.html (asserted in verify script), no runtime change.
console.log('PASS route metadata dynamic description/OG/Twitter/canonical')
