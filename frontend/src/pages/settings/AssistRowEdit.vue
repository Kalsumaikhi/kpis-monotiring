<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ApiError, apiGet, apiSend } from '../../api/client'
import type { AssistPageKind, AssistProposal, AssistProposalBase, AssistRow, Source } from '../../api/types'
import { isHttpUrl } from '../../lib/format'

const props = defineProps<{ row: AssistRow }>()
const emit = defineEmits<{
  saved: [row: AssistRow]
  cancel: []
  /** 409: the row changed on the server; the parent reloads it. */
  stale: []
}>()

/** Built-in sources with a series list; none on a failure (the stored slug still shows). */
async function seriesSources(): Promise<Source[]> {
  try {
    return (await apiGet<Source[]>('/api/sources')).filter((s) => s.access !== 'watch' && s.supports_series)
  } catch {
    return []
  }
}

const p = props.row.proposal
const form = reactive({
  kind: (p?.kind === 'custom' ? 'custom' : p?.kind === 'builtin' ? 'builtin' : p?.url ? 'custom' : 'builtin') as 'builtin' | 'custom',
  source_slug: p?.source_slug ?? '',
  series_id: p?.series_id ?? '',
  url: p?.url ?? '',
  page_kind: (p?.page_kind ?? 'auto') as AssistPageKind,
  selector: p?.selector ?? '',
})
const busy = ref(false)
const error = ref('')
const sources = ref<Source[] | null>(null)
const root = ref<HTMLFormElement | null>(null)

onMounted(async () => {
  root.value?.querySelector<HTMLElement>('select, input')?.focus()
  sources.value = await seriesSources()
})

const BASE_KEYS = ['kind', 'source_slug', 'series_id', 'indicator', 'url', 'page_kind', 'selector', 'kpi_name', 'confidence', 'needs_key', 'needs_licence', 'notes'] as const
/** Only the fields PATCH accepts (it refuses extra keys), with valid values. */
function cleanProposal(raw: Record<string, unknown>): AssistProposalBase | null {
  if (!['builtin', 'covered', 'custom', 'none'].includes(String(raw.kind))) return null
  const out: Record<string, unknown> = {}
  for (const k of BASE_KEYS) {
    const v = raw[k]
    if (v === undefined) continue
    if (k === 'kpi_name' || k === 'notes') { if (typeof v === 'string') out[k] = v.slice(0, k === 'notes' ? 600 : 200) }
    else if (k === 'needs_key' || k === 'needs_licence') { if (typeof v === 'boolean') out[k] = v }
    else if (k === 'confidence') { if (v === 'high' || v === 'medium' || v === 'low') out[k] = v }
    else if (k === 'page_kind') { if (v === 'auto' || v === 'page' || v === 'api') out[k] = v }
    else if (v === null || typeof v === 'string') out[k] = v
  }
  return out as unknown as AssistProposalBase
}

const valid = computed(() => form.kind === 'builtin'
  ? form.source_slug !== '' && form.series_id.trim() !== ''
  : isHttpUrl(form.url.trim()))

async function save() {
  if (busy.value || !valid.value) return
  const r = props.row
  const old = (r.proposal ?? {}) as Record<string, unknown>
  const base = cleanProposal({ ...old, kind: form.kind }) ?? { kind: form.kind }
  const proposal: AssistProposal = form.kind === 'builtin'
    ? { ...base, kind: 'builtin', source_slug: form.source_slug, series_id: form.series_id.trim(), url: null, selector: null, indicator: null }
    : { ...base, kind: 'custom', url: form.url.trim(), page_kind: form.page_kind, selector: form.selector.trim() || null, source_slug: null, series_id: null, indicator: null }
  if (!proposal.kpi_name) proposal.kpi_name = r.kpi_name.slice(0, 200)
  const alts = Array.isArray(old.alternatives) ? old.alternatives : []
  proposal.alternatives = alts.map((a) => cleanProposal((a ?? {}) as Record<string, unknown>)).filter((a): a is AssistProposalBase => a !== null).slice(0, 2)
  busy.value = true
  error.value = ''
  try {
    emit('saved', await apiSend<AssistRow>('PATCH', `/api/assist/rows/${r.id}`, { proposal }))
  } catch (err) {
    error.value = err instanceof ApiError ? err.detail : 'Could not save'
    if (err instanceof ApiError && err.status === 409) emit('stale')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <form :id="`ap-edit-${row.id}`" ref="root" class="edit" :aria-label="`Edit the proposal for ${row.kpi_name}`" @submit.prevent="save">
    <fieldset :disabled="busy">
      <legend class="sr-only">Proposal</legend>
      <div class="field">
        <label :for="`ap-ek-${row.id}`">Track as</label>
        <select :id="`ap-ek-${row.id}`" v-model="form.kind">
          <option value="builtin">A built-in source’s series</option>
          <option value="custom">A link to watch</option>
        </select>
      </div>
      <template v-if="form.kind === 'builtin'">
        <div class="field">
          <label :for="`ap-es-${row.id}`">Source</label>
          <select :id="`ap-es-${row.id}`" v-model="form.source_slug">
            <option value="" disabled>{{ sources ? 'Choose…' : 'Loading…' }}</option>
            <option v-if="form.source_slug && sources && !sources.some((s) => s.slug === form.source_slug)" :value="form.source_slug">{{ form.source_slug }}</option>
            <option v-for="s in sources ?? []" :key="s.slug" :value="s.slug">{{ s.name }}</option>
          </select>
        </div>
        <div class="field">
          <label :for="`ap-ei-${row.id}`">Series id</label>
          <input :id="`ap-ei-${row.id}`" v-model="form.series_id" type="text" class="mono" maxlength="200" autocomplete="off" />
        </div>
      </template>
      <template v-else>
        <div class="field wide">
          <label :for="`ap-eu-${row.id}`">Link</label>
          <input :id="`ap-eu-${row.id}`" v-model="form.url" type="text" inputmode="url" class="mono" maxlength="2048" autocomplete="off" placeholder="https://" />
        </div>
        <div class="field">
          <label :for="`ap-em-${row.id}`">Mode</label>
          <select :id="`ap-em-${row.id}`" v-model="form.page_kind">
            <option value="auto">Auto-detect</option>
            <option value="page">Web page</option>
            <option value="api">JSON API</option>
          </select>
        </div>
        <div class="field">
          <label :for="`ap-esel-${row.id}`">CSS selector <span class="muted opt">(optional)</span></label>
          <input :id="`ap-esel-${row.id}`" v-model="form.selector" type="text" class="mono" maxlength="500" autocomplete="off" />
        </div>
      </template>
      <div class="eacts">
        <button type="submit" class="btn" :data-test="`save-edit-${row.id}`" :disabled="!valid">{{ busy ? 'Testing…' : 'Save and re-test' }}</button>
        <button type="button" class="btn secondary" @click="emit('cancel')">Cancel</button>
      </div>
    </fieldset>
    <p v-if="error" class="error-text small" role="alert" :data-test="`edit-error-${row.id}`">{{ error }}</p>
  </form>
</template>

<style scoped>
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; display: flex; flex-wrap: wrap; gap: 10px 12px; align-items: flex-end; position: sticky; left: 10px; max-width: min(48rem, calc(100vw - 100px)); }
.field { flex: 1 1 10rem; }
.field.wide { flex: 2 1 16rem; }
.opt { font-weight: 400; }
.eacts { display: flex; gap: 8px; flex-wrap: wrap; }
.small { font-size: 0.8125rem; }
</style>
