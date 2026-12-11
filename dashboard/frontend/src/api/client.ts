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

function buildHeaders(token?: string | null): HeadersInit {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
  }
  const apiToken = token ?? getApiToken()
  if (apiToken) {
    headers.Authorization = `Bearer ${apiToken}`
  }
  return headers
}

async function handleResponse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    if (response.status === 401) {
      // The stored token is missing or no longer valid.
      clearApiToken()
    }
    const error: ApiErrorBody = await response.json().catch(() => ({
      detail: `HTTP ${response.status}: ${response.statusText}`,
    }))
    throw new ApiError(response.status, error.detail)
  }
  return response.json()
}

export async function apiGet<T>(path: string): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: 'GET',
    headers: buildHeaders(),
  })
  return handleResponse<T>(response)
}

export async function apiPost<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: 'POST',
    headers: buildHeaders(),
    body: JSON.stringify(body),
  })
  return handleResponse<T>(response)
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
  const error: ApiErrorBody = await response.json().catch(() => ({
    detail: `HTTP ${response.status}: ${response.statusText}`,
  }))
  throw new ApiError(response.status, error.detail)
}

export const api = {
  get: apiGet,
  post: apiPost,
}
