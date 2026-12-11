/**
 * API client for PyWorkflow Dashboard backend.
 */
import { clearApiToken, getApiToken } from '@/lib/auth-token'

// Use placeholder for runtime substitution in Docker, with fallback for development
const RUNTIME_URL = '__VITE_API_URL_PLACEHOLDER__'
const API_BASE_URL = RUNTIME_URL.includes('PLACEHOLDER')
  ? import.meta.env.VITE_API_URL || 'http://localhost:8585'
  : RUNTIME_URL

export interface ApiErrorBody {
  detail: string
}

/** An HTTP error response from the dashboard API. */
export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

type UnauthorizedHandler = () => void

let unauthorizedHandler: UnauthorizedHandler | null = null

/**
 * Register what happens when the API rejects the stored token (the app sends the
 * user to the sign-in page).
 */
export function setUnauthorizedHandler(handler: UnauthorizedHandler | null) {
  unauthorizedHandler = handler
}

function buildHeaders(token: string | null): HeadersInit {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`
  }
  return headers
}

async function errorFromResponse(response: Response): Promise<ApiError> {
  const error: ApiErrorBody = await response.json().catch(() => ({
    detail: `HTTP ${response.status}: ${response.statusText}`,
  }))
  return new ApiError(response.status, error.detail)
}

async function request<T>(path: string, init: RequestInit): Promise<T> {
  const token = getApiToken()
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    headers: buildHeaders(token),
  })
  if (!response.ok) {
    // Only act on a 401 for the token that is still stored: a request sent with an
    // older token must not sign out a user who has just entered a new one.
    if (response.status === 401 && getApiToken() === token) {
      clearApiToken()
      unauthorizedHandler?.()
    }
    throw await errorFromResponse(response)
  }
  return response.json()
}

export async function apiGet<T>(path: string): Promise<T> {
  return request<T>(path, { method: 'GET' })
}

export async function apiPost<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

/**
 * Check a candidate token against the API without storing it.
 * Returns true if the API accepts it.
 */
export async function verifyApiToken(token: string): Promise<boolean> {
  const response = await fetch(`${API_BASE_URL}/api/v1/workflows`, {
    method: 'GET',
    headers: buildHeaders(token),
  })
  if (response.ok) return true
  if (response.status === 401) return false
  throw await errorFromResponse(response)
}

export const api = {
  get: apiGet,
  post: apiPost,
}
