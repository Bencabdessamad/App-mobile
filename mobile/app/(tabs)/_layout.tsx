import { Ionicons } from '@expo/vector-icons';
import { Tabs } from 'expo-router';

import { useTheme } from '@/theme';

export default function TabsLayout() {
  const t = useTheme();
  return (
    <Tabs
      screenOptions={{
        headerStyle: { backgroundColor: t.surface },
        headerTintColor: t.text,
        tabBarActiveTintColor: t.primary,
        tabBarInactiveTintColor: t.textMuted,
        tabBarStyle: { backgroundColor: t.surface, borderTopColor: t.border },
      }}
    >
      <Tabs.Screen name="index" options={{ title: 'Accueil', tabBarIcon: (p) => <Ionicons name="home" color={p.color as string} size={p.size} /> }} />
      <Tabs.Screen name="jobs" options={{ title: 'Offres', tabBarIcon: (p) => <Ionicons name="briefcase" color={p.color as string} size={p.size} /> }} />
      <Tabs.Screen name="settings" options={{ title: 'Réglages', tabBarIcon: (p) => <Ionicons name="settings" color={p.color as string} size={p.size} /> }} />
    </Tabs>
  );
}
