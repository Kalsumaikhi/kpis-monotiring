import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, apiGet, apiSend, apiUpload, clearPassword, hasPassword, setPassword } from '../api/client'
import router from '../router'

function mockFetch(status: number, body: unknown) {
  const fn = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }),
  )
  vi.stubGlobal('fetch', fn)
  return fn
}

describe('api client', () => {
  beforeEach(async () => {
    sessionStorage.clear()
    clearPassword()
    await router.replace('/login')
  })

  it('api client adds basic auth header', async () => {
    setPassword('s3cret')
    const fn = mockFetch(200, [])
    await apiGet('/api/sources', { page: 2, q: undefined })
    const [url, init] = fn.mock.calls[0]
    expect(url).toBe('/api/sources?page=2')
    expect(init.headers.Authorization).toBe('Basic ' + btoa('dashboard:s3cret'))
  })

  it('api client clears password and redirects on 401', async () => {
    setPassword('old')
    await router.replace('/kpis').catch(() => undefined)
    mockFetch(401, { detail: 'nope' })
    await expect(apiGet('/api/sources')).rejects.toBeInstanceOf(ApiError)
    expect(hasPassword()).toBe(false)
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/login'))
    expect(sessionStorage.getItem('loginMessage')).toBe('Password incorrect or expired')
  })

  it('api client throws ApiError with detail on 409', async () => {
    setPassword('p')
    mockFetch(409, { detail: 'source already has a queued or running run' })
    const err = (await apiSend('POST', '/api/sources/x/run').catch((e) => e)) as ApiError
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(409)
    expect(err.detail).toBe('source already has a queued or running run')
  })

  it('wraps a network failure in ApiError(0)', async () => {
    setPassword('p')
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    const err = (await apiGet('/api/sources').catch((e) => e)) as ApiError
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(0)
    expect(err.detail).toBe('Network error — check your connection')
  })

  it('sends X-Requested-With: kpi-monitor on every request, uploads included', async () => {
    setPassword('p')
    const fn = vi.fn().mockImplementation(async () => new Response('{}', { status: 200 }))
    vi.stubGlobal('fetch', fn)
    await apiGet('/api/sources')
    await apiSend('POST', '/api/sources/x/run')
    await apiSend('PATCH', '/api/sources/x', { enabled: false })
    await apiSend('DELETE', '/api/watch-targets/1')
    const fd = new FormData()
    fd.append('source', 'x')
    await apiUpload('/api/uploads', fd)
    expect(fn).toHaveBeenCalledTimes(5)
    for (const [, init] of fn.mock.calls) expect(init.headers['X-Requested-With']).toBe('kpi-monitor')
  })

  it('api client exposes Retry-After seconds on an error', async () => {
    setPassword('p')
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: 'try again in 42 s' }), { status: 429, headers: { 'Content-Type': 'application/json', 'Retry-After': '42' } }),
    ))
    const err = (await apiSend('POST', '/api/sources/fred/advice').catch((e: unknown) => e)) as ApiError
    expect(err).toBeInstanceOf(ApiError)
    expect(err.retryAfter).toBe(42)
    mockFetch(409, { detail: 'x' })
    expect(((await apiGet('/api/x').catch((e: unknown) => e)) as ApiError).retryAfter).toBeNull()
  })
})
