<script setup>
import { computed, defineAsyncComponent, defineComponent, h, onMounted, onUnmounted, ref, watch } from 'vue'
import QuickSearch from './components/QuickSearch.vue'
import { fetchSession, isReviewRole } from './review/api.js'

/*
 * 原生 history 路由：不做任何 click 拦截，普通 <a href> 即整页刷新。
 * 视图以 import.meta.glob + defineAsyncComponent 按需懒加载：
 * 仅当前路由对应的 .vue 文件会被请求；尚未提供的页面渲染真实错误信息。
 * /years/YYYY/ 等旧站静态地址与未知 URL 一律不接管，交由服务端返回。
 */
const routes = {
  '/': 'Home',
  '/atlas': 'Atlas',
  '/download': 'Downloads',
  '/edit': 'Editor',
  '/guide': 'Guide',
  '/review': 'Review',
  '/compare': 'Compare',
  '/changes': 'Changes'
}

const titles = {
  '/': 'CTAmap · 中国时序行政区划地图集',
  '/atlas': '年度地图 · CTAmap',
  '/download': '数据下载 · CTAmap',
  '/edit': '协作修订 · CTAmap',
  '/guide': '文档 · CTAmap',
  '/review': '修订审核 · CTAmap',
  '/compare': '双年对照 · CTAmap',
  '/changes': '区划变更 · CTAmap'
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
        h('h1', { class: 'view-error__title' }, '视图组件加载出错'),
        h('pre', { class: 'view-error__detail' }, message)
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
          h('p', { class: 'view-error__eyebrow' }, '组件尚未就绪'),
          h('h1', { class: 'view-error__title' }, `无法加载 ${file}`),
          h(
            'pre',
            { class: 'view-error__detail' },
            `Error: 视图组件缺失 ${file}（对应代理尚未提供该文件，构建后请补齐后重新打包）`
          )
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

function normalize(pathname) {
  let p = pathname || '/'
  p = p.replace(/\/index\.html$/i, '/')
  if (p.length > 1) p = p.replace(/\/+$/, '')
  return p || '/'
}

const currentPath = ref(normalize(window.location.pathname))
const menuOpen = ref(false)
const headerEl = ref(null)
const session = ref({ mode: 'checking', authenticated: false, role: null })
const sessionController = new AbortController()
const accountLabel = computed(() => {
  if (session.value.mode === 'local') return '本机模式'
  if (session.value.mode === 'checking') return '账户检测中'
  if (session.value.mode === 'error') return '账户状态不可用'
  if (session.value.forbidden) return '账户访问受限'
  if (!session.value.authenticated) return '登录 / 账户'
  if (isReviewRole(session.value.role)) return '已登录 · 审阅'
  return '已登录 · 协作'
})
const accountHref = computed(() =>
  session.value.mode === 'cloud' && session.value.authenticated && isReviewRole(session.value.role)
    ? '/review/' : '/edit/'
)

function toggleMenu() {
  menuOpen.value = !menuOpen.value
}

function closeMenu() {
  menuOpen.value = false
}

function onNavClick(event) {
  if (event.target.closest('a, button')) menuOpen.value = false
}

function onDocumentKey(event) {
  if (event.key === 'Escape' && menuOpen.value) closeMenu()
}

function onDocumentClick(event) {
  if (menuOpen.value && headerEl.value && !headerEl.value.contains(event.target)) closeMenu()
}

function onViewportResize() {
  if (window.innerWidth > 1050 && menuOpen.value) closeMenu()
}

const currentView = computed(() => {
  const name = routes[currentPath.value.toLowerCase()]
  return name ? lazyViews[name] : null
})

const navItems = [
  { href: '/', label: '首页' },
  { href: '/atlas/', label: '年度地图' },
  { href: '/compare/', label: '双年对照' },
  { href: '/changes/', label: '区划变更' },
  { href: '/download/', label: '数据下载' },
  { href: '/edit/', label: '协作修订' }
]

function isActive(href) {
  return normalize(href) === currentPath.value.toLowerCase()
}

function onPopState() {
  currentPath.value = normalize(window.location.pathname)
}

watch(currentPath, (p) => {
  const key = p.toLowerCase()
  document.title = titles[key] || 'CTAmap · 中国时序行政区划地图集'
})

onMounted(() => {
  fetchSession({ signal: sessionController.signal }).then(result => { session.value = result }).catch(error => {
    if (error.name !== 'AbortError') session.value = { mode: 'error', authenticated: false, role: null }
  })
  window.addEventListener('popstate', onPopState)
  window.addEventListener('resize', onViewportResize)
  document.addEventListener('keydown', onDocumentKey)
  document.addEventListener('click', onDocumentClick)
  document.title = titles[currentPath.value.toLowerCase()] || 'CTAmap · 中国时序行政区划地图集'
})

onUnmounted(() => {
  sessionController.abort()
  window.removeEventListener('popstate', onPopState)
  window.removeEventListener('resize', onViewportResize)
  document.removeEventListener('keydown', onDocumentKey)
  document.removeEventListener('click', onDocumentClick)
})
</script>

<template>
  <template v-if="currentView">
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
            :aria-current="isActive(item.href) ? 'page' : undefined"
          >{{ item.label }}</a>
          <QuickSearch />
          <a class="nav-account" :href="accountHref" :class="{ 'is-authenticated': session.mode === 'cloud' && session.authenticated }">
            <span class="nav-account__dot" aria-hidden="true"></span>
            <span>{{ accountLabel }}</span>
          </a>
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

    <main class="site-main">
      <component :is="currentView" />
    </main>

    <footer class="site-footer">
      <div class="wrap site-footer__inner">
        <p class="site-footer__brand">CTAmap · 中国时序行政区划地图集</p>
        <nav class="site-footer__links" aria-label="页脚导航">
          <a href="/atlas/">年度地图</a>
          <a href="/compare/">双年对照</a>
          <a href="/changes/">区划变更</a>
          <a href="/download/">数据下载</a>
          <a href="/edit/">协作修订</a>
          <a href="/guide/">文档</a>
          <a
            href="https://github.com/ruiduobao/shengshixian.com"
            target="_blank"
            rel="noopener noreferrer"
          >GitHub</a>
        </nav>
        <p>© 2026 CTAmap 项目组 · 供学术研究使用</p>
      </div>
    </footer>
  </template>
</template>
