import { useColorScheme } from 'react-native';

export interface Palette {
  background: string;
  surface: string;
  surfaceAlt: string;
  border: string;
  text: string;
  textMuted: string;
  primary: string;
  onPrimary: string;
  success: string;
  warning: string;
  danger: string;
  info: string;
}

const light: Palette = {
  background: '#F4F6FA',
  surface: '#FFFFFF',
  surfaceAlt: '#EEF1F7',
  border: '#E1E6EF',
  text: '#101828',
  textMuted: '#5B6577',
  primary: '#3B5BDB',
  onPrimary: '#FFFFFF',
  success: '#1F9D55',
  warning: '#D97706',
  danger: '#D92D20',
  info: '#0E7490',
};

const dark: Palette = {
  background: '#0B0F1A',
  surface: '#151B2B',
  surfaceAlt: '#1D2538',
  border: '#272F45',
  text: '#F2F4F8',
  textMuted: '#9AA4B8',
  primary: '#7C93FF',
  onPrimary: '#0B0F1A',
  success: '#3DD68C',
  warning: '#F5A524',
  danger: '#F87171',
  info: '#38BDF8',
};

export function useTheme(): Palette {
  return useColorScheme() === 'dark' ? dark : light;
}

export const spacing = { xs: 4, sm: 8, md: 12, lg: 16, xl: 24 } as const;
export const radius = { sm: 8, md: 14, lg: 20, pill: 999 } as const;
