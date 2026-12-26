# CTAmap 协作地图

在 `web-next/` 目录运行 `npm ci`，按 `runtime/paths.example.json` 配置本机私有 `runtime/paths.json`。旧地址与评论依赖另行准备的 `legacy/` 镜像。仓库不包含研究原件、生成数据、提案库或密钥。

## 本地开发预览

使用 Node.js 24 与 Python 3.12。在两个终端从 `web-next/` 启动：

```bash
# 终端 1：8911 提供只读地图与年度数据
python -B server/serve.py --port 8911
```

```bash
# 终端 2：构建前端并启动真实 Worker 的本地预览
npm run build:web
node tools/preview-worker.mjs --dist dist --port 8915 --proxy-origin http://127.0.0.1:8911
```

访问 `http://127.0.0.1:8915/`。代理只向 8911 转发白名单内的 `GET`/`HEAD`，提交与审核由预览 Worker 处理，默认使用内存 SQLite。需要跨重启保留测试数据时，用 `--db runtime/preview.sqlite` 指向新文件。需复用时显式加 `--reuse-db`，它只核验结构，不执行迁移。验证区划查询或编辑基线时，按 `node tools/preview-worker.mjs --help` 指定已核验的只读数据根与所需登记摘要。

预览默认不读取管理令牌。要测试审核角色，向本机进程注入两枚仅用于本地的不同测试令牌，并在预览命令中加 `--allow-admin-token-env`。预览不启用真实发信。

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

编辑提案进入 `pending` 队列。获授权的 AI 可从 `/api/v1/review-queue` 读取待审条目并追加建议，首次建议可将条目标记为 `advised`。人工管理员在 `/review/` 终审，须与提交人独立。批准只更新审核队列状态与记录，**不写地图 overlay，不改变正式地图或年度快照**。改动须另行核验并按发布流程上线。

公开查阅免登录。编辑、贡献、公开留言和私密线索提交均须填写用户名与邮箱。公开留言的用户名作为 `author` 显示，联系邮箱始终私密。私密线索正文与附件默认私密，申请公开时只在审核通过后展示明确提交的公开内容。贡献联系方式单独保存，公开回执及机器审核响应均不返回。访客提交、管理员授权、机器审核和回复通知均独立于已退役的账号登录、注册与 OAuth。

离线验证：

```bash
node --test cloud/test-v4-guest-edits.mjs cloud/test-contribution-review.mjs cloud/test-guest-messages.mjs qa/test_v4_startup.mjs
```

## Pages 与 D1 配置

`runtime/pages-candidate` 用于 Pages。核实公开范围后，将 `runtime/cloud-release` 的公开对象按原键名放入 R2 并绑定 `DATA`。组装命令不会上传文件或修改生产数据库。

- **全新库**：参照本机预览，以 `cloud/schema.sql`、`cloud/accounts.sql`、`cloud/clues.sql` 初始化，再按序应用 `cloud/migrations/001` 至 `007` 的相应 SQL。`accounts.sql` 已有 `provider_message_id`、`sent_at`，跳过 `008_account_email_code_send_metadata.sql`。然后依次应用 `009_public_intake.sql`、`010_contribution_review.sql`、`011_guest_messages.sql`，最后绑定 `DB`。
- **旧库升级**：先备份并核对已应用迁移，保留已有数据与历史账号表。按序补齐缺失的 `001` 至 `007`，用 `PRAGMA table_info(account_email_codes)` 检查 `008` 的两列。两列都缺时应用 `008`，只缺一列时只补缺失列，两列均在时跳过。再按 `009 → 010 → 011` 补齐未应用的迁移。`010` 依赖 `009` 的公开回执表。
- 设置 `PUBLIC_ORIGIN` 为实际 HTTPS 部署来源。通过 Worker Secrets 分别配置 `CTA_ADMIN_TOKEN` 与 `CTA_REVIEW_AGENT_TOKEN`，**每枚至少 32 字符且两枚必须不同**，用 `Authorization: Bearer` 传递。缺少或无效的令牌停用对应角色，两枚相同则两类授权都拒绝。机器审核权限仅限读取和提建议，管理员权限用于人工终审与私密管理。可选 `EDIT_LAYERS_ENABLED=true` 用于读取已配置的编辑底图。

## 访客回复邮件（默认停用）

只有后台管理员回复可触发访客邮件。留言或线索的提交回执不表示已发信。回复邮件与旧登录验证码完全独立，`AUTH_EMAIL_PROVIDER` 不控制回复邮件。

计划启用真实腾讯云 SES 时，单独设置 `GUEST_REPLY_EMAIL_PROVIDER=tencent-ses`，并配置：

| 配置项 | 用途 |
| --- | --- |
| `AUTH_EMAIL_FROM` | 腾讯云 SES 已验证的发件地址。变量名沿用历史配置。 |
| `TENCENT_SES_SECRET_ID`、`TENCENT_SES_SECRET_KEY` | 仅通过 Worker Secrets 注入。示例、仓库和日志禁止填写真实密钥或令牌。 |
| `TENCENT_SES_REGION` | `ap-guangzhou` 或 `ap-hongkong`。 |
| `TENCENT_SES_GUEST_REPLY_TEMPLATE_ID` | 公开留言回复通知模板的数字 ID，模板只用 `{{record}}`（公开回复标识）。 |
| `TENCENT_SES_PRIVATE_REPLY_TEMPLATE_ID` | 私密线索回复模板的数字 ID，模板只用 `{{reply}}`（私密回复正文）。 |
| `TENCENT_SES_ALLOWED_RECIPIENTS` | 可选测试白名单，多个精确邮箱地址用逗号分隔。 |

未单独启用、发件配置无效或相应模板缺失时，对应邮件不会发送。**启用前先核对 `guest_reply_mail_outbox` 中积压的 `pending` 和 `retryable` 记录**，确认哪些历史回复仍应发送，再启用并以白名单验证。超时、网络错误或供应商结果不明确的记录可能标为 `unknown`，先人工核对 SES 投递记录，禁止盲目重发。
