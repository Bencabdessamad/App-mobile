import { useQuery } from '@tanstack/react-query';
import { useRouter } from 'expo-router';
import { Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';

import { checkHealth } from '@/api/system';
import { ErrorState, LoadingState } from '@/components/States';
import { ScoreBadge } from '@/components/ScoreBadge';
import { useSession } from '@/config/session';
import { useRecentJobs, useScoringStats } from '@/hooks/useJobs';
import { radius, spacing, useTheme } from '@/theme';

function Stat({ label, value }: { label: string; value: string }) {
  const t = useTheme();
  return (
    <View style={[styles.stat, { backgroundColor: t.surface, borderColor: t.border }]}>
      <Text style={[styles.statValue, { color: t.text }]}>{value}</Text>
      <Text style={[styles.statLabel, { color: t.textMuted }]}>{label}</Text>
    </View>
  );
}

export default function Dashboard() {
  const t = useTheme();
  const router = useRouter();
  const { baseUrl } = useSession();
  const stats = useScoringStats();
  const recent = useRecentJobs();
  const health = useQuery({ queryKey: ['health', baseUrl], queryFn: () => checkHealth({ baseUrl, token: null }), retry: false });

  const refreshing = stats.isRefetching || recent.isRefetching;
  const refresh = () => {
    void stats.refetch();
    void recent.refetch();
    void health.refetch();
  };

  if (stats.isPending) return <LoadingState />;
  if (stats.isError) return <ErrorState error={stats.error} onRetry={refresh} />;

  const s = stats.data;
  return (
    <ScrollView style={{ backgroundColor: t.background }} contentContainerStyle={styles.container} refreshControl={<RefreshControl refreshing={refreshing} onRefresh={refresh} />}>
      <View style={styles.statusRow}>
        <View style={[styles.dot, { backgroundColor: health.isError ? t.danger : health.isSuccess ? t.success : t.warning }]} />
        <Text style={{ color: t.textMuted }}>{health.isError ? 'Serveur injoignable' : health.isSuccess ? 'Serveur connecté' : 'Vérification…'}</Text>
      </View>
      <View style={styles.grid}>
        <Stat label="Offres" value={String(s.total_jobs)} />
        <Stat label="Évaluées" value={String(s.scored)} />
        <Stat label="Sans score" value={String(s.unscored)} />
        <Stat label="Score moyen" value={s.average_score === null ? '—' : String(Math.round(s.average_score))} />
      </View>
      <Text style={[styles.section, { color: t.text }]}>Dernières offres</Text>
      {recent.isError ? <ErrorState error={recent.error} onRetry={() => recent.refetch()} /> : null}
      {recent.data?.map((job) => (
        <Pressable
          key={job.id}
          onPress={() => router.push({ pathname: '/job/[id]', params: { id: job.id } })}
          accessibilityRole="button"
          style={[styles.item, { backgroundColor: t.surface, borderColor: t.border }]}
        >
          <View style={{ flex: 1 }}>
            <Text style={[styles.itemTitle, { color: t.text }]} numberOfLines={1}>{job.title}</Text>
            <Text style={{ color: t.textMuted }} numberOfLines={1}>{job.company}</Text>
          </View>
          <ScoreBadge score={job.score} />
        </Pressable>
      ))}
      {recent.data?.length === 0 ? <Text style={{ color: t.textMuted }}>Aucune offre pour le moment.</Text> : null}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { padding: spacing.lg, gap: spacing.md },
  statusRow: { flexDirection: 'row', alignItems: 'center', gap: spacing.sm },
  dot: { width: 10, height: 10, borderRadius: 5 },
  grid: { flexDirection: 'row', flexWrap: 'wrap', gap: spacing.md },
  stat: { flexBasis: '47%', flexGrow: 1, borderRadius: radius.lg, borderWidth: StyleSheet.hairlineWidth, padding: spacing.lg },
  statValue: { fontSize: 28, fontWeight: '800' },
  statLabel: { fontSize: 13 },
  section: { fontSize: 18, fontWeight: '700', marginTop: spacing.md },
  item: { flexDirection: 'row', alignItems: 'center', gap: spacing.md, padding: spacing.lg, borderRadius: radius.md, borderWidth: StyleSheet.hairlineWidth },
  itemTitle: { fontSize: 15, fontWeight: '600' },
});
