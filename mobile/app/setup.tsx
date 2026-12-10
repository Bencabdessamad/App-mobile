import { useEffect, useState } from 'react';
import { ActivityIndicator, KeyboardAvoidingView, Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { ApiError, errorMessage } from '@/api/errors';
import { loadBaseUrl } from '@/config/settings';
import { useSession } from '@/config/session';
import { radius, spacing, useTheme } from '@/theme';

export default function SetupScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const { connect } = useSession();
  const [url, setUrl] = useState('');
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void loadBaseUrl().then((saved) => saved && setUrl(saved));
  }, []);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await connect(url, token);
      setToken('');
    } catch (e) {
      setError(
        e instanceof ApiError && e.kind === 'unauthorized'
          ? 'Le serveur répond mais refuse ce jeton.'
          : errorMessage(e),
      );
    } finally {
      setBusy(false);
    }
  };

  const valid = /^https?:\/\/.+/i.test(url.trim()) && token.trim().length > 0;
  const input = [styles.input, { backgroundColor: t.surface, borderColor: t.border, color: t.text }];

  return (
    <KeyboardAvoidingView style={{ flex: 1, backgroundColor: t.background }} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <ScrollView contentContainerStyle={[styles.container, { paddingTop: insets.top + spacing.xl }]} keyboardShouldPersistTaps="handled">
        <Text style={[styles.title, { color: t.text }]}>JobHunter</Text>
        <Text style={[styles.subtitle, { color: t.textMuted }]}>Connectez l’application à votre serveur personnel.</Text>

        <Text style={[styles.label, { color: t.textMuted }]}>URL du serveur</Text>
        <TextInput
          style={input}
          value={url}
          onChangeText={setUrl}
          placeholder="https://machine.tailnet.ts.net"
          placeholderTextColor={t.textMuted}
          autoCapitalize="none"
          autoCorrect={false}
          keyboardType="url"
          accessibilityLabel="URL du serveur"
        />
        <Text style={[styles.label, { color: t.textMuted }]}>Jeton d’accès</Text>
        <TextInput
          style={input}
          value={token}
          onChangeText={setToken}
          placeholder="Jeton personnel"
          placeholderTextColor={t.textMuted}
          secureTextEntry
          autoCapitalize="none"
          autoCorrect={false}
          textContentType="password"
          accessibilityLabel="Jeton d’accès"
        />
        {error ? <Text style={[styles.error, { color: t.danger }]}>{error}</Text> : null}
        <Pressable
          onPress={submit}
          disabled={!valid || busy}
          accessibilityRole="button"
          style={[styles.button, { backgroundColor: t.primary, opacity: !valid || busy ? 0.5 : 1 }]}
        >
          {busy ? <ActivityIndicator color={t.onPrimary} /> : <Text style={{ color: t.onPrimary, fontWeight: '700' }}>Tester et enregistrer</Text>}
        </Pressable>
        <View>
          <Text style={[styles.hint, { color: t.textMuted }]}>
            Android exige HTTPS hors localhost (ex. tailscale serve). Le jeton est stocké uniquement dans le coffre sécurisé de l’appareil.
          </Text>
        </View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  container: { padding: spacing.xl, gap: spacing.sm },
  title: { fontSize: 32, fontWeight: '800' },
  subtitle: { fontSize: 15, marginBottom: spacing.lg },
  label: { fontSize: 13, fontWeight: '600', marginTop: spacing.md },
  input: { borderWidth: 1, borderRadius: radius.md, padding: spacing.md, fontSize: 16 },
  error: { fontSize: 14, marginTop: spacing.sm },
  button: { marginTop: spacing.lg, padding: spacing.lg, borderRadius: radius.pill, alignItems: 'center' },
  hint: { fontSize: 12, marginTop: spacing.lg },
});
