import type { ReactNode } from 'react';
import { View } from 'react-native';

/** Buttons that wrap onto further lines on a narrow screen. */
export function Actions({ children }: { children: ReactNode }) {
  return <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>{children}</View>;
}
