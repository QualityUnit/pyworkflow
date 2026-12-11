/**
 * The dashboard API token (DASHBOARD_API_TOKEN), kept in sessionStorage so it is
 * dropped when the browser tab closes and is never sent as a cookie.
 */

const STORAGE_KEY = 'pyworkflow.dashboard.apiToken'

export function getApiToken(): string | null {
  try {
    return sessionStorage.getItem(STORAGE_KEY)
  } catch {
    return null
  }
}

export function setApiToken(token: string): void {
  sessionStorage.setItem(STORAGE_KEY, token)
}

export function clearApiToken(): void {
  try {
    sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    // Storage unavailable: nothing to clear.
  }
}

export function hasApiToken(): boolean {
  return !!getApiToken()
}
