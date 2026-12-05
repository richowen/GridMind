/** Shared-password storage. The key lives in this browser's localStorage only. */

const STORAGE_KEY = 'gridmind_api_key'
/** Fired when the server rejects the saved key (wrong, changed, or removed). */
export const UNAUTHORIZED_EVENT = 'gridmind:unauthorized'

export const getApiKey = (): string | null => localStorage.getItem(STORAGE_KEY)
export const setApiKey = (key: string) => localStorage.setItem(STORAGE_KEY, key)
export const clearApiKey = () => localStorage.removeItem(STORAGE_KEY)
export const notifyUnauthorized = () => window.dispatchEvent(new Event(UNAUTHORIZED_EVENT))
