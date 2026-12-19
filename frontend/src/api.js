// The one client for the Dishari API.
//
// The base address comes only from VITE_API_BASE. The officer key lives in this module's closure,
// never in React state, browser storage, the URL or history. It is sent as X-Admin-Key only on keyed
// routes, and it is never logged. Errors are plain {status, message} objects.

export const API_BASE = (import.meta.env.VITE_API_BASE || '').replace(/\/+$/, '');
export const CONFIGURED = API_BASE !== '';

const HIDDEN_LIMIT_MS = 15 * 60 * 1000;
export const BOOK_LIMIT_BYTES = 5 * 1024 * 1024;

let officerKey = '';
const listeners = new Set();

function notify(reason) {
  for (const listener of listeners) listener(reason);
}

export function setKey(value) {
  officerKey = typeof value === 'string' ? value.trim() : '';
}

export function clearKey(reason = 'cleared') {
  const had = officerKey !== '';
  officerKey = '';
  if (had || reason !== 'cleared') notify(reason);
}

export function hasKey() {
  return officerKey !== '';
}

/** Called with a reason ('cleared', 'rejected', 'hidden') whenever the key is dropped. */
export function onKeyCleared(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

// Drop the key when the tab has been hidden for 15 minutes, so a shared desk does not keep it.
let hiddenTimer = null;
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      hiddenTimer = setTimeout(() => clearKey('hidden'), HIDDEN_LIMIT_MS);
    } else if (hiddenTimer !== null) {
      clearTimeout(hiddenTimer);
      hiddenTimer = null;
    }
  });
}

function apiError(status, message) {
  return { status, message };
}

async function request(path, { method = 'GET', body, keyed = false, timeoutMs = 30000 } = {}) {
  if (!CONFIGURED) throw apiError(0, 'VITE_API_BASE is not set.');
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (keyed) {
    if (!officerKey) throw apiError(401, 'No key is held.');
    headers['X-Admin-Key'] = officerKey;
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : body,
      cache: 'no-store',
      credentials: 'omit',
      signal: controller.signal,
    });
  } catch (error) {
    throw apiError(0, error?.name === 'AbortError'
      ? 'The Dishari API did not answer in time.'
      : 'The Dishari API could not be reached.');
  } finally {
    clearTimeout(timer);
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) {
    if (response.status === 401 && keyed) clearKey('rejected');
    const message = data && typeof data.error === 'string' ? data.error : `The server answered ${response.status}.`;
    throw apiError(response.status, message);
  }
  return data;
}

const enc = encodeURIComponent;

export function jsonBody(value) {
  return JSON.stringify(value);
}

/** Size in bytes of a request body as it will be sent (UTF-8). */
export function byteLength(text) {
  return new TextEncoder().encode(text).length;
}

export const api = {
  registry: () => request('/registry'),
  listSchemes: () => request('/schemes'),
  getRevision: (schemeId, version) => request(`/schemes/${enc(schemeId)}/${enc(String(version))}`),
  /** body: the JSON text of {book, bank_profile?}, already size-checked by the caller. */
  reviewQueue: () => request('/review/queue'),
  /** Compile an approved circular with the model. The server checks the text against the approved source. */
  compile: (name, sourceText, schemeId) => request('/compile', {
    method: 'POST', body: jsonBody({ name, source_text: sourceText, scheme_id: schemeId }), keyed: true, timeoutMs: 150000,
  }),
  /** Approve as the officer whose key is held. The server refuses the revision's own author (409). */
  approve: (schemeId, version) => request(
    `/schemes/${enc(schemeId)}/${enc(String(version))}/approve`,
    { method: 'POST', body: jsonBody({}), keyed: true },
  ),
  reject: (schemeId, version, reason) => request(
    `/schemes/${enc(schemeId)}/${enc(String(version))}/reject`,
    { method: 'POST', body: jsonBody({ reason }), keyed: true },
  ),
  batch: (schemeId, version, evaluationDate, body) => request(
    `/batch?scheme_a=${enc(schemeId)}&version_a=${enc(String(version))}&evaluation_date=${enc(evaluationDate)}`,
    { method: 'POST', body, timeoutMs: 120000 },
  ),
};

// Officer revisions (writing a rule by hand) are made through the API, not this console.
export const keyedRequest = (path, options = {}) => request(path, { ...options, keyed: true });
