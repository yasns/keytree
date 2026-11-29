import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { api, unwrap } from '@/api'

export const useAuthStore = defineStore('auth', () => {
  const claims = ref<Record<string, unknown> | null>(null)

  const username = computed(() => claims.value?.cern_upn as string | undefined)
  const displayName = computed(() => claims.value?.name as string | undefined)
  const initials = computed(() => {
    const parts = (displayName.value ?? '').trim().split(/\s+/).filter(Boolean)
    return (parts[0]?.[0] ?? '') + (parts.length > 1 ? (parts.at(-1)?.[0] ?? '') : '')
  })
  const roles = computed(() => {
    const resourceAccess = claims.value?.resource_access as
      Record<string, { roles?: string[] }> | undefined
    return resourceAccess?.keytree?.roles ?? []
  })

  const writableSubsystems = ref<string[]>([])

  function canEdit(subsystem: string): boolean {
    return writableSubsystems.value.includes(subsystem)
  }

  async function checkAuth() {
    const [claimsRes, subsystemsRes] = await Promise.all([
      api.GET('/api/user/claims'),
      api.GET('/api/user/subsystems'),
    ])
    claims.value = unwrap(claimsRes)
    writableSubsystems.value = unwrap(subsystemsRes)
  }

  const signInOpen = ref(false)
  let signInWaiters: Array<(signedIn: boolean) => void> = []

  // Posted by public/signed-in.html once the popup's sign-in lands
  new BroadcastChannel('keytree-auth').onmessage = () => {
    resolveSignIn(true)
    void checkAuth()
  }

  /** Resolves true once signed in, false if the user cancels. */
  function signInAgain(): Promise<boolean> {
    signInOpen.value = true
    return new Promise((resolve) => signInWaiters.push(resolve))
  }

  function openSignInPopup() {
    const returnTo = encodeURIComponent(new URL('/signed-in.html', window.location.origin).href)
    window.open(
      `/api/auth/token_request?redirect_uri=${returnTo}`,
      'keytree-sign-in',
      'popup,width=520,height=680',
    )
  }

  function resolveSignIn(signedIn: boolean) {
    signInOpen.value = false
    const waiters = signInWaiters
    signInWaiters = []
    for (const resolve of waiters) resolve(signedIn)
  }

  function logout() {
    window.location.href = '/api/auth/logout'
  }

  return {
    claims,
    username,
    displayName,
    initials,
    roles,
    writableSubsystems,
    canEdit,
    checkAuth,
    signInOpen,
    signInAgain,
    openSignInPopup,
    resolveSignIn,
    logout,
  }
})
