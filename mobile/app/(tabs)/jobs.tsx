import { useRouter } from 'expo-router';
import { useMemo } from 'react';
import { ActivityIndicator, RefreshControl, StyleSheet, Text, View } from 'react-native';
import Animated, { LinearTransition } from 'react-native-reanimated';

import type { Job } from '@/api/types';
import { SwipeableJobCard } from '@/components/SwipeableJobCard';
import { EmptyState, ErrorState, LoadingState } from '@/components/States';
import { UndoToast } from '@/components/UndoToast';
import { useNewJobs, useSwipeActions } from '@/hooks/useJobs';
import { spacing, useTheme } from '@/theme';

export default function JobsScreen() {
  const t = useTheme();
  const router = useRouter();
  const actions = useSwipeActions();
  const query = useNewJobs(actions.dismissed.size);

  const jobs = useMemo(() => {
    const seen = new Set<string>();
    const out: Job[] = [];
    for (const page of query.data?.pages ?? []) {
      for (const job of page) {
        if (!seen.has(job.id) && !actions.dismissed.has(job.id)) {
          seen.add(job.id);
          out.push(job);
        }
      }
    }
    return out;
  }, [query.data, actions.dismissed]);

  if (query.isPending) return <LoadingState />;
  if (query.isError && jobs.length === 0) return <ErrorState error={query.error} onRetry={() => query.refetch()} />;

  return (
    <View style={{ flex: 1, backgroundColor: t.background }}>
      <Text style={[styles.hint, { color: t.textMuted }]}>→ garder · ← archiver</Text>
      <Animated.FlatList
        data={jobs}
        keyExtractor={(job) => job.id}
        itemLayoutAnimation={LinearTransition}
        renderItem={({ item }) => (
          <SwipeableJobCard job={item} onSwipe={actions.swipe} onOpen={(job) => router.push({ pathname: '/job/[id]', params: { id: job.id } })} />
        )}
        contentContainerStyle={{ paddingBottom: 96, flexGrow: 1 }}
        refreshControl={<RefreshControl refreshing={query.isRefetching && !query.isFetchingNextPage} onRefresh={() => void query.refetch()} />}
        onEndReachedThreshold={0.5}
        onEndReached={() => {
          if (query.hasNextPage && !query.isFetchingNextPage) void query.fetchNextPage();
        }}
        ListEmptyComponent={<EmptyState title="Tout est trié" message="Aucune nouvelle offre à examiner." />}
        ListFooterComponent={
          <View>
            {query.isFetchingNextPage ? <ActivityIndicator style={{ margin: spacing.lg }} color={t.primary} /> : null}
            {query.isFetchNextPageError ? <Text style={[styles.hint, { color: t.danger }]} onPress={() => void query.fetchNextPage()}>Chargement impossible — toucher pour réessayer</Text> : null}
          </View>
        }
      />
      <UndoToast last={actions.last} error={actions.error} onUndo={actions.undo} onDismissError={actions.clearError} />
    </View>
  );
}

const styles = StyleSheet.create({
  hint: { textAlign: 'center', fontSize: 12, paddingVertical: spacing.sm },
});
