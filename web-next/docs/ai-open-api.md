# CTAmap 开放数据 API 文档（面向 AI / 爬虫 / Agent）

本文件是仓库内的人类可读完整文档，配套对外发布物：

- `public/llms.txt`（面向 LLM 的纯文本入口与可复制示例）
- `public/api/openapi.json`（OpenAPI 3.1 完整定义）
- `public/api/index.json`（机器可读端点索引，`GET /api` 同源提供）
- `public/api/schemas/v1/*.schema.json`（JSON Schema 2020-12 清单与单份 schema）
- `src/views/Ai.vue`（对外 `/ai/` 页面）

规范域名 `https://www.shengshixian.com` 仅用于识别；**调用示例一律以你实际访问的部署 origin 为准**（下文用 `{origin}` 表示）。调用前先探测：`GET {origin}/api` 是否返回 JSON（而非 HTML/404），再确认 `GET {origin}/api/openapi.json` 是否已发布；任一入口不可用时，先确认该部署的版本，不要照抄示例。规范域可能维护中，`ceshi` 测试域可能仍为旧版，**不要假定与本版同一套 API**。OpenAPI 的 `servers` 只保留同源根相对 `'/'`，不把规范域列为调用目标；规范域只在 `canonicalOrigin` 等识别信息中出现。Schema 的稳定 `$id` 是规范标识，不因部署变化；`/api/schemas/v1/index.json` 每个条目另提供同源根相对 `url`（`/api/schemas/v1/<file>`）供直接 fetch。

## 设计原则

1. **公开读取面全开放**：无鉴权、无 UA/来源门槛，任何爬虫、AI、Agent 均可直接读取。
2. **公开站点不再提供账号登录 / OAuth / 注册**；旧登录页面与认证入口已退役，文档与示例不再引用任何登录方式。
3. **留言与贡献提交免登录**：人类与 AI 一视同仁，但每次提交必须填写顶层 `username`（1–60 字符）与 `email`（≤254 字符，合法邮箱形式）。`username` 可公开显示（留言的 `author`），`email` 仅用于必要时回复联系，**永不进入公开响应、列表、URL、草稿或日志**，也不承诺即时发信。 访客提交只在部署配置 D1 `DB` 时接受；未配置时有效提交返回 503，无效内容可在访问 DB 前返回 400。
4. **贡献只进队列、永不自动改正式数据**：提案初始 `pending`，经人工审阅；`triaged` 只是已审阅但未发布，`adopted` 仅在真实发布后出现。
5. **受保护审核专用授权与人工终审**：机器复核走受保护的 `/api/v1/review-queue`（服务端独立配置的 `Authorization: Bearer`，公开 API 不签发）；Agent 只能读取与追加建议，不能做决定；人工终审，`approved` 不等于已发布。公开文档不暴露管理员路径、发信接口与真实凭据。
6. **数据范围以实时接口为准**：可用年份、可下载年份、覆盖率随发布变化，文档中的数字仅为示例；不承诺未配置或未发布的能力。
7. **接口存在不等于当前部署已绑定业务库**：索引或 OpenAPI 中列出端点，只说明契约存在；当前部署仍须绑定对应 D1 `DB`、R2 `DATA`/`ANNUAL_DOWNLOADS`/`CLUE_FILES`、`ASSETS` 等依赖。**访客写入（留言、线索、贡献、编辑/拓扑提案）仅在部署配置 D1 `DB` 时接受**；未配置依赖时，有效读取或访客写入返回 503（如 `intake_unavailable`、`review_unavailable`、`unavailable`），不会入队或假装成功；无效内容可在访问任何绑定前返回 400；审核 Agent 凭据缺失、无效或角色不符返回 403 `review_auth_required`（先于 DB 绑定检查）。客户端不得因错误响应自动携带 Cookie、Bearer 令牌、身份或凭据重试其他主机（规范域、测试域、镜像）；只对当前 origin 按契约处理。

## 机器可读入口

```bash
ORIGIN="${ORIGIN:?请先设置当前部署的 origin}"
curl -fsSI "$ORIGIN/api"
curl -fsSI "$ORIGIN/api/openapi.json"
```

- `GET /api`（同 `/api/index.json`）：端点、schema 与文档链接；`docs`/`llmsTxt`/`openapi`/`schemaIndex` 均为同源根相对路径，按当前部署 origin 解析；`canonicalOrigin`/`testOrigin` 仅作识别；服务端会自动补全 `openapi` 与 `schemaIndex`。
- `GET /api/openapi.json`：OpenAPI 3.1；`servers` 仅含同源相对 `'/'`。
- `GET /api/schemas/v1/index.json`：JSON Schema 清单；每个条目含稳定规范 `$id`（仅识别）与可直接 fetch 的同源根相对 `url`（`/api/schemas/v1/<file>`）。
- `GET /llms.txt`：LLM 摘要与示例；`GET /sitemap-data.xml`：稳定机器入口的站点地图。
- `GET /data-license.txt`：中文纯文本数据许可（CC BY 4.0）；`GET /data-release.json`：本次发布文件版本与 SHA-256 清单。
- 静态公开数据（非 `/api` 路由，由静态资源提供）：`/changes/index.json`（区划变更总索引）与 `/changes/diffs/{year}.json`（逐年邻年快照差异，1950–2026；1949 无差异文件）。

## 公开端点（只读）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/years` | 已发布地图图层的年份数组，按升序。 |
| GET | `/api/catalog?year=YYYY` | 年度目录：`levels` 下按 `province`/`prefecture`/`county` 列出省级范围 `code`、`name`、`count`、`bbox`。内部 `revision` 等不公开。 |
| GET | `/api/search?q=&year=` | 按 `code` 精确或 `name` 子串检索；返回 8 个公开字段，最多 50 条。**建议始终显式传 `year`**：省略 `year` 时若全历史检索索引暂不可用会返回 `503`（并非固定回退到某年）。 |
| GET | `/api/native-features?year=&level=&province=&featureId=&version=` | 原生精度 GeoJSON `FeatureCollection`。`province` 为六位省级代码，`province` 层级可用 `all`（局部覆盖根会以 409 拒绝）；`featureId` 取单要素。支持更新根的部署中，`version` 为可选的 64 位十六进制更新版本；其他数据根或预览代理对该参数的支持以实际部署为准。 |
| GET | `/api/features` | 在采用本仓库 Cloud Worker 对应路由的部署中，兼容转发至 `/api/native-features`；本机预览的旧端点可能由独立 catalog 路由提供，不保证等价。 |
| GET | `/api/native-features-meta?year=&level=` | 契约元数据；`year` 与 `level` 须同时提供或同时省略；带 `year`+`level` 时，`bboxScopes`（省级 WGS84 外包框）和 `levelCounts`/`catalogueOnly`/`scope000000` 等字段是否提供取决于数据根与部署实现，须检查实际响应。 |
| GET | `/api/map-catalog?year=&level=` | 外部已发布（Zenodo）图层元数据与下载链接。 |
| GET | `/api/files` | **实际已发布下载**的年份与格式清单（可能远少于地图年份）。`?year=` 取单年。 |
| GET | `/api/download?year=&format=&layer=` | 流式下载年度整包或单图层。`format` 取 `gpkg`/`shp`/`kml`/`geojson`（缺省 gpkg）；`layer` 取 `maritime`/`county`/`prefecture`/`province`；支持 `Range`/`If-Range` 断点续传。 |
| GET | `/api/v1/regions?year=&level=&province=&code=&q=&featureId=&format=&limit=&cursor=` | 行政区划查询：每次固定一个 `(year, level, province)` 范围；`format=json`（默认，无几何）/`geojson`（原始坐标）/`csv`（UTF-8 BOM）。 |
| GET | `/api/v1/events?code=&name=&featureId=&province=&level=&type=&year=&fromYear=&toYear=&limit=&cursor=` | 已公开区划变更事件查询；至少一个区域/时间选择器；`name` 精确匹配（含历史名/今名）；`cursor` 绑定查询与索引版本。 |
| GET | `/api/clues/public` | 公开留言（仅 `status=accepted`），`limit`（1–100，默认 20）/`offset`/`threads=1` 分页，响应为 `{items, nextOffset}`；`author` 为公开用户名，`email` 永不返回，匿名响应 `sourceUrl` 恒为 `null`。 |
| GET | `/api/reviews?status=accepted` | 已采纳属性修订列表；仅 `accepted` 匿名可读。 |
| GET | `/api/topology?year=&level=&province=` | 叠加已采纳拓扑修订的要素集合（只读 GET，响应含 `reviewedOverlay` 报告）。`province` 在 `province` 层级**必须为 `all`**；`prefecture`/`county` 层级用六位省级代码。 |

公开只读端点支持 `CORS`（`Access-Control-Allow-Origin: *`、`OPTIONS` 预检 204）与 `HEAD`（同状态/头部、无响应体）。带 `Cookie`/`Authorization` 的请求不返回 ACAO 且 `no-store`。

## 口径：代码、层级、年份、featureId、同码异地、地理范围

- **省/地/县代码**：`level` 取 `province`（省级）|`prefecture`（地级）|`county`（县级）。`code` 为六位行政区划码，未知为 `null`；`provinceCode` 为所属省级六位代码（`000000` 为载体范围），`provinceName` 为所属省级名称。**禁止**从现代码前缀派生历史代码；代码只在对应 `year` 的记录中按字面值有效。
- **featureId**：稳定要素标识（1–256 字符）。`/api/native-features?...&featureId=` 取单要素；`/api/v1/regions?featureId=` 精确查单条；`/api/v1/events?featureId=` 查该绑定侧的事件；`POST /api/v1/contributions` 的 `target.featureId` 用于定位提案对象。不要从名称或代码推算 `featureId`。
- **别名**：采用本仓库 Cloud Worker 对应路由的部署中，`/api/features` 转发至 `/api/native-features`；本机 Python 预览中旧 `/api/features` 由独立 catalog 路由提供，本机原生接口可使用 GPKG 数据根，两者不能假定等价。具体以目标部署的路由和数据根为准。地名没有模糊/自动别名表：`/api/search` 对 `name` 做子串匹配；`/api/v1/events?name=` 对当前名、`beforeName`、`afterName` 与已绑定快照名做**精确**匹配，命中位置由 `match.nameMatch`/`match.nameMatches` 标明（如「巴中地区」与「巴中市」可命中同一条事件，分别标记 `before-declared`/`subject` 等）。`/api/v1/regions?q=` 仅为名称子串文本检索，不解析身份。
- **年份**：图层 `year=YYYY` 表示 YYYY-01-01 00:00（YYYY−1 年末）状态，如 2026 图层 = 2025-12-31 状态。**1949 例外**：建国初期分区名义快照，日期口径待核，不宜与其他年份直接比较。
- **同码异地**：同一六位代码在不同年份可能对应不同归属/地域，禁止只按 `code` 跨年拼接；请同时带 `year`、`level`、`province` 与 `featureId`。同一 `(year, level, province)` 内一个代码也可能对应多条记录（覆盖载体或历史重复）：`/api/v1/regions` 全部返回并置 `duplicateCode: true`（`duplicateCodes`/`duplicateCodeListingComplete`）；`/api/v1/events` 明确区分 `before`（`year-1` 快照）与 `after`（`year` 快照）及 `sideYears`，代码可能只匹配 `before-bound`/`after-bound`/`before-declared`/`after-declared` 的某一侧。
- **地理范围**：`/api/catalog` 的 `bbox` 及 `/api/native-features-meta` 在提供时的 `bboxScopes` 给出省级 WGS84 外包框；没有任意点/多边形查询参数。按地区取子集用 `year`+`level`+`province`（可加 `featureId`）调用 `/api/v1/regions` 或 `/api/native-features`，或下载年度整包后本地裁剪。

## 行政区划查询（GET /api/v1/regions）

一次请求固定一个 `(year, level, province)` 范围，直接读取已发布原生根；不合成几何、不补面。

```bash
# JSON 列表（无几何）；分页用 page.nextCursor
curl -s "$ORIGIN/api/v1/regions?year=2024&level=county&province=110000&limit=20"
# 原始坐标 GeoJSON
curl -s "$ORIGIN/api/v1/regions?year=2024&level=county&province=110000&format=geojson" -o beijing_2024_county.geojson
# 属性 CSV（UTF-8 BOM，固定列）
curl -s "$ORIGIN/api/v1/regions?year=2024&level=county&province=110000&format=csv" -o beijing_2024_county.csv
```

- 必填：`year`（1949–2026）、`level`（`province|prefecture|county`）、`province`（六位省级代码；仅 `level=province` 时可用 `all`）。可选：`code`（六位，字面值精确）、`q`（1–64 字符；`name` 大小写不敏感子串，或完整 `featureId` 精确）、`featureId`（精确，不含斜杠/空白）、`format`（`json` 默认|`geojson`|`csv`）、`limit`（1–100，默认 20）、`cursor`（上一页 `page.nextCursor`）。未知/重复参数 400 `invalid_request`。
- `format=json`：`regions[]` 每项 `schema:"ctamap.region.v1"`+`featureId, code, name, level, provinceCode, provinceName, year, kind, catalogueOnly, duplicateCode, geometryAvailable, codeSource:"record"`；无几何。JSON 行也返回 `positioningStatus`、`positioningForbidden` 与 `positioningAuthorized`。
- `format=geojson`：`FeatureCollection`；`features[].geometry` 逐字保留原始坐标（不抽稀/不量化）；`properties` 包含 8 个公开字段、`catalogueOnly`、`duplicateCode` 和下述 3 个定位字段；`geometryPrecision:"original-source-coordinates"`。
- `format=csv`：`text/csv; charset=utf-8`（BOM + CRLF + `Content-Disposition` 附件），列 `featureId,code,name,level,provinceCode,provinceName,year,kind,catalogueOnly,geometryAvailable,duplicateCode,positioningStatus,positioningForbidden,positioningAuthorized`；以 `= + - @` 开头的单元格做公式注入防护；CSV 页同样带 `X-CTAmap-Next-Cursor` 与 `Link rel="next"`。
- **定位限制**：`positioningStatus` 为四态：`source-geometry`、`catalogue-only`、`display-only`、`unavailable`（`positioning.states` 同序）；判定优先级为 `catalogue-only` > 缺图 `unavailable` > `display-only` > `source-geometry`。该标记覆盖同版 1980–1989、1997 年已核实的 212 个地级辅助面。未标记的轮廓仍需结合当年来源核实。`display-only` 仅在同一年、同一层级（prefecture）、同一 `featureId` 精确匹配时生效；其几何可读、可供展示，但**不得用于真实行政区划定位或当作真实边界**（`positioningForbidden:true`、`positioningAuthorized:false`）。`catalogue-only`（名录成员）与 `unavailable`（该年无几何）优先于 `display-only`；名录成员即使 `geometryAvailable:true`，也不得用于定位或当作真实边界。`source-geometry` 仅表示该年度存在原始坐标，**不授予任何定位或边界授权**；`positioningAuthorized` 在所有状态下恒为 `false`。
- **封套计数与 1954 江苏示例**：封套 `positioning` 的计数层级：`positioning.counts` 是对象，含 `source-geometry`、`catalogue-only`、`display-only`、`unavailable` 四个键；`positioning.displayOnlyCount` 与 `positioning.counts` 同级（不在 `counts` 内），其数值等于 `positioning.counts['display-only']`；`positioning.catalogueOnlyCount` 等于 `positioning.counts['catalogue-only']`，`positioning.noGeometryCount` 等于 `positioning.counts['unavailable']`，`positioning.positioningForbiddenCount` 为四态中非 `source-geometry` 的总数，`positioningAuthorizedCount` 恒为 0。**`positioning.noGeometryCount` 是 `unavailable` 状态计数，不是原始 `geometry:null` 行数**：1954 江苏县级 114 行中，11 行为 `catalogue-only`（9 行仍带轮廓、2 行 `geometry:null`），103 行为 `source-geometry`；因 `catalogue-only` 优先，这 2 条无几何仍计入 `catalogue-only`，故该范围 `positioning.counts['catalogue-only']=11`、`positioning.counts['unavailable']=0`、`positioning.noGeometryCount=0`、`positioning.counts['display-only']=0`、`positioning.displayOnlyCount=0`（原始无几何行数为 2）。封套另含 `matched`、`states`、`forbiddenIds`（最多 20 条）与 `forbiddenIdsComplete`。
- 排序与分页：按 `(code, featureId)` 稳定排序；`page` 含 `limit/offsetStart/returned/matched/complete/nextCursor/order`，`complete:false` 表示还有下一页。所有格式响应头：`X-CTAmap-Root-Version`、`X-CTAmap-Precision: native`、`X-CTAmap-Data-Scope`、`X-CTAmap-Regions-Schema`、`X-CTAmap-Page-Limit`、`X-CTAmap-Page-Returned`、`X-CTAmap-Page-Matched`、`X-CTAmap-Page-Complete`，以及仅在还有下一页时的 `X-CTAmap-Next-Cursor` 与 `Link: </api/v1/regions?...&cursor=...>; rel="next"`。`cursor` 绑定查询条件与 `rootVersion`；查询变更或数据版本更新后旧 cursor 返回 400 `invalid_request`（regions 把游标错误统一映射为 `invalid_request`）。
- 错误：400 `invalid_request`（含游标无效/不匹配/版本过期）；404 `not_found`；405（`Allow: GET, HEAD`）；409 `partial_coverage_nationwide_unavailable`；413 `too_large`（范围读取超过 64 MiB 上限）；503 `unavailable` 或 `corrupt`。
- `capability` 仅指向 `/api/download` 参数契约与 `/api/files` 查询入口（`availability:"unverified"`），不保证某年可下载。

## 事件查询（GET /api/v1/events）

回答「某地区在某段时间发生过哪些已公开区划变更」。成功响应 `ok:true`、`schema:"ctamap.region-events.response.v1"`，含 `events`、`page`、`coverage`、`resultNotice`，空结果附 `absence`。

```bash
curl -s "$ORIGIN/api/v1/events?code=511900&limit=20"
curl -s "$ORIGIN/api/v1/events?name=巴中地区"
curl -s "$ORIGIN/api/v1/events?province=510000&fromYear=1995&toYear=2005&limit=1"
# 接着用上一页 page.nextCursor 翻页（原样回传）：
curl -s "$ORIGIN/api/v1/events?province=510000&fromYear=1995&toYear=2005&limit=1&cursor=<NEXT_CURSOR>"
```

- 参数（每个至多一次）：`code`（六位，字面值精确）、`name`（1–64 字符，精确含历史名）、`featureId`（绑定侧精确）、`province`（六位代码或省级名称，精确）、`level`、`type`、`year`、`fromYear`/`toYear`（闭区间，不能与 `year` 同用，`fromYear ≤ toYear`）、`limit`（1–100，默认 20）、`cursor`。至少一个 `code|name|featureId|province|year|fromYear|toYear`；`level`/`type`/`limit` 不能单独作为选择器。
- 语义：`before` 属 `year-1` 快照、`after` 属 `year` 快照；未唯一绑定的一侧为 `null`（`identityBinding` 标明 `before/after/both/neither`），不做名称/代码相似度推断；`year` 为变更生效后的首个年度快照，`when.calendarDate` 恒为 `null`。
- 分页：`page.hasMore`/`page.nextCursor` 原样回传；cursor 绑定规范化查询与索引/源内容摘要；查询变更或索引修订后旧 cursor 返回 400 `invalid_cursor`，请从第一页重查。
- 覆盖与缺测：`coverage.mode` 为 `indexed`（预构建索引）或 `degraded`（仅有公开 `changes/index.json` 时的有界扫描）；`coverage.eventYears.missingYears` 与 `requestedYearsWithoutPublishedEvents` 列出无已公开事件的年份。**空结果不等于没有区划调整**（`absence.provenNoAdministrativeChange=false`）；无源返回 503 `event_index_unavailable`，不会用空 200 冒充。
- 响应头：`X-CTAmap-Event-Mode`、`X-CTAmap-Event-Index-Version`。错误：400 `invalid_query`/`invalid_cursor`；405（`Allow: GET`）；503 `event_index_unavailable`/`corrupt`/`unreadable`。

## 字段字典（要素 `properties`）

公开要素只暴露以下固定字段：

- `featureId`：稳定要素标识（1–256 字符）；贡献提案用它定位要素。
- `code`：六位行政区划码，未知为 `null`。
- `name`：行政区划名称。
- `level`：`province` | `prefecture` | `county`。
- `provinceCode`：所属省级六位代码（`000000` 表示载体范围）。
- `provinceName`：所属省级名称。
- `year`：图层年份，整数 1949–2026。
- `kind`：已登记要素类别；字面值「覆盖载体」表示非行政单位的覆盖载体行。
- `geometry`：GeoJSON `Polygon`/`MultiPolygon`，或 `null`（空几何按原样保留）。

`/changes/index.json` 每项字段：`id, year, title, type, province, name, code, level, source, beforeName, beforeCode, afterName, afterCode, before, after`。`before`/`after` 为公开检索记录（同上述 8 字段）或 `null`。

## 下载与导出

- `/api/files` 只列出**已发布下载**年份，当前公开下载年份可能远少于地图年份；**请勿假设全量 78 年均能下载**，以 `/api/files` 实时返回为准。先取 `/api/files`，再按其返回的 `url`/`year` 下载。
- 年度整包：`gpkg` 单文件；`shp`/`kml`/`geojson` 为 ZIP（含省市县三级）。
- 单图层：`layer=maritime|county|prefecture|province`；显式 `layer` 缺失时不回退整年包。
- 断点续传：`Range` + `If-Range`（强 `ETag` = 内容 SHA-256），仅支持单区间；越界返回 416；可用 `HEAD` 取下载元数据。
- 地区子集：GeoJSON 用 `/api/v1/regions?format=geojson`（或 `/api/native-features`）；CSV 用 `/api/v1/regions?format=csv`。若需自定义列，可从原生 GeoJSON 在本地导出（标准库即可）：

```bash
curl -s "$ORIGIN/api/native-features?year=2024&level=county&province=110000" \
  -o beijing_2024_county_native.geojson
python -c "import json,csv,sys; g=json.load(open('beijing_2024_county_native.geojson',encoding='utf-8')); w=csv.writer(sys.stdout); cols=['featureId','code','name','level','provinceCode','provinceName','year','kind']; w.writerow(cols); [w.writerow([(f.get('properties') or {}).get(c) for c in cols]) for f in g.get('features',[])]" > beijing_2024_county_native.csv
```

- 精度 / 缺测 / 版本：几何为原生精度（`precision:"native"`），不以简图替代；`coverage` 与 `bboxScopes` 说明实际覆盖，缺测如实为 `null`/覆盖字段，不补造；大范围（如全国地/县级）会被拒绝（409/413），请按省/层级缩小。小型 JSON 响应带强 `ETag`；`rootVersion` 或 `ETag` 变化即表示版本更新。

## 匿名留言与线索（免登录）

无需账号、会话或登录；每次提交必须带顶层 `username`（1–60 字符，不得含控制字符、不得为邮箱形式、不得冒充官方/管理员等）与 `email`（≤254 字符，合法邮箱形式）。`username` 会在公开留言中作为 `author` 显示；`email` 仅用于必要时的回复联系，**绝不进入公开响应、列表、URL、草稿或日志**，提交页不承诺即时邮件通知。POST 仅接受同源请求：非浏览器客户端请显式发送 与部署相符的 `Origin`，且不要带跨站 `Sec-Fetch-Site`；失败响应为 `{ "error": "..." }`。

```bash
# 公开留言（JSON）→ 201 { "sourceKey": "message:<uuid>" }
curl -s -X POST "$ORIGIN/api/clues/public" \
  -H 'Content-Type: application/json' \
  -H "Origin: $ORIGIN" \
  -d '{"username":"地理爱好者","email":"reader@example.com","body":"1999 年该县边界与 1998 年相比有调整，建议核对。","source":"公开资料"}'

# 私密线索（multipart，可带单个附件 ≤16 MiB）→ 201 { "id": 123 }
curl -s -X POST "$ORIGIN/api/clues" \
  -H "Origin: $ORIGIN" \
  -F 'username=地理爱好者' -F 'email=reader@example.com' \
  -F 'description=补充一份县界变更依据' \
  -F 'year=1999' -F 'level=county' -F 'province=110000' \
  -F 'file=@evidence.pdf'
```

- `POST /api/clues/public` 字段：`username`、`email`、`body`（1–5000）、可选 `source`（≤1000）、`sourceUrl`（≤2000）；成功 201 `{sourceKey}`。`GET /api/clues/public` 维持原线程/分页字段（`sourceKey, body, author, time, source, sourceUrl=null, parentSourceKey`；`threads=1` 时按顶层线程返回）。
- `POST /api/clues` 为 multipart：必填 `username`、`email`、`description`（1–20000）；可选 `source`、`year`、`level`、`province`、`featureId`、`name` 与单个 `file`（≤16 MiB；ZIP/7z/RAR/GeoJSON/JSON/GPKG/PDF/PNG/JPEG）；如需申请公开投影可附 `publicRelease=1` 与 `publicBody`/`publicAuthor`/`publicTime`/`publicSource`（仍需审核）。成功 201 `{id}`；私密线索与附件不会出现在任何公开列表或公开 URL。校验/格式 400、超限 413、媒体类型 415、来源不符 403、服务不可用 503。

## 贡献 / 编辑提交 API（免登录，username+email 必填，只进 pending）

`POST /api/v1/contributions`：

- 无需登录；顶层 `username`、`email` 必填（校验规则同匿名留言）；旧的自由文本 `contact` 字段已停用（传非空值返回 400 `invalid_contact`）。请求体 ≤64KB（超出 413 `payload_too_large`）；`Content-Type` 非 `application/json` 返回 415。
- 只会生成 `status: pending` 的提案，由人工审阅后决定是否采纳，**永不自动改正式数据**。`field` 取 `name` | `code` | `note`；几何改动不在此端点范围。`field=code` 时 `newValue` 须为 1–6 位数字字符串。
- **`evidence` 必填**：1–10 条，每项含 `title` 与 http(s) `url`（不得带凭据/片段/token 等参数），`locator` 可选；`reason` ≤2000、`newValue` ≤500；`reason`/`evidence` 不得写入提交人邮箱。`agent` 为可选对象（服务端归一化为标签字符串后回显）。
- 可选 `Idempotency-Key` 头（≤128 字符）实现幂等：相同键且内容相同重放 200（`idempotentReplay:true`）；相同键不同内容 409 `idempotency_conflict`；相同内容重复提交 409 `duplicate`（带 `existingId`）；新建 201。参数/证据/联系方式 400；服务不可用/未初始化 503。

以下 `EX_ID`、邮箱、修改值和证据仅为占位示意；调用前从目标部署的查询结果取得同范围真实 `featureId`，填写真实联系方式与具体可核验证据。`target` 必须且只能包含 `year`（1949–2026）、`level`、六位 `province` 和 `featureId`（1–128 字符），其中 `province` 层级也使用六位代码。`reason` 和 `newValue` 均必填且非空。

请求体示例：

```json
{
  "schema": "ctamap.contribution.v1",
  "username": "地理爱好者",
  "email": "reader@example.com",
  "target": { "year": 2024, "level": "county", "province": "110000", "featureId": "EX_ID" },
  "field": "name",
  "newValue": "新名称",
  "reason": "依据 2024 年民政部公告（正文第 3 条）。",
  "evidence": [{ "title": "民政部公告", "url": "https://www.mca.gov.cn/", "locator": "正文" }],
  "agent": { "name": "demo-agent", "model": "demo-model", "version": "1.0.0" }
}
```

curl 示例：

```bash
curl -fsS -X POST "$ORIGIN/api/v1/contributions" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-2024-110000-1' \
  -d '{"schema":"ctamap.contribution.v1","username":"地理爱好者","email":"reader@example.com","target":{"year":2024,"level":"county","province":"110000","featureId":"EX_ID"},"field":"name","newValue":"新名称","reason":"依据官方公告","evidence":[{"title":"民政部公告","url":"https://www.mca.gov.cn/","locator":"正文"}]}'
```

查询：

- `GET /api/v1/contributions/{id}` — 读取单条公开回执。
- `GET /api/v1/contributions?status=pending` — 按状态列出（`pending`/`triaged`/`adopted`/`rejected`；省略 `status` 默认 `pending`，其它值 400 `invalid_status`）。支持 `status`、`limit`（1–50，默认 20）与 `cursor`（上一页 `nextCursor`，无 `offset`）；其它参数返回 400 `invalid_query`。响应 `{status, limit, items, nextCursor}`。
- 响应只含公开字段：`id、status、field、target、newValue、reason、agent（归一化标签字符串或 null）、createdAt`；`email/username/evidence/license` 与审阅者内部字段永不回显。
- 状态语义：`pending`（待审）；`triaged`（已审阅但**未发布**）；`adopted`（仅在真实发布后出现，不等于审核通过）；`rejected`（未采纳）。提交者无需登录，也不应期待自动采纳。
- **两个 ID 不可混用**：`POST /api/v1/contributions` 成功响应顶层的 `id` 用于 `GET /api/v1/contributions/{id}`（列表分页请使用响应中的 `nextCursor`）。受保护的审核条目使用另一个 `item.id`，**必须**先从 `GET /api/v1/review-queue` 的 `items[].id` 取得，再用于 `/api/v1/review-queue/{id}` 或 `/{id}/advice`。不要猜前缀（如 `q-`），也不要把公开回执 ID 拿去调审核面（或反之）。

## 编辑提案：属性 / 几何 / 拓扑（免登录，只进 pending）

`POST /api/proposals`（属性或几何）与 `POST /api/topology`（拓扑）同样免登录，但顶层 `username`（1–60）与 `email`（≤254）必填并仅私有保存；两者都只进入隔离的 `pending` 审阅队列，**绝不直接改正式数据**。提交请使用站点的规范 HTTPS 域名。服务端优先使用 `AUTH_ORIGIN`，未设置时使用 `PUBLIC_ORIGIN`。两者并存时只接受规范来源。非浏览器客户端可省略 `Origin`，如提供 `Origin` 或 `Referer` 则必须同源，跨站提交会被拒绝。未配置有效的 `PUBLIC_ORIGIN` 时返回 503。保存返回的提案编号，可在[查询修改提案进度](/clues/#proposal-receipt)中复查。

```bash
curl -s -X POST "$ORIGIN/api/proposals" \
  -H 'Content-Type: application/json' -H "Origin: $ORIGIN" \
  -d '{"username":"地理爱好者","email":"reader@example.com","year":2024,"level":"county","province":"110000","featureId":"EX_ID","field":"name","newValue":"新名称","reason":"依据公告","source":"民政部公告 2024"}'

```

- `POST /api/proposals` 键集合封闭且全部必填（缺少或多余键 400）：`username,email,year,level,province,featureId,field,newValue,reason,source`。`province` 为六位代码，`featureId` 为 1–64 个 `A-Za-z0-9_.:-` 字符；`reason` 非空且 ≤1000，`source` 非空且 ≤200，作为单条证据标题。`field` 取 `name`（≤120）/`code`（≤64，`A-Za-z0-9_-`）/`note`（≤2000 多行，但统一队列实际限制 ≤500）/`geometry`（`newValue` 必须是 Polygon/MultiPolygon 的 JSON **字符串**，仅含 `type`/`coordinates`；环闭合、≤10 万点，坐标为二维或三维有限数字且经纬度有效）。请求体上限 4,000,000 字节，几何字符串上限 2,000,000 字节、队列序列化 `newValue` 上限 512 KiB（超后者返回 400）；存储行也有 1,900,000 字节限制。目标 `featureId` 必须存在于该 `year/level/province`（否则 404）；展示专用地级辅助面不能直接编辑（400）；基线或重复提交冲突返回 409；成功 201 `{proposal:{id,…status:"pending"}}`，`field=geometry` 时 `geometryVerified:false`（未拓扑核验、未并入基线）。
- `POST /api/topology` 必填 `username,email,year,level,province,selectedId,ops(非空数组),versions(对象),reason(≤1000),source(≤200)`。服务端载入该范围已验证原生基线并回放 `ops`：非法操作、未知 ID、非法版本或无效几何返回 400，缺失或过期的受影响要素版本、回放后要素与基线不一致返回 409；序列化后 >1,900,000 字节 413；空 `ops`/非对象 `versions` 400。成功 201 `{id,status:"pending"}`，绝不写 published 数据；需受保护人工终审 + 真实发布后才可能生效。`GET /api/topology` 仍是公开只读（叠加已采纳拓扑修订）。
- `ops` 接受 1–100 项，每项必须有 `type` 且只能带对应字段：`move` 使用 `from`/`to`，`insert` 使用 `edge`/`point`，`delete` 使用 `from`，`split` 使用 `line`/`name`/`code`/`newId`。点为二维数字数组；插点须位于选中要素的实际边内部，移动/删除点须为选中要素的节点；这些编辑要求相关边被同范围邻面完整共享。拆分 `newId` 须为 `new:` 加 UUID 格式，名称或非空代码不得与同年同级要素重复。先从 `GET /api/topology` 读取相同范围及 `properties.version`，为所有受影响的现有要素（包括邻接变化的要素）提供版本；未知 ID 或非法版本为 400，缺失或过期版本为 409。当前队列接收六位省级范围，拓扑投稿使用地级或县级；展示专用地级辅助面作为选中或受影响要素会被拒绝。回放所得 `newValue` 序列化后还受 512 KiB 队列上限约束，超限返回 400。
- **编辑稿回执与审核入口**：这两个端点返回的 `id` 是编辑投稿 id（`q-<uuid>` 形状但不可据此猜测）；可用 `GET /api/v1/contributions/{q-<uuid>}` 取最小状态回执 `{id,status,kind,version,createdAt,updatedAt}`（无正文、无联系方式；`status` 取 `pending|advised|approved|rejected`）。匿名 v1 回执仍使用原样返回的裸 ID。授权审核调用统一从队列 `items[].id` 取值，即使编辑回执与队列条目的 ID 字面相同。

## 受保护审核与人工终审

- 公开站点不提供账号登录、OAuth、注册或公开密钥签发。审核/复核面使用服务端独立配置的专用授权（`Authorization: Bearer`），公开文档不暴露管理路径、发信接口或任何真实凭据。**`/api/v1/review-queue*` 缺少、无效或角色不符的专用凭据返回 403 `review_auth_required`**（该判定先于 DB 绑定检查）；凭据有效但审核存储未绑定时返回 503 `review_unavailable`。其他需要账户/会话的受保护读取保留各自原有状态码，不套用本条。
- 审核 Agent 的受保护队列为 `/api/v1/review-queue`：
  - `GET /api/v1/review-queue?status=pending&kind=attribute&limit=20`：队列示例；`status` 可选 `pending`、`advised`、`approved`、`rejected`、`all`，`kind` 可选 `attribute`、`geometry`、`topology`、`message`，`limit` 为 1–50；各参数最多一次，省略时状态默认为 `pending`、条数默认为 20。响应 `{items, nextCursor}`，下一页仅在 `nextCursor` 非 null 时传 `cursor`，不要传空游标。
  - `GET /api/v1/review-queue/{id}`：条目与历史建议 `{item, advices}`。
  - `POST /api/v1/review-queue/{id}/advice`：使用 `Content-Type: application/json`，请求体最多 32 KiB，只允许 `advice`、`confidence`、`rationale`、`evidence`；前三项必填，分别为 `support|oppose|insufficient`、0–1 的数字、1–4000 字符非空文本。可选 `evidence` 为 0–10 项，每项仅含必填非空 `title`（≤400）及可选 `url`（http(s)，≤2048，不含凭据、片段或敏感参数）/`locator`（≤200）；可选 `X-Agent-Label` 最长 200 字符。成功 201 `{advice, item}`。受保护接口不提供跨域 CORS，服务端调用须使用已配置的审核 Agent 专用 Bearer 凭据。

    ```json
    {"advice":"insufficient","confidence":0.5,"rationale":"现有依据不足，请补充原始公告。","evidence":[]}
    ```
  - 建议只追加到不可变历史，首次建议将 `pending` 置为 `advised`，保留决策版本，交由人工终审；已结束审核返回 409 `state_conflict`；Agent 不能做决定（`/decision` 返回 403）。建议内容不得包含提交人邮箱。
- 人工终审（受保护后台，不在公开文档细节内）：仅人工管理员可 `approve`/`reject`/`revert`，带乐观版本锁；`approved` 只表示进入待发布队列，**不等于已发布**；只有真实发布流程才改变正式数据。审核队列不返回提交人 `email`/`username`；联系方式只存在于私有表，公开面无法读取。

## 错误模型

公开端点返回稳定的错误码集合（见 `public/api/schemas/v1/error.schema.json`）：`invalid_request`、`not_found`、`not_built`、`method_not_allowed`、`conflict`、`partial_coverage_nationwide_unavailable`、`too_large`、`uri_too_long`、`unsupported_media_type`、`range_not_satisfiable`、`rate_limited`、`unavailable`、`corrupt`、`history_index_unavailable`、`duplicate`、`invalid_query`、`invalid_cursor`、`review_auth_required`、`review_unavailable`、`intake_unavailable`、`event_index_unavailable`、`event_index_corrupt`、`event_index_unreadable`、`event_index_degraded_too_large`，以及贡献/联系方式细分码 `invalid_schema`、`invalid_target`、`invalid_field`、`invalid_value`、`invalid_evidence`、`invalid_agent`、`invalid_contact`、`invalid_username`、`invalid_email`、`invalid_status`、`invalid_limit`、`invalid_idempotency_key`、`idempotency_conflict`、`payload_too_large`。请按 HTTP 状态与 `code` 分支，**不要解析固定中文文案**。其中 `review_auth_required` 在 `/api/v1/review-queue*` 对应 HTTP 403（凭据缺失/无效/角色不符）；凭据有效但审核存储未绑定为 503 `review_unavailable`。

注意：部分只读端点（`/api/catalog`、`/api/search`、`/api/clues/public`、`/api/topology` 等）的 4xx 错误体可能**只有 `{"error": "..."}` 而没有 `code` 字段**；跨端点请以 HTTP 状态为主、`code` 为辅。`/api/v1/regions`、`/api/v1/events` 与贡献端点通常同时带 `code`。

## 跨域（CORS）与缓存

- 公开只读端点（`/api/years`、`/api/catalog`、`/api/search`、`/api/native-features`、`/api/features`、`/api/native-features-meta`、`/api/map-catalog`、`/api/files`、`/api/download`、`/api/topology`、`/api/v1/regions`、`/api/v1/events`、`/api/clues/public` 的 GET、`/api/reviews?status=accepted`、`/api/v1/contributions` 的 GET、`/api`、`/api/openapi.json` 等）对任意来源返回 `Access-Control-Allow-Origin: *`；`OPTIONS` 预检返回 `204`。
  - 带 `Cookie`/`Authorization` 的请求视为有身份请求：即使命中公开端点也**不返回** ACAO，并强制 `no-store`。
  - `/api/download`（流式二进制）与 `/api/topology`（大体量要素集）的匿名 GET/HEAD 返回 ACAO `*`，但响应仍为 `no-store`（无共享缓存），下载仍带用于断点续传的强 `ETag`。
  - 留言/线索的 `POST /api/clues/public`、`POST /api/clues` 不是任意来源可调用：必须同源 `Origin`（见上）。
- `HEAD`：公开检索、下载和机器文档端点支持 HEAD（同状态/头部、无响应体）；`POST` 与受保护端点不接受 HEAD。
- 响应缓存：小型 JSON 只读端点带强 `ETag`（`Cache-Control: public, max-age=60`；`/api/native-features` 为 30；文档端点 300）；大体量/流式响应为 `no-store`。请在 `rootVersion` 或 `ETag` 变化时失效本地缓存。
- 本项目**未承诺任何速率上限**（无 `rate_limited` 主动限流策略对外发布）；仍请合理控制请求频率。

## 速率与署名

- 公开数据可自由读取；请合理控制请求频率、遵守 `/robots.txt`。
- 按 CC BY 4.0 要求署名并附许可链接、说明修改，例如“来源：CTAmap 中国时序行政区划数据集（https://www.shengshixian.com，CC BY 4.0）”。
- AI 训练/内容使用保持中性：数据公开可访问，请自行遵守适用法律。

## 许可与引用

本站 1949–2026 团队修订公开版的项目原创部分采用 CC BY 4.0 发布，允许复制、分发、修改与商业复用；须署名、附许可链接并说明修改。第三方材料（含共享现代十段线等）不在本许可范围，按其原声明处理。中文纯文本许可与第三方例外见 `/data-license.txt`，各下载文件版本与 SHA-256 以 `/data-release.json` 为准。网站代码采用 MIT License，不适用于数据内容。

本许可仅覆盖项目组有权许可的内容，不扩展第三方权利，不承诺任何第三方独占权；旧 Zenodo 记录 v2.0（2000–2026）及历史原版不追溯适用；早期包内“研究预览”“仅限下载”等历史文本与本次团队授权冲突的，以本次团队授权为准。引用与许可说明见 `/guide/#citation`。

## 与实现的对应关系（维护提示）

- 端点参数与错误：`cloud/worker.mjs`、`cloud/native-features.mjs`、`cloud/native-annual.mjs`、`cloud/map-catalog.mjs`、`cloud/regions.mjs`、`cloud/region-events.mjs`、`cloud/public-intake.mjs`、`cloud/contribution-review.mjs`、`cloud/guest-access.mjs`、`cloud/clues.mjs`、`cloud/topology.mjs`。本文以这些实现为准。
- `/api/v1/regions`：`cloud/regions.mjs`；契约 schema `regions.schema.json`。
- `/api/v1/events`：`cloud/region-events.mjs`；契约 schema `events.schema.json`；索引由 `tools/build_region_event_index.py` 从已公开 `changes/index.json` 构建（未部署时按 `coverage.mode` 如实报告 `degraded`）。
- `/api/v1/contributions`：`cloud/public-intake.mjs` 薄封装统一队列 `cloud/contribution-review.mjs`（010 迁移）；schema `contribution-request.schema.json` / `contribution-response.schema.json`。
- `/api/v1/review-queue`：`cloud/contribution-review.mjs`（受保护，`cloud/guest-access.mjs` 的专用授权）；schema `review-queue.schema.json`。
- 留言与线索：`cloud/clues.mjs`、`cloud/guest-messages.mjs`（受保护管理面）、`cloud/reply-mail.mjs`；schema `clues-public.schema.json` / `clue-message-request.schema.json` / `clue-submission.schema.json`。
- 若实现语义发生变更，请同步更新：`public/api/openapi.json`、`public/api/index.json`、`public/api/schemas/v1/*`、`public/llms.txt`、`src/views/Ai.vue`、本文件。
