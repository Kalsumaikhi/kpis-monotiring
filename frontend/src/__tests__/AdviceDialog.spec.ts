import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const apiGet = vi.fn()
const apiSend = vi.fn()
vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    apiGet: (...a: unknown[]) => apiGet(...a),
    apiSend: (...a: unknown[]) => apiSend(...a),
  }
})
import { ApiError } from '../api/client'
import AdviceDialog from '../pages/settings/AdviceDialog.vue'
import BuiltinSources from '../pages/settings/BuiltinSources.vue'
import CustomSources from '../pages/settings/CustomSources.vue'

const advice = (over: Record<string, unknown> = {}) => ({
  slug: 'fred', source_name: 'FRED', summary: 'Two series fail every run.', model: 'claude-opus-5-5', cost_usd: 0.018,
  findings: [
    { severity: 'info', finding: 'Schedule is daily.', action: 'Weekly is enough.', where: 'schedule' },
    { severity: 'problem', finding: 'No key is set.', action: 'Pick your FRED key.', where: 'keys' },
    { severity: 'warning', finding: 'Series XYZ is discontinued.', action: 'Remove it.', where: 'series_editor' },
    { severity: 'warning', finding: 'The last run failed.', action: 'Open it.', where: 'run_detail' },
    { severity: 'info', finding: 'All good otherwise.', action: '', where: 'none' },
  ],
  ...over,
})
const anchors = { keys: 'src-fred-key', series_editor: 'src-fred-series', schedule: 'src-fred-cron', enable_toggle: 'src-fred-enabled', custom_kpi: 'custom-sources' }
const body = () => document.body.textContent ?? ''
const q = (sel: string) => document.body.querySelector(sel) as HTMLElement | null

beforeEach(() => {
  apiGet.mockReset(); apiSend.mockReset()
  document.body.innerHTML = ''
})
afterEach(() => vi.useRealTimers())

/** The page controls the anchors point at (the real cards render them). */
function addTargets(ids = Object.values(anchors)) {
  for (const id of ids) {
    const el = document.createElement('input')
    el.id = id
    document.body.appendChild(el)
  }
}

function open(props: Record<string, unknown> = {}) {
  return mount(AdviceDialog, { props: { open: true, slug: 'fred', sourceName: 'FRED', anchors, lastRunId: 41, ...props }, attachTo: document.body })
}

describe('AdviceDialog', () => {
  it('asks once on open and renders the summary and findings by severity', async () => {
    let resolve: (v: unknown) => void = () => {}
    apiSend.mockReturnValue(new Promise((r) => { resolve = r }))
    const w = open()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/sources/fred/advice')
    expect(q('[data-test=advice-loading]')).not.toBeNull()
    resolve(advice())
    await flushPromises()
    expect(q('[data-test=advice-summary]')!.textContent).toBe('Two series fail every run.')
    const sev = Array.from(document.body.querySelectorAll('.finding .sev')).map((e) => e.textContent!.trim())
    expect(sev).toEqual(['✕ Problem', '! Warning', '! Warning', 'i Info', 'i Info'])
    expect(q('[data-test=finding-0]')!.textContent).toContain('Pick your FRED key.')
    expect(apiSend).toHaveBeenCalledTimes(1)
    w.unmount()
  })

  it('maps each where to a link into the app', async () => {
    apiSend.mockResolvedValue(advice())
    addTargets()
    const w = open()
    await flushPromises()
    expect(q('[data-test=where-keys]')!.getAttribute('href')).toBe('#src-fred-key')
    expect(q('[data-test=where-series_editor]')!.getAttribute('href')).toBe('#src-fred-series')
    expect(q('[data-test=where-schedule]')!.getAttribute('href')).toBe('#src-fred-cron')
    expect(q('[data-test=where-run_detail]')!.getAttribute('href')).toBe('/runs/41')
    expect(document.body.querySelectorAll('[data-test^=where-none]').length).toBe(0)
    w.unmount()
  })

  it('looks up the latest run when it is not known, and hints when there is none', async () => {
    apiSend.mockResolvedValue(advice({ findings: [{ severity: 'warning', finding: 'x', action: 'y', where: 'run_detail' }] }))
    apiGet.mockResolvedValue({ items: [{ id: 99 }], total: 1 })
    const w = open({ lastRunId: undefined })
    await flushPromises()
    expect(apiGet).toHaveBeenCalledWith('/api/runs', { source: 'fred', page_size: 1 })
    expect(q('[data-test=where-run_detail]')!.getAttribute('href')).toBe('/runs/99')
    w.unmount()

    apiGet.mockResolvedValue({ items: [], total: 0 })
    const w2 = open({ lastRunId: undefined })
    await flushPromises()
    expect(q('[data-test=where-hint-run_detail]')!.textContent).toContain('no runs yet')
    w2.unmount()
  })

  it('falls back to a hint when a control has no anchor', async () => {
    apiSend.mockResolvedValue(advice({ findings: [{ severity: 'info', finding: 'x', action: 'y', where: 'enable_toggle' }] }))
    const w = open({ anchors: {} })
    await flushPromises()
    expect(q('[data-test=where-hint-enable_toggle]')!.textContent).toContain('Enabled switch')
    w.unmount()
  })

  it('a where link closes the dialog and focuses that control', async () => {
    apiSend.mockResolvedValue(advice())
    addTargets(['src-fred-cron'])
    const target = document.getElementById('src-fred-cron')
    const w = open()
    await flushPromises()
    q('[data-test=where-schedule]')!.click()
    await flushPromises()
    expect(w.emitted('close')).toBeTruthy()
    await w.setProps({ open: false })
    await flushPromises()
    expect(document.activeElement).toBe(target)
    w.unmount()
  })

  it('gives a hint, not a dead link, when the control is not on the page', async () => {
    apiSend.mockResolvedValue(advice({ findings: [{ severity: 'problem', finding: 'x', action: 'y', where: 'keys' }] }))
    addTargets(['logins']) // the Keys card exists, the source's key select does not
    const w = open()
    await flushPromises()
    expect(q('[data-test=where-keys]')).toBeNull()
    expect(q('[data-test=where-hint-keys]')!.textContent).toContain('Settings → Keys')
    w.unmount()
  })

  it('counts down from the Retry-After header when there is one', async () => {
    vi.useFakeTimers()
    apiSend.mockRejectedValue(new ApiError(429, 'try again in 60 s', null, 3))
    const w = open()
    await flushPromises()
    expect(q('[data-test=advice-retry]')!.textContent).toContain('Try again in 3 s')
    await vi.advanceTimersByTimeAsync(3000)
    expect((q('[data-test=advice-retry]') as HTMLButtonElement).disabled).toBe(false)
    w.unmount()
  })

  it('shows the 429 message and counts down before Try again', async () => {
    vi.useFakeTimers()
    apiSend.mockRejectedValueOnce(new ApiError(429, 'try again in 2 s')).mockResolvedValue(advice())
    const w = open()
    await flushPromises()
    expect(q('[data-test=advice-error]')!.textContent).toContain('try again in 2 s')
    const btn = () => q('[data-test=advice-retry]') as HTMLButtonElement
    expect(btn().disabled).toBe(true)
    expect(btn().textContent).toContain('Try again in 2 s')
    await vi.advanceTimersByTimeAsync(2000)
    expect(btn().disabled).toBe(false)
    btn().click()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledTimes(2)
    expect(q('[data-test=advice-summary]')).not.toBeNull()
    w.unmount()
  })

  it('offers no retry after an unexpected error once Claude answered', async () => {
    apiSend.mockRejectedValue(new ApiError(502, 'unexpected error (KeyError)'))
    const w = open()
    await flushPromises()
    expect(q('[data-test=advice-error]')!.textContent).toContain('unexpected error (KeyError)')
    expect(q('[data-test=advice-retry]')).toBeNull()
    w.unmount()
  })

  it('offers a retry when Claude is unavailable', async () => {
    apiSend.mockRejectedValue(new ApiError(503, 'Claude unavailable, try again'))
    const w = open()
    await flushPromises()
    expect(q('[data-test=advice-retry]')).not.toBeNull()
    w.unmount()
  })

  it.each([
    [422, 'no Claude key chosen: pick one on the Claude assistant card'],
    [402, 'monthly cap reached'],
  ])('shows the %i message with a link to the Claude card', async (status, detail) => {
    apiSend.mockRejectedValue(new ApiError(status, detail))
    const w = open()
    await flushPromises()
    expect(q('[data-test=advice-error]')!.textContent).toContain(detail)
    expect(q('[data-test=advice-card-link]')!.getAttribute('href')).toBe('#claude')
    expect(q('[data-test=advice-retry]')).toBeNull()
    w.unmount()
  })

  it('closes on Escape and ignores a late answer', async () => {
    let resolve: (v: unknown) => void = () => {}
    apiSend.mockReturnValue(new Promise((r) => { resolve = r }))
    const w = open()
    await flushPromises()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(w.emitted('close')).toBeTruthy()
    await w.setProps({ open: false })
    resolve(advice())
    await flushPromises()
    expect(body()).not.toContain('Two series fail every run.')
    w.unmount()
  })

  it('says so when there are no findings', async () => {
    apiSend.mockResolvedValue(advice({ findings: [] }))
    const w = open()
    await flushPromises()
    expect(q('[data-test=advice-empty]')).not.toBeNull()
    w.unmount()
  })
})

describe('Ask Claude buttons', () => {
  it('a built-in source opens the dialog with its anchors and latest run', async () => {
    apiGet.mockImplementation(async (path: string) => (path === '/api/sources'
      ? [{ slug: 'fred', name: 'FRED', access: 'api', enabled: true, cron: '0 3 * * *', credential_supported: true, credential_id: null, supports_series: true, series: ['A'], default_series: ['A'], last_run: { id: 41, status: 'failed', finished_at: null, added: 0, altered: 0, removed: 0 } }]
      : []))
    apiSend.mockResolvedValue(advice())
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    expect(q('#src-fred-cron')).not.toBeNull()
    expect(q('#src-fred-enabled')).not.toBeNull()
    expect(q('#src-fred-key')).not.toBeNull()
    expect(q('#src-fred-series')).not.toBeNull()
    await w.get('[data-test=ask-fred]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/sources/fred/advice')
    expect(q('[data-test=where-keys]')!.getAttribute('href')).toBe('#src-fred-key')
    expect(q('[data-test=where-run_detail]')!.getAttribute('href')).toBe('/runs/41')
    // the series link opens the details and focuses its summary
    q('[data-test=where-series_editor]')!.click()
    await flushPromises()
    expect((q('#src-fred-series') as HTMLDetailsElement).open).toBe(true)
    expect(document.activeElement).toBe(q('[data-test=series-summary-fred]'))
    w.unmount()
  })

  it('a custom source opens the dialog for its slug', async () => {
    apiGet.mockImplementation(async (path: string) => (path === '/api/custom-sources'
      ? [{ slug: 'custom-acme', name: 'Acme', enabled: true, cron: null, targets: [] }]
      : { items: [], total: 0 }))
    apiSend.mockResolvedValue(advice({ slug: 'custom-acme', findings: [{ severity: 'warning', finding: 'x', action: 'y', where: 'custom_kpi' }] }))
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=ask-custom-acme]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/sources/custom-acme/advice')
    expect(q('[data-test=where-custom_kpi]')!.getAttribute('href')).toBe('#custom-src-custom-acme')
    w.unmount()
  })
})

describe('AdviceDialog focus', () => {
  it('returns focus to the Ask Claude button when the card closes it', async () => {
    apiGet.mockImplementation(async (path: string) => (path === '/api/custom-sources'
      ? [{ slug: 'custom-acme', name: 'Acme', enabled: true, cron: null, targets: [] }]
      : { items: [], total: 0 }))
    apiSend.mockResolvedValue(advice({ findings: [] }))
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    const btn = w.get('[data-test=ask-custom-acme]').element as HTMLButtonElement
    btn.focus()
    btn.click()
    await flushPromises()
    expect(document.activeElement).toBe(q('[data-test=advice-close]'))
    q('[data-test=advice-close]')!.click()
    await flushPromises()
    expect(q('[role=dialog]')).toBeNull()
    expect(document.activeElement).toBe(btn)
    w.unmount()
  })
})
