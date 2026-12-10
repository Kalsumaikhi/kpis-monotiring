<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ApiError, apiSend } from '../../api/client'
import type { AssistantPut, AssistantSettings, StoredKey } from '../../api/types'
import StatusBadge from '../../components/StatusBadge.vue'
import { fetchKeys } from '../../composables/useKeys'
import { useToast } from '../../composables/useToast'
import { assistant, assistantError, assistantLoading, isClaudeKey, loadAssistant, notReadyText, usd } from '../../composables/useAssistant'

const { show } = useToast()
const keys = ref<StoredKey[]>([])
const keyId = ref('')
const model = ref('')
const webSearch = ref(true)
const cap = ref('')
const saving = ref(false)
const saveError = ref('')
const capError = ref('')

const claudeKeys = computed(() => keys.value.filter(isClaudeKey))
// The chosen key stays in the list even when it no longer qualifies, so the select shows it.
const chosenOther = computed(() => {
  const id = assistant.value?.credential_id
  if (id === null || id === undefined || claudeKeys.value.some((k) => k.id === id)) return null
  return { id, name: assistant.value?.key_name ?? `Key #${id}` }
})

function fill(s: AssistantSettings) {
  keyId.value = s.credential_id === null ? '' : String(s.credential_id)
  model.value = s.model
  webSearch.value = s.web_search
  cap.value = String(s.monthly_cap_usd)
  capError.value = ''
}
watch(assistant, (s) => { if (s) fill(s) })

async function load() {
  const [k] = await Promise.all([fetchKeys(), loadAssistant()])
  keys.value = k
  if (assistant.value) fill(assistant.value)
}
onMounted(load)

/** null when the cap text is not a valid cap (0, or 0.01 and up). */
function parseCap(t: string): number | null {
  const s = t.trim().replace(/^\$/, '')
  if (!/^\d+(\.\d+)?$/.test(s)) return null
  const n = Number(s)
  return n === 0 || (n >= 0.01 && n <= 1_000_000) ? n : null
}

const changes = computed<AssistantPut>(() => {
  const s = assistant.value
  if (!s) return {}
  const out: AssistantPut = {}
  const id = keyId.value === '' ? null : Number(keyId.value)
  if (id !== s.credential_id) out.credential_id = id
  if (model.value !== s.model) out.model = model.value
  if (webSearch.value !== s.web_search) out.web_search = webSearch.value
  const c = parseCap(cap.value)
  if (c !== null && c !== s.monthly_cap_usd) out.monthly_cap_usd = c
  return out
})
const capInvalid = computed(() => parseCap(cap.value) === null)
const dirty = computed(() => Object.keys(changes.value).length > 0)

async function save() {
  capError.value = capInvalid.value ? 'Enter 0 (no cap) or an amount of at least $0.01.' : ''
  if (capError.value || !dirty.value || saving.value) return
  saving.value = true
  saveError.value = ''
  try {
    assistant.value = await apiSend<AssistantSettings>('PUT', '/api/assistant', changes.value)
    show('Claude assistant saved')
  } catch (e) {
    saveError.value = e instanceof ApiError ? e.detail : 'Could not save'
  } finally {
    saving.value = false
  }
}

const capText = computed(() => {
  const s = assistant.value
  if (!s) return ''
  return s.monthly_cap_usd > 0 ? `${usd(s.month_spend_usd)} of ${usd(s.monthly_cap_usd)}` : `${usd(s.month_spend_usd)} (no cap)`
})
const tokensText = computed(() => {
  const s = assistant.value
  if (!s) return ''
  const n = (v: number) => (v ?? 0).toLocaleString('en-US')
  return `${n(s.month_input_tokens)} input · ${n(s.month_output_tokens)} output tokens`
})
const overCap = computed(() => {
  const s = assistant.value
  return !!s && s.monthly_cap_usd > 0 && s.month_spend_usd >= s.monthly_cap_usd
})
</script>

<template>
  <section id="claude" class="card" aria-labelledby="claude-h" :aria-busy="assistantLoading ? 'true' : 'false'">
    <div class="head">
      <h2 id="claude-h">Claude assistant</h2>
      <template v-if="assistant">
        <StatusBadge v-if="assistant.ready" status="ok" label="Ready" data-test="claude-ready" />
        <StatusBadge v-else status="needs_key" :label="assistant.reason === 'no_key' ? 'Add a Claude key' : 'Not ready'" data-test="claude-not-ready" />
      </template>
    </div>
    <p class="muted intro">Claude suggests how to track new KPIs and reviews sources on request. It never changes anything by itself.</p>

    <p v-if="assistantError" class="error-text" role="alert">{{ assistantError }} <button type="button" class="btn secondary sm" @click="load">Try again</button></p>
    <p v-else-if="!assistant" class="muted state">Loading…</p>

    <template v-if="assistant">
      <div v-if="!assistant.ready" class="help" role="status" data-test="claude-help">
        <strong>{{ notReadyText(assistant.reason) }}</strong>
        <span>In <a href="#logins">Keys</a>, add a <strong>Header</strong> key with the header name <code>x-api-key</code> and no prefix, and paste your Anthropic API key as the secret. Then pick it below.</span>
        <span class="muted small">No host is needed: the assistant only sends this key to <code>api.anthropic.com</code>.</span>
      </div>

      <form class="grid" @submit.prevent="save">
        <div class="field">
          <label for="cc-key">Claude key</label>
          <select id="cc-key" v-model="keyId" data-test="claude-key" aria-describedby="cc-key-h">
            <option value="">None</option>
            <option v-for="k in claudeKeys" :key="k.id" :value="String(k.id)">{{ k.name }}</option>
            <option v-if="chosenOther" :value="String(chosenOther.id)">{{ chosenOther.name }} (not usable)</option>
          </select>
          <span id="cc-key-h" class="muted small">{{ claudeKeys.length ? 'Header keys named x-api-key.' : 'No x-api-key header keys yet.' }}</span>
        </div>
        <div class="field">
          <label for="cc-model">Model</label>
          <select id="cc-model" v-model="model" data-test="claude-model">
            <option v-for="m in assistant.models" :key="m" :value="m">{{ m }}</option>
          </select>
        </div>
        <div class="field">
          <label for="cc-cap">Monthly cap (USD)</label>
          <input
            id="cc-cap" v-model="cap" type="text" inputmode="decimal" class="mono" data-test="claude-cap"
            :aria-invalid="capError || capInvalid ? 'true' : 'false'" aria-describedby="cc-cap-h"
          />
          <span id="cc-cap-h" class="small" :class="capError ? 'error-text' : 'muted'">{{ capError || '0 means no cap. Covers bulk runs and Ask Claude together.' }}</span>
        </div>
        <div class="field">
          <span class="lbl" aria-hidden="true">Web search</span>
          <label class="switch">
            <input v-model="webSearch" type="checkbox" data-test="claude-web" />
            <span>Let Claude search the web for publication pages</span>
          </label>
          <span v-if="assistant.web_search_unavailable_at" class="warn-text small" data-test="claude-web-unavailable">Web search unavailable for this key/org</span>
        </div>
        <div class="foot">
          <p data-test="claude-spend">
            <span class="muted">This month:</span> <strong :class="{ 'error-text': overCap }">{{ capText }}</strong>
            <span v-if="overCap" class="error-text small"> · cap reached</span>
            <span class="muted small" data-test="claude-tokens"> · {{ tokensText }}</span>
          </p>
          <button type="submit" class="btn" data-test="claude-save" :disabled="saving || !dirty">{{ saving ? 'Saving…' : 'Save' }}</button>
        </div>
        <p v-if="saveError" class="error-text" role="alert" data-test="claude-error">{{ saveError }}</p>
      </form>
    </template>
  </section>
</template>

<style scoped>
.head { display: flex; align-items: center; gap: 8px 12px; flex-wrap: wrap; }
.intro { margin: 4px 0 12px; }
.state { padding: 12px 0; }
.help { display: flex; flex-direction: column; gap: 4px; border: 1px solid var(--status-warn); border-radius: var(--radius); padding: 10px 12px; margin-bottom: 12px; background: var(--surface-2); }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr)); gap: 12px 16px; align-items: start; }
.foot { grid-column: 1 / -1; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px 16px; }
.grid > .error-text { grid-column: 1 / -1; }
.small { font-size: 0.8125rem; }
.lbl { font-weight: 600; font-size: 0.875rem; }
.switch { display: inline-flex; align-items: center; gap: 8px; font-weight: 500; cursor: pointer; min-height: 38px; }
.switch input { width: 18px; height: 18px; flex: none; accent-color: var(--accent); }
.warn-text { color: var(--status-warn); }
.sm { min-height: 30px; padding: 0 10px; }
</style>
