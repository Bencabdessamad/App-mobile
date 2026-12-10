import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react-native';
import React from 'react';

import * as jobsApi from '@/api/jobs';
import * as scoringApi from '@/api/scoring';
import type { Job, Scoring } from '@/api/types';
import JobDetail from '../app/job/[id]';

jest.mock('expo-router', () => ({ useLocalSearchParams: () => ({ id: 'j1' }) }));
jest.mock('@/api/jobs');
jest.mock('@/api/scoring');

const job = { id: 'j1', title: 'Backend Dev', company: 'ACME', description: 'Build APIs', source: 's', score: null } as Job;
const base: Scoring = {
  job_id: 'j1', scored: false, score: null, technical_score: null, confidence: null, recommendation: null,
  eligibility_status: null, eligibility: null, warnings: [], summary: null, matching_skills: [], missing_skills: [],
  strengths: [], concerns: [], scoring_provider: null, scored_at: null, is_stale: false, stale_reasons: [], manual_score: false,
};
const scored: Scoring = {
  ...base, scored: true, score: 82, confidence: 0.7, recommendation: 'strong_match', summary: 'Bon profil',
  matching_skills: ['Python'], missing_skills: ['Go'], strengths: ['FastAPI'], concerns: ['Anglais'],
};

async function renderDetail() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return await render(
    <QueryClientProvider client={client}>
      <JobDetail />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  (jobsApi.getJob as jest.Mock).mockResolvedValue(job);
});

test('absent score: shows an explicit button and never computes automatically', async () => {
  (scoringApi.getScoring as jest.Mock).mockResolvedValue(base);
  await renderDetail();
  const button = await screen.findByText('Calculer le score');
  expect(scoringApi.computeScore).not.toHaveBeenCalled();
  (scoringApi.computeScore as jest.Mock).mockResolvedValue({ item: { outcome: 'scored' }, scoring: scored });
  await fireEvent.press(button);
  await waitFor(() => expect(scoringApi.computeScore).toHaveBeenCalledWith('j1'));
  expect(await screen.findByText('82/100')).toBeTruthy();
  expect(screen.queryByText('Calculer le score')).toBeNull();
});

test('scored job shows confidence, skills, strengths, concerns, recommendation and description', async () => {
  (scoringApi.getScoring as jest.Mock).mockResolvedValue(scored);
  await renderDetail();
  expect(await screen.findByText('82/100')).toBeTruthy();
  expect(screen.getByText('Confiance 70 %')).toBeTruthy();
  expect(screen.getByText('Très bon match')).toBeTruthy();
  expect(screen.getByText('Python')).toBeTruthy();
  expect(screen.getByText('Go')).toBeTruthy();
  expect(screen.getByText('• FastAPI')).toBeTruthy();
  expect(screen.getByText('• Anglais')).toBeTruthy();
  expect(screen.getByText('Build APIs')).toBeTruthy();
  expect(screen.queryByText('Calculer le score')).toBeNull();
  expect(scoringApi.computeScore).not.toHaveBeenCalled();
});
