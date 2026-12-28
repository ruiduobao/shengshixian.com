<script setup>
/*
 * 资料目录与使用说明。
 * 原站文档链接沿用旧站已收录的相对路径（/pages/...、/en/pages/...、/crowd/）。
 */

const annualDocs = [
  { year: 2000, path: '/pages/30e9e2/' },
  { year: 2001, path: '/pages/5d13a5/' },
  { year: 2002, path: '/pages/6285cb/' },
  { year: 2003, path: '/pages/94a446/' },
  { year: 2004, path: '/pages/493b84/' },
  { year: 2005, path: '/pages/98f802/' },
  { year: 2006, path: '/pages/a26dc6/' },
  { year: 2007, path: '/pages/4c1d93/' },
  { year: 2008, path: '/pages/d82398/' },
  { year: 2009, path: '/pages/e4f303/' },
  { year: 2010, path: '/pages/524fe0/' },
  { year: 2011, path: '/pages/169026/' },
  { year: 2012, path: '/pages/3ff02f/' },
  { year: 2013, path: '/pages/65763c/' },
  { year: 2014, path: '/pages/2013shengshixian/' },
  { year: 2015, path: '/pages/2015shengshixian/' },
  { year: 2016, path: '/pages/2016shengshixian/' },
  { year: 2017, path: '/pages/2017shengshixian/' },
  { year: 2018, path: '/pages/2018shengshixian/' },
  { year: 2019, path: '/pages/2019shengshixian/' },
  { year: 2020, path: '/pages/b8a988/' },
  { year: 2021, path: '/pages/2021/' },
  { year: 2022, path: '/pages/457d85/' },
  { year: 2023, path: '/pages/d6884f/' },
  { year: 2024, path: '/pages/6c83ae/' }
]
</script>

<template>
  <article class="guide">
    <header class="guide-head">
      <h1>资料目录与使用说明</h1>
      <aside class="scope-note" aria-label="使用范围说明">
        <p>本站年度数据统一为 CTAmap 团队修订公开版（1949–2026），为团队修订后的原始精度成果，几何保留原始顶点，不提供简化版；地图年份以页面目录为准，可下载年份与范围以页面实际提供范围为准，空范围不提供下载兜底。项目原创部分采用 <a href="https://creativecommons.org/licenses/by/4.0/deed.zh-hans" target="_blank" rel="noopener noreferrer">CC BY 4.0</a> 许可（允许商业复用，须署名并注明修改；第三方材料除外），详见<a href="#citation">引用与许可</a>。使用前请核对<a href="#notes">数据说明</a>与<a href="#citation">引用许可</a>。</p>
      </aside>
    </header>

    <nav class="toc" aria-label="页内目录">
      <a href="#start">快速开始</a>
      <a href="#catalog">资料目录</a>
      <a href="#notes">使用说明</a>
      <a href="#citation">引用与许可</a>
      <a href="#feedback">旧站反馈</a>
    </nav>

    <section id="start" class="section">
      <div class="section__head">
        <span class="section__index">01</span>
        <h2>快速开始</h2>
      </div>

      <ol class="steps">
        <li class="step">
          <h3>下载一个地区</h3>
          <p>在地图上选中地区，点“下载”并选择格式。</p>
          <a href="/atlas/">打开地图 →</a>
        </li>
        <li class="step">
          <h3>下载一整年</h3>
          <p>选择年份，一次下载省、市、县三层数据。</p>
          <a href="/download/">选择年份 →</a>
        </li>
        <li class="step">
          <h3>查历年变更</h3>
          <p>输入地名，查看前后边界与依据。</p>
          <a href="/changes/">查变更 →</a>
        </li>
      </ol>
    </section>

    <section id="catalog" class="section">
      <div class="section__head">
        <span class="section__index">02</span>
        <h2>资料目录</h2>
      </div>
      <div class="catalog">
        <section class="catalog-group" aria-labelledby="catalog-site">
          <h3 id="catalog-site">站内入口</h3>
          <ul class="doc-list">
            <li>
              <a href="/download/">数据下载</a>
              <span>按年或批量下载。</span>
            </li>
            <li>
              <a href="/atlas/">年度地图</a>
              <span>按年份查看行政区划空间数据。</span>
            </li>
            <li>
              <a href="/years/1949/">年度资料详情</a>
              <span>以 1949 年为例。</span>
            </li>
          </ul>
        </section>

        <section class="catalog-group" aria-labelledby="catalog-docs">
          <h3 id="catalog-docs">旧站历史文档</h3>
          <ul class="doc-list">
            <li>
              <a href="/pages/d35ae5/" target="_blank" rel="noopener noreferrer">旧站历史文档：数据下载（v2.0）</a>
              <span>原站公开下载页历史存档，含 v2.0 说明、逐年下载与引用。</span>
            </li>
            <li>
              <a href="/pages/9f2c41/" target="_blank" rel="noopener noreferrer">旧站历史文档：CTAmap 2.0 更新内容</a>
              <span>旧站历史文档记录的版本变化、重建框架、快照约定与坐标系；不代表本站现行公开版本范围。</span>
            </li>
            <li>
              <a href="/pages/b4a164/" target="_blank" rel="noopener noreferrer">更新日志</a>
              <span>版本沿革与修订记录。</span>
            </li>
            <li>
              <a href="/pages/486c47/" target="_blank" rel="noopener noreferrer">数据处理代码</a>
              <span>数据生产流程与代码说明。</span>
            </li>
            <li>
              <a href="/pages/457d85212/" target="_blank" rel="noopener noreferrer">CTAmap 1.12</a>
              <span>1.12 版本更新与网站留言问题修正。</span>
            </li>
            <li>
              <a href="/pages/2014shengshixian/" target="_blank" rel="noopener noreferrer">CTAmap 1.11</a>
              <span>1.11 版本说明与问题回复（旧站反馈原文来源）。</span>
            </li>
            <li>
              <a href="/pages/b3b70f/" target="_blank" rel="noopener noreferrer">CTAmap 1.2</a>
              <span>早期版本结构与调整说明。</span>
            </li>
            <li>
              <a href="/en/pages/d35ae5/" target="_blank" rel="noopener noreferrer">English · Data Download</a>
              <span>英文版数据下载说明。</span>
            </li>
          </ul>
        </section>
      </div>

      <section class="year-block" aria-labelledby="catalog-years">
        <div class="year-block__head">
          <h3 id="catalog-years">年度资料 · 1949–2026（附旧站历史文档存档）</h3>
          <p>本站年度资料范围为 1949–2026，统一采用 CTAmap 团队修订公开版，详情入口按 <code>/years/YYYY/</code> 提供（如 <a href="/years/1949/">1949 年</a>、<a href="/years/2026/">2026 年</a>），地图可选年份以页面目录为准，下载可选年份与范围以页面实际提供范围为准，空范围不回退默认年份。下列年份链接仅为旧站历史年度文档存档，不属于本站公开版本范围。</p>
        </div>
        <ul class="year-links">
          <li v-for="doc in annualDocs" :key="doc.year">
            <a
              :href="doc.path"
              :title="`${doc.year} 年初省市县数据`"
              target="_blank"
              rel="noopener noreferrer"
            >{{ doc.year }}</a>
          </li>
        </ul>
      </section>

      <section class="catalog-group catalog-group--wide" aria-labelledby="catalog-archive">
        <h3 id="catalog-archive">存档与外部入口</h3>
        <ul class="doc-list doc-list--rows">
          <li>
            <a
              href="https://doi.org/10.5281/zenodo.22179207"
              target="_blank"
              rel="noopener noreferrer"
            >Zenodo 存档 · DOI 10.5281/zenodo.22179207</a>
            <span>Zenodo 历史出版记录 v2.0（2000–2026）存档与许可页；仅对应旧出版范围，不替代本站现行 CTAmap 团队修订公开版（1949–2026），本次许可不追溯适用。</span>
          </li>
          <li>
            <a href="/crowd/" target="_blank" rel="noopener noreferrer">众包工作台</a>
            <span>旧站审改与提案入口。</span>
          </li>
          <li>
            <a
              href="https://map.ruiduobao.com/"
              target="_blank"
              rel="noopener noreferrer"
            >五级数据查询与下载（map.ruiduobao.com）</a>
            <span>数据可视化与查询站点。</span>
          </li>
          <li>
            <a
              href="https://github.com/ruiduobao/shengshixian.com"
              target="_blank"
              rel="noopener noreferrer"
            >GitHub · ruiduobao/shengshixian.com</a>
            <span>旧站与数据说明源码。</span>
          </li>
        </ul>
      </section>
    </section>

    <section id="notes" class="section">
      <div class="section__head">
        <span class="section__index">03</span>
        <h2>使用说明</h2>
      </div>

      <div class="notes">
        <article class="note">
          <h3>年度四格式与区域导出</h3>
          <p>年度整包提供 GeoPackage、Shapefile、KML、GeoJSON，均含省、市、县三级；GeoPackage 为单文件，其余格式为 ZIP 包。同一年请使用同一版本的图层。</p>
          <p>单区域可导出 JPG、SVG、GeoJSON、SHP（ZIP）或 KML。</p>
        </article>

        <article class="note">
          <h3>对照与变更查询</h3>
          <p><a href="/compare/">双年对照</a>可选择年份和地区，比较边界并导出选中要素；<a href="/changes/">区划变更</a>可按地名查询变更及依据。年度差异与已采纳的协作修订分开记录。</p>
        </article>

        <article class="note">
          <h3>共边与分割（协作修订）</h3>
          <p>在<a href="/edit/">协作修订</a>中选择区域并编辑边界点。已确认的共享节点调整会同步相邻区域，并进行拓扑校验；外缘或未确认的共边不可自由拖动，需先核实边界及邻区。</p>
          <p>分割时选中区域，绘制至少两点的分割线，填写新区域名称（代码选填）后执行。修改以提案提交，等待审核。</p>
        </article>

        <article class="note">
          <h3>独立审核（修订审核）</h3>
          <p>提案由其他具备权限的成员在<a href="/review/">修订审核</a>页复核，不能自审。审核时查看新旧几何和变更依据，可通过、驳回或回退；驳回须填写理由。</p>
        </article>

        <article class="note">
          <h3>快照口径与 1949 年例外</h3>
          <p>
            年份 Y 的图层通常代表 Y 年 1 月 1 日 00:00 的状态（即 Y−1 年末）；2026 年图层即 2025 年
            12 月 31 日状态。
          </p>
          <p>
            但 <strong>1949 年是观察例外</strong>：建国初期分区名义快照，日期分区仍待核，不应按统一元旦口径使用，也不宜与其他年份直接比较。
          </p>
        </article>

        <article id="early-data" class="note note--alert">
          <h3>早期原生县面与网站分级参考层</h3>
          <p>
            <strong>1949 原生县面存在严重错位，不要将原生导出当作可用位置图层。</strong>
            早期位置请使用配套的分级参考数据包（例如 1958 年参考包）；逐年数据使用原精度年度包。本站公开版本统一为 CTAmap 团队修订公开版（1949–2026）。
          </p>
          <p>
            网站的分级参考层经位置分级与筛选，用于展示与定位；原生导出层保留原始记录，可能含错位、空几何与未复核属性。原生记录数与名录匹配数都不是行政单位统计。
          </p>
          <p>
            1949–1979 年旧层属参考级，仍待逐界证实；早期同年强参照可能与伯克利同源，不能当作独立史证或认证结论。辅助点图层也非当年实测点，使用时须查看点类型、证据类型、来源年份与借用年限。
          </p>
        </article>

        <article class="note">
          <h3>坐标与边界限制</h3>
          <p>
            全部图层为 WGS 84 地理坐标（EPSG:4326），GCJ-02 加偏已反解去除。边界为研究性重建，不是法定勘界成果，不得用于行政裁决、权属认定或官方边界主张。
          </p>
          <p>
            早期图层与部分年份可能存在位置错位、拓扑错误或属性误差；少量空几何按原样保留，不以空面或零面积面替代。使用前请在目标区域叠加核对，并在成果中说明所用版本与不确定性。
          </p>
        </article>
      </div>
    </section>

    <section id="citation" class="section">
      <div class="section__head">
        <span class="section__index">04</span>
        <h2>引用与许可</h2>
      </div>

      <p class="section__lead">
        本站现行公开版本统一为 CTAmap 团队修订公开版（1949–2026），所有年份采用同一公开版本口径，地图年份以页面目录为准，下载年份以页面实际提供范围为准，空范围无兜底。本版项目原创部分采用 <a href="https://creativecommons.org/licenses/by/4.0/deed.zh-hans" target="_blank" rel="noopener noreferrer">CC BY 4.0</a> 许可，允许复制、分发、修改与商业复用；须署名、附许可链接并说明修改。第三方材料（含共享现代十段线等）不在本许可范围，按其原声明处理。中文纯文本许可见 <a href="/data-license.txt">/data-license.txt</a>。Zenodo 另行保留历史出版记录 v2.0（2000–2026）；该历史记录及其 CC BY 4.0 仅适用于旧记录覆盖内容，不替代本站现行版本，本次许可不追溯适用。
      </p>

      <p class="link-line">
        旧站历史入口：<a href="/pages/d35ae5/" target="_blank" rel="noopener noreferrer">/pages/d35ae5/</a>
        <span aria-hidden="true">·</span>
        历史出版记录 DOI：<a
          href="https://doi.org/10.5281/zenodo.22179207"
          target="_blank"
          rel="noopener noreferrer"
        >https://doi.org/10.5281/zenodo.22179207</a>
      </p>

      <h3 class="subhead">建议引用</h3>
      <p class="section__lead">首项为本站现行 CTAmap 团队修订公开版（1949–2026）引用信息（当前团队版尚无独立公开 DOI，许可为 CC BY 4.0）；其后为 Zenodo 历史出版记录 v2.0（2000–2026）原文引用，未作改写，仅对应旧记录覆盖范围，不替代现行团队版。</p>
      <ol class="cite-list">
        <li>
          CTAmap 项目组. CTAmap 中国时序行政区划数据集（1949–2026 团队修订原始精度版）[数据].
          项目主页：<a href="https://www.shengshixian.com/" target="_blank" rel="noopener noreferrer">https://www.shengshixian.com/</a>；
          项目原创部分许可：CC BY 4.0（<a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener noreferrer">https://creativecommons.org/licenses/by/4.0/</a>；中文说明与第三方例外见 <a href="/data-license.txt">/data-license.txt</a>）；
          网站代码仓库（MIT License）：<a href="https://github.com/ruiduobao/shengshixian.com" target="_blank" rel="noopener noreferrer">https://github.com/ruiduobao/shengshixian.com</a>。
        </li>
        <li>
          Cheng, R., Xiao, C., Wang, Y. &amp; Hu, Y. (2026). CTAmap: A continuous vector dataset of Chinese
          administrative divisions from 2000 to 2026 (v2) [Data set]. Zenodo.
          <a
            href="https://doi.org/10.5281/zenodo.22179207"
            target="_blank"
            rel="noopener noreferrer"
          >https://doi.org/10.5281/zenodo.22179207</a>
        </li>
        <li>
          Rui C, Zhang H, Chen B. China temporal administrative map: a multitemporal database for Chinese
          historical administrative divisions (2009–2023)[C]//Third International Conference on Environmental
          Remote Sensing and Geographic Information Technology (ERSGIT 2024). SPIE, 2025, 13565: 497-507.
          <a
            href="https://doi.org/10.1117/12.3059430"
            target="_blank"
            rel="noopener noreferrer"
          >https://doi.org/10.1117/12.3059430</a>
        </li>
      </ol>

      <div class="license-box">
        <p class="license-box__label">许可提示</p>
        <p>
          本站 1949–2026 团队修订公开版的项目原创部分采用 <a href="https://creativecommons.org/licenses/by/4.0/deed.zh-hans" target="_blank" rel="noopener noreferrer">CC BY 4.0</a> 许可：允许复制、分发、修改与商业复用；须保留署名、附许可链接并说明所作修改。第三方材料（含共享现代十段线等）不在本许可范围，按其原声明处理，不承诺任何第三方独占权；详见 <a href="/data-license.txt">/data-license.txt</a>（各下载文件版本与 SHA-256 以 <a href="/data-release.json">/data-release.json</a> 为准）。早期包内“研究预览/仅限下载”等历史文本与本次团队授权冲突的，以本次团队授权为准，历史原版及旧 Zenodo 记录不追溯。网站代码采用 MIT License，不适用于数据。数据为研究参考，不替代法定界线或行政区划文件。
        </p>
      </div>
    </section>

    <section id="feedback" class="section">
      <div class="section__head">
        <span class="section__index">05</span>
        <h2>旧站读者反馈（原文照录）</h2>
      </div>
      <p class="section__lead">
        以下为旧站公开问答原文照录，保留原始措辞、标点与称谓，未作改写或删节。
      </p>

      <div class="feedback">
        <blockquote>
          <p>（1）有网友反馈某些地区没有行政区划数据。</p>
          <p>答：呼中区、新林区隶属于国家林业局大兴安岭林业集团公司林业局，属于政企合一体制，并无正式进入民政部的行政区划。该数据是基于民政部的区划进行更新，大部分林场、农场、开发区、高新区、管委会、工业园、产业园、管理区等这些区域其实都不在民政部的行政区划里，属于非正式行政区划，不纳入考虑范围，未来亦不会更新。如果在未来某些地区划归为正式的民政部行政区划，我会更新到数据中。</p>
        </blockquote>
        <blockquote>
          <p>（2）网友希望提供一些村级数据</p>
          <p>答：我手里面有少数几个省份的村级数据，但考虑到这个层级的数据涉及涉密，我不会分享。</p>
        </blockquote>
      </div>
      <p class="feedback__source">
        来源：<a href="/pages/2014shengshixian/" target="_blank" rel="noopener noreferrer">CTAmap 1.11 版本页</a>（原文照录）。
        以上为历史问答，不代表当前范围或许可；当前公开版本以本站说明为准，历史出版记录见 v2.0 与原站说明。
      </p>
    </section>
  </article>
</template>

<style scoped>
/* 页面根：作为容器查询的查询容器（现代浏览器）。
   不支持 container-type 的旧浏览器会忽略这两个属性，
   响应式回退到本文件末尾 @supports not 内的视口媒体查询。 */
.guide {
  max-width: 1080px;
  margin: 0 auto;
  /* 流式内边距：窄屏平滑收窄，不再依赖 720px 断点跳变；
     桌面端取值与旧固定值一致（上 68 / 左右 32 / 下 96）。 */
  padding: clamp(32px, 5vw, 68px) clamp(20px, 4vw, 32px) clamp(72px, 8vw, 96px);
  color: var(--color-text);
  container-type: inline-size;
  container-name: guide;
}

.guide-head {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(250px, 0.7fr);
  gap: 48px;
  align-items: end;
  padding-bottom: 32px;
  border-bottom: 1px solid var(--color-border);
}

.guide-head h1 {
  margin: 0;
  font-family: var(--font-serif);
  font-size: clamp(34px, 4.2vw, 52px);
  font-weight: 600;
  line-height: 1.16;
  letter-spacing: -0.015em;
  text-wrap: balance;
}

.scope-note {
  padding: 4px 0 4px 18px;
  border-left: 2px solid var(--color-accent);
  font-size: 13px;
  line-height: 1.75;
  color: var(--color-text-secondary);
}

.scope-note a {
  display: inline-block;
}

.toc {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 20px;
  margin-top: 22px;
  padding-bottom: 4px;
  font-size: 12.5px;
}

.toc a {
  position: relative;
  padding-left: 13px;
  color: var(--color-text-secondary);
  text-underline-offset: 0.18em;
}

.toc a::before {
  content: "";
  position: absolute;
  left: 0;
  top: 0.72em;
  width: 5px;
  height: 1px;
  background: var(--color-accent);
}

.toc a:hover {
  color: var(--color-accent-strong);
}

.section {
  margin-top: 54px;
  scroll-margin-top: calc(var(--header-h) + var(--space-6));
}

/* 锚点目标统一预留吸顶页头高度（#notes/#citation 为 .section；
   #early-data 是 note--alert，单独补一条）。 */
.note--alert {
  scroll-margin-top: calc(var(--header-h) + var(--space-6));
}

.section__head {
  display: flex;
  align-items: baseline;
  gap: 14px;
  padding-bottom: 13px;
  border-bottom: 1px solid var(--color-border);
}

.section__index {
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.1em;
  /* 小号编号用加深一档的强调色，保证 ≥4.5:1（--color-accent 仅 4.62 且用于装饰/大字号）。 */
  color: var(--color-accent-strong);
}

.section__head h2 {
  margin: 0;
  font-family: var(--font-serif);
  font-size: clamp(24px, 2.6vw, 31px);
  font-weight: 600;
  line-height: 1.25;
  text-wrap: balance;
}

.section__lead {
  max-width: 66em;
  margin-top: 17px;
  font-size: 14.5px;
  line-height: 1.85;
  color: var(--color-text-secondary);
}

.steps {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-4);
  margin: var(--space-6) 0 0;
  padding: 0;
  list-style: none;
}

.step {
  display: flex;
  flex-direction: column;
  padding: 21px 21px 23px;
  border: 1px solid var(--color-border);
  border-top: 2px solid var(--color-text);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
}

.step h3 {
  margin: 11px 0 7px;
  font-family: var(--font-serif);
  font-size: 18px;
  font-weight: 600;
  text-wrap: balance;
}

.step p {
  flex: 1;
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--color-text-secondary);
}

.step a {
  margin-top: 13px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--color-accent-strong);
  text-underline-offset: 0.18em;
}

.catalog {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 30px 44px;
  margin-top: 26px;
}

.catalog-group h3,
.year-block h3 {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 17px;
  font-weight: 600;
  line-height: 1.4;
  text-wrap: balance;
}

.catalog-group > h3 {
  padding-bottom: 8px;
  border-bottom: 1px solid var(--color-border-strong);
}

.doc-list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.doc-list li {
  display: flex;
  flex-direction: column;
  padding: 11px 0;
  border-bottom: 1px dotted var(--color-border-strong);
}

.doc-list a {
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--color-text);
  text-underline-offset: 0.18em;
}

.doc-list a:hover {
  color: var(--color-accent-strong);
  text-decoration: underline;
  text-decoration-color: currentColor;
}

.doc-list a:focus-visible {
  text-decoration: underline;
  text-decoration-color: currentColor;
}

.doc-list span {
  margin-top: 2px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--color-text-muted);
}

.year-block {
  margin-top: 32px;
}

.year-block__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px 22px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--color-border-strong);
}

.year-block__head p {
  font-size: 12px;
  line-height: 1.7;
  color: var(--color-text-muted);
}

.year-links {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(64px, 1fr));
  gap: 6px;
  margin: 12px 0 0;
  padding: 0;
  list-style: none;
}

.year-links a {
  display: block;
  padding: 7px 4px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-control);
  background: var(--color-surface-raised);
  color: var(--color-text-secondary);
  font-size: 12.5px;
  line-height: 1.4;
  text-align: center;
  font-variant-numeric: tabular-nums;
  text-decoration: none;
  transition:
    border-color var(--duration-base) var(--ease-standard),
    background-color var(--duration-base) var(--ease-standard),
    color var(--duration-base) var(--ease-standard);
}

.year-links a:hover {
  border-color: var(--color-accent);
  background: var(--color-surface-raised);
  color: var(--color-accent-strong);
}

/* 键盘聚焦：在全局 focus-visible 轮廓之外，再给年份格一点底色反馈，
   轮廓本身由 base.css 统一提供（2px 青绿 + 2px 偏移），这里不重复画环。 */
.year-links a:focus-visible {
  background: var(--color-accent-wash);
  border-color: var(--color-accent-strong);
}

.catalog-group--wide {
  margin-top: 30px;
}

.doc-list--rows {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  column-gap: 32px;
}

.notes {
  display: grid;
  gap: var(--space-6);
  margin-top: var(--space-6);
}

.note {
  padding-left: 18px;
  border-left: 2px solid var(--color-border-strong);
}

/* 早期数据警示块：除左边框外再加一层极浅青绿底，
   不只依赖颜色——标题与正文本身已含“严重错位/不要”等文字警示。 */
.note--alert {
  border-left-color: var(--color-accent);
  background: var(--color-accent-wash);
  border-radius: 0 var(--radius-md) var(--radius-md) 0;
  padding: 14px 18px 14px 18px;
}

.note h3 {
  margin: 0 0 7px;
  font-family: var(--font-serif);
  font-size: 17px;
  font-weight: 600;
  text-wrap: balance;
}

.note p {
  max-width: 72ch;
  font-size: 14.5px;
  line-height: 1.88;
  color: var(--color-text-secondary);
}

.note p + p {
  margin-top: 8px;
}

.note a {
  text-underline-offset: 0.18em;
}

.note strong {
  color: var(--color-text);
  font-weight: 600;
}

.note code {
  padding: 1px 4px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-xs);
  background: var(--color-ink-wash);
  font-family: var(--font-mono);
  font-size: 0.88em;
  color: var(--color-text);
  overflow-wrap: anywhere;
}

.link-line {
  margin-top: 14px;
  font-size: 13px;
  line-height: 1.8;
  color: var(--color-text-secondary);
}

.link-line a {
  overflow-wrap: anywhere;
  text-underline-offset: 0.18em;
}

.link-line span {
  margin: 0 6px;
  /* 装饰性分隔点（aria-hidden），沿用旧版浅边线色，不参与文本对比。 */
  color: var(--color-border-strong);
}

.subhead {
  margin: 28px 0 0;
  font-family: var(--font-serif);
  font-size: 16px;
  font-weight: 600;
  text-wrap: balance;
}

.cite-list {
  margin: 10px 0 0;
  padding-left: 20px;
  font-size: 13.5px;
  line-height: 1.8;
  color: var(--color-text-secondary);
}

.cite-list li {
  margin-bottom: 9px;
  padding-left: 4px;
  overflow-wrap: anywhere;
}

.cite-list li::marker {
  color: var(--color-accent-strong);
}

.cite-list a {
  overflow-wrap: anywhere;
  text-underline-offset: 0.18em;
}

.license-box {
  margin-top: 22px;
  padding: 17px 20px;
  border: 1px solid var(--color-border);
  border-left: 3px solid var(--color-accent-strong);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
}

.license-box__label {
  margin-bottom: 5px;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.16em;
  color: var(--color-text-muted);
}

.license-box p:last-child {
  max-width: 72ch;
  font-size: 13px;
  line-height: 1.8;
  color: var(--color-text-secondary);
}

.feedback {
  margin-top: 20px;
}

.feedback blockquote {
  margin: 0 0 14px;
  padding: 15px 18px;
  border-left: 3px solid var(--color-accent);
  border-radius: 0 var(--radius-md) var(--radius-md) 0;
  background: var(--color-accent-wash);
}

.feedback p {
  max-width: 74ch;
  font-size: 13.5px;
  line-height: 1.85;
  color: var(--color-text-secondary);
}

.feedback p + p {
  margin-top: 7px;
}

.feedback__source {
  max-width: 74ch;
  margin-top: 12px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--color-text-muted);
}

.feedback__source a {
  text-underline-offset: 0.18em;
}

/* 正文行内链接（段落 / 范围说明 / 引用 / 来源中的 <a>）默认加下划线，
   不仅靠颜色区分链接与正文（WCAG 1.4.1）。导航目录、步骤卡片、文档链接列表、
   年份格等自成区块的链接组不在此列——它们另有布局、字重、底色或箭头示能。
   下划线与链接文字同用加深强调色（--color-accent-strong，纸面约 6.75:1）。 */
.scope-note a,
.year-block__head p a,
.note p a,
.link-line a,
.cite-list a,
.feedback__source a {
  text-decoration: underline;
  text-decoration-color: var(--color-accent-strong);
  text-underline-offset: 0.18em;
}

.scope-note a:hover,
.year-block__head p a:hover,
.note p a:hover,
.link-line a:hover,
.cite-list a:hover,
.feedback__source a:hover {
  color: var(--color-accent-strong);
  text-decoration-color: currentColor;
}

/* ---------- 现代 CSS 增强（带旧浏览器回退） ---------- */

/* :has() 渐进增强：文档列表行在其链接被悬停或键盘聚焦时，整行泛起浅青绿底，
   把“链接 + 说明文字”在视觉上归为一组，并强化键盘焦点的上下文。
   不支持 :has() 的浏览器整条规则被忽略——链接变色与全局 focus-visible
   轮廓仍然生效（即旧体验），不影响任何布局、内容与文本。 */
.doc-list li:has(a:hover),
.doc-list li:has(a:focus-visible) {
  /* 只改底色，不动 padding/边框/尺寸，保证悬停与键盘聚焦时零布局位移。 */
  background: var(--color-accent-wash);
}

/* 容器查询：组件/区块按页面根容器宽度自适应，而非视口宽度。
   支持 container queries 的现代浏览器走这里；不支持时由文件末尾
   @supports not 内的等价视口媒体查询兜底（规则与旧版一致）。 */
@container guide (max-width: 860px) {
  .guide-head {
    grid-template-columns: 1fr;
    gap: 26px;
    align-items: start;
  }

  .steps {
    grid-template-columns: 1fr;
  }

  .catalog {
    grid-template-columns: 1fr;
    gap: 30px;
  }

  .doc-list--rows {
    grid-template-columns: 1fr;
  }
}

@container guide (max-width: 720px) {
  .guide-head {
    padding-bottom: 26px;
  }

  .section {
    margin-top: 44px;
  }

  .year-links {
    grid-template-columns: repeat(auto-fill, minmax(56px, 1fr));
  }
}

/* 旧浏览器回退：不支持容器查询（@container）时，沿用视口媒体查询。
   注意：.guide 的流式 padding 已用 clamp() 平滑收窄，无需在此重复。 */
@supports not (container-type: inline-size) {
  @media (max-width: 860px) {
    .guide-head {
      grid-template-columns: 1fr;
      gap: 26px;
      align-items: start;
    }

    .steps {
      grid-template-columns: 1fr;
    }

    .catalog {
      grid-template-columns: 1fr;
      gap: 30px;
    }

    .doc-list--rows {
      grid-template-columns: 1fr;
    }
  }

  @media (max-width: 720px) {
    .guide-head {
      padding-bottom: 26px;
    }

    .section {
      margin-top: 44px;
    }

    .year-links {
      grid-template-columns: repeat(auto-fill, minmax(56px, 1fr));
    }
  }
}

/* 减少动态：本页仅年份格有颜色/边框过渡，显式关闭。
   锚点平滑滚动与其余过渡由 base.css 全局 reduced-motion 兜底
   （scroll-behavior: auto !important 作用于含 html 在内的所有元素）。 */
@media (prefers-reduced-motion: reduce) {
  .year-links a {
    transition: none;
  }
}

/* 高对比度偏好：令牌层已加深文本与边线；这里再确保警示/引用块
   不只靠浅底色区分——给左边框保留系统可见色。 */
@media (prefers-contrast: more) {
  .note--alert,
  .feedback blockquote,
  .license-box {
    border-left-width: 3px;
  }
}

/* Windows 强制色（forced-colors）：透明 wash 会被系统忽略，
   用语义系统色补齐边框/焦点，避免警示块与年份格边界消失。 */
@media (forced-colors: active) {
  .step,
  .license-box,
  .year-links a,
  .note code {
    border-color: ButtonText;
  }

  .note--alert,
  .feedback blockquote {
    border-left-color: Highlight;
    background: Canvas;
  }

  .year-links a:focus-visible {
    outline: 2px solid Highlight;
    outline-offset: 2px;
  }
}
</style>
