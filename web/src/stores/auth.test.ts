import { expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const GET = vi.hoisted(() =>
  vi.fn<(path: string) => Promise<{ data: unknown; response: Response }>>(async (path) => ({
    data: path === '/api/user/claims' ? { cern_upn: 'jdoe' } : ['ecal'],
    response: new Response(),
  })),
)

vi.mock('@/api', () => ({ api: { GET }, unwrap: ({ data }: { data: unknown }) => data }))

import { useAuthStore } from './auth'

it('reloads rights when the sign-in popup reports success', async () => {
  setActivePinia(createPinia())
  const auth = useAuthStore()
  const signedIn = auth.signInAgain()

  new BroadcastChannel('keytree-auth').postMessage('signed-in')

  expect(await signedIn).toBe(true)
  await vi.waitFor(() => expect(auth.writableSubsystems).toEqual(['ecal']))
  expect(auth.username).toBe('jdoe')
})
