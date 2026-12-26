# CTAmap 逐要素原生更新发布运维（13d7848 基线）

本文描述当前已交付的逐要素原生更新链：生产者小事务 `check/plan` → 运维 CLI `init-base / dry-run / publish / rollback` → Worker 两域按 featureId 读回。基线提交为 `13d7848ec9e1a4a64c2007f64ff57142748f860b`。

> **迁移说明**：永久 D 处理归口已改为 `<local-ctamap>`。assembler 新根同 SHA 副本已位于 `<local-ctamap>/work/successor-kit/assemble_successor.py`（旧根保留兼容路径，待消费者切换完成），以下称“迁移前已验证入口”（尚未物理移动，不假称已迁移）。新任务的 `CTA_WORK` 与测试工作目录统一放 `<local-ctamap>/work` 下；命令改用 `$REPO_CHECKOUT`/`$CTA_WORK`/`$ASSEMBLER` 变量，物理迁移完成后只改变量值即可同样执行。文中其余仍出现的 `<local-work>/...` 示例均属旧路径依赖，新任务不要新建到旧根。F 代码/文档、Z 冷档、E 旧档规则不变。

本文中的工具、说明和测试路径均为 **repo 内相对路径**，命令默认在 repo 工作树根执行；临时目录放 D 盘，代码与文档只在 F 盘，不写死任何候选目录、账号派生信息或 token。最新盘规：**F 代码/文档，D 临时，Z 冷档，E 旧档，其他盘不碰**。本候选不修改 producer、Worker/consumer、D1 或 Cloudflare 配置，也不新增公网或匿名 HTTP 写入口。

## 启动（先执行）

```bash
export REPO_CHECKOUT="<local-work>/git-work"   # 迁移前已验证入口（当前实际仍在 <local-work>）；迁后改变量
export ASSEMBLER="<local-ctamap>/work/successor-kit/assemble_successor.py"   # 新根同 SHA 副本；物理迁移后切换变量
export CTA_WORK="<local-ctamap>/work/<job-id>"        # 新任务统一在 <local-ctamap>/work 下
export CTAMAP_PATHS_FILE="<既有受保护路径配置>"   # 真实 producer 运行显式给；值只放私有配置，不写入 repo/文档
cd "$REPO_CHECKOUT"                             # 或任一含 web-next/ 的 checkout；<local-bare>/repo 是 bare 库
mkdir -p "$CTA_WORK/tmp" "$CTA_WORK/work"
```

后续 `web-next/...` 都相对 `"$REPO_CHECKOUT"`；`--work-dir` 传已创建的 `"$CTA_WORK/tmp"` 等 D 目录。`plan --out` 的目标目录必须尚不存在，不要预建最终 out 目录（只预建上述 tmp/work）。F 盘只留唯一代码，Z 冷档/E 旧档只读，不碰其他盘；`CTAMAP_PATHS_FILE` 的私有路径/value 不进入示例、文档、包或回执，fixture/合成测试使用隔离生成目录。

## 0. 当前状态与未上线边界（先读）

- **已交付并合入主线**：
  - 生产者小事务工具 `web-next/tools/native_feature_update_plan.py` 与 `web-next/tools/build_native_feature_patch.py` 已合入主线 `82238f6`（`check` / `plan` 复用 `server/native_features.py` 单 FID 加载器，不扫描全国图层）；本手册已自含其参数与校验口径，不依赖额外工具说明文档。
  - 运维 CLI `web-next/tools/ctamap_native_publish_ops.py` 已合入主线 `ac081ea`，文件 SHA-256 `a8985d6c486cb63523d5745bf19d38edc632269aac2d1d1172154032141e9474`；实际子命令仅 `init-base`、`dry-run`、`publish`、`rollback`（没有 `precheck` 等额外子命令）。根目录单文件入口与 `tools/tests/` 目录版本均不存在，请按本文 `web-next/tools/...` 相对路径执行。
  - 合成测试 `web-next/tools/test_ctamap_native_publish_ops.py`（单文件、自包含 fake AWS CLI/状态；交付时 22/22 通过，不接真实 R2、不读取凭据；当前测试文件合入中，以写手实际 commit 与主线 latest 对齐后再记为已合入，未对齐前使用交付工位文件）。
- **真实云与未上线边界**：唯一云工位已用受保护 profile/进程内凭据确认既有工程授权可用（基础权限已存在，**无需用户新申请长期 Key**），并已完成私有同字节叶子的真实 R2 S3 条件写探针 `412/412/200`（已有只读回字节/SHA/MIME/强 ETag 匹配）。凭据派生细节和值不写入本手册、命令行或回执；本手册沿用官方 AWS CLI 既有 profile/env 约定或受限包装命令，不淘汰官方约定。**生产 `current.json` 尚未切换/激活**，真实逐要素发布未端到端完成；真实 `publish/rollback` 只允许由唯一部署/云工位按授权流程执行。REST 初始发布不做 CAS，**不得用 REST 覆盖 `current.json` 或任一不可变 patch/manifest/version**，也不得与 S3 CAS 发布并发写。
- **已实现但需显式开启的严格门禁**：`dry-run`/`publish` 的 `--require-publication-binding` 已在 CLI 实现并测试；提供 `plan` 报告时校验其 `publicationBinding`/`validationReportSha256` 与 producer summary、version/manifest/objects、baseline pins 一致。未带该 flag 时仍兼容 producer summary 作为 `--verified-list`；正式流程推荐带该 flag 并使用 `plan` 报告。

### 0.1 生产 v1 局部 patch 的真实 pins、不可变写入与回滚/恢复

- **真实 pins 不可替代**：生产 v1 局部 patch（只更新受影响 scope/feature，不重建 base 全量根）必须使用目标桶只读 base 对象实际字节计算出的真实 `baseVersion`、`rootIndexSha256`、`manifestSha256`，并与 `init-base` 计划输出及 `publish` 的 pins 核验一致；不得填 fixture、合成样例、占位或臆造值。`baseVersion = sha256("manifest:<manifestSha256>:root:<rootIndexSha256>")`（无总清单时为 `sha256("root:<rootIndexSha256>")`）。
- **固定写入顺序**：先 `init-base` 建立空 `scopes` 基线 version 并以 `If-None-Match: *` 首次激活 `current.json`（`generation=1`，同时作为首次原版回滚锚点）；随后 `plan` 只生成变更对象；`publish` 按 `patch → manifest → version` 关系对 immutable `patch/manifest/version` 执行 create-only 写入（`reused: true` 对象只做桶内回读校验，不覆盖既有字节）；再以当前 `current.json` 的旧 ETag 执行一次 current CAS 切换 `generation+1` 并写入目标 version；最后执行 exact readback：逐对象核对字节与 SHA-256、验证 `version → manifest → patch` 引用图、读回 `current.json` 字节/ETag 与 `write-id`。
- **回滚与恢复**：`rollback` 只允许切到 `current.version` 或 `activatedVersions` 中的已激活版本（含 `init-base` 空 `scopes` 基线）；先回读目标 `version → manifest → patch` 全链路摘要与 base pins，再以旧 ETag 执行 current CAS 切回并递增 `generation`。`restore` 通过同一 CAS 机制切回此前已激活版本（如回滚后恢复已发布版本），同样先读回校验；被替换版本保留在 `activatedVersions`，不可变对象不覆盖、不删除。
- **证据边界**：已有 T2026 real-base package 与独立回执仅作为本地/离线证据引用（其路径与 SHA 由本轮独立回执记录，不在本手册写死候选目录）；本手册与本地候选/离线演练不构成云端成功，未经授权部署/云工位真实回执与目标桶/两域读回验证，不得写入未经验证的云端成功结论或生产已激活。

## 1. 身份确定、对象边界与父子证据

1. **先锁身份**：从审批目标和目录/分级参考确定 `(year, level, featureId)`，其中 `level` 为 `province|prefecture|county`，源表固定为 `T{year}_{level}`。`featureId` 使用目录/加载器返回的权威身份（不是 FID）；`verified-list` 的 `targets` 至少带 `year`、`level`、`province`、`featureId`、`baseFid`/`nextFid`（也可用 `sourceFid.base/next`），改名/改码可带 `fromCode/fromName/toCode/toName`。`add` 时 `baseFid=null`，`delete` 时 `nextFid=null`。
2. **同 identity 规则**：同一 `(year, level, featureId)` 在清单中出现多次时，producer 只保留顺序最新的目标并告警 `duplicate_identity_latest_only`；前后 8 字段与几何均不变会被 `unchanged_feature` 拒绝；空清单 `empty_batch`；FID hint 必须与目录/分级参考一致，行名称/区划码不一致按 FID 复用/身份不符拒绝。一次 `check/plan` 只允许一个 `year/level` scope（`scope_mismatch`）。
3. **小事务成员**：选中要素 + old/new bbox 经 GPKG RTree 命中的同年同层邻面（**不加省级过滤**，跨省邻面不会漏）。RTree 缺失时仅对行数 `<= 2000` 的有界回退扫描，超过报 `spatial_index_missing` 拒绝。多选面必须经共边连通（`selected_not_connected`）；单面属性修改（几何 SHA 不变）可只列一个面。
4. **父版本证据**：带 `--parent-version-file` / `--parent-package-root`（可选 `--parent-version-sha`）时，producer 校验父版本 base 三 pin、父 manifest/patch 字节摘要与 `sourceFid` 身份唯一性；若父版本对同一 identity 已有激活项，本次输入 base 的 feature SHA 必须等于父版本 active `to.featureSha256`，否则 `active_identity_base_mismatch`（旧基线拒绝，不做静默覆盖）。不带父版本时报告如实给出 `parentEvidence=false` 及 `provableScope.limitations`。
5. **连续修改是累积 patch**：A→B 之后再做 B→C，生产者发布对象仍是相对不可变 root A 的累计 A→C patch（`from/baseFeatureSha256/sourceFid.base` 取父 patch 的 root 侧，`to/sourceFid.next` 取本次新状态）；旧父 patch 不再被新版本引用/上传，旧包历史文件只读保留；未改 scope/对象以 `reused: true` 继承。报告 `affected` 同时列出编辑前后 SHA，以及父证据存在时的 `parentActiveFeatureSha256`、`cumulativeBaseFeatureSha256`、`cumulativeFromFeatureSha256`、`cumulativeFromProvinceCode`。

对象键与不可变语义：

- patch：`native-features/patches/{year}/{level}/{patchId}.json`，`patchId` 为原始字节 SHA-256。
- manifest：`native-features/updates/manifests/{year}/{level}/{manifestSha256}.json`，仅变化或被合并的 scope 产生新 manifest。
- version：`native-features/updates/versions/{versionSha256}.json`，含完整 `scopes` 引用（含 reused）。
- current：`native-features/updates/current.json`，唯一可变指针，只写最小字段 `schema/generation/version/activatedVersions`；首次 `If-None-Match: *`，后续按旧 ETag 做 `If-Match` CAS。
- `reused: true` 对象只做桶内回读校验、不上传；`reused: false` 对象本地字节吻合后 create-only 上传。

## 2. 工位、编辑副本与输入布局

- 代码和文档只从 F 盘 repo 读取；不要复制或改写候选目录为运行路径常量。
- 真实（非 fixture）运行 producer/check/plan 工具时，`server/catalog.py` 导入会解析 `CTAMAP_CATALOG`、R1/R2 GPKG 目录、`CTAMAP_GRADED_DIR` 等本机路径，**必须显式提供 `CTAMAP_PATHS_FILE`**（或本机未入库的 `runtime/paths.json`）；配置值只放私有 D/F 本地配置，**不要把任何私有路径/value 写进 repo 示例、手册、包或回执**。fixture/合成测试使用隔离配置，不依赖真实数据路径。
- 在 D 临时盘建本次工位目录（新任务用 `"$CTA_WORK"`，即 `<local-ctamap>/work/<job-id>`）及独立的空输出/工作子目录；GPKG/SQLite 编辑副本放 D。Z 冷档、E 旧档只读，不写；其他盘不碰。
- 把基线 GPKG/catalog 复制为编辑副本后，明确“编辑前 = base 侧”“编辑后 = next 侧”，两侧分别提供 catalog。不要改原始冷档或旧档。
- 任何凭据、secret、临时路径、审批私有连接信息都不进入公众构建/包目录。
- `verified-list` 的 schema 为 `ctamap-native-feature-verified-list-v1`；外置审核回执 schema 为 `ctamap-native-feature-review-receipt-v1`（`reviews` 中 `decision=accepted`，可按 `baseFeatureSha256/nextFeatureSha256` 精确绑定；目标 JSON 内的自审批字段会被忽略，`fixture:true` 回执不能批准非 fixture 更新）。

## 3. 生产者小事务 `check` / `plan`

实际参数（`check` 与 `plan` 共用下面这些；`plan` 必须给 `--out`，`check` 不写文件）：

```bash
python -I -B web-next/tools/native_feature_update_plan.py check \
  --verified-list <VERIFIED_LIST_JSON> \
  --catalog <BASE_CATALOG_SQLITE> \
  --next-catalog <NEXT_CATALOG_SQLITE> \
  --base-dir <BASE_GPKG_DIR> --next-dir <NEXT_GPKG_DIR> \
  --base-version <BASE_VERSION_64HEX> \
  --base-root-index-sha256 <BASE_ROOT_INDEX_64HEX> \
  --base-manifest-sha256 <BASE_MANIFEST_64HEX> \
  [--parent-version-file <PARENT_VERSION_JSON> --parent-package-root <PARENT_PACKAGE_ROOT> [--parent-version-sha <64HEX>]] \
  [--review-receipt <REVIEW_RECEIPT_JSON>] \
  [--outer-boundary-evidence <TEXT> | --scope-lock <64HEX>] \
  [--fixture]

python -I -B web-next/tools/native_feature_update_plan.py plan ...同 check 其余参数... \
  --out <NEW_EMPTY_PACKAGE_DIR> [--summary-out <PRODUCER_SUMMARY_JSON>] \
  > <PLAN_REPORT_JSON>
```

- 单年输入可用 `--base-gpkg/--next-gpkg`（必须成对）替代 `--base-dir/--next-dir`；多年度/目录输入用 dir 形式。
- `check` 只验证并输出 stdout UTF-8 JSON 报告，不写报告文件或 summary 文件（不要把 `--summary-out` 当 check 输出）。`plan` 的 `--out` 必须是新空目录；stdout 是报告 JSON（重定向为 `<PLAN_REPORT_JSON>`），`--summary-out` 才额外写 producer 原始 summary 文件；失败时退出码 2 且不产生可发布对象。
- 两个基础文件与 root pins：目标是既有 `native-features/index.json`（根索引）与 `.native-features-manifest.json`（总清单）。对本地实际文件字节分别计算 SHA-256 得 `--base-root-index-sha256`、`--base-manifest-sha256`，并按 `baseVersion = sha256("manifest:<base_manifest_sha256>:root:<base_root_index_sha256>")` 派生（无总清单时为 `sha256("root:<base_root_index_sha256>")`）；三项必须与目标桶只读 base 根对象及 `init-base` 计划输出的 `base_version/base_root_index_sha256/base_manifest_sha256/base_snapshot_version_sha256` 一致，不能填合成样例值或臆造值。CLI 会读取目标桶这两个基础文件并核对总清单 `entryIndex` 与根索引摘要一致。本机直接对实际两个文件取 pins（不建额外文件）：

```bash
sha256sum "<BASE_ROOT>/native-features/index.json" "<BASE_ROOT>/.native-features-manifest.json"
python -c 'import hashlib,sys; rp,mp=sys.argv[1:3]; rs=hashlib.sha256(open(rp,"rb").read()).hexdigest(); ms=hashlib.sha256(open(mp,"rb").read()).hexdigest(); print("rootIndexSha256="+rs); print("manifestSha256="+ms); print("baseVersion="+hashlib.sha256(f"manifest:{ms}:root:{rs}".encode()).hexdigest())' "<BASE_ROOT>/native-features/index.json" "<BASE_ROOT>/.native-features-manifest.json"
```
- 首次编辑的 parent：`init-base` 写出的空 scopes 基线 version 文件作为 `--parent-version-file`，`--parent-package-root` 指向一个已存在空目录即可（无 scoped 对象）。后续连续编辑必须给**上一次当前 active 发布包的 exact parent 文件与包根**：`<PARENT_PACKAGE_ROOT>/native-features/updates/versions/<PARENT_VERSION_SHA>.json` 与 `<PARENT_PACKAGE_ROOT>`（建议同时给 `--parent-version-sha <PARENT_VERSION_SHA>`），不要给旧版本或空/占位父路径。
- 内部校验与默认阈值（手册自含）：几何合法性与洞数量守恒；事务内前后共边邻接不得丢失/新增；新增重叠与基线保留；事务 footprint 守恒/新空隙；未选邻面 SHA 必须前后一致（`unselected_feature_changed`）；选中 add/delete 与真实外缘变化默认 fail-closed，需显式 `--outer-boundary-evidence` 或小写 64 位 `--scope-lock`。面积单位 deg²，`OVERLAP_MIN_DEG2=1e-8`、`SLIVER_MAX_DEG2=5e-5`、`AREA_EPS_DEG2=1e-9`、`AREA_REL_TOL=1e-8`、`MIN_AREA=1e-12`，RTree 缺失仅有界回退 `FALLBACK_SCAN_LIMIT=2000`。`provableScope.limitations` 会如实报告无邻面（selected-only）、无父证据、RTree 回退/未登记等限制。
- 已锁源快照摘要：报告 `codeVersion.nativeFeatures.normalizedLfSha256` 必须为 `a24d81dd24e956a736dcc62d17b0e5cca4dba43bf727af05e55e0a42482e4fea`（`server/native_features.py` 按 LF 规范化后的 SHA-256）；`codeVersion` 同时给出 producer/validator/nativeFeatures 文件路径与 SHA-256，供复核记录。
- `plan` 成功时报告顶层包含 `producer`（原始 summary）与 `publicationBinding`（`version`/`versionSha256`、`manifestSha256ByScope`、`objects`、`baseVersion`、`parentVersion`、`validationReportSha256`）；失败时不生成 `publicationBinding`，也不产生对象。

### 3.1 复核报告与摘要（reviewed report/sha）

独立复核人检查 `<PLAN_REPORT_JSON>` 的 `validation.ok=true`、`conclusion=accepted`、`provableScope`、`affected` 前后 SHA、`transaction` 邻面/跨省对、`validation.metrics`、`codeVersion` 锁摘要与父证据，记录以下摘要并随包留档：

- `publicationBinding.validationReportSha256`（对报告 `codeVersion/baselineRoot/affected/transaction/validation` 规范 JSON 的 SHA-256）；
- `publicationBinding.versionSha256`（及 `producer.version` 的 key/bytes/sha256）；
- `publicationBinding.manifestSha256ByScope` 与 `objects`（含 `reused` 标记）。

外部审核回执通过 `--review-receipt` 传入 producer；`--fixture` 只用于合成样例，不能作为真实更新审批。

## 4. 运维 CLI：已实现子命令与实际参数

公共参数（四个子命令一致）：`--bucket <BUCKET>`、`--endpoint-url https://<ACCOUNT_ID>.r2.cloudflarestorage.com`、`--aws-cli <CMD>`（默认 `aws`，可传 JSON argv 列表，例如既有受限包装/`--profile` 参数；沿用官方 AWS CLI 的 profile/env 约定）、`--work-dir <EXISTING_TEMP_DIR>`（CLI 临时文件目录，必须是已存在目录）、`--command-timeout <SECONDS>`（默认 60）、`--receipt-out <JSON>`。CLI 只调用已授权的 AWS CLI，不读取/输出/生成凭据。

### 4.1 `init-base`：建立空 scopes 基线版本并激活

先只读计划（不加 `--apply`）：它**仍会通过 AWS CLI 真实读取目标桶**的 base root/manifest 与 current（`read_trusted_bucket_base`/`read_current`，需要可执行 `aws`/`--aws-cli`、存在的 `--work-dir` 与可用 profile/凭据），只是**不写云端**；不是离线命令。计划输出包含 `plan.base_version`、`plan.base_root_index_sha256`、`plan.base_manifest_sha256`、`plan.base_snapshot_version_sha256` 与 `plan_sha256`：

```bash
python -B web-next/tools/ctamap_native_publish_ops.py init-base \
  --bucket <BUCKET> --endpoint-url <ENDPOINT_URL> --work-dir <WORK_DIR>
```

审核 `plan_sha256` 后执行（`--apply` 必需，`--plan-sha256` 必需）：

```bash
python -B web-next/tools/ctamap_native_publish_ops.py init-base \
  --bucket <BUCKET> --endpoint-url <ENDPOINT_URL> --work-dir <WORK_DIR> \
  --apply --plan-sha256 <INIT_PLAN_SHA256> \
  --parent-version-out <BASE_SNAPSHOT_VERSION_JSON> \
  --receipt-out <INIT_RECEIPT_JSON>
```

- 语义：创建空 `scopes` 的基线 version（其 SHA-256 为返回 `version_sha256`，即 `<BASE_SNAPSHOT_VERSION_SHA>`），以 `If-None-Match: *` 首次激活 `current.json` 为 `generation=1`；非覆盖，若 current 已是同一基线版本则幂等返回 `already_initialized`，不同版本报 `current_exists`。
- `--parent-version-out` 把基线 version JSON 写到本地，供后续 `check/plan` 作为 `--parent-version-file`；首次真实发布前先完成本步，后续才能以真实父版本和空 scopes 基线做首次回滚。

### 4.2 `dry-run`：离线计划与严格绑定校验

```bash
python -B web-next/tools/ctamap_native_publish_ops.py dry-run \
  --bucket <BUCKET> --endpoint-url <ENDPOINT_URL> \
  --work-dir <WORK_DIR> \
  --package-dir <PLAN_OUT_PACKAGE_DIR> \
  --verified-list <PLAN_REPORT_JSON> \
  --version-sha <VERSION_SHA> \
  --require-publication-binding \
  --receipt-out <DRY_RUN_RECEIPT_JSON>
```

- 不调用 AWS CLI/网络，但现版仍要求 **D 盘 `--work-dir` 已存在**、`--aws-cli` 可解析为可执行文件（默认 `aws`，即使不联网也会校验）以及 bucket/endpoint 格式合法；随后按 key 排序打印上传动作与 `plan_sha256`，校验 `--version-sha` 与清单一致、version/manifest/patch 传递引用、reused 对象规则和本地字节摘要。
- 传 `plan` 报告时输出 `input_kind="topology_plan_report"`、`publication_binding_verified=true`、`validation_report_sha256`；报告不 accepted、binding 与 producer/version/manifest/objects/validation SHA 不匹配或任一字段被篡改均 `rc=2` fail-closed（`publication_binding_mismatch` / `plan_report_rejected` 等）。带 `--require-publication-binding` 时 producer summary 会报 `publication_binding_required`。
- 审核并记录 `<DRY_RUN_PLAN_SHA256>`（stdout/receipt 的 `plan_sha256`）。

### 4.3 `publish`：真实发布（仅部署/云工位）

```bash
python -B web-next/tools/ctamap_native_publish_ops.py publish \
  --bucket <BUCKET> --endpoint-url <ENDPOINT_URL> \
  --work-dir <WORK_DIR> \
  --package-dir <PLAN_OUT_PACKAGE_DIR> \
  --verified-list <PLAN_REPORT_JSON> \
  --version-sha <VERSION_SHA> \
  --require-publication-binding \
  --apply --plan-sha256 <DRY_RUN_PLAN_SHA256> \
  --receipt-out <PUBLISH_RECEIPT_JSON>
```

- 必须带 `--apply` 和与本次本地输入/配置重算一致的 dry-run `plan_sha256`，否则 `apply_required` / `plan_digest_required` / `plan_digest_mismatch`。
- 执行顺序：读取目标桶可信 base root index + base manifest 并核验 package/plan 的 `baseVersion/rootIndexSha256/manifestSha256` pins；若 current 存在则校验 current 及传递不可变链，`parentVersion` 必须等于当前 `current.version`（当前不存在时首次发布要求 `parentVersion=null`，支持 `If-None-Match:*` 首写；需要首次原版回滚时使用 `init-base` 流程）；对非 reused 对象 create-only PUT；真实回读全部对象并重算 SHA-256、验证 version→manifest→patch 图；再读 current 并以捕获的旧 ETag 一次 CAS 切 `generation+1`（带 `write-id` 元数据），最后回读 current。
- 不可变对象 412：若已有对象字节/摘要完全一致则幂等计入 `already_present_count`；不同字节报 `immutable_conflict` 且不覆盖 current。current CAS 失败 412 报 `competitor_conflict`，409 报 `current_conflict_409`；超时先读回，按 `write-id`/字节对账（`recovered_from_ambiguous` 或 `ambiguous_write_not_committed`），**不盲重试**。
- 成功回执关键字段：`status="published"`、`generation`、`version_sha256`、`plan_sha256`、`parent_version`、`base_version`、`uploaded_count`、`already_present_count`、`reused_object_count`、`readback_count`、`current_etag_before/after`、`result_sha256`、`input_kind`、`publication_binding_verified`、`validation_report_sha256`。

### 4.4 `rollback`：CAS 回滚到已激活版本/首次原版

```bash
python -B web-next/tools/ctamap_native_publish_ops.py rollback \
  --bucket <BUCKET> --endpoint-url <ENDPOINT_URL> \
  --work-dir <WORK_DIR> \
  --version-sha <OLD_ACTIVATED_VERSION_SHA> \
  --apply --receipt-out <ROLLBACK_RECEIPT_JSON>
```

- 仅允许回滚到 `current.version` 或 `activatedVersions` 中的版本；未激活报 `rollback_target_not_activated`，已是当前版本报 `rollback_noop`。
- 先回读目标 version/manifest/patch 全链路摘要与 base pins，再以当前旧 ETag 一次 CAS 切回且 `generation+1`；被替换版本保留在 `activatedVersions`，原始不可变对象不删除。回执字段含 `status="rolled_back"`、`from_version_sha256`、`to_version_sha256`、`generation`、`activated_versions`、`result_sha256`。
- 回滚到首次原版：`init-base` 激活的空 scopes 基线版本即原版；首次编辑发布后它在 `activatedVersions` 中，执行 `rollback --version-sha <BASE_SNAPSHOT_VERSION_SHA> --apply` 后最新读回恢复基础 root（无 patch 覆盖），历史 edit 版本保留在 `activatedVersions` 可显式读取。

## 5. 可照搬操作顺序（单事务）

1. **确定 root pins、身份与 active 最新状态**：对只读并绑定的两个基础文件 `native-features/index.json`、`.native-features-manifest.json` 实际字节算 SHA-256，得真实 `rootIndexSha256`、`manifestSha256`，再按 `baseVersion = sha256("manifest:<manifestSha256>:root:<rootIndexSha256>")` 派生（无总清单时为 `sha256("root:<rootIndexSha256>")`）；不要猜 pins。明确 `(year, level, province, featureId, baseFid/nextFid)` 与需要同步的共边邻面。连续修改前先读当前 active 最新（上次已激活父版本）并以其 `to.featureSha256` 作为本次编辑前基准；回滚只选 `current.version`/`activatedVersions` 中的已激活版本。
2. **建立 D 编辑副本与 `verified-list`**：复制 GPKG/catalog 到 D 工作目录编辑；把所有实际修改面及同 scope 内共享边界的邻面写入 `targets`；同批必须同一 `year/level` 且共边连通。需要真实审批时准备外置 `--review-receipt`（非 fixture）。
3. **初始化基线（仅首次/未初始化时）**：按 4.1 执行 `init-base` 计划→ `--apply --plan-sha256`，保存 `--parent-version-out <BASE_SNAPSHOT_VERSION_JSON>` 和 `<BASE_SNAPSHOT_VERSION_SHA>`（来自回执 `version_sha256`）。初始化后必须用真实 parent 路径，不要跳过父证据。
4. **`check` 验证**：按第 3 节运行 `check`；首次编辑传 `--parent-version-file <BASE_SNAPSHOT_VERSION_JSON> --parent-package-root <EMPTY_EXISTING_DIR>`，后续编辑传上次输出包的真实 version 文件与包根；检查 stdout 报告 `validation.ok=true`、`conclusion=accepted`、错误/告警与 `provableScope.limitations`。未通过不得生成发布对象。
5. **`plan` 生成对象与报告**：同参数运行 `plan --out <NEW_EMPTY_PACKAGE_DIR> > <PLAN_REPORT_JSON>`；确认仅输出变更对象（新 patch/manifest/version；历史复用对象标记 `reused:true`），记录 `publicationBinding` 各摘要。失败时退出码 2 且 `<NEW_EMPTY_PACKAGE_DIR>` 不应含可发布对象。
6. **复核报告与 sha**：按 3.1 独立复核 `<PLAN_REPORT_JSON>`，核验 `codeVersion.nativeFeatures.normalizedLfSha256 = a24d81dd...`、`validationReportSha256`、`versionSha256`、manifest/objects 摘要与生产者 summary 一致；核验 `affected` 的前后 feature/geometry SHA 和累计 patch 语义（连续修改时确认 `from` 仍为 root 原始状态）。
7. **`dry-run` + 严格绑定**：按 4.2 执行，传 `--verified-list <PLAN_REPORT_JSON> --version-sha <VERSION_SHA> --require-publication-binding`；确认 `input_kind=topology_plan_report`、`publication_binding_verified=true`，保存并审核 `<DRY_RUN_PLAN_SHA256>`。
8. **`publish`**：按 4.3 用同一 `<PLAN_OUT_PACKAGE_DIR>`、同一 `<PLAN_REPORT_JSON>`、同一 `<VERSION_SHA>`、同一 `<DRY_RUN_PLAN_SHA256>` 和 `--require-publication-binding` 执行；确认回执 `status=published`、`generation` 递增、`parent_version` 等于发布前 `current.version`（首次 `init-base` 流程下等于基线快照 SHA）、`readback_count` 覆盖全部对象。
9. **两域具体 featureId 读回**：在已部署的生产域 `shengshixian.com` 与 `www.shengshixian.com` 各读一次（只读既有 API，不新增入口）；`featureId` 做 URL 编码。字段口径：`/api/native-features-meta` 的 `rootIndexSha256`、`manifestSha256`、`fullCoverage` 来自不可变 **base** 根对象；`rootVersion` 是运行时合同 `versionId`，无激活更新时等于 base 版本 `sha256("manifest:<manifestSha256>:root:<rootIndexSha256>")`（无总清单为 `sha256("root:<rootIndexSha256>")`），存在激活更新（或显式历史 `version` 请求）时为 `sha256("updates:<activeVersion>:manifest:<manifestSha256>:root:<rootIndexSha256>")`（无总清单用 `root:<rootIndexSha256>`），随 **active** 版本变化且不等于 version SHA。发布成功判断 active 切换看 `rootVersion` 变化，同时确认 base 两字段仍等于 root pins。对每个目标要素返回修改后的几何/属性；对历史对照可加 `&version=<已激活版本 SHA>`（仅当该版本在 `current.version` 或 `activatedVersions` 中；需已部署支持增量读取的 Worker）：

```bash
for host in shengshixian.com www.shengshixian.com; do
  echo "== $host =="
  curl -fsS "https://$host/api/native-features-meta" | python -c 'import json,sys; d=json.load(sys.stdin); print({k:d.get(k) for k in ("rootVersion","rootIndexSha256","manifestSha256","fullCoverage")})'
  curl -fsS "https://$host/api/native-features?year=<YYYY>&level=<level>&province=<6位省级码或all>&featureId=<URL编码featureId>" | python -c 'import json,sys; d=json.load(sys.stdin); print({"rootVersion":d.get("rootVersion"),"features":len(d.get("features",[])),"first":(d.get("features") or [{}])[0].get("properties",{}).get("featureId")})'
  curl -fsS "https://$host/api/native-features?year=<YYYY>&level=<level>&province=<6位省级码或all>&featureId=<URL编码featureId>&version=<已激活版本SHA>" | python -c 'import json,sys; d=json.load(sys.stdin); print({"rootVersion":d.get("rootVersion"),"features":len(d.get("features",[]))})'
done
```

两域或 meta/feature 结果不一致时停止后续发布/回滚，先查部署传播/缓存；不要用任一域一致掩盖另一域异常。

10. **连续修改**：以上一次成功发布的状态作为新的编辑前 base，确保输入 base 的 feature SHA 等于父版本 active 的 `to.featureSha256`；`check/plan` 传上次包根的 version 文件与包根作为 `--parent-version-file/--parent-package-root`，生成累计 root→新状态 patch；旧父包文件不被修改/上传（`reused:true`），重复 6–9 步。若误用旧基线（SHA 不等于父 active）会报 `active_identity_base_mismatch`，必须重新取当前基线，不可绕过。
11. **回滚到首次原版与历史**：按 4.4 用 `<BASE_SNAPSHOT_VERSION_SHA>` 执行 `rollback --apply --receipt-out`；随后按第 9 步两域读回（无 `version` 应为基础原版；加 `&version=<FIRST_EDIT_VERSION_SHA>` 读回被回滚的首次编辑作为历史对照）。回滚不会删除任何不可变对象或历史版本。

### 5.1 重复/冲突处理速查

| 情形 | 已实现行为 / 错误码 | 处理 |
| --- | --- | --- |
| 清单同一 identity 重复 | 取最新并告警 `duplicate_identity_latest_only` | 复核确为最新目标；不要依赖自审批字段 |
| 目标前后未变 / 空清单 | `unchanged_feature` / `empty_batch`，rc=2 | 不生成假 patch |
| 拓扑 gap/overlap/共边丢失/未授权外缘/加删 | `new_gap` / `new_overlap` / `adjacency_lost` / `outer_boundary_changed_unexplained` / `unexplained_feature_add_delete` 等 | 修正几何或提供显式 `--outer-boundary-evidence`/`--scope-lock` 后重跑 |
| 未选邻面被改/消失/增加 | `unselected_feature_changed` | 未改邻面必须 SHA 不变 |
| 旧输入基线覆盖已有激活项 | `active_identity_base_mismatch` | 用父版本 active SHA 对应的当前基线重做 |
| 同一 version 已激活 | `version_already_active` | 不要重复发布；核对现有 current |
| 不可变键已存在 | 同字节幂等 `already_present_count`；异字节 `immutable_conflict` | 异字节不覆盖，查明冲突包 |
| current CAS 竞争者/409/超时 | `competitor_conflict` / `current_conflict_409` / `recovered_from_ambiguous` 或 `ambiguous_write_not_committed` | 读回 current 与 `write-id` 对账；不盲重试 |
| 报告/binding 被改或非 plan 报告 | `publication_binding_mismatch` / `publication_binding_required` / `plan_report_rejected` | 重新 `plan` 并复核摘要 |
| 回滚未激活/当前即目标/读回失败 | `rollback_target_not_activated` / `rollback_noop` / `rollback_readback_*` | 只选已激活版本；失败保持 current 不变 |

### 5.2 发布定版后的主线实体数据备份

发布定版且真实回执确认后，及时归档实际 base GPKG、本次选用的实物（GPKG/catalog/参考/叠加等实际输入副本）与 native root（`native-features/index.json`、`.native-features-manifest.json`、根/年索引、manifest 与 shards 等完整基线），写入已有归口 `<local-ctamap>/data`；D 盘只作临时，F 盘只留唯一代码，E 旧档保持只读不动，不另造第二归口。逐要素版本只保存新的 patch/manifest/version 对象、`current.json` 的版本号（`generation/version/activatedVersions`）及真实发布回执元数据，不把每个逐要素版本扩成整份 base 全量副本。

完整版本归档按串行方式写入 Z（不覆盖既有包；读回不一致就按真实字节重做），生成并保存真实 SHA-256 manifest（相对路径、字节数、SHA-256、对应 Git 完整 commit），随后按 manifest 逐项读回核验，并从 Z 副本做至少一个要素的恢复抽验（恢复加载后核对 feature SHA/geometry SHA 与发布回读一致）。回执必须把代码 Git 版本指针（完整 commit SHA）与 Z 可重现数据版本（native root/base pins/version SHA 与 manifest SHA）成对绑定。逐要素 patch 正文、历史私有信息、审批私有内容和凭据/本机私有路径不写入公网页面、公开 API 或公众构建。**当前 Z 仅计划锁已冷备，约 20GB 主体尚未归档、不算完成，旧 Z `partial` 也仍不算完整备份；只有真实 SHA manifest 读回与恢复抽验通过、以真实回执为准的归档才算完成。**

### 5.3 本地 `server/native_features.py` 根模式与生产写入边界

- 设置 `CTAMAP_NATIVE_ROOT` 后，本地 `server/native_features.py` 根模式也消费同一 `current → version → manifest → patch` 图：根下存在 `native-features/updates/current.json` 时，`/api/native-features` 读取当前激活 version、按 scope 解析 manifest 与 v1 patch，在只读 base 要素上内存叠加并返回；不存在 `current.json` 时按 base 根服务（无 native root 时保持 local-GPKG 回退合同）。`/api/native-features-meta` 的 `rootVersion` 与 Worker 一样随 active 版本派生，base pins（`baseVersion`/`rootIndexSha256`/`manifestSha256`）仍来自只读 base 根对象。
- **v2 默认关闭**：`server/native_features.py` 仅为兼容保留 `ROOT_PATCH_SCHEMA_V2` 与 `_ru_validate_patch_v2` 校验器，`ROOT_UPDATE_ALLOW_PATCH_V2 = False` 默认拒绝 v2 patch（`corrupt`/503）；不得默认开启 v2，也不得把 v2 视为已授权生产能力。Cloud Worker 侧的 v2 开关同样默认关闭，生产 v2 未授权。
- 版本与回滚语义与 Worker 对齐：显式 `version` 查询参数必须是 64 位小写十六进制且属于 `current.version` 或 `activatedVersions`，否则按合同拒绝；`current.json` 回滚/恢复后本地根模式自动读回目标版本或 `init-base` 空 `scopes` 基线。对象校验按字节长度、SHA-256、索引身份/字段与 `version → manifest → patch` 引用逐项 fail-closed；base 根对象与不可变对象只读，不写入。
- 本地根模式只有只读 GET，不执行 `init-base`/`publish`/`rollback`/`restore` 写入，也不提供、代理或新增任何生产写入口；**生产写入仍只走 Worker** 侧受控发布/审批路径，并沿用既有授权部署/云工位执行流程，本地 `server/native_features.py` 不承担生产写入。

## 6. 验证入口（轻量、无真实 R2 写）

- 现有合成测试 `web-next/tools/test_ctamap_native_publish_ops.py` 在脚本内生成小 fixture（已移除 `CTAMAP_FIXTURE_ROOT`），fake AWS CLI/S3 无网络/凭据；用 `CTAMAP_TEST_WORK_DIR="<local-ctamap>/work/<test-run>"` 指定专用 D 临时目录（脚本启动会清空该目录，勿指向要保留的数据），不写真实云。consumer 默认取 repo `web-next/cloud/native-feature-updates.mjs`（合入后）；当前测试文件合入中，仅在实际写手 commit 与主线 latest 对齐后按 repo 路径执行，未对齐前使用交付工位文件并显式设 `CTAMAP_CONSUMER_MODULE=<已有 native-feature-updates.mjs 路径>`。对齐后直接执行：

```bash
CTAMAP_TEST_WORK_DIR="<local-ctamap>/work/<test-run>" \
python -B web-next/tools/test_ctamap_native_publish_ops.py
```

交付时报告 22/22 通过，覆盖 `init-base` → 首次编辑 → 回滚基线、`plan` 报告 binding 接受与 5 类篡改拒绝、不可变幂等/冲突、CAS 竞争者 412、超时前后、指针损坏与基准不匹配、reused 回读等。

- 生产者小事务轻量样例：用隔离 fixture 的 GPKG/catalog/`verified-list` 执行 `check`（应 rc=0 且 `validation.conclusion=accepted`），以及对 `plan --out <NEW_EMPTY_DIR>`（accepted 时仅生成变更 patch/manifest/version 并绑定 `publicationBinding`；gap/overlap/坏几何时 rc=2 且无对象）。实际 `--help`（`check`/`plan` 与 CLI 四个子命令）已逐项核对，只有上面列出的参数进入可跑步骤。
- 已有隔离实时绑定演示（本地合成 bucket 状态，非真实 R2）：`init-base` 基线 version → 首次编辑 plan 报告 → `dry-run --require-publication-binding`（`input_kind=topology_plan_report`, `publication_binding_verified=true`）→ `publish`（generation 1→2）→ `rollback --version-sha <基线>`（generation 3，基线恢复且首次编辑留在 activatedVersions）。真实 R2 条件已由唯一云工位按授权完成私有同字节叶子探针 `412/412/200`；生产 `current.json` 未激活，真实逐要素发布未端到端完成。

## 7. 代码改动最短已存在命令链（单 master → 有锁构建 → 同包预览 → 正式回执）

本节只列当前环境已验证存在的入口，面向站点/Worker 代码改动，不是逐要素数据发布链。repo 的通用打包入口是 `web-next/cloud/package_site.py`（`--public-pages`，依赖 repo `npm ci`、`npm run build` 与 `web-next/README.md` 流程，本文不复制其逻辑）；本环境真实页面预览所用的是 **D 工位的轻量复用工具** `$ASSEMBLER`（新根同 SHA 副本 `<local-ctamap>/work/successor-kit/assemble_successor.py` 已就绪，旧根暂留兼容；切换完成后更新 `$ASSEMBLER`，并在下方两条命令显式传 `--work-parent`/`--changes-source`/`--public-years-source`；不在 repo 中，不要假设 repo 有同名命令）。该工具只读导出单个 master 提交的 `web-next`、按硬链接复用 D 依赖及锁定旧包 13d7848 未变字节，不写 Git、不部署、不扫描 270MB legacy/42MB changes 内容；锁定的旧包与旧回执保持不变。以下步骤仅由代码/部署工位执行，本次文档工位不执行云写/Git 写：

1. **单一 master 全提交**：以共享裸库 master 的完整提交及树为准，不做脏工作树拼装：

```bash
FULL_SHA=$(git --git-dir=<local-bare>/repo rev-parse master)
TREE_SHA=$(git --git-dir=<local-bare>/repo rev-parse "$FULL_SHA^{tree}")
```

`assemble_successor.py` 的 gate 会检查 `head` 与该 `<FULL_SHA>` 相等、树等于 `--expected-tree`、是基线 `13d7848` 后代、关键对齐路径与 `web-next/package-lock.json` 未变，并拒绝重新锁定 `85fe4e4`（`85fe4e4` 仅做过 preview 部署 `b4509d71`，不是正式生产；`13d7848` / `8c2dd109` 曾是正式部署，在 f5 晋级时留作留存回滚点（`release-13d7848` 旧包现仅作静态硬链接来源）；本次 phase 直接生产回滚点为 `fed8fac9` / `f5fc733`（经 `--production-rollback-release` 与 `--production-receipt` 校验真实生产回执），`85fe4e4` 不可再锁）。

2. **有锁构建（本机最新脚本）**：先只读预检，再按同一 `<FULL_SHA>`/`<TREE_SHA>` 构建输出到 F 盘新 release；`--commit`、`--expected-tree`、`--work-parent`、`--changes-source`、`--public-years-source` 为本次真实必传；若输入需按 transform spec 暂存到 D，先 export `YEARS_TRANSFORM_SPEC_JSON` 再执行（未设置时不附加该参数）：

```bash
# 先按本机实际目录 export 两个输入变量；未设置会明确报错，不依赖会被 shell 当作重定向的尖括号占位
CHANGES_SOURCE_DIR="${CHANGES_SOURCE_DIR:?请先 export CHANGES_SOURCE_DIR 为已校验的41号changes输入目录}"
PUBLIC_YEARS_INPUT_DIR="${PUBLIC_YEARS_INPUT_DIR:?请先 export PUBLIC_YEARS_INPUT_DIR 为78页公开年度输入目录}"
TRANSFORM_ARGS=()
if [ -n "${YEARS_TRANSFORM_SPEC_JSON:-}" ]; then
  TRANSFORM_ARGS=(--years-transform-spec "$YEARS_TRANSFORM_SPEC_JSON")
fi

python "$ASSEMBLER" gate \
  --commit "$FULL_SHA" --expected-tree "$TREE_SHA" \
  --work-parent "$CTA_WORK" \
  --changes-source "$CHANGES_SOURCE_DIR" \
  --public-years-source "$PUBLIC_YEARS_INPUT_DIR" \
  "${TRANSFORM_ARGS[@]}"

python "$ASSEMBLER" assemble \
  --commit "$FULL_SHA" --expected-tree "$TREE_SHA" \
  --work-parent "$CTA_WORK" \
  --changes-source "$CHANGES_SOURCE_DIR" \
  --public-years-source "$PUBLIC_YEARS_INPUT_DIR" \
  "${TRANSFORM_ARGS[@]}"
```

- `--work-parent` 必须显式给本次任务根 `"$CTA_WORK"`（即 `<local-ctamap>/work/<job-id>`）；本参数本身不要求目录预先存在（`gate` 向最近已存在祖先探测 D 容量，`assemble` 按需创建其下 `build-<short>-fast`），但启动段的 `$CTA_WORK/tmp`、`$CTA_WORK/work` 仍按 §启动 预建给 CLI 使用；重跑其下 `build-<short>-fast` 必须不存在/为空，因此重跑请改用新的独占任务叶子。不得省略后落到脚本默认的旧 `<local-work>`。`assemble` 的临时工作目录、years staging 均在该新 D 路径下；F 盘只生成目标 release。
- `--changes-source` 必须显式给已校验的 41号 changes 输入目录（即 `"$CHANGES_SOURCE_DIR"`；门禁核对 `index.json` SHA-256 `8b5179a062034e8ec4ed9afe93a66521118a7592187a2662a1329f0448f0debd`、2,019,318 字节、2447 条记录与 78 个年度 diffs）；迁前用当前已验证输入，迁后只改该值，不改包内摘要/版本 pin。
- `--public-years-source` 必须显式给 78 页小输入目录（即 `"$PUBLIC_YEARS_INPUT_DIR"`，无默认值）；`--years-transform-spec` 仅在需要把输入按 exact-copy transform 暂存到 D 时给，原输入只读。
- `--production-rollback-release` / `--production-receipt`：本次 phase 的直接生产回滚来源示例值分别为 `"<local-bare>/release-f5fc733"`（包 `<local-bare>/release-f5fc733/cloud-pages-f5fc733`，manifest SHA-256 `5deb93bb8410353d7be97744969c2042ed30f468a590a2beabda2fa7d7825eb3`，build-receipt SHA-256 `22258cd3208a624a62fc0d48e692464cd0f70018b00d6e07914e6d3f25c546ad`）与 `"<local-ctamap>/work/cf-f5fc733-production-20261219T123009Z-648/receipt-production-f5fc733.json"`（SHA-256 `7f8f54a36436bcd19aa7528b69101604f99218972b41ecf99e445ba22915c9e5`）；当前脚本默认值即指向该 `f5fc733` / `fed8fac9` 直接回滚目标，也可按需显式传参。
- 重跑路径：重跑或物理迁移后只改变量（`REPO_CHECKOUT`/`ASSEMBLER`/`CTA_WORK` 以及 `CHANGES_SOURCE_DIR`/`PUBLIC_YEARS_INPUT_DIR`）及三个路径参数（`--work-parent`/`--changes-source`/`--public-years-source`）；旧 F 基线 `<local-bare>/release-13d7848`、预览证据 `<local-bare>/release-85fe4e4`、`--release-parent`/`--old-release`/`--preview-release` 与 Git/版本/数据 pin 均不随盘位漂移。
- `gate` 不写任何文件；`assemble` 生成 `<local-bare>/release-<short>/cloud-pages-<short>`、`package-manifest.sha256`、`build-receipt.json`。`--commit` 必须是非已发布新主线全 SHA；已做过预览的 `85fe4e4`（仅 preview，非正式生产）的 manifest SHA-256 为 `d614d7b2d94f66a8808b8868f4ef821459726595b52c3491c004e7eef6aec816`，仅作历史对照；`13d7848` / `8c2dd109` 曾是正式部署，在 f5 晋级时留作留存回滚点，旧包 `release-13d7848` 仅作静态硬链接来源；本次 phase 直接生产回滚目标是 `fed8fac9` / `f5fc733`，不是 `13d7848`/`8c2dd109`。
3. **同包预览**：使用上一步生成的**同一个** `cloud-pages-<short>` 目录及其 manifest，构建后不重建、不改包；仅由唯一部署/云工位用既有受保护凭据和已验证本地 Wrangler 做 preview（不写生产、不改绑定，不在此处记录账号派生细节或 token）。已执行的真实预览已验证此命令形态（`85fe4e4` 仅预览、非正式生产；新提交会产生新的临时预览部署 ID，不把临时 ID 当默认）：

```bash
node <LOCAL_WRANGLER_JS> pages deploy <RELEASE_ROOT>/cloud-pages-<short> \
  --project-name shengshixian-v2 \
  --branch preview-<short>-<date> \
  --commit-hash <FULL_SHA> \
  --commit-message "<short> preview <date>" \
  --no-bundle
```

说明：repo 的 `web-next/server/serve.py --port 8912` 是源码构建（dist/legacy）的本机回环预览，不是该 Pages 包的预览；`web-next/cloud/package_site.py` 是 repo 通用离线打包路径，不要与 D 工位轻量工具混称。若当前工位无受保护凭据，只做本地构建/静态复核，不调用预览部署。

4. **正式回执**：以上构建产物自带 `build-receipt.json`（`ctamap.production_pages_package_receipt.v1`）与 `package-manifest.sha256`；预览由部署工位写 preview 回执，登记 `package_checks`（manifest/build receipt/worker SHA）、目标 `branch/commit/deployment id/url`、`checks`（canonical 未变、绑定未变、上传成功）与 `failures`。验收入口核对回执中 manifest SHA、commit、`boundaries`（`deployed/pushed/gitWritten/productionUpdated` 与 `oldPackagesUntouched`）及预览 `online` 读回；缺少匹配回执或 `failures` 非空不算正式完成。仓库 `gen`/public record 工具与生产上传不属于本节最短链，未在此处执行。

5. **同包正式晋级（仅部署工位、实际授权内）**：预览 PASS 并核完两域后，用与预览**同一个**包 `"$CANDIDATE"` 按已验证 Wrangler 晋级，不复制旧包、不改包、不在授权之外发请求：

```bash
node "$WRANGLER_JS" pages deploy "$CANDIDATE" \
  --project-name shengshixian-v2 \
  --branch master \
  --commit-hash "$FULL_SHA" \
  --no-bundle
```

晋级前记录实际上一版 canonical deployment ID（`13d7848` / `8c2dd109` 曾是正式部署，在 f5 晋级时留作留存回滚点；本次 phase 直接生产回滚点为 `fed8fac9` / `f5fc733`，以 `--production-rollback-release` 与 `--production-receipt` 校验的真实生产回执为准，不要用临时预览 ID 充当上一版 canonical）；晋级后核 `shengshixian.com` 与 `www.shengshixian.com` 两域，并在正式回执登记目标 deployment ID、commit、manifest SHA 与上一 canonical ID。实际执行以部署工位凭据与授权为准，本手册不代发请求。

## 8. 事故复盘补充规则

1. 检查点/进度摘要只作提示，不作事实源；宿主中断后按持久 verified journal、part 偏移与远端/目标只读对账续跑。同一批只留唯一活跃写者；终态以成本受控的独立目标读回与文件集核实为准，陈旧 summary 不参与判定。
2. Windows 本地目录/文件提升（rename/os.replace）与 Cloudflare 发布、远端条件写是不同提交点，不能声称跨服务原子事务。WinError 5 只说明本地 rename/replace 被拒；日志无句柄持有者或内存错误时不得猜“系统内存耗尽”。本地提交失败保留 staging/temp，记录错误码、重试和句柄线索，不删除证据。
3. 正式 304 是条件请求的有效缓存命中，不是缺失也不是 200 全长；Worker 已以 `staticAssetOk` 接受 304 且清空 body。验收需有匹配 ETag 的 GET/HEAD→304 空 body、失配 ETag→200 全长、真缺失→404 no-store 三类断言。
4. 旧 URL 只按证据定义范围：新旧包 manifest 差集和旧 URL 实测决定要处理的键；正常 URL GET/HEAD、cache-busting query 与 canonical origin 分开判定。purge API 成功、MISS 或 REVALIDATED 都不是终态；MISS 仍回旧字节说明该范围外还有来源。陈旧检查只作发现线索，不替代终态回读。
5. 发布事实分块登记（package/manifest、deployment/config、data、static/cache）。版本示例只引用同仓 `web-next/docs/releases/` 登记文件与字段（如 `ctamap.public-production-registration.v1` 的 `canonical/dataActivation/rollback`、`ctamap.public-code-only-registration.v1`、`ctamap.public-data-version-registration.v1`），按登记当前值判断；不把当前 canonical 写进长期 SOP，也不称某一 ID 为“最新”。
6. 既有断言入口（不新增命令）：包/清单用 `python -B -X utf8 web-next/cloud/test_package_site.py -v`；发布/回滚链用 `python -B web-next/tools/test_ctamap_native_publish_ops.py`（覆盖 `If-None-Match:*` 首写、`If-Match` CAS、不可变 412、readback mismatch、competitor 412、rollback activated/noop/timeout/before-commit、reused 回读、binding 篡改拒绝）；Worker/缓存根版本隔离用 `node --test web-next/cloud/test-native-features-edge-cache.mjs`（缓存键含 `rootVersion`，publish/rollback 后旧键不复用、浏览器响应 no-store）；静态 304 以 `staticAssetOk` 与已有 56/56 证据中的三类断言为准。云只读预检入口为 `web-next/cloud/check_environment.py`，不替代正式回执。原生年度/消费者合同由 `npm run test:annual-contract`（等价 `node --test web-next/cloud/test-native-annual.mjs`）覆盖，并作为 `npm run build:release` 首位门禁自动执行；其失败会中止后续步骤。
7. 真实根顺序与终验：先按 §3 对 base root index + manifest 取 SHA 并派生 baseVersion；再按 §4.3 回读 version→manifest→patch 与 current CAS（核对 `readback_count`、`current_etag_before/after`、`result_sha256`）；最后按 §5 第 9 步在两域验 `/api/native-features-meta` 与实际 `featureId` 的 `/api/native-features?...&featureId=<URL编码featureId>`。meta 的 `rootIndexSha256`/`manifestSha256`/`fullCoverage` 来自不可变 base 根对象；响应字段是 `rootVersion`（运行时合同 `versionId`），无激活更新时等于 base 版本，存在激活更新时内部 `activeVersion`（current/activated 版本，不是 meta 响应字段）参与派生 `sha256("updates:<activeVersion>:manifest:<manifestSha256>:root:<rootIndexSha256>")`，随 active 版本变化且不等于 version SHA；发布成功看 `rootVersion` 变化且 base 两字段仍等于 root pins，并读回实际 `featureId` 修改后的几何/属性。全国整树 prefill 实际以零根数据对象启动（`activation_entries=0`/`root_like_entries=0`/`search_entries=0`）并逐对象做完整远端 SHA 回读；78 个搜索齐后才允许落根，顺序为 `.native-features-full-scope-registry.json` → `native-features/index.json` → `.native-features-manifest.json` → `manifest.json`（catalog manifest 最后），缺搜索拒绝激活；该顺序不同于逐要素 `current.json` 的 If-None-Match/If-Match 条件写与回滚。journal/receipt 只记录写入时证据，不替代目标侧终验；冷落盘/大文件完结须成本受控的独立目标读回：按 contract 核实目标文件集、计数、总字节，抽样或预算内全量比 SHA，确认无 part/temp 残留，且不用陈旧 summary 判定。
8. 已实现且已有自动化证据的防线：状态锁、写入前条件 SHA/root 绑定、`staticAssetOk`/304 断言；全国 prefill 的持久 verified journal 与远端 SHA 对账已在本轮实际运行的 LF 工具中实现并在预填生效（fixture 的崩溃恢复/弱 ETag 拒绝/78 搜索后四根顺序通过），但 Git 登记/全量激活仍待验。后续共用门禁（Windows 目录提交的可恢复指针/单写者保护、按旧 URL 证据生成并验证 purge 清单等）可列待办。
9. 验证必须基于真实前序产物而非同一前像或 mock 自洽：回归覆盖基于上一冻结输出的第二次发布、连续代际与旧合法产品仍可用，页面可用性按 map/files 四态独立覆盖；preflight 实际解析真实 catalog/身份路径并保留子进程 stderr，不以配置字段存在代替身份证据；真实单拷+合法更新后若仅验证器解析误报，保留原失败原因并就地 finalize 同一派生件，不得自动二次拷贝。

## 9. 小改动（一两个相邻面）最小同步路径

- 适用：一两个共享共边/节点的相邻面直接同步；前置为正常 GeoPackage、WGS84（EPSG:4326）、外缘变化按既有 `--scope-lock`/`--outer-boundary-evidence`，且 search active 与当前 active 同版本。搜索补丁仍需按实际可用当前版本验证，不由本夹具替代。
- 实测夹具（private fake transport，未碰正式几何，仅本机 fake S3）：共边两面 `FixtureA`/`FixtureB` 在 4 面 scope 中变化；只选一面会因未选邻面 SHA 变化报 `unselected_feature_changed`（rc=2、不产生包），两面都选后 accepted。`check/plan/dry-run` 本身零上传（dry-run 只离线计划），3950B 是 `publish` 阶段上传（2 个 patch 856B+853B=1709B + manifest 1565B + version 450B + current 226B）；样本初始 `init-base` 前置 296B 另记。base root/manifest/year index/shard 未重写，原数据不重传，未变面读回 SHA 相同。末尾 `rollback` 只写 current 226B，不可变对象不变。真实发布仍需授权部署/云工位按既有流程执行。
- 既有命令链（参数、严格门控和回执字段沿用 §3、§4.1–4.4、§5；不新增入口）：
```bash
python -I -B web-next/tools/native_feature_update_plan.py check ...   # 两面及受影响邻面进入 targets；漏邻面 -> rc=2 unselected_feature_changed
python -I -B web-next/tools/native_feature_update_plan.py plan --out <NEW_EMPTY_PACKAGE_DIR> ... > <PLAN_REPORT_JSON>
python -B web-next/tools/ctamap_native_publish_ops.py dry-run --package-dir <PLAN_OUT_PACKAGE_DIR> --verified-list <PLAN_REPORT_JSON> --version-sha <VERSION_SHA> --require-publication-binding ...
python -B web-next/tools/ctamap_native_publish_ops.py publish ...   --require-publication-binding --apply --plan-sha256 <DRY_RUN_PLAN_SHA256>
python -B web-next/tools/ctamap_native_publish_ops.py rollback --version-sha <OLD_ACTIVATED_VERSION_SHA> --apply --receipt-out <ROLLBACK_RECEIPT_JSON>
```
- `check/plan` 按 §3 传 `--base-version/--base-root-index-sha256/--base-manifest-sha256`、`--parent-version-file/--parent-package-root`、`--scope-lock` 等；`dry-run/publish` 按 §4.2/4.3 复用 `<BUCKET>/<ENDPOINT_URL>/<WORK_DIR>` 参数，`publish` 确认 `status="published"`、`readback_count`、`plan_sha256` 与 dry-run 一致。
- 发布后按 §5 第 9 步在两域用真实 `featureId` 核验：`/api/native-features-meta` 的 `rootIndexSha256`/`manifestSha256` 仍等于 base pins 且 `rootVersion` 随 active 变化；`/api/native-features?year=<YYYY>&level=<level>&province=<省码或all>&featureId=<URL编码featureId>` 读回变后面的新几何/属性、未变面 SHA 保持；历史对照用 `&version=<已激活版本SHA>`。搜索补丁仍须按实际可用当前版本验证（本夹具未覆盖 search）。
- 边界：本流程只覆盖 Polygon/MultiPolygon 面要素逐要素 patch；普通独立 LineString/MultiLineString 不在 native-features 逐要素 scope（producer `invalid_geometry`、拓扑编辑 `Expected Polygon or MultiPolygon`、读侧 `要素几何类型无效`），十段线共享层另有作用域且只能整层物料替换；不要假称通用 Polygon 流程可处理 LineString/共享线层。
