/** Declarative forms. Every command form in the app is one of these; the checks here are
 * pure so they can be tested without rendering. Values are always text. */
/** A `disabled` option of a `choices` field is listed but cannot be chosen. */
export interface Option { value: string; label: string; disabled?: boolean }
export type FormValues = Record<string, string>;
export interface FieldSpec {
  name: string; label: string;
  kind: 'text' | 'multiline' | 'integer' | 'number' | 'select' | 'choices';
  required?: boolean; maxLength?: number; min?: number; max?: number; digest?: boolean;
  options?: Option[]; initial?: string; help?: string;
  visible?: (values: FormValues) => boolean;
}
export interface FormSpec {
  title: string; submit: string;
  /** What the command does and does not do. */
  effect?: string[];
  /** The exact records under review. */
  details?: [string, string][];
  fields: FieldSpec[];
  /** When set, a switch with this text must be on before submitting. */
  confirm?: string;
  onSubmit(values: FormValues): Promise<void>;
}

export function initialValues(spec: FormSpec): FormValues {
  return Object.fromEntries(spec.fields.map(field => [field.name, field.initial ?? (field.kind === 'select' ? field.options?.[0]?.value ?? '' : '')]));
}
export function visibleFields(spec: FormSpec, values: FormValues): FieldSpec[] {
  return spec.fields.filter(field => field.visible?.(values) ?? true);
}
/** Chosen identifiers of a `choices` field, which are stored one per line. */
export function picked(values: FormValues, name: string): string[] { return (values[name] ?? '').split('\n').filter(Boolean); }
export function togglePicked(value: string, option: string): string {
  const chosen = value.split('\n').filter(Boolean);
  return (chosen.includes(option) ? chosen.filter(item => item !== option) : [...chosen, option]).join('\n');
}

export function fieldError(field: FieldSpec, raw: string): string | null {
  const value = raw.trim();
  if (!value) return field.required ? `${field.label} is required.` : null;
  if (field.maxLength !== undefined && raw.length > field.maxLength) return `${field.label} may have at most ${field.maxLength} characters.`;
  if (field.digest && !/^[0-9a-f]{64}$/.test(value)) return `${field.label} must be 64 lower-case hex characters.`;
  if (field.kind === 'integer' || field.kind === 'number') {
    const number = Number(value);
    if (field.kind === 'integer' ? !Number.isSafeInteger(number) : !Number.isFinite(number)) {
      return `${field.label} must be a ${field.kind === 'integer' ? 'whole ' : ''}number.`;
    }
    if ((field.min !== undefined && number < field.min) || (field.max !== undefined && number > field.max)) {
      return `${field.label} must be ${field.max === undefined ? `at least ${field.min}` : `from ${field.min ?? 0} to ${field.max}`}.`;
    }
  }
  if (field.kind === 'select' && !field.options?.some(option => option.value === value)) return `Choose a value for ${field.label}.`;
  return null;
}
export function formErrors(spec: FormSpec, values: FormValues): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const field of visibleFields(spec, values)) {
    const error = fieldError(field, values[field.name] ?? '');
    if (error) errors[field.name] = error;
  }
  return errors;
}
