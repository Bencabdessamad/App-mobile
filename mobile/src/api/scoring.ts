import { request, SLOW_TIMEOUT_MS } from './client';
import type { Scoring, ScoringJobResponse, ScoringStats } from './types';

export function getScoring(jobId: string): Promise<Scoring> {
  return request<Scoring>(`/api/v1/scoring/jobs/${encodeURIComponent(jobId)}`);
}

/** Explicit user action only: the backend may call an AI provider. */
export function computeScore(jobId: string): Promise<ScoringJobResponse> {
  return request<ScoringJobResponse>(`/api/v1/scoring/jobs/${encodeURIComponent(jobId)}`, {
    method: 'POST',
    timeoutMs: SLOW_TIMEOUT_MS,
  });
}

export function getScoringStats(): Promise<ScoringStats> {
  return request<ScoringStats>('/api/v1/scoring/stats');
}
