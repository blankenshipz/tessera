import Constants, { ExecutionEnvironment } from 'expo-constants';

export const isExpoGo = Constants.executionEnvironment === ExecutionEnvironment.StoreClient;
/** Expo Go permits cleartext; other builds only when compiled with the flag. */
export const cleartextBuild = isExpoGo || Constants.expoConfig?.extra?.cleartextBuild === true;
