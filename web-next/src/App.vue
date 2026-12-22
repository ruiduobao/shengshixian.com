<script setup>
import { computed, defineAsyncComponent, defineComponent, h, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import QuickSearch from './components/QuickSearch.vue'
import AccountControl from './accounts/AccountControl.vue'
import { loadAuthSession } from './accounts/store.js'
import { sanitizeReturnTo } from './accounts/api.js'
import { applyRouteMeta } from './routeMetadata.js'

/*
 * 原生 history 路由：不做任何 click 拦截，普通 <a href> 即整页刷新。
 * 视图以 import.meta.glob + defineAsyncComponent 按需懒加载：
 * 仅当前路由对应的 .vue 文件会被请求；尚未提供的页面渲染可重试的错误提示。
 * /years/YYYY/ 等旧站静态地址与未知 URL 一律不接管，交由服务端返回。
 * /atlas 与 /changes 双路由同指向 Atlas 工作台（导航上合并为一个入口）：
 * 变更内容的嵌入与地址栏参数均由 Atlas 内部负责，旧地址与参数原样保留。
 */
const routes = {
  '/': 'Home',
  '/atlas': 'Atlas',
  '/changes': 'Atlas',
  '/download': 'Downloads',
  '/edit': 'Editor',
  '/guide': 'Guide',
  '/review': 'Review',
  '/admin': 'AdminPublish',
  '/compare': 'Compare',
  '/clues': 'Clues'
}

const viewModules = import.meta.glob('./views/*.vue')

const LoadingView = defineComponent({
  name: 'ViewLoading',
  setup() {
    return () =>
      h('div', { class: 'wrap view-loading', role: 'status', 'aria-live': 'polite' }, '正在加载页面…')
  }
})

const ViewLoadError = defineComponent({
  name: 'ViewLoadError',
  props: {
    error: { type: [Error, Object, String], default: null }
  },
  setup(props) {
    return () => {
      const message =
        (props.error && typeof props.error === 'object' && props.error.message) ||
        String(props.error || '未知错误')
      return h('section', { class: 'wrap view-error', role: 'alert' }, [
        h('p', { class: 'view-error__eyebrow' }, '页面加载失败'),
        h('h1', { class: 'view-error__title' }, '页面暂时未能加载'),
        h('p', { class: 'view-error__hint' }, '请稍后重试，或返回首页继续浏览。'),
        h('pre', { class: 'view-error__detail' }, message),
        h('p', { class: 'view-error__actions' }, [
          h('a', { class: 'view-error__action', href: '/' }, '返回首页'),
          h('button', { class: 'view-error__action', type: 'button', onClick: () => window.location.reload() }, '重新加载')
        ])
      ])
    }
  }
})

function MissingView(name) {
  const file = `src/views/${name}.vue`
  return defineComponent({
    name: `Missing${name}`,
    setup() {
      return () =>
        h('section', { class: 'wrap view-error', role: 'alert' }, [
          h('p', { class: 'view-error__eyebrow' }, '页面暂时未能加载'),
          h('h1', { class: 'view-error__title' }, '页面组件加载失败'),
          h('p', { class: 'view-error__hint' }, '请稍后重试，或返回首页继续浏览。'),
          h('p', { class: 'view-error__actions' }, [
            h('a', { class: 'view-error__action', href: '/' }, '返回首页')
          ]),
          h('pre', { class: 'view-error__detail' }, `Error: 无法加载 ${file}`)
        ])
    }
  })
}

const lazyViews = {}
for (const name of new Set(Object.values(routes))) {
  const key = `./views/${name}.vue`
  const loader = viewModules[key]
  lazyViews[name] = loader
    ? defineAsyncComponent({
        loader,
        loadingComponent: LoadingView,
        errorComponent: ViewLoadError,
        delay: 150,
        timeout: 20000
      })
    : MissingView(name)
}

// /login 是唯一不在 ./views 下的路由视图：同样按需加载，避免登录页代码进入全站入口包。
const loginView = defineAsyncComponent({
  loader: () => import('./accounts/LoginView.vue'),
  loadingComponent: LoadingView,
  errorComponent: ViewLoadError,
  delay: 150,
  timeout: 20000
})

function normalize(pathname) {
  let p = pathname || '/'
  p = p.replace(/\/index\.html$/i, '/')
  if (p.length > 1) p = p.replace(/\/+$/, '')
  return p || '/'
}

const currentPath = ref(normalize(window.location.pathname))
const menuOpen = ref(false)
const headerEl = ref(null)
const menuToggle = ref(null)
// 视图（如 /compare 换年）用 history.replaceState 只改 query，pathname 不变时
// popstate 不触发，loginReturnTo 会缓存旧 URL。由 popstate/hashchange 与视图
// 派发的 ctamap:url-change 窄通知登记版本号强制刷新，不替换 history 原方法。
const locationVersion = ref(0)
const loginReturnTo = computed(() => {
  locationVersion.value
  const origin = window.location.origin
  if (currentPath.value.toLowerCase() === '/login') {
    const params = new URLSearchParams(window.location.search)
    return sanitizeReturnTo(params.get('returnTo'), { origin })
  }
  return sanitizeReturnTo(
    window.location.pathname + window.location.search + window.location.hash,
    { origin }
  )
})
const loginHref = computed(() => `/login/?returnTo=${encodeURIComponent(loginReturnTo.value)}`)

// 审核员导航沿用旧 /api/session 角色合同（review/api.js）：仅云端已认证且 role 为
// reviewer/admin 时开放 /review/；不读取公众账户 user 字段，不扩大权限。
// 回环本机模式由 fetchSession 固定返回 mode:'local'，不探测 /api/session，也不挂角色。
const reviewSession = ref({ mode: 'checking', authenticated: false, role: null, forbidden: false, message: '' })
const reviewLinkHref = ref(null)
// 审核员导航不是首屏内容：等浏览器空闲后再加载 review/api.js 并探测 /api/session，
// 避免与首页地图/统计/下载请求争抢首屏连接，也避免把整份审阅 API 打进入口包。
// 地图工作台/首页优先等待首个合法几何出现（或安全兜底超时）后再探测，
// 避免 /api/session 与 /api/auth/session、目录和几何请求并行争抢首屏 RTT。
// 注：/review 与 /edit 不再跳过探测——sessionFetch 已把同端点探测合并，保留探测
// 才能维持这两页原有的“进入审阅”导航与本地/云端角色判断。
let reviewProbeCancel = null
let reviewProbeDisposed = false
function scheduleReviewSessionProbe() {
  let fired = false
  let cancelIdle = null
  let cleanupWait = null
  const run = async () => {
    if (fired || reviewProbeDisposed) return
    fired = true
    cleanupWait?.()
    cleanupWait = null
    try {
      const api = await import('./review/api.js')
      if (reviewProbeDisposed) return
      const result = await api.fetchSession()
      if (reviewProbeDisposed) return
      reviewSession.value = result
      reviewLinkHref.value =
        result.mode === 'cloud' && result.authenticated === true && api.isReviewRole(result.role)
          ? '/review/'
          : null
    } catch {
      if (reviewProbeDisposed) return
      reviewSession.value = { mode: 'error', authenticated: false, role: null, forbidden: false, message: '' }
    }
  }
  const scheduleIdle = (timeout = 2000) => {
    if (reviewProbeDisposed || fired) return
    if (typeof window !== 'undefined' && typeof window.requestIdleCallback === 'function') {
      const id = window.requestIdleCallback(run, { timeout })
      cancelIdle = () => window.cancelIdleCallback(id)
    } else {
      const id = setTimeout(run, Math.min(timeout, 300))
      cancelIdle = () => clearTimeout(id)
    }
  }
  const path = typeof window !== 'undefined' && window.location ? normalize(window.location.pathname) : ''
  if (typeof window !== 'undefined' && (path === '/atlas' || path === '/changes' || path === '/')) {
    let waitTimer = null
    const onFirstGeometry = () => {
      cleanupWait?.()
      cleanupWait = null
      scheduleIdle(0)
    }
    cleanupWait = () => {
      window.removeEventListener('ctamap:first-geometry', onFirstGeometry)
      if (waitTimer) {
        clearTimeout(waitTimer)
        waitTimer = null
      }
    }
    window.addEventListener('ctamap:first-geometry', onFirstGeometry, { once: true })
    waitTimer = setTimeout(() => {
      cleanupWait?.()
      cleanupWait = null
      scheduleIdle(0)
    }, 12000)
    reviewProbeCancel = () => {
      cleanupWait?.()
      cancelIdle?.()
    }
  } else {
    scheduleIdle(2000)
    reviewProbeCancel = () => cancelIdle?.()
  }
}

function toggleMenu() {
  menuOpen.value = !menuOpen.value
}

function closeMenu({ restoreFocus = false } = {}) {
  if (!menuOpen.value) return
  menuOpen.value = false
  if (restoreFocus) {
    nextTick(() => {
      if (!menuOpen.value) menuToggle.value?.focus()
    })
  }
}

function onNavClick(event) {
  const trigger = event.target.closest('a, button')
  if (!trigger) return
  if (trigger.closest('[data-account-control]')) return
  closeMenu()
}

function onDocumentKey(event) {
  if (event.key !== 'Escape' || !menuOpen.value || event.defaultPrevented) return
  event.preventDefault()
  closeMenu({ restoreFocus: true })
}

function onDocumentClick(event) {
  if (menuOpen.value && headerEl.value && !headerEl.value.contains(event.target)) closeMenu()
}

function onViewportResize() {
  if (window.innerWidth > 1050 && menuOpen.value) closeMenu()
}

function focusMainContent() {
  const main = document.getElementById('main-content')
  if (!main) return
  main.focus()
  main.scrollIntoView({ block: 'start' })
}

const currentView = computed(() => {
  const key = currentPath.value.toLowerCase()
  if (key === '/login') return loginView
  const name = routes[key]
  return name ? lazyViews[name] : null
})

const navItems = [
  { href: '/', label: '首页', match: ['/'] },
  // 年度地图与区划变更合并为一个入口：/atlas 与 /changes 同属该工作台，均可高亮
  { href: '/atlas/', label: '地图与变更', match: ['/atlas', '/changes'] },
  { href: '/compare/', label: '双年对照', match: ['/compare'] },
  { href: '/download/', label: '数据下载', match: ['/download'] },
  { href: '/edit/', label: '协作修订', match: ['/edit'] },
  { href: '/clues/', label: '提供线索', match: ['/clues'] }
]

function isActive(item) {
  const targets = item.match || [normalize(item.href)]
  return targets.includes(currentPath.value.toLowerCase())
}

function onPopState() {
  currentPath.value = normalize(window.location.pathname)
  locationVersion.value += 1
}

function onLocationNotify() {
  locationVersion.value += 1
}

watch(currentPath, (p) => {
  applyRouteMeta(p)
})

onMounted(() => {
  loadAuthSession()
  scheduleReviewSessionProbe()
  window.addEventListener('popstate', onPopState)
  window.addEventListener('hashchange', onLocationNotify)
  window.addEventListener('ctamap:url-change', onLocationNotify)
  window.addEventListener('resize', onViewportResize)
  document.addEventListener('keydown', onDocumentKey)
  document.addEventListener('click', onDocumentClick)
  applyRouteMeta(currentPath.value)
})

onUnmounted(() => {
  reviewProbeDisposed = true
  if (reviewProbeCancel) {
    reviewProbeCancel()
    reviewProbeCancel = null
  }
  window.removeEventListener('popstate', onPopState)
  window.removeEventListener('hashchange', onLocationNotify)
  window.removeEventListener('ctamap:url-change', onLocationNotify)
  window.removeEventListener('resize', onViewportResize)
  document.removeEventListener('keydown', onDocumentKey)
  document.removeEventListener('click', onDocumentClick)
})
</script>

<template>
  <template v-if="currentView">
    <a class="skip-link" href="#main-content" @click.prevent="focusMainContent">跳到主要内容</a>
    <header ref="headerEl" class="site-header">
      <div class="wrap site-header__inner">
        <a class="brand" href="/" aria-label="CTAmap 首页">
          <svg
            class="brand-mark"
            viewBox="0 0 40 40"
            fill="none"
            role="img"
            aria-hidden="true"
            focusable="false"
          >
            <circle cx="20" cy="20" r="16.4" stroke="currentColor" stroke-width="1.4" opacity="0.85" />
            <ellipse cx="20" cy="20" rx="7.2" ry="16.4" stroke="currentColor" stroke-width="1" opacity="0.4" />
            <path d="M3.6 20h32.8" stroke="currentColor" stroke-width="1" opacity="0.4" />
            <path d="M6.2 12.6h27.6M6.2 27.4h27.6" stroke="currentColor" stroke-width="1" opacity="0.24" />
            <path
              d="M20 3.6a16.4 16.4 0 0 1 14.1 7.9"
              stroke="var(--teal)"
              stroke-width="2.6"
              stroke-linecap="round"
            />
            <circle cx="30.8" cy="27.6" r="2.8" fill="var(--teal)" />
            <circle cx="30.8" cy="27.6" r="1.05" fill="var(--paper)" />
          </svg>
          <span class="brand-text">
            <span class="brand-name">CTAmap<em>.</em></span>
            <span class="brand-sub">中国时序行政区划地图集</span>
          </span>
        </a>

        <button
          ref="menuToggle"
          class="menu-toggle"
          type="button"
          :aria-expanded="menuOpen"
          aria-controls="site-menu"
          :aria-label="menuOpen ? '关闭导航菜单' : '打开导航菜单'"
          @click="toggleMenu"
        >
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
            <template v-if="menuOpen">
              <path d="M6 6l12 12M18 6 6 18" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            </template>
            <template v-else>
              <path d="M4 7h16M4 12h16M4 17h16" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            </template>
          </svg>
          <span>{{ menuOpen ? '关闭' : '菜单' }}</span>
        </button>

        <nav
          id="site-menu"
          class="site-nav"
          :class="{ 'is-open': menuOpen }"
          aria-label="主导航"
          @click="onNavClick"
        >
          <a
            v-for="item in navItems"
            :key="item.href"
            class="nav-link"
            :href="item.href"
            :aria-current="isActive(item) ? 'page' : undefined"
          >{{ item.label }}</a>
          <QuickSearch :fallback-focus="menuToggle" />
          <AccountControl :login-href="loginHref" />
          <a
            v-if="reviewLinkHref"
            class="nav-account account-nav__review"
            :href="reviewLinkHref"
            data-reviewer-nav
          >进入审阅</a>
          <a
            class="nav-github"
            href="https://github.com/ruiduobao/shengshixian.com"
            target="_blank"
            rel="noopener noreferrer"
            aria-label="GitHub 仓库"
            title="GitHub"
          >
            <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true" focusable="false">
              <path
                d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82a7.42 7.42 0 0 1 2-.27c.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"
              />
            </svg>
            <span class="nav-github__label" aria-hidden="true">GitHub</span>
          </a>
        </nav>
      </div>
    </header>

    <main id="main-content" class="site-main" tabindex="-1">
      <component :is="currentView" />
    </main>

    <footer class="site-footer">
      <div class="wrap site-footer__inner">
        <nav class="site-footer__links" aria-label="页脚导航">
          <a href="/guide/">文档</a>
        </nav>
        <p>© 2026 CTAmap 项目组 · 供学术研究使用</p>
      </div>
    </footer>
  </template>
</template>
