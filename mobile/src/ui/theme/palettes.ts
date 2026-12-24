import type { Appearance } from '../../session/settings';

/** Tokens ported from desktop/style.css. */
export interface Theme {
  text: string; canvas: string; surface: string; subtle: string; muted: string; border: string;
  accent: string; onAccent: string; selected: string; warning: string; warningBg: string;
  bar: string; barText: string; barMuted: string; barHover: string;
}
type Scheme = 'light' | 'dark';
type Palette = Appearance['palette'];

const BASE: Record<Scheme, Omit<Theme, 'accent' | 'selected' | 'bar' | 'barMuted' | 'barHover'>> = {
  light: { text: '#27242c', canvas: '#f8f7fa', surface: '#ffffff', subtle: '#f1eff4', muted: '#625e6b', border: '#dedbe4',
    onAccent: '#ffffff', warning: '#78501d', warningBg: '#fff3dc', barText: '#f6eefb' },
  dark: { text: '#f0edf4', canvas: '#19171e', surface: '#242129', subtle: '#2e2a35', muted: '#bbb4c6', border: '#48404f',
    onAccent: '#19171e', warning: '#f0c786', warningBg: '#3b3020', barText: '#f6eefb' },
};
const BARS: Record<Palette, Pick<Theme, 'bar' | 'barMuted' | 'barHover'>> = {
  plum: { bar: '#302039', barMuted: '#d6c6e0', barHover: '#493454' },
  lagoon: { bar: '#123b40', barMuted: '#bedbdd', barHover: '#20555c' },
  graphite: { bar: '#282e39', barMuted: '#ced5e0', barHover: '#3c4655' },
};
const ACCENTS: Record<Palette, Record<Scheme, Pick<Theme, 'accent' | 'selected'>>> = {
  plum: { light: { accent: '#68408b', selected: '#eee6f5' }, dark: { accent: '#c6a1e7', selected: '#403149' } },
  lagoon: { light: { accent: '#176c76', selected: '#e0f0f2' }, dark: { accent: '#85d0d8', selected: '#223e42' } },
  graphite: { light: { accent: '#465f8c', selected: '#e7edf6' }, dark: { accent: '#a9c4f2', selected: '#303e55' } },
};

export function resolveTheme(palette: Palette, scheme: Scheme): Theme {
  return { ...BASE[scheme], ...BARS[palette], ...ACCENTS[palette][scheme] };
}
export function resolveScheme(mode: Appearance['mode'], system: string | null | undefined): Scheme {
  return mode === 'system' ? (system === 'dark' ? 'dark' : 'light') : mode;
}
