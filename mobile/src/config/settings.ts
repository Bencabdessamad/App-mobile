import AsyncStorage from '@react-native-async-storage/async-storage';
import * as SecureStore from 'expo-secure-store';

const URL_KEY = 'jobhunter.backendUrl';
const TOKEN_KEY = 'jobhunter.apiToken';

export interface StoredSettings {
  baseUrl: string;
  token: string;
}

export async function loadSettings(): Promise<StoredSettings | null> {
  const [baseUrl, token] = await Promise.all([AsyncStorage.getItem(URL_KEY), SecureStore.getItemAsync(TOKEN_KEY)]);
  if (!baseUrl || !token) return null;
  return { baseUrl, token };
}

export async function loadBaseUrl(): Promise<string> {
  return (await AsyncStorage.getItem(URL_KEY)) ?? '';
}

export async function saveSettings(settings: StoredSettings): Promise<void> {
  await AsyncStorage.setItem(URL_KEY, settings.baseUrl);
  await SecureStore.setItemAsync(TOKEN_KEY, settings.token);
}

export async function clearToken(): Promise<void> {
  await SecureStore.deleteItemAsync(TOKEN_KEY);
}
