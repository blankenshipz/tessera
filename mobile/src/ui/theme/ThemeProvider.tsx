import { createContext, useContext, useMemo, type ReactNode } from 'react';
import { useColorScheme } from 'react-native';
import type { Appearance } from '../../session/settings';
import { resolveScheme, resolveTheme, type Theme } from './palettes';

const ThemeContext = createContext<Theme>(resolveTheme('plum', 'light'));

export function ThemeProvider({ appearance, children }: { appearance: Appearance; children: ReactNode }) {
  const system = useColorScheme();
  const theme = useMemo(() => resolveTheme(appearance.palette, resolveScheme(appearance.mode, system)), [appearance, system]);
  return <ThemeContext.Provider value={theme}>{children}</ThemeContext.Provider>;
}
export const useTheme = (): Theme => useContext(ThemeContext);
