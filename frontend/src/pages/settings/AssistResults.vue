<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { ApiError, apiSend } from '../../api/client'
import type { AssistAddResult, AssistBatch, AssistBatchDetail, AssistProposalBase, AssistRow } from '../../api/types'
import StatusBadge from '../../components/StatusBadge.vue'
import { useToast } from '../../composables/useToast'
import { usd } from '../../composables/useAssistant'
import { isHttpUrl, shortUrl } from '../../lib/format'
import AssistRowEdit from './AssistRowEdit.vue'

const props = defineProps<{
  batch: AssistBatchDetail
  /** The assistant can call Claude (Retry needs it). */
  ready: boolean
  /** Reloads the batch from the server (the panel owns it and its polling). */
  refresh: () => Promise<void>
}>()
const emit = defineEmits<{ added: []; close: []; row: [row: AssistRow] }>()
const { show } = useToast()

const selected = ref<number[]>([])
const adding = ref(false)
const addResult = ref<{ added: number; skipped: { id: number; kpi: string; reason: string }[] } | null>(null)
const rowBusy = reactive<Record<number, boolean>>({})
const rowError = reactive<Record<number, string>>({})
const editingId = ref<number | null>(null)

const rows = computed(() => props.batch.rows)
const active = computed(() => props.batch.status === 'queued' || props.batch.status === 'running')
const addable = computed(() => rows.value.filter((r) => r.addable))
// A refresh can make a ticked row unaddable (added elsewhere, re-queued): untick it.
watch(addable, (list) => {
  const ok = new Set(list.map((r) => r.id))
  selected.value = selected.value.filter((x) => ok.has(x))
})
const allSelected = computed(() => addable.value.length > 0 && addable.value.every((r) => selected.value.includes(r.id)))
function toggleAll(ev: Event) {
  selected.value = (ev.target as HTMLInputElement).checked ? addable.value.map((r) => r.id) : []
}
const checked = computed(() => props.batch.total - (props.batch.counts.queued ?? 0) - (props.batch.counts.checking ?? 0))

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
const sourceLabel = (r: AssistRow) => r.test?.source_name || r.proposal?.source_slug || ''
// Claude's other options (at most 2), shown under its note; 'none' is not an option
const alternatives = (r: AssistRow) => (r.proposal?.alternatives ?? []).filter((a) => a.kind !== 'none').slice(0, 2)
function altLabel(a: AssistProposalBase): string {
  if (a.kind === 'builtin') return [a.source_slug, a.series_id].filter(Boolean).join(' · ') || 'Built-in series'
  if (a.kind === 'covered') return `Already tracked by ${a.source_slug ?? 'a built-in source'}${a.indicator ? ` as ${a.indicator}` : ''}`
  return 'A link to watch'
}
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
// A refresh (a 409 reload, polling) can make the row being edited uneditable: close its form.
watch(rows, (list) => {
  if (editingId.value === null) return
  const r = list.find((x) => x.id === editingId.value)
  if (!r || !canEdit(r)) editingId.value = null
})
const canRetry = (r: AssistRow) => !r.added_at && (r.status === 'error' || r.status === 'skipped_budget')
const reasonText = (r: AssistRow) => r.not_addable_reason && r.not_addable_reason !== 'not addable' && r.not_addable_reason !== 'already added' ? r.not_addable_reason : ''

async function addSelected() {
  if (!selected.value.length || adding.value) return
  adding.value = true
  addResult.value = null
  const names = new Map(rows.value.map((r) => [r.id, r.kpi_name]))
  try {
    const res = await apiSend<AssistAddResult>('POST', `/api/assist/batches/${props.batch.id}/add`, { row_ids: selected.value })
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
  await props.refresh()
}

async function retry(r: AssistRow) {
  if (rowBusy[r.id]) return
  rowBusy[r.id] = true
  delete rowError[r.id]
  try {
    emit('row', await apiSend<AssistRow>('POST', `/api/assist/rows/${r.id}/retry`))
    await props.refresh()
  } catch (e) {
    rowError[r.id] = e instanceof ApiError ? e.detail : 'Could not retry'
    if (e instanceof ApiError && e.status === 409) await props.refresh() // the row moved on: show it as it is now
  } finally {
    rowBusy[r.id] = false
  }
}

async function closeEdit() {
  const id = editingId.value
  editingId.value = null
  await nextTick()
  if (id !== null) document.querySelector<HTMLElement>(`[data-test="edit-row-${id}"]`)?.focus()
}
async function onSaved(row: AssistRow) {
  emit('row', row)
  show(row.status === 'ready' ? 'Re-tested: ready' : 'Re-tested')
  await closeEdit()
}
</script>

<template>
  <section class="results" aria-labelledby="assist-res-h" data-test="results">
    <div class="rhead">
      <h3 id="assist-res-h">Results</h3>
      <StatusBadge :status="batchBadge(batch).status" :label="batchBadge(batch).label" data-test="batch-status" />
      <span class="muted small" aria-live="polite">{{ checked }} of {{ batch.total }} checked<template v-if="batch.added"> · {{ batch.added }} added</template> · {{ usd(batch.cost_usd) }}<template v-if="batch.budget_usd"> of {{ usd(batch.budget_usd) }} budget</template></span>
      <button type="button" class="btn secondary sm" data-test="close-batch" :disabled="active" @click="emit('close')">{{ active ? 'Running…' : 'Done with this batch' }}</button>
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
                  <!-- Claude's link is data: only an http(s) URL becomes a live link -->
                  <a v-if="isHttpUrl(r.proposal.url)" :href="r.proposal.url" target="_blank" rel="noopener noreferrer" class="url" :data-test="`link-${r.id}`">{{ shortUrl(r.proposal.url) }}</a>
                  <code v-else class="url" :data-test="`link-text-${r.id}`">{{ r.proposal.url }}</code>
                  <div class="muted small">{{ MODE[r.proposal.page_kind ?? 'auto'] ?? r.proposal.page_kind }}<template v-if="r.proposal.selector"> · <code>{{ r.proposal.selector }}</code></template></div>
                  <div v-if="r.kpi_name_to_save" class="muted small" :data-test="`save-as-${r.id}`">Will be saved as “{{ r.kpi_name_to_save }}” in {{ r.source_name }}</div>
                </template>
                <span v-else-if="r.proposal?.kind === 'none' || r.status === 'not_found'" class="muted">Not found</span>
                <span v-else class="muted">—</span>
                <div v-if="badges(r).length" class="chips">
                  <span v-for="b in badges(r)" :key="b" class="chip">{{ b }}</span>
                </div>
              </td>
              <td class="test">
                <span v-if="testView(r)" :class="testView(r)!.ok ? 'ok' : 'error-text'">{{ testView(r)!.text }}</span>
                <span v-else class="muted">—</span>
              </td>
              <td class="note">
                <span v-if="r.advice || r.proposal?.notes">{{ r.advice || r.proposal?.notes }}</span>
                <span v-else class="muted">—</span>
                <div v-if="r.confidence" class="muted small">Confidence: {{ r.confidence }}</div>
                <div v-if="alternatives(r).length" class="alts small" :data-test="`alts-${r.id}`">
                  <span class="muted">Alternatives:</span>
                  <ul>
                    <li v-for="(a, i) in alternatives(r)" :key="i">
                      <template v-if="a.kind === 'custom' && a.url">
                        <a v-if="isHttpUrl(a.url)" :href="a.url" target="_blank" rel="noopener noreferrer" class="url" :data-test="`alt-link-${r.id}-${i}`">{{ shortUrl(a.url) }}</a>
                        <code v-else class="url" :data-test="`alt-link-text-${r.id}-${i}`">{{ a.url }}</code>
                      </template>
                      <span v-else>{{ altLabel(a) }}</span>
                      <span v-if="a.notes" class="muted"> — {{ a.notes }}</span>
                    </li>
                  </ul>
                </div>
              </td>
              <td>
                <div class="acts">
                  <button v-if="canEdit(r)" type="button" class="btn secondary sm" :data-test="`edit-row-${r.id}`" :disabled="editingId === r.id" @click="editingId = r.id">Edit</button>
                  <button v-if="canRetry(r)" type="button" class="btn secondary sm" :data-test="`retry-${r.id}`" :disabled="!ready || rowBusy[r.id]" @click="retry(r)">Retry</button>
                </div>
                <p v-if="rowError[r.id]" class="error-text small" role="alert">{{ rowError[r.id] }}</p>
              </td>
            </tr>
            <tr v-if="editingId === r.id" class="editrow">
              <td colspan="8">
                <AssistRowEdit :row="r" @saved="onSaved" @cancel="closeEdit" @stale="refresh" />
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
</template>

<style scoped>
.results { display: flex; flex-direction: column; gap: 10px; margin-top: 16px; }
.rhead { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; }
.rhead .btn { margin-left: auto; }
.sm { min-height: 32px; padding: 0 10px; }
.small { font-size: 0.8125rem; }
.table-wrap { position: relative; overflow-x: auto; max-width: 100%; border: 1px solid var(--border); border-radius: var(--radius); }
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
.alts { margin-top: 4px; }
.alts ul { margin: 2px 0 0; padding-left: 1.1rem; }
.ok { color: var(--status-ok); font-weight: 600; }
.warn { color: var(--status-warn); font-weight: 600; }
.chips { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.chip { font-size: 0.75rem; font-weight: 600; color: var(--status-warn); border: 1px solid currentColor; border-radius: 999px; padding: 0 8px; white-space: nowrap; }
.acts { display: flex; flex-wrap: wrap; gap: 6px; }
.editrow td { background: var(--surface-2); }
.addbar { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; }
.addres { display: flex; flex-direction: column; gap: 4px; border-left: 4px solid var(--link); background: var(--surface-2); padding: 8px 12px; border-radius: var(--radius); }
.addres ul { margin: 0; padding-left: 1.2rem; }
</style>
