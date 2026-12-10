<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { routerKey } from 'vue-router'
import { ApiError, apiGet, apiSend } from '../../api/client'
import type { Advice, AdviceFinding, AdviceSeverity, AdviceWhere, RunList } from '../../api/types'
import { usd } from '../../composables/useAssistant'

const props = defineProps<{
  open: boolean
  slug: string
  sourceName: string
  /** Element ids on the Settings page for each `where`; a missing one falls back to a hint. */
  anchors?: Partial<Record<AdviceWhere, string>>
  /** The source's latest run; undefined means unknown (looked up when a finding needs it). */
  lastRunId?: number | null
}>()
const emit = defineEmits<{ close: [] }>()
const router = inject(routerKey, null) // null without a router (unit tests)

const advice = ref<Advice | null>(null)
const error = ref<{ status: number; detail: string } | null>(null)
const loading = ref(false)
const wait = ref(0) // seconds left after a 429
const runId = ref<number | null | undefined>(undefined)
const dialog = ref<HTMLElement | null>(null)
const closeBtn = ref<HTMLButtonElement | null>(null)
let opener: HTMLElement | null = null
let reqId = 0
let timer: ReturnType<typeof setInterval> | null = null

const SEVERITY: Record<AdviceSeverity, { label: string; tone: string; mark: string }> = {
  problem: { label: 'Problem', tone: 'fail', mark: '✕' },
  warning: { label: 'Warning', tone: 'warn', mark: '!' },
  info: { label: 'Info', tone: 'muted', mark: 'i' },
}
const sev = (s: string) => SEVERITY[s as AdviceSeverity] ?? SEVERITY.info
const ORDER: Record<string, number> = { problem: 0, warning: 1, info: 2 }
const findings = computed(() => [...(advice.value?.findings ?? [])].sort((a, b) => (ORDER[a.severity] ?? 3) - (ORDER[b.severity] ?? 3)))

const WHERE: Record<Exclude<AdviceWhere, 'none'>, { link: string; hint: string }> = {
  keys: { link: 'Go to the key', hint: 'Settings → Keys' },
  series_editor: { link: 'Go to tracked series', hint: 'the source’s “Tracked series” list' },
  schedule: { link: 'Go to the schedule', hint: 'the source’s schedule' },
  enable_toggle: { link: 'Go to the Enabled switch', hint: 'the source’s Enabled switch' },
  custom_kpi: { link: 'Go to Custom sources', hint: 'Settings → Custom sources' },
  run_detail: { link: 'Open the latest run', hint: 'no runs yet' },
}
const whereInfo = (w: AdviceWhere) => (w === 'none' ? null : WHERE[w] ?? null)

function stopTimer() {
  if (timer !== null) clearInterval(timer)
  timer = null
}

/** 503 and network errors say "try again"; a 429 can be retried once its wait is over. */
const canRetry = computed(() => !!error.value && (error.value.status === 0 || error.value.status === 503 || error.value.status === 429))
const notReady = computed(() => !!error.value && (error.value.status === 422 || error.value.status === 402))

async function ask() {
  const mine = ++reqId
  stopTimer()
  loading.value = true
  error.value = null
  advice.value = null
  wait.value = 0
  try {
    const res = await apiSend<Advice>('POST', `/api/sources/${encodeURIComponent(props.slug)}/advice`)
    if (mine !== reqId) return
    advice.value = res
    if (res.findings.some((f) => f.where === 'run_detail')) void findRun(mine)
  } catch (e) {
    if (mine !== reqId) return
    const status = e instanceof ApiError ? e.status : 0
    const detail = e instanceof ApiError ? e.detail : 'Could not reach the server'
    error.value = { status, detail }
    if (status === 429) {
      // Retry-After first; the "try again in N s" text is the fallback.
      const n = (e instanceof ApiError ? e.retryAfter : null) ?? Number(/(\d+)\s*s/.exec(detail)?.[1] ?? 60)
      wait.value = Number.isFinite(n) ? Math.min(n, 3600) : 60
      timer = setInterval(() => {
        wait.value = Math.max(0, wait.value - 1)
        if (wait.value === 0) stopTimer()
      }, 1000)
    }
  } finally {
    if (mine === reqId) loading.value = false
  }
}

async function findRun(mine: number) {
  if (props.lastRunId !== undefined) {
    runId.value = props.lastRunId
    return
  }
  try {
    const res = await apiGet<RunList>('/api/runs', { source: props.slug, page_size: 1 })
    if (mine === reqId) runId.value = res?.items?.[0]?.id ?? null
  } catch {
    if (mine === reqId) runId.value = null
  }
}

function hrefFor(f: AdviceFinding): string | null {
  if (f.where === 'run_detail') return runId.value ? `/runs/${runId.value}` : null
  const id = props.anchors?.[f.where]
  // A control that isn't on the page (e.g. the Key column hidden when no source takes a key)
  // gets the text hint instead of a dead link.
  return id && document.getElementById(id) ? `#${id}` : null
}

async function go(href: string | null, ev: MouseEvent) {
  if (!href || ev.metaKey || ev.ctrlKey || ev.shiftKey) return // a new tab keeps the default
  ev.preventDefault()
  navigating = true // focus goes to the target, not back to the opener
  emit('close')
  if (href.startsWith('/')) {
    if (router) void router.push(href)
    else window.location.assign(href)
    return
  }
  await nextTick()
  const el = document.getElementById(href.slice(1))
  if (!el) return
  if (el instanceof HTMLDetailsElement) el.open = true
  el.scrollIntoView?.({ block: 'center' })
  const focusable = el instanceof HTMLDetailsElement ? el.querySelector<HTMLElement>('summary') : el
  if (focusable && !focusable.matches('input, select, textarea, button, a, summary')) focusable.setAttribute('tabindex', '-1')
  focusable?.focus()
}

const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
function onKey(e: KeyboardEvent) {
  if (e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); emit('close'); return }
  if (e.key !== 'Tab' || !dialog.value) return
  const items = Array.from(dialog.value.querySelectorAll<HTMLElement>(FOCUSABLE))
  if (!items.length) return
  const active = document.activeElement as HTMLElement | null
  if (e.shiftKey && (active === items[0] || !dialog.value.contains(active))) { e.preventDefault(); items[items.length - 1].focus() }
  else if (!e.shiftKey && (active === items[items.length - 1] || !dialog.value.contains(active))) { e.preventDefault(); items[0].focus() }
}

let wasOpen = false
let navigating = false
function restoreFocus() {
  const target = opener && opener.isConnected ? opener : document.querySelector<HTMLElement>('main')
  if (!navigating) target?.focus()
  navigating = false
  opener = null
}
watch(() => props.open, async (o) => {
  if (o) {
    wasOpen = true
    opener = document.activeElement as HTMLElement | null
    document.addEventListener('keydown', onKey, true)
    runId.value = undefined
    void ask()
    await nextTick()
    closeBtn.value?.focus()
  } else if (wasOpen) {
    wasOpen = false
    reqId++ // a late answer after close is ignored
    stopTimer()
    loading.value = false
    document.removeEventListener('keydown', onKey, true)
    restoreFocus()
  }
}, { immediate: true })
onBeforeUnmount(() => {
  stopTimer()
  document.removeEventListener('keydown', onKey, true)
  // The cards unmount the dialog (v-if) instead of setting open=false: hand focus back here.
  if (wasOpen) {
    wasOpen = false
    restoreFocus()
  }
})
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="overlay" @click.self="emit('close')">
      <div ref="dialog" class="dialog" role="dialog" aria-modal="true" aria-labelledby="adv-title" :aria-busy="loading ? 'true' : 'false'">
        <div class="top">
          <h2 id="adv-title">Ask Claude: {{ sourceName }}</h2>
          <button ref="closeBtn" type="button" class="btn secondary sm" data-test="advice-close" @click="emit('close')">Close</button>
        </div>

        <p v-if="loading" class="muted state" role="status" data-test="advice-loading">
          <span class="spinner" aria-hidden="true" /> Claude is reviewing this source’s settings and recent runs. This can take up to a minute.
        </p>

        <div v-else-if="error" class="err" role="alert" data-test="advice-error">
          <p class="error-text">{{ error.detail }}</p>
          <p v-if="notReady" class="small"><a href="#claude" data-test="advice-card-link" @click="go('#claude', $event)">Open the Claude assistant card</a></p>
          <button v-if="canRetry" type="button" class="btn secondary" data-test="advice-retry" :disabled="wait > 0" @click="ask">
            {{ wait > 0 ? `Try again in ${wait} s` : 'Try again' }}
          </button>
        </div>

        <template v-else-if="advice">
          <p class="summary" data-test="advice-summary">{{ advice.summary }}</p>
          <p v-if="!findings.length" class="muted" data-test="advice-empty">No findings: nothing to change.</p>
          <ul v-else class="findings">
            <li v-for="(f, i) in findings" :key="i" class="finding" :data-test="`finding-${i}`">
              <span class="sev" :class="`tone-${sev(f.severity).tone}`"><span aria-hidden="true">{{ sev(f.severity).mark }}</span> {{ sev(f.severity).label }}</span>
              <div class="body">
                <p class="what">{{ f.finding }}</p>
                <p v-if="f.action" class="small"><span class="muted">Suggested:</span> {{ f.action }}</p>
                <p v-if="whereInfo(f.where)" class="small">
                  <a v-if="hrefFor(f)" :href="hrefFor(f)!" :data-test="`where-${f.where}`" @click="go(hrefFor(f), $event)">{{ whereInfo(f.where)!.link }}</a>
                  <span v-else class="muted" :data-test="`where-hint-${f.where}`">Where: {{ whereInfo(f.where)!.hint }}</span>
                </p>
              </div>
            </li>
          </ul>
          <p class="muted small foot">Suggestions only: nothing is changed until you change it. {{ advice.model }} · {{ usd(advice.cost_usd) }}</p>
        </template>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.overlay { position: fixed; inset: 0; background: var(--overlay); display: flex; align-items: center; justify-content: center; padding: 16px; z-index: 50; }
.dialog { background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: var(--radius); padding: 20px; width: min(640px, 100%); max-height: 100%; overflow: auto; display: flex; flex-direction: column; gap: 12px; }
.top { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
.top h2 { overflow-wrap: anywhere; }
.sm { min-height: 32px; padding: 0 10px; flex: none; }
.state { display: flex; gap: 8px; align-items: center; padding: 16px 0; }
.spinner { width: 14px; height: 14px; flex: none; border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%; animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.err { display: flex; flex-direction: column; gap: 8px; align-items: flex-start; border: 1px solid var(--status-fail); border-radius: var(--radius); padding: 10px 12px; background: var(--surface-2); }
.summary { white-space: pre-line; }
.findings { list-style: none; margin: 0; padding: 0; border: 1px solid var(--border); border-radius: var(--radius); }
.finding { display: flex; gap: 8px 12px; padding: 10px 12px; border-bottom: 1px solid var(--border); flex-wrap: wrap; }
.finding:last-child { border-bottom: 0; }
.body { display: flex; flex-direction: column; gap: 4px; flex: 1 1 16rem; min-width: 0; overflow-wrap: anywhere; }
.sev { display: inline-flex; gap: 5px; align-self: flex-start; font-size: 0.8125rem; font-weight: 600; border: 1px solid currentColor; border-radius: 999px; padding: 0 8px; white-space: nowrap; }
.tone-fail { color: var(--status-fail); }
.tone-warn { color: var(--status-warn); }
.tone-muted { color: var(--text-muted); }
.small { font-size: 0.8125rem; }
.foot { margin-top: 4px; }
</style>
