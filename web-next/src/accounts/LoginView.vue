<script setup>
import { computed, nextTick, onMounted, ref } from 'vue'
import {
  AuthApiError,
  githubLoginUrl,
  isValidEmail,
  normalizeEmail,
  sanitizeReturnTo,
  startEmailVerification,
  verifyEmailCode
} from './api.js'
import {
  applyUser,
  authState,
  loadAuthSession,
  logoutCurrentUser
} from './store.js'

const returnTo = ref('/')
const step = ref('email')
const email = ref('')
const code = ref('')
const emailError = ref('')
const codeError = ref('')
const formError = ref('')
const info = ref('')
const sending = ref(false)
const verifying = ref(false)
const loggingOut = ref(false)
const logoutError = ref('')
const done = ref(false)
const emailInput = ref(null)
const codeInput = ref(null)

function readReturnTo() {
  if (typeof window === 'undefined') return '/'
  const params = new URLSearchParams(window.location.search)
  return sanitizeReturnTo(params.get('returnTo'), { origin: window.location.origin })
}

const AUTH_ERROR_TEXT = {
  github_cancelled: '已取消 GitHub 授权，请重新登录。',
  github_unavailable: 'GitHub 登录暂时未能完成，请重试。'
}

function readRedirectError() {
  if (typeof window === 'undefined') return ''
  const params = new URLSearchParams(window.location.search)
  const raw = params.get('error') || params.get('authError') || ''
  if (Object.prototype.hasOwnProperty.call(AUTH_ERROR_TEXT, raw)) return AUTH_ERROR_TEXT[raw]
  return String(raw)
    .replace(/[\u0000-\u001F\u007F]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 300)
}

returnTo.value = readReturnTo()
const redirectError = ref(readRedirectError())

const ready = computed(() => authState.status === 'ready')
const user = computed(() => authState.user)
const emailProvider = computed(() => ready.value && authState.providers.email === true)
const githubProvider = computed(() => ready.value && authState.providers.github === true)
const noProviders = computed(() => ready.value && !emailProvider.value && !githubProvider.value)
const busy = computed(() => sending.value || verifying.value)
const backLabel = computed(() => (returnTo.value === '/' ? '返回首页' : '返回原页面'))
const githubHref = computed(() => githubLoginUrl(returnTo.value))
const userName = computed(() => {
  const name = user.value && typeof user.value.name === 'string' ? user.value.name.trim() : ''
  return name || '已登录'
})
const configDetail = computed(() => {
  const message = typeof authState.message === 'string' ? authState.message.trim() : ''
  return message || '当前服务端未启用邮件登录或 GitHub 登录。'
})
const emailDescribedBy = computed(() =>
  [
    'login-email-hint',
    emailError.value ? 'login-email-error' : '',
    formError.value ? 'login-form-error' : ''
  ]
    .filter(Boolean)
    .join(' ')
)
const codeDescribedBy = computed(() =>
  [
    'login-code-hint',
    codeError.value ? 'login-code-error' : '',
    formError.value ? 'login-form-error' : ''
  ]
    .filter(Boolean)
    .join(' ')
)

function errorText(error, fallback) {
  if (error instanceof AuthApiError && typeof error.message === 'string' && error.message.trim()) {
    return error.message
  }
  if (error && error.kind === 'validation' && typeof error.message === 'string' && error.message.trim()) {
    return error.message
  }
  return fallback
}

function focusEmail() {
  nextTick(() => emailInput.value?.focus())
}

function focusCode() {
  nextTick(() => codeInput.value?.focus())
}

function retrySession() {
  redirectError.value = ''
  loadAuthSession({ force: true })
}

async function sendCode({ resend = false } = {}) {
  if (busy.value || done.value) return
  redirectError.value = ''
  const value = normalizeEmail(email.value)
  if (!isValidEmail(value)) {
    if (!resend) {
      step.value = 'email'
      emailError.value = value
        ? '请输入有效的邮箱地址，例如 name@example.com。'
        : '请输入邮箱地址。'
      formError.value = ''
      focusEmail()
    } else {
      formError.value = '邮箱地址无效，请更换邮箱后重试。'
    }
    return
  }

  sending.value = true
  formError.value = ''
  emailError.value = ''
  codeError.value = ''
  info.value = ''
  try {
    await startEmailVerification({ email: value })
    email.value = value
    code.value = ''
    step.value = 'code'
    info.value = resend
      ? `验证码已重新发送至 ${value}，请检查收件箱（含垃圾邮件）。`
      : `验证码请求已发送，请检查 ${value} 的收件箱（含垃圾邮件）。`
    focusCode()
  } catch (error) {
    formError.value = errorText(
      error,
      resend ? '重新发送验证码失败，请稍后重试。' : '发送验证码失败，请稍后重试。'
    )
    if (error instanceof AuthApiError && error.status === 503) {
      loadAuthSession({ force: true })
    }
    if (!resend) focusEmail()
  } finally {
    sending.value = false
  }
}

async function verifyCode() {
  if (busy.value || done.value) return
  redirectError.value = ''
  const value = code.value.trim()
  if (!value) {
    codeError.value = '请输入邮箱验证码。'
    formError.value = ''
    focusCode()
    return
  }
  if (value.length > 64) {
    codeError.value = '验证码格式不正确，请检查后重试。'
    formError.value = ''
    focusCode()
    return
  }

  verifying.value = true
  formError.value = ''
  codeError.value = ''
  try {
    const result = await verifyEmailCode({ email: email.value, code: value })
    applyUser(result.user)
    done.value = true
    info.value = ''
    await nextTick()
    window.location.assign(returnTo.value)
  } catch (error) {
    codeError.value = errorText(error, '验证失败，请检查验证码后重试。')
    if (error instanceof AuthApiError && error.status === 503) {
      loadAuthSession({ force: true })
    }
    focusCode()
  } finally {
    verifying.value = false
  }
}

function onSubmit() {
  if (step.value === 'email') return sendCode()
  return verifyCode()
}

function changeEmail() {
  if (busy.value) return
  step.value = 'email'
  code.value = ''
  codeError.value = ''
  formError.value = ''
  info.value = ''
  focusEmail()
}

function resendCode() {
  return sendCode({ resend: true })
}

async function logoutOnLogin() {
  if (loggingOut.value) return
  loggingOut.value = true
  logoutError.value = ''
  try {
    await logoutCurrentUser()
    step.value = 'email'
    // 退出后不保留上一账号的邮箱与错误提示，避免在共享设备上暴露隐私。
    email.value = ''
    emailError.value = ''
    code.value = ''
    codeError.value = ''
    formError.value = ''
    redirectError.value = ''
    info.value = '已退出登录。'
    await nextTick()
    emailInput.value?.focus()
  } catch (error) {
    logoutError.value = errorText(error, '退出登录失败，请稍后重试。')
  } finally {
    loggingOut.value = false
  }
}

onMounted(() => {
  loadAuthSession()
})
</script>

<template>
  <section class="login-page" aria-labelledby="login-title">
    <div class="wrap login-layout">
      <div class="login-copy">
        <p class="login-eyebrow">CTAMAP ACCOUNT</p>
        <h1 id="login-title" class="login-title">登录 / 注册</h1>
        <p class="login-lead">
          使用邮箱验证码或 GitHub 登录。首次验证会自动创建账户，无需单独注册。
        </p>
        <p class="login-note">公开地图、数据查询与下载无需登录，可照常使用。</p>
        <a class="login-back" :href="returnTo">← {{ backLabel }}</a>
      </div>

      <div class="login-card">
        <p v-if="redirectError" class="login-error login-error--form" role="alert">{{ redirectError }}</p>
        <div v-if="authState.status === 'loading' || authState.status === 'idle'" class="login-panel" role="status" aria-live="polite">
          <h2 class="login-panel__title">正在检查登录服务…</h2>
          <p class="login-panel__text">请稍候，正在获取当前登录状态与可用登录方式。</p>
        </div>

        <div
          v-else-if="!user && (authState.status === 'unconfigured' || noProviders)"
          class="login-panel"
          role="alert"
        >
          <h2 class="login-panel__title">登录服务尚未配置</h2>
          <p class="login-panel__text">{{ configDetail }}</p>
          <p class="login-panel__text">
            请站点管理员在服务端配置邮件登录或 GitHub 登录后再试；此处不提供模拟登录或测试账号。
          </p>
          <p class="login-panel__text">
            可用操作：公开地图、数据查询与下载无需登录，可照常使用；登录服务配置完成后，可返回本页使用邮箱或 GitHub 登录。
          </p>
          <div class="login-panel__actions">
            <button type="button" class="login-secondary" @click="retrySession">重新检测</button>
          </div>
        </div>

        <div v-else-if="authState.status === 'error'" class="login-panel" role="alert">
          <h2 class="login-panel__title">无法获取登录状态</h2>
          <p class="login-panel__text">{{ authState.message || '登录服务暂时不可用，请稍后重试。' }}</p>
          <p class="login-panel__text">公开地图、数据查询与下载不受影响，可继续使用。</p>
          <div class="login-panel__actions">
            <button type="button" class="login-secondary" @click="retrySession">重试</button>
          </div>
        </div>

        <div v-else-if="done" class="login-panel" role="status" aria-live="polite">
          <h2 class="login-panel__title">登录成功</h2>
          <p class="login-panel__text">正在返回原页面…</p>
          <p class="login-panel__text">
            如果页面没有自动跳转，请<a :href="returnTo">点击这里返回</a>。
          </p>
        </div>

        <div v-else-if="ready && user" class="login-panel">
          <h2 class="login-panel__title">当前已登录</h2>
          <p class="login-panel__account">{{ userName }}</p>
          <p class="login-panel__text">可以继续前往原页面，或退出当前账户。</p>
          <p v-if="logoutError" class="login-error" role="alert">{{ logoutError }}</p>
          <div class="login-panel__actions login-panel__actions--stack">
            <a class="login-primary" :href="returnTo">继续前往{{ backLabel.replace('返回', '') }}</a>
            <button
              type="button"
              class="login-secondary"
              :disabled="loggingOut"
              :aria-busy="loggingOut"
              @click="logoutOnLogin"
            >
              {{ loggingOut ? '退出中…' : '退出登录' }}
            </button>
          </div>
        </div>

        <div v-else-if="ready" class="login-panel">
          <p v-if="info" class="login-info" role="status" aria-live="polite" aria-atomic="true">{{ info }}</p>

          <template v-if="emailProvider">
            <div class="login-section">
              <h2 class="login-section__title">邮箱登录 / 注册</h2>
              <p class="login-section__desc">通过邮箱验证码登录；首次验证将自动创建账户。</p>
            </div>

            <form class="login-form" novalidate @submit.prevent="onSubmit">
              <template v-if="step === 'email'">
                <div class="login-field">
                  <label class="login-label" for="login-email">邮箱地址</label>
                  <p id="login-email-hint" class="login-hint">我们只会向该邮箱发送一次性登录验证码。</p>
                  <input
                    id="login-email"
                    ref="emailInput"
                    v-model="email"
                    class="login-input"
                    type="email"
                    name="email"
                    autocomplete="email"
                    inputmode="email"
                    maxlength="254"
                    spellcheck="false"
                    autocapitalize="off"
                    :aria-invalid="emailError ? 'true' : undefined"
                    :aria-describedby="emailDescribedBy"
                    :disabled="busy || done"
                    @input="emailError = ''; formError = ''"
                  />
                  <p v-if="emailError" id="login-email-error" class="login-error" role="alert">
                    {{ emailError }}
                  </p>
                </div>
                <button
                  type="submit"
                  class="login-primary"
                  :disabled="busy || done"
                  :aria-busy="sending"
                >
                  {{ sending ? '发送中…' : '发送验证码' }}
                </button>
              </template>

              <template v-else>
                <div class="login-field">
                  <p class="login-sent">验证码发送至 <strong>{{ email }}</strong></p>
                  <label class="login-label" for="login-code">邮箱验证码</label>
                  <p id="login-code-hint" class="login-hint">请输入邮件中收到的验证码。</p>
                  <input
                    id="login-code"
                    ref="codeInput"
                    v-model="code"
                    class="login-input login-input--code"
                    type="text"
                    name="code"
                    inputmode="numeric"
                    autocomplete="one-time-code"
                    maxlength="64"
                    spellcheck="false"
                    autocapitalize="off"
                    :aria-invalid="codeError ? 'true' : undefined"
                    :aria-describedby="codeDescribedBy"
                    :disabled="busy || done"
                    @input="codeError = ''; formError = ''"
                  />
                  <p v-if="codeError" id="login-code-error" class="login-error" role="alert">
                    {{ codeError }}
                  </p>
                </div>
                <button
                  type="submit"
                  class="login-primary"
                  :disabled="busy || done"
                  :aria-busy="verifying"
                >
                  {{ verifying ? '验证中…' : '验证并登录' }}
                </button>
                <div class="login-form__actions">
                  <button type="button" class="login-text-btn" :disabled="busy" @click="changeEmail">
                    更换邮箱
                  </button>
                  <button type="button" class="login-text-btn" :disabled="busy" @click="resendCode">
                    {{ sending ? '发送中…' : '重新发送验证码' }}
                  </button>
                </div>
              </template>

              <p v-if="formError" id="login-form-error" class="login-error login-error--form" role="alert">
                {{ formError }}
              </p>
            </form>
          </template>

          <p v-else class="login-unavailable">邮件登录尚未配置，暂不可用。</p>

          <template v-if="githubProvider">
            <div v-if="emailProvider" class="login-divider" aria-hidden="true"><span>或</span></div>
            <div class="login-github-block">
              <a class="login-github" :href="githubHref">
                <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true" focusable="false">
                  <path
                    d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82a7.42 7.42 0 0 1 2-.27c.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"
                  />
                </svg>
                <span>使用 GitHub 登录 / 注册</span>
              </a>
              <p class="login-hint">
                将跳转到 GitHub 授权，并核对你的已验证邮箱用于识别本人自审；邮箱不会公开，也不会自动合并不同登录账号。首次登录会自动创建账户。
              </p>
            </div>
          </template>

          <p v-else class="login-unavailable">GitHub 登录尚未配置，暂不可用。</p>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.login-page {
  padding: 56px 0 32px;
}

.login-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 440px);
  gap: 56px;
  align-items: start;
  max-width: 1040px;
}

.login-copy {
  padding-top: 12px;
}

.login-eyebrow {
  margin-bottom: 10px;
  color: var(--teal-deep);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.24em;
}

.login-title {
  font-size: clamp(1.8rem, 3.6vw, 2.5rem);
}

.login-lead {
  margin-top: 18px;
  color: var(--ink-soft);
  font-size: 16px;
  line-height: 1.75;
}

.login-note {
  margin-top: 12px;
  color: var(--ink-muted);
  font-size: 13.5px;
}

.login-back {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  margin-top: 18px;
  font-size: 14px;
  font-weight: 600;
}

.login-card {
  padding: 28px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
}

.login-panel__title {
  font-size: 1.28rem;
}

.login-panel__text {
  margin-top: 10px;
  color: var(--ink-soft);
  font-size: 14px;
  line-height: 1.75;
}

.login-panel__account {
  margin-top: 14px;
  color: var(--ink);
  font-size: 18px;
  font-weight: 600;
  word-break: break-word;
}

.login-panel__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 18px;
}

.login-panel__actions--stack {
  flex-direction: column;
  align-items: stretch;
}

.login-section {
  margin-bottom: 16px;
}

.login-section__title {
  font-size: 1.08rem;
}

.login-section__desc {
  margin-top: 6px;
  color: var(--ink-muted);
  font-size: 13px;
}

.login-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.login-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.login-label {
  color: var(--ink);
  font-size: 14px;
  font-weight: 600;
}

.login-hint {
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.55;
}

.login-input {
  width: 100%;
  min-height: 46px;
  padding: 10px 12px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: var(--paper-raised);
  color: var(--ink);
  font-size: 16px;
  line-height: 1.4;
  transition: border-color 0.18s ease;
}

.login-input:hover {
  border-color: #b8ae98;
}

.login-input[aria-invalid="true"] {
  border-color: #b42318;
}

.login-input:disabled {
  background: #f5f2eb;
  color: var(--ink-muted);
  cursor: not-allowed;
}

.login-input--code {
  font-family: var(--font-mono);
  letter-spacing: 0.12em;
}

.login-primary,
.login-github,
.login-secondary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  width: 100%;
  min-height: 46px;
  padding: 10px 16px;
  border-radius: var(--radius-control);
  font-size: 15px;
  font-weight: 600;
  text-align: center;
  cursor: pointer;
  transition: background-color 0.18s ease, border-color 0.18s ease, color 0.18s ease;
}

.login-primary {
  border: 1px solid var(--teal-deep);
  background: var(--teal-deep);
  color: #ffffff;
}

.login-primary:hover:not(:disabled) {
  border-color: var(--teal);
  background: var(--teal);
  color: #ffffff;
}

.login-github {
  border: 1px solid var(--ink);
  background: var(--ink);
  color: #ffffff;
}

.login-github:hover {
  border-color: #1d4056;
  background: #1d4056;
  color: #ffffff;
}

.login-github svg {
  width: 18px;
  height: 18px;
  flex-shrink: 0;
}

.login-secondary {
  border: 1px solid var(--line-strong);
  background: var(--paper-raised);
  color: var(--ink);
}

.login-secondary:hover:not(:disabled) {
  border-color: var(--teal);
  color: var(--teal-deep);
  background: rgba(8, 127, 120, 0.06);
}

.login-primary:disabled,
.login-secondary:disabled {
  opacity: 0.65;
  cursor: not-allowed;
}

.login-form__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
}

.login-text-btn {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  padding: 0 2px;
  border: 0;
  background: transparent;
  color: var(--teal-deep);
  font-size: 13.5px;
  font-weight: 600;
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.login-text-btn:hover:not(:disabled) {
  color: var(--teal);
}

.login-text-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.login-info {
  margin-bottom: 14px;
  padding: 10px 12px;
  border: 1px solid #b9dad5;
  border-radius: var(--radius-control);
  background: #f2fbf9;
  color: #075f5a;
  font-size: 13.5px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.login-error {
  color: #9a2a22;
  font-size: 13px;
  line-height: 1.55;
}

.login-error--form {
  padding: 10px 12px;
  border: 1px solid #d9a5a0;
  border-radius: var(--radius-control);
  background: #fff7f6;
  color: #7a1f18;
  overflow-wrap: anywhere;
}

.login-sent {
  margin-bottom: 4px;
  color: var(--ink-soft);
  font-size: 13.5px;
  overflow-wrap: anywhere;
}

.login-divider {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 22px 0 18px;
  color: var(--ink-muted);
  font-size: 12.5px;
}

.login-divider::before,
.login-divider::after {
  content: "";
  flex: 1;
  height: 1px;
  background: var(--line);
}

.login-github-block {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.login-unavailable {
  margin-top: 14px;
  padding: 10px 12px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-control);
  color: var(--ink-muted);
  font-size: 13px;
  line-height: 1.6;
}

.login-panel > .login-unavailable:first-child {
  margin-top: 0;
}

@media (max-width: 860px) {
  .login-page {
    padding-top: 32px;
  }

  .login-layout {
    grid-template-columns: 1fr;
    gap: 24px;
  }

  .login-copy {
    padding-top: 0;
  }
}

@media (max-width: 720px) {
  .login-page {
    padding-top: 24px;
  }

  .login-card {
    padding: 20px 16px;
  }

  .login-lead {
    font-size: 15px;
  }
}
</style>
