import { request, type ApiConfig } from './client';

export async function checkHealth(config: ApiConfig): Promise<void> {
  await request<{ status: string }>('/health', { config, auth: false, timeoutMs: 8_000 });
}

/** Protected endpoint: succeeds only when the token is accepted. */
export async function checkAuth(config: ApiConfig): Promise<void> {
  await request<unknown>('/api/v1/scoring/stats', { config, timeoutMs: 8_000 });
}
