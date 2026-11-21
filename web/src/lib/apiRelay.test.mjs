import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { runInNewContext } from "node:vm";
import ts from "typescript";

/**
 * The same-origin API relay (functions/api/v1) carries every browser call,
 * sessions included. Only our own session cookies cross it, each only to the
 * API path it is scoped to; the API can set only those, and only host-only on
 * the web origin; and the browser's address reaches the API only with the
 * relay's proof.
 */

const web = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const relay = await import(pathToFileURL(resolve(web, "functions/api/v1/[[path]].js")).href);
const ENV = { WEB_RELAY_SECRET: "relay-secret-for-tests" };

function withUpstream(answer, run) {
  const original = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return typeof answer === "function" ? answer() : answer;
  };
  return Promise.resolve(run(calls)).finally(() => {
    globalThis.fetch = original;
  });
}

const COOKIES = "theme=dark; __Secure-danpahq_refresh=r1; danpahq_management_session=m1; _ga=x";

test("a data call carries no cookies, and the browser's address only with the relay's proof", async () => {
  await withUpstream(new Response('{"ok":true}', { headers: { "Content-Type": "application/json" } }), async (calls) => {
    const request = new Request("https://staging.danpahq.com/api/v1/organizations/1/home/?enquiries=1", {
      headers: {
        Authorization: "Bearer t",
        Cookie: COOKIES,
        "CF-Connecting-IP": "203.0.113.9",
        "X-Danpa-Relay": "forged",
        "X-Danpa-Client-IP": "198.51.100.1",
        "X-Forwarded-For": "198.51.100.2",
      },
    });
    const response = await relay.onRequest({ request, env: ENV });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("cache-control"), "private, no-store");
    assert.equal(calls[0].url, "https://api-staging.danpahq.com/api/v1/organizations/1/home/?enquiries=1");
    const sent = calls[0].init.headers;
    assert.equal(sent.get("authorization"), "Bearer t");
    assert.equal(sent.get("cookie"), null);
    assert.equal(sent.get("x-forwarded-for"), null);
    assert.equal(sent.get("x-danpa-relay"), ENV.WEB_RELAY_SECRET);
    assert.equal(sent.get("x-danpa-client-ip"), "203.0.113.9");
    assert.equal(calls[0].init.redirect, "manual");
  });
});

test("without the shared secret the relay vouches for nobody, and drops forged proofs", async () => {
  await withUpstream(new Response("{}"), async (calls) => {
    const request = new Request("https://danpahq.com/api/v1/me/", {
      headers: { "CF-Connecting-IP": "203.0.113.9", "X-Danpa-Relay": "forged", "X-Danpa-Client-IP": "198.51.100.1" },
    });
    await relay.onRequest({ request, env: {} });
    assert.equal(calls[0].init.headers.get("x-danpa-relay"), null);
    assert.equal(calls[0].init.headers.get("x-danpa-client-ip"), null);
  });
});

test("each session cookie reaches only the API path it is scoped to", async () => {
  await withUpstream(() => new Response("{}"), async (calls) => {
    for (const path of ["/api/v1/auth/refresh/", "/api/v1/management/session/", "/api/v1/me/registration/"]) {
      await relay.onRequest({
        request: new Request(`https://danpahq.com${path}`, { method: "POST", headers: { Cookie: COOKIES }, body: "{}" }),
        env: ENV,
      });
    }
    assert.deepEqual(calls.map((call) => call.init.headers.get("cookie")), [
      "__Secure-danpahq_refresh=r1",
      "danpahq_management_session=m1",
      null,
    ]);
  });
});

test("the API can set only our session cookies, and only host-only on the web origin", async () => {
  const upstream = new Headers({ "Content-Type": "application/json" });
  upstream.append("Set-Cookie", "__Secure-danpahq_refresh=new; Domain=danpahq.com; Path=/api/v1/auth/; Secure; HttpOnly; SameSite=Strict");
  upstream.append("Set-Cookie", "sessionid=abc; Path=/; HttpOnly");
  upstream.append("Set-Cookie", "csrftoken=abc; Path=/");
  await withUpstream(new Response('{"access_token":"a"}', { headers: upstream }), async () => {
    const response = await relay.onRequest({
      request: new Request("https://danpahq.com/api/v1/auth/sign-in/", { method: "POST", body: "{}" }),
      env: ENV,
    });
    const cookies = response.headers.getSetCookie();
    assert.equal(cookies.length, 1);
    assert.match(cookies[0], /^__Secure-danpahq_refresh=new;/);
    assert.doesNotMatch(cookies[0], /domain/i);
    assert.match(cookies[0], /Path=\/api\/v1\/auth\//);
    assert.match(cookies[0], /HttpOnly/);
  });
});

test("refuses unknown hosts and paths outside the API without calling it", async () => {
  await withUpstream(new Response("{}"), async (calls) => {
    for (const url of ["https://evil.example/api/v1/me/", "https://danpahq.com/admin/"]) {
      const response = await relay.onRequest({ request: new Request(url), env: ENV });
      assert.equal(response.status, 404, url);
    }
    assert.equal(calls.length, 0);
  });
});

test("an unreachable API answers in the API's own error shape", async () => {
  await withUpstream(() => Promise.reject(new Error("down")), async () => {
    const response = await relay.onRequest({ request: new Request("https://danpahq.com/api/v1/me/"), env: ENV });
    assert.equal(response.status, 502);
    assert.equal((await response.json()).error.code, "service_unavailable");
  });
});

function clientApi({ page, api, proxy }) {
  const source = readFileSync(resolve(web, "src/lib/apiBase.ts"), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exports = {};
  const env = { NODE_ENV: "production", NEXT_PUBLIC_API_URL: api };
  if (proxy) env.NEXT_PUBLIC_API_PROXY = proxy;
  runInNewContext(compiled, { exports, process: { env }, URL, window: { location: { origin: page } } });
  return exports.browserApi();
}

test("the client uses the relay only from the web origin paired with its API", () => {
  assert.deepEqual(
    { ...clientApi({ page: "https://staging.danpahq.com", api: "https://api-staging.danpahq.com/api/v1" }) },
    { base: "https://staging.danpahq.com/api/v1", credentials: "same-origin", relayed: true },
  );
  assert.equal(clientApi({ page: "https://danpahq.com", api: "https://api.danpahq.com/api/v1" }).base, "https://danpahq.com/api/v1");
  // A build pointed at another API, an unpaired page, or the kill switch: direct.
  for (const direct of [
    { page: "https://danpahq.com", api: "https://api-staging.danpahq.com/api/v1" },
    { page: "https://preview.pages.dev", api: "https://api.danpahq.com/api/v1" },
    { page: "https://danpahq.com", api: "https://api.danpahq.com/api/v1", proxy: "off" },
  ]) {
    const answer = clientApi(direct);
    assert.equal(answer.relayed, false);
    assert.equal(answer.base, direct.api);
    assert.equal(answer.credentials, "include");
  }
});

test("the relay's cookie names are the ones the API sets", () => {
  const production = readFileSync(resolve(web, "../backend/config/settings/production.py"), "utf8");
  const base = readFileSync(resolve(web, "../backend/config/settings/base.py"), "utf8");
  const management = readFileSync(resolve(web, "../backend/apps/operations/authentication.py"), "utf8");
  const source = readFileSync(resolve(web, "functions/api/v1/[[path]].js"), "utf8");
  for (const name of [
    production.match(/REFRESH_COOKIE_NAME = "([^"]+)"/)[1],
    base.match(/REFRESH_COOKIE_NAME = "([^"]+)"/)[1],
    management.match(/SESSION_COOKIE = "([^"]+)"/)[1],
  ]) {
    assert.ok(source.includes(`"${name}"`), `relay knows ${name}`);
  }
  const routes = JSON.parse(readFileSync(resolve(web, "public/_routes.json"), "utf8"));
  assert.ok(routes.include.includes("/api/v1/*"));
});
