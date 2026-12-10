import { useLocalSearchParams } from 'expo-router';
import { ActivityIndicator, Linking, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';

import { ErrorState, LoadingState } from '@/components/States';
import { RECOMMENDATION_LABEL, ScoreBadge } from '@/components/ScoreBadge';
import { useComputeScore, useJob, useScoring } from '@/hooks/useJobs';
import { errorMessage } from '@/api/errors';
import { radius, spacing, useTheme } from '@/theme';

function Section({ title, items, color }: { title: string; items: string[]; color?: string }) {
  const t = useTheme();
  if (items.length === 0) return null;
  return (
    <View style={[styles.card, { backgroundColor: t.surface, borderColor: t.border }]}>
      <Text style={[styles.sectionTitle, { color: color ?? t.text }]}>{title}</Text>
      {items.map((item, i) => (
        <Text key={`${i}-${item}`} style={{ color: t.text }}>
          • {item}
        </Text>
      ))}
    </View>
  );
}

function Chips({ title, items, color }: { title: string; items: string[]; color: string }) {
  const t = useTheme();
  if (items.length === 0) return null;
  return (
    <View style={[styles.card, { backgroundColor: t.surface, borderColor: t.border }]}>
      <Text style={[styles.sectionTitle, { color: t.text }]}>{title}</Text>
      <View style={styles.chips}>
        {items.map((item) => (
          <Text key={item} style={[styles.chip, { borderColor: color, color }]}>
            {item}
          </Text>
        ))}
      </View>
    </View>
  );
}

export default function JobDetail() {
  const t = useTheme();
  const { id } = useLocalSearchParams<{ id: string }>();
  const job = useJob(id);
  const scoring = useScoring(id);
  const compute = useComputeScore(id);

  if (job.isPending) return <LoadingState />;
  if (job.isError) return <ErrorState error={job.error} onRetry={() => job.refetch()} />;

  const j = job.data;
  const s = scoring.data;

  return (
    <ScrollView style={{ backgroundColor: t.background }} contentContainerStyle={styles.container}>
      <Text style={[styles.title, { color: t.text }]}>{j.title}</Text>
      <Text style={[styles.company, { color: t.primary }]}>{j.company}</Text>
      <Text style={{ color: t.textMuted }}>
        {[j.location, j.employment_type?.replace('_', ' '), j.salary].filter(Boolean).join(' · ')}
      </Text>

      <View style={[styles.card, { backgroundColor: t.surface, borderColor: t.border }]}>
        <Text style={[styles.sectionTitle, { color: t.text }]}>Compatibilité</Text>
        {scoring.isPending ? (
          <ActivityIndicator color={t.primary} />
        ) : scoring.isError ? (
          <ErrorState error={scoring.error} onRetry={() => scoring.refetch()} />
        ) : s && s.scored ? (
          <View style={{ gap: spacing.sm }}>
            <View style={styles.scoreRow}>
              <ScoreBadge score={s.score} />
              {s.confidence !== null ? <Text style={{ color: t.textMuted }}>Confiance {Math.round(s.confidence * 100)} %</Text> : null}
            </View>
            {s.recommendation ? <Text style={{ color: t.text, fontWeight: '600' }}>{RECOMMENDATION_LABEL[s.recommendation]}</Text> : null}
            {s.summary ? <Text style={{ color: t.text }}>{s.summary}</Text> : null}
            {s.is_stale ? <Text style={{ color: t.warning }}>Score à recalculer (profil ou offre modifié).</Text> : null}
          </View>
        ) : (
          <View style={{ gap: spacing.sm }}>
            <Text style={{ color: t.textMuted }}>Cette offre n’a pas encore de score.</Text>
          </View>
        )}
        {scoring.isSuccess && (!s?.scored || s.is_stale) && !s?.manual_score ? (
          <Pressable
            onPress={() => compute.mutate()}
            disabled={compute.isPending}
            accessibilityRole="button"
            style={[styles.button, { backgroundColor: t.primary, opacity: compute.isPending ? 0.6 : 1 }]}
          >
            {compute.isPending ? <ActivityIndicator color={t.onPrimary} /> : <Text style={{ color: t.onPrimary, fontWeight: '700' }}>{s?.scored ? 'Recalculer le score' : 'Calculer le score'}</Text>}
          </Pressable>
        ) : null}
        {compute.isError ? <Text style={{ color: t.danger }}>{errorMessage(compute.error)}</Text> : null}
        {compute.data?.item.outcome === 'failed' ? <Text style={{ color: t.danger }}>Le calcul a échoué.</Text> : null}
      </View>

      {s?.scored ? (
        <>
          <Chips title="Compétences correspondantes" items={s.matching_skills} color={t.success} />
          <Chips title="Compétences manquantes" items={s.missing_skills} color={t.warning} />
          <Section title="Points forts" items={s.strengths} color={t.success} />
          <Section title="Points d’attention" items={s.concerns} color={t.warning} />
        </>
      ) : null}

      <View style={[styles.card, { backgroundColor: t.surface, borderColor: t.border }]}>
        <Text style={[styles.sectionTitle, { color: t.text }]}>Description</Text>
        <Text style={{ color: t.text, lineHeight: 21 }} selectable>
          {j.description?.trim() || 'Aucune description.'}
        </Text>
      </View>

      {j.source_url ? (
        <Pressable onPress={() => void Linking.openURL(j.source_url as string)} accessibilityRole="link">
          <Text style={{ color: t.primary, fontWeight: '600' }}>Voir l’annonce d’origine</Text>
        </Pressable>
      ) : null}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { padding: spacing.lg, gap: spacing.md, paddingBottom: spacing.xl * 2 },
  title: { fontSize: 24, fontWeight: '800' },
  company: { fontSize: 16, fontWeight: '600' },
  card: { borderRadius: radius.lg, borderWidth: StyleSheet.hairlineWidth, padding: spacing.lg, gap: spacing.sm },
  sectionTitle: { fontSize: 16, fontWeight: '700' },
  scoreRow: { flexDirection: 'row', alignItems: 'center', gap: spacing.md },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: spacing.sm },
  chip: { borderWidth: 1, borderRadius: radius.pill, paddingHorizontal: 10, paddingVertical: 4, fontSize: 12, overflow: 'hidden' },
  button: { marginTop: spacing.sm, padding: spacing.md, borderRadius: radius.pill, alignItems: 'center' },
});
