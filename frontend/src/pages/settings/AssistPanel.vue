<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ApiError, apiGet, apiSend, apiUpload } from '../../api/client'
import type { AssistBatch, AssistBatchDetail, AssistDraft, AssistParseResult, AssistRow } from '../../api/types'
import { assistant, loadAssistant, notReadyText, usd } from '../../composables/useAssistant'
import AssistResults from './AssistResults.vue'

const emit = defineEmits<{ added: [] }>()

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
    inputError.value = { status: e.status, detail: e.detail }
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

// --- results (the table is AssistResults; the batch and its polling live here) ----------
const POLL_BACKOFF_MS = 15000 // after POLL_FAILS failed polls in a row
const POLL_FAILS = 3
const batch = ref<AssistBatchDetail | null>(null)
const batchLoading = ref(false)
const batchError = ref<string | null>(null)
let timer: ReturnType<typeof setTimeout> | null = null
let loadSeq = 0
let fails = 0
let alive = true

function stopPolling() {
  if (timer !== null) clearTimeout(timer)
  timer = null
}
function schedule() {
  stopPolling()
  if (alive && active.value) timer = setTimeout(() => void refresh(), fails >= POLL_FAILS ? POLL_BACKOFF_MS : POLL_MS)
}

async function openBatch(id: number) {
  store.set(id)
  batch.value = null
  fails = 0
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
    fails = 0
  } catch (e) {
    if (mine !== loadSeq || !alive) return
    if (e instanceof ApiError && e.status === 404) {
      store.set(null)
      batch.value = null
      batchError.value = null
      return
    }
    fails++
    batchError.value = `Could not refresh the results: ${e instanceof ApiError ? e.detail : 'network error'}`
  } finally {
    if (mine === loadSeq) batchLoading.value = false
  }
  schedule()
}
const reload = () => refresh()

function replaceRow(row: AssistRow) {
  const b = batch.value
  if (b) b.rows = b.rows.map((x) => (x.id === row.id ? row : x))
}

function closeBatch() {
  stopPolling()
  loadSeq++
  store.set(null)
  batch.value = null
  batchError.value = null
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

    <AssistResults
      v-if="batch" :batch="batch" :ready="ready" :refresh="reload"
      @row="replaceRow" @added="emit('added')" @close="closeBatch"
    />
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
.table-wrap { position: relative; overflow-x: auto; max-width: 100%; border: 1px solid var(--border); border-radius: var(--radius); }
.table-wrap.short { max-height: 18rem; overflow-y: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.875rem; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
th { position: sticky; top: 0; background: var(--surface-2); color: var(--text-muted); font-size: 0.8125rem; white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
</style>
