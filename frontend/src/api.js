// API client. The base URL comes only from VITE_API_URL.
// Applicant facts live in React state for the request only; nothing is
// written to localStorage, sessionStorage or cookies.

import { ApiError } from './errors.js';
import { DEMO_NO_MATCH, MOCK_EVALUATION_DATE, mockApi } from './mock/mockApi.js';

export { ApiError, DEMO_NO_MATCH, MOCK_EVALUATION_DATE };

const API_URL = (import.meta.env.VITE_API_URL || '').replace(/\/+$/, '');
export const MOCK_MODE = import.meta.env.VITE_MOCK === '1' || API_URL === '';

async function request(path, { method = 'GET', body, timeoutMs = 20000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let res;
  try {
    res = await fetch(`${API_URL}${path}`, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      cache: 'no-store',
      credentials: 'omit',
      signal: controller.signal,
    });
  } catch (e) {
    throw new ApiError(e?.name === 'AbortError' ? 'timeout' : 'unreachable');
  } finally {
    clearTimeout(timer);
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) throw new ApiError(res.status, data?.error);
  return data;
}

const realApi = {
  registry: () => request('/registry'),
  listSchemes: () => request('/schemes'),
  getScheme: (id) => request(`/schemes/${encodeURIComponent(id)}`),
  evaluate: (payload) => request('/evaluate', { method: 'POST', body: payload }),
  compile: (payload) => request('/compile', { method: 'POST', body: payload, timeoutMs: 75000 }),
};

export const api = MOCK_MODE ? mockApi : realApi;
