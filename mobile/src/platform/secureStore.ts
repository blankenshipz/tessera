import * as SecureStore from 'expo-secure-store';
import { isExpoGo } from './build';
import type { SecureStorage } from './types';

/** The only place a bearer token is stored. Items never leave this device. */
export const secure: SecureStorage = {
  get: key => SecureStore.getItemAsync(key),
  set: (key, value, { requireAuthentication }) => SecureStore.setItemAsync(key, value, {
    keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
    ...(requireAuthentication ? { requireAuthentication: true, authenticationPrompt: 'Unlock your Tessera credential' } : {}),
  }),
  remove: key => SecureStore.deleteItemAsync(key),
  canAuthenticate: () => !isExpoGo && SecureStore.canUseBiometricAuthentication(),
};
