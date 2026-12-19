# Agent.md

`web-next/` 是 CTAmap 网站现行主源码目录，包含 Vue 前端、Cloudflare Worker 后端、发布记录与构建/校验工具。仓库根说明见 [`../Agent.md`](../Agent.md)。

## 目录导航

- [`src/`](src/)：Vue 前端源码（视图、组件、地图/图集、编辑器、线索、管理端与共享模块）。
- [`cloud/`](cloud/)：Worker 入口与后端模块、数据库迁移、打包脚本及对应测试。
- [`tools/`](tools/)：变化索引、历史检索索引、原生要素发布/校验与数据修订工具。
- [`qa/`](qa/)：变更检查（`check_changes.py`、`check_change_context.py`）、发布守卫（`release_guard.py`）、下载/年度格式冒烟、拓扑检查与 `e2e/` 端到端测试脚本。
- [`docs/releases/`](docs/releases/)：公开发布记录与数据版本登记；当前启用范围以这里最新记录为准。
- [`public/`](public/)：静态资源（含年鉴页图片等）；[`research-public/`](research-public/)：公开研究投影白名单与清单。
- [`runtime/`](runtime/)：仅跟踪 [`paths.example.json`](runtime/paths.example.json) 模板；真实运行时路径配置被忽略、不入库，部分发布步骤使用本地 `runtime/` 生成物。
- [`compat/`](compat/)：旧链接/旧路由兼容映射与校验（`legacy-*.json`、`legacy-links.csv`、`legacy-route-map.json`、`verify_legacy.py`）。
- [`legacy-tools/`](legacy-tools/)：历史镜像构建、修复、本地服务与校验脚本（只读迁移辅助）。
- [`server/`](server/)：本地服务与后端参考/测试实现。
- `legacy/` 仅用于本地临时内容并在 `.gitignore` 中忽略，不在公开树中；旧站兼容请使用 `compat/` 与 `legacy-tools/`。

## npm 脚本（[`package.json`](package.json)）

- `npm run dev`：Vite 开发服务；`npm run preview`：预览构建。
- `npm run build:web`：前端 Vite 构建；`npm run build:pages`：调用 `tools/build_year_pages.py` 生成逐年/年鉴页面（需 Python）。
- `npm run build`：先 `build:web` 后 `build:pages`。
- `npm run check:changes`：运行 `qa/check_changes.py` 与 `qa/check_change_context.py`。
- `npm run build:release`：受控发布链（`tools/link_changes.py` 链接变更并应用审核修正 → `check:changes` → `build:web` → `qa/release_guard.py` → `cloud/package_site.py`，使用本地 `runtime/annual-public` 输入）。
- 依赖安装使用 `npm ci`（存在 [`package-lock.json`](package-lock.json)）；Python 依赖见 [`requirements-annual.txt`](requirements-annual.txt)。

## 当前可用范围（指向发布记录）

- 发布版本、验收与回滚登记集中在 [`docs/releases/`](docs/releases/)；具体生产版本以该目录下按版本登记的最新 `public-release-record.json` 为准（例如 `8944019-20261220` 记录，历史记录保留供追溯）。
- 截至 [`docs/releases/stage-1999-phase.production.json`](docs/releases/stage-1999-phase.production.json) 等已提交记录：生产仅启用 **1999 年地图相位**（1999-only；`fullCoverage=false`、`fullNationalClaimed=false`、`downloadsClaimed=false`）；同团队 **1949–2026 原精度完整产品**已整理冷归档但 `activated=false`，全国未上线；下载与全史检索未上线。后续变化以 [`docs/releases/`](docs/releases/) 最新记录为准。
- 公开代码包含**默认关闭**的邮件相关模块（Tencent SES provider、通知模块）；默认不启用，不代表邮件上线或提供公开邮件服务。
- `docs/releases/` 中数据修订、检索索引的 `local_verified` / `not_published` / `local_sealed` 记录不等于线上功能。
- 核对**在线可用范围**时，以公开站点当前年份/相位接口与 [`docs/releases/`](docs/releases/) 最新公开 release ledger 为准；本文件不把某一轮线上状态写成恒定承诺。

## 边界

- 只使用相对路径；不提交本地绝对路径、内部目录、账号、密钥/令牌、真实邮箱、环境变量文件、SQLite 数据库、私有线索/审核数据。
- 不修改冻结发布包或历史发布记录；变更后运行测试与发布校验，按受控流程发布。
- 候选与本地验证不等于已上线；不把一轮线上状态写成恒定承诺，实际范围查 release record 与独立验收回执。
