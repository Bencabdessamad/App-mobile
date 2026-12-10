import { ApiError } from './errors';

export interface ApiConfig {
  baseUrl: string;
  token: string | null;
}

export const DEFAULT_TIMEOUT_MS = 15_000;
// Scoring may call an AI provider on the backend: allow more time.
export const SLOW_TIMEOUT_MS = 90_000;

let currentConfig: ApiConfig | null = null;
let onUnauthorized: (() => void) | null = null;

export function setApiConfig(config: ApiConfig | null): void {
  currentConfig = config;
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

export function normalizeBaseUrl(raw: string): string {
  return raw.trim().replace(/\/+$/, '');
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PATCH';
  query?: Record<string, string | number | boolean | undefined>;
  body?: unknown;
  timeoutMs?: number;
  /** Override config (used by the setup screen before anything is saved). */
  config?: ApiConfig;
  auth?: boolean;
}

function detailOf(payload: unknown): string | null {
  if (payload && typeof payload === 'object' && 'detail' in payload) {
    const detail = (payload as { detail: unknown }).detail;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) return 'Données invalides.';
  }
  return null;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const config = options.config ?? currentConfig;
  if (!config?.baseUrl) throw new ApiError('network', 'Serveur non configuré.');

  const url = new URL(`${normalizeBaseUrl(config.baseUrl)}${path}`);
  for (const [key, value] of Object.entries(options.query ?? {})) {
    if (value !== undefined) url.searchParams.set(key, String(value));
  }

  const headers: Record<string, string> = { Accept: 'application/json' };
  if (options.auth !== false && config.token) headers.Authorization = `Bearer ${config.token}`;
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), options.timeoutMs ?? DEFAULT_TIMEOUT_MS);

  let response: Response;
  try {
    response = await fetch(url.toString(), {
      method: options.method ?? 'GET',
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: controller.signal,
    });
  } catch (error) {
    if (controller.signal.aborted) throw new ApiError('timeout', 'Délai dépassé.');
    // Never forward the original error: it may carry request details.
    void error;
    throw new ApiError('network', 'Réseau indisponible.');
  } finally {
    clearTimeout(timer);
  }

  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }

  if (response.ok) return payload as T;

  const detail = detailOf(payload);
  const status = response.status;
  if (status === 401) {
    if (options.auth !== false) onUnauthorized?.();
    throw new ApiError('unauthorized', detail ?? 'Non autorisé.', status);
  }
  if (status === 404) throw new ApiError('not_found', detail ?? 'Introuvable.', status);
  if (status === 409) throw new ApiError('conflict', detail ?? 'Conflit.', status);
  if (status === 422) throw new ApiError('validation', detail ?? 'Données invalides.', status);
  throw new ApiError('server', detail ?? `Erreur serveur (${status}).`, status);
}
