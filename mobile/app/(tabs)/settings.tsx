import { useQueryClient } from '@tanstack/react-query';
import { Pressable, StyleSheet, Text, View } from 'react-native';

import { useSession } from '@/config/session';
import { radius, spacing, useTheme } from '@/theme';

export default function SettingsScreen() {
  const t = useTheme();
  const { baseUrl, disconnect } = useSession();
  const client = useQueryClient();
  return (
    <View style={[styles.container, { backgroundColor: t.background }]}>
      <View style={[styles.card, { backgroundColor: t.surface, borderColor: t.border }]}>
        <Text style={[styles.label, { color: t.textMuted }]}>Serveur</Text>
        <Text style={{ color: t.text }} selectable>{baseUrl}</Text>
      </View>
      <Pressable
        accessibilityRole="button"
        onPress={() => {
          client.clear();
          void disconnect();
        }}
        style={[styles.button, { borderColor: t.danger }]}
      >
        <Text style={{ color: t.danger, fontWeight: '700' }}>Modifier / déconnecter</Text>
      </Pressable>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, padding: spacing.lg, gap: spacing.lg },
  card: { padding: spacing.lg, borderRadius: radius.lg, borderWidth: StyleSheet.hairlineWidth, gap: spacing.xs },
  label: { fontSize: 13, fontWeight: '600' },
  button: { padding: spacing.lg, borderRadius: radius.pill, borderWidth: 1, alignItems: 'center' },
});
