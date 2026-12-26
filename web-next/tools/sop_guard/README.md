# `sop_guard` — 审查登记工具使用说明

`sop_guard` 是一个仅用 Python 标准库实现的本地审查登记工具，用于把截图问题、来源锁定、
前后像对比、独立复核和批次清单登记成只追加、可校验的证据。它只登记证据，**不修改任何数据或代码**。

- 版本：`0.2.1`（与 `sop_guard.__version__` 一致）
- 运行环境：Python 3.12，仅标准库，无网络调用。
- 依赖：无第三方包。

## 它不做什么（非发布边界）

- 不自动修改几何，不生成/应用 patch，不做跨年 lineage fanout，不提供 publish/rollback。
- 不是发布授权、上线或生产验收凭据；`candidate` / `local_verified` 不等于已发布。
- 只写调用者指定的证据根目录；拒绝受保护路径段、盘根、盘符相对路径（如 `X:`、`X:foo`）、绝对路径与 `..` 逃逸。
- 来源 pin 缺失字段即 `pending`，不能推进 issue。

## 用法

以下命令可在任意工作目录执行；`run_cli.py` 会把自身相对的 `src` 加入 `sys.path`，因此
`python -I -B`（无 `PYTHONPATH`）即可运行。`<evidence>` 指独立的候选/证据目录，`<pkg>` 指本包目录。

```bash
# 运行单元测试（隔离模式，不写字节码；测试证据根在系统临时目录，可用 TEMP/TMP/TMPDIR 重定向）
python -I -B -m unittest discover -s <pkg>/tests -v

# 生成合成 demo 证据并封存清单（仅验证流程，不是真实证据）
python -I -B <pkg>/run_cli.py demo --root <evidence>

# 未封存内部扫描：检查四条必需日志齐全非空、哈希链、截图、绑定文件
python -I -B <pkg>/run_cli.py verify --root <evidence>

# 已封存严格校验：对照封存清单与带外固定的清单摘要
python -I -B <pkg>/run_cli.py verify --root <evidence> \
    --manifest <evidence>/sha256-manifest.json \
    --manifest-sha256 <demo 输出中的 seal.manifest_sha256>
```

`demo` 结束时会输出 `seal.manifest_path` 与 `seal.manifest_sha256`；它们分别对应
`verify` 的 `--manifest` 与 `--manifest-sha256` 参数。

## 封存摘要的信任边界

- **未封存扫描**（`verify --root`）：能发现缺日志、空日志、链篡改、行内截断/跳号、截图与绑定文件变更；
  **不能**发现“整条日志尾部整行删除、剩余链仍自洽”的截尾，因为没有任何外部锚点。输出为
  `mode=unsealed`、`seal_status=unsealed`，仅表示内部一致与齐全，不作为验收凭据。
- **已封存校验**（`verify --manifest`）：封存清单绑定四条必需日志的条数、字节、文件哈希与末行摘要，
  以及全部文件哈希、绑定的本地来源文件与回执快照；缺失、整行截尾、追加行、篡改均拒绝
  （输出 `seal_status=sealed_verified` 或 `sealed_failed`）。
- **带外固定**：只有当初优先从可信渠道取得封存清单的 SHA-256 并用 `--manifest-sha256` 传入
  （输出 `manifest_pinned=true`），才能发现“日志与清单被一起重写”。不传该参数时只说明证据与清单一致，
  不证明清单来源可信。
- 即使校验通过，也只证明证据目录与清单一致，不证明外部真实世界事实，也不替代独立复核与发布回读。

## 数据格式与模块

- `src/sop_guard/`：`util.py`（写边界与哈希）、`jsonl_store.py`（哈希链只追加 JSONL）、
  `source_pin_registry.py`、`issue_board.py`、`screenshot_register.py`、`audit_ledger.py`、
  `manifest_validator.py`、`system.py`、`cli.py`。
- `schema/`：issue、screenshot、source-pin、batch-manifest、jsonl-envelope 的 JSON Schema。
- 只追加日志：`issue-board.jsonl`、`source-pins.jsonl`、`screenshots.jsonl`、`audit-ledger.jsonl`；
  无 update/delete API，篡改/截断/跳号一律 fail-closed。

## 已知限制

- 单写手假设：JSONL 链无跨进程文件锁。
- manifest 校验器只校验结构、身份唯一性与不可变约束，不核验真实几何/拓扑/来源真实性。
- 未实现 CanonicalFeatureDB、LineageFanoutPlanner、AdjacencyParentClosure。

## 独立复核的判定规则

- 复核引用的 `source_pin_ids` 必须都是 issue 已登记的可用 pin；`independent_groups_count`
  不接受调用方自报，而是按引用的可用 pin 实时推导：共享同一 `sha256`（同一原件的副本）或同一
  `same_source_group`（同源族）的 pin 归并为一组，组数必须与声明一致才写入。
- SEV-1/2 复核 PASS 至少需要 2 个独立来源组；单份原件的多个副本只算一组。
- 合入/独立通过/关闭只接受“当前有效”的最新 PASS：最新 review 必须是 PASS，且与最新
  verification 的 before/after/nontarget 摘要一致、与当前轮次一致、评审后未发生新轮次、
  新 verification、目标重解析或修改类别变化。后续 FAIL、新修改或换轮都会使旧 PASS 失效。
