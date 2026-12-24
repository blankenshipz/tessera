import { describe, expect, it, vi } from 'vitest';
import { ApiError, MESSAGES } from '../../src/core/errors';
import { fieldError, togglePicked, type FormSpec } from '../../src/ui/form';
import { FormSheet } from '../../src/ui/FormSheet';
import { digest, signedIn } from '../fakes';
import { render } from '../render';

async function open(change: Partial<FormSpec> = {}) {
  const { app } = await signedIn(); const onSubmit = vi.fn(async (_values: Record<string, string>) => {}); const onClose = vi.fn();
  const spec: FormSpec = { title: 'Form', submit: 'Send', effect: ['What it does.'], details: [['Record', 'r1']], onSubmit, fields: [{ name: 'title', label: 'Title', kind: 'text', required: true, maxLength: 5 }, { name: 'kind', label: 'Kind', kind: 'select', options: [{ value: 'a', label: 'A' }, { value: 'b', label: 'B' }] },
    { name: 'extra', label: 'Extra', kind: 'integer', required: true, min: 1, max: 3, visible: values => values.kind === 'b' }, { name: 'many', label: 'Many', kind: 'choices', options: [{ value: 'x', label: 'X' }, { value: 'y', label: 'Y' }] }], ...change };
  return { app, onSubmit, onClose, view: await render(<FormSheet spec={spec} onClose={onClose} />, app) };
}
describe('FormSheet', () => {
  it('shows the effect, the record and only the fields that apply', async () => { const { view } = await open(); for (const text of ['Form', 'What it does.', 'r1', 'Title', 'Many']) expect(view.text()).toContain(text); expect(view.text()).not.toContain('Extra'); await view.press('Kind: B'); expect(view.text()).toContain('Extra'); });
  it('marks invalid fields and sends nothing', async () => { const { view, onSubmit } = await open(); await view.press('Kind: B'); await view.type('Extra', '9'); await view.press('Send'); expect(view.text()).toContain('Title is required.'); expect(view.text()).toContain('Extra must be from 1 to 3.'); expect(onSubmit).not.toHaveBeenCalled(); });
  it('submits the values and closes', async () => { const { view, onSubmit, onClose } = await open(); await view.type('Title', 'abc'); await view.press('Many: X'); await view.press('Many: Y'); await view.press('Many: X'); await view.press('Send'); expect(onSubmit).toHaveBeenCalledExactlyOnceWith({ title: 'abc', kind: 'a', extra: '', many: 'y' }); expect(onClose).toHaveBeenCalledOnce(); });
  it('keeps the values open after a failure', async () => { const { view, onClose } = await open({ onSubmit: async () => { throw new ApiError('unknown_outcome', MESSAGES.unknownOutcome); } }); await view.type('Title', 'abc'); await view.press('Send'); expect(view.text()).toContain(MESSAGES.unknownOutcome); expect(view.input('Title').props.value).toBe('abc'); expect(onClose).not.toHaveBeenCalled(); });
  it('needs the confirmation when there is one', async () => { const { view, onSubmit } = await open({ confirm: 'I checked it.', fields: [] }); expect(view.button('Send').props.disabled).toBe(true); await view.flip('I checked it.', true); await view.press('Send'); expect(onSubmit).toHaveBeenCalledOnce(); });
  it('ignores a second press while sending', async () => { let finish!: () => void; const { view } = await open({ fields: [], onSubmit: () => new Promise<void>(resolve => { finish = resolve; }) }); await view.press('Send'); expect(view.button('Send').props.disabled).toBe(true); await view.settle(() => finish()); expect(view.button('Send').props.disabled).toBe(false); });
});
describe('field checks', () => {
  it.each([[{ kind: 'integer' }, '1.5', 'whole number'], [{ kind: 'number' }, 'x', 'must be a number'], [{ kind: 'number', min: 0 }, '-1', 'at least 0'], [{ kind: 'text', digest: true }, 'ABC', '64 lower-case'], [{ kind: 'text', maxLength: 2 }, 'abc', 'at most 2'], [{ kind: 'select', options: [] }, 'x', 'Choose a value']] as const)('%j refuses %j', (field, value, message) => { expect(fieldError({ name: 'f', label: 'F', ...field } as never, value)).toContain(message); });
  it('accepts good values and empty optional ones', () => { expect([fieldError({ name: 'f', label: 'F', kind: 'integer', min: 1 }, '3'), fieldError({ name: 'f', label: 'F', kind: 'text', digest: true }, digest()), fieldError({ name: 'f', label: 'F', kind: 'integer' }, ' ')]).toEqual([null, null, null]); expect(togglePicked('a\nb', 'a')).toBe('b'); });
});
