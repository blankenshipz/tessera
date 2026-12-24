import { expect, it } from 'vitest';
import { PALETTES } from '../../src/session/settings';
import { resolveScheme, resolveTheme, type Theme } from '../../src/ui/theme/palettes';

const TOKENS: (keyof Theme)[] = ['text', 'canvas', 'surface', 'subtle', 'muted', 'border', 'accent', 'onAccent', 'selected', 'warning', 'warningBg', 'bar', 'barText', 'barMuted', 'barHover'];
const luminance = (hex: string) => { const [r, g, b] = [1, 3, 5].map(at => parseInt(hex.slice(at, at + 2), 16) / 255).map(value => (value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)); return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!; };
const contrast = (left: string, right: string) => { const [low, high] = [luminance(left), luminance(right)].sort((a, b) => a - b); return (high! + 0.05) / (low! + 0.05); };
/** Every text and background pair the components use. */
const PAIRS: [keyof Theme, keyof Theme][] = [['text', 'canvas'], ['text', 'surface'], ['text', 'subtle'], ['text', 'selected'], ['text', 'warningBg'], ['muted', 'canvas'], ['muted', 'surface'], ['muted', 'subtle'], ['accent', 'surface'], ['accent', 'selected'],
  ['accent', 'canvas'], ['onAccent', 'accent'], ['warning', 'canvas'], ['warning', 'surface'], ['warning', 'warningBg'], ['barText', 'bar'], ['barMuted', 'bar']];
for (const palette of PALETTES) for (const scheme of ['light', 'dark'] as const) it(`${palette} ${scheme} defines every token legibly`, () => {
  const theme = resolveTheme(palette, scheme); expect(Object.keys(theme).sort()).toEqual([...TOKENS].sort()); for (const name of TOKENS) expect(theme[name]).toMatch(/^#[0-9a-f]{6}$/);
  for (const [front, back] of PAIRS) expect(contrast(theme[front], theme[back]), `${front} on ${back}`).toBeGreaterThanOrEqual(4.5);
});
it('follows the system only in system mode', () => { expect([resolveScheme('system', 'dark'), resolveScheme('system', null), resolveScheme('light', 'dark'), resolveScheme('dark', 'light')]).toEqual(['dark', 'light', 'light', 'dark']); });
