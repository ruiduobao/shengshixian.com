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
      <div>
        <p class="kicker">GUIDE · 资料与说明</p>
        <h1>资料目录与使用说明</h1>
        <p class="lede">
          CTAmap 年度数据的站内入口、原站已收录文档索引，以及使用前必须了解的口径、坐标边界限制与引用方式。
        </p>
      </div>
      <aside class="scope-note" aria-label="版本与使用范围说明">
        <p class="scope-note__label">版本与使用范围</p>
        <p>
          <strong>公开简化版</strong>（<code>public-simplified</code>）边界经过简化，不是原始高精度包，也不是本地私有研究镜像。本地研究批次仅限本地研究，不代表已公开发布，也不构成再分发或再许可；公开版信息以原站与 Zenodo 存档为准。
        </p>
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
          <span class="step__num">STEP 01</span>
          <h3>选择年份并下载</h3>
          <p>在数据下载页按年份分段浏览，确认文件体积、版本与修订标识后，下载该年度的三层 GeoPackage。</p>
          <a href="/download/">前往数据下载 →</a>
        </li>
        <li class="step">
          <span class="step__num">STEP 02</span>
          <h3>进入年度地图</h3>
          <p>按选定年份进入地图集，先核对空间覆盖范围、图层层级与目标区域边界。</p>
          <a href="/atlas/">打开年度地图 →</a>
        </li>
        <li class="step">
          <span class="step__num">STEP 03</span>
          <h3>核对口径与限制</h3>
          <p>早期年份、1949 年例外、原生县面与分级参考层的差异，以及坐标和引用要求，见下方说明。</p>
          <a href="#notes">阅读使用说明 →</a>
        </li>
      </ol>
    </section>

    <section id="catalog" class="section">
      <div class="section__head">
        <span class="section__index">02</span>
        <h2>资料目录</h2>
      </div>
      <p class="section__lead">
        站内入口使用新版路径；原站文档沿用旧站已收录的相对路径，在新标签页打开。
      </p>

      <div class="catalog">
        <section class="catalog-group" aria-labelledby="catalog-site">
          <h3 id="catalog-site">站内入口</h3>
          <ul class="doc-list">
            <li>
              <a href="/download/">数据下载</a>
              <span>年份分段浏览、当前选年、文件体积、版本与修订标识下载。</span>
            </li>
            <li>
              <a href="/atlas/">年度地图</a>
              <span>按年份查看行政区划空间数据，可与下载文件交叉核对。</span>
            </li>
            <li>
              <a href="/years/1949/">年度资料详情 /years/YYYY/</a>
              <span>在下载页选定年份后进入；此处以 1949 年资料页为例。</span>
            </li>
          </ul>
        </section>

        <section class="catalog-group" aria-labelledby="catalog-docs">
          <h3 id="catalog-docs">原站文档</h3>
          <ul class="doc-list">
            <li>
              <a href="/pages/d35ae5/" target="_blank" rel="noopener noreferrer">公开旧版入口：数据下载</a>
              <span>原站公开下载页，含 v2.0 说明、逐年下载与公开版引用。</span>
            </li>
            <li>
              <a href="/pages/9f2c41/" target="_blank" rel="noopener noreferrer">CTAmap 2.0 更新内容</a>
              <span>2000–2026 年版本变化、混合重建框架、快照约定与坐标系。</span>
            </li>
            <li>
              <a href="/pages/b4a164/" target="_blank" rel="noopener noreferrer">更新日志</a>
              <span>版本沿革与各次修订记录。</span>
            </li>
            <li>
              <a href="/pages/486c47/" target="_blank" rel="noopener noreferrer">数据处理代码</a>
              <span>数据生产流程与处理代码说明。</span>
            </li>
            <li>
              <a href="/pages/457d85212/" target="_blank" rel="noopener noreferrer">CTAmap 1.12</a>
              <span>1.12 版本更新内容，含网站留言问题修正。</span>
            </li>
            <li>
              <a href="/pages/2014shengshixian/" target="_blank" rel="noopener noreferrer">CTAmap 1.11</a>
              <span>1.11 版本说明与问题回复（本文旧站反馈原文来源）。</span>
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
          <h3 id="catalog-years">年度说明 · 2000–2024</h3>
          <p>原站已收录的逐年省市县数据文档；2025–2026 年的变化见 CTAmap 2.0 更新内容。</p>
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
            <span>公开版 CTAmap v2.0 数据存档与许可页。</span>
          </li>
          <li>
            <a href="/crowd/" target="_blank" rel="noopener noreferrer">众包工作台</a>
            <span>旧站众包审改与提案入口。</span>
          </li>
          <li>
            <a
              href="https://map.ruiduobao.com/"
              target="_blank"
              rel="noopener noreferrer"
            >五级数据查询与下载（map.ruiduobao.com）</a>
            <span>原站介绍的数据可视化与查询站点。</span>
          </li>
          <li>
            <a
              href="https://github.com/ruiduobao/shengshixian.com"
              target="_blank"
              rel="noopener noreferrer"
            >GitHub · ruiduobao/shengshixian.com</a>
            <span>旧站与数据说明的源码仓库。</span>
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
          <h3>版本、批次与修订</h3>
          <p>
            年度文件为省 / 市 / 县三层 GeoPackage。本地批次文件中，1995–1999 年度使用
            <strong>R2 修正批次</strong>，其余年度使用 <strong>R1</strong>。R1 / R2 是本地整理批次标识，不是公开版本号；下载页与批量下载按文件清单显示实际版本。各年度的图层应与同版本、同修订批次的文件配套使用，不要在未核对版本的情况下混拼。
          </p>
          <p>
            文件清单中 <code>revision=neilingding-island</code> 表示该年度含<strong>内伶仃岛归属修正</strong>，下载页与批量下载会在对应年度标注这一修订。若版本为 <code>public-simplified</code>，则表示<strong>公开简化版</strong>：边界经过简化，适合浏览与一般制图，不是原始高精度包，也不是本地私有研究镜像。
          </p>
        </article>

        <article class="note">
          <h3>快照口径与 1949 年例外</h3>
          <p>
            年份 Y 的图层通常代表 Y 年 1 月 1 日 00:00 的行政区划状态（即 Y−1 年末），2026 年图层即 2025 年
            12 月 31 日状态。
          </p>
          <p>
            但 <strong>1949 年是观察例外</strong>：它是建国初期的分区名义快照，日期分区仍待核，不应按统一的元旦实测口径使用，也不应把它与其他年份当作同质的时间截面直接比较。
          </p>
        </article>

        <article id="early-data" class="note note--alert">
          <h3>早期原生县面与网站分级参考层</h3>
          <p>
            <strong>1949 原生县面存在严重错位，不要把原生导出当作可用位置图层。</strong>
            早期位置请优先使用同级配套的分级参考包
            <code>CTAmap_1949_1979_R1_分级参考/</code> 的分级结果，例如
            <code>1958/T1958_reference.gpkg</code>；逐年原生图层包位于
            <code>CTAmap_1949_2026_R1_GPKG/</code>。
          </p>
          <p>
            网站所用的分级参考层（<code>reference</code>）与原生导出层不是同一层：前者经过位置分级与筛选，用于展示与定位；后者保留原始记录，可能含错位、NULL 几何与未复核属性。原生记录数和名录匹配数都不是行政单位统计。
          </p>
          <p>
            1949–1979 年的旧层属参考级，仍待逐界证实；早期同年强参照可能与伯克利同源，不能当作独立史证或认证结论。辅助点图层也不是当年实测点，使用时须查看其点类型、证据类型、来源年份与借用年限。
          </p>
        </article>

        <article class="note">
          <h3>坐标与边界限制</h3>
          <p>
            全部图层为 WGS 84 地理坐标（EPSG:4326），GCJ-02 加偏已反解去除。边界为研究性重建，不是法定勘界成果，不得用于行政裁决、权属认定或官方边界主张。
          </p>
          <p>
            早期图层与部分年份仍可能存在位置错位、拓扑错误或属性误差；少量 NULL 几何按原样保留，不以空面或零面积面替代。使用前应在目标区域做叠加核对，并在研究成果中说明所用版本与不确定性。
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
        公开版 v2.0 存档于 Zenodo，以 CC BY 4.0 开放获取；引用与许可以该存档页为准。公开简化版（<code>public-simplified</code>）边界经过简化，不是原始高精度包，也不是本地私有研究镜像；本地研究批次只供本地研究，不构成新的公开发布，也不得据此宣称数据已公开或可再分发。
      </p>

      <p class="link-line">
        公开旧版入口：<a href="/pages/d35ae5/" target="_blank" rel="noopener noreferrer">/pages/d35ae5/</a>
        <span aria-hidden="true">·</span>
        DOI：<a
          href="https://doi.org/10.5281/zenodo.22179207"
          target="_blank"
          rel="noopener noreferrer"
        >https://doi.org/10.5281/zenodo.22179207</a>
      </p>

      <h3 class="subhead">建议引用</h3>
      <ol class="cite-list">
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
          公开版 CTAmap v2.0 采用 CC BY 4.0 许可，转载、改编或再分发时应遵守其署名要求，并以 Zenodo
          存档页的许可文本为准。本地研究批次中的 R1 / R2 整理批次以及早期参考层不因出现在本站而成为公开数据；公开简化版也不是原始高精度包或本地私有研究镜像。对外使用前请回到原站与 Zenodo 核对适用版本与授权。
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
        以上为历史问答，不代表当前数据范围或许可；当前版本以 v2.0 与原站说明为准。
      </p>
    </section>
  </article>
</template>

<style scoped>
.guide {
  max-width: 1080px;
  margin: 0 auto;
  padding: clamp(40px, 5vw, 68px) 32px 96px;
  color: var(--ink, #142f40);
}

.kicker {
  margin: 0;
  font-family: var(--font-sans, sans-serif);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.22em;
  line-height: 1.5;
  text-transform: uppercase;
  color: var(--teal, #087f78);
}

.guide-head {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(250px, 0.7fr);
  gap: 48px;
  align-items: end;
  padding-bottom: 32px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.guide-head h1 {
  margin: 12px 0 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: clamp(34px, 4.2vw, 52px);
  font-weight: 600;
  line-height: 1.16;
  letter-spacing: -0.015em;
}

.lede {
  max-width: 44em;
  margin-top: 18px;
  font-size: 16.5px;
  line-height: 1.85;
  color: var(--ink-soft, #3c5766);
}

.scope-note {
  padding: 4px 0 4px 18px;
  border-left: 2px solid var(--teal, #087f78);
  font-size: 13px;
  line-height: 1.75;
  color: var(--ink-soft, #3c5766);
}

.scope-note__label {
  margin-bottom: 6px;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.18em;
  color: var(--ink-muted, #6b7f8a);
}

.scope-note code {
  padding: 1px 3px;
  border-radius: 2px;
  background: rgba(20, 47, 64, 0.055);
  font-family: var(--font-mono, monospace);
  font-size: 0.88em;
  overflow-wrap: anywhere;
}

.scope-note strong {
  color: var(--ink, #142f40);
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
  color: var(--ink-soft, #3c5766);
}

.toc a::before {
  content: "";
  position: absolute;
  left: 0;
  top: 0.72em;
  width: 5px;
  height: 1px;
  background: var(--teal, #087f78);
}

.toc a:hover {
  color: var(--teal-deep, #05635e);
}

.section {
  margin-top: 54px;
  scroll-margin-top: calc(var(--header-h, 72px) + 24px);
}

.section__head {
  display: flex;
  align-items: baseline;
  gap: 14px;
  padding-bottom: 13px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.section__index {
  font-family: var(--font-mono, monospace);
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.1em;
  color: var(--teal, #087f78);
}

.section__head h2 {
  margin: 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: clamp(24px, 2.6vw, 31px);
  font-weight: 600;
  line-height: 1.25;
}

.section__lead {
  max-width: 66em;
  margin-top: 17px;
  font-size: 14.5px;
  line-height: 1.85;
  color: var(--ink-soft, #3c5766);
}

.steps {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
  margin: 24px 0 0;
  padding: 0;
  list-style: none;
}

.step {
  display: flex;
  flex-direction: column;
  padding: 21px 21px 23px;
  border: 1px solid var(--line, #e3ded2);
  border-top: 2px solid var(--ink, #142f40);
  background: rgba(255, 255, 255, 0.62);
}

.step__num {
  font-family: var(--font-mono, monospace);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.12em;
  color: var(--teal, #087f78);
}

.step h3 {
  margin: 11px 0 7px;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 18px;
  font-weight: 600;
}

.step p {
  flex: 1;
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--ink-soft, #3c5766);
}

.step a {
  margin-top: 13px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--teal-deep, #05635e);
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
  font-family: var(--font-serif, Georgia, serif);
  font-size: 17px;
  font-weight: 600;
  line-height: 1.4;
}

.catalog-group > h3 {
  padding-bottom: 8px;
  border-bottom: 1px solid var(--line-strong, #cfc7b6);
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
  border-bottom: 1px dotted var(--line-strong, #cfc7b6);
}

.doc-list a {
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--ink, #142f40);
}

.doc-list a:hover {
  color: var(--teal-deep, #05635e);
}

.doc-list span {
  margin-top: 2px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--ink-muted, #6b7f8a);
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
  border-bottom: 1px solid var(--line-strong, #cfc7b6);
}

.year-block__head p {
  font-size: 12px;
  color: var(--ink-muted, #6b7f8a);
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
  border: 1px solid var(--line, #e3ded2);
  border-radius: 2px;
  background: rgba(255, 255, 255, 0.55);
  color: var(--ink-soft, #3c5766);
  font-size: 12.5px;
  line-height: 1.4;
  text-align: center;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.18s ease, background-color 0.18s ease, color 0.18s ease;
}

.year-links a:hover {
  border-color: var(--teal, #087f78);
  background: #ffffff;
  color: var(--teal-deep, #05635e);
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
  gap: 24px;
  margin-top: 24px;
}

.note {
  padding-left: 18px;
  border-left: 2px solid var(--line-strong, #cfc7b6);
}

.note--alert {
  border-left-color: var(--teal, #087f78);
}

.note h3 {
  margin: 0 0 7px;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 17px;
  font-weight: 600;
}

.note p {
  max-width: 72ch;
  font-size: 14.5px;
  line-height: 1.88;
  color: var(--ink-soft, #3c5766);
}

.note p + p {
  margin-top: 8px;
}

.note strong {
  color: var(--ink, #142f40);
  font-weight: 600;
}

.note code {
  padding: 1px 4px;
  border-radius: 2px;
  background: rgba(20, 47, 64, 0.055);
  font-family: var(--font-mono, monospace);
  font-size: 0.88em;
  color: var(--ink, #142f40);
  overflow-wrap: anywhere;
}

.link-line {
  margin-top: 14px;
  font-size: 13px;
  line-height: 1.8;
  color: var(--ink-soft, #3c5766);
}

.link-line span {
  margin: 0 6px;
  color: var(--line-strong, #cfc7b6);
}

.subhead {
  margin: 28px 0 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 16px;
  font-weight: 600;
}

.cite-list {
  margin: 10px 0 0;
  padding-left: 20px;
  font-size: 13.5px;
  line-height: 1.8;
  color: var(--ink-soft, #3c5766);
}

.cite-list li {
  margin-bottom: 9px;
  padding-left: 4px;
  overflow-wrap: anywhere;
}

.cite-list li::marker {
  color: var(--teal, #087f78);
}

.license-box {
  margin-top: 22px;
  padding: 17px 20px;
  border: 1px solid var(--line, #e3ded2);
  background: rgba(255, 255, 255, 0.62);
}

.license-box__label {
  margin-bottom: 5px;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.16em;
  color: var(--ink-muted, #6b7f8a);
}

.license-box p:last-child {
  max-width: 72ch;
  font-size: 13px;
  line-height: 1.8;
  color: var(--ink-soft, #3c5766);
}

.feedback {
  margin-top: 20px;
}

.feedback blockquote {
  margin: 0 0 14px;
  padding: 15px 18px;
  border-left: 3px solid var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.045);
}

.feedback p {
  max-width: 74ch;
  font-size: 13.5px;
  line-height: 1.85;
  color: var(--ink-soft, #3c5766);
}

.feedback p + p {
  margin-top: 7px;
}

.feedback__source {
  max-width: 74ch;
  margin-top: 12px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--ink-muted, #6b7f8a);
}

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
  .guide {
    padding: 32px 20px 72px;
  }

  .guide-head {
    padding-bottom: 26px;
  }

  .lede {
    font-size: 15.5px;
  }

  .section {
    margin-top: 44px;
  }

  .year-links {
    grid-template-columns: repeat(auto-fill, minmax(56px, 1fr));
  }
}

@media (prefers-reduced-motion: reduce) {
  .year-links a {
    transition: none;
  }
}
</style>
