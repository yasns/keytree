<template>
  <v-app>
    <v-layout v-if="auth.claims">
      <MainNav />

      <v-main scrollable>
        <router-view />
      </v-main>
    </v-layout>

    <Spinner v-else></Spinner>

    <v-snackbar-queue
      v-model="snackbar.messages"
      location="bottom end"
      total-visible="3"
      closable
    ></v-snackbar-queue>

    <ConfirmDialog
      v-model="changes.confirmOpen"
      title="Unsaved changes"
      text="You are trying to navigate away from this page, which will discard your changes. Are you sure you want to continue?"
      confirm-text="Discard changes"
      @confirm="changes.resolveConfirm(true)"
      @cancel="changes.resolveConfirm(false)"
    ></ConfirmDialog>

    <v-dialog v-model="auth.signInOpen" max-width="420" persistent>
      <v-card title="Session expired">
        <v-card-text>
          Sign in again in the popup to continue. Your unsaved changes stay on this page.
        </v-card-text>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn variant="text" @click="auth.resolveSignIn(false)">Cancel</v-btn>
          <v-btn variant="flat" color="primary" @click="auth.openSignInPopup()">Sign in</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-app>
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { useAuthStore } from './stores/auth'
import { useChangesStore } from './stores/changes'
import { useSnackbarStore } from './stores/snackbar'
import MainNav from './components/sidebar/MainNav.vue'
import Spinner from './components/Spinner.vue'
import ConfirmDialog from './components/dialog/ConfirmDialog.vue'

const auth = useAuthStore()
const changes = useChangesStore()
const snackbar = useSnackbarStore()

onMounted(() => Promise.all([auth.checkAuth(), changes.load()]))
window.addEventListener('focus', () => changes.load()) // another tab may have staged or committed meanwhile
</script>
