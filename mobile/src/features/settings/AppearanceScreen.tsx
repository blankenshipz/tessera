import { useStore } from '../../core/store';
import { MODES, PALETTES, type Appearance } from '../../session/settings';
import { useApp } from '../../ui/AppContext';
import { Choices } from '../../ui/Field';
import { Screen } from '../../ui/Screen';

const options = (values: readonly string[]) => values.map(value => ({ value, label: value[0]!.toUpperCase() + value.slice(1) }));
export function AppearanceScreen() {
  const { settings, workspace } = useApp(); const { mode, palette } = useStore(settings.appearance);
  const update = (patch: Partial<Appearance>) => void workspace.guarded(() => settings.updateAppearance(patch));
  return (
    <Screen>
      <Choices label="Theme" options={options(MODES)} chosen={[mode]} onToggle={value => update({ mode: value as Appearance['mode'] })} />
      <Choices label="Palette" options={options(PALETTES)} chosen={[palette]} onToggle={value => update({ palette: value as Appearance['palette'] })} />
    </Screen>
  );
}
