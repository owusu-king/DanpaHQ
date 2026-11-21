/**
 * Web session handling.
 *
 * The web console is used by landlords, agents and the review team — people at a
 * desk, often for a whole shift. That changes the trade-offs from mobile:
 *
 * - Tokens live in memory, not localStorage. An XSS bug that can read
 *   localStorage owns every session forever; one that has to wait for a
 *   refresh in memory is a much smaller window. The refresh token goes in an
 *   httpOnly cookie set by the API in production.
 * - Refresh is single-flight for the same reason as mobile: a second concurrent
 *   rotation looks like token reuse and would sign the reviewer out mid-decision.
 */

import { apiFetch, ApiFailure, type ApiRequestInit } from "./api";
import { browserApi } from "./apiBase";
import { getWebDeviceContext } from "./device";
import type { Me } from "./session";

type Rotation = { access_token: string; expires_in: number; user?: Me };
let accessToken: string | null = null;
let expiresAt = 0;
let inFlight: Promise<Rotation> | null = null;
let generation = 0;
let loggedOut = false;
export const SESSION_LOGOUT_KEY = "session.logged_out";

/** Lets the session provider react when a later token rotation proves the
 * session has ended. The access-token module has no React dependency, and the
 * provider remains the one place that owns visible authentication state. */
export const SESSION_INVALID_EVENT = "danpahq:session-invalid";

function sessionEnded(): boolean {
  try { return loggedOut || window.localStorage.getItem(SESSION_LOGOUT_KEY) === "1"; }
  catch { return loggedOut; }
}

function endedError() {
  return new ApiFailure({ code: "signed_out", message: "Sign in to continue.", details: {}, requestId: "" }, 401);
}

/**
 * Only an explicit session response can sign someone out. A rejected bearer
 * on a protected endpoint can be stale and does not invalidate the cookie.
 */
export function isSessionRefusal(cause: unknown): boolean {
  return cause instanceof ApiFailure && cause.status === 401
    && ["signed_out", "session_ended"].includes(cause.error.code);
}

function invalidateSession() {
  loggedOut = true;
  clearAccessToken();
  window.dispatchEvent(new Event(SESSION_INVALID_EVENT));
}

/** Explicit logout survives an offline reload even if the HttpOnly cookie remains. */
export async function endSession() {
  const token = accessToken;
  generation += 1;
  loggedOut = true;
  try { window.localStorage.setItem(SESSION_LOGOUT_KEY, "1"); } catch { /* memory still protects this tab */ }
  clearAccessToken();
  // Let any cookie rotation finish before the final cookie deletion.
  await inFlight?.catch(() => undefined);
  // Always ask the server to end the session. Without an access token in
  // memory (a reload, a long idle) the refresh cookie alone names it; leaving
  // it alive would let it sign this browser straight back in.
  await apiFetch("/auth/sign-out/", {
    method: "POST", body: JSON.stringify({}),
    ...(token ? { headers: { Authorization: `Bearer ${token}` } } : {}),
  }).catch(() => undefined);
}

export function setAccessToken(token: string, expiresInSeconds: number) {
  generation += 1;
  loggedOut = false;
  try { window.localStorage.removeItem(SESSION_LOGOUT_KEY); } catch { /* storage optional */ }
  accessToken = token;
  expiresAt = Date.now() + expiresInSeconds * 1000;
}

export function clearAccessToken() {
  accessToken = null;
  expiresAt = 0;
}

/**
 * Rotate the access token, or throw the reason it could not be rotated.
 *
 * It used to flatten every failure to `null`, which threw away the one thing
 * the caller needed to know: whether the server *refused* us or whether we
 * simply could not reach it. Everything downstream then had to guess, and it
 * guessed "signed out" — so an unreachable API logged people out.
 */
async function refresh(includeAccount = false): Promise<Rotation> {
  if (sessionEnded()) throw endedError();
  if (inFlight) return inFlight;
  const started = generation;

  inFlight = Promise.resolve().then(async () => {
    try {
      const rotate = () => {
        if (started !== generation || sessionEnded()) throw endedError();
        return apiFetch<Rotation>(
          includeAccount ? "/auth/refresh/?view=session" : "/auth/refresh/",
          { method: "POST", body: JSON.stringify(getWebDeviceContext()) },
        );
      };
      // The HttpOnly cookie is shared across tabs. Hold the lock until the
      // browser has received its replacement; the server still detects reuse.
      const locks = typeof navigator !== "undefined" ? navigator.locks : undefined;
      const result = await (locks ? locks.request("danpahq:refresh", rotate) : rotate());
      if (started !== generation || sessionEnded()) {
        if (sessionEnded()) await apiFetch("/auth/sign-out/", {
          method: "POST", body: JSON.stringify({}),
          headers: { Authorization: `Bearer ${result.access_token}` },
        }).catch(() => undefined);
        throw endedError();
      }
      accessToken = result.access_token;
      expiresAt = Date.now() + result.expires_in * 1000;
      return result;
    } catch (cause) {
      // Refused: the refresh token is spent, revoked or absent. That is a real
      // sign-out and the memory copy goes with it. Unreachable, malformed and
      // unexpected responses are not, and remain available to their caller.
      if (started === generation && isSessionRefusal(cause)) {
        invalidateSession();
      }
      throw cause;
    } finally {
      inFlight = null;
    }
  });

  return inFlight;
}

/**
 * The current access token, rotating it if it is near expiry.
 *
 * Throws rather than returning null so an ended session and a failed request
 * remain distinguishable.
 */
export async function getAccessToken(): Promise<string> {
  if (sessionEnded()) throw endedError();
  // Refresh a minute early so a token cannot expire mid-request.
  if (accessToken && Date.now() < expiresAt - 60_000) return accessToken;
  return (await refresh()).access_token;
}

/** Rotate now, whatever the clock says. Single-flight, like every refresh. */
export async function forceRefresh(rejectedToken?: string): Promise<string> {
  if (sessionEnded()) throw endedError();
  return rejectedToken && accessToken && rejectedToken !== accessToken
    ? accessToken : (await refresh()).access_token;
}

export async function restoreAccount(): Promise<Me> {
  if (!accessToken || Date.now() >= expiresAt - 60_000) {
    const result = await refresh(true);
    if (result.user) return result.user;
  }
  return authedFetch<Me>("/me/");
}

/**
 * An authenticated request, which fails rather than quietly becoming an
 * anonymous one.
 *
 * It used to send the request with no Authorization header whenever the refresh
 * came back empty. That turned a momentary refresh failure into a guaranteed
 * 401 — indistinguishable from "this person is signed out" — so a blip during a
 * token rotation logged people out of their portal. Now the failure from the
 * rotation itself is what propagates, carrying whether the server refused us or
 * was simply unreachable.
 *
 * One retry on a 401, after forcing a rotation. The access token can be revoked
 * or rotated by another tab between being read and being used, and a single
 * stale token should not surface as a failure the person has to act on.
 */
export function authedFetch<T>(path: string, init: ApiRequestInit = {}): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  if (method !== "GET") {
    // Any change may alter what a prefetched read would have said.
    prefetched.clear();
    return sendAuthed<T>(path, init);
  }
  const key = `${init.sameOrigin ? "same-origin:" : ""}${path}`;
  const now = Date.now();
  const entry = prefetched.get(key);
  const fresh = entry !== undefined && entry.generation === generation && now - entry.at < PREFETCH_TTL_MS;
  if (collecting) {
    if (fresh) return entry.promise as Promise<T>;
    const promise = sendAuthed<T>(path, init);
    prefetched.set(key, { promise, at: now, generation });
    promise.catch(() => {
      if (prefetched.get(key)?.promise === promise) prefetched.delete(key);
    });
    return promise;
  }
  if (entry !== undefined) {
    prefetched.delete(key);
    if (fresh) return (entry.promise as Promise<T>).catch(() => sendAuthed<T>(path, init));
  }
  return sendAuthed<T>(path, init);
}

/**
 * Reads started because the person is about to open a screen.
 *
 * Hovering, focusing or touching a navigation link starts that screen's GET
 * requests; when the screen mounts and asks for the same paths it receives the
 * responses already in flight instead of starting from nothing. Each one is
 * used once, only within a few seconds and the same session, and any mutation
 * discards them all, so a screen never shows an answer older than its click by
 * more than that window.
 */
type Prefetched = { promise: Promise<unknown>; at: number; generation: number };
const PREFETCH_TTL_MS = 5_000;
const prefetched = new Map<string, Prefetched>();
let collecting = false;

/** Run `load` so the authenticated GETs it starts are kept for the screen it serves. */
export function prefetchReads(load: () => unknown): void {
  if (sessionEnded()) return;
  collecting = true;
  try {
    const result = load();
    if (result instanceof Promise) result.catch(() => undefined);
  } catch {
    // A prefetch is an optimisation; its failure is the screen's to report.
  } finally {
    collecting = false;
  }
}

async function sendAuthed<T>(path: string, init: ApiRequestInit): Promise<T> {
  const started = generation;
  const token = await getAccessToken();
  if (started !== generation) throw endedError();

  const send = (bearer: string) =>
    apiFetch<T>(path, {
      ...init,
      headers: { Authorization: `Bearer ${bearer}`, ...init.headers },
    });

  try {
    return await send(token);
  } catch (cause) {
    if (!(cause instanceof ApiFailure) || cause.status !== 401 || started !== generation) throw cause;
    return send(await forceRefresh(token));
  }
}

/** Authenticated binary download for immutable documents. */
export async function authedBlob(path: string): Promise<Blob> {
  const api = browserApi();
  const send = (bearer: string) => fetch(`${api.base}${path}`, {
    credentials: api.credentials,
    headers: { Authorization: `Bearer ${bearer}`, "X-Client": "web" },
  });
  const token = await getAccessToken();
  let response = await send(token);
  if (response.status === 401) response = await send(await forceRefresh(token));
  if (!response.ok) {
    throw new ApiFailure(
      { code: "document_unavailable", message: "The final document is not available.", details: {}, requestId: "" },
      response.status,
    );
  }
  return response.blob();
}
