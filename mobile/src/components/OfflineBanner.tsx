import NetInfo from '@react-native-community/netinfo';
import { useEffect, useState } from 'react';
import { StyleSheet, Text } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { spacing, useTheme } from '@/theme';

export function OfflineBanner() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const [offline, setOffline] = useState(false);

  useEffect(() => NetInfo.addEventListener((s) => setOffline(s.isConnected === false)), []);

  if (!offline) return null;
  return (
    <Text style={[styles.banner, { backgroundColor: t.warning, paddingTop: insets.top + spacing.xs }]} accessibilityRole="alert">
      Hors ligne — les données affichées peuvent être obsolètes
    </Text>
  );
}

const styles = StyleSheet.create({
  banner: { color: '#000', textAlign: 'center', fontSize: 12, fontWeight: '600', paddingBottom: spacing.xs },
});
