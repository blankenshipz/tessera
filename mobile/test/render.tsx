import { act, create, type ReactTestInstance, type ReactTestRenderer } from 'react-test-renderer';
import type { ReactElement } from 'react';
import { afterEach } from 'vitest';
import type { App } from '../src/app';
import { AppProvider } from '../src/ui/AppContext';
import { tick } from './fakes';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/** A tree left mounted would keep its back-button and app-state listeners in the next test. */
const mounted = new Set<ReactTestRenderer>();
afterEach(async () => { for (const renderer of mounted) await act(async () => { renderer.unmount(); }); mounted.clear(); });

const textOf = (node: ReactTestInstance | string): string => (typeof node === 'string' ? node : node.children.map(textOf).join(''));

export async function render(element: ReactElement, app?: App) {
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(app ? <AppProvider value={app}>{element}</AppProvider> : element); await tick(); });
  mounted.add(renderer);
  const { root } = renderer;
  const hosts = (type: string) => root.findAll(node => (node.type as unknown) === type);
  const find = (type: string, label: string) => hosts(type).find(node => node.props.accessibilityLabel === label);
  const need = (type: string, label: string) => {
    const node = find(type, label);
    if (!node) throw new Error(`No ${type} labelled “${label}”. Present: ${hosts(type).map(item => item.props.accessibilityLabel).join(' | ')}`);
    return node;
  };
  return {
    renderer, root, hosts,
    text: () => hosts('Text').map(textOf).join('\n'),
    has: (label: string) => !!find('Pressable', label),
    button: (label: string) => need('Pressable', label), input: (label: string) => need('TextInput', label), toggle: (label: string) => need('Switch', label),
    press: (label: string) => act(async () => {
      const node = need('Pressable', label);
      if (node.props.disabled) throw new Error(`“${label}” is disabled.`);
      void node.props.onPress(); await tick(40);
    }),
    type: (label: string, value: string) => act(async () => { need('TextInput', label).props.onChangeText(value); await tick(); }),
    flip: (label: string, value: boolean) => act(async () => { need('Switch', label).props.onValueChange(value); await tick(); }),
    settle: (work: () => unknown = () => {}) => act(async () => { await work(); await tick(40); }),
    unmount: () => act(async () => { mounted.delete(renderer); renderer.unmount(); }),
  };
}
