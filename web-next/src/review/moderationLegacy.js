/*
 * 旧审核组件归档登记（仅文档/元数据，不执行任何导入或请求）。
 *
 * /review/ 已切换为管理员授权码后台：`src/views/Review.vue` 只挂载
 * `ModerationApp.vue`，不再引用下列旧组件。它们仍保留在源树中便于日后
 * 把其中仍通用的能力（几何对照、附件信息展示）搬迁到新的审核台，但
 * 不得再被旧账号/会话鉴权路径直接挂回 /review/：
 *
 *   - `src/review/TopologyReview.vue`
 *       旧多面拓扑审核面板，依赖 /api/topology/reviews + Access 会话或
 *       X-Review-Token（均已在本版退役）。其几何对照能力已由
 *       `ModerationGeometryCompare.vue` 重写；不要再从 Review.vue 引入。
 *
 *   - `src/clues/ClueReview.vue`
 *       旧线索处理面板，依赖 /api/clues 的登录会话；新的私密线索/留言
 *       处理由 `ModerationMessagesPanel.vue` + `/api/admin/messages*` 承担。
 *
 * 保留这些文件的唯一目的是参考与后续维护；它们不在任何路由中挂载，
 * 也不会随审核台页面加载。若未来需要重新启用，应先将其鉴权改为
 * `Authorization: Bearer <CTA_ADMIN_TOKEN>` 并只由审核台 shell 引用。
 */

export const LEGACY_REVIEW_MODULES = Object.freeze([
  Object.freeze({
    id: 'topology',
    path: 'src/review/TopologyReview.vue',
    status: 'archived',
    replacedBy: 'src/review/ModerationGeometryCompare.vue',
    reason: '依赖已退役的 Access 会话 / X-Review-Token 与 /api/topology/reviews'
  }),
  Object.freeze({
    id: 'clues',
    path: 'src/clues/ClueReview.vue',
    status: 'archived',
    replacedBy: 'src/review/ModerationMessagesPanel.vue',
    reason: '依赖已退役的登录会话 /api/clues 审核接口'
  })
])

export const LEGACY_REVIEW_RUNTIME = Object.freeze({
  mounted: false,
  auth: 'admin-bearer-only',
  entry: 'src/views/Review.vue'
})
