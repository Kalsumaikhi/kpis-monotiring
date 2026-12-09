<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ApiError, apiGet, apiSend, apiUpload } from '../../api/client'
import type {
  AssistAddResult, AssistBatch, AssistBatchDetail, AssistDraft, AssistPageKind, AssistParseResult,
  AssistProposal, AssistProposalBase, AssistRow, Source,
} from '../../api/types'
import StatusBadge from '../../components/StatusBadge.vue'
import { useToast } from '../../composables/useToast'
import { assistant, loadAssistant, notReadyText, usd } from '../../composables/useAssistant'

const emit = defineEmits<{ added: [] }>()
const { show } = useToast()

const STORE_KEY = 'kpi-monitor.assist.batch'
const POLL_MS = 3000
const store = {
  get(): number | null {
    try {
      const v = Number(localStorage.getItem(STORE_KEY))
      return Number.isInteger(v) && v > 0 ? v : null
    } catch { return null }
  },
  set(id: number | null) {
    try {
      if (id === null) localStorage.removeItem(STORE_KEY)
      else localStorage.setItem(STORE_KEY, String(id))
    } catch { /* storage blocked: the batch just isn't resumed */ }
  },
}

// --- input ---------------------------------------------------------------------------
const tab = ref<'one' | 'many'>('one')
const one = reactive({ kpi: '', source: '', notes: '' })
const text = ref('')
const fileInput = ref<HTMLInputElement | null>(null)
const preview = ref<AssistParseResult | null>(null)
const draft = ref<AssistDraft | null>(null)
const busy = ref(false) // parse / create / start
const inputError = ref<{ status: number; detail: string } | null>(null)

const ready = computed(() => assistant.value?.ready !== false) // unknown counts as ready: the server checks
const active = computed(() => batch.value?.status === 'queued' || batch.value?.status === 'running')
const oneValid = computed(() => one.kpi.trim() !== '' && one.source.trim() !== '')

function setError(e: unknown, fallback: string) {
  if (e instanceof ApiError) {
    const detail = e.status === 413 && !/max/.test(e.detail) ? 'That file is too large (max 2 MB).' : e.detail
    inputError.value = { status: e.status, detail }
  } else inputError.value = { status: 0, detail: fallback }
}

function clearPreview() {
  preview.value = null
  draft.value = null
  inputError.value = null
}

async function selectTab(t: 'one' | 'many', focus = false) {
  tab.value = t
  inputError.value = null
  if (focus) {
    await nextTick()
    document.getElementById(`ap-tab-${t}`)?.focus()
  }
}
function onTabKey(e: KeyboardEvent) {
  if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) {
    e.preventDefault()
    void selectTab(e.key === 'Home' ? 'one' : e.key === 'End' ? 'many' : tab.value === 'one' ? 'many' : 'one', true)
  }
}

async function afterParse(res: AssistParseResult) {
  preview.value = res
  if (!res.rows.length) return
  // A draft batch gives the estimate; nothing runs until Start.
  draft.value = await apiSend<AssistDraft>('POST', '/api/assist/batches', { rows: res.rows })
}

async function previewText() {
  if (busy.value || !text.value.trim()) return
  busy.value = true
  clearPreview()
  try {
    await afterParse(await apiSend<AssistParseResult>('POST', '/api/assist/parse', { text: text.value }))
  } catch (e) {
    setError(e, 'Could not read the list')
  } finally {
    busy.value = false
  }
}

async function onFile(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || busy.value) return
  busy.value = true
  clearPreview()
  try {
    const fd = new FormData()
    fd.append('file', file)
    await afterParse(await apiUpload<AssistParseResult>('/api/assist/parse', fd))
  } catch (e) {
    setError(e, 'Could not read the file')
  } finally {
    busy.value = false
    input.value = '' // choosing the same file again re-reads it
  }
}

async function start(id: number) {
  const b = await apiSend<AssistBatch>('POST', `/api/assist/batches/${id}/start`)
  selected.value = []
  addResult.value = null
  await openBatch(b.id)
}

async function startDraft() {
  if (!draft.value || busy.value) return
  busy.value = true
  inputError.value = null
  try {
    await start(draft.value.id)
    text.value = ''
    clearPreview()
  } catch (e) {
    setError(e, 'Could not start')
    if (e instanceof ApiError && e.status === 409 && /already been started/.test(e.detail)) draft.value = null
  } finally {
    busy.value = false
  }
}

async function findOne() {
  if (busy.value || !oneValid.value) return
  busy.value = true
  inputError.value = null
  try {
    const d = await apiSend<AssistDraft>('POST', '/api/assist/batches', {
      rows: [{ kpi_name: one.kpi.trim(), source_name: one.source.trim(), notes: one.notes.trim() || null }],
    })
    await start(d.id)
    one.kpi = ''
    one.notes = ''
  } catch (e) {
    setError(e, 'Could not start')
  } finally {
    busy.value = false
  }
}

// --- results -------------------------------------------------------------------------
const batch = ref<AssistBatchDetail | null>(null)
const batchLoading = ref(false)
const batchError = ref<string | null>(null)
const selected = ref<number[]>([])
const adding = ref(false)
const addResult = ref<{ added: number; skipped: { id: number; kpi: string; reason: string }[] } | null>(null)
const rowBusy = reactive<Record<number, boolean>>({})
const rowError = reactive<Record<number, string>>({})
let timer: ReturnType<typeof setTimeout> | null = null
let loadSeq = 0
let alive = true

function stopPolling() {
  if (timer !== null) clearTimeout(timer)
  timer = null
}
function schedule() {
  stopPolling()
  if (alive && active.value) timer = setTimeout(() => void refresh(), POLL_MS)
}

async function openBatch(id: number) {
  store.set(id)
  batch.value = null
  await refresh(id)
}

async function refresh(id = batch.value?.id ?? store.get()) {
  if (id === null || id === undefined) return
  stopPolling()
  const mine = ++loadSeq
  batchLoading.value = true
  try {
    const b = await apiGet<AssistBatchDetail>(`/api/assist/batches/${id}`)
    if (mine !== loadSeq || !alive) return
    batch.value = b
    batchError.value = null
    const ok = new Set(b.rows.filter((r) => r.addable).map((r) => r.id))
    selected.value = selected.value.filter((x) => ok.has(x))
  } catch (e) {
    if (mine !== loadSeq || !alive) return
    if (e instanceof ApiError && e.status === 404) {
      store.set(null)
      batch.value = null
      batchError.value = null
      return
    }
    batchError.value = `Could not refresh the results: ${e instanceof ApiError ? e.detail : 'network error'}`
  } finally {
    if (mine === loadSeq) batchLoading.value = false
  }
  schedule()
}

function closeBatch() {
  stopPolling()
  loadSeq++
  store.set(null)
  batch.value = null
  batchError.value = null
  selected.value = []
  addResult.value = null
  editing.value = null
}

const rows = computed(() => batch.value?.rows ?? [])
const addable = computed(() => rows.value.filter((r) => r.addable))
const allSelected = computed(() => addable.value.length > 0 && addable.value.every((r) => selected.value.includes(r.id)))
function toggleAll(ev: Event) {
  selected.value = (ev.target as HTMLInputElement).checked ? addable.value.map((r) => r.id) : []
}
const checked = computed(() => {
  const b = batch.value
  if (!b) return 0
  return b.total - (b.counts.queued ?? 0) - (b.counts.checking ?? 0)
})

const BATCH: Record<string, { status: string; label: string }> = {
  draft: { status: 'never', label: 'Not started' },
  queued: { status: 'queued', label: 'Waiting to start' },
  running: { status: 'running', label: 'Checking' },
  done: { status: 'ok', label: 'Finished' },
  stopped: { status: 'blocked', label: 'Stopped' },
  failed: { status: 'failed', label: 'Failed' },
}
const ROW: Record<string, { status: string; label: string }> = {
  queued: { status: 'queued', label: 'Checking' },
  checking: { status: 'running', label: 'Checking' },
  ready: { status: 'ok', label: 'Ready' },
  attention: { status: 'suspect_pending', label: 'Needs attention' },
  not_found: { status: 'no_change', label: 'Not found' },
  covered: { status: 'baseline', label: 'Already tracked' },
  error: { status: 'error', label: 'Error' },
  skipped_budget: { status: 'never', label: 'Not checked (budget)' },
}
const rowBadge = (r: AssistRow) => (r.added_at ? { status: 'ok', label: 'Added' } : ROW[r.status] ?? { status: r.status, label: r.status })
const batchBadge = (b: AssistBatch) => BATCH[b.status] ?? { status: b.status, label: b.status }

const ATTENTION: Record<string, string> = { 'needs key': 'Needs key', 'needs licence': 'Needs licence', 'low confidence': 'Low confidence' }
const badges = (r: AssistRow) => (r.test?.attention ?? []).map((a) => ATTENTION[a] ?? a)

const shortUrl = (u: string) => u.replace(/^https?:\/\//i, '')
const sourceLabel = (r: AssistRow) => r.test?.source_name || r.proposal?.source_slug || ''
const MODE: Record<string, string> = { auto: 'auto-detect', page: 'web page', api: 'JSON API' }

function testView(r: AssistRow): { ok: boolean; text: string } | null {
  const t = r.test
  if (!t || r.status === 'queued' || r.status === 'checking') return null
  const kind = t.kind ?? r.proposal?.kind
  if (kind === 'covered' || r.status === 'covered') {
    const codes = (t.covered ?? []).map((c) => c.name ? `${c.code} (${c.name})` : c.code).join(', ')
    return { ok: true, text: t.in_catalogue_only ? `In the catalogue${codes ? ': ' + codes : ''} (not fetched yet)` : codes || 'Tracked' }
  }
  if (kind === 'custom') {
    if (t.status === 'ok') {
      const json = t.json_preview?.[0]
      const sample = json ? `${json.path} = ${String(json.value)}` : (t.text_preview ?? '').slice(0, 140)
      return { ok: true, text: sample ? `OK · ${sample}` : 'OK' }
    }
    return { ok: false, text: t.error || t.status || 'failed' }
  }
  if (t.ok) {
    if (t.fetched === false) return { ok: true, text: 'Found in catalogue (not fetched)' }
    const sample = [t.latest_period, t.latest_value].filter((x) => x !== null && x !== undefined && x !== '').join(': ')
    return { ok: true, text: sample ? `OK · ${sample}` : 'OK' }
  }
  if (t.ok === false || t.error) return { ok: false, text: t.error || 'failed' }
  return null
}

const canEdit = (r: AssistRow) => !r.added_at && r.status !== 'queued' && r.status !== 'checking'
const canRetry = (r: AssistRow) => !r.added_at && (r.status === 'error' || r.status === 'skipped_budget')
const reasonText = (r: AssistRow) => r.not_addable_reason && r.not_addable_reason !== 'not addable' && r.not_addable_reason !== 'already added' ? r.not_addable_reason : ''

async function addSelected() {
  const b = batch.value
  if (!b || !selected.value.length || adding.value) return
  adding.value = true
  addResult.value = null
  const names = new Map(rows.value.map((r) => [r.id, r.kpi_name]))
  try {
    const res = await apiSend<AssistAddResult>('POST', `/api/assist/batches/${b.id}/add`, { row_ids: selected.value })
    addResult.value = {
      added: res.added.length,
      skipped: res.skipped.map((s) => ({ ...s, kpi: names.get(s.id) ?? `Row ${s.id}` })),
    }
    selected.value = []
    if (res.added.length) {
      show(`Added ${res.added.length} ${res.added.length === 1 ? 'KPI' : 'KPIs'}`)
      emit('added')
    }
  } catch (e) {
    show(e instanceof ApiError ? e.detail : 'Could not add the rows', 'error')
  } finally {
    adding.value = false
  }
  await refresh()
}

async function retry(r: AssistRow) {
  if (rowBusy[r.id]) return
  rowBusy[r.id] = true
  delete rowError[r.id]
  try {
    const row = await apiSend<AssistRow>('POST', `/api/assist/rows/${r.id}/retry`)
    replaceRow(row)
    await refresh()
  } catch (e) {
    rowError[r.id] = e instanceof ApiError ? e.detail : 'Could not retry'
  } finally {
    rowBusy[r.id] = false
  }
}

function replaceRow(row: AssistRow) {
  const b = batch.value
  if (!b) return
  b.rows = b.rows.map((x) => (x.id === row.id ? row : x))
}

// --- edit ----------------------------------------------------------------------------
type Edit = { rowId: number; kind: 'builtin' | 'custom'; source_slug: string; series_id: string; url: string; page_kind: AssistPageKind; selector: string; error: string; busy: boolean }
const editing = ref<Edit | null>(null)
const seriesSources = ref<Source[] | null>(null)

async function loadSeriesSources() {
  if (seriesSources.value) return
  try {
    seriesSources.value = (await apiGet<Source[]>('/api/sources')).filter((s) => s.access !== 'watch' && s.supports_series)
  } catch {
    seriesSources.value = []
  }
}

async function openEdit(r: AssistRow) {
  const p = r.proposal
  editing.value = {
    rowId: r.id,
    kind: p?.kind === 'custom' ? 'custom' : p?.kind === 'builtin' ? 'builtin' : p?.url ? 'custom' : 'builtin',
    source_slug: p?.source_slug ?? '',
    series_id: p?.series_id ?? '',
    url: p?.url ?? '',
    page_kind: p?.page_kind ?? 'auto',
    selector: p?.selector ?? '',
    error: '',
    busy: false,
  }
  void loadSeriesSources()
  await nextTick()
  document.getElementById(`ap-edit-${r.id}`)?.querySelector<HTMLElement>('select, input')?.focus()
}
async function closeEdit() {
  const id = editing.value?.rowId
  editing.value = null
  await nextTick()
  if (id !== undefined) document.querySelector<HTMLElement>(`[data-test="edit-row-${id}"]`)?.focus()
}

const BASE_KEYS = ['kind', 'source_slug', 'series_id', 'indicator', 'url', 'page_kind', 'selector', 'kpi_name', 'confidence', 'needs_key', 'needs_licence', 'notes'] as const
/** Only the fields PATCH accepts (it refuses extra keys), with valid values. */
function cleanProposal(p: Record<string, unknown>): AssistProposalBase | null {
  if (!['builtin', 'covered', 'custom', 'none'].includes(String(p.kind))) return null
  const out: Record<string, unknown> = {}
  for (const k of BASE_KEYS) {
    const v = p[k]
    if (v === undefined) continue
    if (k === 'kpi_name' || k === 'notes') { if (typeof v === 'string') out[k] = v.slice(0, k === 'notes' ? 600 : 200) }
    else if (k === 'needs_key' || k === 'needs_licence') { if (typeof v === 'boolean') out[k] = v }
    else if (k === 'confidence') { if (v === 'high' || v === 'medium' || v === 'low') out[k] = v }
    else if (k === 'page_kind') { if (v === 'auto' || v === 'page' || v === 'api') out[k] = v }
    else if (v === null || typeof v === 'string') out[k] = v
  }
  return out as unknown as AssistProposalBase
}

const editValid = computed(() => {
  const e = editing.value
  if (!e) return false
  return e.kind === 'builtin' ? e.source_slug !== '' && e.series_id.trim() !== '' : /^https?:\/\/\S+$/i.test(e.url.trim())
})

async function saveEdit(r: AssistRow) {
  const e = editing.value
  if (!e || e.busy || !editValid.value) return
  const old = (r.proposal ?? {}) as Record<string, unknown>
  const base = cleanProposal({ ...old, kind: e.kind }) ?? { kind: e.kind }
  const proposal: AssistProposal = e.kind === 'builtin'
    ? { ...base, kind: 'builtin', source_slug: e.source_slug, series_id: e.series_id.trim(), url: null, selector: null, indicator: null }
    : { ...base, kind: 'custom', url: e.url.trim(), page_kind: e.page_kind, selector: e.selector.trim() || null, source_slug: null, series_id: null, indicator: null }
  if (!proposal.kpi_name) proposal.kpi_name = r.kpi_name.slice(0, 200)
  const alts = Array.isArray(old.alternatives) ? old.alternatives : []
  proposal.alternatives = alts.map((a) => cleanProposal((a ?? {}) as Record<string, unknown>)).filter((a): a is AssistProposalBase => a !== null).slice(0, 2)
  e.busy = true
  e.error = ''
  try {
    const row = await apiSend<AssistRow>('PATCH', `/api/assist/rows/${r.id}`, { proposal })
    replaceRow(row)
    show(row.status === 'ready' ? 'Re-tested: ready' : 'Re-tested')
    await closeEdit()
  } catch (err) {
    e.error = err instanceof ApiError ? err.detail : 'Could not save'
  } finally {
    e.busy = false
  }
}

onMounted(async () => {
  if (!assistant.value) void loadAssistant()
  const id = store.get()
  if (id !== null) await refresh(id)
})
onBeforeUnmount(() => {
  alive = false
  stopPolling()
})
</script>

<template>
  <section id="assist" class="card" aria-labelledby="assist-h">
    <h2 id="assist-h">Add KPIs with Claude</h2>
    <p class="muted intro">Type a KPI and where it comes from. Claude suggests how to track it, the app tests the suggestion, and you choose what gets added.</p>

    <div v-if="!ready" class="notice" role="status" data-test="assist-not-ready">
      <strong>The Claude assistant isn’t ready.</strong>
      <span>{{ notReadyText(assistant?.reason) }} Set it up on the <a href="#claude">Claude assistant card</a>.</span>
    </div>

    <div class="tabs" role="tablist" aria-label="How to add">
      <button
        id="ap-tab-one" type="button" role="tab" class="tab" :aria-selected="tab === 'one'" aria-controls="ap-panel-one"
        :tabindex="tab === 'one' ? 0 : -1" data-test="tab-one" @click="selectTab('one')" @keydown="onTabKey"
      >One KPI</button>
      <button
        id="ap-tab-many" type="button" role="tab" class="tab" :aria-selected="tab === 'many'" aria-controls="ap-panel-many"
        :tabindex="tab === 'many' ? 0 : -1" data-test="tab-many" @click="selectTab('many')" @keydown="onTabKey"
      >Many KPIs</button>
    </div>

    <div v-if="tab === 'one'" id="ap-panel-one" role="tabpanel" aria-labelledby="ap-tab-one" class="panel">
      <form @submit.prevent="findOne">
        <fieldset :disabled="!ready || busy" class="one">
          <legend class="sr-only">One KPI</legend>
          <div class="field">
            <label for="ap-kpi">KPI</label>
            <input id="ap-kpi" v-model="one.kpi" type="text" maxlength="200" placeholder="Inflation rate" autocomplete="off" />
          </div>
          <div class="field">
            <label for="ap-source">Source</label>
            <input id="ap-source" v-model="one.source" type="text" maxlength="200" placeholder="IMF" autocomplete="off" />
          </div>
          <div class="field notes">
            <label for="ap-notes">Notes <span class="muted opt">(optional)</span></label>
            <input id="ap-notes" v-model="one.notes" type="text" maxlength="500" placeholder="Country, frequency, …" autocomplete="off" />
          </div>
          <div class="go">
            <button type="submit" class="btn" data-test="find" :disabled="!oneValid || active">{{ busy ? 'Starting…' : 'Find' }}</button>
          </div>
        </fieldset>
      </form>
    </div>

    <div v-else id="ap-panel-many" role="tabpanel" aria-labelledby="ap-tab-many" class="panel">
      <fieldset :disabled="!ready || busy" class="many">
        <legend class="sr-only">Many KPIs</legend>
        <div class="field">
          <label for="ap-text">One KPI per line: <code>KPI, Source</code></label>
          <textarea
            id="ap-text" v-model="text" rows="6" spellcheck="false" class="mono" data-test="paste"
            placeholder="Inflation rate, IMF&#10;Military expenditure, SIPRI&#10;GDP, current prices, IMF" aria-describedby="ap-text-h"
            @input="clearPreview"
          />
          <span id="ap-text-h" class="muted small">A tab also separates the two, and an optional third column holds notes. Up to 200 rows per batch.</span>
        </div>
        <div class="toolbar">
          <button type="button" class="btn secondary" data-test="preview" :disabled="!text.trim()" @click="previewText">Preview</button>
          <span class="muted small">or</span>
          <label for="ap-file" class="filelbl">Upload .xlsx or .csv</label>
          <input id="ap-file" ref="fileInput" type="file" accept=".xlsx,.csv" data-test="file" aria-describedby="ap-file-h" @change="onFile" />
        </div>
        <span id="ap-file-h" class="muted small">Columns <code>KPI name</code>, <code>Source name</code> and optional <code>Notes</code>.</span>
      </fieldset>

      <p v-if="busy" class="muted" role="status">Working…</p>

      <div v-if="preview" class="preview" data-test="parse-preview">
        <p role="status">
          <strong>{{ preview.rows.length }}</strong> {{ preview.rows.length === 1 ? 'row' : 'rows' }}<template v-if="preview.invalid.length">, <span class="error-text">{{ preview.invalid.length }} invalid</span></template><template v-if="preview.merged_duplicates">, merged duplicates: {{ preview.merged_duplicates }}</template>
        </p>
        <ul v-if="preview.invalid.length" class="invalid" data-test="invalid-lines" aria-label="Invalid lines">
          <li v-for="iv in preview.invalid" :key="iv.line"><span class="mono">Line {{ iv.line }}</span>: {{ iv.reason }}</li>
        </ul>
        <div v-if="preview.rows.length" class="table-wrap short" tabindex="0" aria-label="Parsed rows">
          <table>
            <thead><tr><th scope="col">#</th><th scope="col">KPI</th><th scope="col">Source</th><th scope="col">Notes</th></tr></thead>
            <tbody>
              <tr v-for="(r, i) in preview.rows" :key="i"><td class="muted">{{ i + 1 }}</td><td>{{ r.kpi_name }}</td><td>{{ r.source_name }}</td><td>{{ r.notes || '—' }}</td></tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted">No rows to check.</p>
        <div v-if="draft" class="estimate">
          <p data-test="estimate"><strong>{{ draft.rows }} {{ draft.rows === 1 ? 'row' : 'rows' }} · about {{ usd(draft.estimate_usd) }} · about {{ draft.minutes }} min</strong>
            <span class="muted small"> The batch stops at twice the estimate.</span></p>
          <button type="button" class="btn" data-test="start" :disabled="!ready || busy || active" @click="startDraft">Start</button>
        </div>
      </div>
    </div>

    <div v-if="inputError" class="err" role="alert" data-test="input-error">
      <span class="error-text">{{ inputError.detail }}</span>
      <a v-if="inputError.status === 402 || inputError.status === 422 && /not ready/.test(inputError.detail)" href="#claude">Open the Claude assistant card</a>
    </div>
    <p v-if="active && !busy" class="muted small">A batch is running; start the next one when it finishes.</p>

    <!-- results -->
    <p v-if="batchLoading && !batch" class="muted state" role="status">Loading the last batch…</p>
    <p v-if="batchError" class="error-text" role="alert" data-test="batch-error">{{ batchError }}</p>

    <section v-if="batch" class="results" aria-labelledby="assist-res-h" data-test="results">
      <div class="rhead">
        <h3 id="assist-res-h">Results</h3>
        <StatusBadge :status="batchBadge(batch).status" :label="batchBadge(batch).label" data-test="batch-status" />
        <span class="muted small" aria-live="polite">{{ checked }} of {{ batch.total }} checked<template v-if="batch.added"> · {{ batch.added }} added</template> · {{ usd(batch.cost_usd) }}<template v-if="batch.budget_usd"> of {{ usd(batch.budget_usd) }} budget</template></span>
        <button type="button" class="btn secondary sm" data-test="close-batch" :disabled="active" @click="closeBatch">{{ active ? 'Running…' : 'Done with this batch' }}</button>
      </div>
      <p v-if="batch.error" class="error-text small" role="alert" data-test="batch-stop">Stopped: {{ batch.error }}</p>

      <div class="table-wrap" tabindex="0" aria-label="Suggested KPIs">
        <table>
          <thead>
            <tr>
              <th scope="col"><input type="checkbox" :checked="allSelected" :disabled="!addable.length" aria-label="Select all rows that can be added" data-test="select-all" @change="toggleAll" /></th>
              <th scope="col">Status</th>
              <th scope="col">KPI</th>
              <th scope="col">Source</th>
              <th scope="col">Proposal</th>
              <th scope="col">Test</th>
              <th scope="col">Claude’s note</th>
              <th scope="col"><span class="sr-only">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            <template v-for="r in rows" :key="r.id">
              <tr :data-test="`row-${r.id}`" :class="{ added: !!r.added_at }">
                <td>
                  <input
                    v-model="selected" type="checkbox" :value="r.id" :disabled="!r.addable" :data-test="`check-${r.id}`"
                    :aria-label="r.addable ? `Add ${r.kpi_name}` : `${r.kpi_name}: ${r.not_addable_reason ?? 'can’t be added'}`"
                    :title="r.addable ? undefined : r.not_addable_reason ?? undefined"
                  />
                </td>
                <td>
                  <StatusBadge :status="rowBadge(r).status" :label="rowBadge(r).label" />
                  <div v-if="r.status === 'error' || r.status === 'skipped_budget'" class="error-text small" :data-test="`row-error-${r.id}`">{{ r.error }}</div>
                  <div v-if="reasonText(r)" class="warn small" :data-test="`reason-${r.id}`">{{ reasonText(r) }}</div>
                </td>
                <td><strong>{{ r.kpi_name }}</strong><div v-if="r.notes" class="muted small">{{ r.notes }}</div></td>
                <td>{{ r.source_name }}</td>
                <td class="prop">
                  <template v-if="r.proposal?.kind === 'builtin'">
                    <span>{{ sourceLabel(r) }}</span> · <code>{{ r.proposal.series_id }}</code>
                    <div v-if="r.test?.name" class="muted small">{{ r.test.name }}</div>
                  </template>
                  <template v-else-if="r.proposal?.kind === 'covered' || r.status === 'covered'">
                    <span v-if="r.test?.source_enabled === false">Already tracked once {{ sourceLabel(r) }} is enabled</span>
                    <span v-else>Already tracked by {{ sourceLabel(r) }}</span>
                    <template v-if="r.proposal?.indicator"> as <code>{{ r.proposal.indicator }}</code></template>
                  </template>
                  <template v-else-if="r.proposal?.kind === 'custom' && r.proposal.url">
                    <a :href="r.proposal.url" target="_blank" rel="noopener noreferrer" class="url">{{ shortUrl(r.proposal.url) }}</a>
                    <div class="muted small">{{ MODE[r.proposal.page_kind ?? 'auto'] ?? r.proposal.page_kind }}<template v-if="r.proposal.selector"> · <code>{{ r.proposal.selector }}</code></template></div>
                  </template>
                  <span v-else-if="r.proposal?.kind === 'none' || r.status === 'not_found'" class="muted">Not found</span>
                  <span v-else class="muted">—</span>
                  <div v-if="badges(r).length" class="chips">
                    <span v-for="b in badges(r)" :key="b" class="chip">{{ b }}</span>
                  </div>
                </td>
                <td class="test">
                  <template v-if="testView(r)">
                    <span :class="testView(r)!.ok ? 'ok' : 'error-text'">{{ testView(r)!.text }}</span>
                  </template>
                  <span v-else class="muted">—</span>
                </td>
                <td class="note">
                  <span v-if="r.advice || r.proposal?.notes">{{ r.advice || r.proposal?.notes }}</span>
                  <span v-else class="muted">—</span>
                  <div v-if="r.confidence" class="muted small">Confidence: {{ r.confidence }}</div>
                </td>
                <td>
                  <div class="acts">
                    <button v-if="canEdit(r)" type="button" class="btn secondary sm" :data-test="`edit-row-${r.id}`" :disabled="editing?.rowId === r.id" @click="openEdit(r)">Edit</button>
                    <button v-if="canRetry(r)" type="button" class="btn secondary sm" :data-test="`retry-${r.id}`" :disabled="!ready || rowBusy[r.id]" @click="retry(r)">Retry</button>
                  </div>
                  <p v-if="rowError[r.id]" class="error-text small" role="alert">{{ rowError[r.id] }}</p>
                </td>
              </tr>
              <tr v-if="editing && editing.rowId === r.id" class="editrow">
                <td colspan="8">
                  <form :id="`ap-edit-${r.id}`" class="edit" :aria-label="`Edit the proposal for ${r.kpi_name}`" @submit.prevent="saveEdit(r)">
                    <fieldset :disabled="editing.busy">
                      <legend class="sr-only">Proposal</legend>
                      <div class="field">
                        <label :for="`ap-ek-${r.id}`">Track as</label>
                        <select :id="`ap-ek-${r.id}`" v-model="editing.kind">
                          <option value="builtin">A built-in source’s series</option>
                          <option value="custom">A link to watch</option>
                        </select>
                      </div>
                      <template v-if="editing.kind === 'builtin'">
                        <div class="field">
                          <label :for="`ap-es-${r.id}`">Source</label>
                          <select :id="`ap-es-${r.id}`" v-model="editing.source_slug">
                            <option value="" disabled>{{ seriesSources ? 'Choose…' : 'Loading…' }}</option>
                            <option v-if="editing.source_slug && seriesSources && !seriesSources.some((s) => s.slug === editing!.source_slug)" :value="editing.source_slug">{{ editing.source_slug }}</option>
                            <option v-for="s in seriesSources ?? []" :key="s.slug" :value="s.slug">{{ s.name }}</option>
                          </select>
                        </div>
                        <div class="field">
                          <label :for="`ap-ei-${r.id}`">Series id</label>
                          <input :id="`ap-ei-${r.id}`" v-model="editing.series_id" type="text" class="mono" maxlength="200" autocomplete="off" />
                        </div>
                      </template>
                      <template v-else>
                        <div class="field wide">
                          <label :for="`ap-eu-${r.id}`">Link</label>
                          <input :id="`ap-eu-${r.id}`" v-model="editing.url" type="text" inputmode="url" class="mono" maxlength="2048" autocomplete="off" placeholder="https://" />
                        </div>
                        <div class="field">
                          <label :for="`ap-em-${r.id}`">Mode</label>
                          <select :id="`ap-em-${r.id}`" v-model="editing.page_kind">
                            <option value="auto">Auto-detect</option>
                            <option value="page">Web page</option>
                            <option value="api">JSON API</option>
                          </select>
                        </div>
                        <div class="field">
                          <label :for="`ap-esel-${r.id}`">CSS selector <span class="muted opt">(optional)</span></label>
                          <input :id="`ap-esel-${r.id}`" v-model="editing.selector" type="text" class="mono" maxlength="500" autocomplete="off" />
                        </div>
                      </template>
                      <div class="eacts">
                        <button type="submit" class="btn" :data-test="`save-edit-${r.id}`" :disabled="!editValid">{{ editing.busy ? 'Testing…' : 'Save and re-test' }}</button>
                        <button type="button" class="btn secondary" @click="closeEdit">Cancel</button>
                      </div>
                    </fieldset>
                    <p v-if="editing.error" class="error-text small" role="alert" :data-test="`edit-error-${r.id}`">{{ editing.error }}</p>
                  </form>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <div class="addbar">
        <button type="button" class="btn" data-test="add-selected" :disabled="!selected.length || adding" @click="addSelected">
          {{ adding ? 'Adding…' : `Add selected (${selected.length})` }}
        </button>
        <span class="muted small">Built-in series go to that source’s tracked series; links become custom KPIs. First checks are silent baselines.</span>
      </div>
      <div v-if="addResult" class="addres" role="status" data-test="add-result">
        <strong>Added {{ addResult.added }}.</strong>
        <template v-if="addResult.skipped.length">
          <span>Not added:</span>
          <ul data-test="add-skipped">
            <li v-for="s in addResult.skipped" :key="s.id"><strong>{{ s.kpi }}</strong>: {{ s.reason }}</li>
          </ul>
        </template>
      </div>
    </section>
  </section>
</template>

<style scoped>
.intro { margin: 4px 0 12px; }
.notice, .err { display: flex; flex-direction: column; gap: 4px; align-items: flex-start; border: 1px solid var(--status-warn); border-radius: var(--radius); padding: 10px 12px; margin-bottom: 12px; background: var(--surface-2); }
.err { border-color: var(--status-fail); margin: 12px 0 0; }
.tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--border); margin-bottom: 12px; }
.tab { font: inherit; font-weight: 600; background: transparent; color: var(--text-muted); border: 0; border-bottom: 3px solid transparent; padding: 8px 12px; min-height: 40px; cursor: pointer; margin-bottom: -1px; }
.tab[aria-selected='true'] { color: var(--text); border-bottom-color: var(--accent); }
.tab:focus-visible { outline: 2px solid var(--focus); outline-offset: -2px; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.one { display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr)); gap: 12px; align-items: end; }
.many { display: flex; flex-direction: column; gap: 8px; }
.many textarea { width: 100%; font-size: 0.875rem; }
.opt { font-weight: 400; }
.filelbl { font-weight: 500; }
.small { font-size: 0.8125rem; }
.state { padding: 12px 0; }
.preview { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
.invalid { margin: 0; padding-left: 1.2rem; color: var(--status-fail); font-size: 0.875rem; }
.estimate { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; justify-content: space-between; border-top: 1px solid var(--border); padding-top: 10px; }
.results { display: flex; flex-direction: column; gap: 10px; margin-top: 16px; }
.rhead { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; }
.rhead .btn { margin-left: auto; }
.sm { min-height: 32px; padding: 0 10px; }
.table-wrap { position: relative; overflow-x: auto; max-width: 100%; border: 1px solid var(--border); border-radius: var(--radius); }
.table-wrap.short { max-height: 18rem; overflow-y: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.875rem; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
th { position: sticky; top: 0; background: var(--surface-2); color: var(--text-muted); font-size: 0.8125rem; white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
td input[type='checkbox'], th input[type='checkbox'] { width: 18px; height: 18px; accent-color: var(--accent); margin: 2px 0; }
tr.added td { background: var(--surface-2); }
.prop { min-width: 12rem; max-width: 20rem; overflow-wrap: anywhere; }
.test { min-width: 10rem; max-width: 16rem; overflow-wrap: anywhere; }
.note { min-width: 12rem; max-width: 22rem; }
.url { overflow-wrap: anywhere; }
.ok { color: var(--status-ok); font-weight: 600; }
.warn { color: var(--status-warn); font-weight: 600; }
.chips { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.chip { font-size: 0.75rem; font-weight: 600; color: var(--status-warn); border: 1px solid currentColor; border-radius: 999px; padding: 0 8px; white-space: nowrap; }
.acts { display: flex; flex-wrap: wrap; gap: 6px; }
.editrow td { background: var(--surface-2); }
.edit fieldset { display: flex; flex-wrap: wrap; gap: 10px 12px; align-items: flex-end; position: sticky; left: 10px; max-width: min(48rem, calc(100vw - 72px)); }
.edit .field { flex: 1 1 10rem; }
.edit .field.wide { flex: 2 1 16rem; }
.eacts { display: flex; gap: 8px; flex-wrap: wrap; }
.addbar { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; }
.addres { display: flex; flex-direction: column; gap: 4px; border-left: 4px solid var(--link); background: var(--surface-2); padding: 8px 12px; border-radius: var(--radius); }
.addres ul { margin: 0; padding-left: 1.2rem; }
</style>
