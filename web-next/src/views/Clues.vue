<script setup>
/*
 * 留言板与线索提交页（/clues/）——完全免登录，无账号、无会话、无门槛。
 * - 公开留言：POST /api/clues/public（JSON，顶层 username/email/body）匿名发表；
 *   GET /api/clues/public 匿名读取，threads=1 按顶层留言返回全部回复。
 * - 私密线索：POST /api/clues（multipart，顶层 username/email/description）匿名提交；
 *   仅显示编号回执，不提供私密列表或附件下载地址，绝不公开展示。
 * - 所有访客只需用户名与邮箱：用户名会公开展示，邮箱仅用于回复联系，不在留言板公开。
 * - 地图链接中的 year、level、province、featureId、name 会自动带入并关联私密线索。
 * - 联系信息不进入草稿、URL、日志、本地持久存储或公开页面。
 */

import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import {
  ALLOWED_ACCEPT,
  ALLOWED_FILE_LABEL,
  FIELD_MAX,
  FORM_FIELDS,
  LEVEL_OPTIONS,
  MAP_FIELDS,
  MAX_FILE_LABEL,
  PUBLIC_FIELD_MAX,
  cleanFileName,
  cleanText,
  createEmptyFields,
  createEmptyPublicFields,
  formatBytes,
  hasFieldContent,
  levelLabel,
  parseMapContext,
  validateAttachment,
  validateClueForm,
  validateGuestContact,
  validatePublicFields,
  validatePublicMessage
} from '../clues/contract.js'
import {
  ClueApiError,
  listPublicClues,
  submitClue,
  submitPublicMessage
} from '../clues/api.js'
import {
  clearDraft,
  loadDraft,
  saveDraft
} from '../clues/draft.js'
import ContributionReceipt from '../components/ContributionReceipt.vue'
import GuestContact from '../components/GuestContact.vue'
import PublicClueThread from '../clues/PublicClueThread.vue'
import {
  buildPublicThreadForest,
  isPostedMessageAtTop,
  mergePublicItems,
  publicLoadFailureStatus
} from '../clues/public-threads.js'

const LINK_LABELS = {
  year: '年份',
  level: '层级',
  province: '省份',
  featureId: '要素 ID',
  name: '地名'
}

function readLocation() {
  try {
    if (typeof window !== 'undefined' && window.location) {
      return {
        pathname: window.location.pathname || '/clues/',
        search: window.location.search || ''
      }
    }
  } catch {
    /* 读取地址失败时退回当前页面路径 */
  }
  return { pathname: '/clues/', search: '' }
}

const locationInfo = readLocation()
const urlContext = parseMapContext(locationInfo.search)
const linkedItems = computed(() => MAP_FIELDS.filter(key => fields[key]).map(key => ({
  key,
  label: LINK_LABELS[key],
  value: key === 'level' ? levelLabel(fields[key]) : fields[key]
})))

const mapHref = (() => {
  const params = new URLSearchParams()
  if (urlContext.year) params.set('year', urlContext.year)
  if (urlContext.level) params.set('level', urlContext.level)
  if (/^\d{6}$/.test(urlContext.province)) params.set('province', urlContext.province)
  if (urlContext.featureId) params.set('featureId', urlContext.featureId)
  const query = params.toString()
  return query ? `/atlas/?${query}` : '/atlas/'
})()

/* ---------- 公开留言列表（匿名可读） ---------- */

const publicItems = ref([])
const publicStatus = ref('loading')
const publicListError = ref('')
const publicNextOffset = ref(null)
const publicLoadingMore = ref(false)
let publicController = null
let publicSeq = 0

const publicThreadTree = computed(() => buildPublicThreadForest(publicItems.value))

function loadPublicClues({ append = false } = {}) {
  if (publicController) publicController.abort()
  publicController = new AbortController()
  const controller = publicController
  const seq = ++publicSeq
  const offset = append ? (publicNextOffset.value ?? 0) : 0
  if (!append) {
    publicStatus.value = 'loading'
    publicListError.value = ''
  } else {
    publicLoadingMore.value = true
  }
  return listPublicClues({ limit: 20, offset, threads: true, signal: controller.signal })
    .then(data => {
      if (seq !== publicSeq || controller.signal.aborted) return false
      publicItems.value = append
        ? mergePublicItems(publicItems.value, data.items)
        : mergePublicItems([], data.items)
      publicNextOffset.value = data.nextOffset
      publicStatus.value = 'ready'
      publicListError.value = ''
      if (!append && isPostedMessageAtTop(publicItems.value, messagePendingSourceKey.value)) {
        messagePendingSourceKey.value = ''
        messageError.value = ''
        messageSuccess.value = '已发表，公开列表已更新。'
      }
      return true
    })
    .catch(error => {
      if (seq !== publicSeq || controller.signal.aborted || error?.name === 'AbortError') return false
      publicListError.value = error?.message || '读取公开留言失败，请稍后重试。'
      publicStatus.value = publicLoadFailureStatus(publicItems.value.length > 0)
      return false
    })
    .finally(() => {
      if (seq === publicSeq) publicLoadingMore.value = false
    })
}

async function retryPendingMessageRefresh() {
  if (messageRefreshing.value || !messagePendingSourceKey.value) return
  messageRefreshing.value = true
  try {
    await loadPublicClues()
    if (messagePendingSourceKey.value) {
      messageSuccess.value = ''
      messageError.value = '已发表，列表待刷新'
    }
  } finally {
    messageRefreshing.value = false
  }
}

/* ---------- 发表公开留言（免登录；用户名公开、邮箱仅用于回复联系） ---------- */

const messageForm = reactive({ username: '', email: '', body: '' })
const messageErrors = reactive({ username: '', email: '', body: '' })
const messageSubmitting = ref(false)
const messageError = ref('')
const messageSuccess = ref('')
const messagePendingSourceKey = ref('')
const messageRefreshing = ref(false)
let messageController = null

function resetMessageErrors() {
  messageErrors.username = ''
  messageErrors.email = ''
  messageErrors.body = ''
}

function clearMessageFields() {
  messageForm.username = ''
  messageForm.email = ''
  messageForm.body = ''
}

async function onPublicSubmit() {
  if (messageSubmitting.value) return
  messageError.value = ''
  messageSuccess.value = ''
  resetMessageErrors()
  const check = validatePublicMessage(messageForm)
  messageErrors.username = check.errors.username || ''
  messageErrors.email = check.errors.email || ''
  messageErrors.body = check.errors.body || ''
  if (!check.ok) return

  messageSubmitting.value = true
  if (messageController) messageController.abort()
  messageController = new AbortController()
  const controller = messageController
  try {
    const posted = await submitPublicMessage({
      username: check.data.username,
      email: check.data.email,
      body: check.data.body,
      signal: controller.signal
    })
    if (controller.signal.aborted) return
    const postedKey = posted?.sourceKey || ''
    // 发表成功后立即清空正文与联系方式，避免联系信息停留在表单或后续请求中。
    clearMessageFields()
    resetMessageErrors()
    messagePendingSourceKey.value = postedKey
    if (!postedKey) {
      messageSuccess.value = ''
      messageError.value = '已发表，列表待刷新'
      return
    }
    await loadPublicClues()
    if (controller.signal.aborted) return
    if (messagePendingSourceKey.value) {
      messageSuccess.value = ''
      messageError.value = '已发表，列表待刷新'
    }
  } catch (error) {
    if (error?.name === 'AbortError' || controller.signal.aborted) return
    messageError.value = error?.message || '发表失败，请稍后重试。'
  } finally {
    if (messageController === controller) messageController = null
    messageSubmitting.value = false
  }
}

/* ---------- 私密线索与证据附件（可选，默认不公开，仅显示编号回执） ---------- */

const fields = reactive(createEmptyFields())
const publicRelease = ref(false)
const publicFields = reactive(createEmptyPublicFields())
const publicError = ref('')
const autoLinked = ref(false)
const contact = reactive({ username: '', email: '' })
const contactErrors = reactive({ username: '', email: '' })

const selectedFile = shallowRef(null)
const isDragging = ref(false)
let dragDepth = 0
const selectedFileName = computed(() => {
  if (!selectedFile.value) return ''
  return cleanFileName(selectedFile.value.name, 255) || '附件'
})
const hasPublicDraft = computed(() => publicRelease.value || Object.values(publicFields).some(value => {
  return Boolean(cleanText(value, 0, { multiline: true }))
}))
const hasContent = computed(() => (
  hasFieldContent(fields) ||
  Boolean(selectedFile.value) ||
  hasPublicDraft.value ||
  Boolean(cleanText(contact.username, 0) || cleanText(contact.email, 0))
))

function resetPublicForm() {
  publicRelease.value = false
  for (const key of Object.keys(publicFields)) publicFields[key] = ''
  publicError.value = ''
}

function resetContactErrors() {
  contactErrors.username = ''
  contactErrors.email = ''
}

function hydratePrivateContext() {
  const draft = loadDraft(urlContext)
  for (const key of FORM_FIELDS) fields[key] = ''
  resetPublicForm()
  resetContactErrors()
  contact.username = ''
  contact.email = ''
  selectedFile.value = null
  isDragging.value = false
  dragDepth = 0
  if (fileInput.value) fileInput.value.value = ''
  descriptionError.value = ''
  yearError.value = ''
  fileError.value = ''
  submitError.value = ''
  receipt.value = null
  if (draft) {
    for (const key of FORM_FIELDS) fields[key] = draft[key] || ''
    autoLinked.value = false
  } else if (urlContext.hasContext) {
    for (const key of MAP_FIELDS) fields[key] = urlContext[key] || ''
    autoLinked.value = Boolean(urlContext.hasContext)
  } else {
    autoLinked.value = false
  }
}

const descriptionEl = ref(null)
const yearEl = ref(null)
const fileInput = ref(null)
const successEl = ref(null)
const descriptionError = ref('')
const yearError = ref('')
const fileError = ref('')
const submitError = ref('')
const receipt = ref(null)
const submitting = ref(false)
let submitController = null

function openFilePicker() {
  if (submitting.value) return
  fileInput.value?.click()
}

function acceptFile(file) {
  if (!file || submitting.value) return
  const check = validateAttachment(file)
  if (!check.ok) {
    selectedFile.value = null
    fileError.value = check.message
    return
  }
  fileError.value = ''
  selectedFile.value = file
  if (submitError.value) submitError.value = ''
}

function onFileChange(event) {
  const input = event.target
  const file = input?.files && input.files[0]
  if (file) acceptFile(file)
  if (input) input.value = ''
}

function removeFile() {
  if (submitting.value) return
  selectedFile.value = null
  fileError.value = ''
  if (fileInput.value) fileInput.value.value = ''
}

function onDragEnter(event) {
  if (submitting.value) return
  const types = event.dataTransfer && event.dataTransfer.types
  if (types && !Array.from(types).includes('Files')) return
  dragDepth += 1
  isDragging.value = true
}

function onDragOver(event) {
  if (submitting.value) return
  if (event.dataTransfer) {
    try {
      event.dataTransfer.dropEffect = 'copy'
    } catch {
      /* 忽略只读 dataTransfer */
    }
  }
}

function onDragLeave(event) {
  if (event && event.relatedTarget === null) {
    dragDepth = 0
    isDragging.value = false
    return
  }
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) isDragging.value = false
}

function onDrop(event) {
  dragDepth = 0
  isDragging.value = false
  if (submitting.value) return
  const files = event.dataTransfer && event.dataTransfer.files
  if (!files || !files.length) {
    selectedFile.value = null
    fileError.value = '未检测到文件，请重新选择或拖放附件。'
    return
  }
  if (files.length > 1) {
    selectedFile.value = null
    fileError.value = '一次只能上传 1 个附件，请只选择一个文件。'
    return
  }
  acceptFile(files[0])
}

function clearAssociation() {
  if (submitting.value) return
  for (const key of MAP_FIELDS) fields[key] = ''
  autoLinked.value = false
}

function resetForm() {
  for (const key of FORM_FIELDS) fields[key] = ''
  resetPublicForm()
  resetContactErrors()
  contact.username = ''
  contact.email = ''
  selectedFile.value = null
  fileError.value = ''
  descriptionError.value = ''
  yearError.value = ''
  autoLinked.value = false
  dragDepth = 0
  isDragging.value = false
  if (fileInput.value) fileInput.value.value = ''
  clearDraft(urlContext)
}

function clearForm() {
  if (submitting.value) return
  resetForm()
  submitError.value = ''
  receipt.value = null
  nextTick(() => descriptionEl.value?.focus())
}

function focusFirstError() {
  if (descriptionError.value) {
    nextTick(() => descriptionEl.value?.focus())
  } else if (yearError.value) {
    nextTick(() => yearEl.value?.focus())
  }
}

async function onSubmit() {
  if (submitting.value) return
  submitError.value = ''
  receipt.value = null
  descriptionError.value = ''
  yearError.value = ''
  publicError.value = ''
  resetContactErrors()

  const check = validateClueForm(fields)
  descriptionError.value = check.errors.description || ''
  yearError.value = check.errors.year || ''
  const publicCheck = validatePublicFields(publicFields, publicRelease.value)
  if (!publicCheck.ok) publicError.value = publicCheck.message || '请检查公开内容。'
  const contactCheck = validateGuestContact(contact)
  contactErrors.username = contactCheck.errors.username || ''
  contactErrors.email = contactCheck.errors.email || ''
  let fileRejected = false
  if (selectedFile.value) {
    const fileCheck = validateAttachment(selectedFile.value)
    if (!fileCheck.ok) {
      fileError.value = fileCheck.message
      selectedFile.value = null
      fileRejected = true
    }
  }
  if (!check.ok) {
    const otherKey = Object.keys(check.errors).find(key => key !== 'description' && key !== 'year')
    if (otherKey) submitError.value = check.errors[otherKey]
    focusFirstError()
    return
  }
  if (!contactCheck.ok) {
    const id = contactErrors.username ? 'clue-contact-username' : 'clue-contact-email'
    nextTick(() => document.getElementById(id)?.focus())
    return
  }
  if (!publicCheck.ok) {
    nextTick(() => document.getElementById('clue-public-body')?.focus())
    return
  }
  if (fileRejected || fileError.value) return

  const publicRequested = publicRelease.value
  submitting.value = true
  if (submitController) submitController.abort()
  submitController = new AbortController()
  const controller = submitController
  try {
    const result = await submitClue({
      fields: { ...fields },
      file: selectedFile.value || null,
      publicFields: publicRequested ? { ...publicFields, release: true } : null,
      contact: { username: contact.username, email: contact.email },
      signal: controller.signal
    })
    if (controller.signal.aborted) return
    const id = result.id
    resetForm()
    // 等重置表单触发的 watch 清空旧状态后再写入编号回执。
    await nextTick()
    receipt.value = { id, publicRequested }
    await nextTick()
    if (successEl.value && typeof successEl.value.focus === 'function') successEl.value.focus()
  } catch (error) {
    if (error?.name === 'AbortError' || controller.signal.aborted) return
    submitError.value = error?.message || '提交失败，请稍后重试。'
    saveDraft(urlContext, fields)
  } finally {
    if (submitController === controller) submitController = null
    submitting.value = false
  }
}

watch(
  fields,
  () => {
    if (descriptionError.value && cleanText(fields.description, 0, { multiline: true })) {
      descriptionError.value = ''
    }
    if (yearError.value) yearError.value = ''
    if (submitError.value) submitError.value = ''
    if (receipt.value) receipt.value = null
    saveDraft(urlContext, fields)
  },
  { deep: true, flush: 'sync' }
)

watch(() => messageForm.username, () => {
  if (messageErrors.username) messageErrors.username = ''
})
watch(() => messageForm.email, () => {
  if (messageErrors.email) messageErrors.email = ''
})
watch(() => messageForm.body, () => {
  if (messageErrors.body) messageErrors.body = ''
})
watch(
  contact,
  () => {
    if (contactErrors.username) contactErrors.username = ''
    if (contactErrors.email) contactErrors.email = ''
    if (submitError.value) submitError.value = ''
  },
  { deep: true, flush: 'sync' }
)

onMounted(() => {
  hydratePrivateContext()
  loadPublicClues()
})

onBeforeUnmount(() => {
  publicSeq += 1
  if (publicController) publicController.abort()
  if (submitController) submitController.abort()
  if (messageController) messageController.abort()
})
</script>

<template>
  <article class="clues-page wrap">
    <header class="clues-head clues-head--compact">
      <div class="clues-head__copy">
        <h1>留言</h1>
        <p class="lede">署名与正文公开，邮箱仅供管理员回复；无需登录。</p>
      </div>
      <a class="head-map-link" :href="mapHref">返回地图</a>
    </header>

    <section class="panel guestbook-compose" aria-labelledby="guestbook-compose-title">
      <div class="panel-head">
        <h2 id="guestbook-compose-title">发表留言</h2>
      </div>
      <form
        class="guestbook-form"
        novalidate
        :aria-busy="messageSubmitting ? 'true' : 'false'"
        @submit.prevent="onPublicSubmit"
      >
        <GuestContact
          v-model:username="messageForm.username"
          v-model:email="messageForm.email"
          id-prefix="guestbook-contact"
          :disabled="messageSubmitting"
          compact
        />
        <p v-if="messageErrors.username" class="field-error" role="alert">{{ messageErrors.username }}</p>
        <p v-if="messageErrors.email" class="field-error" role="alert">{{ messageErrors.email }}</p>

        <div class="field">
          <label for="guestbook-body" class="field-label">
            留言内容 <span class="required" aria-hidden="true">*</span>
          </label>
          <textarea
            id="guestbook-body"
            v-model="messageForm.body"
            class="control textarea textarea--message"
            rows="3"
            :maxlength="PUBLIC_FIELD_MAX.publicBody"
            required
            aria-required="true"
            :aria-invalid="messageErrors.body ? 'true' : undefined"
            :aria-describedby="messageErrors.body ? 'guestbook-body-error' : 'guestbook-body-help'"
            :disabled="messageSubmitting"
            placeholder="写下你的留言或补充说明…"
          ></textarea>
          <div class="field-foot">
            <p id="guestbook-body-help" class="field-help">留言内容将公开展示，请勿填写个人敏感信息。</p>
            <span class="char-count" aria-hidden="true">
              {{ messageForm.body.length }} / {{ PUBLIC_FIELD_MAX.publicBody }}
            </span>
          </div>
          <p v-if="messageErrors.body" id="guestbook-body-error" class="field-error" role="alert">
            {{ messageErrors.body }}
          </p>
        </div>

        <p class="form-message form-message--error" v-if="messageError" role="alert">{{ messageError }}</p>
        <p class="form-message form-message--success" v-if="messageSuccess" role="status">{{ messageSuccess }}</p>

        <div class="form-actions">
          <button
            type="submit"
            class="btn-primary"
            :disabled="messageSubmitting"
            :aria-busy="messageSubmitting ? 'true' : 'false'"
          >
            <span v-if="messageSubmitting" class="spinner" aria-hidden="true"></span>
            {{ messageSubmitting ? '发表中…' : '发表留言' }}
          </button>
          <button
            v-if="messagePendingSourceKey"
            type="button"
            class="btn-secondary"
            :disabled="messageRefreshing"
            :aria-busy="messageRefreshing ? 'true' : 'false'"
            @click="retryPendingMessageRefresh"
          >
            {{ messageRefreshing ? '刷新中…' : '刷新列表' }}
          </button>
        </div>
      </form>
    </section>

    <ContributionReceipt />
    <details class="private-mode" :open="urlContext.hasContext || undefined">
      <summary>提交线索或证据附件 <span class="optional">（默认私密，可申请公开）</span></summary>
      <div class="private-mode__body">
        <p class="panel-lede">
          线索默认私密，提交后进入审核；页面仅显示编号，无法查询处理进度。仅主动勾选“公开内容”且审核通过后，才展示所选字段。
        </p>

        <form class="clue-form" novalidate :aria-busy="submitting ? 'true' : 'false'" @submit.prevent="onSubmit">
          <section class="panel form-panel" aria-labelledby="clue-form-title">
            <div class="panel-head">
              <div>
                <p class="panel-step">01 · 内容</p>
                <h2 id="clue-form-title">线索内容</h2>
              </div>
              <button v-if="hasContent" type="button" class="text-button" :disabled="submitting" @click="clearForm">
                清空表单
              </button>
            </div>
            <p class="panel-lede">
              带 <span class="required" aria-hidden="true">*</span> 为必填。写清地名、年份、问题与依据，更便于核对与反馈。
            </p>

            <div class="contact-block">
              <GuestContact
                v-model:username="contact.username"
                v-model:email="contact.email"
                id-prefix="clue-contact"
                :disabled="submitting"
                note="邮箱仅用于回复联系，不在留言板公开；用户名仅用于审核沟通。"
              />
              <p v-if="contactErrors.username" class="field-error" role="alert">{{ contactErrors.username }}</p>
              <p v-if="contactErrors.email" class="field-error" role="alert">{{ contactErrors.email }}</p>
            </div>

            <div class="clue-form__fields">
              <div v-if="autoLinked" class="linked-banner">
                <div class="linked-banner__body">
                  <p class="linked-banner__title">
                    <span class="linked-dot" aria-hidden="true"></span>已从地图链接自动关联要素
                  </p>
                  <div class="linked-chips">
                    <span v-for="item in linkedItems" :key="item.key" class="linked-chip">
                      <span class="linked-chip__label">{{ item.label }}</span>
                      <span>{{ item.value }}</span>
                    </span>
                  </div>
                </div>
                <button type="button" class="text-button" :disabled="submitting" @click="clearAssociation">清除关联</button>
              </div>

              <div class="field">
                <label for="clue-description" class="field-label">
                  线索描述 <span class="required" aria-hidden="true">*</span>
                </label>
                <textarea
                  id="clue-description"
                  ref="descriptionEl"
                  v-model="fields.description"
                  class="control textarea"
                  rows="5"
                  :maxlength="FIELD_MAX.description"
                  required
                  aria-required="true"
                  :aria-invalid="descriptionError ? 'true' : undefined"
                  :aria-describedby="descriptionError ? 'clue-description-help clue-description-error' : 'clue-description-help'"
                  :disabled="submitting"
                  placeholder="请说明需要修订的行政区划、年份、具体问题与依据，例如：某地某年撤县设区后名称或边界未更新…"
                ></textarea>
                <div class="field-foot">
                  <p id="clue-description-help" class="field-help">
                    必填。可写明涉及地名、年份、问题类型及判断依据，便于审核核实。
                  </p>
                  <span class="char-count" aria-hidden="true">{{ fields.description.length }} / {{ FIELD_MAX.description }}</span>
                </div>
                <p v-if="descriptionError" id="clue-description-error" class="field-error" role="alert">
                  {{ descriptionError }}
                </p>
              </div>

              <div class="field">
                <label for="clue-source" class="field-label">
                  资料来源或依据 <span class="optional">选填</span>
                </label>
                <input
                  id="clue-source"
                  v-model="fields.source"
                  class="control"
                  type="text"
                  :maxlength="FIELD_MAX.source"
                  :disabled="submitting"
                  autocomplete="off"
                  placeholder="如：民政部批复文号、地方志、新闻链接或测绘资料"
                />
              </div>

              <fieldset class="public-fieldset">
                <legend>公开内容 <span class="optional">选填</span></legend>
                <p class="field-help">
                  勾选后，本线索经审核通过将公开展示以下字段：公开正文、公开署名、公开时间、来源信息。
                  审核理由、联系方式与附件不会公开；不勾选则整条线索保持私有。
                </p>
                <label class="checkbox-row">
                  <input type="checkbox" v-model="publicRelease" :disabled="submitting" />
                  <span>审核通过后公开展示以下内容</span>
                </label>
                <template v-if="publicRelease">
                  <div class="field">
                    <label for="clue-public-body" class="field-label">
                      公开正文 <span class="required" aria-hidden="true">*</span>
                    </label>
                    <textarea
                      id="clue-public-body"
                      v-model="publicFields.publicBody"
                      class="control textarea"
                      rows="4"
                      :maxlength="PUBLIC_FIELD_MAX.publicBody"
                      :disabled="submitting"
                      placeholder="将公开展示的正文，请勿包含个人敏感信息"
                    ></textarea>
                  </div>
                  <div class="field">
                    <label for="clue-public-author" class="field-label">公开署名 <span class="optional">选填</span></label>
                    <input
                      id="clue-public-author"
                      v-model="publicFields.publicAuthor"
                      class="control"
                      type="text"
                      :maxlength="PUBLIC_FIELD_MAX.publicAuthor"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="将公开展示的署名"
                    />
                  </div>
                  <div class="field">
                    <label for="clue-public-time" class="field-label">公开时间 <span class="optional">选填</span></label>
                    <input
                      id="clue-public-time"
                      v-model="publicFields.publicTime"
                      class="control"
                      type="text"
                      :maxlength="PUBLIC_FIELD_MAX.publicTime"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="将公开展示的时间，如 2024年"
                    />
                  </div>
                  <div class="field">
                    <label for="clue-public-source" class="field-label">来源信息 <span class="optional">选填</span></label>
                    <input
                      id="clue-public-source"
                      v-model="publicFields.publicSource"
                      class="control"
                      type="text"
                      :maxlength="PUBLIC_FIELD_MAX.publicSource"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="将公开展示的来源信息，如 地方志名称"
                    />
                  </div>
                </template>
                <p v-if="publicError" class="field-error" role="alert">{{ publicError }}</p>
              </fieldset>

              <fieldset class="assoc-fieldset">
                <legend>关联地图要素 <span class="optional">选填</span></legend>
                <p class="field-help">从地图页跳转时会自动填入；也可以手动补充、修改或清除。</p>
                <div class="assoc-grid">
                  <div class="field">
                    <label for="clue-year" class="field-label">年份</label>
                    <input
                      id="clue-year"
                      ref="yearEl"
                      v-model="fields.year"
                      class="control"
                      type="text"
                      inputmode="numeric"
                      :maxlength="FIELD_MAX.year"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="如 2024"
                      :aria-invalid="yearError ? 'true' : undefined"
                      :aria-describedby="yearError ? 'clue-year-error' : undefined"
                    />
                    <p v-if="yearError" id="clue-year-error" class="field-error" role="alert">{{ yearError }}</p>
                  </div>

                  <div class="field">
                    <label for="clue-level" class="field-label">层级</label>
                    <select id="clue-level" v-model="fields.level" class="control" :disabled="submitting">
                      <option value="">不指定</option>
                      <option v-for="option in LEVEL_OPTIONS" :key="option.value" :value="option.value">
                        {{ option.label }}
                      </option>
                    </select>
                  </div>

                  <div class="field">
                    <label for="clue-province" class="field-label">省份或省级代码</label>
                    <input
                      id="clue-province"
                      v-model="fields.province"
                      class="control"
                      type="text"
                      :maxlength="FIELD_MAX.province"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="如 370000 或 山东省"
                    />
                  </div>

                  <div class="field">
                    <label for="clue-featureId" class="field-label">要素 ID</label>
                    <input
                      id="clue-featureId"
                      v-model="fields.featureId"
                      class="control"
                      type="text"
                      :maxlength="FIELD_MAX.featureId"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="地图要素 featureId"
                    />
                  </div>

                  <div class="field field--wide">
                    <label for="clue-name" class="field-label">地名或要素名称</label>
                    <input
                      id="clue-name"
                      v-model="fields.name"
                      class="control"
                      type="text"
                      :maxlength="FIELD_MAX.name"
                      :disabled="submitting"
                      autocomplete="off"
                      placeholder="如 济南市"
                    />
                  </div>
                </div>
              </fieldset>

              <div class="field file-field">
                <p id="clue-file-label" class="field-label">证据附件 <span class="optional">选填 · 单个文件</span></p>
                <div
                  class="dropzone"
                  :class="{ 'is-dragging': isDragging, 'has-file': Boolean(selectedFile) }"
                  role="group"
                  aria-labelledby="clue-file-label"
                  :aria-describedby="fileError ? 'clue-file-help clue-file-error' : 'clue-file-help'"
                  :aria-disabled="submitting ? 'true' : undefined"
                  @dragenter.prevent="onDragEnter"
                  @dragover.prevent="onDragOver"
                  @dragleave.prevent="onDragLeave"
                  @drop.prevent="onDrop"
                >
                  <svg class="dropzone__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
                    <path
                      d="M12 16V5m0 0L7.5 9.5M12 5l4.5 4.5"
                      stroke="currentColor"
                      stroke-width="1.6"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    />
                    <path
                      d="M5 15.5v2.2a1.8 1.8 0 0 0 1.8 1.8h10.4a1.8 1.8 0 0 0 1.8-1.8v-2.2"
                      stroke="currentColor"
                      stroke-width="1.6"
                      stroke-linecap="round"
                    />
                  </svg>
                  <div class="dropzone__copy">
                    <p class="dropzone__title">{{ selectedFile ? '已选择 1 个附件' : '拖放附件到此处' }}</p>
                    <p class="dropzone__hint">{{ selectedFile ? '可更换文件，或在下方移除' : '也可以点击按钮从设备选择' }}</p>
                  </div>
                  <button type="button" class="btn-file" :disabled="submitting" @click="openFilePicker">
                    {{ selectedFile ? '更换文件' : '选择文件' }}
                  </button>
                  <input
                    ref="fileInput"
                    class="sr-only"
                    type="file"
                    tabindex="-1"
                    aria-hidden="true"
                    :accept="ALLOWED_ACCEPT"
                    :disabled="submitting"
                    @change="onFileChange"
                  />
                </div>
                <p id="clue-file-help" class="field-help">
                  支持 {{ ALLOWED_FILE_LABEL }}，单个文件不超过 {{ MAX_FILE_LABEL }}；一次只能上传 1 个附件。附件不会公开展示。
                </p>
                <p v-if="fileError" id="clue-file-error" class="field-error" role="alert">
                  {{ fileError }} <button type="button" class="text-button" :disabled="submitting" @click="removeFile">不上传附件</button>
                </p>

                <div v-if="selectedFile" class="selected-file">
                  <svg class="selected-file__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
                    <path
                      d="M14 3.5H7.2A1.7 1.7 0 0 0 5.5 5.2v13.6a1.7 1.7 0 0 0 1.7 1.7h9.6a1.7 1.7 0 0 0 1.7-1.7V8l-4.5-4.5Z"
                      stroke="currentColor"
                      stroke-width="1.5"
                      stroke-linejoin="round"
                    />
                    <path d="M14 3.8V8h4.2" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" />
                  </svg>
                  <div class="selected-file__info">
                    <span class="selected-file__name" :title="selectedFileName">{{ selectedFileName }}</span>
                    <span class="selected-file__size">{{ formatBytes(selectedFile.size) }}</span>
                  </div>
                  <button
                    type="button"
                    class="text-button selected-file__remove"
                    :disabled="submitting"
                    :aria-label="'移除附件 ' + selectedFileName"
                    @click="removeFile"
                  >
                    移除
                  </button>
                </div>
              </div>

              <p v-if="submitError" class="form-message form-message--error" role="alert">
                {{ submitError }}
              </p>
              <div
                v-if="receipt"
                ref="successEl"
                class="receipt-card"
                role="status"
                aria-live="polite"
                tabindex="-1"
              >
                <p class="receipt-card__title">线索已提交，等待审核</p>
                <p class="receipt-card__id">提交编号：<strong>#{{ receipt.id }}</strong></p>
                <p>请保存编号作为提交凭证；目前无法在页面查询处理进度。私密内容与附件不会公开展示，页面不提供私密记录列表或附件下载链接。</p>
                <p v-if="receipt.publicRequested">你勾选的公开内容将在审核通过后展示。</p>
                <p>邮箱仅用于回复联系，不在留言板公开。</p>
              </div>

              <div class="form-actions">
                <button
                  type="submit"
                  class="btn-primary submit-button"
                  :disabled="submitting"
                  :aria-busy="submitting ? 'true' : 'false'"
                >
                  <span v-if="submitting" class="spinner" aria-hidden="true"></span>
                  {{ submitting ? '正在提交…' : '提交私密线索' }}
                </button>
                <p class="form-actions__hint">
                  失败的提交不会清空已填内容与已选附件，可直接重试；文本草稿不含联系方式，仅保存在当前标签页。
                </p>
              </div>
            </div>
          </section>
        </form>
      </div>
    </details>

    <section class="panel guestbook" aria-labelledby="guestbook-title">
      <div class="guestbook-head">
        <div>
          <h2 id="guestbook-title">全部留言</h2>
          <p class="guestbook-hint">按时间倒序；回复由管理员发布。</p>
        </div>
        <button
          type="button"
          class="btn-secondary btn-small"
          :disabled="publicStatus === 'loading' || publicLoadingMore"
          @click="loadPublicClues()"
        >
          {{ publicStatus === 'loading' ? '刷新中…' : '刷新' }}
        </button>
      </div>
      <div v-if="publicStatus === 'loading'" class="history-state" role="status" aria-live="polite">
        正在加载留言…
      </div>
      <div v-else-if="publicStatus === 'error' && !publicItems.length" class="history-state history-state--error" role="alert">
        <p>{{ publicListError || '留言加载失败，请稍后重试。' }}</p>
        <button type="button" class="text-button" @click="loadPublicClues()">重试</button>
      </div>
      <template v-else>
        <p v-if="publicListError" class="history-warning" role="alert">
          {{ publicListError }}
          <button type="button" class="text-button" @click="loadPublicClues()">重试</button>
        </p>
        <div v-if="!publicItems.length" class="empty-state">
          <p class="empty-state__title">暂无留言</p>
          <p class="empty-state__hint">欢迎在上方发表第一条公开留言。</p>
        </div>
        <ul v-else class="public-clue-list">
          <PublicClueThread v-for="item in publicThreadTree" :key="item.sourceKey" :item="item" />
        </ul>
        <div v-if="publicNextOffset !== null" class="load-more">
          <button
            type="button"
            class="btn-secondary"
            :disabled="publicLoadingMore"
            :aria-busy="publicLoadingMore ? 'true' : 'false'"
            @click="loadPublicClues({ append: true })"
          >
            {{ publicLoadingMore ? '加载中…' : '加载更多' }}
          </button>
        </div>
      </template>
    </section>

  </article>
</template>

<style scoped>
/*
 * 留言板页面样式：全部颜色取设计令牌（tokens.css），高对比偏好与强制色由令牌
 * 统一切换；不依赖账号/登录区域类名。
 */
.clues-page {
  max-width: 980px;
  padding-top: 32px;
  padding-bottom: 64px;
}

.clues-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 14px 24px;
  padding-bottom: 18px;
  margin-bottom: 22px;
  border-bottom: 1px solid var(--line);
}

.clues-head__copy {
  min-width: 0;
}

.eyebrow {
  margin: 0 0 6px;
  color: var(--teal-deep);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.18em;
}

.clues-head h1 {
  font-size: clamp(28px, 3.4vw, 38px);
  line-height: 1.2;
}

.lede {
  max-width: 720px;
  margin-top: 10px;
  color: var(--ink-soft);
  font-size: 15px;
  line-height: 1.8;
}

.head-map-link {
  flex: none;
  font-size: 13.5px;
  font-weight: 600;
  white-space: nowrap;
}

/* ---------- 卡片与标题 ---------- */

.panel {
  min-width: 0;
  padding: 22px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
}

.panel + .panel {
  margin-top: 18px;
}

.panel-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}

.panel-step {
  margin: 0 0 4px;
  color: var(--teal-deep);
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.16em;
}

.panel-head h2 {
  font-size: 21px;
  line-height: 1.3;
}

.panel-lede {
  margin-top: 8px;
  color: var(--ink-soft);
  font-size: 13.5px;
  line-height: 1.75;
}

/* ---------- 留言表单 ---------- */

.guestbook-compose {
  margin-bottom: 18px;
}

.guestbook-form {
  display: grid;
  gap: 14px;
  margin-top: 14px;
}

.guestbook-compose :deep(.field),
.guestbook-compose :deep(.guest-contact) {
  min-width: 0;
}

.contact-block {
  display: grid;
  gap: 4px;
  margin-top: 14px;
}

.contact-block .field-error {
  margin-top: 0;
}

/* ---------- 公开留言列表 ---------- */

.guestbook-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.guestbook-head h2 {
  font-size: 19px;
}

.guestbook-hint {
  margin-top: 4px;
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.6;
}

.public-clue-list {
  display: grid;
  gap: 12px;
  margin: 16px 0 0;
  padding: 0;
  list-style: none;
}

.history-state {
  margin-top: 16px;
  padding: 20px 16px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-sm);
  color: var(--ink-soft);
  font-size: 13.5px;
  text-align: center;
}

.history-state--error {
  border-style: solid;
  border-color: var(--color-danger-line);
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
}

.history-state--error p {
  margin-bottom: 10px;
}

.history-warning {
  margin: 14px 0 0;
  padding: 10px 12px;
  border: 1px solid var(--color-danger-line);
  border-radius: var(--radius-sm);
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
  font-size: 12.5px;
  line-height: 1.65;
}

.empty-state {
  margin-top: 16px;
  padding: 28px 18px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-md);
  background: var(--color-surface-sunken);
  text-align: center;
}

.empty-state__title {
  color: var(--ink);
  font-size: 14.5px;
  font-weight: 600;
}

.empty-state__hint {
  margin-top: 6px;
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.7;
}

.load-more {
  display: flex;
  justify-content: center;
  margin-top: 16px;
}

/* ---------- 私密线索折叠区 ---------- */

.private-mode {
  margin-top: 18px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
}

.private-mode + .guestbook {
  margin-top: 18px;
}

.private-mode > summary {
  padding: 14px 18px;
  color: var(--ink);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.6;
  cursor: pointer;
  list-style-position: inside;
}

.private-mode > summary:hover {
  color: var(--teal-deep);
}

.private-mode__body {
  padding: 0 18px 18px;
}

.private-mode .panel {
  margin-top: 14px;
  box-shadow: none;
}

.clue-form {
  display: block;
}

.clue-form__fields {
  display: grid;
  gap: 16px;
  margin-top: 16px;
}

/* ---------- 表单控件 ---------- */

.field {
  min-width: 0;
}

.field-label {
  display: block;
  margin: 0 0 6px;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.5;
}

.required {
  margin-left: 2px;
  color: var(--color-danger-text);
}

.optional {
  margin-left: 4px;
  color: var(--ink-muted);
  font-size: 11.5px;
  font-weight: 500;
}

.control {
  width: 100%;
  min-height: 44px;
  padding: 10px 12px;
  border: 1px solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-raised);
  color: var(--ink);
  font: inherit;
  font-size: 14.5px;
  line-height: 1.55;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.control::placeholder {
  color: var(--color-text-placeholder);
}

.control:hover:not(:disabled) {
  border-color: var(--teal);
}

.control:focus {
  border-color: var(--teal);
  outline: none;
  box-shadow: var(--shadow-focus);
}

.control:disabled {
  background: var(--color-surface-sunken);
  color: var(--ink-muted);
  cursor: not-allowed;
}

.control[aria-invalid="true"] {
  border-color: var(--color-danger-line);
  background: var(--color-danger-wash);
}

.textarea {
  min-height: 132px;
  resize: vertical;
}

.textarea--message {
  min-height: 96px;
}

.field-foot {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 16px;
  margin-top: 6px;
}

.field-help {
  margin: 0;
  color: var(--ink-muted);
  font-size: 12px;
  line-height: 1.65;
}

.char-count {
  flex: none;
  color: var(--ink-muted);
  font-size: 11.5px;
  line-height: 1.65;
  white-space: nowrap;
}

.field-error {
  margin: 6px 0 0;
  color: var(--color-danger-text);
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.55;
}

/* ---------- 地图关联提示 ---------- */

.linked-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 14px;
  padding: 12px 14px;
  border: 1px solid var(--color-accent);
  border-radius: var(--radius-sm);
  background: var(--color-accent-wash);
}

.linked-banner__body {
  min-width: 0;
}

.linked-banner__title {
  display: flex;
  align-items: center;
  gap: 7px;
  color: var(--teal-deep);
  font-size: 12.5px;
  font-weight: 700;
  line-height: 1.5;
}

.linked-dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--teal);
}

.linked-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.linked-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  max-width: 100%;
  padding: 3px 8px;
  border: 1px solid var(--line);
  border-radius: var(--radius-xs);
  background: var(--color-surface-raised);
  color: var(--ink);
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.linked-chip__label {
  color: var(--ink-muted);
  font-size: 11px;
}

/* ---------- 字段集 ---------- */

.public-fieldset,
.assoc-fieldset {
  display: grid;
  gap: 12px;
  min-width: 0;
  margin: 0;
  padding: 14px 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--color-surface-sunken);
}

.public-fieldset legend,
.assoc-fieldset legend {
  padding: 0 6px;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 600;
}

.assoc-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 13px 14px;
}

.field--wide {
  grid-column: 1 / -1;
}

.checkbox-row {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--ink-soft);
  font-size: 13.5px;
  line-height: 1.6;
  cursor: pointer;
}

.checkbox-row input {
  width: 16px;
  height: 16px;
  accent-color: var(--teal);
}

/* ---------- 附件拖放 ---------- */

.dropzone {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px 14px;
  padding: 16px;
  border: 1.5px dashed var(--color-border-control);
  border-radius: var(--radius-md);
  background: var(--color-surface-raised);
  transition: border-color 0.16s ease, background-color 0.16s ease, box-shadow 0.16s ease;
}

.dropzone.is-dragging {
  border-color: var(--teal);
  background: var(--color-accent-wash);
  box-shadow: var(--shadow-focus);
}

.dropzone.has-file {
  border-style: solid;
  border-color: var(--color-accent);
  background: var(--color-accent-wash);
}

.dropzone__icon {
  flex: none;
  width: 28px;
  height: 28px;
  color: var(--teal-deep);
}

.dropzone__copy {
  flex: 1 1 150px;
  min-width: 0;
}

.dropzone__title {
  color: var(--ink);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}

.dropzone__hint {
  margin-top: 2px;
  color: var(--ink-muted);
  font-size: 12px;
  line-height: 1.55;
}

.selected-file {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--color-surface-raised);
}

.selected-file__icon {
  flex: none;
  width: 22px;
  height: 22px;
  color: var(--teal-deep);
}

.selected-file__info {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.selected-file__name {
  overflow: hidden;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.selected-file__size {
  color: var(--ink-muted);
  font-size: 11.5px;
}

.selected-file__remove {
  flex: none;
  color: var(--color-danger-text);
}

/* ---------- 提示与按钮 ---------- */

.form-privacy {
  margin: 0;
  padding: 10px 12px;
  border-left: 2px solid var(--teal);
  background: var(--color-accent-wash);
  color: var(--ink-soft);
  font-size: 12.5px;
  line-height: 1.7;
}

.form-privacy--standalone {
  margin-top: 12px;
}

.form-message {
  margin: 0;
  padding: 12px 14px;
  border-radius: var(--radius-sm);
  font-size: 13.5px;
  line-height: 1.7;
  overflow-wrap: anywhere;
}

.form-message--success {
  border: 1px solid var(--teal);
  background: var(--color-accent-wash);
  color: var(--teal-deep);
  font-weight: 600;
}

.form-message--error {
  border: 1px solid var(--color-danger-line);
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
}

.receipt-card {
  padding: 14px 16px;
  border: 1px solid var(--teal);
  border-radius: var(--radius-md);
  background: var(--color-accent-wash);
  color: var(--ink-soft);
  font-size: 13px;
  line-height: 1.75;
}

.receipt-card:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: 2px;
}

.receipt-card__title {
  color: var(--ink);
  font-size: 15px;
  font-weight: 700;
}

.receipt-card__id {
  margin: 6px 0;
  color: var(--ink);
  font-size: 14px;
}

.receipt-card__id strong {
  font-family: var(--font-mono);
  overflow-wrap: anywhere;
}

.form-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px 16px;
}

.submit-button {
  min-width: 144px;
}

.form-actions__hint {
  flex: 1 1 200px;
  margin: 0;
  color: var(--ink-muted);
  font-size: 12px;
  line-height: 1.65;
}

.btn-primary,
.btn-secondary,
.btn-file {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 44px;
  padding: 0 20px;
  border-radius: var(--radius-control);
  font: inherit;
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.2;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.btn-primary {
  border: 1px solid var(--teal-deep);
  background: var(--teal);
  color: var(--color-accent-contrast);
  box-shadow: 0 6px 16px rgba(8, 127, 120, 0.18);
}

.btn-primary:hover {
  background: var(--teal-deep);
  color: var(--color-accent-contrast);
}

.btn-primary:disabled,
.btn-secondary:disabled,
.btn-file:disabled {
  opacity: 0.62;
  cursor: not-allowed;
}

.btn-primary:disabled {
  box-shadow: none;
}

.btn-secondary {
  border: 1px solid var(--line-strong);
  background: var(--color-surface-raised);
  color: var(--ink);
}

.btn-secondary:hover:not(:disabled) {
  border-color: var(--teal);
  background: var(--color-accent-wash);
  color: var(--teal-deep);
}

.btn-small {
  min-height: 38px;
  padding: 0 14px;
  font-size: 13px;
}

.btn-file {
  flex: none;
  min-height: 40px;
  padding: 0 16px;
  border: 1px solid var(--line-strong);
  background: var(--color-surface-raised);
  color: var(--ink);
  font-size: 13.5px;
}

.btn-file:hover:not(:disabled) {
  border-color: var(--teal);
  background: var(--color-accent-wash);
  color: var(--teal-deep);
}

.text-button {
  padding: 4px 6px;
  border: 0;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--teal-deep);
  font: inherit;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.5;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 3px;
}

.text-button:hover:not(:disabled) {
  background: var(--color-accent-wash);
  color: var(--teal);
}

.text-button:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(255, 255, 255, 0.45);
  border-top-color: var(--color-accent-contrast);
  border-radius: 50%;
  animation: clues-spin 0.8s linear infinite;
}

@keyframes clues-spin {
  to {
    transform: rotate(360deg);
  }
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

/* ---------- 手机与窄屏 ---------- */

@media (max-width: 720px) {
  .clues-page {
    padding-top: 22px;
    padding-bottom: 44px;
  }

  .panel {
    padding: 18px 15px 20px;
  }

  .private-mode > summary {
    padding: 13px 15px;
  }

  .private-mode__body {
    padding: 0 15px 16px;
  }

  .assoc-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .field--wide {
    grid-column: auto;
  }

  .control {
    min-height: 46px;
    font-size: 16px;
  }

  .btn-primary,
  .btn-secondary,
  .btn-file {
    min-height: 46px;
    font-size: 15px;
  }

  .btn-small {
    min-height: 44px;
  }

  .text-button {
    min-height: 40px;
    padding: 6px 8px;
    font-size: 13px;
  }

  .guestbook-head {
    flex-wrap: wrap;
  }

  .dropzone {
    padding: 14px;
  }

  .form-actions {
    align-items: stretch;
  }

  .submit-button,
  .guestbook-form .btn-primary {
    width: 100%;
  }
}

@media (max-width: 520px) {
  .btn-file {
    flex: 1 1 100%;
  }

  .selected-file {
    flex-wrap: wrap;
  }
}

@media (forced-colors: active) {
  .clues-page {
    --color-accent-wash: transparent;
  }
}

@media (prefers-reduced-motion: reduce) {
  .spinner {
    animation: none;
  }

  .btn-primary,
  .btn-secondary,
  .btn-file,
  .text-button,
  .control,
  .dropzone {
    transition: none;
  }
}
</style>
