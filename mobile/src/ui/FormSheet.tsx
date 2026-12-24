import { useEffect, useRef, useState } from 'react';
import { errorText } from '../core/errors';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { Banner } from './Banner';
import { Button } from './Button';
import { ConfirmSwitch } from './ConfirmSwitch';
import { Field } from './Field';
import { formErrors, initialValues, visibleFields, type FormSpec, type FormValues } from './form';
import { RecordFields } from './RecordFields';
import { SheetFrame } from './SheetFrame';
import { Text } from './Text';

/** Renders any FormSpec. A failed submit keeps the sheet and its values, so a retry after an
 * unknown outcome repeats the same command under the same key. */
export function FormSheet({ spec, onClose }: { spec: FormSpec; onClose: () => void }) {
  const [values, setValues] = useState<FormValues>(() => initialValues(spec));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  const submit = async () => {
    const found = formErrors(spec, values);
    setErrors(found); setFailure(null);
    if (Object.keys(found).length) return;
    try { await spec.onSubmit(values); } catch (error) {
      if (mounted.current) setFailure(errorText(error));
      return;
    }
    if (mounted.current) onClose();
  };
  return (
    <SheetFrame title={spec.title} onClose={onClose}>
      {spec.details?.length ? <RecordFields rows={spec.details} /> : null}
      {spec.effect?.map((line, index) => <Text key={index} variant="muted">{line}</Text>)}
      {visibleFields(spec, values).map(field => (
        <Field key={field.name} spec={field} value={values[field.name] ?? ''} error={errors[field.name]}
          onChange={value => setValues(current => ({ ...current, [field.name]: value }))} />
      ))}
      {spec.confirm ? <ConfirmSwitch label={spec.confirm} value={confirmed} onChange={setConfirmed} /> : null}
      {failure ? <Banner title={failure} /> : null}
      {Object.keys(errors).length ? <Text variant="error">Check the marked fields.</Text> : null}
      <Button title={spec.submit} primary command disabled={!!spec.confirm && !confirmed} onPress={submit} />
      <Button title="Cancel" onPress={onClose} />
    </SheetFrame>
  );
}

export function SheetHost() {
  const { workspace } = useApp();
  const spec = useStore(workspace.sheet);
  return spec ? <FormSheet key={spec.title} spec={spec} onClose={() => { if (workspace.sheet.get() === spec) workspace.sheet.set(null); }} /> : null;
}
