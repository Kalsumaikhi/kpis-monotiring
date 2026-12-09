<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import { ApiError, apiGet, apiSend } from '../../api/client'
import type { AdviceWhere, RunNowResult, Source, SourcePatchResult, StoredKey } from '../../api/types'
import { fetchKeys } from '../../composables/useKeys'
import StatusBadge from '../../components/StatusBadge.vue'
import ConfirmDialog from '../../components/ConfirmDialog.vue'
import { useToast } from '../../composables/useToast'
import { absoluteTime, relativeTime } from '../../lib/format'
import AdviceDialog from './AdviceDialog.vue'

const { show } = useToast()
const sources = ref<Source[]>([])
const keys = ref<StoredKey[]>([])
const loading = ref(true)
const error = ref<string | null>(null)
const cron = reactive<Record<string, string>>({})
const cronError = reactive<Record<string, string>>({})
const busy = reactive<Record<string, boolean>>({})
const seriesText = reactive<Record<string, string>>({})
const seriesError = reactive<Record<string, string>>({})
// Open state of each series disclosure: opened by the user or by an error, closed only by the user.
const seriesOpen = reactive<Record<string, boolean>>({})
const versionText = reactive<Record<string, string>>({})
const versionError = reactive<Record<string, string>>({})
const pendingRemoval = ref<{ s: Source; series: string[] | null; removed: string[] } | null>(null)
const removalMessage = computed(() => {
  const r = pendingRemoval.value?.removed ?? []
  const shown = r.slice(0, 3).join(', ') + (r.length > 3 ? '…' : '')
  return `Remove ${r.length} series (${shown}) and delete their stored data?`
})
const showKeys = computed(() => sources.value.some((x) => x.credential_supported))
const columns = computed(() => (showKeys.value ? 6 : 5))

const PRESETS = [
  { label: 'Daily 03:00', value: '0 3 * * *' },
  { label: 'Weekly Mon 03:00', value: '0 3 * * 1' },
]

async function load() {
  loading.value = true
  error.value = null
  try {
    const list = (await apiGet<Source[]>('/api/sources')).filter((s) => s.access !== 'watch')
    // Keys first: a <select> bound before its options exist would show "None" for a source that has a key.
    // Logins are browser sessions for KPIs only; a built-in source would send the password as a header.
    keys.value = list.some((s) => s.credential_supported) ? (await fetchKeys()).filter((k) => k.kind !== 'login') : []
    sources.value = list
    for (const s of list) {
      cron[s.slug] = s.cron ?? ''
      if (s.supports_series) seriesText[s.slug] = (s.series ?? []).join('\n')
      if (s.default_version) versionText[s.slug] = s.version ?? s.default_version
    }
  } catch (e) {
    error.value = e instanceof ApiError ? e.detail : 'Could not load sources'
  } finally {
    loading.value = false
  }
}
onMounted(load)

async function patch(s: Source, body: { enabled?: boolean; cron?: string }) {
  busy[s.slug] = true
  cronError[s.slug] = ''
  try {
    const res = await apiSend<SourcePatchResult>('PATCH', `/api/sources/${s.slug}`, body)
    s.enabled = res.enabled
    s.cron = res.cron
    cron[s.slug] = res.cron ?? ''
    show(`${s.name} updated`)
  } catch (e) {
    if (e instanceof ApiError && e.status === 422 && body.cron !== undefined) cronError[s.slug] = 'Invalid schedule'
    else show(e instanceof ApiError ? e.detail : 'Could not save', 'error')
    if (body.enabled !== undefined) s.enabled = !body.enabled
  } finally {
    busy[s.slug] = false
  }
}

function saveCron(s: Source) {
  const value = (cron[s.slug] ?? '').trim()
  if (busy[s.slug] || value === (s.cron ?? '')) return
  cron[s.slug] = value
  return patch(s, { cron: value })
}

async function toggle(s: Source, ev: Event) {
  const enabled = (ev.target as HTMLInputElement).checked
  s.enabled = enabled
  await patch(s, { enabled })
}

async function setKey(s: Source, ev: Event) {
  const raw = (ev.target as HTMLSelectElement).value
  const id = raw === '' ? null : Number(raw)
  busy[s.slug] = true
  try {
    const res = await apiSend<SourcePatchResult>('PATCH', `/api/sources/${s.slug}`, { credential_id: id })
    s.credential_id = res.credential_id ?? id
    s.credential_name = keys.value.find((k) => k.id === s.credential_id)?.name ?? null
    show(`${s.name} updated`)
  } catch (e) {
    ;(ev.target as HTMLSelectElement).value = s.credential_id === null ? '' : String(s.credential_id)
    show(e instanceof ApiError ? e.detail : 'Could not save', 'error')
  } finally {
    busy[s.slug] = false
  }
}

/** One id per line, trimmed, blanks and repeats dropped (the server checks the ids). */
function parseSeries(text: string): string[] {
  return [...new Set(text.split('\n').map((l) => l.trim()).filter((l) => l !== ''))]
}

function sameList(a: string[], b: string[] | null | undefined): boolean {
  return !!b && a.length === b.length && a.every((x, i) => x === b[i])
}

function seriesChanged(s: Source): boolean {
  const ids = parseSeries(seriesText[s.slug] ?? '')
  return ids.length > 0 && !sameList(ids, s.series)
}

/** Save, but ask first when the new list (null: the defaults) drops series: their data goes. */
function requestSeries(s: Source, series: string[] | null) {
  if (busy[s.slug]) return
  const after = series ?? s.default_series ?? []
  const removed = (s.series ?? []).filter((x) => !after.includes(x))
  if (removed.length) pendingRemoval.value = { s, series, removed }
  else void saveSeries(s, series)
}

function confirmRemoval() {
  const p = pendingRemoval.value
  pendingRemoval.value = null
  if (p) void saveSeries(p.s, p.series)
}

function onSeriesToggle(s: Source, ev: Event) {
  seriesOpen[s.slug] = (ev.target as HTMLDetailsElement).open
}

async function saveSeries(s: Source, series: string[] | null) {
  if (busy[s.slug]) return
  busy[s.slug] = true
  seriesError[s.slug] = ''
  try {
    const res = await apiSend<SourcePatchResult>('PATCH', `/api/sources/${s.slug}`, { series })
    s.series = res.series ?? series ?? s.default_series ?? []
    seriesText[s.slug] = s.series.join('\n')
    show(`${s.name} updated`)
    await nextTick()
    document.querySelector<HTMLElement>(`[data-test="series-summary-${s.slug}"]`)?.focus()
  } catch (e) {
    if (e instanceof ApiError && e.status === 422) {
      seriesError[s.slug] = e.detail
      seriesOpen[s.slug] = true
    } else show(e instanceof ApiError ? e.detail : 'Could not save', 'error')
  } finally {
    busy[s.slug] = false
  }
}

/** Save the dataset version; null goes back to the default. */
async function saveVersion(s: Source, version: string | null) {
  if (busy[s.slug]) return
  busy[s.slug] = true
  versionError[s.slug] = ''
  try {
    const res = await apiSend<SourcePatchResult>('PATCH', `/api/sources/${s.slug}`, { version })
    s.version = res.version ?? version ?? s.default_version
    versionText[s.slug] = s.version ?? ''
    show(`${s.name} updated`)
  } catch (e) {
    if (e instanceof ApiError && e.status === 422) versionError[s.slug] = e.detail
    else show(e instanceof ApiError ? e.detail : 'Could not save', 'error')
  } finally {
    busy[s.slug] = false
  }
}

// Ask Claude: the dialog links each finding to the matching control in this table.
const advising = ref<Source | null>(null)
function anchorsFor(s: Source): Partial<Record<AdviceWhere, string>> {
  return {
    keys: s.credential_supported ? `src-${s.slug}-key` : 'logins',
    series_editor: s.supports_series ? `src-${s.slug}-series` : `src-${s.slug}`,
    schedule: `src-${s.slug}-cron`,
    enable_toggle: `src-${s.slug}-enabled`,
    custom_kpi: 'custom-sources',
  }
}

defineExpose({ load })

async function runNow(s: Source) {
  busy[s.slug] = true
  try {
    const res = await apiSend<RunNowResult>('POST', `/api/sources/${s.slug}/run`)
    show(`Run #${res.run_id} started for ${s.name}`)
  } catch (e) {
    show(e instanceof ApiError ? e.detail : 'Could not start the run', 'error')
  } finally {
    busy[s.slug] = false
  }
}
</script>

<template>
  <section class="card" aria-labelledby="builtin-h">
    <h2 id="builtin-h">Built-in sources</h2>
    <p class="muted intro">Choose which sources are checked automatically and when. Schedules use cron syntax (minute hour day month weekday).</p>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th scope="col">Source</th>
            <th scope="col">Enabled</th>
            <th scope="col">Schedule</th>
            <th v-if="showKeys" scope="col">Key</th>
            <th scope="col">Last run</th>
            <th scope="col"><span class="sr-only">Actions</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading && !sources.length"><td :colspan="columns" class="muted state">Loading…</td></tr>
          <tr v-else-if="!sources.length"><td :colspan="columns" class="muted state">No built-in sources.</td></tr>
          <template v-for="s in sources" :key="s.slug">
          <tr :id="`src-${s.slug}`" :class="{ 'has-series': s.supports_series || s.default_version }">
            <td><strong>{{ s.name }}</strong></td>
            <td>
              <label class="switch">
                <input :id="`src-${s.slug}-enabled`" type="checkbox" :checked="s.enabled" :disabled="busy[s.slug]" :aria-label="`${s.name} enabled`" @change="toggle(s, $event)" />
                <span>{{ s.enabled ? 'On' : 'Off' }}</span>
              </label>
            </td>
            <td>
              <div class="cron">
                <input
                  :id="`src-${s.slug}-cron`" v-model="cron[s.slug]" type="text" class="mono" :data-test="`cron-${s.slug}`" :aria-label="`${s.name} schedule`"
                  :aria-invalid="cronError[s.slug] ? 'true' : 'false'" :aria-describedby="cronError[s.slug] ? `ce-${s.slug}` : undefined"
                  @keydown.enter.prevent="saveCron(s)"
                />
                <button type="button" class="btn secondary" :data-test="`save-${s.slug}`" :disabled="busy[s.slug] || (cron[s.slug] ?? '').trim() === (s.cron ?? '')" @click="saveCron(s)">Save</button>
              </div>
              <div class="presets">
                <button v-for="p in PRESETS" :key="p.value" type="button" class="chip" @click="cron[s.slug] = p.value">{{ p.label }}</button>
              </div>
              <p v-if="cronError[s.slug]" :id="`ce-${s.slug}`" class="error-text" role="alert">{{ cronError[s.slug] }}</p>
            </td>
            <td v-if="showKeys">
              <select
                v-if="s.credential_supported" :id="`src-${s.slug}-key`" :value="s.credential_id === null ? '' : String(s.credential_id)" :data-test="`key-${s.slug}`"
                :aria-label="`${s.name} key`" :disabled="busy[s.slug]" @change="setKey(s, $event)"
              >
                <option value="">None</option>
                <option v-for="k in keys" :key="k.id" :value="String(k.id)">{{ k.name }}</option>
              </select>
              <span v-else class="muted" aria-label="No key option">—</span>
            </td>
            <td>
              <div v-if="s.needs_licence" :data-test="`needs-licence-${s.slug}`" title="Enable it once you hold the licence or permission">
                <StatusBadge status="needs_licence" />
              </div>
              <template v-if="s.last_run">
                <StatusBadge :status="s.needs_key ? 'needs_key' : s.last_run.status" />
                <div v-if="s.needs_key"><a href="#logins" class="small" :data-test="`add-key-${s.slug}`">Add a key</a></div>
                <div class="muted small" :title="absoluteTime(s.last_run.finished_at)">{{ relativeTime(s.last_run.finished_at) }}</div>
              </template>
              <span v-else class="muted">Never run</span>
            </td>
            <td>
              <div class="acts">
                <button type="button" class="btn secondary" :data-test="`run-${s.slug}`" :disabled="busy[s.slug]" @click="runNow(s)">Run now</button>
                <button type="button" class="btn secondary" :data-test="`ask-${s.slug}`" :aria-label="`Ask Claude about ${s.name}`" @click="advising = s">Ask Claude</button>
              </div>
            </td>
          </tr>
          <tr v-if="s.supports_series" class="series-row">
            <td :colspan="columns">
              <details :id="`src-${s.slug}-series`" class="series" :open="!!seriesOpen[s.slug]" :data-test="`series-details-${s.slug}`" @toggle="onSeriesToggle(s, $event)">
                <summary :data-test="`series-summary-${s.slug}`">
                  <svg class="chev" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M6 4l4 4-4 4" /></svg>
                  Tracked series <span class="muted">({{ (s.series ?? []).length }})</span>
                </summary>
                <label :for="`series-${s.slug}`" class="muted small">One series id per line. Removing a series deletes its stored data; a new series starts without alerts on its first check.</label>
                <textarea
                  :id="`series-${s.slug}`" v-model="seriesText[s.slug]" class="mono" rows="8" spellcheck="false" :data-test="`series-${s.slug}`"
                  :aria-invalid="seriesError[s.slug] ? 'true' : 'false'" :aria-describedby="seriesError[s.slug] ? `se-${s.slug}` : undefined"
                />
                <p v-if="seriesError[s.slug]" :id="`se-${s.slug}`" class="error-text" role="alert">{{ seriesError[s.slug] }}</p>
                <div class="series-actions">
                  <button type="button" class="btn" :data-test="`series-save-${s.slug}`" :disabled="busy[s.slug] || !seriesChanged(s)" @click="requestSeries(s, parseSeries(seriesText[s.slug] ?? ''))">Save series</button>
                  <button type="button" class="btn secondary" :data-test="`series-reset-${s.slug}`" :disabled="busy[s.slug] || sameList(s.default_series ?? [], s.series)" @click="requestSeries(s, null)">Reset to defaults</button>
                </div>
              </details>
            </td>
          </tr>
          <tr v-if="s.default_version" class="series-row">
            <td :colspan="columns">
              <div class="version">
                <label :for="`version-${s.slug}`">Dataset version</label>
                <input
                  :id="`version-${s.slug}`" v-model="versionText[s.slug]" type="text" class="mono" inputmode="decimal" :data-test="`version-${s.slug}`"
                  :aria-invalid="versionError[s.slug] ? 'true' : 'false'" :aria-describedby="versionError[s.slug] ? `ve-${s.slug}` : `vh-${s.slug}`"
                  @keydown.enter.prevent="saveVersion(s, (versionText[s.slug] ?? '').trim())"
                />
                <button type="button" class="btn secondary" :data-test="`version-save-${s.slug}`" :disabled="busy[s.slug] || !(versionText[s.slug] ?? '').trim() || (versionText[s.slug] ?? '').trim() === s.version" @click="saveVersion(s, (versionText[s.slug] ?? '').trim())">Save</button>
                <button type="button" class="btn secondary" :data-test="`version-reset-${s.slug}`" :disabled="busy[s.slug] || s.version === s.default_version" @click="saveVersion(s, null)">Use default ({{ s.default_version }})</button>
              </div>
              <p v-if="versionError[s.slug]" :id="`ve-${s.slug}`" class="error-text" role="alert">{{ versionError[s.slug] }}</p>
              <p v-else :id="`vh-${s.slug}`" class="muted small">A check warns when a newer release is out; switching is up to you.</p>
            </td>
          </tr>
          </template>
        </tbody>
      </table>
    </div>
    <AdviceDialog
      v-if="advising" :open="true" :slug="advising.slug" :source-name="advising.name"
      :anchors="anchorsFor(advising)" :last-run-id="advising.last_run?.id ?? null" @close="advising = null"
    />
    <ConfirmDialog
      :open="!!pendingRemoval" title="Remove series?" :message="removalMessage"
      confirm-label="Remove series" danger @confirm="confirmRemoval" @cancel="pendingRemoval = null"
    />
  </section>
</template>

<style scoped>
.intro { margin: 4px 0 12px; }
.table-wrap { container-type: inline-size; position: relative; overflow-x: auto; max-width: 100%; border: 1px solid var(--border); border-radius: var(--radius); }
table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
th, td { padding: 9px 12px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
th { background: var(--surface-2); color: var(--text-muted); font-size: 0.8125rem; white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
.state { text-align: center; padding: 24px; }
.small { font-size: 0.8125rem; }
.switch { display: inline-flex; align-items: center; gap: 6px; font-weight: 500; cursor: pointer; min-height: 38px; }
.switch input { width: 18px; height: 18px; accent-color: var(--accent); }
.cron { display: flex; gap: 6px; align-items: center; }
.cron input { width: 9.5rem; }
.presets { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.chip { all: unset; cursor: pointer; font-size: 0.8125rem; color: var(--link); border: 1px solid var(--border); border-radius: 999px; padding: 1px 10px; }
.chip:hover { border-color: var(--link); }
tr.has-series td { border-bottom: 0; }
.series-row td { padding-top: 0; }
/* The table scrolls sideways on phones; the editor stays in view at the left edge. */
.series { position: sticky; left: 12px; max-width: min(32rem, calc(100cqw - 24px)); }
.series summary { cursor: pointer; font-weight: 500; min-height: 32px; display: flex; align-items: center; gap: 4px; list-style: none; }
.series summary::-webkit-details-marker { display: none; }
.chev { flex: none; transition: transform 0.15s ease; }
.series[open] .chev { transform: rotate(90deg); }
@media (prefers-reduced-motion: reduce) { .chev { transition: none; } }
.series summary:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
.series label { display: block; margin: 4px 0 6px; }
.series textarea { display: block; width: 100%; box-sizing: border-box; font-size: 0.875rem; }
.version { position: sticky; left: 12px; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; max-width: calc(100cqw - 24px); }
.version label { font-weight: 500; }
.version input { width: 6rem; }
.series-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.acts { display: flex; flex-wrap: wrap; gap: 6px; }
.acts .btn { white-space: nowrap; }
.chip:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
</style>
