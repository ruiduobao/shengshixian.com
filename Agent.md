# Agent.md

本仓库是 CTAmap 网站公开代码仓库，公开网站源码、发布记录与相关工具，便于浏览、复现与协作。它不是数据仓库，不包含完整行政区划数据、GPKG、内部研究明细、生产凭据或私有运行配置。

## 目录导航

- [`web-next/`](web-next/)：现行网站主源码（Vue 前端、Cloudflare Worker 后端、构建与校验工具），详见 [`web-next/Agent.md`](web-next/Agent.md)。
- [`web-next/docs/releases/`](web-next/docs/releases/)：公开发布记录（release records）与数据版本登记；网站与数据实际启用范围以这里最新记录为准。
- [`docs/`](docs/)：早期站点文档。
- [`tools/`](tools/)、[`utils/`](utils/)、[`tests/`](tests/)：公共脚本、工具与测试。
- [`CTAmap-site-backup/`](CTAmap-site-backup/)：历史站点备份（只读参考）。

## 当前可用范围（以发布记录为准）

- 网站生产版本、验收与回滚信息见 [`web-next/docs/releases/`](web-next/docs/releases/) 下按版本登记的最新 `public-release-record.json`（历史记录保留在该目录，供追溯）。
- 截至已提交的公开 release 记录（例如 [`stage-1999-phase.production.json`](web-next/docs/releases/stage-1999-phase.production.json) 与 [`data-version-full-1949-2026.local.json`](web-next/docs/releases/data-version-full-1949-2026.local.json)）：公开网站当前启用 **1999 年地图相位**（1999-only；`fullCoverage=false`、`fullNationalClaimed=false`、`downloadsClaimed=false`）；同团队 **1949–2026 原精度完整产品**已完成整理与冷归档登记（78 年、234 图层、8072 scopes），但 `activated=false`，未全国上线；下载与全史检索未发布/未上线。实际可用范围随后续发布变化，请以 [`web-next/docs/releases/`](web-next/docs/releases/) 中最新记录为准，不把这一轮状态当作恒定范围。
- 公开代码包含**默认关闭**的邮件相关模块（Tencent SES provider 与通知代码）；默认不启用，代码公开不等于邮件功能上线或提供公开邮件服务，生产启用状态以 release record 为准。
- 数据修订、检索索引等登记中的 `local_verified` / `not_published` / `local_sealed` 状态不等于线上可用功能。
- 核对**在线可用范围**时，优先查看公开站点当前的年份/相位接口与 [`web-next/docs/releases/`](web-next/docs/releases/) 最新公开 release ledger；本文件只作导航，不把历史状态写成恒定范围。

## 公开快照与历史

- 本仓库采用**连续增量公开快照历史**，已通过多次 fast-forward 延续同步；每个快照 commit 在提交信息中标注对应源提交，历史可追溯。公开历史并非私有主仓的 1:1 全历史，不包含未验证变更、内部资料或凭据。
- 发布记录、版本范围、验收与回滚点集中在 [`web-next/docs/releases/`](web-next/docs/releases/)；网站版本与数据启用状态请查最新 release record。

## 维护规则

- 文档、示例与注释只使用相对路径；不要提交本地绝对路径、内部目录、账号、邮箱、令牌、密钥、环境变量文件、SQLite 数据库或私有线索/审核数据。
- 不把数据文件、GPKG 或发布包提交到本仓库；数据另行归档与发布。
- 修改后按 [`web-next/package.json`](web-next/package.json) 运行相关检查与测试；不修改冻结发布包或历史发布记录来改写状态，状态变化应新增记录。
- 候选、实验与本地验证不等于已上线；上线结论只依据发布记录与独立验收回执。
