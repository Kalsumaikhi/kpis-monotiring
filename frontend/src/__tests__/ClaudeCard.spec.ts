import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
// The real api client over a stubbed fetch, so the CSRF header on the PUT is checked too.
import ClaudeCard from '../pages/settings/ClaudeCard.vue'
import { assistant, assistantError } from '../composables/useAssistant'
import { toasts } from '../composables/useToast'

const settings = (over: Record<string, unknown> = {}) => ({
  ready: false, reason: 'no_key', credential_id: null, key_name: null,
  model: 'claude-opus-5-5', models: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5'],
  web_search: true, monthly_cap_usd: 20, month_spend_usd: 1.234,
  month_input_tokens: 1234567, month_output_tokens: 8901, web_search_unavailable_at: null, ...over,
})
const key = (over: Record<string, unknown> = {}) => ({
  id: 1, name: 'Anthropic', kind: 'header', header_name: 'x-api-key', prefix: null, param_name: null, username: null,
  has_secret: true, readable: true, created_at: null, updated_at: null, last_used_at: null, last_error: null,
  used_by: { targets: [], sources: [] }, ...over,
})
const KEYS = [
  key(),
  key({ id: 2, name: 'Upper case', header_name: 'X-API-Key' }),
  key({ id: 3, name: 'Bearer token', header_name: 'Authorization', prefix: 'Bearer' }),
  key({ id: 4, name: 'Prefixed', prefix: 'Bearer' }),
  key({ id: 5, name: 'Query key', kind: 'query', header_name: null, param_name: 'key' }),
]

type Handler = (init: RequestInit) => { status: number; body: unknown }
let routes: Record<string, Handler>
let fetchMock: ReturnType<typeof vi.fn>

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

beforeEach(() => {
  assistant.value = null
  assistantError.value = null
  toasts.value = []
  routes = {
    'GET /api/assistant': () => ({ status: 200, body: settings() }),
    'GET /api/credentials': () => ({ status: 200, body: KEYS }),
  }
  fetchMock = vi.fn(async (url: string, init: RequestInit) => {
    const h = routes[`${init.method} ${url}`]
    if (!h) return json(404, { detail: 'not mocked' })
    const { status, body } = h(init)
    return json(status, body)
  })
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => vi.unstubAllGlobals())

describe('ClaudeCard', () => {
  it('renders the not-ready help text: header key x-api-key, no prefix, no host', async () => {
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.get('[data-test=claude-not-ready]').text()).toContain('Add a Claude key')
    const help = w.get('[data-test=claude-help]').text()
    expect(help).toContain('x-api-key')
    expect(help).toContain('no prefix')
    expect(help).toContain('api.anthropic.com')
    expect(help).toContain('No host is needed')
    expect(w.get('[data-test=claude-help] a').attributes('href')).toBe('#logins')
    // nothing asks for a host
    expect(w.findAll('label').map((l) => l.text().toLowerCase()).some((t) => t.includes('host'))).toBe(false)
  })

  it('lists only header keys x-api-key without a prefix', async () => {
    const w = mount(ClaudeCard)
    await flushPromises()
    const opts = w.findAll('[data-test=claude-key] option').map((o) => o.text())
    expect(opts).toEqual(['None', 'Anthropic', 'Upper case'])
  })

  it('shows Ready and month spend of the cap', async () => {
    routes['GET /api/assistant'] = () => ({ status: 200, body: settings({ ready: true, reason: null, credential_id: 1, key_name: 'Anthropic' }) })
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.get('[data-test=claude-ready]').text()).toContain('Ready')
    expect(w.find('[data-test=claude-help]').exists()).toBe(false)
    expect(w.get('[data-test=claude-spend]').text()).toContain('$1.23 of $20.00')
    expect((w.get('[data-test=claude-key]').element as HTMLSelectElement).value).toBe('1')
  })

  it('says no cap when the cap is 0, and flags a reached cap', async () => {
    routes['GET /api/assistant'] = () => ({ status: 200, body: settings({ monthly_cap_usd: 0 }) })
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.get('[data-test=claude-spend]').text()).toContain('$1.23 (no cap)')
    w.unmount()
    assistant.value = null
    routes['GET /api/assistant'] = () => ({ status: 200, body: settings({ monthly_cap_usd: 1, month_spend_usd: 1.5 }) })
    const w2 = mount(ClaudeCard)
    await flushPromises()
    expect(w2.get('[data-test=claude-spend]').text()).toContain('cap reached')
  })

  it('saves the changed fields through PUT with the CSRF header', async () => {
    let sent: { body: unknown; headers: Record<string, string> } | null = null
    routes['PUT /api/assistant'] = (init) => {
      sent = { body: JSON.parse(String(init.body)), headers: init.headers as Record<string, string> }
      return { status: 200, body: settings({ ready: true, reason: null, credential_id: 2, key_name: 'Upper case', web_search: false, monthly_cap_usd: 5 }) }
    }
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.get('[data-test=claude-save]').attributes('disabled')).toBeDefined()
    await w.get('[data-test=claude-key]').setValue('2')
    await w.get('[data-test=claude-web]').setValue(false)
    await w.get('[data-test=claude-cap]').setValue('5')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(sent).not.toBeNull()
    expect(sent!.body).toEqual({ credential_id: 2, web_search: false, monthly_cap_usd: 5 })
    expect(sent!.headers['X-Requested-With']).toBe('kpi-monitor')
    expect(w.find('[data-test=claude-ready]').exists()).toBe(true)
    expect(assistant.value?.ready).toBe(true) // shared with the Add KPIs panel
    expect(toasts.value.map((t) => t.message)).toContain('Claude assistant saved')
  })

  it('refuses an invalid cap without calling the server', async () => {
    const w = mount(ClaudeCard)
    await flushPromises()
    await w.get('[data-test=claude-cap]').setValue('0.001')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain('Enter 0 (no cap) or an amount of at least $0.01.')
    expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit).method === 'PUT')).toBe(false)
  })

  it('shows the server message when the save is refused', async () => {
    routes['PUT /api/assistant'] = () => ({ status: 422, body: { detail: 'the Claude key must be a header key x-api-key for api.anthropic.com' } })
    const w = mount(ClaudeCard)
    await flushPromises()
    await w.get('[data-test=claude-key]').setValue('1')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.get('[data-test=claude-error]').text()).toBe('the Claude key must be a header key x-api-key for api.anthropic.com')
  })

  it('shows a load error with a retry', async () => {
    routes['GET /api/assistant'] = () => ({ status: 500, body: { detail: 'boom' } })
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('boom')
    routes['GET /api/assistant'] = () => ({ status: 200, body: settings() })
    await w.get('[role=alert] button').trigger('click')
    await flushPromises()
    expect(w.find('[data-test=claude-help]').exists()).toBe(true)
  })

  it('shows this month\'s input and output tokens next to the spend', async () => {
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.get('[data-test=claude-tokens]').text()).toBe('· 1,234,567 input · 8,901 output tokens')
  })

  it('says when web search is unavailable for the key, next to the switch', async () => {
    const w = mount(ClaudeCard)
    await flushPromises()
    expect(w.find('[data-test=claude-web-unavailable]').exists()).toBe(false)
    routes['GET /api/assistant'] = () => ({ status: 200, body: settings({ web_search_unavailable_at: '2026-12-10T08:00:00Z' }) })
    const w2 = mount(ClaudeCard)
    await flushPromises()
    expect(w2.get('[data-test=claude-web-unavailable]').text()).toBe('Web search unavailable for this key/org')
  })

  it('shows the 409 when the chosen key is used by sources or KPIs', async () => {
    const msg = 'this key is used by sources or KPIs; add a separate key for Claude'
    routes['PUT /api/assistant'] = () => ({ status: 409, body: { detail: msg } })
    const w = mount(ClaudeCard)
    await flushPromises()
    await w.get('[data-test=claude-key]').setValue('1')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.get('[data-test=claude-error]').text()).toBe(msg)
  })
})
