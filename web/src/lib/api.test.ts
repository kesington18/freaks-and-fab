import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, NetworkError, UNAUTHORIZED_EVENT, api } from './api'

afterEach(() => vi.unstubAllGlobals())

describe('api client', () => {
  it('sends the cookie and the CSRF header on every request', async () => {
    const f = vi.fn().mockResolvedValue(new Response('{}', { status: 200 }))
    vi.stubGlobal('fetch', f)
    await api.currentShift()
    const init = f.mock.calls[0][1] as RequestInit
    expect(init.credentials).toBe('include')
    expect((init.headers as Record<string, string>)['X-Requested-With']).toBe('fab-pwa')
  })

  it('maps a failed fetch to NetworkError', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    await expect(api.currentShift()).rejects.toBeInstanceOf(NetworkError)
  })

  it('reads structured and validation errors', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: { code: 'OWNER_PIN_INVALID', message: 'Owner PIN not accepted' } }), { status: 403 })))
    await expect(api.confirmPayment('o', '0000')).rejects.toMatchObject({ status: 403, code: 'OWNER_PIN_INVALID', message: 'Owner PIN not accepted' })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: [{ loc: ['body', 'pin'], msg: 'bad pin' }] }), { status: 422 })))
    const err = await api.login('a', '1').catch((e) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect(err.message).toBe('pin: bad pin')
  })

  it('announces an expired session, except for the login call itself', async () => {
    const seen = vi.fn()
    window.addEventListener(UNAUTHORIZED_EVENT, seen)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: 'no' }), { status: 401 })))
    await api.currentShift().catch(() => undefined)
    expect(seen).toHaveBeenCalledTimes(1)
    await api.login('a', '1111').catch(() => undefined)
    expect(seen).toHaveBeenCalledTimes(1)
    window.removeEventListener(UNAUTHORIZED_EVENT, seen)
  })
})
