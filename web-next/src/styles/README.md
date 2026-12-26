# 前端设计系统（基础层）迁移指南

本目录是 CTAmap 前端重构的**基础层**：设计令牌、全局层、基础 UI 组件。
页面级视图（`src/views/**`、`src/atlas/**`）的重构由后续子代理按本文档逐页迁移。
本层不改变任何业务逻辑、路由与数据接口。

---

## 1. 文件结构与级联层

```
src/styles/
├── tokens.css       # 仅自定义属性（颜色/字号/间距/圆角/阴影/层级/动效/焦点/目标尺寸）
├── base.css         # @layer reset/base：重置 + 元素默认值 + 全局无障碍兜底
├── utilities.css    # @layer utilities：跨页面行为型工具类
└── README.md        # 本文档

src/style.css        # 未分层外壳样式（页头/导航/页脚/错误/加载），@import 上三层后再写规则
src/components/ui/**  # 基础 UI 组件（16 个，见 §4）
```

### 为什么要分层，且哪些规则放哪层

| 层级 | 内容 | 优先级 | 谁能改 |
| --- | --- | --- | --- |
| `@layer reset` | `box-sizing` 等重置 | 最低 | 仅本层 |
| `@layer base` | 元素默认值、focus-visible、reduced-motion 兜底 | 低 | 仅本层 |
| `@layer layout` | 目前空置（留给页面共享布局） | 低 | 页面重构时补 |
| `@layer components` | 目前空置（留给跨页面组件） | 中 | 页面重构时补 |
| `@layer utilities` | `.u-*` / `.visually-hidden` | 分层内最高（但整体仍低于未分层） | 仅本层 |
| **未分层** | `src/style.css` 外壳 + 各 `.vue` 的 `<style>` | **高于所有 layer** | 页面/外壳 |

关键结论（容易踩坑）：

1. **`@layer` 里的规则永远输给未分层规则**，与选择器特异性无关。
   因此把元素默认值放进 `base.css` 是安全的：现有约 40 个带样式的 `.vue`
   （全目录 57 个 `.vue`，部分无 `<style>`）里的
   `<style>` / `<style scoped>` 都是未分层规则（scoped 只是额外加了
   `[data-v-xxx]` 属性选择器），仍然会覆盖 `base.css`。
2. 反过来，**不要在 `@layer` 里放页面视觉规则**，否则页面无法用一个普通类覆盖它。
3. `src/style.css` 故意**保持未分层**：它与页面样式同层，靠导入顺序（页面样式后到）取胜，
   让页面仍可自由覆盖外壳默认值。
4. `@import "./styles/xxx.css"` 必须位于 `src/style.css` 的最前（CSS 规范要求
   `@import` 先于其它规则）。Vite 内置 `postcss-import`，会把它们内联成一个 CSS 产物，
   **不会**产生额外网络请求。

`@layer reset, base, layout, components, utilities;` 的声明顺序在两个 CSS 文件里各写了一次
（`base.css` 与 `utilities.css`），这是允许的——同名顺序声明会合并取第一次的顺序。

**`!important` 与层的交互（必须知道）**：对于 `!important` 声明，层的优先级**反转**——
分层里的 `!important` 会压过未分层的 `!important`，也会压过未分层的普通声明。
`base.css` 里唯一的 `!important` 用法是 reduced-motion 的全局兜底（有意为之）：
它在 `@layer base` 内、带 `!important`，因此即使某个页面写了
`transition: transform .3s ease`（未分层、无 `!important`），减少动态时也会被关掉。
这一点也说明：**页面若想在 reduced-motion 下保留某个动效，必须在同一层里用 `!important` 反制**——
通常不该这么做；我们期望页面的动画在减少动态时停下。

---

## 2. 令牌表（`tokens.css`）

### 2.1 颜色（语义层 —— **页面请只用这一层**）

| 语义令牌 | 值 | 纸面 `#faf9f5` 对比度 | 白底 `#ffffff` | 用途 |
| --- | --- | --- | --- | --- |
| `--color-surface` | `#faf9f5` | — | — | 页面底色 |
| `--color-surface-raised` | `#ffffff` | — | — | 卡片/表单容器 |
| `--color-surface-sunken` | `#f2f0e9` | — | — | 内嵌区/表头/页脚条 |
| `--color-surface-header` | `rgba(250,249,245,.92)` | — | — | 页头毛玻璃底 |
| `--color-text` | `#142f40` | **13.20** AAA | 13.90 | 正文/标题 |
| `--color-text-secondary` | `#3c5766` | **7.26** AAA | 7.64 | 次要正文、链接旁注 |
| `--color-text-muted` | `#566b74` | **5.31** AA | 5.60 | 辅助说明、单位、页脚 |
| `--color-text-placeholder` | `#5e6f76` | **4.97** AA | 5.24 | 输入占位符（必须 ≥4.5） |
| `--color-accent` | `#087f78` | **4.62** AA | 4.86 | ≥14px 的强调/图标/边线 |
| `--color-accent-strong` | `#05635e` | **6.75** AA | 7.11 | 小字号链接与正文强调（首选） |
| `--color-accent-contrast` | `#ffffff` | 对青绿底 4.62+ | — | 青绿实底上的文字 |
| `--color-border` | `#e3ded2` | 装饰线 | — | 分隔线 |
| `--color-border-strong` | `#cfc7b6` | 装饰线 | — | 卡片/区块描边 |
| `--color-border-control` | `#8f8776` | **3.38** ≥3:1 | 3.56 | 输入/按钮边界（非文本对比） |
| `--color-danger-text` | `#9b3b2e` | **6.52** | 6.87 | 错误正文 |
| `--color-warning-text` | `#8a5a12` | **5.61** | 5.91 | 警告正文 |
| `--color-success-text` | `#1f6b4f` | **6.09** | 6.41 | 成功正文 |
| `--color-info-text` | `#2f5d8a` | **6.53** | 6.88 | 信息正文 |
| `--color-danger-line` | `#b4544b` | **4.62** | 4.87 | 错误边框（非文本 ≥3:1 已超） |

兼容别名（旧变量名全部保留，值指向语义层）：
`--ink` / `--ink-soft` / `--ink-muted` / `--teal` / `--teal-deep` / `--paper` / `--paper-raised` /
`--line` / `--line-strong` / `--line-control` / `--radius*`。
**页面里现有的 `var(--ink, #142f40)` 这类写法无需改动即可继续工作。**

### 2.2 间距（4px 基数）

`--space-1: 4px` … `--space-24: 96px`（4/8/12/16/20/24/28/32/40/48/64/96）。
旧代码里的 `gap: 16px` 等可逐步替换为 `var(--space-4)`，不必一次改完。

### 2.3 字号 / 行高 / 字距

| 令牌 | 值 | 说明 |
| --- | --- | --- |
| `--text-2xs` | 11px | 仅非关键辅助标注 |
| `--text-xs` | 12px | 字段标签、脚注 |
| `--text-sm` | 13px | 表格、按钮、次要正文 |
| `--text-base` | 15px | 页面常规正文（旧站常用） |
| `--text-md` | 16px | 正文基准（`body`） |
| `--text-lg` | 18px | 小标题 |
| `--text-xl` | 22px | 区块标题 |
| `--text-2xl` | `clamp(1.5rem, 3vw, 2rem)` | 页面主标题 |
| `--text-3xl` | `clamp(2rem, 4vw, 2.875rem)` | 首屏大标题 |
| `--leading-tight/snug/normal/loose` | 1.28 / 1.45 / 1.7 / 1.75 | 对应旧值 |
| `--tracking-tight/normal/wide/caps` | -0.015em / 0.01em / 0.04em / 0.18em | 字距 |
| `--font-weight-regular/medium/semibold/bold` | 400 / 500 / 600 / 700 | |

**字号下限约束**：`--text-2xs`（11px）不得承载关键信息（说明、错误、可点击文案）；
必须 ≥12px 且使用 `--color-text-muted` 以上对比度的颜色。

### 2.4 尺寸与布局

`--layout-max: 1200px`、`--layout-gutter: 32px`、`--layout-gutter-compact: 16px`、
`--header-h: 72px`（≤720px 时为 64px，仍在 `style.css` 的旧 `:root` 媒体块里覆盖）、
`--footer-clearance: 96px`。

### 2.5 圆角 / 阴影 / 层级 / 动效 / 焦点

- 圆角：`--radius-xs 4 / sm 6 / md 8 / lg 12 / xl 16 / pill 999`；
  语义别名 `--radius-control`（控件）、`--radius-card`（卡片）、`--radius-dialog`（弹层）。
- 阴影：`--shadow-soft`（卡片）、`--shadow-raised`（抬升）、`--shadow-overlay`（弹层）、
  `--shadow-focus`（输入聚焦光晕）。
- 层级：`--z-base 0 / raised 10 / drawer 40 / header 50 / popover 600 /
  skip-link 1000 / overlay 1000 / modal 10000 / toast 11000`
  （与原 `z-index: 50`、`1000`、`10000` 对应，避免遮挡顺序变化）。
- 动效：`--duration-instant 90ms / fast 150ms / base 180ms / slow 280ms`；
  `--ease-standard ease / out cubic-bezier(.2,0,0,1) / in-out cubic-bezier(.4,0,.2,1)`。
  旧代码 `0.18s ease` 即 `var(--duration-base) var(--ease-standard)`。
- 焦点：`--focus-ring-width: 2px`、`--focus-ring-offset: 2px`、`--color-focus-ring`。
- 目标尺寸：`--target-min: 24px`（WCAG 2.2 AA）、`--target-touch: 44px`（触屏）；
  `--control-height-sm 32 / --control-height 36 / --control-height-lg 44`。

### 2.6 偏好查询（已内置，不要在各页面重复写）

- `@media (prefers-contrast: more)`：`tokens.css` 加深次要文本与边线。
- `@media (forced-colors: active)`：`tokens.css` 把语义色切到系统色；
  `base.css` 补齐焦点环、控件边框、`[aria-current]` 等结构化提示。
- `@media (prefers-reduced-motion: reduce)`：`base.css` **全局**关闭动画/过渡
  （`animation-duration: .01ms !important` 等）。因此页面**不需要**再为普通过渡写
  reduced-motion 块；只有“减少动效后需要改变布局/文案”的场景才需要额外处理。
- `color-scheme: light` 已在 `tokens.css` 声明（配合 `index.html` 的
  `<meta name="color-scheme" content="light">`）。暗色为**预留未启用**，
  见 §7。

---

## 3. 对比度修复清单（本层已做）

| 旧值 | 旧对比度（纸面） | 新令牌 | 新对比度 | 出现位置（待页面代理替换） |
| --- | --- | --- | --- | --- |
| `#93a4a2` | 2.47 ❌ | `--color-text-placeholder` | 4.97 ✅ | `QuickSearch.vue` 输入占位符（页面代理替换） |
| `#93a0a6` | 2.55 ❌ | `--color-text-muted` | 5.31 ✅ | `Atlas.vue` 侧栏说明文字 |
| `#8a9a9e` | 2.77 ❌ | `--color-text-muted` | 5.31 ✅ | `Compare.vue` `.subheading/.hint/.detail-heading p` |
| `#7a8f94` | 3.22 ❌ | `--color-text-muted` | 5.31 ✅ | `Home.vue` 下载注记、`RevisionSource.vue`、`PublicPropertyList.vue`、`EventProvenance.vue` |
| `#8a9ca0` | 2.71 ❌ | `--color-text-muted` | 5.31 ✅ | `Home.vue` `.more-links` |
| `#718583` | 3.70 ❌ | `--color-text-muted` | 5.31 ✅ | `QuickSearch.vue` `.status/.result-main small` |
| `#768a91` | 3.43 ❌ | `--color-text-muted` | 5.31 ✅ | `Compare.vue` `.controls label` |
| `#849794`/`#849692` | 2.92 ❌ | `--color-text-muted` | 5.31 ✅ | `Compare.vue` 年份标签/页脚 |
| `#667c85` | 4.16 ❌ | `--color-text-secondary` | 7.26 ✅ | `Compare.vue` `.intro p` |

**全局层已修**：`::placeholder`（`style.css` → `base.css` 用 `--color-text-placeholder`）、
页脚 `--ink-muted`、错误提示、`view-loading`、`.view-error__hint` 等。
页面级硬编码 hex 的替换留给对应页面代理（`Atlas/Compare/Home/QuickSearch/...`）。

> 注意：`--color-accent`（`#087f78`）只有 4.62:1，**仅可用于 ≥14px 或粗体文字**；
> 小字号链接、正文强调一律用 `--color-accent-strong`（`#05635e`，6.75:1）。
> 旧站大量 `.eyebrow`/`.text-link` 用 teal 做 11–12px 文字，迁移时应改 strong。

---

## 4. 基础组件（`src/components/ui/`）

全部 Vue 3 `<script setup>`，props 精简、无障碍内建、样式只用令牌。
**现有页面不需要改动即可继续运行**（这些是新增文件，没有任何页面 import 它们）。

| 组件 | 用途 | 关键 props / 插槽 |
| --- | --- | --- |
| `UiButton.vue` | 按钮/链接按钮 | `variant: primary\|secondary\|quiet\|ghost\|danger`、`size: sm\|md\|lg`、`href`、`block`、`loading`、`disabled`；默认插槽为文字 |
| `UiIconButton.vue` | 图标按钮（必填 `label`） | `label`（必填，写入 aria-label）、`size`、`href`、`muted`；插槽放图标（图标自身加 `aria-hidden`） |
| `UiField.vue` | 字段容器（标签/描述/错误） | `label`、`id`、`description`、`hint`、`error`、`required`、`hideLabel`；**作用域插槽** `#default="{ ids }"` 下发 `ids.input / ids.describedBy / ids.invalid` |
| `UiSelect.vue` | 原生 select 包装（v-model） | `modelValue`、`options`（值/对象/元组均可）、`label`、`placeholder`、`hint`、`error`、`size` |
| `UiCard.vue` | 内容卡片（section + aria-labelledby） | `tone: raised\|sunken\|plain`、`padded`、`hover`→`interactiveOnHover`；插槽 `#heading` / `#actions` / `#footer` |
| `UiPanel.vue` | 工具面板/侧栏区块，可折叠 | `title`、`headingLevel`、`collapsible`（原生 details）、`defaultOpen`、`tone`、`padded`、`sticky`；插槽 `#actions` / `#footer` |
| `UiBadge.vue` | 状态徽标 | `tone: neutral\|accent\|success\|warning\|danger\|info`、`shape: badge\|tag`、`dot`、`size` |
| `UiTag.vue` | `UiBadge` 的 tag 形态别名 | 同上，`shape` 默认 `tag` |
| `UiState.vue` | 加载/空/错误/成功状态块 | `state: loading\|empty\|error\|success`、`title`、`description`、`compact`、`align`；插槽 `#actions` |
| `UiSkeleton.vue` | 骨架占位（aria-hidden） | `lines`、`width`、`height`、`variant: text\|map\|card`、`radius` |
| `UiTabs.vue` | WAI-ARIA 标签页（手动激活 + 方向键） | `v-model`、`items`（`[{id,label,disabled}]`）、`label`、`orientation`；每个 tab 用同名具名插槽 |
| `UiDialog.vue` | 原生 `<dialog>` 模态 | `v-model`、`title`（必填）、`description`、`size: sm\|md\|lg\|full`、`dismissible`；插槽默认 + `#actions` |
| `UiTable.vue` | 语义表格 + 小屏卡片化 | `columns`（`[{key,label,numeric,width}]`）、`rows`、`caption`、`rowKey`、`dense`、`striped`、`responsive`、`numericFrom`；单元格插槽 `#cell-<key>` |
| `UiDataList.vue` | 键值清单（`<dl>`） | `items`（`[{label,value,hint,tone}]`）、`layout: rows\|columns\|inline`、`columns`、`compact`、`labelWidth`；插槽 `#label` / `#value` |
| `UiToolbar.vue` | 工具条（`role="toolbar"`） | `label`（必填）、`orientation`、`variant: plain\|raised\|floating`、`align`、`sticky`；插槽默认 + `#start` / `#end` |
| `UiLoading.vue` | 轻量加载指示（`role="status"`） | `text`、`padding: none\|sm\|md\|lg`（`none` 用于外层已有纵距时避免双重间距） |

### 4.1 组件内的响应式：优先容器查询

组件样式用 `@container`（`UiCard`/`UiPanel`/`UiTable`/`UiToolbar` 已声明
`container-type: inline-size`），页面不要再为这些组件写 `@media` 断点。
页面级断点仍用 `@media`（布局整体变化）。

**containment 注意事项**：
`container-type: inline-size` 让元素宽度不再依赖内容，因此这四个组件假定“宽度来自父级”
（正常文档流块级、grid 显式轨道、flex 里给了 `flex: 1 1 …` 或固定宽度）。
若把它们放进一个 **按内容自动宽度的 flex 行**（`flex: 0 1 auto` 且期望被内容撑开），
会塌缩到 0 —— 这种场景请给组件加 `style="width: 100%"` 或父级 `flex: 1`。
按钮类（`UiButton`/`UiIconButton`）**故意不设** containment：它们必须按内容宽度呈现。

### 4.2 典型迁移对照

| 旧写法（页面里各有一套） | 迁移为 |
| --- | --- |
| `.button` / `.button--primary`（Downloads） | `<UiButton variant="primary">` |
| `.btn` / `.btn-primary` / `.btn-ghost` / `.btn-secondary` | `<UiButton variant="primary\|quiet\|ghost">` |
| `.state` / `.state--error` / `.state-card` | `<UiState state="empty\|error">` + `#actions` |
| `.panel` / `.panel-head` / `.panel-label` | `<UiPanel title="…">` |
| `.card` / `.selection` 容器 | `<UiCard>` / `<UiPanel tone="raised">` |
| 手写 `.field-label` + `<select>` | `<UiField>` + `<UiSelect>` |
| 手写弹层 + focus trap | `<UiDialog v-model>`（浏览器托管焦点） |
| 手写 `overflow-x:auto` 表格 + 小屏改造 | `<UiTable>`（容器查询自动卡片化） |

---

## 5. 已改动的共享文件

### `src/style.css`
- 改成 token 驱动（全部 hex → 语义令牌/变量），视觉与字号保持不变。
- 在文件头 `@import` 三个新文件；保留 `@layer` 顺序声明。
- **保留 QA 锁定的全部内容**：`/* ---------- 跳转链接 / 主体 / 页脚 ---------- */`
  注释、`.skip-link`、`.skip-link:focus, .skip-link:focus-visible`、`.site-main:focus`、
  `.view-error__hint/actions/action/detail`，以及 `@media (max-width: 720px)` 里
  `:root { --header-h: 64px }` 的写法。
- 新增（不改变旧行为）：`.view-loading` 的排版由 `UiLoading` 复用。

### `src/App.vue`
- 仅一处改动：`LoadingView` 从手写 `h('div', {role/aria-live})` 改为复用
  `UiLoading`，**文案“正在加载页面…”保留**，外层仍是 `.wrap.view-loading`；
  `role="status"` / `aria-live="polite"` 由 `UiLoading` 承担。
- 路由、导航文案顺序（首页 / 地图与变更 / 双年对照 / 数据下载 / 协作修订 / 提供线索）、
  `Escape` 关菜单、`focusMainContent`、reviewer 探测逻辑**全部未改**。

### `index.html`
- 新增 `<meta name="color-scheme" content="light">`。
- 新增 `<noscript>`：页面无脚本时展示说明 + 四个静态入口
  （`/years/`、`/guide/`、`/download/`、GitHub），样式内联在 `noscript` 内。
- 未新增 preload/modulepreload：避免与 Vite 产物名哈希、`dist` 累积策略冲突，
  留给集成阶段（见 §6）。

### `vite.config.js`
- 仅注释与两个显式默认值（`cssCodeSplit: true`、`sourcemap: false`）;
  写明 `emptyOutDir: false` 的原因与**集成阶段的孤儿产物清理策略**。
- **不改 `emptyOutDir`**：`dist/years`、`dist/changes` 由脚本生成，清空会破坏发布。
- 不加 `manualChunks`（理由见文件内注释；本环境禁止跑 `build` 无法验证）。

---

## 6. 未做 / 留给后续（明确边界）

1. **页面迁移**：`src/views/**`、`src/atlas/**`、`src/components/**` 内 16k 行
   硬编码样式、1299 个 hex、26 种断点、8 套按钮、6 套状态块 —— 由页面代理逐页替换为
   `ui/` 组件与令牌。本层**不声称全站已迁移**。
2. **首屏大包**：`Home.vue` 静态 import `atlas/unitCategorySummary.js`（790KB）——
   由 F2 负责改动态导入，本层不触碰 `src/views/Home.vue`。
3. **暗色主题**：`tokens.css` 仅有 `[data-theme="dark"]` 预留空壳，未启用。
4. **资源 hints / modulepreload**：留给集成阶段（需在真实 build 后确认哈希与路径）。
5. **dist 孤儿清理**：策略已在 `vite.config.js` 注释说明，执行留在集成（需真实构建产物）。
6. **`@layer layout` / `@layer components`**：目前空置，等页面代理提取跨页布局/组件后填充。

---

## 7. 暗色预留（未启用，勿直接引用）

`tokens.css` 末尾：

```css
:root[data-theme="dark"] { color-scheme: dark; /* 占位，未启用 */ }
```

启用步骤（须先做全站视觉评审）：
1. 在 `tokens.css` 的该块内**只覆盖语义层**（`--color-surface*`、`--color-text*`、
   `--color-border*`、`--color-accent*`），不要改原始色相层；
2. 检查所有 `rgba(20,47,64, x)` 硬编码洗色（页面里仍有），改为 `--color-ink-wash` 系列；
3. 地图底座/水系/标注（`Atlas/Compare/Home` 的 SVG fill）需单独评审，
   暗色下行政区填充对比不足，属于视觉决策而非纯 token 替换。

---

## 8. 测试影响与锁定约束（务必遵守）

本层已保证以下现有 QA 断言仍然通过（已在本地 `node --test` 验证，见交付报告）：

> 本地全量 `node --test qa/*.mjs`：299 通过 / 13 跳过 / 2 失败。
> 两个失败项（`qa/public_annual_formats.mjs`、`qa/public_download_check.mjs`）是
> **环境依赖**（需要 `runtime/cloud-release` 真实发布树，本工作树不存在该目录），
> 与本次改动无关，且这两个脚本不读取 `style.css`/`App.vue`/`vite.config.js`。

| 测试 | 依赖的字符串 | 状态 |
| --- | --- | --- |
| `qa/test_accessibility_ui.mjs` | `style.css` 的 `.skip-link {`、`.skip-link:focus,\n.skip-link:focus-visible {`、`transform: translateY(0)`；`App.vue` 的 skip-link/`main id="main-content"`/`focusMainContent`/`closeMenu({restoreFocus})` | 保留 |
| `qa/test_composed_home.mjs` | `style.css` 的 `/* ---------- 跳转链接 / 主体 / 页脚 ---------- */`、`.view-error__*`、`.site-main:focus`、`.skip-link:focus-visible` | 保留 |
| `qa/test_relations_routing_contract.mjs` | `vite.config.js` 的 `/relations` → `127.0.0.1:8911`、`changeOrigin:false`、`relationsPublicGuardPlugin()`、`publicDir: 'public'`、无 `D:\` 绝对路径 | 保留 |

**不要改 `qa/` 下的任何测试。** 页面代理若必须改动上述锁定选择器/文案，
须报主控由 QA 同步更新测试。

另外注意：`qa/test_composed_home.mjs`、`test_home_download_years.mjs`、
`test_atlas_scope_summary.mjs` 锁定的 `@media(max-width:1040px/800px/380px)`、
`.maritime-layer path{…stroke:#162b2b}`、`.rail__summary` 等都在**各页面 `.vue` 内**，
本层没有改动它们——页面代理迁移时同样不要动这些精确字符串（除非同步 QA）。

---

## 9. 迁移检查清单（给页面代理）

- [ ] 新代码只用 `start`/`end` 逻辑属性（`padding-inline`、`border-inline-*`、`inset-inline`）。
- [ ] 颜色只用 `--color-*`；不再新增 hex（装饰性单次 rgba 除外，且需注释原因）。
- [ ] 交互目标 ≥ `--target-min`（桌面）/`--target-touch`（触屏）。
- [ ] 焦点环统一 `--color-focus-ring` + `--focus-ring-width`，不再各页写不同 outline。
- [ ] 组件内响应式用 `@container`；页面断点收敛到 `480/720/860/1040/1200` 五档。
- [ ] 长列表/长文档外层用 `.u-content-auto` + `contain-intrinsic-size`（并保留滚动锚点）。
- [ ] 弹层/抽屉优先原生 `<dialog>` 或 `UiDialog`；不要手写 focus trap。
- [ ] 状态呈现用 `UiState`；不要只靠颜色（`aria-selected`/`aria-current` + 文字/图标）。
- [ ] 不为普通过渡写 reduced-motion（全局已兜底）；只在需要改变布局时加。
- [ ] 不破坏 `qa/` 锁定字符串（见 §8）。
