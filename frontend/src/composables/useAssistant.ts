import { ref } from 'vue'
import { ApiError, apiGet } from '../api/client'
import type { AssistantSettings, StoredKey } from '../api/types'

/** Shared by the Claude card and the Add KPIs panel: a save on the card updates the panel. */
export const assistant = ref<AssistantSettings | null>(null)
export const assistantError = ref<string | null>(null)
export const assistantLoading = ref(false)

export async function loadAssistant(): Promise<void> {
  assistantLoading.value = true
  try {
    assistant.value = await apiGet<AssistantSettings>('/api/assistant')
    assistantError.value = null
  } catch (e) {
    assistantError.value = e instanceof ApiError ? e.detail : 'Could not load the Claude assistant settings'
  } finally {
    assistantLoading.value = false
  }
}

/** Owner-facing text for GET /api/assistant's `reason` (mirrors client.NOT_READY). */
export const NOT_READY_TEXT: Record<string, string> = {
  no_key: 'No Claude key chosen yet.',
  key_missing: 'The chosen Claude key is missing or can’t be read. Re-enter it in Keys or pick another.',
  bad_key_kind: 'The chosen key is not a header key x-api-key with no prefix. Pick another, or fix it in Keys.',
}
export const notReadyText = (reason: string | null | undefined): string =>
  (reason && NOT_READY_TEXT[reason]) || (reason ? `Not ready: ${reason}` : 'Not ready.')

/** Keys the server accepts as the Claude key: a header key x-api-key (any case) with no prefix.
 * The server (client.key_shape_ok) also requires the key's allowed hosts to be empty or only
 * api.anthropic.com. Header keys carry no host of their own (allowed hosts come from a login's
 * URL and "Also used on"), so this list can't check that part: a key that fails it is refused
 * by PUT /api/assistant with 422, shown on the card. The SDK pins the host either way. */
export const isClaudeKey = (k: StoredKey): boolean =>
  k.kind === 'header' && (k.header_name ?? '').toLowerCase() === 'x-api-key' && !k.prefix

export const usd = (n: number | null | undefined): string => `$${(Number.isFinite(n) ? (n as number) : 0).toFixed(2)}`
