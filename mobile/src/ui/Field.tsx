import { Pressable, TextInput, View } from 'react-native';
import { togglePicked, type FieldSpec, type Option } from './form';
import { HIDDEN } from './hidden';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

/** Stays an element of its own: a hint can be turned off, so it must not be the only way to hear an error. Help text follows the same rule. */
function FieldError({ text }: { text: string }) {
  return <View accessibilityLiveRegion="polite"><Text variant="error">{text}</Text></View>;
}

export function Input({ label, value, onChange, multiline = false, secret = false, numeric = false, disabled = false, maxLength, error, help }: {
  label: string; value: string; onChange: (value: string) => void; multiline?: boolean; secret?: boolean; numeric?: boolean; disabled?: boolean;
  maxLength?: number | undefined; error?: string | null | undefined; help?: string | undefined;
}) {
  const theme = useTheme();
  return (
    <View style={{ gap: 4 }}>
      <View {...HIDDEN}><Text variant="label">{label}</Text></View>
      <TextInput accessibilityLabel={label} value={value} onChangeText={onChange} editable={!disabled} multiline={multiline && !secret} secureTextEntry={secret}
        autoCorrect={false} autoCapitalize="none" autoComplete="off" textContentType="none" importantForAutofill="no" spellCheck={false}
        {...(numeric ? { keyboardType: 'numeric' as const } : {})} {...(maxLength ? { maxLength } : {})}
        style={{ minHeight: multiline ? 88 : 44, padding: 10, borderWidth: 1, borderRadius: 8, borderColor: error ? theme.warning : theme.border,
          color: disabled ? theme.muted : theme.text, backgroundColor: disabled ? theme.subtle : theme.surface, textAlignVertical: multiline ? 'top' : 'center' }} />
      {help ? <Text variant="muted">{help}</Text> : null}
      {error ? <FieldError text={error} /> : null}
    </View>
  );
}

/** Single or multiple choice. `chosen` holds the selected values. */
export function Choices({ label, options, chosen, onToggle, multiple = false, disabled = false, error, help }: {
  label: string; options: readonly Option[]; chosen: string[]; onToggle: (value: string) => void; multiple?: boolean; disabled?: boolean; error?: string | null | undefined;
  help?: string | undefined;
}) {
  const theme = useTheme();
  return (
    <View {...(multiple ? {} : { accessibilityRole: 'radiogroup' as const })} style={{ gap: 6 }}>
      <Text variant="label">{label}</Text>
      {options.length ? options.map(option => {
        const selected = chosen.includes(option.value); const off = disabled || !!option.disabled;
        return (
          <Pressable key={option.value} disabled={off} accessibilityRole={multiple ? 'checkbox' : 'radio'} accessibilityLabel={`${label}: ${option.label}`}
            accessibilityState={{ checked: selected, disabled: off }} onPress={() => onToggle(option.value)}
            style={{ minHeight: 44, justifyContent: 'center', paddingHorizontal: 12, paddingVertical: 8, borderWidth: 1, borderRadius: 8,
              borderColor: selected ? theme.accent : theme.border, backgroundColor: selected ? theme.selected : off ? theme.subtle : theme.surface }}>
            <Text variant="muted" color={selected ? theme.accent : option.disabled ? theme.muted : theme.text}>{`${selected ? '●' : '○'} ${option.label}`}</Text>
          </Pressable>
        );
      }) : help ? null : <Text variant="muted">Nothing to choose from.</Text>}
      {help ? <Text variant="muted">{help}</Text> : null}
      {error ? <FieldError text={error} /> : null}
    </View>
  );
}

export function Field({ spec, value, onChange, error }: { spec: FieldSpec; value: string; onChange: (value: string) => void; error?: string | undefined }) {
  if (spec.kind === 'select') return <Choices label={spec.label} options={spec.options ?? []} chosen={[value]} onToggle={onChange} help={spec.help} error={error} />;
  if (spec.kind === 'choices') {
    return <Choices multiple label={spec.label} options={spec.options ?? []} chosen={value.split('\n')} onToggle={option => onChange(togglePicked(value, option))} help={spec.help} error={error} />;
  }
  return <Input label={spec.label} value={value} onChange={onChange} multiline={spec.kind === 'multiline'} numeric={spec.kind === 'integer' || spec.kind === 'number'}
    maxLength={spec.maxLength} help={spec.help} error={error} />;
}
