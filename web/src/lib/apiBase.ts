/**
 * Where the API lives, decided once for the whole web client.
 *
 * `NEXT_PUBLIC_*` is inlined at build time, so a production build made without
 * `NEXT_PUBLIC_API_URL` bakes the development fallback into the bundle and
 * ships an app that talks plain HTTP to `localhost` — broken on every machine
 * but the developer's, and insecure while it fails. A release refuses to build
 * rather than shipping that, which is how the backend treats a missing
 * production secret and how the mobile client treats a missing API URL.
 *
 * Development keeps the convenient default: `docker compose up` serves the API
 * on :8000 and the web app on :3000, and neither needs configuring.
 */
const DEVELOPMENT_FALLBACK = "http://localhost:8000/api/v1";

function resolve(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL;

  if (process.env.NODE_ENV === "production") {
    if (!configured) {
      throw new Error(
        "NEXT_PUBLIC_API_URL is not set. A production build must be given the " +
          "API URL; it must never fall back to a development address.",
      );
    }
    if (!configured.startsWith("https://")) {
      throw new Error(
        `NEXT_PUBLIC_API_URL must be https:// in a production build (got ${configured}).`,
      );
    }
    const url = new URL(configured);
    if (url.pathname !== "/api/v1" || url.search || url.hash || url.username || url.password) {
      throw new Error(
        "NEXT_PUBLIC_API_URL must be the HTTPS API v1 base URL, ending in /api/v1.",
      );
    }
    return configured;
  }

  return configured ?? DEVELOPMENT_FALLBACK;
}

export const API_BASE_URL = resolve();

/**
 * The web origins served next to a same-origin relay of their API, by the
 * Pages Function in `functions/api/v1/`.
 */
const SAME_ORIGIN_API: Record<string, string> = {
  "https://danpahq.com": "https://api.danpahq.com/api/v1",
  "https://staging.danpahq.com": "https://api-staging.danpahq.com/api/v1",
};

export type BrowserApi = { base: string; credentials: RequestCredentials; relayed: boolean };

/**
 * Where this page sends every API call, sessions included.
 *
 * On a web origin paired with its API, the page's own origin: no CORS
 * preflight, and the session cookies (the refresh token, a Management
 * session) belong to this origin, host-only and `SameSite=Strict`, sent only
 * to the API paths they are scoped to. Anywhere else (local development, a
 * preview deployment), the API directly, with cross-origin credentials.
 *
 * `NEXT_PUBLIC_API_PROXY=off` at build time calls the API directly instead.
 * Sessions do not carry across that switch: cookies set on one origin are not
 * sent to the other, so everyone signs in again once.
 */
export function browserApi(): BrowserApi {
  const relayed = typeof window !== "undefined"
    && process.env.NEXT_PUBLIC_API_PROXY !== "off"
    && SAME_ORIGIN_API[window.location.origin] === API_BASE_URL;
  return relayed
    ? { base: `${window.location.origin}/api/v1`, credentials: "same-origin", relayed }
    : { base: API_BASE_URL, credentials: "include", relayed };
}
