import type { ConfigContext, ExpoConfig } from 'expo/config';

const read = (name: string): string | undefined => process.env[name]?.trim() || undefined;

/** Everything that identifies an account or a published app comes from the environment.
 * Unset values are omitted, or use an example identifier. */
export default ({ config }: ConfigContext): ExpoConfig => {
  const owner = read('EXPO_OWNER');
  const projectId = read('EAS_PROJECT_ID');
  // Release builds block plain HTTP unless this build is compiled to allow it. The app still
  // accepts HTTP only for loopback and literal tailnet addresses.
  const cleartext = read('TESSERA_MOBILE_ALLOW_CLEARTEXT') === '1';
  return {
    ...config,
    name: 'Tessera',
    slug: 'tessera-mobile',
    version: '0.1.0',
    platforms: ['ios', 'android'],
    orientation: 'default',
    userInterfaceStyle: 'automatic',
    icon: './assets/icon.png',
    ...(owner ? { owner } : {}),
    ios: {
      bundleIdentifier: read('TESSERA_MOBILE_IOS_BUNDLE_ID') ?? 'com.example.tessera',
      supportsTablet: true,
      config: { usesNonExemptEncryption: false },
      ...(cleartext ? { infoPlist: { NSAppTransportSecurity: { NSAllowsArbitraryLoads: true } } } : {}),
    },
    android: {
      package: read('TESSERA_MOBILE_ANDROID_PACKAGE') ?? 'com.example.tessera',
      allowBackup: false,
      adaptiveIcon: { foregroundImage: './assets/adaptive-icon.png', backgroundColor: '#302039' },
    },
    plugins: [
      ['expo-secure-store', { faceIDPermission: 'Unlock the credential stored for a Tessera connection.', configureAndroidBackup: false }],
      ['expo-build-properties', { android: { usesCleartextTraffic: cleartext } }],
    ],
    extra: { cleartextBuild: cleartext, ...(projectId ? { eas: { projectId } } : {}) },
  };
};
