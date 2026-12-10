import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const apiGet = vi.fn()
const apiSend = vi.fn()
const apiUpload = vi.fn()
vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    apiGet: (...a: unknown[]) => apiGet(...a),
    apiSend: (...a: unknown[]) => apiSend(...a),
    apiUpload: (...a: unknown[]) => apiUpload(...a),
  }
})
import { ApiError } from '../api/client'
import AssistPanel from '../pages/settings/AssistPanel.vue'
import { assistant } from '../composables/useAssistant'
import { toasts } from '../composables/useToast'

const STORE_KEY = 'kpi-monitor.assist.batch'
const READY = {
  ready: true, reason: null, credential_id: 1, key_name: 'Anthropic', model: 'claude-opus-5-5',
  models: ['claude-opus-5-5'], web_search: true, monthly_cap_usd: 20, month_spend_usd: 0,
  month_input_tokens: 0, month_output_tokens: 0, web_search_unavailable_at: null,
}

const row = (id: number, over: Record<string, unknown> = {}) => ({
  id, batch_id: 7, position: id, kpi_name: `KPI ${id}`, source_name: 'IMF', notes: null, status: 'ready',
  proposal: { kind: 'builtin', source_slug: 'fred', series_id: 'CPIAUCSL', kpi_name: `KPI ${id}`, confidence: 'high', needs_key: false, needs_licence: false, notes: '', alternatives: [] },
  test: { kind: 'builtin', ok: true, name: 'Consumer Price Index', latest_period: '2026-10', latest_value: '321.5', fetched: true, source_name: 'FRED', attention: [] },
  advice: 'Monthly CPI from FRED.', confidence: 'high', error: null, cost_usd: 0.1, kpi_name_to_save: null, added_at: null,
  addable: true, not_addable_reason: null, ...over,
})
const batch = (over: Record<string, unknown> = {}, rows = [row(1)]) => ({
  id: 7, status: 'done', error: null, created_at: null, started_at: null, finished_at: null,
  estimate_usd: 0.3, budget_usd: 0.6, cost_usd: 0.12, input_tokens: 0, output_tokens: 0, search_requests: 0,
  total: rows.length, counts: { ready: rows.length }, added: 0, rows, ...over,
})

beforeEach(() => {
  apiGet.mockReset(); apiSend.mockReset(); apiUpload.mockReset()
  toasts.value = []
  assistant.value = { ...READY }
  localStorage.clear()
  document.body.innerHTML = ''
})
afterEach(() => vi.useRealTimers())

const parseResult = {
  rows: [{ kpi_name: 'Inflation rate', source_name: 'IMF', notes: null }, { kpi_name: 'GDP, current prices', source_name: 'IMF', notes: null }],
  invalid: [{ line: 3, reason: "no source: write 'KPI, Source'" }],
  merged_duplicates: 1,
}

describe('AssistPanel bulk', () => {
  it('preview then Start calls POST /batches then /start, and shows the results', async () => {
    apiSend.mockImplementation(async (method: string, path: string) => {
      if (path === '/api/assist/parse') return parseResult
      if (path === '/api/assist/batches') return { id: 7, rows: 2, estimate_usd: 0.3, minutes: 2 }
      if (path === '/api/assist/batches/7/start') return { ...batch({ status: 'queued' }), rows: undefined }
      throw new Error(`unexpected ${method} ${path}`)
    })
    apiGet.mockResolvedValue(batch())
    const w = mount(AssistPanel, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=tab-many]').trigger('click')
    await w.get('[data-test=paste]').setValue('Inflation rate, IMF\nGDP, current prices, IMF\nnonsense')
    await w.get('[data-test=preview]').trigger('click')
    await flushPromises()

    expect(apiSend).toHaveBeenNthCalledWith(1, 'POST', '/api/assist/parse', { text: 'Inflation rate, IMF\nGDP, current prices, IMF\nnonsense' })
    expect(apiSend).toHaveBeenNthCalledWith(2, 'POST', '/api/assist/batches', { rows: parseResult.rows })
    const prev = w.get('[data-test=parse-preview]').text()
    expect(prev).toContain('2 rows')
    expect(prev).toContain('1 invalid')
    expect(prev).toContain('merged duplicates: 1')
    expect(w.get('[data-test=invalid-lines]').text()).toContain("Line 3: no source: write 'KPI, Source'")
    expect(w.get('[data-test=estimate]').text()).toContain('2 rows · about $0.30 · about 2 min')
    expect(apiSend).toHaveBeenCalledTimes(2) // nothing started yet

    await w.get('[data-test=start]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenNthCalledWith(3, 'POST', '/api/assist/batches/7/start')
    expect(apiGet).toHaveBeenCalledWith('/api/assist/batches/7')
    expect(localStorage.getItem(STORE_KEY)).toBe('7')
    expect(w.get('[data-test=results]').text()).toContain('KPI 1')
    expect(w.get('[data-test=results]').text()).toContain('CPIAUCSL')
    expect(w.get('[data-test=results]').text()).toContain('OK · 2026-10: 321.5')
    w.unmount()
  })

  it('editing the pasted text drops the stale preview', async () => {
    apiSend.mockImplementation(async (_m: string, path: string) =>
      path === '/api/assist/parse' ? parseResult : { id: 7, rows: 2, estimate_usd: 0.3, minutes: 2 })
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=tab-many]').trigger('click')
    await w.get('[data-test=paste]').setValue('a, b')
    await w.get('[data-test=preview]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test=estimate]').exists()).toBe(true)
    await w.get('[data-test=paste]').setValue('a, b\nc, d')
    expect(w.find('[data-test=parse-preview]').exists()).toBe(false)
  })

  it('uploads a file to /parse and explains a too-large file', async () => {
    apiUpload.mockRejectedValue(new ApiError(413, 'file too large (max 2 MB)'))
    const w = mount(AssistPanel, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=tab-many]').trigger('click')
    const input = w.get('[data-test=file]').element as HTMLInputElement
    Object.defineProperty(input, 'files', { value: [new File(['x'], 'kpis.xlsx')] })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    expect(apiUpload).toHaveBeenCalledWith('/api/assist/parse', expect.any(FormData))
    expect(w.get('[data-test=input-error]').text()).toContain('file too large (max 2 MB)')
    w.unmount()
  })

  it('shows a 413 on pasted text as the server words it', async () => {
    apiSend.mockRejectedValue(new ApiError(413, 'request too large'))
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=tab-many]').trigger('click')
    await w.get('[data-test=paste]').setValue('a, b')
    await w.get('[data-test=preview]').trigger('click')
    await flushPromises()
    expect(w.get('[data-test=input-error]').text()).toBe('request too large')
  })

  it('shows a 402 at Start with a pointer to the Claude card', async () => {
    apiSend.mockImplementation(async (_m: string, path: string) => {
      if (path === '/api/assist/parse') return parseResult
      if (path === '/api/assist/batches') return { id: 7, rows: 2, estimate_usd: 0.3, minutes: 2 }
      throw new ApiError(402, 'monthly Claude cap reached')
    })
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=tab-many]').trigger('click')
    await w.get('[data-test=paste]').setValue('a, b')
    await w.get('[data-test=preview]').trigger('click')
    await flushPromises()
    await w.get('[data-test=start]').trigger('click')
    await flushPromises()
    const err = w.get('[data-test=input-error]')
    expect(err.text()).toContain('monthly Claude cap reached')
    expect(err.get('a').attributes('href')).toBe('#claude')
    expect(w.find('[data-test=results]').exists()).toBe(false)
  })
})

describe('AssistPanel single', () => {
  it('Find posts one row, then starts it', async () => {
    apiSend.mockImplementation(async (_m: string, path: string) =>
      path === '/api/assist/batches' ? { id: 9, rows: 1, estimate_usd: 0.15, minutes: 1 } : { ...batch({ id: 9, status: 'queued' }) })
    apiGet.mockResolvedValue(batch({ id: 9 }))
    const w = mount(AssistPanel)
    await flushPromises()
    expect(w.get('[data-test=find]').attributes('disabled')).toBeDefined()
    await w.get('#ap-kpi').setValue(' Inflation rate ')
    await w.get('#ap-source').setValue('IMF')
    await w.get('#ap-notes').setValue('Germany')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(apiSend).toHaveBeenNthCalledWith(1, 'POST', '/api/assist/batches', { rows: [{ kpi_name: 'Inflation rate', source_name: 'IMF', notes: 'Germany' }] })
    expect(apiSend).toHaveBeenNthCalledWith(2, 'POST', '/api/assist/batches/9/start')
    expect(localStorage.getItem(STORE_KEY)).toBe('9')
  })

  it('is disabled with a pointer to the Claude card when the assistant is not ready', async () => {
    assistant.value = { ...READY, ready: false, reason: 'no_key', credential_id: null }
    const w = mount(AssistPanel)
    await flushPromises()
    const note = w.get('[data-test=assist-not-ready]')
    expect(note.text()).toContain('No Claude key chosen yet.')
    expect(note.get('a').attributes('href')).toBe('#claude')
    expect((w.get('#ap-kpi').element as HTMLInputElement).closest('fieldset')!.disabled).toBe(true)
  })
})

describe('AssistPanel results', () => {
  it('polls every 3 s while running and stops when the batch is done', async () => {
    vi.useFakeTimers()
    localStorage.setItem(STORE_KEY, '7')
    apiGet
      .mockResolvedValueOnce(batch({ status: 'running', counts: { checking: 1 } }, [row(1, { status: 'checking', proposal: null, test: null, addable: false, not_addable_reason: 'not addable' })]))
      .mockResolvedValueOnce(batch({ status: 'running', counts: { checking: 1 } }, [row(1, { status: 'checking', proposal: null, test: null, addable: false, not_addable_reason: 'not addable' })]))
      .mockResolvedValue(batch())
    const w = mount(AssistPanel)
    await flushPromises()
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(w.get('[data-test=results]').text()).toContain('Checking')
    await vi.advanceTimersByTimeAsync(3000)
    expect(apiGet).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(3000)
    expect(apiGet).toHaveBeenCalledTimes(3)
    expect(w.get('[data-test=batch-status]').text()).toContain('Finished')
    await vi.advanceTimersByTimeAsync(10000)
    expect(apiGet).toHaveBeenCalledTimes(3) // done: no more polling
    w.unmount()
  })

  it('stops polling when unmounted', async () => {
    vi.useFakeTimers()
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(batch({ status: 'queued', counts: { queued: 1 } }, [row(1, { status: 'queued', addable: false })]))
    const w = mount(AssistPanel)
    await flushPromises()
    w.unmount()
    await vi.advanceTimersByTimeAsync(10000)
    expect(apiGet).toHaveBeenCalledTimes(1)
  })

  it('forgets a remembered batch that no longer exists', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockRejectedValue(new ApiError(404, 'batch not found'))
    const w = mount(AssistPanel)
    await flushPromises()
    expect(localStorage.getItem(STORE_KEY)).toBeNull()
    expect(w.find('[data-test=results]').exists()).toBe(false)
  })

  it('still works when storage is blocked', async () => {
    const get = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked') })
    const w = mount(AssistPanel)
    await flushPromises()
    expect(w.find('#assist').exists()).toBe(true)
    expect(apiGet).not.toHaveBeenCalledWith(expect.stringContaining('/api/assist/batches'))
    get.mockRestore()
  })

  const mixed = () => batch({ counts: { ready: 2, covered: 1, attention: 1, error: 1 }, added: 1 }, [
    row(1),
    row(2, { status: 'covered', proposal: { kind: 'covered', source_slug: 'wdi', indicator: 'NY.GDP.MKTP.CD' }, test: { kind: 'covered', source_name: 'World Bank WDI', source_enabled: false, covered: [{ code: 'NY.GDP.MKTP.CD', name: 'GDP', unit: null }] }, addable: false, not_addable_reason: 'not addable' }),
    row(3, { added_at: '2026-12-09T10:00:00Z', addable: false, not_addable_reason: 'already added' }),
    row(4, { status: 'attention', proposal: { kind: 'custom', url: 'https://example.org/data', page_kind: 'page', selector: '#cpi' }, test: { kind: 'custom', status: 'error', error: 'HTTPStatusError 404', attention: ['low confidence'] }, addable: false, not_addable_reason: 'the test failed: edit and re-test' }),
    row(5, { status: 'error', proposal: null, test: null, error: 'Claude unavailable, try again', addable: false, not_addable_reason: 'not addable' }),
  ])

  it('enables checkboxes only for addable rows and shows why the others cannot be added', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(mixed())
    const w = mount(AssistPanel)
    await flushPromises()
    const disabled = (id: number) => (w.get(`[data-test=check-${id}]`).element as HTMLInputElement).disabled
    expect(disabled(1)).toBe(false)
    expect(disabled(2)).toBe(true) // covered
    expect(disabled(3)).toBe(true) // already added
    expect(disabled(4)).toBe(true) // test failed
    expect(disabled(5)).toBe(true)
    expect(w.get('[data-test=row-2]').text()).toContain('Already tracked once World Bank WDI is enabled')
    expect(w.get('[data-test=row-3]').text()).toContain('Added')
    expect(w.get('[data-test=reason-4]').text()).toBe('the test failed: edit and re-test')
    expect(w.get('[data-test=row-4]').text()).toContain('Low confidence')
    expect(w.get('[data-test=row-4]').text()).toContain('HTTPStatusError 404')
    expect(w.get('[data-test=row-error-5]').text()).toBe('Claude unavailable, try again')
    expect(w.find('[data-test=retry-5]').exists()).toBe(true)
    expect(w.find('[data-test=retry-1]').exists()).toBe(false)
    expect(w.find('[data-test=edit-row-3]').exists()).toBe(false) // added rows can't be edited
    // select all picks only the addable rows
    await w.get('[data-test=select-all]').setValue(true)
    expect(w.get('[data-test=add-selected]').text()).toBe('Add selected (1)')
  })

  it('Add selected posts the ids and shows the skipped reasons', async () => {
    localStorage.setItem(STORE_KEY, '7')
    const rows = [row(1), row(2, { kpi_name: 'Clash' })]
    apiGet.mockResolvedValue(batch({}, rows))
    apiSend.mockResolvedValue({ added: [1], skipped: [{ id: 2, reason: 'a KPI with this name already exists in this source' }] })
    const w = mount(AssistPanel)
    await flushPromises()
    expect(w.get('[data-test=add-selected]').attributes('disabled')).toBeDefined()
    await w.get('[data-test=check-1]').setValue(true)
    await w.get('[data-test=check-2]').setValue(true)
    await w.get('[data-test=add-selected]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/assist/batches/7/add', { row_ids: [1, 2] })
    const res = w.get('[data-test=add-result]').text()
    expect(res).toContain('Added 1.')
    expect(w.get('[data-test=add-skipped]').text()).toContain('Clash: a KPI with this name already exists in this source')
    expect(w.emitted('added')).toBeTruthy()
    expect(apiGet).toHaveBeenCalledTimes(2) // refetched after adding
  })

  it('Edit sends only the proposal fields PATCH accepts and shows the re-tested row', async () => {
    localStorage.setItem(STORE_KEY, '7')
    const r = row(4, {
      status: 'attention',
      proposal: { kind: 'custom', url: 'https://example.org/old', page_kind: 'page', selector: null, kpi_name: 'KPI 4', confidence: 'low', needs_key: false, needs_licence: false, notes: 'secondary', alternatives: [{ kind: 'custom', url: 'https://x.example', extra: 1 }], tested_url: 'https://example.org/old' },
      test: { kind: 'custom', status: 'error', error: 'HTTPStatusError 404' }, addable: false, not_addable_reason: 'the test failed: edit and re-test',
    })
    apiGet.mockImplementation(async (path: string) => (path === '/api/sources' ? [] : batch({}, [r])))
    apiSend.mockResolvedValue({ ...r, status: 'ready', test: { kind: 'custom', status: 'ok', text_preview: 'CPI 3.1%' }, addable: true, not_addable_reason: null, proposal: { ...r.proposal, url: 'https://example.org/new' } })
    const w = mount(AssistPanel, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=edit-row-4]').trigger('click')
    await flushPromises()
    await w.get('#ap-eu-4').setValue('https://example.org/new')
    await w.get('#ap-esel-4').setValue('#cpi')
    await w.get('#ap-edit-4').trigger('submit')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/assist/rows/4', {
      proposal: {
        kind: 'custom', url: 'https://example.org/new', page_kind: 'page', selector: '#cpi', kpi_name: 'KPI 4',
        confidence: 'low', needs_key: false, needs_licence: false, notes: 'secondary',
        source_slug: null, series_id: null, indicator: null,
        alternatives: [{ kind: 'custom', url: 'https://x.example' }],
      },
    })
    expect(w.find('#ap-edit-4').exists()).toBe(false)
    expect(w.get('[data-test=row-4]').text()).toContain('OK · CPI 3.1%')
    expect((w.get('[data-test=check-4]').element as HTMLInputElement).disabled).toBe(false)
    w.unmount()
  })

  it('Edit shows a refused re-test inline', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockImplementation(async (path: string) => (path === '/api/sources'
      ? [{ slug: 'fred', name: 'FRED', access: 'api', supports_series: true }, { slug: 'wdi', name: 'WDI', access: 'api', supports_series: false }]
      : batch({}, [row(1)])))
    apiSend.mockRejectedValue(new ApiError(409, 'this row is being checked; try again when it finishes'))
    const w = mount(AssistPanel, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=edit-row-1]').trigger('click')
    await flushPromises()
    expect(w.findAll('#ap-es-1 option').map((o) => o.text())).toEqual(['Choose…', 'FRED'])
    await w.get('#ap-ei-1').setValue('UNRATE')
    await w.get('#ap-edit-1').trigger('submit')
    await flushPromises()
    expect(apiSend.mock.calls[0][2].proposal).toMatchObject({ kind: 'builtin', source_slug: 'fred', series_id: 'UNRATE', url: null })
    expect(w.get('[data-test=edit-error-1]').text()).toBe('this row is being checked; try again when it finishes')
    w.unmount()
  })

  it('Retry re-queues an error row and resumes polling', async () => {
    vi.useFakeTimers()
    localStorage.setItem(STORE_KEY, '7')
    const err = row(5, { status: 'error', proposal: null, test: null, error: 'Claude unavailable, try again', addable: false })
    apiGet
      .mockResolvedValueOnce(batch({ status: 'done' }, [err]))
      .mockResolvedValueOnce(batch({ status: 'queued', counts: { queued: 1 } }, [{ ...err, status: 'queued', error: null }]))
      .mockResolvedValue(batch({}, [row(5)]))
    apiSend.mockResolvedValue({ ...err, status: 'queued', error: null })
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=retry-5]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/assist/rows/5/retry')
    expect(apiGet).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(3000)
    expect(apiGet).toHaveBeenCalledTimes(3)
    expect(w.get('[data-test=row-5]').text()).toContain('Ready')
    w.unmount()
  })

  it('shows a retry refusal on the row', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(batch({}, [row(5, { status: 'error', error: 'Claude key rejected', addable: false })]))
    apiSend.mockRejectedValue(new ApiError(402, 'monthly Claude cap reached'))
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=retry-5]').trigger('click')
    await flushPromises()
    expect(w.get('[data-test=row-5]').text()).toContain('monthly Claude cap reached')
  })

  it('shows why a batch stopped and the rows left unchecked', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(batch({ status: 'stopped', error: 'batch budget reached' }, [
      row(1), row(2, { status: 'skipped_budget', proposal: null, test: null, error: 'Not checked (budget)', addable: false }),
    ]))
    const w = mount(AssistPanel)
    await flushPromises()
    expect(w.get('[data-test=batch-stop]').text()).toContain('batch budget reached')
    expect(w.get('[data-test=batch-status]').text()).toContain('Stopped')
    expect(w.get('[data-test=row-2]').text()).toContain('Not checked (budget)')
    expect(w.find('[data-test=retry-2]').exists()).toBe(true)
  })

  const custom = (id: number, url: string, over: Record<string, unknown> = {}) => row(id, {
    proposal: { kind: 'custom', url, page_kind: 'api', selector: null, kpi_name: 'CPI, all items' },
    test: { kind: 'custom', status: 'ok', text_preview: 'x', attention: [] }, kpi_name_to_save: 'CPI, all items', ...over,
  })

  it.each([
    ['javascript:alert(document.domain)'],
    ['JaVaScRiPt:alert(1)'],
    ['data:text/html,<script>alert(1)</script>'],
    ['//evil.example/x'],
  ])('never renders a proposed %s link as a live link', async (url) => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(batch({}, [custom(1, url)]))
    const w = mount(AssistPanel)
    await flushPromises()
    expect(w.find('[data-test=row-1] a').exists()).toBe(false)
    expect(w.get('[data-test=link-text-1]').text()).toBe(url)
  })

  it('links an http(s) proposal and says what name it will be saved as', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(batch({}, [custom(1, 'https://example.org/cpi.json'), row(2)]))
    const w = mount(AssistPanel)
    await flushPromises()
    const a = w.get('[data-test=link-1]')
    expect(a.attributes('href')).toBe('https://example.org/cpi.json')
    expect(a.attributes('rel')).toBe('noopener noreferrer')
    expect(a.text()).toBe('example.org/cpi.json')
    expect(w.get('[data-test=save-as-1]').text()).toBe('Will be saved as “CPI, all items” in IMF')
    expect(w.find('[data-test=save-as-2]').exists()).toBe(false) // built-in rows save a series id
  })

  it('reloads the row after a 409 on Retry', async () => {
    localStorage.setItem(STORE_KEY, '7')
    const err = row(5, { status: 'error', error: 'Claude unavailable, try again', addable: false })
    apiGet.mockResolvedValueOnce(batch({}, [err])).mockResolvedValue(batch({}, [row(5)]))
    apiSend.mockRejectedValue(new ApiError(409, 'this row changed meanwhile; reload and try again'))
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=retry-5]').trigger('click')
    await flushPromises()
    expect(apiGet).toHaveBeenCalledTimes(2)
    expect(w.get('[data-test=row-5]').text()).toContain('this row changed meanwhile; reload and try again')
    expect(w.get('[data-test=row-5]').text()).toContain('Ready')
  })

  it('reloads the row after a 409 on Edit and keeps the message', async () => {
    localStorage.setItem(STORE_KEY, '7')
    let n = 0
    apiGet.mockImplementation(async (path: string) => {
      if (path === '/api/sources') return [{ slug: 'fred', name: 'FRED', access: 'api', supports_series: true }]
      n++
      return batch({}, [row(1, { advice: n > 1 ? 'Changed meanwhile' : 'Monthly CPI from FRED.' })])
    })
    apiSend.mockRejectedValue(new ApiError(409, 'this row changed meanwhile; reload and try again'))
    const w = mount(AssistPanel, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=edit-row-1]').trigger('click')
    await flushPromises()
    await w.get('#ap-edit-1').trigger('submit')
    await flushPromises()
    expect(n).toBe(2)
    expect(w.get('[data-test=row-1]').text()).toContain('Changed meanwhile')
    expect(w.get('[data-test=edit-error-1]').text()).toBe('this row changed meanwhile; reload and try again')
    w.unmount()
  })

  it('closes Edit when a 409 reload shows the row is no longer editable', async () => {
    localStorage.setItem(STORE_KEY, '7')
    let n = 0
    apiGet.mockImplementation(async (path: string) => {
      if (path === '/api/sources') return [{ slug: 'fred', name: 'FRED', access: 'api', supports_series: true }]
      n++
      return batch({}, [n > 1 ? row(1, { status: 'checking', addable: false }) : row(1)])
    })
    apiSend.mockRejectedValue(new ApiError(409, 'this row is being checked; try again when it finishes'))
    const w = mount(AssistPanel, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=edit-row-1]').trigger('click')
    await flushPromises()
    expect(w.find('#ap-edit-1').exists()).toBe(true)
    await w.get('#ap-edit-1').trigger('submit')
    await flushPromises()
    expect(n).toBe(2)
    expect(w.find('#ap-edit-1').exists()).toBe(false)
    expect(w.find('[data-test=edit-row-1]').exists()).toBe(false)
    expect(w.get('[data-test=row-1]').text()).toContain('Checking')
    w.unmount()
  })

  it('backs off to 15 s after 3 failed polls and returns to 3 s after a success', async () => {
    vi.useFakeTimers()
    localStorage.setItem(STORE_KEY, '7')
    const running = batch({ status: 'running', counts: { checking: 1 } }, [row(1, { status: 'checking', addable: false })])
    apiGet
      .mockResolvedValueOnce(running)
      .mockRejectedValueOnce(new ApiError(0, 'Network error'))
      .mockRejectedValueOnce(new ApiError(0, 'Network error'))
      .mockRejectedValueOnce(new ApiError(0, 'Network error'))
      .mockResolvedValue(running)
    const w = mount(AssistPanel)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000 * 3) // three failures, 3 s apart
    expect(apiGet).toHaveBeenCalledTimes(4)
    expect(w.get('[data-test=batch-error]').text()).toContain('Could not refresh')
    await vi.advanceTimersByTimeAsync(14000)
    expect(apiGet).toHaveBeenCalledTimes(4) // backed off
    await vi.advanceTimersByTimeAsync(1000)
    expect(apiGet).toHaveBeenCalledTimes(5)
    expect(w.find('[data-test=batch-error]').exists()).toBe(false)
    await vi.advanceTimersByTimeAsync(3000)
    expect(apiGet).toHaveBeenCalledTimes(6) // back to 3 s
    w.unmount()
  })

  it('Done with this batch forgets it', async () => {
    localStorage.setItem(STORE_KEY, '7')
    apiGet.mockResolvedValue(batch())
    const w = mount(AssistPanel)
    await flushPromises()
    await w.get('[data-test=close-batch]').trigger('click')
    expect(localStorage.getItem(STORE_KEY)).toBeNull()
    expect(w.find('[data-test=results]').exists()).toBe(false)
  })

  it('shows up to 2 of Claude\'s alternatives in the notes cell, linking only http(s) URLs', async () => {
    localStorage.setItem(STORE_KEY, '7')
    const alternatives = [
      { kind: 'custom', url: 'https://stats.example.org/cpi', page_kind: 'page', kpi_name: 'CPI', notes: 'official page' },
      { kind: 'custom', url: 'javascript:alert(1)', page_kind: 'auto', kpi_name: 'CPI', notes: '' },
      { kind: 'builtin', source_slug: 'imf', series_id: 'PCPI', kpi_name: 'CPI', notes: '' },
    ]
    const r1 = row(1, { proposal: { ...row(1).proposal, alternatives } })
    const r2 = row(2, { proposal: { ...row(2).proposal, alternatives: [{ kind: 'builtin', source_slug: 'imf', series_id: 'PCPI', notes: 'IMF IFS' }, { kind: 'none' }] } })
    apiGet.mockResolvedValue(batch({}, [r1, r2, row(3)]))
    const w = mount(AssistPanel)
    await flushPromises()
    const alts = w.get('[data-test=alts-1]')
    expect(alts.findAll('li')).toHaveLength(2)
    const a = w.get('[data-test=alt-link-1-0]')
    expect(a.attributes('href')).toBe('https://stats.example.org/cpi')
    expect(a.attributes('rel')).toBe('noopener noreferrer')
    expect(alts.text()).toContain('official page')
    // not http(s): shown as text, never as a link
    expect(w.find('[data-test=alt-link-1-1]').exists()).toBe(false)
    expect(w.get('[data-test=alt-link-text-1-1]').text()).toBe('javascript:alert(1)')
    expect(alts.findAll('a')).toHaveLength(1)
    // a built-in alternative; 'none' is not listed
    const alts2 = w.get('[data-test=alts-2]')
    expect(alts2.findAll('li')).toHaveLength(1)
    expect(alts2.text()).toContain('imf · PCPI')
    expect(alts2.text()).toContain('IMF IFS')
    expect(w.find('[data-test=alts-3]').exists()).toBe(false)
  })
})
