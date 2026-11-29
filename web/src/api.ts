import createClient, { type Middleware } from 'openapi-fetch'
import type { paths } from './api-types'
import { useAuthStore } from './stores/auth'
import { useChangesStore } from './stores/changes'

let leaving = false

// A page restored from the back/forward cache never left
window.addEventListener('pageshow', (event) => {
  if (event.persisted) leaving = false
})

// Requests cut off by the sign-in redirect stay pending rather than report errors for a leaving page
const never = () => new Promise<Response>(() => {})

// With unstaged edits, sign in through a popup and replay the request so the page survives
async function reauthenticate(request: Request): Promise<Response> {
  // Another request's sign-in may have renewed the session while this one was in flight
  const retry = await fetch(request.clone()).catch((err: unknown) => {
    if (leaving) return never()
    throw err
  })
  if (retry.type !== 'opaqueredirect') return retry
  if (useChangesStore().dirtyBeyond(-Infinity)) {
    if (!(await useAuthStore().signInAgain())) {
      throw new Error('Sign-in cancelled: unsaved edits kept')
    }
    return reauthenticate(request)
  }
  if (leaving) return never()
  const returnTo = encodeURIComponent(window.location.href)
  leaving = true
  window.location.href = `/api/auth/token_request?redirect_uri=${returnTo}`
  return never()
}

// fetch consumes the request body, so keep a copy to replay
const replayable = new Map<string, Request>()

const reauth: Middleware = {
  onRequest({ request, id }) {
    replayable.set(id, request.clone())
  },
  onResponse({ response, id }) {
    const request = replayable.get(id)!
    replayable.delete(id)
    if (response.type === 'opaqueredirect') return reauthenticate(request)
  },
  onError({ id }) {
    replayable.delete(id)
    if (leaving) return never()
  },
}

// Stop at the same-origin redirect to avoid CORS issues
export const api = createClient<paths>({ baseUrl: '/', redirect: 'manual' })
api.use(reauth)

export type ApiError = { detail: unknown; status: number }

function apiError(error: unknown, response: Response): ApiError {
  const detail =
    error && typeof error === 'object' && 'detail' in error
      ? (error as { detail: unknown }).detail
      : (typeof error === 'string' && error) || response.statusText || `HTTP ${response.status}`
  return { detail, status: response.status }
}

export function unwrap<T>({
  data,
  error,
  response,
}: {
  data?: T
  error?: unknown
  response: Response
}): T {
  if (error || !response.ok) throw apiError(error, response)
  return data as T
}
