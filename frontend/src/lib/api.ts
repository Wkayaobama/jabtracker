// Authenticated access to the backend.
//
// The API token is sent in the Authorization header on every request and is
// never placed in a URL or a cookie. It is kept in sessionStorage (cleared
// when the tab closes) unless the operator opts in to remembering it on this
// device, in which case localStorage is used.

const STORAGE_KEY = 'jabtracker.apiToken';

type Listener = () => void;
const unauthorizedListeners = new Set<Listener>();

function read(storage: Storage): string | null {
  try {
    return storage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function remove(storage: Storage): void {
  try {
    storage.removeItem(STORAGE_KEY);
  } catch {
    /* storage unavailable */
  }
}

export function getToken(): string | null {
  return read(window.sessionStorage) ?? read(window.localStorage);
}

export function setToken(token: string, remember: boolean): void {
  clearToken();
  try {
    (remember ? window.localStorage : window.sessionStorage).setItem(STORAGE_KEY, token);
  } catch {
    /* storage unavailable: the token lives only as long as this page */
  }
}

export function clearToken(): void {
  remove(window.sessionStorage);
  remove(window.localStorage);
}

/** Subscribe to "the backend rejected our token". Returns an unsubscribe. */
export function onUnauthorized(listener: Listener): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

/** `fetch` for /api routes: adds the token and reports rejected tokens. */
export async function apiFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch(input, { ...init, headers });
  if (response.status === 401) {
    clearToken();
    unauthorizedListeners.forEach((listener) => listener());
  }
  return response;
}

export type TokenCheck =
  | { ok: true }
  | { ok: false; reason: 'invalid' | 'not_configured' | 'unreachable'; detail: string };

/** Verify a candidate token without storing it or touching any data. */
export async function checkToken(token: string): Promise<TokenCheck> {
  let response: Response;
  try {
    response = await fetch('/api/auth/check', {
      headers: { Authorization: `Bearer ${token}` },
    });
  } catch {
    return { ok: false, reason: 'unreachable', detail: 'The backend is not reachable.' };
  }
  if (response.ok) return { ok: true };
  let detail = '';
  try {
    detail = (await response.json()).detail ?? '';
  } catch {
    /* non-JSON error body */
  }
  if (response.status === 401) {
    return { ok: false, reason: 'invalid', detail: 'That token was not accepted.' };
  }
  if (response.status === 503) {
    return {
      ok: false,
      reason: 'not_configured',
      detail: detail || 'The backend has no API_TOKEN configured.',
    };
  }
  return {
    ok: false,
    reason: 'unreachable',
    detail: detail || `The backend answered with HTTP ${response.status}.`,
  };
}

/** Download a protected file. A plain link cannot carry the token header. */
export async function downloadFile(path: string, filename: string): Promise<void> {
  const response = await apiFetch(path);
  if (!response.ok) throw new Error(`Download failed (HTTP ${response.status}).`);
  const url = URL.createObjectURL(await response.blob());
  try {
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}
