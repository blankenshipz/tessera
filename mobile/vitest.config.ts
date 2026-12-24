import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';

const stub = (name: string) => fileURLToPath(new URL(`./test/stubs/${name}`, import.meta.url));

export default defineConfig({
  // The Expo base tsconfig keeps JSX for Metro, so the transform is chosen here.
  oxc: { jsx: { runtime: 'automatic' } },
  resolve: {
    alias: [
      { find: /^react-native$/, replacement: stub('react-native.tsx') },
      { find: /^react-native-safe-area-context$/, replacement: stub('safe-area.tsx') },
      { find: /^@react-native-async-storage\/async-storage$/, replacement: stub('async-storage.ts') },
      { find: /^expo\/fetch$/, replacement: stub('expo-fetch.ts') },
      { find: /^(expo-[a-z-]+)$/, replacement: `${stub('')}$1.ts` },
    ],
  },
  test: { environment: 'node', include: ['test/**/*.test.{ts,tsx}'], pool: 'forks', maxWorkers: 2, testTimeout: 15000 },
});
