# CTAmap 标准版跨年审查与安全修改（精简版）

原版 SOP 增量章，不覆盖原版；限标准版 1949–2026 省/地/县逐要素修订；不新增写入口、云/Git 权限或发布。示例虚构。`[现]` 现有入口；`[规]` 未实现。

## 0. 操作卡：第一次改一个县、一年

1. 先建单；定 `revision_root`（本次独立修订根 ID），登记开始时间 `submitted_at`（真实时刻，不事后补填）。
2. 锁 `(year, level, featureId)`、`snapshotRef`、修改类别、证据；`province` 无父级；`entityId` 可缺。
3. 四问：同码多行？同名异省？源年/层错配？时点清楚？任一不清转 `待审`。
4. 查全：同年同层全部 RTree 邻面（跨省）、载体/汇总、父子/跨级、跨年与快照、下游；MultiPolygon 逐部件。
5. C1–C8 与捐出方/接收方（donor/receiver）；缺证/断链转 `待审`；批上限只管自动写入。
6. 补证 本地→权威→推断；推断只挂 sidecar，不进公开 8 字段。
7. 每个 `(year, level)` 单独 `check`→`plan`（新目录）；未过停。
8. 独立复核、隔离预览（涉页面）；主线 clean、`commit/tree` 与测试绑定；多 scope 整组通过、不得分步公开留缺口；发布仅授权者按第 9 节执行并双域读回。
9. 登记 `revision_root`、复核 SHA、合入/应用证据；累计 30 项复盘，严重问题即时人工登记；失败留证，不自动放行。

## 1. 调查建单 ≠ 实际改面

- **调查建单**：异常即可登记，不先证完整。空面、重叠、父子不包含、跨省疑似、同名同码、`r1_masked`、父码 0/空/占位可建单；旗标不删单删行或跳过检查。
- **实际改面/改属性**：先锁目标、快照与证据，完成闭包与 `check`，再经独立复核、人工审批、授权执行。未锁不动；建单不等于获准改；审批不等于自动写入。

## 2. 锁定目标（改前必做）

1. 锁 `(year, level, featureId)`、快照 `(edition, snapshotId, revision, isSelected)`、修改类别（几何/内部属性/公开属性/父级/来源）。同地址须唯一；同码多行、重复/空 `featureId`、空码、占位/汇总槽标 `AMBIGUOUS`，不直接选行改。
2. **行政父级**仅 `prefecture`、`county`；`province` 无父级，项写 `not_applicable_top_level`，不伪造父码。`--parent-version-file/--parent-package-root` 是发布版本父级。
3. **`entityId` 可缺**：缺省/未证写 `null/unknown`，**不得无依据自动向他年传播**，人工查同码/同名/同源年或转 `NEEDS_REVIEW/blocked`。
4. **v1/v2 不混链**：基准库与附加研究快照同年记录属不同 `edition/snapshotId`，用联合键，不能只按年+码、名称或 `featureId` 跨版 join；无已证关系接缝为断点，同年多快照或跨版本身份冲突标 `edition_conflict`/`NEEDS_REVIEW`。`YYYY-01-01` 仅为快照目标口径，非统一实际时点；1949 分区及建国早期为参考级，无统一观察日，早年实际时点未知列 `observationTimeUnknown`，不当精确时点或回填元旦；批复/公布/挂牌/实施/更新日期分记，未知 `null`。
5. **源年错层/跨年时点验证**：逐条核真实 `edition/snapshotId/revision` 与源图层年/层是否等于目标年/层；源年错层、借邻年代理、跨年混用或时点不符先停转 `待审`，不用文件名年份顶替；快照观测时点不用事件日期回填。

判据：缺快照引用、多版本冲突未处置、无依据跨年传播、源年错层未排除、占位父码当有效 → 停改。

## 3. 影响闭包（改一年就查这五项）

逐项写影响清单 `impact-register`（`[规]`人工）：`角色/动作/原因/证据`，动作 `必须纳入/仅检查/不得改/待审/不适用`；缺证/断链归 `待审`，不得用 `不适用` 跳过。**闭包、跨省检测、多 scope 编排与 sidecar 校验无已验证工具（`[规]`）**，由人工表、只读查询和独立复核完成，不把未实现检查写成通过。

1. **同年同层邻面**：目标新旧几何包围盒查同年同层 RTree，**不加省过滤**，跨省邻面不漏。**全部命中邻面必须纳入检查**（`check_only`/共边，非一律改目标）；仅批准联动者进目标，**未授权对象必须只读、前后 SHA 不变**。单面改属性且几何不变可只列一面；多选须共边连通。
2. **不同载体分开**：覆盖载体、汇总槽、省直辖槽、缺面仅名录、研究派生聚合面不是普通法定实体。线索：载体标记；共享 `geometryId`；名称/类型为汇总/载体；地级层混入县级行。载体不计子级并集/实体链，不伪造面补缺；涉载体几何/子级并集转门禁。
3. **父子与跨级**：查 `parent_code/parent_fid/parent_kind/province_code/kind` 自洽；父码/FID 冲突即 `AMBIGUOUS`；父面 `covers` 子级（含孔洞、飞地、岛礁）；子级并集查对称差、空隙、重叠；三级链/省属一致；跨年父链连续。**MultiPolygon 每个部件都查**，不只看主部件或最大面。
4. **跨年全时段与快照**：沿已证 `entityId` 收全部年份（至少邻年）及父子依赖年、共享几何/同源组年份、载体依赖；列该年全部 `snapshotRef`（含另一 edition 与 v2 快照）。分类 `受影响`（同规则候选）、`相关`（只查不改）、`待审`（`AMBIGUOUS`/多快照/跨版本未证/缺证/断链）；缺证/断链归 `待审`，**不得标 `不适用` 跳过**；`不适用` 仅限范围外。同源不改。**先查全**：批大小/自动写入上限只限自动候选/应用，**不得截断/跳过检查/闭包**；超限项全量列清单写 `approval_required_not_auto_applied` 转人工。
5. **下游**：地图要素、搜索索引、年度下载包、年度文档/年页/公开研究登记、缓存各自记录。地图 patch 不自动刷新搜索、年度包、文档或缓存；每项写状态 `已更新/无需改/不适用/过期阻断/待授权`并附理由。

## 4. 跨省错挂、多层同错与面块转移

县界整体错挂他省或多层同错（省/地/县整套错拼/平移/互换同源）时，`covers`、子级并集、同年 `overlap=0`、有效性可能同时通过。逐项记 `通过/失败/未知`；任一失败不能以父子或 overlap 豁免；阈值由人工门禁锁定，硬失败不绕过。

| 项 | 检查 | 失败/可疑判据 |
| --- | --- | --- |
| C1 | 县对**声明省**做 covers 与覆盖比例 | 不覆盖 → `province_parent_conflict`，至少 SEV-2 |
| C2 | 同年各省面对县求覆盖比例 | 他省覆盖高于声明省或超阈值 → `foreign_province_spatial_match`；整面他省即阻断 |
| C3 | 三级交叉；各层对同级邻区/外边界查越界、重叠、并集，是否自洽却共同错位 | 整体落在他省、多层同向位移/互换、县并集≠声明省覆盖 → `cross_province_whole_misattachment_suspect`/`multi_layer_same_error_suspect`，阻断 |
| C4 | 县/地/省与声明省/他省共边占比 | 他省共边主导、多层同向异常 → 待审/阻断 |
| C5 | 目标几何 SHA 是否与他省/他层/他年/同层他省相同或近同形 | 相同/近同形 → `geometry_duplicate_cross_province`/`cross_layer_shared_geometry`，阻断查来源 |
| C6 | 相邻年省属父属、批文、名录、旧快照、原始父码/父 FID（含 0/占位/空） | 归属不同且无具名改隶证据、多版本矛盾、父码 0/占位被跳过 → `lineage_province_conflict`/`parent_unresolved_or_carrier_slot`，人工门禁 |
| C7 | 本地穷尽后用独立权威交叉 C2/C3/C5 | 冲突 → `authority_conflict` 阻断；找不到 → `unknown`，不写没问题 |
| C8 | 记录 `parentCoversPassed`、`childrenUnionPassed`、`sameYearOverlapZero`、`validityPassed`、本地旗标，写 `genericChecksSufficient=false`、`notSufficientForPlacement=true` 及漏报原因 | 仅凭 C8、通用扫描、covers、overlap=0、有效性或旗标判通过 → `insufficient_cross_province_check`，退回 |

`r1_masked`、`quality=reference/research`、`isSelected`、父码 0/空/占位/汇总槽只是待核线索：行留待核并继续 C1–C7，不得因遮蔽/标记/父码 0 排除。

**最大面可能本身错置**：最大面或主部件可能正是错位对象，不得当锚点或免检。逐部件记面积、bbox、越界、与声明省及他省重叠、孔洞/飞地及父级 covers；只查最大面或主部件退回（`largest_part_only_checked`）。

**同一面块跨区转移（捐出方/接收方，donor/receiver）**：只删不接或只接不删均不通过。须成组核捐出方、接收方、省/地/县每层在接收侧均有对应面、双方父子、同层并集、逐部件面积、孔洞/飞地/岛礁及回滚；任一层缺接收面或任一部件失败即整组退回/阻断，**不得逐层或逐部件部分公开留缺口**；整组回滚。

## 5. 高频检查经验

- **同码多行不取首行**：同 `(year, level, code)` 多行时不取最小 FID/首行、不折叠为一行代表；逐行列 `featureId`，归属不清整组 `待审`。
- **同名异省用驻地图对照**：同名区县跨省不是同一实体；用本层驻地图/本省底图对照省码、父链、`featureId` 与几何位置，不按名匹配、不跨省混并实体。
- **源年错层/跨年时点验证**：核真实 `edition/snapshotId/revision`、源图层年与层；借年、错层、跨年混用或时点不明先停转 `待审`。
- **最大面本身可能错置**：MultiPolygon 每个部件都查；最大面不是可信锚，不能只核最大面后放行。
- **重跑输出新建**：每次重跑输出到新的空目录/新文件名；发现同名旧库或旧回执时**禁止先删后建**；文件即使等长也要逐字节核对 SHA-256 再信内容。
- **几何求交失败不记 0**：求交报错/超时/精度不足一律记 `unknown/failed`，并逐邻面对比查找差异，不能只比较新旧最大重叠值或把失败当 0 通过。
- **CSV 按逻辑记录逐列核对**：带引号换行会让逻辑记录数与物理行数不同；按 CSV 规则解析后逐列比对，不按物理行数、显示行号或截行判定。
- **源年与目标年父码分开确认**：源年父码对源年快照、目标年父码对目标年快照，各自确认；不用一边推定另一边，不一致且无具名变更证据转 `待审`。
- **跨省缺接收面整组退回**：省/地/县任一层在接收侧没有对应面即整组退回，不因其余层匹配而放行（见第 4 节）。

## 6. 同源重复与旧改去重

1. **同源重复**：同源文件 SHA+字节+来源族、同一 `geometryId/SHA`（含跨省/层、v1/v2 共享几何）、同一文号/公报组、同族派生副本，只算**一个独立来源组**；副本、重复行、多层同错不互证；多轮截图只算显示层。一致留一份，不生第二补丁；冲突标 `SAME_SOURCE_CONFLICT` 阻断。
2. **旧改去重**：先查同 `dedupe_key` 或 `(target, 修改类别)` 的未关闭/已合入单；再查历史批次是否已应用同规则（`rule_sha256`、补丁 `parent_version`、`already_applied_ref`）。同义报 `DUPLICATE_REPAIR` 跳过并留回执；意图冲突报 `CONFLICTING_REPAIR` 停批；不得重复生成或伪造空补丁。

## 7. 证据顺序与推断元数据

固定顺序：**① 本地穷尽 → ② 权威网络 → ③ 最后才研究推断**，不得跳步或倒序。①写检索范围与未找到原因，按原版 SOP 分已采纳修订、线索、候选/待审、快照差异、统计汇总。②写 URL、检索时间、发布者、文号、页/段、发布/生效日、来源组、许可边界；取不到写 `null` 和 `authority_unavailable`，**不编造文号、日期、哈希或链接**。③只产候选属性/关联证据 sidecar（旁文件），不进公开 8 字段（`featureId, code, name, level, provinceCode, provinceName, year, kind`）、不改历史原件、不进生产表/公开下载/搜索/文档；不自动应用或无依据传播。状态：`local_adopted_revision`、`local_authoritative_original`、`local_candidate_only`、`local_not_found`、`authority_verified`、`authority_conflict`、`authority_unavailable`、`inferred_research`、`unknown`。改界、跨省、公开字段或 SEV-1/2 至少需独立多来源（E3）与独立复核；同源副本不加组数。

推断属性 sidecar（旁文件）示例（全部虚构）：

```json
{
  "schema": "ctamap.candidate.inference-evidence.v1",
  "fictitious": true,
  "recordId": "example-inf-001",
  "evidenceStatus": "inferred_research",
  "stageOrder": ["local", "authoritative", "research_inference"],
  "attachments": [{
    "kind": "candidate_attribute_evidence",
    "candidateRef": "example-cand-001",
    "appliesTo": {"year": 2099, "level": "county", "featureId": "example-f-2099-001",
      "snapshotRef": {"edition": "example-ed-a", "snapshotId": "example-snap-2099-a"}},
    "attribute": {"field": "parentCode", "candidateValue": "EXAMPLE-PREF-B",
      "valueStatus": "candidate_only"},
    "sidecarOnly": true, "attachedToPublicEightFields": false,
    "attachedToHistoricalOriginal": false,
    "attachmentPath": "candidate/example-batch/evidence/example-inf-001.json"
  }],
  "stages": {
    "local": {"completed": true,
      "searchedScopes": [{"logicalRef": "example:local-doc:2099", "query": "示例县甲 父级",
        "sha256": null, "result": "candidate_hint_only"}],
      "notFoundInSearchedSet": true, "coverageGap": "示例：局部缺口"},
    "authoritative": {"attempted": true, "result": "authority_unavailable",
      "sources": [{"url": null, "docNo": null, "publishedDate": null,
        "effectiveDate": null, "sha256": null, "result": "not_found"}],
      "independentGroups": 0},
    "research_inference": {"performed": true, "allowedByPolicy": true}
  },
  "inference": {"inferenceMethod": "rule_based_continuity_plus_human_judgment",
    "ruleVersion": "example-rule-v0", "premises": ["示例前提1", "示例前提2"], "confidence": "low"},
  "temporal": {"applicableToSnapshot": "2099-01-01T00:00", "applicableFrom": "2099-01-01",
    "applicableTo": null, "applicableToStatus": "unknown_not_fabricated",
    "effectiveDate": null, "effectiveDateStatus": "unknown_not_fabricated",
    "note": "研究推定不提供法定实施日；未知不回填元旦"},
  "alternativeBasis": {"alternatives": [{"alternative": "维持示例省甲原挂接",
      "basis": "示例：原快照支持，但无权威原件", "assessment": "无法排除"}],
    "preferredIfNoFurtherEvidence": "保持原基线"},
  "limitations": ["非官方核实", "缺原件与生效日", "未独立复核", "不得自动应用或触发下游发布"],
  "unknowns": [
    {"field": "stages.authoritative.sources[0].docNo", "value": null, "status": "unknown"},
    {"field": "temporal.effectiveDate", "value": null, "status": "unknown"},
    {"field": "temporal.applicableTo", "value": null, "status": "unknown"}
  ],
  "reviewGate": {"required": true, "notForAutoApply": true,
    "mustNotEnterPublicEightFields": true, "mustNotModifyHistoricalOriginal": true}
}
```

附着规则：`attachments` 只挂候选属性/关联证据，写 `candidateRef`、`appliesTo`（含 `snapshotRef`）、`attachmentPath`；关联边标 `inferred_research`，不写 `verified` 或自动跨年传播；未知字段 `null`+`unknown`，不猜测文号/日期/SHA/0；撤回追加新回执，不删旧证据；推断进公开 8 字段、原件或自动发布即阻断。

## 8. 单年单层 check/plan、隔离验证与独立复核

- **一次 `check/plan` 只做一个 `(year, level)`**：跨 3 年即 3 次（跨层再分），不合并。`check` 只读输出 JSON；`plan --out` 必须尚不存在，失败 rc=2 且无可发布对象。多 scope 一次原子公开无已验证工具（`[规]`）：整组审批、逐 scope 校验并登记，**不得分步公开造成新缺口**；任一 scope 失败整组阻断并回滚，不报整批成功。
- `[现]` `web-next/tools/native_feature_update_plan.py check|plan`：`--verified-list`、`--catalog/--next-catalog`、`--base-dir/--next-dir`（或成对 `--base-gpkg/--next-gpkg`）、真实 `--base-version/--base-root-index-sha256/--base-manifest-sha256`、当前 active 的 `--parent-version-file/--parent-package-root`。`check` 确认 `validation.ok=true`、`conclusion=accepted`、`provableScope.limitations`，未过不得 `plan`。常见失败：`scope_mismatch`、`unselected_feature_changed`、`adjacency_lost`、`selected_not_connected`、`outer_boundary_changed_unexplained`、`unexplained_feature_add_delete`、`active_identity_base_mismatch`、`spatial_index_missing`、`new_gap`/`new_overlap`、`immutable_conflict`。
- 编辑副本、`plan --out`、截图/报告放新建隔离目录；每次重跑输出亦须新目录，遇同名旧库/回执不得先删后建；原件、基线根、历史回执只读；运行时 `-I -B`，路径只放私有配置。`[现]` `web-next/qa/audit_native_topology.py` 只读/单进程/按年作旁证。
- 隔离 preview：`[现]` `web-next/qa/e2e/quick_shots.py`、`run_e2e.py`、`map_interactions.py`，须 loopback、临时/候选数据与配置、网络 guard 阻断非本机；截图/报告默认写运行目录 `runtime/`，须在隔离副本运行。截图仅证展示层。
- 独立复核：非编辑者按只读输入复算输入 SHA、闭包、每 scope 报告、前后像、邻面/载体/父子、C1–C8、全部部件、非目标保护、下游状态和 sidecar；不得自签。非目标保护查：未选同层面 SHA 不变、外层壳/国界/十段线/海域/岛礁/飞地/孔洞未动、未授权父子不变、公开 8 字段除非单独审批不变、schema/rtree/SQLite 完整、原件未改。

## 9. 合并与回滚（CAS）

- **合并前**：独立复核通过；检查完整（未受批上限截断）；审批与自动写入分开；主线 clean、`commit/tree` 与测试一致；`SEV-1/2` 清零；下游齐全；无隐私/凭据/内部路径。不符不合并。
- **发布** `[现]` 仅授权执行者经 `web-next/tools/ctamap_native_publish_ops.py`（仅 `init-base`、`dry-run`、`publish`、`rollback`）：`init-base` 仅首次空 scopes 基线，审核后 `--apply`（`generation=1`，原版回滚锚点）；已有 `current.json` **不得反复 init**（同版本 `already_initialized`，不同版本 `current_exists`）。`dry-run` 与真实 `publish` 都必须保留 `--require-publication-binding`：`dry-run` 输出计划与 `plan_sha256`（不写云端；非 fixture 经已配置 AWS CLI 只读目标桶 base，非纯离线）；`publish` 需 `--require-publication-binding --apply --plan-sha256 <DRY_RUN_PLAN_SHA>`，校验 pins → 非 reused 对象 create-only 上传 → 逐对象回读 SHA → 校验 `version→manifest→patch` → 按 `current` 旧 ETag 单次 CAS 写 `generation+1` → 回读。缺 binding 报 `publication_binding_required`；异字节 `immutable_conflict` 停；多 scope 整组审批后逐个累计；中途失败立即停、标 `blocked/incomplete` 并按整组回滚，不把已写部分当完成、不写整批成功、不复用旧父，**不得分步公开留缺口**。**环境边界**：动态 API/CAS 读回按对应环境实际部署验证；**非生产环境、未部署 Worker 环境及旧静态站（无动态 API）**不得作发布/读回证据。两域只读 `/api/native-features-meta` 与目标 `featureId`：`rootVersion` 随 active 变、base pins 不变、目标为新值；不一致即停；必要时加 `&version=<已激活版本SHA>`。
- **下游**：搜索用 `[现]` `export_native_search_index.py` 从新封存根导出对应年并发布，读回新值、仅公开 8 字段与版本匹配。年度包不随地图 patch 刷新，需 `build_native_annual_year.py`、`check_annual_formats.py`、授权 `upload_annual.py`（索引最后写、绑定/pin 成对、逐对象读回、未启用年份 404），并 `download_smoke.py`/`public_download_check.mjs` 复验。文档/年页/登记按清单更新或写不改并查泄露。缓存查两域 `rootVersion`、`no-store`/`no-cache`、ETag/304 与实际字节；purge 非终态，须最终读回。
- **回滚**：未发布候选标 `rejected/blocked` 留证，不删原件。已发布只切到 `current.version` 或 `activatedVersions`：先回读目标链与 base pins，再 `rollback --version-sha <已激活目标> --apply --receipt-out <新回执>` 按旧 ETag 单次 CAS 切回并 `generation+1`，两域读回，追加 `rolled_back` 回执（from/to、generation、旧新 ETag、result SHA）。整版本切换，非只删某年 scope；不可变对象不覆盖不删；不得用 REST 覆盖 `current`。搜索/年度包/文档按既有流程回滚或重建；年度包回滚须同退绑定/pin 与部署；缓存最终读回。已合入代码/文档只由 Git 写者保留历史 revert；文件恢复按归档 manifest 逐文件 SHA 复制到新空目录。单拷贝回滚仅经 `web-next/tools/generic_single_copy_entry.py`，pin 存于目标之外。

## 10. 修订复盘与关账：每累计 30 项一组（默认，可调）

1. **计数对象**：只有**真实完成、独立复核 PASS、已合入或已应用**的独立修订根 `revision_root` 计 1 项。**只按 `revision_root` 唯一去重**：同一根跨年、跨层级、多要素、多人复验或重新独验只计 1 次；年份、层级、要素、类别只记规模，不参与根计数。同根缺成员、有未决项或复核失效，整根 `pending` 不计数，不拆半根。最近一次复核必须是 PASS，后续 FAIL、换轮、新 verification 或目标重解析都使旧 PASS 失效。
2. **不计**：候选（未过独验或仅 PASS 未应用）、重复提交/日志、演练/demo/合成、仅观察/建单、已退回、已回滚、仅研究推断、旧 PASS。排除原因照实记，不删除原始记录。
3. **跨批跨会话继承**：以稳定 `revision_root` 集合与已关账覆盖集为准，批次/会话/进程结束不清零、不重算序号。未满保留尾数；按累计第 1–30、第 31–60、第 61–90… 定位组，**覆盖集只记稳定 `revision_root` 标识，不按动态排序区间回算**。例：累计 92 项且尚无复盘记录 → **3 组待复盘（1–30、31–60、61–90）+ 2 项尾数**；完成并复核关账一组后，待复盘才减 1；不得写成“已复盘 3 组”，**触发不等于覆盖/关账**。多满几档可一次排期，但逐组交付、逐组关账。
4. **阈值可调**：默认 30；调整须审核记录并写明生效点，只对后续累计生效，不回溯改写已关账组、不吞尾数、不虚增/清零根；已计根与未复盘根分列。
5. **计数与关账分开**：满 30 只表示“待复盘”；关账（消账）必须同时具备：经审的 SOP 前后 SHA-256（且不同）、实际已改的 SOP 版本/章节、具体改进项、自动化/回归测试证据 SHA、非编辑者独立复核凭据、与本组匹配的 `revision_root` 清单，并在当前输入重验仍一致时才可关账。工具只追加本地台账，不改 SOP 文档。
6. **即时复盘不等计数，人工登记（`[规]`）**：严重错位、漏改、只删不接、错源、回滚发生时立即复盘。由人工另开 `immediate` 记录并留证，**不抵下一组 30 项改进，也不替后续组消账**；同一根仍按第 1/2 条计入或排除，不重复计。即时复盘短例：第 5 节的 CSV 逻辑记录、源/目标年父码分核、跨省缺接收面整组退回；出现即当场登记，不等 30 项。
7. **每次交付（不能只写会议总结）**：
   - 具体流程简化：改哪一步、怎么改、谁可执行、适用边界；
   - 耗时与质量对照：改前后耗时、首次通过率、返工/漏查数，至少一组基线；**耗时只由真实事件时间（`submitted_at`→`verified_at`）计算**，不预填时间、不自报时长；**缺耗时、缺首次验收结果都写 `null`+`unknown` 并记原因**，同时写后续采集措施（建单/复核回执自动记时、记录首次验收轮次），**不因此永久卡住旧批复盘**，但不得杜撰数值；**不得以最终 PASS 代替首次通过，也不得把首次结果补成 PASS**；
   - 改 SOP 原文：版本、章节、改前/改后 SHA-256；
   - 自动化/回归：新增或修改的检查、测试命令、输入 SHA、结果；
   - 独立复核：非编辑者复核新 SOP/工具的回执；
   - 合入与记录：合入人/commit 或本地归档引用、覆盖的 `revision_root` 清单、前后 SHA、未决项；
   - **不自动放行**：复盘只给改进建议，改 SOP、改数据仍按审批与授权，不豁免逐 scope `check/plan`、独立复核或发布门禁。
8. **登记**：每完成一个修订根即登记 `revision_root`、成员、最近有效 PASS、`application_status`/`applied_ref`/`actual_change_count`、复核 SHA 与事件时间；首次验收结果与耗时按第 7 条记录，缺则标未知并后采；到组按第 7 条复盘并逐组关账；严重事件另按第 6 条人工登记即时复盘。回执时间自动取真实事件时间，不预填。
9. **当前执行与工具边界**：复盘计数、即时登记与关账先按人工台账（`[规]`）执行；每根记录 `revision_root`、成员、最近有效复核、应用状态、实际改动数、复核 SHA 与事件时间，关账前按本节第 5 条人工重验输入。**复盘 CLI 不在本文已列入口内**，其命令、参数、输入格式与输出字段以该工具自身 README 为准，不写成可用入口。**CLI 缺必填输入、报错、空输出或未完成时一律不算通过**，不产生计数或关账效果；不得把 `false`/缺失当作 0 项或已关账。即时复盘按第 6 条人工登记。

## 11. 失败判据（见即停/返工）

- **SEV-1**：改原始/冻结数据、非目标被改、国界/外层壳/海域被改、虚假回执、凭据泄漏、推断冒充权威、跨省整面冲突仍改 → 停手、保留现场、回滚、独立复核、人工裁定。
- **SEV-2**：漏邻面/载体/父子、跨省或叠层可疑未排除、C8 越权判定、用旗标屏蔽 `r1_masked`/父 0、gap/overlap/面积不守恒、下游旧值或未重建就宣称更新、部分 scope 成功报整批、批上限截断检查、审批替代自动写入、跨区转移只删不接/只接不删/部分公开、同码多行取首行、同名异省误并、源年错层未排除、只查最大面、求交失败记 0、重跑同名旧件先删后建或等长不核 SHA → 阻断，修复或回滚后复验。
- 工具非 `accepted`、`immutable_conflict`、CAS 冲突/超时（`competitor_conflict`/`current_conflict_409`/`recovered_from_ambiguous`/`ambiguous_write_not_committed`）→ 读回 `current`、ETag、`write-id`、回执与链，不盲重试；回读仍旧、`rootVersion` 未变、两域不一致、回滚未激活/无变化 → 保持 current 不变，留回执，人工对账；来源仅候选/待审、仅推断、权威不可得、时点不明、同源冲突 → `INFO/HOLD`，不自动应用。
- 复盘：触发即报已关账、未满报已复盘、同根多计、把候选/重复/演练/回滚计入、跨档清零、缺耗时或首次验收结果却杜撰/拿最终 PASS 冒充首次、缺 SOP 前后 SHA/实际更新/独验/测试证据却关账、把即时复盘抵下一组、CLI 缺输入仍算通过 → 复盘无效，按人工表重算。

## 12. 虚构案例（全部占位）

2099 年示例县甲（`example-f-2099-001`，示例省甲）疑似整块错挂示例省丙，2100 年同实体同规则。先建单（`r1_masked` 不删单）；锁快照见 2099 另有 `example-ed-b`，标相关只查不改；`entityId` 仅候选链接，标 `unknown`，**不自动传 2100**，人工查。闭包列跨省邻面、同几何载体、父子、2100 与另一快照、下游。C1 声明省不覆盖县、C2 省丙整面覆盖、C3 三层同向矛盾、C8 父子 covers 与 overlap=0 虽过仍标 `notSufficientForPlacement=true`，阻断。本地无原件、网络无结果，只写推断 sidecar（如上 JSON）。人工批准也不能跳过逐 scope `check/plan`、独立复核与授权发布。发布后冲突：读回链 → `rollback` 到批次前已激活版本 → 两域读回 → 下游同步回滚/重建。2100 超限项列全量清单转人工。

## 13. 现有工具入口与边界

| 用途 | 仓库相对路径 | 说明 |
| --- | --- | --- |
| 单年单层 `check/plan` | `web-next/tools/native_feature_update_plan.py` | `[现]` 一次一 scope |
| 补丁/清单/版本 | `web-next/tools/build_native_feature_patch.py` | `[现]` 累计 patch 与父版本 |
| `init-base/dry-run/publish/rollback` | `web-next/tools/ctamap_native_publish_ops.py` | `[现]` 仅四子命令；不对已有 current 重复 init；发布回滚仅授权者 |
| 合成发布测试 | `web-next/tools/test_ctamap_native_publish_ops.py` | `[现]` FakeS3 只证本地 |
| 受控单拷贝/回滚 | `web-next/tools/generic_single_copy_entry.py` | `[现]` 受控本地调度器 |
| 身份查询/比对 | `tools/ctamap/ctamap.py`、`tools/ctamap/qa/identity_check.py` | `[现]` 跨年同修订 |
| 只读拓扑审计 | `web-next/qa/audit_native_topology.py` | `[现]` 旁证 |
| 搜索索引 | `web-next/tools/export_native_search_index.py` | `[现]` 年 `search.json` 与 manifest |
| 年度包/格式/下载 | `web-next/tools/build_native_annual_year.py`、`upload_annual.py`、`web-next/qa/check_annual_formats.py`、`download_smoke.py`、`public_download_check.mjs` | `[现]` 上传仅授权者 |
| 隔离预览/截图/交互 | `web-next/qa/e2e/quick_shots.py`、`run_e2e.py`、`map_interactions.py` | `[现]` loopback、临时 |
| 缓存/年度合同测试 | `web-next/cloud/test-native-features-edge-cache.mjs`、`test-native-annual.mjs` | `[现]` 合成 |
| 纯元数据候选 | `web-next/tools/native_metadata_update_plan.py` | `[现]` 受限，不替代闭包 |
| 闭包/跨省检测/多 scope 编排/sidecar 校验 | 无 | `[规]` 人工表+只读查询 |
| 复盘计数/即时登记/关账 | 无（命令与参数见工具自身 README） | `[规]` 人工台账+独立复核 |

**禁止**：不新增写权限或公开写接口；不写原始数据/历史原件/公开 8 字段；不把推断、候选、FakeS3、离线 `dry-run`、preview 截图、purge 回执写成已上线或终态；不硬编码机器路径、账号、令牌、对象键、真实 ID、内部资料、实际回执或图件；不在共享树写临时产物；不并发写同一桶或 `current`；不重写历史。`[规]` 实现前另立测试、判据与独立复核，权限扩展另批。
