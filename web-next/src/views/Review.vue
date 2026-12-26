<script setup>
/*
 * /review/ —— 管理员审核台入口。
 *
 * 该视图已从“公开账号 + 审阅口令”的旧流程整体切换为管理员授权码后台：
 *   - 鉴权只用 `Authorization: Bearer <CTA_ADMIN_TOKEN>`，授权码仅存在于页面内存；
 *   - 不再探测 /api/session、不再读取 Cookie、不再提供本机审阅口令或登录跳转；
 *   - 提案、公开留言、私密线索统一在 ModerationApp 内处理。
 *
 * 历史组件说明（保留能力、不再走旧流程）：
 *   `src/review/TopologyReview.vue` 与 `src/clues/ClueReview.vue` 仍保留在源树中，
 *   供后续维护或并入新后端时复用（几何对照、附件处理逻辑仍有参考价值），
 *   但不再从 /review/ 挂载：它们依赖已退役的 Access 角色会话与 X-Review-Token，
 *   在这里展示只会暴露失效的登录路径。对应能力改由
 *   ModerationGeometryCompare.vue 与 ModerationMessagesPanel.vue 承担。
 *   归档清单与启用前提登记在 `src/review/moderationLegacy.js`（纯元数据，不加载）。
 */
import ModerationApp from '../review/ModerationApp.vue'
</script>

<template>
  <ModerationApp />
</template>
