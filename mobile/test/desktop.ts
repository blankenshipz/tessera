import { existsSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';

const path = (name: string) => fileURLToPath(new URL(`../../desktop/${name}`, import.meta.url));
/** Comparison tests need the desktop sources of this repository; elsewhere they are reported
 * as skipped, never as passed. */
export const hasDesktop = existsSync(path('connection.mjs'));
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export const desktop = (name: string): Promise<any> => import(/* @vite-ignore */ pathToFileURL(path(name)).href);
