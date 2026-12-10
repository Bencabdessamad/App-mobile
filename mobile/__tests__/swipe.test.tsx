import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook } from '@testing-library/react-native';
import React from 'react';

import * as jobsApi from '@/api/jobs';
import type { Job } from '@/api/types';
import { swipePatch, undoPatch, useSwipeActions } from '@/hooks/useJobs';

jest.mock('@/api/jobs');
const updateJob = jobsApi.updateJob as jest.MockedFunction<typeof jobsApi.updateJob>;

const job = { id: 'j1', title: 'Dev', company: 'ACME', status: 'new', is_favorite: false } as Job;

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient();
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  jest.useFakeTimers();
  updateJob.mockReset();
  updateJob.mockResolvedValue(job);
});
afterEach(() => jest.useRealTimers());

test('patch payloads', () => {
  expect(swipePatch('right')).toEqual({ is_favorite: true, status: 'reviewed' });
  expect(swipePatch('left')).toEqual({ status: 'archived' });
  expect(undoPatch(job)).toEqual({ status: 'new', is_favorite: false });
});

test('right swipe updates the server, hides the job, then undo restores it', async () => {
  const { result } = await renderHook(() => useSwipeActions(), { wrapper });
  await act(async () => result.current.swipe(job, 'right'));
  expect(updateJob).toHaveBeenCalledWith('j1', { is_favorite: true, status: 'reviewed' });
  expect(result.current.dismissed.has('j1')).toBe(true);
  expect(result.current.last?.direction).toBe('right');

  await act(async () => result.current.undo());
  expect(updateJob).toHaveBeenLastCalledWith('j1', { status: 'new', is_favorite: false });
  expect(result.current.dismissed.has('j1')).toBe(false);
  expect(result.current.last).toBeNull();
});

test('left swipe archives', async () => {
  const { result } = await renderHook(() => useSwipeActions(), { wrapper });
  await act(async () => result.current.swipe(job, 'left'));
  expect(updateJob).toHaveBeenCalledWith('j1', { status: 'archived' });
});

test('undo is available for 10 seconds only', async () => {
  const { result } = await renderHook(() => useSwipeActions(), { wrapper });
  await act(async () => result.current.swipe(job, 'left'));
  await act(async () => void jest.advanceTimersByTime(9_900));
  expect(result.current.last).not.toBeNull();
  await act(async () => void jest.advanceTimersByTime(200));
  expect(result.current.last).toBeNull();
});

test('server failure puts the job back and reports an error', async () => {
  updateJob.mockRejectedValueOnce(new Error('x'));
  const { result } = await renderHook(() => useSwipeActions(), { wrapper });
  await act(async () => result.current.swipe(job, 'left'));
  expect(result.current.dismissed.has('j1')).toBe(false);
  expect(result.current.error).toBeTruthy();
});
