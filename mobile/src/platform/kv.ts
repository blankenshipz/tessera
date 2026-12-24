import AsyncStorage from '@react-native-async-storage/async-storage';
import { hasTokenRun } from '../core/redact';
import type { KeyValue } from './types';

/** Non-secret preferences and profile metadata only. */
export const kv: KeyValue = {
  get: key => AsyncStorage.getItem(key),
  async set(key, value) {
    if (hasTokenRun(value)) throw new Error('Refusing to store a value that looks like a credential.');
    await AsyncStorage.setItem(key, value);
  },
  remove: key => AsyncStorage.removeItem(key),
};
