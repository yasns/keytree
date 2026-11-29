import { beforeEach, expect, it, vi } from 'vitest'

// openapi-fetch captures fetch when the client is created, so stub it before api.ts loads
const fetchMock = vi.hoisted(() => {
  const mock = vi.fn<typeof fetch>()
  globalThis.fetch = mock
  // Node's Request rejects the relative URLs a browser resolves against the page
  const NodeRequest = globalThis.Request
  globalThis.Request = class extends NodeRequest {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      super(typeof input === 'string' ? new URL(input, location.origin) : input, init)
    }
  }
  return mock
})
const signInAgain = vi.hoisted(() => vi.fn<() => Promise<boolean>>(async () => true))
const dirty = vi.hoisted(() => ({ value: true }))

vi.mock('./stores/auth', () => ({ useAuthStore: () => ({ signInAgain }) }))
vi.mock('./stores/changes', () => ({ useChangesStore: () => ({ dirtyBeyond: () => dirty.value }) }))

import { api } from './api'

function redirect(): Response {
  const response = new Response(null)
  Object.defineProperty(response, 'type', { value: 'opaqueredirect' })
  return response
}

const ok = () => Response.json({ cern_upn: 'jdoe' })

beforeEach(() => {
  fetchMock.mockReset()
  signInAgain.mockClear()
  dirty.value = true
})

it('replays without prompting when the session was already renewed', async () => {
  fetchMock.mockResolvedValueOnce(redirect()).mockResolvedValueOnce(ok())

  const { data } = await api.GET('/api/user/claims')

  expect(data).toEqual({ cern_upn: 'jdoe' })
  expect(signInAgain).not.toHaveBeenCalled()
})

it('prompts once when the retry is still redirected, then replays', async () => {
  fetchMock
    .mockResolvedValueOnce(redirect())
    .mockResolvedValueOnce(redirect())
    .mockResolvedValueOnce(ok())

  const { data } = await api.GET('/api/user/claims')

  expect(data).toEqual({ cern_upn: 'jdoe' })
  expect(signInAgain).toHaveBeenCalledTimes(1)
})

async function freshApi() {
  dirty.value = false
  vi.resetModules()
  return (await import('./api')).api
}

const tick = () => new Promise((resolve) => setTimeout(resolve))

it('leaves requests cut off by the sign-in redirect unsettled', async () => {
  const api = await freshApi()
  fetchMock
    .mockResolvedValueOnce(redirect())
    .mockResolvedValueOnce(redirect())
    .mockRejectedValueOnce(new TypeError('Load failed'))
  const settled = vi.fn<() => void>()

  void api.GET('/api/user/claims').then(settled, settled)
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
  await tick()
  void api.GET('/api/user/subsystems').then(settled, settled)
  await tick()

  expect(fetchMock).toHaveBeenCalledTimes(3)
  expect(settled).not.toHaveBeenCalled()
})

it('leaves a retry cut off by the sign-in redirect unsettled', async () => {
  const api = await freshApi()
  fetchMock
    .mockResolvedValueOnce(redirect())
    .mockResolvedValueOnce(redirect())
    .mockResolvedValueOnce(redirect())
    .mockImplementationOnce(
      () => new Promise((_, reject) => setTimeout(() => reject(new TypeError('Load failed')))),
    )
  const settled = vi.fn<() => void>()

  void api.GET('/api/user/claims').then(settled, settled)
  void api.GET('/api/user/subsystems').then(settled, settled)
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4))
  await tick()
  await tick()

  expect(settled).not.toHaveBeenCalled()
})
