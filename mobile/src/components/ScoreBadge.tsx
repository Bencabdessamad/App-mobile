import { StyleSheet, Text, View } from 'react-native';

import type { Recommendation } from '@/api/types';
import { radius, useTheme } from '@/theme';

export const RECOMMENDATION_LABEL: Record<Recommendation, string> = {
  strong_match: 'Très bon match',
  possible_match: 'Match possible',
  weak_match: 'Match faible',
  insufficient_information: 'Informations insuffisantes',
};

export function ScoreBadge({ score }: { score: number | null }) {
  const t = useTheme();
  if (score === null) {
    return (
      <View style={[styles.badge, { backgroundColor: t.surfaceAlt }]}>
        <Text style={[styles.text, { color: t.textMuted }]}>Non évalué</Text>
      </View>
    );
  }
  const color = score >= 75 ? t.success : score >= 50 ? t.warning : t.danger;
  return (
    <View style={[styles.badge, { backgroundColor: t.surfaceAlt, borderColor: color }]} accessibilityLabel={`Score ${score} sur 100`}>
      <Text style={[styles.text, { color }]}>{score}/100</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  badge: { paddingHorizontal: 10, paddingVertical: 4, borderRadius: radius.pill, borderWidth: 1, borderColor: 'transparent' },
  text: { fontSize: 12, fontWeight: '700' },
});
