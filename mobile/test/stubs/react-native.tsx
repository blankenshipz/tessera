import { createElement, Fragment, type ReactNode } from 'react';

type Host = (props: Record<string, unknown>) => ReactNode;
/** Host components are plain string elements, so the renderer needs no native code. */
const host = (name: string): Host => name as unknown as Host;
export const View = host('View');
export const Text = host('Text');
export const Pressable = host('Pressable');
export const TextInput = host('TextInput');
export const ScrollView = host('ScrollView');
export const KeyboardAvoidingView = host('KeyboardAvoidingView');
export const Switch = host('Switch');
export const RefreshControl = host('RefreshControl');
export const ActivityIndicator = host('ActivityIndicator');
export const Modal = ({ visible, children }: { visible?: boolean; children?: ReactNode }) => (visible ? createElement(Fragment, null, children) : null);

export const Platform = { OS: 'ios' };
let scheme: 'light' | 'dark' = 'light';
export const setScheme = (next: 'light' | 'dark') => { scheme = next; };
export const useColorScheme = () => scheme;

type Listener = (state: string) => void;
const phases = new Set<Listener>();
export const AppState = { addEventListener: (_event: string, listener: Listener) => { phases.add(listener); return { remove: () => { phases.delete(listener); } }; },
  emit: (state: string) => { for (const listener of [...phases]) listener(state); } };

const backs: (() => boolean)[] = [];
export const BackHandler = { addEventListener: (_event: string, handler: () => boolean) => { backs.push(handler); return { remove: () => { backs.splice(backs.indexOf(handler), 1); } }; },
  press: () => [...backs].reverse().some(handler => handler()) };
