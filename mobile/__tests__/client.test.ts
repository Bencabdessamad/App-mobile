import { request, setApiConfig, setUnauthorizedHandler } from '@/api/client';
import { ApiError } from '@/api/errors';

const TOKEN = 'secret-token-123';
const config = { baseUrl: 'https://host.example/', token: TOKEN };

function mockFetch(status: number, body: unknown) {
  const fn = jest.fn().mockResolvedValue({ ok: status < 400, status, json: async () => body });
  globalThis.fetch = fn as unknown as typeof fetch;
  return fn;
}

afterEach(() => {
  setApiConfig(null);
  setUnauthorizedHandler(null);
  jest.useRealTimers();
});

test('sends Bearer header, builds URL from base without double slash, drops undefined query', async () => {
  setApiConfig(config);
  const fn = mockFetch(200, []);
  await request('/api/v1/jobs', { query: { status: 'new', skip: 0, min: undefined } });
  const [url, init] = fn.mock.calls[0];
  expect(url).toBe('https://host.example/api/v1/jobs?status=new&skip=0');
  expect(init.headers.Authorization).toBe(`Bearer ${TOKEN}`);
  expect(url).not.toContain(TOKEN);
});

test('public call sends no Authorization header', async () => {
  const fn = mockFetch(200, { status: 'ok' });
  await request('/health', { config, auth: false });
  expect(fn.mock.calls[0][1].headers.Authorization).toBeUndefined();
});

test.each([
  [401, 'unauthorized'],
  [404, 'not_found'],
  [409, 'conflict'],
  [422, 'validation'],
  [500, 'server'],
  [503, 'server'],
])('maps HTTP %i to %s', async (status, kind) => {
  setApiConfig(config);
  mockFetch(status, { detail: 'boom' });
  await expect(request('/x')).rejects.toMatchObject({ kind, status });
});

test('401 on an authenticated call triggers the unauthorized handler', async () => {
  setApiConfig(config);
  const handler = jest.fn();
  setUnauthorizedHandler(handler);
  mockFetch(401, { detail: 'Unauthorized' });
  await expect(request('/x')).rejects.toBeInstanceOf(ApiError);
  expect(handler).toHaveBeenCalledTimes(1);
});

test('network failure maps to network error and never leaks the token', async () => {
  setApiConfig(config);
  globalThis.fetch = jest.fn().mockRejectedValue(new Error(`failed Bearer ${TOKEN}`)) as unknown as typeof fetch;
  const error = await request('/x').catch((e: ApiError) => e);
  expect(error).toMatchObject({ kind: 'network' });
  expect(JSON.stringify(error) + (error as Error).message + (error as Error).stack).not.toContain(TOKEN);
});

test('times out and aborts the request', async () => {
  jest.useFakeTimers();
  setApiConfig(config);
  globalThis.fetch = jest.fn(
    (_url: string, init: RequestInit) =>
      new Promise((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(new Error('aborted')));
      }),
  ) as unknown as typeof fetch;
  const pending = request('/x', { timeoutMs: 1000 }).catch((e: ApiError) => e);
  await jest.advanceTimersByTimeAsync(1001);
  expect(await pending).toMatchObject({ kind: 'timeout' });
});

test('fails clearly when not configured', async () => {
  await expect(request('/x')).rejects.toMatchObject({ kind: 'network' });
});
