# 本地复盘周期工具

`review_cycle.py` 使用标准库，仅做本地只读统计与台账追加，不修改 SOP、数据或仓库。运行环境需要 Python 3.12；以下 `<pkg>` 是本文件所在目录，路径和摘要由调用者提供。历史登记格式为 UTF-8 JSONL，根行的 `schema` 为 `ctamap.sop.review-cycle.revision-root.v1`，含 `revision_root`、`declared_member_count` 和 `members`；每个成员需提供年度、层级、feature_id、修改类别、复核结果与来源、前后及非目标摘要、实际应用状态和引用。旧档无法确认的 entity_id、round、首次结果和提交时间保持 null。可参考同目录测试中的合成样本。

```sh
python -I -B <pkg>/review_cycle.py status --history <history.jsonl> --history-sha256 <外部固定摘要> --require history
python -I -B <pkg>/review_cycle.py open-cycle --history <history.jsonl> --history-sha256 <外部固定摘要> --require history --ledger <ledger.jsonl> --cadence 30 --cycle-id CYCLE-example-001
python -I -B <pkg>/review_cycle.py close-cycle --history <history.jsonl> --history-sha256 <外部固定摘要> --require history --ledger <ledger.jsonl> --ledger-sha256 <开组后摘要> --cadence 30 --cycle-id CYCLE-example-001 --sop-before-file <before> --sop-after-file <after> --improvement <具体改进> --test-evidence-file <测试结果> --sop-application-receipt-file <应用回执.json> --sop-application-receipt-sha256 <外部固定摘要> --review-receipt-file <独验回执.json> --review-receipt-sha256 <外部固定摘要>
```

现有台账每次追加后返回 `ledger_sha256_after`；下次读取必须使用新的外部固定摘要或可信锚点。`--anchor-out` 必须是新文件：预检失败不追加；若追加成功后锚点写入失败，返回 `anchor_error` 和 `recovery.next_pin`，应先核对已追加条目，再用该新摘要恢复，不要重试同一追加。历史、映射、封存清单和回执摘要必须从可信带外渠道取得；与文件同时取得的自报摘要只能证明字节一致。固定摘要不证明现实中的应用、审查或测试确实发生，须由凭据签发方和独立审查保证真实性。

计数仅按稳定 `revision_root`；组内成员全部满足独验、真实修改和已应用条件才计一根。平铺成员的应用字段属于成员，根级改动总量只算一次；两者矛盾会输出诊断。共同使用一个包不是同一事项的证明；同一物理成员、前后快照及绑定证据在不同根重复出现时去重并告警，不完整重叠或缺少退役证明时排除歧义根并报告不完整。来源固定文件中的首次合格完整登记行顺序用于分组（根内全部成员齐全且本地资格检查通过的首个行位；历史先于证据，重放不重排），先选成员再排序计算覆盖摘要；该顺序是登记顺序，不是事件时间。

`status` 的 `verified_root_count` 是事项数；`distinct_review_batch_count` 为不同 review_id 数，不能替代实际应用批次；缺少应用 batch_id 时 `distinct_application_batch_count=null`。名录、crosswalk 等有独立身份命名空间的成员不会称为地图要素；身份未标明时 `map_feature_count` 为未知。耗时只由所有成员的真实 submitted_at 和 verified_at 计算；首次结果缺记录时为 null。数据返工与验收脚本返工分列，前者未知时不推断为零。

默认阈值 30。已有台账的阈值改变须在下一次开组时传入 `--cadence-change-file` 和 `--cadence-change-sha256`：回执 schema 为 `ctamap.sop.review-cycle.cadence-change-receipt.v1`，包含 `old_cadence`、`new_cadence`、`effective_from_cycle_id`、`effective_from_root_key`（当前首个待复盘根）、`ledger_sha256_before`、`reviewed=true`、`verdict=PASS`、`changed_by`、`reason`、非未来 `effective_at`。改变只从新组生效；旧组和未关尾数保留。只传新 `--cadence` 的 status 显示旧的有效阈值及需变更提示；旧组与已开组尺寸不变，待复盘/尾数只按调用阈值投影。

关账的应用回执 schema 为 `ctamap.sop.review-cycle.sop-application-receipt.v1`，需含 `receipt_id`、`application_status`（`applied_to_verified_derivative`、`merged` 或 `applied`）、`application_ref`、`applied_by`、非未来 `applied_at`、`sop_version`、`sop_sections`、实际 `sop_before_sha256` / `sop_after_sha256`、`improvements`、`test_evidence_sha256` 和可选的 `test_improvement_ref`。独验回执需包含 `receipt_id`、`cycle_id`、`verdict=PASS`、`independent_review=true`、`coverage_root_keys`、同样的 SOP 摘要、改进项、测试摘要，以及 `sop_application_receipt_sha256`、`reviewed_by`、非未来 `reviewed_at`；复核时间不得早于应用时间（可相等，按带时区时刻比较；早于时拒绝 `REVIEW_RECEIPT_BEFORE_APPLICATION`，台账若被重构为早于应用时间亦按 `LEDGER_CORRUPT` 拒绝）。测试结果必须表明有实际通过的测试且无失败，不能全部跳过。工具核验文件与回执绑定，无法独立鉴定自造日志或远端应用行为；应只固定经独立核验的原始凭据。

真实 r4 历史摘要为 `9fc4cf69bd8efcb97e09d930dab414ea6c87fa0489a8c71bb9d7a1944c9bb5e7`；海南新封存清单摘要为 `ef6f80760ec069836990eae4aa26983a34536c8a85c964c5743451e443d3f85d`。海南旧、新证据是同一根的前后快照，应分别固定并核对；当前入口一次接受一个封存证据根，不能宣称自动合并两个快照。真实未结项不得作为已通过根。测试命令：`python -I -B -m unittest discover -s <pkg>/tests -v`。
