import { fetch } from 'expo/fetch';
import type { FetchImpl } from '../api/client';

/** Native networking adds no Origin header, so the control plane can be called directly. */
export const fetchImpl: FetchImpl = (url, init) => fetch(url, init);
