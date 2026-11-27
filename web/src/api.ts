import createClient, { type Middleware } from 'openapi-fetch'
import type { paths } from './api-types'
import { useAuthStore } from './stores/auth'
import { useChangesStore } from './stores/changes'

// With unstaged edits, sign in through a popup and replay the request so the page survives
async function reauthenticate(request: Request): Promise<Response> {
  if (useChangesStore().dirtyBeyond(-Infinity)) {
    if (!(await useAuthStore().signInAgain())) {
      throw new Error('Sign-in cancelled: unsaved edits kept')
    }
    const response = await fetch(request.clone())
    return response.type === 'opaqueredirect' ? reauthenticate(request) : response
  }
  const returnTo = encodeURIComponent(window.location.href)
  window.location.href = `/api/auth/token_request?redirect_uri=${returnTo}`
  return new Promise<Response>(() => {}) // page is navigating away; never resolves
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
