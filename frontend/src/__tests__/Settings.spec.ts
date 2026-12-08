import { beforeEach, describe, expect, it, vi } from 'vitest'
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
import TargetForm from '../pages/settings/TargetForm.vue'
import ImportDialog from '../pages/settings/ImportDialog.vue'
import CustomSources from '../pages/settings/CustomSources.vue'
import BuiltinSources from '../pages/settings/BuiltinSources.vue'
import { toasts } from '../composables/useToast'

beforeEach(() => {
  apiGet.mockReset(); apiSend.mockReset(); apiUpload.mockReset(); toasts.value = []
  document.body.innerHTML = ''
})

const target = (over: Record<string, unknown> = {}) => ({
  id: 1, kpi_name: 'Pricing page', url: 'https://example.com/pricing', kind: 'auto', selector: null,
  use_browser: false, enabled: true, last_status: 'ok', last_checked_at: '2026-11-20T10:00:00Z', last_error: null, noisy: false, ...over,
})
const custom = (targets = [target()]) => [{ slug: 'custom-acme', name: 'Acme', enabled: true, cron: '0 3 * * *', targets }]

describe('TargetForm', () => {
  it('form disables save until valid', async () => {
    const w = mount(TargetForm, { props: { sourceNames: ['Acme'] } })
    const save = () => w.get('button[type=submit]')
    expect(save().attributes('disabled')).toBeDefined()
    await w.get('#tf-source').setValue('Acme')
    await w.get('#tf-kpi').setValue('Pricing')
    expect(save().attributes('disabled')).toBeDefined()
    await w.get('#tf-url').setValue('ftp://nope')
    expect(save().attributes('disabled')).toBeDefined()
    await w.get('#tf-url').setValue('https://example.com/p')
    expect(save().attributes('disabled')).toBeUndefined()
  })

  it('test link shows text preview', async () => {
    apiSend.mockResolvedValue({ status: 'ok', kind: 'page', text_preview: 'Plans <b>from</b> 10 EUR' })
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-url').setValue('https://example.com/p')
    await w.get('[data-test=test-link]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/watch-targets/test', expect.objectContaining({ url: 'https://example.com/p' }))
    const pre = w.get('pre')
    expect(pre.text()).toBe('Plans <b>from</b> 10 EUR')
    expect(pre.find('b').exists()).toBe(false)
  })

  it('test link explains a blocked destination', async () => {
    apiSend.mockResolvedValue({ status: 'blocked', kind: 'page', error: 'destination not allowed' })
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-url').setValue('http://10.0.0.1/')
    await w.get('[data-test=test-link]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain("Internal addresses aren't allowed")
  })

  it('test link says the key was rejected, not "Looks good"', async () => {
    apiSend.mockResolvedValue({ status: 'key_rejected', kind: 'page', error: 'key rejected (HTTP 403)' })
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-url').setValue('https://example.com/p')
    await w.get('[data-test=test-link]').trigger('click')
    await flushPromises()
    const box = w.get('[data-test=test-result]').text()
    expect(box).toContain('The site rejected this key (HTTP 403). Check the key or replace its secret.')
    expect(box).not.toContain('Looks good')
  })

  it('test link treats any status other than ok as a failure', async () => {
    apiSend.mockResolvedValue({ status: 'something_new', kind: 'page', error: 'odd' })
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-url').setValue('https://example.com/p')
    await w.get('[data-test=test-link]').trigger('click')
    await flushPromises()
    const box = w.get('[data-test=test-result]').text()
    expect(box).toContain('Could not read this link.')
    expect(box).not.toContain('Looks good')
  })

  it('shows 409 inline on save', async () => {
    apiSend.mockRejectedValue(new ApiError(409, 'a KPI with this link already exists'))
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-source').setValue('Acme')
    await w.get('#tf-kpi').setValue('Pricing')
    await w.get('#tf-url').setValue('https://example.com/p')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('already exists')
  })
})

describe('ImportDialog', () => {
  const rows = [
    { row: 2, source_name: 'Acme', kpi_name: 'A', url: 'https://a.example', status: 'new_source' },
    { row: 3, source_name: 'Acme', kpi_name: 'B', url: 'https://b.example', status: 'duplicate' },
    { row: 4, source_name: 'Acme', kpi_name: 'C', url: 'ftp://c', status: 'invalid', error: 'link must start with http(s)' },
  ]
  it('import preview shows statuses and imports valid count', async () => {
    apiUpload.mockResolvedValue({ token: 'tok123', rows })
    apiSend.mockResolvedValue({ created_sources: 1, created_targets: 1, skipped: 1 })
    const w = mount(ImportDialog, { props: { open: true }, attachTo: document.body })
    const input = document.body.querySelector('input[type=file]') as HTMLInputElement
    Object.defineProperty(input, 'files', { value: [new File(['x'], 'k.csv', { type: 'text/csv' })] })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    const body = document.body.textContent ?? ''
    expect(body).toContain('New source')
    expect(body).toContain('skipped')
    expect(body).toContain('link must start with http(s)')
    const btn = Array.from(document.body.querySelectorAll('button')).find((b) => /^Import \d+ KPIs$/.test(b.textContent!.trim()))!
    expect(btn.textContent!.trim()).toBe('Import 1 KPIs')
    btn.click()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/watch-targets/import/confirm', { token: 'tok123' })
    expect(w.emitted('imported')).toBeTruthy()
    w.unmount()
  })

  it('after import, lists rows skipped because something changed since the preview', async () => {
    apiUpload.mockResolvedValue({ token: 'tok9', rows: [rows[0]] })
    apiSend.mockResolvedValue({
      created_sources: 0, created_targets: 0, skipped: 1,
      skipped_rows: [{ row: 2, source_name: 'Acme', kpi_name: 'A', reason: 'a KPI with this name already exists in this source' }],
    })
    const w = mount(ImportDialog, { props: { open: true }, attachTo: document.body })
    const input = document.body.querySelector('input[type=file]') as HTMLInputElement
    Object.defineProperty(input, 'files', { value: [new File(['x'], 'k.csv')] })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    ;(Array.from(document.body.querySelectorAll('button')).find((b) => /^Import 1 KPIs$/.test(b.textContent!.trim())) as HTMLElement).click()
    await flushPromises()
    const item = document.body.querySelector('[data-test=skipped-rows] li')
    expect(item?.textContent).toContain('Row 2')
    expect(item?.textContent).toContain('A')
    expect(item?.textContent).toContain('a KPI with this name already exists in this source')
    w.unmount()
  })

  it('shows expired message on 410', async () => {
    apiUpload.mockResolvedValue({ token: 't', rows: [rows[0]] })
    apiSend.mockRejectedValue(new ApiError(410, 'import preview expired'))
    const w = mount(ImportDialog, { props: { open: true }, attachTo: document.body })
    const input = document.body.querySelector('input[type=file]') as HTMLInputElement
    Object.defineProperty(input, 'files', { value: [new File(['x'], 'k.csv')] })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    ;(Array.from(document.body.querySelectorAll('button')).find((b) => /^Import 1 KPIs$/.test(b.textContent!.trim())) as HTMLElement).click()
    await flushPromises()
    expect(document.body.textContent).toContain('Preview expired — upload again')
    w.unmount()
  })

  it('template download has header', async () => {
    let blob: Blob | null = null
    const create = vi.fn((b: Blob) => { blob = b; return 'blob:fake' })
    ;(URL as unknown as Record<string, unknown>).createObjectURL = create
    ;(URL as unknown as Record<string, unknown>).revokeObjectURL = vi.fn()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const w = mount(ImportDialog, { props: { open: true }, attachTo: document.body })
    ;(document.body.querySelector('[data-test=template]') as HTMLElement).click()
    expect(create).toHaveBeenCalled()
    expect(click).toHaveBeenCalled()
    const text = await new Promise<string>((res) => {
      const r = new FileReader()
      r.onload = () => res(String(r.result))
      r.readAsText(blob!)
    })
    expect(text.split(/\r?\n/)[0]).toBe('Source name,KPI name,Link,Key name')
    click.mockRestore()
    w.unmount()
  })
})

describe('CustomSources', () => {
  it('delete asks confirmation with no-alert text', async () => {
    apiGet.mockResolvedValue(custom())
    apiSend.mockResolvedValue(null)
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=delete-1]').trigger('click')
    expect(document.body.textContent).toContain("Deleting removes this KPI's history. No alert is sent.")
    expect(apiSend).not.toHaveBeenCalled()
    const confirm = Array.from(document.body.querySelectorAll('.dialog button')).find((b) => b.textContent!.trim() === 'Delete') as HTMLElement
    confirm.click()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('DELETE', '/api/watch-targets/1')
    w.unmount()
  })

  const dialogBtn = (label: string) =>
    Array.from(document.body.querySelectorAll('.dialog button')).find((b) => b.textContent!.trim() === label) as HTMLElement

  it('delete source asks confirmation naming what goes and what stays, then deletes', async () => {
    apiGet.mockResolvedValue(custom())
    apiSend.mockResolvedValue(null)
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=delete-source-custom-acme]').trigger('click')
    expect(document.body.textContent).toContain('Delete Acme? Its KPIs, history and change records are removed. Keys and logins are kept.')
    expect(apiSend).not.toHaveBeenCalled()
    dialogBtn('Delete source').click()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('DELETE', '/api/custom-sources/custom-acme')
    expect(toasts.value.some((t) => t.message.includes('Acme deleted'))).toBe(true)
    expect(apiGet).toHaveBeenCalledTimes(2)
    w.unmount()
  })

  it('after a delete the section is gone and focus lands on Add KPI', async () => {
    apiGet.mockResolvedValueOnce(custom()).mockResolvedValue([])
    apiSend.mockResolvedValue(null)
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    expect(w.find('section[aria-label=Acme]').exists()).toBe(true)
    await w.get('[data-test=delete-source-custom-acme]').trigger('click')
    dialogBtn('Delete source').click()
    await flushPromises()
    expect(w.find('section[aria-label=Acme]').exists()).toBe(false)
    expect(document.activeElement).toBe(w.get('[data-test=add]').element)
    w.unmount()
  })

  it('delete source cancel sends nothing; a 409 is shown inline', async () => {
    apiGet.mockResolvedValue(custom())
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=delete-source-custom-acme]').trigger('click')
    dialogBtn('Cancel').click()
    await flushPromises()
    expect(apiSend).not.toHaveBeenCalled()
    apiSend.mockRejectedValue(new ApiError(409, 'a check is running for this source; try again when it finishes'))
    await w.get('[data-test=delete-source-custom-acme]').trigger('click')
    dialogBtn('Delete source').click()
    await flushPromises()
    expect(w.get('[data-test=source-error-custom-acme]').text()).toContain('a check is running for this source')
    expect(w.find('[data-test=delete-source-custom-acme]').exists()).toBe(true)
    expect((w.get('[data-test=delete-source-custom-acme]').element as HTMLButtonElement).disabled).toBe(false)
    expect(document.activeElement).toBe(w.get('[data-test=delete-source-custom-acme]').element)
    w.unmount()
  })

  it('noisy chip opens edit form with advanced open', async () => {
    apiGet.mockResolvedValue(custom([target({ noisy: true })]))
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=noisy-1]').trigger('click')
    await flushPromises()
    expect(w.find('#tf-selector').isVisible()).toBe(true)
    w.unmount()
  })

  it('disable patches enabled false and shows 409 detail', async () => {
    apiGet.mockResolvedValue(custom())
    apiSend.mockRejectedValue(new ApiError(409, 'source is running, try again'))
    const w = mount(CustomSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=toggle-1]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/watch-targets/1', { enabled: false })
    expect(toasts.value.some((t) => t.message.includes('source is running'))).toBe(true)
    w.unmount()
  })
})

describe('BuiltinSources', () => {
  const src = (slug: string, access: string) => ({ slug, name: slug.toUpperCase(), area: 'x', access, enabled: true, cron: '0 3 * * 1', last_run: null })
  it('lists only non-watch sources and shows Invalid schedule on 422', async () => {
    apiGet.mockResolvedValue([src('wb', 'api'), src('custom-acme', 'watch')])
    apiSend.mockRejectedValue(new ApiError(422, 'invalid cron expression'))
    const w = mount(BuiltinSources)
    await flushPromises()
    expect(w.text()).toContain('WB')
    expect(w.text()).not.toContain('CUSTOM-ACME')
    await w.get('[data-test=cron-wb]').setValue('bad')
    await w.get('[data-test=save-wb]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('Invalid schedule')
  })
  it('run now posts', async () => {
    apiGet.mockResolvedValue([src('wb', 'api')])
    apiSend.mockResolvedValue({ run_id: 5 })
    const w = mount(BuiltinSources)
    await flushPromises()
    await w.get('[data-test=run-wb]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('POST', '/api/sources/wb/run')
  })
  it('Enter in cron field is guarded: unchanged sends nothing, busy sends once', async () => {
    apiGet.mockResolvedValue([src('wb', 'api')])
    let release: (v: unknown) => void = () => {}
    apiSend.mockImplementation(() => new Promise((r) => { release = r }))
    const w = mount(BuiltinSources)
    await flushPromises()
    const input = w.get('[data-test=cron-wb]')
    await input.trigger('keydown', { key: 'Enter' })
    expect(apiSend).not.toHaveBeenCalled()
    await input.setValue('  0 4 * * *  ')
    await input.trigger('keydown', { key: 'Enter' })
    await input.trigger('keydown', { key: 'Enter' })
    expect(apiSend).toHaveBeenCalledTimes(1)
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/sources/wb', { cron: '0 4 * * *' })
    release({ slug: 'wb', enabled: true, cron: '0 4 * * *' })
  })
  const versioned = (over: Record<string, unknown> = {}) => ({
    ...src('ucdp-ged', 'api'), version: '26.1', default_version: '26.1', ...over,
  })
  it('shows the dataset version only for sources that have one, and saves it', async () => {
    apiGet.mockResolvedValue([src('wb', 'api'), versioned()])
    apiSend.mockResolvedValue({ slug: 'ucdp-ged', enabled: false, cron: '23 4 2 * *', version: '27.1' })
    const w = mount(BuiltinSources)
    await flushPromises()
    expect(w.find('[data-test=version-wb]').exists()).toBe(false)
    const input = w.get('[data-test=version-ucdp-ged]')
    expect((input.element as HTMLInputElement).value).toBe('26.1')
    const save = w.get('[data-test=version-save-ucdp-ged]')
    expect(save.attributes('disabled')).toBeDefined()
    expect(w.get('[data-test=version-reset-ucdp-ged]').attributes('disabled')).toBeDefined()
    await input.setValue(' 27.1 ')
    await save.trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/sources/ucdp-ged', { version: '27.1' })
    expect(w.get('[data-test=version-reset-ucdp-ged]').attributes('disabled')).toBeUndefined()
  })
  it('resets the version to the default and shows a 422 inline', async () => {
    apiGet.mockResolvedValue([versioned({ version: '27.1' })])
    apiSend.mockRejectedValueOnce(new ApiError(422, 'the version must look like 26.1'))
    const w = mount(BuiltinSources)
    await flushPromises()
    await w.get('[data-test=version-ucdp-ged]').setValue('27')
    await w.get('[data-test=version-save-ucdp-ged]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('the version must look like 26.1')
    apiSend.mockResolvedValueOnce({ slug: 'ucdp-ged', enabled: false, cron: null, version: '26.1' })
    await w.get('[data-test=version-reset-ucdp-ged]').trigger('click')
    await flushPromises()
    expect(apiSend).toHaveBeenLastCalledWith('PATCH', '/api/sources/ucdp-ged', { version: null })
    expect((w.get('[data-test=version-ucdp-ged]').element as HTMLInputElement).value).toBe('26.1')
  })
  const curated = (over: Record<string, unknown> = {}) => ({
    ...src('fred', 'api'), supports_series: true, series: ['GDP', 'CPI'], default_series: ['GDP', 'UNRATE'], ...over,
  })
  it('shows the series editor only for sources that support it', async () => {
    apiGet.mockResolvedValue([src('wb', 'api'), curated()])
    const w = mount(BuiltinSources)
    await flushPromises()
    expect(w.find('[data-test=series-wb]').exists()).toBe(false)
    const ta = w.get('[data-test=series-fred]')
    expect((ta.element as HTMLTextAreaElement).value).toBe('GDP\nCPI')
    expect(w.text()).toContain('Tracked series')
  })
  const dialogButton = (label: string) =>
    Array.from(document.body.querySelectorAll('.dialog button')).find((b) => b.textContent!.trim() === label) as HTMLElement
  it('saves one id per line, trimmed, without blanks or duplicates', async () => {
    apiGet.mockResolvedValue([curated()])
    apiSend.mockResolvedValue({ slug: 'fred', enabled: true, cron: '0 3 * * 1', credential_id: null, series: ['GDP', 'X'] })
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    const save = w.get('[data-test=series-save-fred]')
    expect(save.attributes('disabled')).toBeDefined()
    await w.get('[data-test=series-fred]').setValue(' GDP \n\nX\nGDP\n')
    expect(save.attributes('disabled')).toBeUndefined()
    await save.trigger('click')
    await flushPromises()
    expect(document.body.textContent).toContain('Remove 1 series (CPI) and delete their stored data?')
    dialogButton('Remove series').click()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/sources/fred', { series: ['GDP', 'X'] })
    expect((w.get('[data-test=series-fred]').element as HTMLTextAreaElement).value).toBe('GDP\nX')
    expect(toasts.value.some((t) => t.message.includes('updated'))).toBe(true)
    expect(document.activeElement).toBe(w.get('[data-test=series-summary-fred]').element)
    w.unmount()
  })
  it('cancelling the removal confirm sends nothing', async () => {
    apiGet.mockResolvedValue([curated({ series: ['A', 'B', 'C', 'D', 'E'] })])
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=series-fred]').setValue('E')
    await w.get('[data-test=series-save-fred]').trigger('click')
    await flushPromises()
    expect(document.body.textContent).toContain('Remove 4 series (A, B, C…) and delete their stored data?')
    dialogButton('Cancel').click()
    await flushPromises()
    expect(apiSend).not.toHaveBeenCalled()
    expect(document.body.querySelector('.dialog')).toBeNull()
    expect((w.get('[data-test=series-fred]').element as HTMLTextAreaElement).value).toBe('E')
    w.unmount()
  })
  it('adding series only saves without a confirm', async () => {
    apiGet.mockResolvedValue([curated()])
    apiSend.mockResolvedValue({ slug: 'fred', enabled: true, cron: '0 3 * * 1', credential_id: null, series: ['GDP', 'CPI', 'NEW'] })
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=series-fred]').setValue('GDP\nCPI\nNEW')
    await w.get('[data-test=series-save-fred]').trigger('click')
    await flushPromises()
    expect(document.body.querySelector('.dialog')).toBeNull()
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/sources/fred', { series: ['GDP', 'CPI', 'NEW'] })
    w.unmount()
  })
  it('the series disclosure stays open after an error is cleared', async () => {
    apiGet.mockResolvedValue([curated()])
    apiSend.mockRejectedValueOnce(new ApiError(422, 'bad id'))
    apiSend.mockResolvedValueOnce({ slug: 'fred', enabled: true, cron: '0 3 * * 1', credential_id: null, series: ['GDP', 'CPI', 'Z'] })
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    const details = () => w.get('[data-test=series-details-fred]').element as HTMLDetailsElement
    expect(details().open).toBe(false)
    await w.get('[data-test=series-fred]').setValue('GDP\nCPI\nY')
    await w.get('[data-test=series-save-fred]').trigger('click')
    await flushPromises()
    dialogButton('Remove series')?.click()
    await flushPromises()
    expect(w.text()).toContain('bad id')
    expect(details().open).toBe(true)
    await w.get('[data-test=series-fred]').setValue('GDP\nCPI\nZ')
    await w.get('[data-test=series-save-fred]').trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('bad id')
    expect(details().open).toBe(true)
    w.unmount()
  })
  it('a source that needs a key shows Needs a key with a link to Keys', async () => {
    apiGet.mockResolvedValue([{ ...src('fred', 'api'), needs_key: true, last_run: { id: 1, status: 'failed', finished_at: null, added: 0, altered: 0, removed: 0 } }])
    const w = mount(BuiltinSources)
    await flushPromises()
    expect(w.text()).toContain('Needs a key')
    expect(w.text()).not.toContain('Failed')
    expect(w.get('[data-test=add-key-fred]').attributes('href')).toBe('#logins')
  })
  it('a disabled source that needs a licence shows Needs a licence, before and after runs', async () => {
    apiGet.mockResolvedValue([
      { ...src('sipri-at', 'api'), enabled: false, needs_licence: true, last_run: null },
      { ...src('whr', 'url'), needs_licence: false, last_run: null },
    ])
    const w = mount(BuiltinSources)
    await flushPromises()
    expect(w.find('[data-test=needs-licence-sipri-at]').text()).toContain('Needs a licence')
    expect(w.find('[data-test=needs-licence-whr]').exists()).toBe(false)
  })
  it('reset to defaults confirms the removal, sends null and shows the defaults', async () => {
    apiGet.mockResolvedValue([curated()])
    apiSend.mockResolvedValue({ slug: 'fred', enabled: true, cron: '0 3 * * 1', credential_id: null, series: ['GDP', 'UNRATE'] })
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=series-reset-fred]').trigger('click')
    await flushPromises()
    expect(apiSend).not.toHaveBeenCalled()
    expect(document.body.textContent).toContain('Remove 1 series (CPI) and delete their stored data?')
    dialogButton('Remove series').click()
    await flushPromises()
    expect(apiSend).toHaveBeenCalledWith('PATCH', '/api/sources/fred', { series: null })
    expect((w.get('[data-test=series-fred]').element as HTMLTextAreaElement).value).toBe('GDP\nUNRATE')
    w.unmount()
  })
  it('reset is disabled when the list already is the defaults', async () => {
    apiGet.mockResolvedValue([curated({ series: ['GDP', 'UNRATE'] })])
    const w = mount(BuiltinSources)
    await flushPromises()
    expect(w.get('[data-test=series-reset-fred]').attributes('disabled')).toBeDefined()
  })
  it('shows the server error for an invalid list and keeps the text', async () => {
    apiGet.mockResolvedValue([curated()])
    apiSend.mockRejectedValue(new ApiError(422, "series id 'é' must be printable ASCII"))
    const w = mount(BuiltinSources, { attachTo: document.body })
    await flushPromises()
    await w.get('[data-test=series-fred]').setValue('GDP\nCPI\né')
    await w.get('[data-test=series-save-fred]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('must be printable ASCII')
    expect((w.get('[data-test=series-fred]').element as HTMLTextAreaElement).value).toBe('GDP\nCPI\né')
    w.unmount()
  })
  it('an empty list cannot be saved', async () => {
    apiGet.mockResolvedValue([curated()])
    const w = mount(BuiltinSources)
    await flushPromises()
    await w.get('[data-test=series-fred]').setValue('  \n ')
    expect(w.get('[data-test=series-save-fred]').attributes('disabled')).toBeDefined()
  })
})

describe('TargetForm extras', () => {
  it('clears the test preview when the link changes', async () => {
    apiSend.mockResolvedValue({ status: 'ok', kind: 'page', text_preview: 'hi' })
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-url').setValue('https://example.com/p')
    await w.get('[data-test=test-link]').trigger('click')
    await flushPromises()
    expect(w.find('pre').exists()).toBe(true)
    await w.get('#tf-url').setValue('https://example.com/q')
    expect(w.find('pre').exists()).toBe(false)
  })
  it('robots block uses its own wording', async () => {
    apiSend.mockResolvedValue({ status: 'blocked', kind: 'page', error: 'blocked by robots.txt' })
    const w = mount(TargetForm, { props: { sourceNames: [] } })
    await w.get('#tf-url').setValue('https://example.com/p')
    await w.get('[data-test=test-link]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain("This site doesn't allow automated access")
    expect(w.text()).not.toContain("Internal addresses")
  })
})
