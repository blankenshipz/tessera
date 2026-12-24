export const WHEN_UNLOCKED_THIS_DEVICE_ONLY = 6;
export const items = new Map<string, { value: string; options: Record<string, unknown> }>();
export const getItemAsync = async (key: string) => items.get(key)?.value ?? null;
export const setItemAsync = async (key: string, value: string, options: Record<string, unknown>) => { items.set(key, { value, options }); };
export const deleteItemAsync = async (key: string) => { items.delete(key); };
export const canUseBiometricAuthentication = () => true;
