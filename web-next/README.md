# CTAmap 协作地图

新版网站位于 `web-next/`。在此目录下运行 `npm ci`。本机预览需按 `runtime/paths.example.json` 配置私有 `runtime/paths.json`，运行 `npm run build` 和 `python server/serve.py --port 8912`。旧地址与评论依赖另行准备的 `legacy/` 镜像。仓库不包含研究原件、生成数据、提案库或密钥。

## 组装公开版

使用 Node.js 24、Python 3.12 和已安装 Shapely 的环境。以下 Bash 示例中的环境变量由维护者在本机设置，分别指向公开分片源、审核通过的岛屿修订目录、展示目录库、原生年度包目录、研究交付目录和两份事件表。使用空的发布输出目录，保留上次通过验收的产物。

```bash
set -e
python cloud/build_public.py --source "$NATIONAL" --years {1949..2026} --output runtime/cloud-release --island-overlay "$CTAMAP_ISLAND_DIR" --catalog "$CTAMAP_CATALOG" --r1-dir "$CTAMAP_R1_GPKG_DIR"
python cloud/build_downloads.py --source runtime/cloud-release --output runtime/cloud-release/downloads --years {1949..2026}
python qa/verify_public_islands.py --root runtime/cloud-release
python tools/build_year_pages.py --public-root runtime/cloud-release --dist runtime/annual-public
python tools/build_changes.py --r1-dir "$CTAMAP_R1_DIR" --gpkg-dir "$CTAMAP_R1_GPKG_DIR" --master "$CTAMAP_EVENT_MASTER" --report
python tools/build_modern_changes.py --baseline "$CTAMAP_MODERN_BASELINE" --search-root runtime/cloud-release/packages
python tools/build_supplement.py --db "$CTAMAP_R1_DIR/data/ctamap.sqlite"
python tools/build_snapshot_diffs.py
npm run build:release -- --output runtime/pages-candidate
```

历史线索按来源和年度对象关联。`runtime/changes/unlocated.json` 保留未定位记录。年度差异仅说明相邻快照存在差别。

## 地图编辑与审核

本机需要 Python 及 Shapely 2、Node.js，并在项目目录执行 `npm ci`；按开头说明配置数据并启动服务。进入 `/edit/`，选择年度、层级、省份和区域；使用移动点、增加点或删除点编辑共享边界，可撤销和重做。共享点的修改会同步影响相邻区域；仅支持当前图层同年同级完整共享的边，外缘、跨省边界或不重合的边不可这样编辑。

分割时选择区域，绘制至少两点的分割线，填写新区域名称和代码后执行分割。分割线不能沿边界重叠，且必须将一个多边形部件恰好分为两份；未分割的岛屿保留在原区域。检查受影响对象，填写依据和理由并提交待复核。版本冲突时保留当前编辑，重新加载最新图层并核对后再提交。

审核人在 `/review/` 查看并处理拓扑提案，须与提交人不同。本机审核使用独立浏览器会话及审核口令；云端使用不同的已授权账户。采纳后更新协作编辑图层，年度发布快照不会自动改变，仍需拓扑核验并按发布流程重新生成。

测试入口：`node qa/test_topology.mjs`、`node qa/test_validate_change.mjs`、`node cloud/test-topology.mjs`；本机隔离接口和分割测试为 `python -B qa/e2e/topology_api.py`、`python -B qa/e2e/topology_split.py`。浏览器验收使用 `python -B qa/e2e/topology_browser.py --dist <构建目录>`，需要 Playwright、浏览器及测试所需真实编辑底图。

`runtime/pages-candidate` 用于 Pages。核实公开范围后，将 `runtime/cloud-release` 的公开对象按原键名放入 R2 并绑定 `DATA`。D1 使用 `cloud/schema.sql` 初始化并绑定 `DB`（已含线索表与触发器），已有数据库需依次应用 `cloud/migrations/001_upgrade_review_triggers.sql`、`002_upgrade_review_identity.sql` 和 `003_upgrade_clues.sql`，并保留既有协作表、账号表和触发器。可选设置 `EDIT_LAYERS_ENABLED=true`，从 R2 的 `edit-layers/` 读取匹配的编辑底图；未提供时使用公开底图。配置 `PUBLIC_ORIGIN`、`PROPOSALS_POSTING_MODE=authenticated`、`ACCESS_ISSUER`、`ACCESS_AUD` 及审核人员白名单 `ACCESS_REVIEWER_EMAILS`。在隔离环境验证登录、提交和独立审核。生产域名保留原有评论路径。组装命令不会上传文件或修改生产数据库。
