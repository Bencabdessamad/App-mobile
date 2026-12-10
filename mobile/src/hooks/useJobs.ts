import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { getJob, listJobs, PAGE_SIZE, updateJob } from '@/api/jobs';
import { computeScore, getScoring, getScoringStats } from '@/api/scoring';
import type { Job, JobUpdate } from '@/api/types';

export const UNDO_WINDOW_MS = 10_000;

export const swipePatch = (direction: 'left' | 'right'): JobUpdate =>
  direction === 'right' ? { is_favorite: true, status: 'reviewed' } : { status: 'archived' };

export const undoPatch = (job: Pick<Job, 'status' | 'is_favorite'>): JobUpdate => ({
  status: job.status,
  is_favorite: job.is_favorite,
});

export function useNewJobs(dismissedCount: number) {
  // Server-side `skip` shifts when swiped jobs leave the `new` filter: compensate.
  const dismissedRef = useRef(dismissedCount);
  useEffect(() => {
    dismissedRef.current = dismissedCount;
  }, [dismissedCount]);
  return useInfiniteQuery({
    queryKey: ['jobs', 'new'],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => listJobs({ status: 'new', skip: pageParam, limit: PAGE_SIZE }),
    getNextPageParam: (last, all) =>
      last.length < PAGE_SIZE ? undefined : Math.max(0, all.reduce((n, p) => n + p.length, 0) - dismissedRef.current),
  });
}

export function useRecentJobs() {
  return useQuery({ queryKey: ['jobs', 'recent'], queryFn: () => listJobs({ limit: 3 }) });
}

export function useJob(id: string) {
  return useQuery({ queryKey: ['job', id], queryFn: () => getJob(id) });
}

export function useScoring(id: string) {
  return useQuery({ queryKey: ['scoring', id], queryFn: () => getScoring(id) });
}

export function useScoringStats() {
  return useQuery({ queryKey: ['scoring', 'stats'], queryFn: getScoringStats });
}

export function useComputeScore(id: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => computeScore(id),
    onSuccess: (response) => {
      if (response.scoring) client.setQueryData(['scoring', id], response.scoring);
      void client.invalidateQueries({ queryKey: ['job', id] });
      void client.invalidateQueries({ queryKey: ['scoring', 'stats'] });
    },
  });
}

export interface LastSwipe {
  job: Job;
  direction: 'left' | 'right';
}

/** Swipe handling: server update on swipe, optimistic removal, undo for 10 s. */
export function useSwipeActions() {
  const client = useQueryClient();
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(new Set());
  const [last, setLast] = useState<LastSwipe | null>(null);
  const [error, setError] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const remove = (id: string) => setDismissed((prev) => new Set(prev).add(id));
  const restore = (id: string) =>
    setDismissed((prev) => {
      const next = new Set(prev);
      next.delete(id);
      return next;
    });

  const swipe = useCallback(
    (job: Job, direction: 'left' | 'right') => {
      setError(null);
      remove(job.id);
      setLast({ job, direction });
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => setLast(null), UNDO_WINDOW_MS);
      // Plain promises (not mutate callbacks): several swipes can be in flight at once.
      updateJob(job.id, swipePatch(direction)).then(
        () => void client.invalidateQueries({ queryKey: ['job', job.id] }),
        () => {
          restore(job.id);
          setLast((current) => (current?.job.id === job.id ? null : current));
          setError('La mise à jour a échoué. L’offre a été remise dans la liste.');
        },
      );
    },
    [client],
  );

  const undo = useCallback(() => {
    if (!last) return;
    const { job } = last;
    if (timer.current) clearTimeout(timer.current);
    setLast(null);
    restore(job.id);
    updateJob(job.id, undoPatch(job)).then(
      () => void client.invalidateQueries({ queryKey: ['job', job.id] }),
      () => {
        remove(job.id);
        setError('Impossible d’annuler : la modification reste appliquée.');
      },
    );
  }, [last, client]);

  const clearError = useCallback(() => setError(null), []);

  return useMemo(() => ({ dismissed, last, error, swipe, undo, clearError }), [dismissed, last, error, swipe, undo, clearError]);
}
