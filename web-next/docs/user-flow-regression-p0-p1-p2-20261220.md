# CTAmap web-next 真实用户流程回归清单（P0 / P1 / P2）

- 文档日期：2026-12-20
- 代码基线：仓库工作区 `e6ef366` 之后、`811406c`（`fix: align route metadata and error pages`）的当前树；相对已登记生产源码 `6aa8308` 已前进 37 个提交。
- 文档性质：独立回归清单，只新增本文件；未修改任何源码、测试、发布记录或冻结包，未提交 Git。
- 结论边界：本文不是上线结论，不替代发布记录与独立验收回执。线上可用范围仍以 `web-next/docs/releases/` 最新记录和独立验收回执为准。

## 1. 基线与口径

### 1.1 已登记生产状态

最新正式发布记录为 [`be1a17f5-20261220/production-formal-be1a17f5-public-release-record-20261220.r3.json`](releases/be1a17f5-20261220/production-formal-be1a17f5-public-release-record-20261220.r3.json)：

- 目标源码提交：`6aa8308`；生产部署：`be1a17f5`。
- 地图：`1949–2026` 连续 78 年。
- 下载：`files_available_years=[1999]`、`downloadsEnabled=true`；未开放 1960 下载，也未宣称审批邮件投递。
- 记录明确保留一个已知行为：当前生产版本普通切层时，Atlas 的省级分支仍会把显式六位省码重置为 `all`；R6 候选未随该版本上线。后续提交 `0bc2d39`（R7）是在该记录之后进入当前代码树的，尚未取得同版本的新生产验收。

较早的 [`06b9e4ad-20261220/public-release-record.json`](releases/06b9e4ad-20261220/public-release-record.json) 记录（源码 `dd62631`）提供了较完整的浏览器证据：

- 78/78 页面、15/15 图件（该记录的图件口径，早于后续新增的 55 张年度内容卡与 59 张年度图 PNG）。
- `1999` 单省、下钻和已缓存全国视图复用。
- 公开线索页规范跳转、公开留言、回复折叠、匿名访问与管理员未配置时 fail-closed。
- 匿名登录方式 `email=true`、`github=true`；未执行真实登录、评论写入、OTP 或管理员写操作。

其余相关记录包括：

- [`stage-1999-phase.production.json`](releases/stage-1999-phase.production.json)：1999-only 相位与完整数据冷归档边界。
- [`da69aaf5-20261220/public-release-record.json`](releases/da69aaf5-20261220/public-release-record.json)：2010 页面、通用年度导航与 304c 只读 HTTP 观察。
- [`be7ddde6-20261220/public-release-record.json`](releases/be7ddde6-20261220/public-release-record.json)：1949/2006 页面、太原 1997–1998 修订与 1999-only 边界。
- [`legacy-d1-import-20261219.production.json`](releases/legacy-d1-import-20261219.production.json)：308 条公开历史线索导入后的只读双域回读与匿名私有接口 401 边界。
- [`registration-d1-admin-publish-005-006-20261220.json`](releases/registration-d1-admin-publish-005-006-20261220.json) 与 [`registration-d1-owner-notifications-007-20261220.json`](releases/registration-d1-owner-notifications-007-20261220.json)：D1 迁移、表结构与数据保全；其中通知仍为未启用、未真实投递。

### 1.2 当前代码相对生产基线的变化

自 `6aa8308` 至当前 `811406c`，与用户流程直接相关的变化包括：

- `0bc2d39`：Atlas 普通切层保留显式省级范围，并补了 `qa/e2e/province_switch.py` 与 `qa/map_interactions.py` 的 R7 回归。
- `6b8e1d2`：Atlas 卸载后迟到响应保护与组件回归。
- `3295c1e`：`RegionExport` 与下载页按 `/api/files` 实际可用年份生成完整年度下载链接。
- `c96e77b`：Compare 去除部分技术展示 chrome，并同步 R2 回归断言。
- `4177cda`：下载页接入 `UnitCountSummary` 与单位分类汇总。
- `81e64a6`：新增 55 个年度内容卡与 59 张年度图 PNG（部分年份仅图或仅既有专用渲染）。
- `2fad1a3`：登录页、审核页、编辑器模式切换改为懒加载。
- `2920454`：Home/Downloads 超时中止与重试、`rootVersion` 隔离的几何/批量 cache 键、MapCanvas 无障碍标签、图例与十段线说明调整、Atlas 局部补丁缓存隔离。
- `e6ef366`：公开线索线程卡片响应式样式与 DOI/长链接约束。
- `811406c`：路由级 title/description/robots/canonical/OG/Twitter 元数据与错误页对齐。

这些变化在当前树中存在，但没有对应 `6aa8308` 之后的新生产发布记录或同版本独立验收回执；因此本清单同时要求：**代码事实测试**与**已登记生产范围测试**分开记录，不能拿旧回执遮住当前代码，也不能把当前代码测试当成已上线。

### 1.3 本工作区可直接运行性

当前公开工作树缺少私有运行数据基础：

- `web-next/runtime/` 只有 `paths.example.json`，没有 `runtime/paths.json`。
- `web-next/public/changes/` 不存在；`web-next/public/` 仅有 `favicon.svg` 与 `img/`。
- `web-next/public/img/years/` 有 59 张 PNG；`web-next/tools/year_page_content/` 有 55 个 JSON 内容卡。
- `web-next/dist/` 存在既有构建物，但不含可证明的 `changes` 数据。

因此，涉及真实 GPKG/catalog、`runtime/edit-layers/`、`runtime/cloud-release/`、`public/changes/` 的脚本在本 checkout 会处于 `BLOCKED` 或缺少 fixture 状态，不能记为通过。

## 2. 优先级定义

| 级别 | 判定标准 | 典型范围 |
| --- | --- | --- |
| P0 | 匿名用户主流程、公开承诺边界、数据正确性与隐私阻断；任一失败应停止发布 | 首页、主导航、全站查找、Atlas、Compare、下载、区域导出、变更查询、年度页、移动端主流程、1999-only 下载契约 |
| P1 | 登录后写入/审核/管理流程、错误恢复、缓存隔离、下载可靠性；失败会阻塞协作或造成误操作 | 登录、线索提交与审核、属性/拓扑编辑、修订审核、管理后台、Compare R2 故障路径、超时重试、`rootVersion` 切换 |
| P2 | 长尾体验、可访问性、说明文案、静态资料页、响应式细节、元数据与性能观察 | Guide/年度资料、筛选分页、批量下载长尾、键盘/焦点、SEO 元数据、播放与缓存性能 |

## 3. P0 流程回归清单

### P0-01 首页首次访问与主入口

- **真实用户操作**：直接打开 `/`（1440×900、390×844、360×780）；等待首屏完成；切换时间轴到 1949/1999/2026；点击“查看地图”“区划变更”“下载数据”。
- **期望**：
  - 无 pageerror、console error、失败请求与 4xx/5xx 资源。
  - 地图实绘、区划统计（含 00 载体与仅名录单列说明）来自当前数据合同，不调用旧 `/api/catalog` 求和。
  - 当前生产范围下：1999 下载入口可见；2026 没有可用下载链接，显示“暂未开放下载；当前可下载年份：1999”，不得出现假固定链接或假年份。
  - 当前本地完整数据下：当年可下载时，格式切换立即改变 `/api/download?year=&format=`；点击不导航离开首页。
  - 移动端无横向溢出、标题不被页头遮挡、弹窗不超视口。
- **现有覆盖/空白**：`qa/e2e/run_e2e.py` 的 `home_desktop`、`mobile_home_atlas_edit` 覆盖部分布局与跳转，但仍断言默认“2026 直接下载”和旧导航/旧文案；当前生产 1999-only 的“2026 禁用态”没有浏览器覆盖。

### P0-02 全站导航、路由与返回

- **真实用户操作**：从首页点击六个主导航项；使用浏览器前进/后退；直接打开 `/atlas/`、`/changes/`、`/compare/`、`/download/`、`/edit/`、`/guide/`、`/clues/`、`/login/`、`/review/`、`/admin/`；刷新页面并保留查询参数。
- **期望**：
  - 导航可见项为：首页、地图与变更、双年对照、数据下载、协作修订、提供线索；`/atlas` 与 `/changes` 同属“地图与变更”入口。
  - 未知 URL 返回真实 404，不误回 SPA 空白页；`/clues/index.html` 等目录形式规范跳转到带尾斜线地址。
  - 进入私有页仅由服务端/页面自身门禁判定，不因导航探测泄露数据。
  - 标题、description、robots、canonical 在公开页与私有页之间切换正确；私有页不输出公开 canonical/OG。
- **现有覆盖/空白**：`run_e2e.py` 仍按 5 个主导航文本断言（缺少“提供线索”）；`811406c` 的路由元数据只有 `qa/test_route_metadata.mjs` 单元测试，无真实浏览器/构建产物覆盖。

### P0-03 全站快速查找（无年范围）

- **真实用户操作**：首页/Guide/Atlas 通过 Ctrl+K 或按钮打开“快速查找”；输入 `110000`、`万县市`、`莱芜` 等；等待结果；按 ↑/↓/Enter；按 Esc 关闭；点击结果进入 Atlas。
- **期望**：
  - 请求为服务端无年稳定搜索，结果为真实 `featureId`；不伪造年份或名称匹配。
  - 点击结果后 URL 保留精确 `year`、`province`、`level`、`featureId`；地图选中与数据加载成功，不仅落到按名称匹配。
  - 空结果、503、网络错误均有中文提示与“重试查找”；弹窗在移动端可滚动且不超视口；关闭后焦点返回触发点。
  - 历史名称（如 1952 万县市）可查到真实结果；若为仅名录要素，详情应如实标注边界待核，不冒充已绘制边界。
- **现有覆盖/空白**：`QuickSearch.vue` 已改为无年单请求 `/api/search?q=`；`run_e2e.py` 的 `search_in_dialog` 仍在操作已不存在的“选择年份”下拉，且本地 `server/search.py` 仍要求 `year`，导致本地与云端行为不一致；当前无稳定的无年搜索浏览器回归。生产 e9 记录只验证了搜结果与点击后进入加载态，未等待结果地图完成渲染。

### P0-04 Atlas 主地图、时间轴与底图说明

- **真实用户操作**：打开 `/atlas/`（无参数/指定 `?year=1999`）；等待加载；切换 1949–2026 多个年份；缩放/平移；使用键盘时间轴 End/Home/方向键；查看层级按钮计数与图例。
- **期望**：
  - 仅按当前年份与 scope 请求，不请求其他年份全量；切换年份时取消迟到请求并显示加载进度，不残留旧年几何。
  - 原始精度/局部原始精度/不可用等精度角标与实际响应一致；不得以概览/简化版冒充原始精度。
  - 十段线始终为黑色参考线，图例明确“十段线（参考）”；历史年度不宣称其为行政边界。
  - 图例含原始几何、边界、十段线；`仅名录` 默认不绘制，开启“仅名录原始参考”后按原样展示并提示边界待核。
- **现有覆盖/空白**：`run_e2e.py` 的 `atlas_years` 遍历 78 年与播放；生产 e9 记录覆盖若干 1949/1960/1999/2026 目标页、快速切换/复用/离开；`2920454` 新增图例/无障碍标签/缓存键后没有浏览器回归。

### P0-05 单省查看、层级切换与全国范围

- **真实用户操作**：
  1. `/atlas/?year=1999&level=province&province=110000` 打开北京，切到地级再切回省级；
  2. 从省级地图点击一个省后下钻地级/县级，再返回省级；
  3. 在省级单省视图的省份选择器中显式选“全国”；
  4. 打开 `province=not-a-code` 非法参数。
- **期望**：
  - 普通切层保留明确六位省码（当前树 `0bc2d39`），不得静默回退到北京或全国 `all`。
  - 单省地级/县级仅请求该省范围，不得出现全国 `all` 请求；只有用户显式选“全国”时才加载全国。
  - 省级单省视图仍显示省份选择器，明确含“全国”选项；选全国后 URL 清理 `province` 并加载全国省级。
  - 非法省份按约定回退全国总览，不把非法值带入请求。
- **现有覆盖/空白**：`qa/e2e/province_switch.py` 有详细场景与 R7 断言，但不属于默认 `run_e2e.py` 场景，需单独执行且依赖本地 2026 数据；当前生产记录明确记载旧版存在一次 unintended nationwide fetch，R6/R7 修复尚未取得新生产验收。

### P0-06 Atlas 图层检索、要素详情、仅名录与历史修订

- **真实用户操作**：在 Atlas 左侧检索框输入“山东”/`370000`/“南山区”；点击结果；查看右侧详情；复制链接；点击“查历年变更”；在详情中打开“下载”；关闭详情；在仅有名录的年份点击仅名录要素。
- **期望**：
  - 搜索结果精确到唯一 `featureId`，不按同名替代；结果可来自当前视口外或未加载省，但请求仍保持当前省 scope。
  - 详情显示名称、代码、级别、年份；URL 同步 `featureId`，关闭详情清除 `featureId`，保留 level/province。
  - 仅名录要素默认不作为真实边界定位或编辑，明确提示边界待核；无几何按原样提示。
  - 详情“下载”打开“下载所选区划”弹窗（6 种格式），不是全年下载跳转；详情内不再出现旧“下载全年数据”类入口。
  - 复制链接结果与当前页面 URL 一致；分享后能恢复到同一选中要素。
- **现有覆盖/空白**：`run_e2e.py` 的 `atlas_1949`/`region_export_download` 覆盖 1949 搜索、详情、导出；`island_browser_test.py` 覆盖 2026 广东岛屿修订但使用旧“属性编辑”按钮；缺少“仅名录要素详情不聚焦/不绘制”的浏览器断言与跨省检索 scope 断言。

### P0-07 双年对照主流程

- **真实用户操作**：打开 `/compare/?year=1999&to=2026&level=province&province=110000`；等待两层；拖动分割线、缩放/全图；点击某层区域；查看区域信息；打开“下载”所选区划；点击“查看年度地图”“提交修订”“查看变更”；在只有一年可用时观察单年视图。
- **期望**：
  - 两层地图均绘制成功，caption、年份标签和精度标签正确；不发起全国 all 请求（生产 e9 记录要求 allRequestCount=0）。
  - 两层十段线为黑色参考线；无 all 请求；分割线键盘/指针可调，缩放与全图恢复 viewBox。
  - 点击区域后详情含名称/代码、层级年份、查看变更/年度地图/提交修订与“下载”触发；选中弹窗为“下载所选区划”，不出现全年下载链接。
  - 单年可用时（仅 1999 或单年合同）明确提示“仅提供某年原始精度数据”，不构造虚假跨年对照，禁用交换。
  - `fullYearDownloadUrl` 对不可下载年份必须受 `/api/files` 实际范围约束，不能给用户一个必然 404 的“下载全年数据”链接。
- **现有覆盖/空白**：`run_e2e.py` 的 `compare_desktop` 覆盖 2018/2019 山东地级、县级、分割线、点击详情与下载弹窗；生产 e9 覆盖 1999/2026 北京省级；`compare_r2_regression.py` 的 4 个故障场景默认被跳过；单年视图与不可下载年份“下载全年数据”没有代码级断言（当前 `Compare.vue` 该链接仍为无条件 `/api/download?year=` 构造，属于用户可见风险）。

### P0-08 数据下载主流程

- **真实用户操作**：打开 `/download/?year=1999`；切换图层（整年整包/十段线/县级/地级/省级）；切换 GeoPackage/Shapefile/KML/GeoJSON；选择年份区间和年份卡；打开批量下载；复制引用；点击“一键下载”；访问 `?year=2026`、非法 `layer`、`/api/files` 返回 503 或空范围。
- **期望**：
  - 可选年份只来自 `/api/files` 原生精度范围；当前生产应只有 1999，不应渲染 2026/其他无数据年份，也不应出现 78 年兜底。
  - 只有可信原精度元数据（含格式大小/SHA 约束）才出链；非原精度、缺层、缺格式、非法 layer 只显示说明，不出链。
  - 年份、格式、图层选择同步 URL；刷新/后退恢复；一键下载不使页面导航离开；引用复制内容含版本、精度、格式、大小、SHA（缺失如实写“未提供”）。
  - 批量下载默认当前选年，只列真实就绪且可信的年度；全量清单为显式按需加载，失败可重试；移动端弹窗不超视口。
  - 超时/503/空范围有中文错误与重试，不显示假年份或假链接。
- **现有覆盖/空白**：`run_e2e.py` 的 `download_1995` 仍按 78 年、旧文案、旧字段集合断言；当前生产 1999-only 的下载页与 `?year=2026` 无浏览器覆盖；`qa/test_web_timeout_retry.mjs` 只覆盖合成超时与重试逻辑，未覆盖真实浏览器；`4177cda` 新接入的 `UnitCountSummary` 无下载页浏览器断言；`e02b36e`/`ac742d2` 主要影响后台/邮箱兼容，不由下载页覆盖。

### P0-09 Atlas/Compare 选区导出与格式文件

- **真实用户操作**：在 Atlas 选中山东后打开“下载”弹窗，依次下载 GeoJSON/JPG/SVG/KML/SHP/CSV；关闭弹窗；在 Atlas 未选要素时打开“导出当前范围”，选择区域范围，导出 GeoJSON 与 CSV；检查空几何/仅名录行为。
- **期望**：
  - 文件名与内容遵循公开字段 8 项；几何原始坐标、孔洞、多部件不抽稀；JPG/SVG 不越界；CSV 防公式注入；无岛屿/修订内部标识。
  - 空几何/仅名录不伪造面：CSV/空几何 GeoJSON 可取属性，SHP/KML/图像明确拒绝并说明。
  - 下载对话框在窄屏可操作；Esc/焦点返回正确；下载不改变页面 URL、不打开新页。
  - 当前 `3295c1e` 动态可用年份逻辑：1949 的“全年 GeoPackage”链接仅在 `/api/files` 实际含 1949 时出现；生产 1999-only 时 1949 显示不可下载提示而不是死链。
- **现有覆盖/空白**：`run_e2e.py` 的 `region_export_download`、`assert_selected_download_dialog` 与 `qa/e2e/unit_export.py` 覆盖 6 格式与导出；`qa/test_unit_exports.py` 覆盖内容校验但依赖 `runtime/cloud-release` 与 GDAL/pyproj；缺少新动态可用年份与非 1999 年度“暂未开放”浏览器覆盖。

### P0-10 区划变更查询与前后边界对照

- **真实用户操作**：打开 `/changes/?year=某年&q=地名`；按关键词/地区/类型筛选；切换变更/年度差异/已采纳修订；翻页；点击记录；查看前后边界叠加图；切换旧/新边界和图例；点击“定位”在主 Atlas 选中对应对象；复制分享链接并在新会话恢复；访问非法年份/不存在 id。
- **期望**：
  - 列表、筛选、分页、清空筛选、无结果、加载失败重试均正确；历史变更与年度差异不混用文案。
  - 详情中前后边界均是原始来源要素，几何预览与源数据一致；不出现“待核线索”误导或把差异说成已证实的行政事件。
  - “定位”在嵌入的 `/atlas/` 内更新选中并保留事件年/地图年，刷新后仍恢复详情和选中。
  - 分享链接复制与还原有 `year/q/id/view` 参数；非法/过期分享不选中其他记录、不显示 500。
  - 已采纳修订时间线可加载、筛选、展开、分页；错误有重试。
- **现有覆盖/空白**：`qa/e2e/changes_browser.py` 覆盖桌面/手机、筛选、分享、前后几何、修订时间线，但需要 `public/changes/index.json`、`public/changes/diffs/` 与隔离 `dist`，当前 checkout 缺这些数据，脚本会 `BLOCKED`；`run_e2e.py` 默认场景不覆盖 Changes 面板。

### P0-11 年度静态页、资料目录与图件

- **真实用户操作**：打开 `/guide/`；点击目录锚点与“资料目录”链接；打开 `/years/1999/`、`/years/1960/`、`/years/2026/` 及新增内容卡年份；查看图件、图注、来源、引用与许可；点击年度页上的地图/下载入口。
- **期望**：
  - 78 个年度页可访问；每个内容卡标题、正文、图件 alt/caption、来源、SHA 标注完整；图件加载成功且尺寸符合。
  - 当前生产 1999-only 下，1960 年页有地图按钮但零下载 API 链接，不得宣称可下载；1999 年页按实际合同提供下载入口。
  - 图件为原创非地图示意，不冒充历史边界或底图；不出现内部岛屿/修订标识。
  - Guide 的快开始链接、旧站文档外链、引用与历史 Zenodo 说明准确；新版内容不误导为已上线范围。
- **现有覆盖/空白**：`06b9e4ad` 生产记录覆盖 2006/2010/2016/2018 新标签与真图；`be1a17f5` r3 记录为 78/78 页面与 15/15 图件 pin；但 `81e64a6` 在记录之后新增 55 个年度内容卡与 59 张年度 PNG，当前无新的生产图件 pin 或逐页浏览器覆盖；`tools/test_generic_year_nav.py` 仅覆盖合成内容卡 CLI 回归。

### P0-12 移动端主流程与窄屏

- **真实用户操作**：390×844 与 360×780 打开 `/`、`/atlas/?year=1999`、`/compare/`、`/download/?year=1999`、`/guide/`、`/clues/`、`/years/2018/`；打开菜单；打开快速查找、区域导出、批量下载弹窗；打开线索回复折叠。
- **期望**：
  - 无横向溢出、控件不越界、弹窗不遮挡关键控件、触控目标可用。
  - 主图图例/计数/工具/年份标签在小屏不重叠；详情抽屉与变更面板不互相遮挡。
  - 线索公开线程在 390/360 宽度可读，DOI/长链接不撑破卡片，回复折叠触控区可用。
- **现有覆盖/空白**：`run_e2e.py` 的 mobile 场景仍按旧导航/旧属性编辑器断言；`e6ef366` 新增的公开线索线程响应式样式、`68ad820` 的 44px 触控区均无浏览器回归；`2920454` 调整 Atlas 移动端工具/详情/面板位置后无专项窄屏回归。

## 4. P1 流程回归清单

### P1-01 登录、注册与账户导航

- **用户操作**：从 `/login/?returnTo=/clues/` 进入；切换邮箱验证码/GitHub；输入非法邮箱、错误验证码、重新发送、更换邮箱、退出登录；从 www 入口跳转 apex；外站 `returnTo`；登录服务未配置/503。
- **期望**：
  - 登录页 loading/unconfigured/error/ready 状态清晰；未配置时不提供测试账号或模拟登录。
  - `returnTo` 只允许同源站内路径，拒绝外站/协议相对/反斜线/控制字符/`/login` 循环；www 登录按配置跳到 apex 且保留查询。
  - 验证码/邮箱不写 localStorage/sessionStorage/cookie（业务内存态除外）；退出清理本机私有草稿并刷新账户显示。
  - 未登录导航显示“登录”；登录后显示昵称与退出；`/clues/` 未登录时引导登录但不阻断公开查看。
- **现有覆盖/空白**：`cloud/test-accounts.mjs` 与 `server/test_accounts.py` 覆盖大量服务端合同；当前无浏览器 E2E 覆盖登录页 UI、真实表单错误态、GitHub 回跳取消/失败展示与账户导航切换；生产记录只检查匿名 providers 与路由边界。

### P1-02 线索提交、公开留言与审核

- **用户操作**：登录后打开 `/clues/`；提交带附件线索（ZIP/7Z/RAR/GeoJSON/GPKG/PDF/PNG/JPEG、16MiB 上限、非法格式）；勾选公开内容；查看“我的提交”状态/反馈/附件；发布公开留言；折叠/展开回复；审核员在 `/review/` 处理线索采纳/驳回；查看 DOI 链接安全渲染。
- **期望**：
  - 表单字段校验与字数限制生效；失败保留内容与已选附件，重试不重复提交；跨账号/跨场景草稿隔离，退出清除。
  - 公开线索只显示白名单字段，不泄露私有附件与内部 id；公开留言提交后立即或审核后按合同展示；回复层级与分页不丢不重。
  - 审核员可采纳/驳回并填写理由（驳回必填）；普通用户/未登录被拒绝；不能自审（会话/同人身份按服务端）；线索状态与公开投影同步。
  - 历史 Zenodo DOI 仅安全链接，恶意相邻链接/嵌入 HTML 保持文本；移动端线程长链接不撑破。
- **现有覆盖/空白**：`cloud/test-clues.mjs` 覆盖匿名拒绝、附件魔数/大小、限流、审核、公开投影、原子写入、线程分页；`src/clues/*.test.mjs` 覆盖契约/草稿/DOI/线程组件；无浏览器 E2E 覆盖“登录后完整提交→我的提交→审核→公开显示”用户链、附件上传 UI、错误重试与响应式线程。

### P1-03 属性编辑（/edit?mode=attributes）

- **用户操作**：打开 `/edit/?year=2018&level=prefecture&province=370000`；点击“修改属性”进入属性模式；选择年份/层级/省份；搜索并选择要素；切换名称/代码/备注/边界标签；填写新值、来源、理由；保存/恢复/丢弃草稿；提交审核；刷新页面；点击查看历史或“修改边界（原精度拓扑编辑器）”。
- **期望**：
  - 两个编辑器互斥懒加载，属性模式不加载拓扑编辑器/jsts 依赖；URL 保留 `mode=attributes`、`featureId` 与 scope 参数。
  - 字段标签当前为“名称/代码/备注/边界”；“边界”是只读预览，提交边界必须引导至拓扑编辑器，不在属性表单伪造几何提交。
  - 表单校验、成功提示“已提交修改 #N · 待复核”、历史列表状态、刷新恢复、版本冲突/403/503 提示正确。
  - 云端模式未登录/会话过期给出 Access/重新检测入口；本机回环模式不探测 `/api/session`。
- **现有覆盖/空白**：`src/editor/AttributeEditor.vue` 内逻辑多，但 `run_e2e.py` 的 `edit_proposal` 仍按旧按钮“属性编辑”、旧标题“协作修订台”、旧标签“边界几何”、旧成功文案“已提交修订提案”断言；当前无更新后的通过记录。

### P1-04 拓扑编辑器与多面审核

- **用户操作**：打开 `/edit/?year=2026&level=county&province=440000`；选择共享边相邻地区；键盘 1–5 切换选择/拖点/加点/删点/分割；移动共享点、插点、删点、分割；撤销/重做；填写依据/理由提交；另一个审核员在 `/review/` 处理拓扑批次；自审尝试；提交冲突后刷新。
- **期望**：
  - 工具当前名称应为“选地区（1）/拖点（2）/加点（3）/删点（4）/分割（5）”；快捷键在输入框内不触发；Escape 返回选择；缩放/全图/定位选中可用。
  - 共享点/边同步相邻要素且拓扑闭合、不丢面积；外缘/非完全共享点被拒绝；孔洞、多部件、岛屿保留。
  - 提交仅生成待复核提案，不在采纳前改正式数据；审核员与提交人不同；采纳/驳回/回退状态与版本一致；冲突可刷新重载。
  - 卫星底图开关/图源/透明度/缩放不改变要素几何、草稿或页面导航；无要素数据时仍可浏览默认视野。
  - 手机 390×844 下工具条/检查器/提交面板可用。
- **现有覆盖/空白**：`qa/e2e/topology_api.py`、`topology_split.py` 覆盖 API 真实广东拆分/审核/导出/回退；`topology_browser.py` 覆盖桌面/手机浏览器但按钮名仍按旧“选择/移动点/增加点/删除点”断言，且依赖 `runtime/edit-layers/2026/features/county/440000.json`；`satellite_browser.py` 旧保存标签/选择器存在漂移；`editor_map_draw_test.py`/`island_browser_test.py` 仍点旧“属性编辑”/“边界几何”。本 checkout 缺上述运行数据，相关场景为 BLOCKED。

### P1-05 修订审核页（本机口令 + 云端角色门禁）

- **用户操作**：打开 `/review/`；未带口令/错误口令；输入本机口令；筛选待审/已采纳/已驳回/全部；按关键词/年份/层级/字段/排序；选择提案查看前后值/几何对照/来源；采纳/驳回/回退（含理由）；切换到线索处理/拓扑审核；云端场景下未登录、普通 user、reviewer/admin、会话过期。
- **期望**：
  - 本机口令仅存在组件内存，不写 localStorage/sessionStorage/cookie/URL/console；刷新后清空；错误口令不泄露列表。
  - 只读 `status=accepted` 免口令可查看已采纳公开记录；pending/rejected 列表按鉴权返回。
  - 采纳/驳回/回退状态持久化；冲突 409 后刷新列表；驳回理由必填、采纳/回退可留空按合同。
  - 云端非回环主机绝不降级为本机口令模式；非 reviewer/admin 明确无权限；过期会话有重新检测/重新访问入口。
- **现有覆盖/空白**：`run_e2e.py` 的 `review_flow` 覆盖本机口令完整状态流（依赖 edit 场景/兜底 seed）；`server/test_review.py` 覆盖接口；无云端角色门禁的浏览器覆盖；`2fad1a3` 审核页/登录页懒加载后无专项浏览器回归。

### P1-06 管理后台（/admin）

- **用户操作**：匿名访问 `/admin/`；普通用户/非 owner；owner 登录后进入二次验证；错误口令/正确口令；列表筛选；同意/拒绝；重试；复制固定命令；下载短期凭据文件；离开后重新进入；未配置/503 状态。
- **期望**：
  - 前端不按用户名猜 owner；管理员口令只存内存、提交后清空、不打印；错误/限流/冲突给安全中文提示。
  - 未 elevated 时要求二次验证；成功后可加载列表；按钮只在服务端允许的状态出现；批准只生成固定命令与待发布任务，不在页面执行任何发布或点击“已读回成功”接口。
  - 短期凭据只经一次性下载文件交付，不出现在 DOM/命令文本/URL/浏览器存储/console；离开页面重新确认。
  - 已发布历史仅展示服务端真实读回验收结果，不把批准态当已发布；非 owner/匿名不泄露列表。
- **现有覆盖/空白**：`cloud/test-admin-publish-owner.mjs`、`tools/tests/test_admin_publish_full_entry.py`、`cloud/test-worker.mjs` 覆盖 API/Worker/CLI 合同；当前无 AdminPublish 浏览器 E2E（包括登录跳转、二次验证 UI、凭据下载、复制命令与状态筛选）；生产记录仅验证未配置时 fail-closed 503/403 标题。

### P1-07 错误、超时与重试恢复

- **用户操作**：在首页/下载页/Atlas/Compare 中模拟 `/api/features`、`/api/files`、HEAD 大小请求超时或 503；手动重试；快速切换年份/查询触发中止；离开页面后再返回；根版本 `rootVersion` 改变后再次进入同一年。
- **期望**：
  - 超时 abort 请求并给出“超时/暂不可用”中文提示与重试按钮；手动离开/取消不误报超时。
  - 失败不渲染旧年份/旧目录/假下载链接；重试成功后清除错误并恢复真实状态。
  - `rootVersion` 切换后，Home 几何缓存、Atlas 省级批量缓存、`buildScene` 几何缓存、不可变全范围缓存均不得复用旧根几何或旧计数。
  - Atlas 卸载后迟到响应不得写状态/触发错误；旧年份响应不得覆盖当前年份。
- **现有覆盖/空白**：`qa/test_web_timeout_retry.mjs`、`qa/test_feature_patch_active_version_ui_cache.mjs`、`qa/test_atlas_native_progressive.mjs`、`cloud/test-native-features-edge-cache.mjs` 均为组件/合成级；`qa/e2e/compare_r2_regression.py` 覆盖焦点 503、真实取消、迟到回答与两年导出，但默认需要 `--only` 或 `CTAMAP_COMPARE_R2_FIXTURE` 与合成 fixtur，未在默认流程中执行；真实浏览器超时/重试无专项覆盖。

### P1-08 1999-only 生产范围边界（用户可见承诺）

- **用户操作**：在生产样式范围（地图 78 年、下载仅 1999）下访问首页、下载页、年度页、Compare、Atlas/Compare 导出。
- **期望**：
  - 地图可选 78 年，但下载 CTA/年份卡/批量列表/完整年度链接只对 1999 出链；1960 等年度页只有地图入口、零下载链接。
  - 首页默认 2026 的下载控件应为禁用并说明可下载年份为 1999，不能生成死链。
  - Compare 中任何年份的“下载全年数据”不得对不可用年份直接出链；若临时保留链接，必须由 `/api/files` 实际范围约束或改为说明。
  - 1999 的 5 个 scope × 4 格式 = 20 个对象可被发现；整年 GPKG 只做 HEAD/Range 或受控抽样，不把未点击大包冒充实测。
  - 不能宣称 1949–2026 全国下载已开放，不能宣称 1960 年度下载或审批邮件已上线。
- **现有覆盖/空白**：生产记录已记录 1999-only 范围、Range 1999 206、`If-None-Match` 观察、1960 页零下载链接；当前 `run_e2e.py` 仍以本地 78 年数据为主要假设；`Compare.vue` 的 `fullYearDownloadUrl` 当前未按 `/api/files` 可用年份门禁，属于需要优先回归的用户风险。

## 5. P2 流程回归清单

### P2-01 Guide 与资料目录

- 核对 `/guide/` 标题、5 个页内目录锚点、快速开始三张卡（下载一个地区/下载一整年/查历年变更）与链接；旧站历史文档外链与 `/crowd/`、Zenodo DOI、GitHub 仓库链接可打开或按环境明确不可用；`#early-data`、引用许可、旧站反馈原文存在；不出现已退役文案；不出现内部岛屿/修订标识。现有 `run_e2e.py` 的 `guide_and_years` 部分覆盖，但依赖旧下载文案与旧页面契约，需同步。

### P2-02 年度资料页与图件长尾

- 78 个 `/years/YYYY/` 全部 200、无 404 文案；新增 55 个内容卡所有 `required_page_text` 均出现；59 张 PNG 的 `data-image-sha256`/bytes/尺寸与文件一致；图片懒加载失败有替代文本；1960/2026 等无下载年份不出现下载 API 链接；1999 年页的下载入口与实际合同一致；移动端图片不溢出、图注可读。当前无 55 卡/59 图的全量浏览器或生产 pin 验收。

### P2-03 Changes 长尾

- 年度差异 1950–2026（1949 为空）；无结果、清空筛选、分页前后页、`id` 失效、非法年份、`tab=diff` 旧参数别名；旧分享链接恢复 `view=diffs` 与正确数据源；移动端 390/360 无横向溢出；`ChangeMap` 缩放/复位/图层开关/键盘；`RevisionTimeline` 搜索/类型过滤/排序/展开/加载更多/错误重试。`changes_browser.py` 具备这些覆盖但当前数据缺失。

### P2-04 Compare 长尾与故障

- 交换左右年份、键盘 Home/End/Right、指针拖动分割；全国与单省视野包围盒含十段线；点击左右侧不同年份同代码对照；无同代码记录文案；单年模式隐藏分割手柄；`precision-chip`/计数/仅名录/空几何提示；`compare_r2_focus_failure`、`compare_r2_real_cancel`、`compare_r2_late_answer`、`compare_r2_two_year_export` 四路径。需用 `--only` 或 `CTAMAP_COMPARE_R2_FIXTURE` 显式执行，且 fixture pin 校验通过。

### P2-05 Atlas 可访问性与布局

- 键盘选中/缩放/全图/时间轴、Escape 关闭说明/详情/变更面板、说明对话框焦点陷阱与关闭后焦点恢复、图例与计数不被移动端遮挡、320/360/390 视口、图例新增“边界/十段线（参考）”、`MapCanvas` 单元 aria-label/title、仅名录原始参考开关、1949–1979 参考数据提示、1959 资料受限、1995–1998 R1 已知局限提示。`2920454` 新样式和无障碍标签无浏览器断言。

### P2-06 下载与导出长尾

- 四图层（province/prefecture/county/maritime）分别切换与缺失层提示；`layer=maritime` 共享现代参考、非逐年历史边界说明；批量区间添加/清空/导出列表/复制列表/取消/重试；HEAD 大小计算失败重试；年份卡显示元数据待读取/非原精度不提供链接；移动端区域导出、批量下载弹窗；`UnitCountSummary` 的 1999 真实计数、特殊面单列、不跨级求和；CSV 公式注入防护；宽/高多边形 SVG viewBox。`test_unit_category_summary.mjs`/`test_region_export.mjs`/`unit_export.py` 部分覆盖，但无下载页实际 UI 断言。

### P2-07 静态元数据、错误页与 SEO

- 公开路由 `/`、`/atlas`、`/changes`、`/download`、`/edit`、`/guide`、`/compare` 的 title/description/canonical/OG/Twitter；私有 `/login`、`/clues`、`/review`、`/admin` 为 `noindex,nofollow` 且不输出公开 canonical/OG；未知路由 404；组件懒加载失败显示可重试错误页与返回首页入口；尾斜线/`index.html` 规范化。`811406c` 新逻辑仅经 `qa/test_route_metadata.mjs` 单元测试。

### P2-08 性能与恢复

- Atlas 播放流畅性、年份切换不重复请求、同 scope 复用、缓存 304 零正文复用、未挂载晚到响应丢弃、卸载/切换年份中止、首屏加载进度与“底图与十段线仍可查看”降级提示；`qa/e2e/atlas_playback.py` 可测量但不在默认回归；生产记录仅有观察窗口，不承诺当前或未来性能。

## 6. 现有覆盖矩阵

| 覆盖层 | 现有入口 | 已覆盖 | 主要空白/状态 |
| --- | --- | --- | --- |
| 默认浏览器 E2E | `web-next/qa/e2e/run_e2e.py`（12 场景：home_desktop、search_desktop、atlas_1949、atlas_years、region_export_download、download_1995、edit_proposal、review_flow、guide_and_years、compare_desktop、mobile_home_atlas_edit、mobile_dialogs） | 首页布局、部分搜索、Atlas、区域导出、下载弹窗、属性提交/审核若选择器更新、Guide、Compare 桌面/手机 | 多个旧选择器/旧文案/旧数据合同（见第 7 节）；无真实 1999-only 范围浏览器覆盖 |
| Compare 专项 | `web-next/qa/e2e/compare_r2_regression.py`（4 场景） | 焦点 503 保留图层、真实取消、迟到回答、两年导出 | 默认被 `--only`/`CTAMAP_COMPARE_R2_FIXTURE` 跳过；当前 `c96e77b` 已同步部分断言但未在默认套件跑 |
| 省级范围专项 | `web-next/qa/e2e/province_switch.py` | 点击省下钻保持省、快速切换、跨年、北京 110000 地级→省级保留、显式全国、非法省回退；R7 已补 | 不在默认套件；依赖本地 2026 数据；当前生产记录仍是旧 R6 行为，无 R7 新生产回执 |
| 变更专项 | `web-next/qa/e2e/changes_browser.py` | 事件搜索、详情、边界几何校验、嵌入定位、分享恢复、桌面/手机、修订时间线 | 当前缺 `public/changes/index.json` 与 `diffs/`，脚本阻塞；不是默认套件 |
| 拓扑/编辑专项 | `web-next/qa/e2e/topology_api.py`、`topology_browser.py`、`topology_split.py`、`editor_map_draw_test.py`、`satellite_browser.py`、`island_browser_test.py`、`unit_export.py`、`annual_formats.py`、`quick_shots.py`、`atlas_playback.py` | 拓扑 API/真实拆分/审核回退、编辑绘制、卫星底图、岛屿修订、6 格式导出、历史冒烟、播放测量 | 多处使用旧“属性编辑/边界几何/选择/移动点”选择器；`topology_api` 需 `runtime/edit-layers/2026/...`；`unit_export` 需 `runtime/cloud-release/...`；当前均在本 checkout 阻塞 |
| 组件/合成单元 | `web-next/qa/test_route_metadata.mjs`、`test_web_timeout_retry.mjs`、`test_feature_patch_active_version_ui_cache.mjs`、`test_atlas_native_progressive.mjs`、`test_unit_category_summary.mjs`、`test_satellite_sources.mjs`、`test_topology.mjs`、`test_validate_change.mjs`、`test_region_export.mjs`、`test_native_only_ui.mjs`、`test_unit_exports.py`、`public_annual_formats.mjs`、`public_download_check.mjs` | 路由元数据、超时重试、根版本缓存隔离、Atlas 渐进/计数/cache、单位分类汇总、卫星源、拓扑几何、导出格式、原生-only UI | 不是浏览器；部分需私有公开根/GPKG/GDAL；新功能多只有合成测试 |
| 后端/Worker | `web-next/cloud/test-*.mjs`、`web-next/server/test_*.py`、`web-next/tools/tests/test_*.py` | Worker 路由、年度合同、账户/OTP/GitHub、线索/审核、Topology、admin publish、native updates、发布记录校验 | 不等于真实用户 UI；管理员/登录/clue 写路径无浏览器闭环 |
| 已登记生产验收 | `web-next/docs/releases/be1a17f5-20261220/...r3.json`、`06b9e4ad.../public-release-record.json`、`da69aaf5...`、`be7ddde6...`、304c 观察等 | 目标生产页、1999 单省/下钻/缓存、Compare 1999/2026 北京、万县市仅名录、公开线索读取/回复/匿名边界、auth providers、admin fail-closed、若干页面/图件 pin | 生产源码停留在 `6aa8308`；当前 `811406c` 之后的变化、真实登录/线索写入/OTP、1999-only 首页/Compare 下载边界、新 55 内容卡/59 图、新图例/超时/元数据均无新回执 |

## 7. 现有覆盖空白与脚本失效点

以下按“覆盖空白”而非产品缺陷记录；其中引用具体旧断言用于执行前定位，不在本文修改主线测试。

1. **生产源码与当前代码脱节**
   - 最新公开生产记录目标源码 `6aa8308`；当前 `HEAD` 为 `811406c`，相差 37 个提交。`0bc2d39`（R7 省级保留）、`2920454`（超时/缓存/地图说明）、`e6ef366`（线索线程响应式）、`811406c`（路由元数据）等均无对应版本独立验收回执。
   - 生产记录仍写着旧 `setLevel` 会把显式省重置为 `all`（R6 未应用）；当前代码 R7 已改变该行为。回归时需明确区分“当前代码通过”与“已登记生产版本通过”。

2. **默认 `run_e2e.py` 对当前 UI 已多处过时**
   - 全站快速查找：`search_in_dialog` 仍寻找 `select[aria-label="选择年份"]`（当前 `QuickSearch.vue` 已无年份下拉）；快捷搜索无年请求 `/api/search?q=`，但本地 `server/search.py` 仍要求 `year`，本地 E2E 无法直接复现云端无年搜索行为。
   - 主导航：`home_desktop` 断言 5 项，当前 `App.vue` 有 6 项（新增“提供线索”）。
   - 下载页：旧文案断言“选择年份和格式，下载当年行政区划数据。年度包…”与 `.selection__batch` “省 / 市 / 县三层”；当前是动态年份/图层说明与“十段线 / 省 / 市 / 县分层可选”。`/api/files` 旧断言 78 行且字段恰为 `{year,bytes,version,url}`，与当前原生年度响应（含 `formats`/`precision`/`source`、生产只含 1999）不一致。
   - 属性编辑：旧按钮“属性编辑”当前是“修改属性”；旧 h1“协作修订台”当前是“修改地区信息”；旧标签“边界几何”当前是“边界”；旧成功文案“已提交修订提案 #…”当前是“已提交修改 #…”。`edit_proposal` 及其后 `review_flow` 会先卡在入口。
   - 拓扑编辑：`topology_browser.py` 仍按“选择（1）/移动点（2）/增加点（3）/删除点（4）”找按钮；当前是“选地区（1）/拖点（2）/加点（3）/删点（4）/分割（5）”。
   - 旧编辑器脚本：`island_browser_test.py`、`editor_map_draw_test.py`、`satellite_browser.py`、`map_interactions.py` 仍使用“属性编辑”/“边界几何”等旧文案；`satellite_browser.py` 的保存按钮计数文案也可能与当前模板空格/文本不完全一致。
   - 首页下载断言默认 2026 直接下载链接，但当前生产下载范围仅 1999；该断言只适用于本地完整数据 fixture，不能用于生产范围回归。

3. **缺少浏览器端到端覆盖的用户流程**
   - 登录页完整表单：邮箱验证码步骤、错误/重试/更换/重发、返回地址、退出、未配置/503；GitHub 取消/失败回跳展示。服务端/Worker 合成测试不等于 UI 流程。
   - 线索登录后写入：附件上传校验与大小边界、公开勾选字段、提交失败保留与重试、我的提交状态筛选、跨账号草稿隔离；审核员在线索页处理；公开线程响应式（`e6ef366`）与 44px 触控（`68ad820`）。
   - `/review/` 云端 Access 角色门禁、普通 user 无权限、会话过期重新检测/重新访问；仅本机口令流程有旧 E2E。
   - `/admin/` 浏览器全流程：匿名/非 owner/owner 门禁、二次验证、列表筛选、同意/拒绝/重试/冲突刷新、固定命令复制、短期凭据一次性下载、无敏感值泄漏；当前只有 API/CLI 合成测试和未配置 503 检查。
   - Changes 面板在默认套件完全缺失，独立 `changes_browser.py` 需要当前 checkout 不存在的 `public/changes` 数据。
   - 真实 1999-only 生产范围下的下载页/首页状态：当前仅生产记录里的“1999 GPKG href 可见未点击”和“1960 页面零下载链接”，没有浏览器检查首页 2026 禁用态、下载页只列 1999、批量下载仅 1999、Compare 非 1999 全年链接行为。
   - `Compare.vue` 空/选中状态下的 `fullYearDownloadUrl` 仍直接生成 `/api/download?year=`；不可下载年份存在用户可点击死链风险，现无测试守卫。
   - 大文件下载用户链：1999 整年 GPKG 约 107 MB 从未在生产正式点击；Range/If-Range/断点续传/失败取消/批量目录写入只有 HTTP 观察或合成逻辑，无真实浏览器长流程。
   - 新年度内容卡/图件：当前 55 卡、59 PNG 只有代码生成与旧图件 pin；生产回执 15/15 图件早于 `81e64a6`，缺少 55 卡逐页文本/图件哈希 pin 与窄屏视觉回归。
   - 新路由元数据（`811406c`）仅单元测试 `qa/test_route_metadata.mjs`；未验证真实 `dist` HTML 与客户端切换后的 head，以及 404/错误页在服务端和 Worker 的表现。
   - 新超时重试（`2920454`）仅 `qa/test_web_timeout_retry.mjs` 合成组件测试；无浏览器模拟慢 `/api/files`、HEAD 超时、手动重试后下载链接恢复。
   - 根版本切换 UI 缓存隔离（`2920454`）仅合成测试；无真实浏览器在 `rootVersion` 切换后同页/同年重看路径与计数刷新。
   - 下载页 `UnitCountSummary`（`4177cda`）无浏览器断言，只有纯函数/数据测试。

4. **静态数据/环境阻塞**
   - 本 checkout 无 `web-next/runtime/paths.json`，无 `runtime/edit-layers/2026/...`、无 `runtime/cloud-release/...`，导致 `topology_api.py`、`topology_split.py`、`topology_browser.py`、`unit_export.py`、`qa/test_unit_exports.py`、依赖真实 GPKG 的 `annual_formats.py` 等无法在本 checkout 直接通过；应记录为环境 BLOCKED，不得记为通过。
   - 本 checkout 无 `web-next/public/changes/`，`changes_browser.py` 会阻塞。
   - `qa/e2e/compare_r2_regression.py` 默认不执行，需显式选择；其 fixture pin 与合成根也必须匹配，否则 preflight 失败。

## 8. 建议执行顺序

### 阶段 0：静态合同与快速门禁（无私有数据，先跑）

目的：先排除构建、合同、单元逻辑错误，再进入浏览器。

1. 在 `web-next/` 执行依赖安装与前端构建：`npm ci`、`npm run build:web`；仅静态资源布局/元数据检查不需要 `runtime/`。
2. 运行无数据单元/组件回归：
   - `node --test web-next/qa/test_route_metadata.mjs`
   - `node --test web-next/qa/test_web_timeout_retry.mjs`
   - `node --test web-next/qa/test_feature_patch_active_version_ui_cache.mjs`
   - `node --test web-next/qa/test_atlas_native_progressive.mjs`
   - `node --test web-next/qa/test_unit_category_summary.mjs`
   - `node --test web-next/qa/test_satellite_sources.mjs`
   - `node --test web-next/qa/test_topology.mjs`
   - `node --test web-next/qa/test_validate_change.mjs`
   - `node --test web-next/qa/test_region_export.mjs`
   - `node --test web-next/qa/test_native_only_ui.mjs`
   - `npm run test:annual-contract`（`node --test web-next/cloud/test-native-annual.mjs`）
   - 后端合成组：`node --test web-next/cloud/test-worker.mjs`、`test-accounts.mjs`、`test-clues.mjs`、`test-topology.mjs`、`test-admin-publish-owner.mjs`、`test-mail-tencent-ses.mjs` 等按改动范围执行。
3. 构建产物卫生检查：`python -B qa/release_guard.py`（在 `web-next/`）。
4. 任何失败先停止；不要把合成逻辑失败带入后续浏览器阶段。

### 阶段 1：先修测试夹具（在隔离分支，不提交主线）

目的：让默认浏览器套件对当前 UI 真实有效，否则后续通过率没有意义。

1. 单独分支/临时副本中同步第 7 节列出的过时断言：快速查找无年选择、6 项导航、下载页动态文案/年份范围、属性编辑器“修改属性/修改地区信息/名称代码备注边界/已提交修改”、拓扑工具文案、旧岛屿/卫星/绘制脚本。
2. 对 `run_e2e.py` 明确区分两套运行模式：
   - **完整 78 年本地数据模式**：使用完整只读 fixture，验证 1949/1995/2018 等全功能；
   - **生产 1999-only 范围模式**：用合成/隔离范围响应或只读生产样式 fixture，验证只开放 1999 的页面与链接约束。
3. 快速查找还需处理本地 `server/search.py` 仅支持 `year` 与 `QuickSearch.vue` 无年请求的差异：在隔离环境提供等价无年响应，或明确记录本地搜索场景阻塞，不能用错误响应冒充通过。

### 阶段 2：P0 匿名主流程（桌面 + 手机，先完整数据后 1999-only）

顺序：

1. `P0-01` 首页 → `P0-02` 导航/路由 → `P0-03` 全站查找。
2. `P0-04` Atlas 主图/时间轴/图例 → `P0-05` 单省/层级/全国网络断言（单独运行 `province_switch.py`，并补充“无 all 请求”断言）→ `P0-06` Atlas 检索/详情/仅名录。
3. `P0-07` Compare（含单年与故障路径，先正常后 R2 可选故障）→ `P0-08` 下载页（图层/格式/批量）→ `P0-09` 选区导出 6 格式。
4. `P0-10` Changes（在有 `public/changes` 数据的环境）→ `P0-11` 年度页/Guide（78 页、55 内容卡、59 图）。
5. `P0-12` 移动端/窄屏（390×844、360×780、补充 320 宽度如可用）。
6. 在 1999-only 范围夹具上复跑 `P0-01` 首页、`P0-07` Compare 下载链接、`P0-08` 下载页、`P0-09` 非 1999 年度导出说明、`P0-11` 1960 页零下载链接。

### 阶段 3：P1 写入、权限与故障恢复（隔离临时库，禁止生产写入）

顺序：先 API/服务端合同，再浏览器 UI，最后合成异常：

1. `P1-03` 属性编辑 → `P1-05` 审核页本机口令流程（先用 API 造 seed，避免依赖编辑脚本）→ `P1-04` 拓扑 API/拆分/浏览器/卫星（需真实广东数据与 `runtime/edit-layers`）→ `editor_map_draw_test.py`、`island_browser_test.py`（需隔离构建与真实数据）。
2. `P1-01` 登录页与账户导航（使用合成邮箱/模拟 OTP/GitHub 回跳，不真实发送）→ `P1-02` 线索登录后提交/公开留言/我的提交/审核/响应式线程。
3. `P1-05` 云端角色门禁（构造 `/api/session` 合成响应或隔离 Worker 环境）→ `P1-06` 管理后台门禁/提权/批准/凭据下载（合成 owner 会话，禁止真实发布命令执行）。
4. `P1-07` 超时/取消/重试（浏览器注入慢响应/503，覆盖首页、下载页、HEAD、Compare R2 可选场景）→ `P1-08` 1999-only 承诺边界与 Compare 不可用年份链接。
5. 若数据/环境不可用，记录为 `BLOCKED`（原因：缺 runtime paths / edit-layers / cloud-release / public changes），不要降级成 PASS。

### 阶段 4：P2 长尾、可访问性与性能

1. `P2-01` Guide、`P2-02` 全量年度页/图件哈希、`P2-03` Changes 长尾、`P2-04` Compare 长尾。
2. `P2-05` Atlas 键盘/焦点/窄屏/新图例；`P2-06` 下载/导出长尾与单位汇总；`P2-07` 路由元数据与错误页；`P2-08` 播放/缓存性能观察。
3. 性能与视觉截图需人工复核，不把截图自动生成当通过。

### 阶段 5：发布前复核

1. `P0` 全部通过且无未解释的 `BLOCKED`；任一 P0 失败停止。
2. `P1` 关键写路径/权限/故障恢复通过；未通过项需明确是否阻断发布。
3. 对照最新 `web-next/docs/releases/` 记录确认当前线上范围；若代码已超出已登记生产源码提交，需新的独立验收回执并同步 release record，不得复用旧回执。
4. 记录每条证据：环境（本地隔离/生产样式/生产只读）、数据范围、提交 `HEAD`、运行命令、结果、失败/阻塞原因、是否截图人工复核。

## 9. 建议验收记录模板

每条回归项至少记录：

- 编号与优先级：`P0-xx` / `P1-xx` / `P2-xx`
- 代码基线：`HEAD`、构建产物（如 `dist` 是否隔离构建）
- 数据范围：完整 78 年 / 生产 1999-only / 合成 fixture
- 环境：本地隔离（随机端口、临时 DB、无外网）/ 只读生产双域
- 结果：`PASS` / `FAIL` / `BLOCKED`
- 证据：命令、日志要点、截图路径（相对项目路径）、关键请求（是否出现 `province=all`、是否发生写请求）
- 边界：未覆盖的年份/浏览器/移动端/真实登录/真实 OTP/真实云写入
- 结论归属：仅作本次回归观察，不改写发布记录；上线结论以独立验收与 release record 为准。
