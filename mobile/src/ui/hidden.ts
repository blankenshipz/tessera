/** For visible text that its control already speaks: hides it from VoiceOver and TalkBack. */
export const HIDDEN = { accessibilityElementsHidden: true, importantForAccessibility: 'no-hide-descendants' } as const;
