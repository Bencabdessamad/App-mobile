import { request } from './client';
import type { Job, JobListParams, JobUpdate } from './types';

export const PAGE_SIZE = 20;

export function listJobs(params: JobListParams = {}): Promise<Job[]> {
  return request<Job[]>('/api/v1/jobs', { query: { limit: PAGE_SIZE, ...params } });
}

export function getJob(id: string): Promise<Job> {
  return request<Job>(`/api/v1/jobs/${encodeURIComponent(id)}`);
}

export function updateJob(id: string, patch: JobUpdate): Promise<Job> {
  return request<Job>(`/api/v1/jobs/${encodeURIComponent(id)}`, { method: 'PATCH', body: patch });
}
