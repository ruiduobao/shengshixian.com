<script setup>
import { computed, ref } from 'vue'
import { authState, logoutCurrentUser } from './store.js'

defineProps({
  loginHref: { type: String, required: true }
})

const loggingOut = ref(false)
const logoutError = ref('')

const status = computed(() => authState.status)
const ready = computed(() => authState.status === 'ready')
const user = computed(() => authState.user)
const userName = computed(() => {
  const name = user.value && typeof user.value.name === 'string' ? user.value.name.trim() : ''
  return name || '已登录'
})
const logoutLabel = computed(() => `退出登录（${userName.value}）`)

async function handleLogout() {
  if (loggingOut.value) return
  loggingOut.value = true
  logoutError.value = ''
  try {
    await logoutCurrentUser()
    window.location.reload()
  } catch (error) {
    logoutError.value =
      (error && typeof error.message === 'string' && error.message.trim()) ||
      '退出登录失败，请稍后重试。'
    loggingOut.value = false
  }
}
</script>

<template>
  <div class="account-nav" data-account-control>
    <template v-if="ready && user">
      <span class="nav-account is-authenticated account-nav__user" :title="userName">
        <span class="nav-account__dot" aria-hidden="true"></span>
        <span class="sr-only">当前账户：</span>
        <span class="account-nav__name">{{ userName }}</span>
      </span>
      <button
        class="nav-account account-nav__logout"
        type="button"
        :disabled="loggingOut"
        :aria-busy="loggingOut"
        :aria-label="logoutLabel"
        @click="handleLogout"
      >
        {{ loggingOut ? '退出中…' : '退出' }}
      </button>
      <span v-if="logoutError" class="account-nav__error" role="alert">{{ logoutError }}</span>
    </template>

    <a v-else-if="ready" class="nav-account account-nav__link" :href="loginHref">
      <span class="nav-account__dot" aria-hidden="true"></span>
      <span>登录</span>
    </a>

    <a
      v-else-if="status === 'unconfigured'"
      class="nav-account account-nav__link is-warn"
      :href="loginHref"
      title="查看登录服务配置说明"
    >
      <span class="nav-account__dot" aria-hidden="true"></span>
      <span>登录未配置</span>
    </a>

    <a
      v-else-if="status === 'error'"
      class="nav-account account-nav__link is-warn"
      :href="loginHref"
      title="查看登录服务状态"
    >
      <span class="nav-account__dot" aria-hidden="true"></span>
      <span>登录不可用</span>
    </a>

    <span v-else class="nav-account account-nav__pending" role="status" aria-live="polite">
      <span class="nav-account__dot" aria-hidden="true"></span>
      <span>检测账户…</span>
    </span>
  </div>
</template>

<style scoped>
.account-nav {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: 6px;
  min-width: 0;
}

.account-nav .nav-account {
  margin-left: 0;
}

.account-nav__user {
  cursor: default;
  max-width: 200px;
}

.account-nav__name {
  max-width: 9.5em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.account-nav__logout {
  background: transparent;
  cursor: pointer;
}

.account-nav__logout:disabled {
  opacity: 0.65;
  cursor: wait;
}

.account-nav__link.is-warn .nav-account__dot {
  background: #b45309;
}

.account-nav__pending {
  cursor: default;
  opacity: 0.75;
}

.account-nav__error {
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  z-index: 60;
  width: max-content;
  max-width: min(280px, calc(100vw - 32px));
  padding: 10px 12px;
  border: 1px solid #d9a5a0;
  border-radius: var(--radius-control);
  background: #fff7f6;
  color: #7a1f18;
  font-size: 12.5px;
  line-height: 1.5;
  box-shadow: var(--shadow-soft);
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

@media (max-width: 1050px) {
  .account-nav {
    flex-wrap: wrap;
    width: 100%;
    margin: 6px 0 2px;
    gap: 6px;
  }

  .account-nav .nav-account {
    margin: 0;
  }

  .account-nav__link,
  .account-nav__pending {
    flex: 1 1 100%;
  }

  .account-nav__user {
    max-width: calc(100% - 96px);
  }

  .account-nav__logout {
    flex: 0 0 auto;
  }

  .account-nav__error {
    position: static;
    width: 100%;
    max-width: none;
    box-shadow: none;
  }
}
</style>
