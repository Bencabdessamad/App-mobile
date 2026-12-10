import AsyncStorage from '@react-native-async-storage/async-storage';

import { clearToken, loadSettings, saveSettings } from '@/config/settings';

const mockSecure = new Map<string, string>();
jest.mock('expo-secure-store', () => ({
  getItemAsync: jest.fn(async (k: string) => mockSecure.get(k) ?? null),
  setItemAsync: jest.fn(async (k: string, v: string) => void mockSecure.set(k, v)),
  deleteItemAsync: jest.fn(async (k: string) => void mockSecure.delete(k)),
}));

beforeEach(async () => {
  mockSecure.clear();
  await AsyncStorage.clear();
});

test('token is stored only in SecureStore, URL only in AsyncStorage', async () => {
  await saveSettings({ baseUrl: 'https://h.example', token: 'tok-abc' });
  expect([...mockSecure.values()]).toEqual(['tok-abc']);
  const keys = await AsyncStorage.getAllKeys();
  const values = await AsyncStorage.multiGet(keys);
  expect(JSON.stringify(values)).not.toContain('tok-abc');
  expect(JSON.stringify(values)).toContain('https://h.example');
});

test('settings survive a restart (reload from storage)', async () => {
  await saveSettings({ baseUrl: 'https://h.example', token: 'tok-abc' });
  expect(await loadSettings()).toEqual({ baseUrl: 'https://h.example', token: 'tok-abc' });
});

test('returns null without token, clearToken removes it', async () => {
  await saveSettings({ baseUrl: 'https://h.example', token: 'tok-abc' });
  await clearToken();
  expect(await loadSettings()).toBeNull();
});
