<script>
/*
 * 匿名联系方式（用户名 + 邮箱）的单一校验来源。
 *
 * 与云端 cloud/guest-access.mjs 的 readContact() 保持同一口径：
 *   - username 去空白后 1–60 字，拒绝控制字符、零宽/双向字符与站点保留名；
 *   - email ≤254 字、本地段 ≤64 字、单个 @、点分域名，拒绝控制字符。
 * 只返回 { username, email }，多余字段一律丢弃，报错文案固定、不回显输入。
 *
 * 这里只做前端预校验，服务端仍会重新校验；联系方式只用于私下回复，
 * 不进入公开提案、地址栏或任何本地存储，调用方负责不落盘。
 */
export const GUEST_USERNAME_MAX = 60;
export const GUEST_EMAIL_MAX = 254;
export const GUEST_EMAIL_LOCAL_MAX = 64;

const CONTROL_RE = /[\u0000-\u001F\u007F-\u009F]/;
const INVISIBLE_RE = /[\u200B-\u200F\u202A-\u202E\u2060-\u2064\uFEFF]/;
// 与 guest-access.mjs 的 EMAIL_RE 同义：一个 @、点分域名、无空段。
const EMAIL_RE =
  /^[^\s@<>()[\],;:\\"]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$/;

// 只挡“冒充站点/管理员”的保留名，普通机构或学术昵称不受影响。
const RESERVED_CJK_PREFIXES = ['ctamap', '官方', '管理员', '站长', '审核员'];
const RESERVED_CJK_EXACT = new Set(['系统', '版主', '客服', 'root', 'sysop']);
const RESERVED_ASCII_SUBSTRINGS = ['ctamap', 'moderator', 'webmaster'];
const RESERVED_ASCII_EXACT = new Set([
  'root', 'system', 'sysop', 'support', 'staff', 'owner', 'reviewer',
  'administrator', 'admin', 'servicedesk', 'helpdesk', 'operator', 'manager',
  'official'
]);
// 与 guest-access.mjs 的 foldForImpersonation 同集合：折叠后再判断是否整体是保留名。
const FOLD_SEPARATORS_RE =
  /[\s\-_.·•・~～!！?？,，。:：;；'‘’"“”()（）[\]【】{}｛｝<>《》|/\\]+/g;
// 独立的 "admin" 词才是冒充；“academic”“webadmin notes”“adminnotes” 不算。
const ASCII_TOKEN_BOUNDARY_RE =
  /(?:^|[\s\-_.·•・~～!！?？,，。:：;；'‘’"“”()（）[\]【】{}｛｝<>《》|/\\])admin(?:$|[\s\-_.·•・~～!！?？,，。:：;；'‘’"“”()（）[\]【】{}｛｝<>《》|/\\])/;

function guestError(field, message) {
  return { ok: false, field, message };
}

function foldForImpersonation(value) {
  return value.toLowerCase().replace(FOLD_SEPARATORS_RE, '');
}

function normalizeUsername(raw) {
  if (typeof raw !== 'string') return guestError('username', '用户名不能为空');
  const value = raw.trim();
  if (!value) return guestError('username', '用户名不能为空');
  if (Array.from(value).length > GUEST_USERNAME_MAX) {
    return guestError('username', `用户名最多 ${GUEST_USERNAME_MAX} 个字符`);
  }
  if (CONTROL_RE.test(value) || INVISIBLE_RE.test(value)) {
    return guestError('username', '用户名含不支持的字符');
  }
  // 普通空格允许（如“浙江大学历史地理团队 1999 组”）；制表符/换行等仍拒绝。
  if (/\s/.test(value.replace(/ /g, ''))) {
    return guestError('username', '用户名含不支持的字符');
  }
  if (value.includes('@')) return guestError('username', '该用户名不可使用');
  const folded = foldForImpersonation(value);
  if (!folded) return guestError('username', '该用户名不可使用');
  if (RESERVED_ASCII_SUBSTRINGS.some((part) => folded.includes(part))) {
    return guestError('username', '该用户名不可使用');
  }
  if (RESERVED_ASCII_EXACT.has(folded)) return guestError('username', '该用户名不可使用');
  if (ASCII_TOKEN_BOUNDARY_RE.test(value.toLowerCase())) {
    return guestError('username', '该用户名不可使用');
  }
  if (RESERVED_CJK_PREFIXES.some((prefix) => folded.startsWith(prefix))) {
    return guestError('username', '该用户名不可使用');
  }
  if (RESERVED_CJK_EXACT.has(folded)) return guestError('username', '该用户名不可使用');
  return { ok: true, value };
}

function normalizeEmail(raw) {
  if (typeof raw !== 'string') return guestError('email', '邮箱不能为空');
  const value = raw.trim();
  if (!value) return guestError('email', '邮箱不能为空');
  if (value.length > GUEST_EMAIL_MAX) return guestError('email', '邮箱长度无效');
  if (CONTROL_RE.test(value) || INVISIBLE_RE.test(value) || /\s/.test(value) || !EMAIL_RE.test(value)) {
    return guestError('email', '邮箱格式无效');
  }
  const at = value.lastIndexOf('@');
  const local = value.slice(0, at);
  const domain = value.slice(at + 1);
  if (!local || local.length > GUEST_EMAIL_LOCAL_MAX || !domain || !domain.includes('.')) {
    return guestError('email', '邮箱格式无效');
  }
  return { ok: true, value };
}

/** 校验并返回 { ok: true, username, email } 或 { ok: false, field, message }。 */
export function validateGuestContact(source) {
  if (!source || typeof source !== 'object' || Array.isArray(source)) {
    return guestError('username', '请填写用户名和邮箱');
  }
  const username = normalizeUsername(source.username);
  if (!username.ok) return username;
  const email = normalizeEmail(source.email);
  if (!email.ok) return email;
  return { ok: true, username: username.value, email: email.value };
}
</script>

<script setup>
import { computed, useId } from 'vue'

/*
 * 匿名联系方式输入组件：<GuestContact v-model:username="username" v-model:email="email" />
 * 原生 required + type=email 提供第一道校验；用户名为空/超长时同步展示提示。
 * 仅供编辑提交与留言复用；组件本身不写 localStorage/sessionStorage，也不改 URL。
 */
const props = defineProps({
  username: { type: String, default: '' },
  email: { type: String, default: '' },
  idPrefix: { type: String, default: 'guest-contact' },
  disabled: { type: Boolean, default: false },
  note: { type: String, default: '' },
  // 简洁模式：用于留言板首屏，去掉说明段与默认提示，仅保留必填字段与无障碍标签；
  // 编辑提交等旧场景默认（compact=false）仍保留完整说明。
  compact: { type: Boolean, default: false }
})

const emit = defineEmits(['update:username', 'update:email'])

const autoId = useId()
const baseId = computed(() => {
  const raw = String(props.idPrefix || '').trim()
  const clean = raw.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '')
  return clean || `guest-contact-${autoId}`
})
const usernameId = computed(() => `${baseId.value}-username`)
const emailId = computed(() => `${baseId.value}-email`)
const helpId = computed(() => `${baseId.value}-help`)

const localCheck = computed(() => validateGuestContactLocal(props.username, props.email))
function validateGuestContactLocal(username, email) {
  if (username && username.trim().length > GUEST_USERNAME_MAX) {
    return { username: `用户名最多 ${GUEST_USERNAME_MAX} 个字符` }
  }
  if (email && email.trim().length > GUEST_EMAIL_MAX) {
    return { email: '邮箱过长' }
  }
  return {}
}

const hintText = computed(
  () =>
    props.note ||
    '邮箱只用于审核人员私下联系，不会出现在公开提案、公开记录、地址栏或本地存储中。'
)
const showLead = computed(() => !props.compact)
// 简洁模式只在调用方显式给出说明时展示提示，避免与页面级声明重复。
const showHint = computed(() => (props.compact ? Boolean(props.note) : true))
</script>

<template>
  <fieldset class="guest-contact" :class="{ 'guest-contact--compact': compact }" :disabled="disabled" :data-guest-contact="baseId">
    <legend class="guest-contact__legend">联系方式</legend>
    <p v-if="showLead" class="guest-contact__lead">
      无需登录，填写用户名与邮箱即可提交。
    </p>
    <div class="guest-contact__grid">
      <div class="guest-contact__field">
        <label class="guest-contact__label" :for="usernameId">
          用户名 <span class="guest-contact__required" aria-hidden="true">*</span>
        </label>
        <input
          :id="usernameId"
          class="guest-contact__input"
          type="text"
          :value="username"
          required
          :maxlength="GUEST_USERNAME_MAX"
          autocomplete="nickname"
          spellcheck="false"
          :aria-describedby="helpId"
          :aria-invalid="localCheck.username ? 'true' : null"
          placeholder="例如：张三 / 某研究组"
          :disabled="disabled"
          @input="emit('update:username', $event.target.value)"
        />
        <p v-if="localCheck.username" class="guest-contact__error" role="alert">
          {{ localCheck.username }}
        </p>
      </div>
      <div class="guest-contact__field">
        <label class="guest-contact__label" :for="emailId">
          邮箱 <span class="guest-contact__required" aria-hidden="true">*</span>
        </label>
        <input
          :id="emailId"
          class="guest-contact__input"
          type="email"
          :value="email"
          required
          :maxlength="GUEST_EMAIL_MAX"
          autocomplete="email"
          spellcheck="false"
          :aria-describedby="helpId"
          :aria-invalid="localCheck.email ? 'true' : null"
          placeholder="用于审核人员私下回复"
          :disabled="disabled"
          @input="emit('update:email', $event.target.value)"
        />
        <p v-if="localCheck.email" class="guest-contact__error" role="alert">
          {{ localCheck.email }}
        </p>
      </div>
    </div>
    <p v-if="showHint" :id="helpId" class="guest-contact__hint">{{ hintText }}</p>
  </fieldset>
</template>

<style scoped>
.guest-contact {
  margin: 0;
  padding: 14px 16px 12px;
  border: 1px solid var(--color-border, #e3ded2);
  border-radius: var(--radius-card, 12px);
  background: linear-gradient(180deg, #fffdf8, var(--color-surface, #faf9f5));
  color: var(--color-text, #142f40);
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.04);
  min-width: 0;
}

.guest-contact__legend {
  padding: 0 6px;
  font-size: var(--text-2xs, 11px);
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--color-accent-strong, #05635e);
}

.guest-contact__lead {
  margin: 2px 0 10px;
  font-size: var(--text-sm, 13px);
  line-height: 1.6;
  color: var(--color-text-secondary, #3c5766);
}

.guest-contact__grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px;
}

.guest-contact__field {
  display: grid;
  gap: 5px;
  min-width: 0;
}

.guest-contact__label {
  font-size: var(--text-sm, 13px);
  font-weight: 600;
  color: var(--color-text, #142f40);
}

.guest-contact__required {
  color: var(--color-danger-text, #9b3b2e);
}

.guest-contact__input {
  box-sizing: border-box;
  width: 100%;
  min-height: 40px;
  padding: 9px 11px;
  border: 1px solid var(--color-border-control, #8f8776);
  border-radius: var(--radius-control, 6px);
  background: #fff;
  color: var(--color-text, #142f40);
  font: inherit;
  font-size: var(--text-base, 15px);
}

.guest-contact__input::placeholder {
  color: var(--color-text-placeholder, #5e6f76);
}

.guest-contact__input:focus-visible {
  outline: 2px solid var(--color-focus-ring, #087f78);
  outline-offset: 2px;
  border-color: var(--color-accent, #087f78);
}

.guest-contact__input[aria-invalid='true'] {
  border-color: var(--color-danger-line, #b4544b);
}

.guest-contact__error {
  margin: 0;
  font-size: var(--text-xs, 12px);
  line-height: 1.5;
  color: var(--color-danger-text, #9b3b2e);
}

.guest-contact__hint {
  margin: 10px 0 0;
  font-size: var(--text-xs, 12.5px);
  line-height: 1.6;
  color: var(--color-text-muted, #566b74);
}

.guest-contact:disabled,
.guest-contact[disabled] {
  opacity: 0.7;
}

@media (max-width: 640px) {
  .guest-contact {
    padding: 12px 13px 10px;
  }

  .guest-contact__grid {
    grid-template-columns: 1fr;
    gap: 10px;
  }
}
</style>
