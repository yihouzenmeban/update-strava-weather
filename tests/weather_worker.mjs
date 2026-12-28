import assert from "node:assert/strict";
import { timingSafeEqual } from "node:crypto";
import test from "node:test";
import worker from "../worker/open_meteo.mjs";

// Workers exposes this extension on SubtleCrypto.
crypto.subtle.timingSafeEqual = timingSafeEqual;
const env = { WEATHER_PROXY_TOKEN: "synthetic-value" };
const origin = "https://weather.example.org";
const headers = { Authorization: "Bearer synthetic-value", Cookie: "private=1" };

test("authenticate before sending GET requests to the two allowed paths", async (t) => {
  const send = t.mock.method(globalThis, "fetch", () => assert.fail("unexpected upstream request"));
  const url = origin + "/v1/forecast";
  for (const request of [
    new Request(url),
    new Request(url, { headers: { Authorization: "Bearer incorrect-value" } }),
  ]) {
    assert.equal((await worker.fetch(request, env)).status, 401);
  }
  assert.equal((await worker.fetch(new Request(url, { headers }), {})).status, 503);
  assert.equal((await worker.fetch(new Request(url, { method: "POST", headers }), env)).status, 405);
  for (const path of ["/", "/v1/forecast/extra", "//other.example.org/v1/archive"]) {
    assert.equal((await worker.fetch(new Request(origin + path, { headers }), env)).status, 404);
  }
  assert.equal(send.mock.callCount(), 0);
});

test("forward the original query, response and rate limits without private headers", async (t) => {
  const query = "?latitude=39%2C40&longitude=116%2C117&elevation=12%2C34";
  const send = t.mock.method(globalThis, "fetch");
  for (const [path, host, status] of [
    ["/v1/forecast", "api.open-meteo.com", 200],
    ["/v1/archive", "archive-api.open-meteo.com", 429],
  ]) {
    const quota = { "X-RateLimit-Cost": "2", "X-RateLimit-Remaining": "0", "X-RateLimit-Window": "3600",
                    "X-RateLimit-Reset": "1900000000", "Retry-After": "900" };
    const body = status === 200 ? "[{},{}]" : '{"error":true}';
    send.mock.mockImplementation((input, init) => {
      const upstream = new Request(input, init);
      assert.equal(upstream.url, "https://" + host + path + query);
      assert.equal(upstream.method, "GET");
      assert.equal(upstream.headers.has("Authorization"), false);
      assert.equal(upstream.headers.has("Cookie"), false);
      assert.notEqual(upstream.redirect, "follow");
      return new Response(body, { status, headers: quota });
    });
    const response = await worker.fetch(new Request(origin + path + query, { headers }), env);
    assert.equal(response.status, status);
    assert.equal(await response.text(), body);
    for (const [name, value] of Object.entries(quota)) {
      assert.equal(response.headers.get(name), value);
    }
  }
  assert.equal(send.mock.callCount(), 2);
});

test("reject redirects and upstream failures without exposing the target", async (t) => {
  const target = "https://other.example.org/";
  const send = t.mock.method(globalThis, "fetch", async () => Response.redirect(target));
  const request = new Request(origin + "/v1/forecast", { headers });
  const redirect = await worker.fetch(request, env);
  assert.equal(redirect.status, 502);
  assert.equal(redirect.headers.has("Location"), false);
  send.mock.mockImplementation(async () => { throw new Error(target); });
  const error = await worker.fetch(request, env);
  assert.equal(error.status, 502);
  assert.equal((await error.text()).includes(target), false);
});
