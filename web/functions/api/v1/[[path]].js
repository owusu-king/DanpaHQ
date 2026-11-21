// Same-origin API: every browser call, sessions included, relayed to the API
// this web origin is paired with.
//
// Called across origins, each request carrying a token is preceded by a CORS
// preflight the first time its URL is used: one more round trip, which from a
// phone in Ghana to the API in Europe costs about as much as the request. Sent
// to this origin, there is no preflight, and the session cookies belong to the
// web origin itself (host-only, SameSite=Strict, scoped to their API paths).
//
// What crosses, and nothing else:
// - Cookies, by name and path: the refresh cookie to /api/v1/auth/ only, the
//   Management session to /api/v1/management/ only. Every other cookie this
//   origin holds stays here, and the API can set only those same cookies here,
//   always host-only.
// - The browser's address, vouched for. The API sees this relay's network, not
//   the browser's, so the relay states CF-Connecting-IP in X-Danpa-Client-IP
//   and proves it is the relay with X-Danpa-Relay: the WEB_RELAY_SECRET shared
//   with the API. A browser's own copies of either header are dropped.

const UPSTREAM = {
  "danpahq.com": "https://api.danpahq.com",
  "staging.danpahq.com": "https://api-staging.danpahq.com",
};

// The cookies each API path may receive, and the only ones the API may set.
const COOKIES_BY_PATH = [
  { prefix: "/api/v1/auth/", names: ["__Secure-danpahq_refresh", "danpahq_refresh"] },
  { prefix: "/api/v1/management/", names: ["danpahq_management_session"] },
];
const SETTABLE = new Set(COOKIES_BY_PATH.flatMap((rule) => rule.names));

// Restated below, or belong to this hop only.
const DROP_REQUEST = new Set([
  "cookie",
  "host",
  "cf-connecting-ip",
  "cf-ipcountry",
  "cf-ray",
  "cf-visitor",
  "x-forwarded-for",
  "x-forwarded-proto",
  "x-real-ip",
  "x-danpa-relay",
  "x-danpa-client-ip",
  "content-length",
]);
const DROP_RESPONSE = new Set(["set-cookie", "content-length", "content-encoding", "transfer-encoding", "connection"]);

function failure(status, code, message) {
  return new Response(JSON.stringify({ error: { code, message, details: {} } }), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "private, no-store" },
  });
}

/** The request's cookies this API path may receive, as a Cookie header. */
export function forwardedCookies(pathname, header) {
  const rule = COOKIES_BY_PATH.find((entry) => pathname.startsWith(entry.prefix));
  if (!rule || !header) return "";
  return header
    .split(";")
    .map((pair) => pair.trim())
    .filter((pair) => rule.names.includes(pair.slice(0, pair.indexOf("=")).trim()))
    .join("; ");
}

/** A Set-Cookie the API sent, if it is one of ours; always host-only here. */
export function relayedSetCookie(value) {
  const name = value.slice(0, value.indexOf("=")).trim();
  if (!SETTABLE.has(name)) return null;
  return value
    .split(";")
    .filter((part) => !/^\s*domain\s*=/i.test(part))
    .join(";");
}

function setCookies(headers) {
  if (typeof headers.getSetCookie === "function") return headers.getSetCookie();
  const single = headers.get("set-cookie");
  return single ? [single] : [];
}

export async function onRequest({ request, env = {} }) {
  const url = new URL(request.url);
  const upstream = UPSTREAM[url.hostname];
  if (!upstream || !url.pathname.startsWith("/api/v1/")) return failure(404, "not_found", "Not found.");

  const headers = new Headers();
  for (const [name, value] of request.headers) {
    if (!DROP_REQUEST.has(name.toLowerCase())) headers.set(name, value);
  }
  const cookies = forwardedCookies(url.pathname, request.headers.get("Cookie"));
  if (cookies) headers.set("Cookie", cookies);
  headers.set("X-Forwarded-Proto", "https");
  const client = request.headers.get("CF-Connecting-IP");
  if (env.WEB_RELAY_SECRET && client) {
    headers.set("X-Danpa-Relay", env.WEB_RELAY_SECRET);
    headers.set("X-Danpa-Client-IP", client);
  }

  const method = request.method.toUpperCase();
  let answer;
  try {
    answer = await fetch(`${upstream}${url.pathname}${url.search}`, {
      method,
      headers,
      body: method === "GET" || method === "HEAD" ? undefined : request.body,
      redirect: "manual",
    });
  } catch {
    return failure(502, "service_unavailable", "Danpa HQ is temporarily unavailable. Try again shortly.");
  }

  const responseHeaders = new Headers();
  for (const [name, value] of answer.headers) {
    if (!DROP_RESPONSE.has(name.toLowerCase())) responseHeaders.append(name, value);
  }
  for (const value of setCookies(answer.headers)) {
    const cookie = relayedSetCookie(value);
    if (cookie) responseHeaders.append("Set-Cookie", cookie);
  }
  if (!responseHeaders.has("Cache-Control")) responseHeaders.set("Cache-Control", "private, no-store");
  return new Response(answer.body, { status: answer.status, headers: responseHeaders });
}
