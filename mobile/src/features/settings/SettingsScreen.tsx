import { useStore } from '../../core/store';
import { AUTO_LOCK_CHOICES, POLL_CHOICES } from '../../session/settings';
import { useApp } from '../../ui/AppContext';
import { Choices } from '../../ui/Field';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function SettingsScreen() {
  const { settings, workspace } = useApp(); const { pollSeconds, autoLockMinutes } = useStore(settings.settings);
  return (
    <Screen>
      <Choices label="Refresh interval" chosen={[String(pollSeconds)]} options={POLL_CHOICES.map(value => ({ value: String(value), label: value ? `Every ${value} seconds` : 'Off' }))}
        onToggle={value => void workspace.guarded(() => settings.update({ pollSeconds: Number(value) }))} />
      <Text variant="muted">Only the visible screen refreshes, and only while the app is open.</Text>
      <Choices label="Lock after time in the background" chosen={[String(autoLockMinutes)]} options={AUTO_LOCK_CHOICES.map(value => ({ value: String(value), label: value ? `${value} minute${value === 1 ? '' : 's'}` : 'Never' }))}
        onToggle={value => void workspace.guarded(() => settings.update({ autoLockMinutes: Number(value) }))} />
    </Screen>
  );
}
