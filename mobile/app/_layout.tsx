import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Stack, useRouter, useSegments } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useEffect, useState } from 'react';
import { GestureHandlerRootView } from 'react-native-gesture-handler';
import { SafeAreaProvider } from 'react-native-safe-area-context';

import { ApiError } from '@/api/errors';
import { OfflineBanner } from '@/components/OfflineBanner';
import { LoadingState } from '@/components/States';
import { SessionProvider, useSession } from '@/config/session';
import { useTheme } from '@/theme';

function Gate() {
  const { state } = useSession();
  const segments = useSegments();
  const router = useRouter();
  const t = useTheme();
  const inSetup = segments[0] === 'setup';

  useEffect(() => {
    if (state === 'setup' && !inSetup) router.replace('/setup');
    if (state === 'ready' && inSetup) router.replace('/');
  }, [state, inSetup, router]);

  if (state === 'loading') return <LoadingState />;
  return (
    <>
      <OfflineBanner />
      <Stack screenOptions={{ headerStyle: { backgroundColor: t.surface }, headerTintColor: t.text, contentStyle: { backgroundColor: t.background } }}>
        <Stack.Screen name="(tabs)" options={{ headerShown: false }} />
        <Stack.Screen name="setup" options={{ headerShown: false }} />
        <Stack.Screen name="job/[id]" options={{ title: 'Offre' }} />
      </Stack>
    </>
  );
}

export default function RootLayout() {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            staleTime: 30_000,
            retry: (count, error) => !(error instanceof ApiError && error.kind !== 'network' && error.kind !== 'timeout' && error.kind !== 'server') && count < 2,
          },
        },
      }),
  );
  return (
    <GestureHandlerRootView style={{ flex: 1 }}>
      <SafeAreaProvider>
        <QueryClientProvider client={client}>
          <SessionProvider>
            <StatusBar style="auto" />
            <Gate />
          </SessionProvider>
        </QueryClientProvider>
      </SafeAreaProvider>
    </GestureHandlerRootView>
  );
}
