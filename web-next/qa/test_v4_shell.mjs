/*
 * V4 shell regression: shared header/nav/footer visual tokens, semantic contrast
 * locks, keyboard/focus/reduced-motion/forced-colors accessibility, performance
 * guards (no expensive backdrop blur, no duplicated shadows, token-only colors),
 * and QuickSearch slow/stale/timeout + mobile + ARIA contracts.
 * Static source checks only: no browser, network, or build required.
 * Run: node --test qa/test_v4_shell.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

const SRC = new URL('../src/', import.meta.url)
const read = (rel) => fs.readFileSync(new URL(rel, SRC), 'utf8')

const tokens = read('styles/tokens.css')
const base = read('styles/base.css')
const style = read('style.css')
const quick = read('components/QuickSearch.vue')
const quickStyle = quick.match(/<style scoped>([\s\S]*?)<\/style>/)?.[1] || ''
const quickScript = quick.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || ''
const quickTemplate = quick.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''

function tokenRaw(name) {
  const match = tokens.match(new RegExp(`--${name}\\s*:\\s*([^;]+);`))
  assert.ok(match, `tokens.css missing --${name}`)
  return match[1].trim()
}

function resolveToken(name, depth = 0) {
  const raw = tokenRaw(name)
  const ref = raw.match(/^var\(--([a-z0-9-]+)\)$/i)
  return ref && depth < 6 ? resolveToken(ref[1], depth + 1) : raw
}

function toRgb(hex) {
  const value = hex.trim()
  assert.match(value, /^#[0-9a-f]{6}$/i, `expected 6-digit hex, got ${value}`)
  return [0, 2, 4].map((offset) => parseInt(value.slice(1 + offset, 3 + offset), 16) / 255)
}

function luminance(hex) {
  const [r, g, b] = toRgb(hex).map((channel) =>
    channel <= 0.03928 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(a, b) {
  const la = luminance(a)
  const lb = luminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

test('semantic color tokens keep documented WCAG contrast on paper and white', () => {
  const paper = resolveToken('paper-50')
  const white = resolveToken('paper-0')
  assert.equal(paper, '#faf9f5')

  const minimums = [
    ['color-text', 7],
    ['color-text-secondary', 7],
    ['color-text-muted', 4.5],
    ['color-text-placeholder', 4.5],
    ['color-accent', 4.5],
    ['color-accent-strong', 4.5],
    ['color-seal', 4.5],
    ['color-border-control', 3]
  ]
  for (const [name, min] of minimums) {
    const color = resolveToken(name)
    for (const [label, background] of [['paper', paper], ['white', white]]) {
      const ratio = contrast(color, background)
      assert.ok(ratio >= min, `--${name} (${color}) on ${label} is ${ratio.toFixed(2)}:1, need ${min}:1`)
    }
  }

  // 朱红点缀必须是暖红而非青绿，且保持克制（不一等一复用其它语义色）
  const seal = resolveToken('color-seal')
  assert.notEqual(seal, resolveToken('color-accent'))
  assert.notEqual(seal, resolveToken('color-text'))
  const [sr, sg, sb] = toRgb(seal)
  assert.ok(sr > sg && sr > sb, '--color-seal should be a warm vermilion red')

  // 发丝分界线只做装饰：可见但不抢眼，不承担文本/控件边界对比
  const hairline = resolveToken('color-hairline')
  const hairlineRatio = contrast(hairline, paper)
  assert.ok(hairlineRatio > 1.08 && hairlineRatio < 1.6, `hairline contrast ${hairlineRatio}`)
  assert.notEqual(resolveToken('color-border-control'), hairline)
})

test('shell styles stay token-only, economical, and free of expensive blur or stacked shadows', () => {
  const stripComments = (text) => text.replace(/\/\*[\s\S]*?\*\//g, '')
  for (const [name, raw] of [['style.css', style], ['tokens.css', tokens], ['base.css', base], ['QuickSearch.vue', quick]]) {
    const text = stripComments(raw)
    assert.doesNotMatch(text, /backdrop-filter/i, `${name} must not rely on backdrop-filter blur`)
    assert.doesNotMatch(text, /@font-face/i, `${name} must not embed webfonts`)
    assert.doesNotMatch(text, /@import\s+url\(/i, `${name} must not import remote styles`)
    assert.doesNotMatch(text, /url\(\s*['"]?https?:/i, `${name} must not load remote assets`)
  }
  assert.doesNotMatch(quick, /<img\b/i, 'QuickSearch must stay image-free')

  const styleNoComments = stripComments(style)
  const quickStyleNoComments = stripComments(quickStyle)
  assert.doesNotMatch(styleNoComments, /#[0-9a-f]{3,8}\b/i, 'style.css should use semantic tokens instead of raw hex')
  assert.doesNotMatch(styleNoComments, /rgba?\(/i, 'style.css should use semantic tokens instead of raw rgb/rgba')
  assert.ok(quickStyle.length > 100, 'QuickSearch scoped styles missing')
  assert.doesNotMatch(quickStyleNoComments, /#[0-9a-f]{3,8}\b/i, 'QuickSearch styles should use semantic tokens')
  assert.doesNotMatch(quickStyleNoComments, /rgba?\(/i, 'QuickSearch styles should use semantic tokens')

  const headerBlock = style.match(/\.site-header\s*\{([\s\S]*?)\}/)?.[1] || ''
  assert.ok(headerBlock, 'missing .site-header rule')
  assert.doesNotMatch(headerBlock, /box-shadow|filter|backdrop/i, 'header must not stack shadows or filters')
  assert.ok((style.match(/box-shadow:/g) || []).length <= 2, 'style.css should keep shadows to the two intentional shell uses')
  assert.match(quickStyle, /\.quick-search-dialog\s*\{[\s\S]*?box-shadow:\s*var\(--shadow-overlay\)/)
  assert.ok((quickStyle.match(/box-shadow:/g) || []).length <= 2, 'QuickSearch should not stack multiple shadows')
})

test('header stays balanced and overlap-free across desktop, tablet, and phone breakpoints', () => {
  assert.match(style, /\.site-header\s*\{[\s\S]*?position:\s*sticky/)
  assert.match(style, /\.site-header\s*\{[\s\S]*?height:\s*var\(--header-h\)/)
  assert.match(style, /\.site-header\s*\{[\s\S]*?background:\s*var\(--color-surface-header\)/)
  assert.match(style, /\.site-header\s*\{[\s\S]*?border-bottom:\s*var\(--border-width\) solid var\(--color-hairline\)/)
  assert.equal(resolveToken('color-surface-header'), resolveToken('paper-50'), 'header surface must be solid paper, not translucent glass')

  assert.match(style, /\.site-header__inner\s*\{[\s\S]*?display:\s*flex[\s\S]*?align-items:\s*center/)
  assert.match(style, /\.brand\s*\{[\s\S]*?flex-shrink:\s*0/)
  assert.match(style, /\.brand-name em\s*\{[\s\S]*?color:\s*var\(--color-seal\)/)
  assert.match(style, /\.site-nav\s*\{[\s\S]*?margin-left:\s*auto/)
  assert.match(style, /\.nav-link\s*\{[\s\S]*?white-space:\s*nowrap/)
  assert.match(style, /\.nav-link\s*\{[\s\S]*?padding:\s*0 13px/)

  // 桌面收紧档：避免 1051–1200 之间导航与品牌相撞
  const tight = style.match(/@media \(max-width: 1200px\)\s*\{([\s\S]*?)\n\}/)?.[1] || ''
  assert.ok(tight.includes('.nav-link'), '1200px breakpoint should tighten nav sizing')
  assert.match(tight, /padding:\s*0 10px/)
  assert.match(tight, /font-size:\s*14px/)
  assert.match(tight, /\.site-header__inner\s*\{[\s\S]*?gap:\s*var\(--space-3\)/)

  // 平板/手机折叠为抽屉
  const collapsed = style.match(/@media \(max-width: 1050px\)\s*\{([\s\S]*?)\n\}/)?.[1] || ''
  assert.match(collapsed, /\.menu-toggle\s*\{[\s\S]*?display:\s*inline-flex/)
  assert.match(collapsed, /\.menu-toggle\s*\{[\s\S]*?min-height:\s*var\(--target-touch\)/)
  assert.match(collapsed, /\.site-nav\s*\{[\s\S]*?display:\s*none[\s\S]*?position:\s*absolute/)
  assert.match(collapsed, /\.site-nav\.is-open\s*\{\s*display:\s*flex/)
  assert.match(collapsed, /\.site-nav\s*\{[\s\S]*?max-height:\s*calc\(100dvh - var\(--header-h\)\)/)
  assert.match(collapsed, /\.nav-link\s*\{[\s\S]*?min-height:\s*var\(--target-touch\)/)
  assert.match(collapsed, /#site-menu \.quick-search-trigger\s*\{[\s\S]*?width:\s*100%/)

  const phoneHeader = style.match(/@media \(max-width: 720px\)\s*\{[\s\S]*?--header-h:\s*64px/) || []
  assert.ok(phoneHeader.length, 'phone breakpoint should lower --header-h to 64px')
  assert.match(style, /@media \(max-width: 720px\)\s*\{[\s\S]*?\.brand-mark\s*\{[\s\S]*?width:\s*32px/)
  assert.match(style, /@media \(max-width: 1120px\)\s*\{[\s\S]*?\.brand-sub\s*\{[\s\S]*?display:\s*none/)

  assert.match(style, /\.site-footer\s*\{[\s\S]*?border-top:\s*var\(--border-width\) solid var\(--color-hairline\)/)
  assert.match(style, /\.site-footer\s*\{[\s\S]*?background:\s*var\(--color-surface-sunken\)/)
})

test('navigation selected/focus states and shell accessibility floors stay wired', () => {
  assert.match(style, /\.nav-link\[aria-current="page"\]\s*\{[\s\S]*?color:\s*var\(--color-accent-strong\)[\s\S]*?font-weight:\s*var\(--font-weight-semibold\)/)
  assert.match(style, /\.nav-link\[aria-current="page"\]::after\s*\{[\s\S]*?background:\s*var\(--color-accent\)/)
  assert.match(style, /\.nav-link:focus-visible[\s\S]*?outline:\s*var\(--focus-ring-width\) solid var\(--color-focus-ring\)[\s\S]*?outline-offset:\s*var\(--focus-ring-offset\)/)
  assert.match(style, /\.menu-toggle:focus-visible\s*\{/)
  assert.match(style, /\.site-footer__links a:focus-visible\s*\{/)

  // 旧外壳契约（skip link / main / 错误态）保持可被现有回归解析
  for (const selector of ['.skip-link', '.skip-link:focus-visible', '.site-main:focus',
    '.view-error__hint', '.view-error__actions', '.view-error__action', '.view-error__detail', '.rule']) {
    assert.ok(style.includes(selector), `missing shell selector ${selector}`)
  }
  assert.match(style, /\.skip-link:focus,\n\.skip-link:focus-visible\s*\{[\s\S]*?transform:\s*translateY\(0\)/)
  assert.match(style, /\.view-error__action\s*\{[\s\S]*?border:\s*var\(--border-width\) solid var\(--color-border-control\)/)

  // 无障碍兜底：减少动态、强制色、焦点环、占位符对比
  assert.match(base, /@media \(prefers-reduced-motion: reduce\)\s*\{[\s\S]*?animation-duration:\s*0\.01ms !important;[\s\S]*?transition-duration:\s*0\.01ms !important;[\s\S]*?scroll-behavior:\s*auto !important;/)
  assert.match(base, /@media \(forced-colors: active\)\s*\{/)
  assert.match(base, /:focus-visible[\s\S]*?outline:\s*var\(--focus-ring-width\) solid var\(--color-focus-ring\)/)
  assert.match(base, /::placeholder\s*\{[\s\S]*?color:\s*var\(--color-text-placeholder\)/)
  assert.match(style, /@media \(forced-colors: active\)\s*\{[\s\S]*?\.site-header\s*\{[\s\S]*?border-bottom-color:\s*CanvasText/)
  assert.match(tokens, /@media \(forced-colors: active\)\s*\{[\s\S]*?--color-seal:\s*CanvasText/)
  assert.match(tokens, /@media \(prefers-contrast: more\)\s*\{[\s\S]*?--color-hairline:\s*var\(--line-300\)/)
})

test('QuickSearch keeps shortcut, endpoint, and navigation contracts', () => {
  assert.match(quickScript, /event\.key\.toLowerCase\(\) === 'k'/)
  assert.match(quickScript, /\(event\.ctrlKey \|\| event\.metaKey\)/)
  assert.match(quickScript, /event\.isComposing/)
  assert.match(quickScript, /event\.key === 'Escape' && open\.value/)
  assert.match(quickScript, /addEventListener\('keydown', onGlobalKey\)/)
  assert.match(quickScript, /removeEventListener\('keydown', onGlobalKey\)/)
  assert.match(quickScript, /\/api\/search\?\$\{params\}/)
  assert.match(quickScript, /year: String\(item\.year \?\? ''\)/)
  assert.match(quickScript, /province: String\(item\.provinceCode \?\? ''\)/)
  assert.match(quickScript, /level: String\(item\.level \?\? ''\)/)
  assert.match(quickScript, /featureId: String\(item\.featureId \?\? ''\)/)
  assert.match(quickScript, /return `\/atlas\/\?\$\{params\.toString\(\)\}`/)
  assert.match(quickScript, /ArrowDown/)
  assert.match(quickScript, /ArrowUp/)
  assert.match(quickScript, /function trapFocus/)
  assert.match(quickScript, /props\.fallbackFocus/)
  assert.match(quickTemplate, /aria-keyshortcuts="Control\+K Meta\+K"/)
  assert.match(quickTemplate, /type="search"/)
  assert.match(quickTemplate, /@click\.self="close"/)
})

test('QuickSearch clears stale results, guards races, and handles slow or timed-out responses', () => {
  // 每次查询/重试/关闭都递增序号并清空旧结果，过期响应不得落地
  assert.match(quickScript, /const id = \+\+requestId/)
  assert.match(quickScript, /results\.value = \[\]/)
  assert.match(quickScript, /if \(id !== requestId\) return/)
  assert.ok((quickScript.match(/if \(id !== requestId\) return/g) || []).length >= 2, 'stale responses must be dropped in success and failure paths')
  assert.match(quickScript, /const controller = new AbortController\(\)/)
  assert.match(quickScript, /onCleanup\(\(\) => \{[\s\S]*?controller\.abort\(\)[\s\S]*?\}\)/)

  // 慢响应提示与超时中止（可重试）
  assert.match(quickScript, /SLOW_HINT_MS = 1200/)
  assert.match(quickScript, /TIMEOUT_MS = 12000/)
  assert.match(quickScript, /slow\.value = true/)
  assert.match(quickScript, /timedOut = true[\s\S]{0,120}?controller\.abort\(\)/)
  assert.match(quickTemplate, /网络较慢，仍在查找/)
  assert.match(quickTemplate, /正在查找…/)
  assert.match(quickScript, /查找超时，请稍后重试/)
  assert.match(quickScript, /errorMessage\.value = '查找暂时不可用，请稍后重试。'/)
  assert.match(quickScript, /retryToken\.value \+= 1/)
  assert.match(quickScript, /flush: 'sync'/)
  assert.match(quickTemplate, /data-testid="quicksearch-loading"/)
  assert.match(quickTemplate, /data-testid="quicksearch-empty"/)
  assert.match(quickTemplate, /data-testid="quicksearch-error"/)
  assert.match(quickTemplate, /重试查找/)
})

test('QuickSearch dialog is an accessible combobox/listbox with keyboard focus handling', () => {
  assert.match(quickTemplate, /role="dialog"/)
  assert.match(quickTemplate, /aria-modal="true"/)
  assert.match(quickTemplate, /aria-labelledby="quick-search-title"/)
  assert.match(quickTemplate, /aria-describedby="quick-search-hint"/)
  assert.match(quickTemplate, /role="combobox"/)
  assert.match(quickTemplate, /aria-autocomplete="list"/)
  assert.match(quickTemplate, /aria-haspopup="listbox"/)
  assert.match(quickTemplate, /aria-controls="quick-search-results"/)
  assert.match(quickTemplate, /aria-activedescendant/)
  assert.match(quickTemplate, /aria-expanded/)
  assert.match(quickTemplate, /aria-live="polite"/)
  assert.match(quickTemplate, /aria-busy/)
  assert.match(quickTemplate, /role="listbox"/)
  assert.match(quickTemplate, /role="option"/)
  assert.match(quickTemplate, /aria-selected/)
  assert.match(quickTemplate, /class="visually-hidden">名称或代码/)
  assert.match(quickTemplate, /aria-label="打开快速查找"/)
  assert.match(quickTemplate, /aria-label="关闭快速查找"/)
  assert.match(quickScript, /nextTick\(\(\) => input\.value\?\.focus\(\)\)/)
  assert.match(quickScript, /\[previousFocus, trigger\.value, props\.fallbackFocus\]\.find\(canFocus\)/)
  assert.match(quickScript, /document\.body\.style\.overflow = 'hidden'/)
  assert.match(quickScript, /function unlockBodyScroll\(\)/)
})

test('QuickSearch styles stay accessible on mobile and respect motion/contrast preferences', () => {
  assert.match(quickStyle, /\.quick-search-trigger\s*\{[\s\S]*?border:\s*var\(--border-width\) solid var\(--color-border-control\)/)
  assert.match(quickStyle, /\.quick-search-trigger\s*\{[\s\S]*?min-height:\s*var\(--control-height\)/)
  assert.match(quickStyle, /\.quick-search-trigger kbd\s*\{[\s\S]*?color:\s*var\(--color-text-muted\)/)
  assert.match(quickStyle, /\.quick-search-overlay\s*\{[\s\S]*?background:\s*var\(--color-surface-overlay\)/)
  assert.match(quickStyle, /\.query-field\s*\{[\s\S]*?border:\s*var\(--border-width\) solid var\(--color-border-control\)/)
  assert.match(quickStyle, /\.query-field:focus-within\s*\{[\s\S]*?border-color:\s*var\(--color-accent\)/)
  assert.match(quickStyle, /\.query-field input\s*\{[\s\S]*?font-size:\s*16px/)
  assert.match(quickStyle, /\.query-field input::placeholder\s*\{[\s\S]*?color:\s*var\(--color-text-placeholder\)/)
  assert.match(quickStyle, /\.status\s*\{[\s\S]*?color:\s*var\(--color-text-muted\)/)
  assert.match(quickStyle, /\.result-main small\s*\{[\s\S]*?color:\s*var\(--color-text-muted\)/)
  assert.match(quickStyle, /\.dialog-footer\s*\{[\s\S]*?color:\s*var\(--color-text-muted\)/)
  assert.match(quickStyle, /\.results-list a\s*\{[\s\S]*?min-height:\s*var\(--target-touch\)/)
  assert.match(quickStyle, /\.close-button\s*\{[\s\S]*?width:\s*40px/)
  assert.match(quickStyle, /\.quick-search-dialog button:focus-visible[\s\S]*?outline:\s*var\(--focus-ring-width\) solid var\(--color-focus-ring\)/)

  const mobile = quickStyle.match(/@media \(max-width: 520px\)\s*\{([\s\S]*?)\n\}/)?.[1] || ''
  assert.ok(mobile, 'missing mobile typography rules')
  assert.match(mobile, /\.close-button\s*\{[\s\S]*?width:\s*var\(--target-touch\)/)
  assert.match(mobile, /\.quick-search-dialog\s*\{[\s\S]*?max-height:\s*calc\(100dvh - 20px\)/)
  assert.match(mobile, /\.query-field\s*\{[\s\S]*?height:\s*46px/)

  assert.match(quickStyle, /@media \(prefers-reduced-motion: reduce\)\s*\{[\s\S]*?transition:\s*none/)
  assert.doesNotMatch(quickStyle, /animation\s*:/, 'QuickSearch should not add motion-heavy animations')
  assert.match(quickStyle, /@media \(forced-colors: active\)\s*\{[\s\S]*?\.query-field:focus-within\s*\{[\s\S]*?outline:\s*2px solid Highlight/)
})
