# SOP v5 fast-lane 附录（234 槽位一次扫描与快速主线合入）

本附录只简化标准版 1949–2026 省/地/县逐要素修订的**调度与证据组织**，不覆盖原 SOP 或标准精简版；不新增数据写权限、不自动改几何/属性、不授权发布或推送。实现入口为
`web-next/tools/sop_guard/src/sop_guard/fastlane.py` 与 `web-next/tools/fastlane_sop.py`，仅用 Python 标准库。

## 1. 234 槽位一次扫描（不重读大 GPKG 几何）

- 以 `ylslot:<year>:<level>` 为准，一次读入已有 `review-slot-ledger-20261221` 的 234 个槽位（78 年 × 省/地/县，base 链 + append-only updates 链全部校验）以及 atlas P0 receipt/registers（`batch-receipt.json`、截图/问题/来源 pin 登记）。
- **不重新读取或打开源 GPKG/几何 blob**；`geometry_sha` 沿用 ledger 的元数据摘要（`geometry_read=false`），不把元数据摘要宣称为真实几何内容校验。
- 一次扫描输出三件套到全新目录（拒绝覆盖既有目录）：
  - `scan-234.jsonl`：每槽一条记录，至少含 `year/level/slot_key/feature_id/source_fid/admin_code/entity_id/crs/layer_sha/geometry_sha/attribute_sha/empty_geometry/topology/parent_child/adjacency/screenshot_refs/issues/revision_root/independent_verdict/publication_status/gap_state/lane/priority_band/score/source_pin_ids`，并附模板状态与阻塞原因。
  - `priority-queue.jsonl`：按 `priority_band`（P0→P3）与分数排序的去重队列；每条含 `closure_id`、`blocked_by`、`next_action`、`claim_slot_id`。队列对重复 `slot_key`、冲突 `closure_id`、冲突 `claim_slot_id` fail-closed 拒绝（完全相同的重复项才可折叠）。
  - `slot-template-state.json`：逐槽模板状态与验收状态；`scan-summary.json` 记录输入链摘要、计数与输出 SHA。
- 评分覆盖 P0 证据问题（同码多列、远距部件候选、human visual review gate）、`overview-only` 年度概览（缺逐层图）与 `missing`（缺真实截图）；缺失/概览缺口优先，P0 证据问题直接提升到高优先级带。合成/mockup 截图不计真实覆盖。

## 2. 模板 `complete` 与 `accepted` 分离

- `template complete`：模板扫描字段齐全、来源 pin/哈希/CRS/问题容器等结构完整；只表示“记录生成完整”，**不是验收通过**。
- `accepted`：必须同时满足模板 complete、独立复核 `independent_verdict=pass`、无未关闭 ledger/atlas 问题、`lane != C`、具备真实逐层图证据且发布状态合法。任何缺失、人工门禁或合成图都只能是 `not_accepted` 并列出阻塞原因。
- 禁止把 `complete`、`candidate`、本地合成测试或 pending 写成 `accepted`。

## 3. 三通道 A/B/C 与包级门禁

- **Lane A（属性确定性）**：无几何/身份/跨省/研究推断升级信号的属性确定性事项。批后按批次清单 SHA 固定种子抽检 5%，样本数为 `ceil(0.05 × N)` 且至少 1 条（池非空时）；同种子重跑选择完全一致。抽检通过前不得视为可自动应用。
- **Lane B（有界几何）**：空几何计数、几何摘要缺失/不匹配、拓扑/父子/邻接失败、父级旗标等可控几何范围。验收必须是**批级**接口：校验 `verification_scope=delta+chain`、每个 delta 对象恰好一次且 `pass`、无失败子检查、批内全部为 Lane B；任何缺项/失败/混入 Lane A 或 C 都拒绝。
- **Lane C（跨省/国界/海域/身份不确定/研究推断）**：任何 C 信号强制 `manual_gate=true`、`review_required=true`、`notForAutoApply=true`、`auto_apply_allowed=false`，不得进入 Lane B 自动验收、不得自动应用，必须人工裁定与独立复核。
- 规则只允许**升级**不允许降级：A→B→C 取最高通道；调用方 `requested_lane` 只能升高不能降低已触发的通道。C 信号包括跨省、国界、海域、身份冲突/同码多行/身份不确定及研究推断标记。

## 4. 截图策略：逐要素降为图级 + 接触表

- 常规审查不再要求每个要素单独截图；改为**图级（year×level 真实整图）** 加**接触表（contact sheet）**汇总可疑区域/标签，逐要素只在确有必要时补充。
- 截图必须是真实登记且 `counts_as_real_coverage=true`；合成、mockup、demo 图永不计数真实覆盖。当前仅 `overview-only`（年度概览省底图）时记 `overview_only_missing_per_level_map`，仍缺真实逐层图；无真实图记 `missing_real_year_level_screenshot`。截图仅证展示层，不替代拓扑/原件核验。

## 5. 事件触发全量复核

- 以下事件发生时触发受影响范围乃至全量的只读复核与队列重算，不依赖固定周期：源文件/来源 pin SHA 变化、ledger/update/截图链变更、atlas P0 receipt 或问题板更新、Lane C 人工门禁解除、批次 delta 链追加、新独立复核结论或回滚事件。
- 触发后重新生成到新目录/新批次（禁止覆盖旧扫描、旧批次或历史回执）；重大事件立即人工登记并保留现场。全量复核仍遵循只读扫描、不重读 GPKG 几何的元数据边界；需要真实几何时另走既有只读审计工具并另立证据，不在本工具内伪装执行。

## 6. 国界原件只读与 research_inferred 属性

- 国界、外层壳、海域/岛礁、原始 GPKG、历史原件与已锁定回执一律**只读**；不因审查/快速通道改写、不重算原件、不把推断写入原件。涉及国界/海域/跨省的事项自动进入 Lane C 人工门禁。
- `research_inferred` 属性只允许作为旁文件（sidecar）候选证据，挂 `candidateRef`、`appliesTo`、`attachmentPath`，标明 `sidecarOnly=true`、不进入公开 8 字段、不改历史原件、不自动跨年传播、不自动应用；未知字段写 `null` + `unknown`，不编造文号/日期/哈希。`inferred_research` 槽位强制 Lane C。

## 7. 批次/增量清单与 append-only 链

- 每批生成唯一 `batch_id`（`batch-YYYYMMDD-NNN`）的 `delta-manifest` 与 `batch-manifest`，至少支持：`base_pins`（源原件 pin）、`delta_objects`（对象 id/路径/前后 SHA/change）、`reused_objects`（复用对象及来源）、`unchanged_scopes`（未改 scope 及基线 SHA）、`result_root`、`verification_scope="delta+chain"`。
- 批次链 `batches/batch-chain.jsonl` 为 append-only 哈希链，记录上一链头、manifest/delta 文件 SHA 与批次序号；`batch-verify` 逐项校验链链接、文件 SHA、序列、批次唯一性、manifest 与 delta 引用、结果根一致及未登记文件。
- **禁止覆盖历史批次**：同名 `batch_id`、已存在的 manifest/delta 文件一律拒绝写入；旧批次文件被改动或出现未登记文件即 fail-closed。历史批次只能追加新批次并留回执。

## 8. 快速主线 CAS 合入

- 改动在全新临时 worktree（detached，基于当前 F master）实现与测试，只提交代码/文档/测试，不写生产数据；提交前用既有 `precommit_admission_gate.py` 绑定每个源文件前后 SHA 与测试回执（含测试日志 SHA）。
- 单一提交父提交必须等于合入前 F master；合入使用**非强制 CAS fast-forward**（`git update-ref refs/heads/master <new> <old>` 语义），不做 force push、不改写历史、不创建长期分支；不合入则保留旧 master 与回滚锚点。
- 合入后读回新 commit/tree/blob、测试日志与回滚锚点，清理临时 worktree/ref；不推 GitHub、不部署 Cloudflare/生产。

## 9. 命令示例（路径占位）

```bash
# 只读扫描既有 234 槽 ledger + atlas P0 receipt，输出到全新目录
python -I -B web-next/tools/fastlane_sop.py scan \
  --ledger <review-slot-ledger-leaf> --atlas <atlas-p0-leaf> --out <new-scan-dir>

# 批次追加清单与链校验（拒绝覆盖历史）
python -I -B web-next/tools/fastlane_sop.py batch-append --root <batch-root> --spec <spec.json>
python -I -B web-next/tools/fastlane_sop.py batch-verify --root <batch-root>

# Lane A 5% 抽样（seed 固定为批次清单 SHA256）
python -I -B web-next/tools/fastlane_sop.py lane-a-sample \
  --input <priority-queue.jsonl> --batch-manifest-sha256 <batch-manifest-sha256>

# 合成 unittest（不触碰真实数据；合成图不计真实覆盖）
python -I -B -m unittest discover -s web-next/tools/sop_guard/tests -v
```
