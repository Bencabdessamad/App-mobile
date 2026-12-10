import { Pressable, StyleSheet, Text } from 'react-native';
import Animated, { FadeInDown, FadeOutDown } from 'react-native-reanimated';

import type { LastSwipe } from '@/hooks/useJobs';
import { radius, spacing, useTheme } from '@/theme';

export function UndoToast({ last, error, onUndo, onDismissError }: { last: LastSwipe | null; error: string | null; onUndo: () => void; onDismissError: () => void }) {
  const t = useTheme();
  if (error) {
    return (
      <Animated.View entering={FadeInDown} exiting={FadeOutDown} style={[styles.toast, { backgroundColor: t.danger }]}>
        <Text style={styles.text}>{error}</Text>
        <Pressable onPress={onDismissError} accessibilityRole="button">
          <Text style={styles.action}>OK</Text>
        </Pressable>
      </Animated.View>
    );
  }
  if (!last) return null;
  return (
    <Animated.View entering={FadeInDown} exiting={FadeOutDown} style={[styles.toast, { backgroundColor: t.text }]}>
      <Text style={[styles.text, { color: t.background }]} numberOfLines={1}>
        {last.direction === 'right' ? 'Gardée' : 'Archivée'} · {last.job.title}
      </Text>
      <Pressable onPress={onUndo} accessibilityRole="button" accessibilityLabel="Annuler">
        <Text style={[styles.action, { color: t.primary }]}>ANNULER</Text>
      </Pressable>
    </Animated.View>
  );
}

const styles = StyleSheet.create({
  toast: { position: 'absolute', left: spacing.lg, right: spacing.lg, bottom: spacing.lg, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: spacing.md, padding: spacing.lg, borderRadius: radius.md, elevation: 6 },
  text: { flex: 1, color: '#fff', fontSize: 14 },
  action: { color: '#fff', fontWeight: '800', fontSize: 13 },
});
