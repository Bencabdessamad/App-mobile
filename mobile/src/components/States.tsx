import { ActivityIndicator, Pressable, StyleSheet, Text, View } from 'react-native';

import { errorMessage } from '@/api/errors';
import { radius, spacing, useTheme } from '@/theme';

export function LoadingState({ label = 'Chargement…' }: { label?: string }) {
  const t = useTheme();
  return (
    <View style={styles.center} accessibilityRole="progressbar">
      <ActivityIndicator color={t.primary} />
      <Text style={[styles.text, { color: t.textMuted }]}>{label}</Text>
    </View>
  );
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const t = useTheme();
  return (
    <View style={styles.center}>
      <Text style={[styles.title, { color: t.danger }]}>Oups</Text>
      <Text style={[styles.text, { color: t.textMuted }]}>{errorMessage(error)}</Text>
      {onRetry ? (
        <Pressable onPress={onRetry} style={[styles.button, { backgroundColor: t.primary }]} accessibilityRole="button">
          <Text style={{ color: t.onPrimary, fontWeight: '600' }}>Réessayer</Text>
        </Pressable>
      ) : null}
    </View>
  );
}

export function EmptyState({ title, message }: { title: string; message?: string }) {
  const t = useTheme();
  return (
    <View style={styles.center}>
      <Text style={[styles.title, { color: t.text }]}>{title}</Text>
      {message ? <Text style={[styles.text, { color: t.textMuted }]}>{message}</Text> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  center: { flex: 1, alignItems: 'center', justifyContent: 'center', padding: spacing.xl, gap: spacing.sm },
  title: { fontSize: 18, fontWeight: '700' },
  text: { fontSize: 14, textAlign: 'center' },
  button: { marginTop: spacing.md, paddingHorizontal: spacing.xl, paddingVertical: spacing.md, borderRadius: radius.pill },
});
