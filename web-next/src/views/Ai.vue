<script setup>
/*
 * AI / 爬虫 / Agent 使用文档页（/ai/）。
 * - 全部内容为静态文案 + 可复制的 curl / JSON 示例，不发起任何请求。
 * - 只使用 style.css 中定义的 CSS 变量（--ink/--teal/--line 等），组件自带 scoped 样式。
 * - 端点参数与 cloud/worker.mjs、native-features、native-annual、map-catalog、
 *   proposals、clues、topology 的实际实现保持一致；数据范围以实时接口返回为准。
 */

// 示例以当前页面部署 origin 为准；BASE 仅作展示，调用方也可自行替换为自己的 origin。
const BASE = (typeof window !== 'undefined' && window.location && window.location.origin)
  ? window.location.origin
  : ''

const quickStart = [
  {
    title: '取出可用年份',
    desc: '先读 /api/years，按返回的数组规划后续请求；不要假设固定年份数量。',
    code: `curl -s ${BASE}/api/years`
  },
  {
    title: '年度目录与检索',
    desc: '按年份取省级目录（要素数、WGS84 外包框）；按名称或六位编码检索（建议显式传 year）。',
    code: `curl -s "${BASE}/api/catalog?year=2024"
curl -s "${BASE}/api/search?q=朝阳区&year=2024"`
  },
  {
    title: '取原生要素几何',
    desc: '按年份 / 层级 / 省份取 GeoJSON（WGS84）；featureId 可只取单要素。',
    code: `curl -s "${BASE}/api/native-features?year=2024&level=county&province=110000"`
  },
  {
    title: '行政区划查询与导出',
    desc: '固定 (year, level, province) 范围；format=json|geojson|csv；cursor 分页。',
    code: `curl -s "${BASE}/api/v1/regions?year=2024&level=county&province=110000&limit=20"
curl -s "${BASE}/api/v1/regions?year=2024&level=county&province=110000&format=csv" -o regions.csv`
  },
  {
    title: '查某地区发生的事件',
    desc: '按六位代码、精确名称（含历史名）、featureId、省或年份区间；空结果不等于无变更。',
    code: `curl -s "${BASE}/api/v1/events?code=511900&limit=20"
curl -s "${BASE}/api/v1/events?name=巴中地区"`
  },
  {
    title: '下载年度整包 / 单图层',
    desc: '先读 /api/files 确认可下载年份与格式；format=gpkg|shp|kml|geojson。',
    code: `curl -s "${BASE}/api/files"
curl -L -o CTAmap_1999.gpkg "${BASE}/api/download?year=1999"`
  }
]

const endpoints = [
  { method: 'GET', path: '/api/years', note: '已发布图层年份数组。' },
  { method: 'GET', path: '/api/catalog?year=YYYY', note: '年度省级目录（要素数、外包框）。' },
  { method: 'GET', path: '/api/search?q=&year=', note: 'code 精确 / name 子串，最多 50 条；建议显式传 year。' },
  { method: 'GET', path: '/api/native-features?year=&level=&province=&featureId=&version=', note: '原生要素 GeoJSON；province=all 仅限已证明全国覆盖的层级。' },
  { method: 'GET', path: '/api/features', note: '上述接口的等价兼容别名。' },
  { method: 'GET', path: '/api/native-features-meta?year=&level=', note: '契约元数据与省级外包框 / 计数。' },
  { method: 'GET', path: '/api/map-catalog?year=&level=', note: '外部发布（Zenodo）图层链接。' },
  { method: 'GET', path: '/api/files', note: '实际可下载年份与格式（可能远少于图年）。' },
  { method: 'GET', path: '/api/download?year=&format=&layer=', note: '流式下载，支持 Range 断点续传。' },
  { method: 'GET', path: '/api/v1/regions?year=&level=&province=&code=&q=&featureId=&format=&limit=&cursor=', note: '行政区划查询；json / geojson / csv；按 (code, featureId) 排序，cursor 绑定查询与 rootVersion。' },
  { method: 'GET', path: '/api/v1/events?code=&name=&featureId=&province=&level=&type=&year=&fromYear=&toYear=&limit=&cursor=', note: '已公开区划变更事件；name 精确（含历史名/今名）；before=year-1、after=year；无源 503、空结果附 absence。' },
  { method: 'GET', path: '/api/clues/public', note: '公开留言（仅已采纳）；email 永不返回，匿名 sourceUrl 恒为 null。' },
  { method: 'POST', path: '/api/clues/public', note: '匿名公开留言（JSON；username/email 必填；需同源 Origin）→ 201 {sourceKey}。' },
  { method: 'POST', path: '/api/clues', note: '匿名私密线索（multipart；username/email/description 必填；file ≤16 MiB；需同源 Origin）→ 201 {id}。' },
  { method: 'GET', path: '/api/reviews?status=accepted', note: '已采纳属性修订列表。' },
  { method: 'GET', path: '/api/topology?year=&level=&province=', note: '叠加已采纳拓扑修订（只读）；province 层级须用 all。' },
  { method: 'POST', path: '/api/proposals', note: '提交属性或单要素几何修改，进入待审队列。' },
  { method: 'POST', path: '/api/topology', note: '提交拓扑操作，服务端回放后进入待审队列。' },
  { method: 'POST', path: '/api/v1/review-queue/{id}/advice', note: '受保护审核 Agent 追加文字复核建议；不能作审核决定。' },
  { method: 'POST', path: '/api/v1/contributions', note: '提交贡献提案（免登录；username/email 必填；只进 pending 队列）。' },
  { method: 'GET', path: '/api/v1/contributions/{id}', note: '读取单条公开回执（不含联系方式）。' },
  { method: 'GET', path: '/api/v1/contributions?status=&limit=&cursor=', note: '按状态列出提案（status/limit/cursor；无 offset）。' },
  { method: 'GET', path: '/api/v1/review-queue', note: '受保护审核队列（仅服务端专用授权；缺失/无效/角色不符凭据 403 review_auth_required；只读与追加建议，不做决定）。' }
]

const fields = [
  { name: 'featureId', desc: '稳定要素标识（1–256 字符）；贡献提案用它定位要素。' },
  { name: 'code', desc: '六位行政区划码，未知时为 null。' },
  { name: 'name', desc: '行政区划名称。' },
  { name: 'level', desc: 'province | prefecture | county。' },
  { name: 'provinceCode', desc: '所属省级六位代码（000000 为载体范围）。' },
  { name: 'provinceName', desc: '所属省级名称。' },
  { name: 'year', desc: '图层年份，整数 1949–2026。' },
  { name: 'kind', desc: '已登记类别；「覆盖载体」为非行政单位载体行。' }
]

const contributionBody = {
  schema: 'ctamap.contribution.v1',
  username: '地理爱好者',
  email: 'reader@example.com',
  target: { year: 2024, level: 'county', province: '110000', featureId: 'EX_ID' },
  field: 'name',
  newValue: '新名称',
  reason: '依据 2024 年民政部公告（正文第 3 条）。',
  evidence: [{ title: '民政部公告', url: 'https://www.mca.gov.cn/', locator: '正文' }],
  agent: { name: 'demo-agent', model: 'demo-model', version: '1.0.0' }
}

const contributionCurl = `curl -s -X POST ${BASE}/api/v1/contributions \\
  -H 'Content-Type: application/json' \\
  -H 'Idempotency-Key: demo-2024-110000-1' \\
  -d '${JSON.stringify(contributionBody)}'`

const jsonPretty = JSON.stringify(contributionBody, null, 2)

const messageCurl = `curl -s -X POST ${BASE}/api/clues/public \\
  -H 'Content-Type: application/json' \\
  -H 'Origin: ${BASE}' \\
  -d '{"username":"地理爱好者","email":"reader@example.com","body":"留言正文","source":"公开资料"}'`

const downloadCurl = `# 整年 GeoPackage（默认 format=gpkg；可用年份以 /api/files 为准）
curl -L -o CTAmap_1999.gpkg "${BASE}/api/download?year=1999"
# 只取省级图层（shp 为 ZIP 包）
curl -L -o province.zip "${BASE}/api/download?year=1999&format=shp&layer=province"
# 某地区原生 GeoJSON / 属性 CSV 子集（按 (code, featureId) 排序）
curl -s "${BASE}/api/v1/regions?year=2024&level=county&province=110000&format=geojson" -o region.geojson
curl -s "${BASE}/api/v1/regions?year=2024&level=county&province=110000&format=csv" -o region.csv`

const machineLinks = [
  { href: `${BASE}/llms.txt`, label: '/llms.txt', desc: '面向 LLM/Agent 的纯文本入口与可复制示例。' },
  { href: `${BASE}/data-license.txt`, label: '/data-license.txt', desc: '数据许可（CC BY 4.0）中文纯文本。' },
  { href: `${BASE}/data-release.json`, label: '/data-release.json', desc: '本次发布文件版本与 SHA-256 清单。' },
  { href: `${BASE}/api`, label: '/api', desc: '机器可读端点索引（/api/index.json 同源）。' },
  { href: `${BASE}/api/openapi.json`, label: '/api/openapi.json', desc: 'OpenAPI 3.1 完整定义。' },
  { href: `${BASE}/api/schemas/v1/index.json`, label: '/api/schemas/v1/index.json', desc: 'JSON Schema 清单。' },
  { href: `${BASE}/sitemap-data.xml`, label: '/sitemap-data.xml', desc: '机器可读入口站点地图。' },
  { href: `${BASE}/changes/index.json`, label: '/changes/index.json', desc: '区划变更总索引（静态）。' },
  { href: '/guide/', label: '/guide/', desc: '数据说明、引用与许可。' }
]
</script>

<template>
  <article class="ai-docs">
    <header class="ai-docs__head">
      <p class="ai-docs__eyebrow">开放数据 · AI / 爬虫 / Agent</p>
      <h1>给 AI、<span class="ai-docs__word">爬虫</span>与 Agent 的使用文档</h1>
      <aside class="ai-docs__scope" aria-label="开放范围说明">
        <p>公开数据免鉴权读取；文字建议和矢量修改可免登录提交，需填写显示名与邮箱。提案须经人工审阅和发布，不会自动修改正式数据。</p>
      </aside>
    </header>

    <nav class="ai-docs__toc" aria-label="页内目录">
      <a href="#start">快速开始</a>
      <a href="#endpoints">公开端点</a>
      <a href="#fields">字段字典</a>
      <a href="#years-crs">年份与坐标</a>
      <a href="#download">下载与导出</a>
      <a href="#contribute">留言与贡献</a>
      <a href="#machine">机器可读入口</a>
      <a href="#notes">注意事项</a>
    </nav>

    <section id="start" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">01</span>
        <h2>快速开始</h2>
      </div>
      <p class="ai-section__lead">
        公开读取无需密钥。以下示例使用当前部署 <code>{{ BASE }}</code>。请先确认 <a href="/api">/api</a> 返回 JSON，且 <a href="/api/openapi.json">OpenAPI</a> 已发布，再调用当前部署支持的端点。
      </p>
      <div class="ai-grid">
        <div v-for="(item, i) in quickStart" :key="i" class="ai-card">
          <h3>{{ item.title }}</h3>
          <p class="ai-card__desc">{{ item.desc }}</p>
          <pre class="ai-code"><code>{{ item.code }}</code></pre>
        </div>
      </div>
    </section>

    <section id="endpoints" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">02</span>
        <h2>接口一览</h2>
      </div>
      <p class="ai-section__lead">
        下表包含公开读取、免登录提交和受保护审核接口；完整参数、响应与错误码见
        <a :href="BASE + '/api/openapi.json'" target="_blank" rel="noopener noreferrer">/api/openapi.json</a>。
        公开只读端点均返回 <code>Access-Control-Allow-Origin: *</code>，可跨域直接读取（含 <code>/api/download</code> 与 <code>/api/topology</code>，二者仍为 <code>no-store</code>、无共享缓存）。公开只读 GET 端点同时支持 <code>HEAD</code>（同状态/头部、无响应体）。带 <code>Cookie</code>/<code>Authorization</code> 的请求不返回 ACAO。小型 JSON 端点带强 <code>ETag</code>，大体量/流式响应为 <code>no-store</code>；请在 <code>rootVersion</code> 变化时失效本地缓存。
      </p>
      <table class="ai-table">
        <thead>
          <tr><th scope="col">方法</th><th scope="col">路径</th><th scope="col">说明</th></tr>
        </thead>
        <tbody>
          <tr v-for="(ep, i) in endpoints" :key="i">
            <td><code class="ai-method" :class="{ 'ai-method--post': ep.method === 'POST' }">{{ ep.method }}</code></td>
            <td><code class="ai-path">{{ ep.path }}</code></td>
            <td>{{ ep.note }}</td>
          </tr>
        </tbody>
      </table>
      <p class="ai-fine">
        公开站点不提供账号登录、OAuth 或注册引导。受保护的审核/复核面（如 <code>/api/v1/review-queue</code> 与受保护后台）需要服务端独立配置的专用授权，公开 API 不签发凭据；审核 Agent 只能读取与追加建议（首次建议标记为 advised，决定由人工做出），人工终审且 <code>approved</code> 不等于已发布。公开面不暴露管理员路径、发信接口或任何密钥。接口存在不等于当前部署已绑定业务库：未配置 D1/R2/ASSETS 等依赖时，有效读取或访客写入可返回 503；无效内容可返回 400；访客写入仅在配置 DB 时接受。
      </p>
    </section>

    <section id="fields" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">03</span>
        <h2>字段字典</h2>
      </div>
      <p class="ai-section__lead">每个要素的 <code>properties</code> 使用固定的八个公开字段（其余字段不公开）。</p>
      <dl class="ai-fields">
        <div v-for="f in fields" :key="f.name" class="ai-field">
          <dt><code>{{ f.name }}</code></dt>
          <dd>{{ f.desc }}</dd>
        </div>
      </dl>
    </section>

    <section id="years-crs" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">04</span>
        <h2>年份与坐标口径</h2>
      </div>
      <div class="ai-notes">
        <article class="ai-note">
          <h3>坐标系</h3>
          <p>全部图层为 <strong>WGS84 地理坐标（EPSG:4326）</strong>，GCJ-02 加偏已反解去除。</p>
        </article>
        <article class="ai-note">
          <h3>年份语义</h3>
          <p>图层 <code>year=YYYY</code> 表示 <strong>YYYY 年 1 月 1 日 00:00</strong> 的状态（即 YYYY−1 年末）。例如 2026 图层即 2025-12-31 状态。</p>
        </article>
        <article class="ai-note ai-note--alert">
          <h3>1949 例外</h3>
          <p>1949 为建国初期分区名义快照，日期口径待核，<strong>不宜与其他年份直接比较</strong>，也不应按统一元旦口径使用。</p>
        </article>
        <article class="ai-note">
          <h3>代码、别名与同码异地</h3>
          <p>六位 <code>code</code> 只在对应年份按字面值有效：<strong>不从现代码派生历史码，不由名称反推代码</strong>。同一代码在不同年份可对应不同归属，请同时带 <code>year</code>、<code>level</code>、<code>province</code>、<code>featureId</code>；同一 (year, level, province) 内同码多条记录会在 <code>/api/v1/regions</code> 中以 <code>duplicateCode</code> 逐条返回。<code>/api/features</code> 是 <code>/api/native-features</code> 的接口别名；地名无自动别名表，历史名/今名请用 <code>/api/v1/events?name=</code>（精确）或按年份检索。省级地理范围见 <code>bbox</code> / <code>bboxScopes</code>；没有任意点/多边形查询参数。</p>
        </article>
        <article class="ai-note">
          <h3>边界性质</h3>
          <p>边界为研究性重建，<strong>非法定勘界成果</strong>，不得用于行政裁决、权属认定或官方边界主张。使用前请在目标区域叠加核对并说明所用版本与不确定性。</p>
        </article>
      </div>
    </section>

    <section id="download" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">05</span>
        <h2>下载与导出</h2>
      </div>
      <p class="ai-section__lead">
        <code>/api/files</code> 只列出<strong>实际已发布下载</strong>的年份，可能与地图可浏览年份不同；请以接口实时返回为准。
      </p>
      <pre class="ai-code"><code>{{ downloadCurl }}</code></pre>
      <ul class="ai-list">
        <li><code>format</code> 取 <code>gpkg</code>（单文件）、<code>shp</code>、<code>kml</code>、<code>geojson</code>（ZIP，含省市县三级）。</li>
        <li><code>layer</code> 取 <code>maritime</code> | <code>county</code> | <code>prefecture</code> | <code>province</code>，下载单图层；显式 layer 缺失时不回退整年包。</li>
        <li>支持 <code>Range</code> 与 <code>If-Range</code>（强 ETag = 内容 SHA-256）断点续传；仅支持单区间。</li>
        <li>年度整包下载链接由 <code>/api/files</code> 返回的 <code>url</code> 指向，可直接拼接域名使用。</li>
        <li>地区子集导出：<code>/api/v1/regions</code> 支持 <code>format=json|geojson|csv</code>；CSV 为 UTF-8 BOM 固定列（14 列，含 <code>positioningStatus</code> 和 <code>positioningForbidden</code>），JSON/GeoJSON/CSV 分页头均带 <code>X-CTAmap-Next-Cursor</code> 与 <code>Link rel="next"</code>；<code>X-CTAmap-Page-Complete:false</code> 表示还有下一页。<code>positioningStatus</code> 有四态并按优先级判定：<code>catalogue-only</code> 与缺图 <code>unavailable</code> 优先于 <code>display-only</code>，其余有原始轮廓的为 <code>source-geometry</code>；<code>display-only</code> 标记覆盖同版 1980–1989、1997 年已核实的 212 个地级辅助面。未标记的轮廓仍需结合当年来源核实。该标记仅在同一年、同一层级（prefecture）、同一 <code>featureId</code> 精确匹配时生效；几何可读、可供展示，但不得用于真实行政区划定位或当作真实边界（<code>positioningForbidden:true</code>、<code>positioningAuthorized:false</code>）。封套 <code>positioning.counts</code> 含 <code>source-geometry</code>、<code>catalogue-only</code>、<code>display-only</code>、<code>unavailable</code> 四个键；<code>positioning.displayOnlyCount</code> 与 <code>positioning.counts</code> 同级（不在 <code>counts</code> 内，数值等于 <code>positioning.counts['display-only']</code>）。<code>positioning.noGeometryCount</code> 等于 <code>positioning.counts['unavailable']</code>，是 unavailable 状态计数而非原始 <code>geometry:null</code> 行数：1954 江苏县级 114 行中 11 条 catalogue-only（含 2 条无几何），因 catalogue-only 优先，该范围 <code>positioning.counts['unavailable']=0</code>、<code>positioning.noGeometryCount=0</code>（原始无几何行 2 条）。</li>
      </ul>
    </section>

    <section id="contribute" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">06</span>
        <h2>匿名留言、线索与贡献提交</h2>
      </div>
      <p class="ai-section__lead">
        以上提交均<strong>免登录、免账号</strong>，但顶层 <code>username</code>（1–60 字符，公开显示名，不得冒充官方/管理员或为邮箱形式）与 <code>email</code>（≤254 字符）<strong>必填</strong>；<code>email</code> 仅用于必要时回复联系，<strong>不会出现在公开响应、列表、URL 或日志</strong>，也不承诺即时发信。留言/线索的 POST 仅接受同源请求：非浏览器客户端请显式发送 <code>Origin: {{ BASE }}</code>。
      </p>
      <div class="ai-split">
        <div>
          <p class="ai-split__label">公开留言 / 私密线索</p>
          <pre class="ai-code"><code>{{ messageCurl }}</code></pre>
          <ul class="ai-list">
            <li><code>POST /api/clues/public</code>（JSON，<code>username</code>/<code>email</code>/<code>body</code> 必填，<code>body</code> 1–5000）→ 201 <code>{sourceKey}</code>；<code>GET /api/clues/public</code> 维持原线程/分页结构，<code>email</code> 永不返回。</li>
            <li><code>POST /api/clues</code>（multipart，<code>username</code>/<code>email</code>/<code>description</code> 必填，可选单个附件 ≤16 MiB）→ 201 <code>{id}</code>；私密线索与附件不公开。</li>
          </ul>
        </div>
        <div>
          <p class="ai-split__label">贡献提案请求体（JSON）</p>
          <pre class="ai-code"><code>{{ jsonPretty }}</code></pre>
        </div>
      </div>
      <p class="ai-section__lead">
        <code>POST /api/v1/contributions</code> 只需提交后进入 <code>pending</code> 人工审阅队列，<strong>永不自动修改正式公开数据</strong>；旧 <code>contact</code> 字段已停用（传非空值返回 400）。<code>field</code> 取 <code>name</code> | <code>code</code> | <code>note</code>；<code>evidence</code> 必填 1–10 条（含 <code>title</code>+http(s) <code>url</code>），请求体 ≤64KB；可带 <code>Idempotency-Key</code>（相同键同内容 200 重放；新建 201；相同内容 409 <code>duplicate</code>；同键不同内容 409 <code>idempotency_conflict</code>）。公开状态：<code>pending</code> / <code>triaged</code>（已审阅未发布）/ <code>adopted</code>（仅真实发布后）/ <code>rejected</code>；查询支持 <code>status</code>、<code>limit</code>（1–50）与 <code>cursor</code>（无 <code>offset</code>），公开回执与列表永不返回联系方式。
      </p>
      <pre class="ai-code"><code>{{ contributionCurl }}</code></pre>
      <p class="ai-section__lead">文字建议可用公开留言或上述贡献提案（<code>field=note</code>）；要修改单个要素的矢量几何，请先读取原生要素并确定 <code>year</code>、<code>level</code>、六位 <code>province</code> 和 <code>featureId</code>，再向 <code>POST /api/proposals</code> 提交 JSON。必填字段为 <code>username</code>、<code>email</code>、<code>year</code>、<code>level</code>、<code>province</code>、<code>featureId</code>、<code>field</code>、<code>newValue</code>、<code>reason</code>、<code>source</code>；几何修改使用 <code>field=geometry</code>，<code>newValue</code> 是仅含 <code>type</code> 和 <code>coordinates</code> 的 Polygon 或 MultiPolygon JSON 字符串，环须闭合，最多 10 万点。目标必须存在，基线变化或重复提交可能返回 409；该提案未完成拓扑核验。涉及多要素拓扑修改时，先读取同范围 <code>GET /api/topology</code> 及要素版本，再向 <code>POST /api/topology</code> 提交操作和受影响要素版本，具体结构见 <a href="/api/schemas/v1/topology-submission.schema.json">拓扑请求 schema</a>。这两种提交的 Origin / Referer 如存在须同源；均只进入待审队列，回执 id 可用于 <code>GET /api/v1/contributions/{id}</code> 查询状态。</p>
      <p class="ai-section__lead">受保护审核 Agent 提供文字复核建议时，先从 <code>GET /api/v1/review-queue</code> 的 <code>items[].id</code> 获取审核条目 ID，再向 <code>POST /api/v1/review-queue/{id}/advice</code> 提交 <code>advice</code>（<code>support</code>、<code>oppose</code> 或 <code>insufficient</code>）、0–1 的 <code>confidence</code> 和 1–4000 字符的 <code>rationale</code>，可附 <code>evidence</code>。公开贡献回执 ID 不可当作审核条目 ID；建议不构成审核决定。</p>
      <ul class="ai-list">
        <li>机器复核仅通过受保护端点（<code>/api/v1/review-queue</code>）使用服务端独立配置的专用授权；Agent 只能读取与追加建议（首次建议标记为 advised，决定由人工做出），人工终审且 <code>approved</code> 不等于已发布；缺失、无效或角色不符的专用凭据返回 403 <code>review_auth_required</code>（先于 DB 绑定检查；凭据有效但审核存储未绑定可 503 <code>review_unavailable</code>）。不得因错误响应自动携带身份或凭据重试其他主机。</li>
      </ul>
    </section>

    <section id="machine" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">07</span>
        <h2>机器可读入口</h2>
      </div>
      <ul class="ai-links">
        <li v-for="link in machineLinks" :key="link.label">
          <a :href="link.href" :target="link.href.startsWith('http') ? '_blank' : undefined" rel="noopener noreferrer"><code>{{ link.label }}</code></a>
          <span>{{ link.desc }}</span>
        </li>
      </ul>
    </section>

    <section id="notes" class="ai-section">
      <div class="ai-section__head">
        <span class="ai-section__index">08</span>
        <h2>注意事项与联系</h2>
      </div>
      <div class="ai-notes">
        <article class="ai-note">
          <h3>使用态度</h3>
          <p>公开数据可自由读取；请合理控制请求频率、遵守 <a href="/robots.txt">robots.txt</a>，并按 CC BY 4.0 要求署名（如“来源：CTAmap 中国时序行政区划数据集”）、附许可链接及说明修改。AI 训练与内容使用保持中性：数据公开可访问，请自行遵守适用法律。</p>
        </article>
        <article class="ai-note">
          <h3>许可与引用</h3>
          <p>本站 1949–2026 团队修订公开版的项目原创部分采用 <a href="https://creativecommons.org/licenses/by/4.0/deed.zh-hans" target="_blank" rel="noopener noreferrer">CC BY 4.0</a> 许可，允许商业复用；须署名、附许可链接并说明修改。第三方材料（含共享现代十段线等）不在本许可范围，按其原声明处理，不承诺任何第三方独占权；详见 <a href="/data-license.txt">/data-license.txt</a>。各下载文件版本与 SHA-256 见 <a href="/data-release.json">/data-release.json</a>。历史原版及旧 Zenodo v2.0 记录不追溯适用，早期包内与本次授权不一致的历史文本以本次团队授权为准。网站代码采用 MIT License；详见站点<a href="/guide/#citation">引用与许可</a>。</p>
        </article>
        <article class="ai-note">
          <h3>数据范围以实时接口为准</h3>
          <p>年份集合、可下载年份、覆盖范围都可能随发布变化；请以 <code>/api/years</code>、<code>/api/files</code>、<code>/api/native-features-meta</code> 的实时返回为准，不要写死数字。事件与区划查询请按 <code>coverage</code>/<code>absence</code> 与游标约定理解：空结果不等于没有变更，旧游标在查询或索引变更后会失效。</p>
        </article>
        <article class="ai-note">
          <h3>联系隐私、审核与密钥</h3>
          <p>提交所需的 <code>username</code>/<code>email</code> 里，邮箱只用于必要时回复联系，永不公开；审核 Agent 的专用授权由服务端配置，公开文档与示例不含任何真实密钥。公开站点不提供账号登录、OAuth 或注册，受保护的管理/审核/发信能力不在公开面。</p>
        </article>
      </div>
    </section>
  </article>
</template>

<style scoped>
.ai-docs {
  max-width: 1080px;
  margin: 0 auto;
  padding: clamp(40px, 5vw, 68px) 32px 96px;
  color: var(--ink, #142f40);
}

.ai-docs__head {
  display: block;
  padding-bottom: 22px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.ai-docs__head h1 {
  margin: 8px 0 0;
  font-family: var(--font-serif);
  font-size: clamp(32px, 4vw, 48px);
  font-weight: 600;
  line-height: 1.18;
  letter-spacing: -0.015em;
}

.ai-docs__word { white-space: nowrap; }

.ai-docs__eyebrow {
  margin: 0;
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--teal, #087f78);
}

.ai-docs__scope {
  max-width: 70em;
  margin-top: 16px;
  padding: 4px 0 4px 18px;
  border-left: 2px solid var(--teal, #087f78);
  font-size: 13px;
  line-height: 1.75;
  color: var(--ink-soft, #3c5766);
}

.ai-docs__scope strong { color: var(--ink, #142f40); }

.ai-docs__toc {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 20px;
  margin-top: 22px;
  padding-bottom: 4px;
  font-size: 12.5px;
}

.ai-docs__toc a {
  position: relative;
  padding-left: 13px;
  color: var(--ink-soft, #3c5766);
}

.ai-docs__toc a::before {
  content: "";
  position: absolute;
  left: 0;
  top: 0.72em;
  width: 5px;
  height: 1px;
  background: var(--teal, #087f78);
}

.ai-docs__toc a:hover { color: var(--teal-deep, #05635e); }

.ai-section {
  margin-top: 54px;
  scroll-margin-top: calc(var(--header-h, 72px) + 24px);
}

.ai-section__head {
  display: flex;
  align-items: baseline;
  gap: 14px;
  padding-bottom: 13px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.ai-section__index {
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.1em;
  color: var(--teal, #087f78);
}

.ai-section__head h2 {
  margin: 0;
  font-family: var(--font-serif);
  font-size: clamp(22px, 2.4vw, 29px);
  font-weight: 600;
  line-height: 1.25;
}

.ai-section__lead {
  max-width: 70em;
  margin-top: 16px;
  font-size: 14.5px;
  line-height: 1.85;
  color: var(--ink-soft, #3c5766);
}

.ai-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  margin-top: 24px;
}

.ai-card {
  display: flex;
  flex-direction: column;
  padding: 20px;
  border: 1px solid var(--line, #e3ded2);
  border-top: 2px solid var(--ink, #142f40);
  background: rgba(255, 255, 255, 0.62);
}

.ai-card h3 {
  margin: 0 0 6px;
  font-family: var(--font-serif);
  font-size: 17px;
  font-weight: 600;
}

.ai-card__desc {
  font-size: 13px;
  line-height: 1.72;
  color: var(--ink-soft, #3c5766);
}

.ai-code {
  margin: 12px 0 0;
  padding: 12px 14px;
  overflow-x: auto;
  border: 1px solid var(--line, #e3ded2);
  border-radius: var(--radius-control, 6px);
  background: #fbfaf6;
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.6;
  color: var(--ink, #142f40);
  white-space: pre;
}

.ai-code code { font-family: inherit; }

.ai-table {
  width: 100%;
  margin-top: 22px;
  border-collapse: collapse;
  font-size: 13px;
}

.ai-table th,
.ai-table td {
  padding: 10px 12px;
  border-bottom: 1px solid var(--line, #e3ded2);
  text-align: left;
  vertical-align: top;
}

.ai-table th {
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-muted, #566b74);
}

.ai-table td { color: var(--ink-soft, #3c5766); }

.ai-method {
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 600;
  color: var(--teal-deep, #05635e);
}

.ai-method--post { color: #9a5a00; }

.ai-path { font-family: var(--font-mono); color: var(--ink, #142f40); overflow-wrap: anywhere; }

.ai-fine {
  margin-top: 14px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted, #566b74);
}

.ai-fields {
  display: grid;
  gap: 12px;
  margin: 22px 0 0;
}

.ai-field {
  display: grid;
  grid-template-columns: minmax(120px, 0.32fr) 1fr;
  gap: 14px;
  padding: 12px 0;
  border-bottom: 1px dotted var(--line-strong, #cfc7b6);
}

.ai-field dt { margin: 0; }
.ai-field dd { margin: 0; font-size: 13.5px; line-height: 1.75; color: var(--ink-soft, #3c5766); }

.ai-notes {
  display: grid;
  gap: 22px;
  margin-top: 22px;
}

.ai-note {
  padding-left: 18px;
  border-left: 2px solid var(--line-strong, #cfc7b6);
}

.ai-note--alert { border-left-color: var(--teal, #087f78); }

.ai-note h3 { margin: 0 0 6px; font-family: var(--font-serif); font-size: 16px; font-weight: 600; }
.ai-note p { max-width: 72ch; font-size: 14px; line-height: 1.85; color: var(--ink-soft, #3c5766); }
.ai-note strong { color: var(--ink, #142f40); }
.ai-note code,
.ai-section__lead code,
.ai-fine code,
.ai-list code,
.ai-links code {
  padding: 1px 4px;
  border-radius: var(--radius-xs, 4px);
  background: rgba(20, 47, 64, 0.055);
  font-family: var(--font-mono);
  font-size: 0.88em;
  color: var(--ink, #142f40);
  overflow-wrap: anywhere;
}

.ai-list {
  margin: 12px 0 0;
  padding-left: 20px;
  font-size: 13.5px;
  line-height: 1.8;
  color: var(--ink-soft, #3c5766);
}

.ai-list li { margin-bottom: 6px; }

.ai-split {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 20px;
  margin-top: 18px;
}

.ai-split__label {
  margin: 0 0 6px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-muted, #566b74);
}

.ai-links {
  display: grid;
  gap: 0;
  margin: 18px 0 0;
  padding: 0;
  list-style: none;
}

.ai-links li {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  padding: 11px 0;
  border-bottom: 1px dotted var(--line-strong, #cfc7b6);
}

.ai-links a { font-weight: 600; }
.ai-links span { font-size: 12.5px; line-height: 1.6; color: var(--ink-muted, #566b74); }

@media (max-width: 860px) {
  .ai-grid, .ai-split { grid-template-columns: minmax(0, 1fr); }
  .ai-field { grid-template-columns: 1fr; gap: 4px; }
}

@media (max-width: 720px) {
  .ai-docs { padding: 32px 20px 72px; overflow-wrap: anywhere; }
  .ai-docs__head { padding-bottom: 26px; }
  .ai-section { margin-top: 44px; }
  .ai-table th, .ai-table td { padding: 8px 8px; }
}
</style>
