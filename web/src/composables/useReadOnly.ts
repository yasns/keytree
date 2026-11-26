import { computed, toValue, type MaybeRefOrGetter, type Ref } from 'vue'
import { useAuthStore } from '@/stores/auth'
import { useChangesStore } from '@/stores/changes'

export const readOnlyReason = 'Read-only: You do not have sufficient rights to edit this key.'
export const archivedReadOnlyReason =
  'Read-only: This mode is archived. Unarchive it, or copy its content elsewhere.'
export const notFoundReadOnlyReason = 'Read-only: This key version was not found.'

export function useReadOnly(subsystem: MaybeRefOrGetter<string>) {
  const auth = useAuthStore()
  return computed(() => !auth.canEdit(toValue(subsystem)))
}

export function useIsDecommissioned(
  key: Ref<{ id: number; decommissioned_at: string | null } | undefined>,
) {
  const changes = useChangesStore()
  return computed(() => !!key.value && changes.decommissioned(key.value))
}

/** `archived` gates the mode currently shown in this editor, not a referenced child's mode. */
export function useKeyReadOnly(
  subsystem: MaybeRefOrGetter<string>,
  archived: Ref<boolean>,
  /** A confirmed-missing (non-pending) key, as opposed to one not loaded yet. */
  notFound?: Ref<boolean>,
) {
  const authReadOnly = useReadOnly(subsystem)
  return {
    readOnly: computed(() => !!notFound?.value || authReadOnly.value || archived.value),
    readOnlyText: computed(() => {
      if (notFound?.value) return notFoundReadOnlyReason
      if (archived.value) return archivedReadOnlyReason
      return readOnlyReason
    }),
  }
}
