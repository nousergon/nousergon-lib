import assert from "node:assert/strict";
import { test } from "node:test";
import worker from "./worker.js";

const env = { ORIGINS: { "app.example.com": "app-origin.example.com" }, PROBE_HEADER: "X-Test-Probe", PROBE_PREFIX: "edge@" };

test("a proxied request loses its path, body, cookies or public host", async (t) => {
  let sent;
  t.mock.method(globalThis, "fetch", async (request) => {
    sent = request;
    return new Response("ok", { status: 203, headers: { "set-cookie": "o=1" } });
  });
  const request = new Request("https://app.example.com/dash/x?y=2", {
    method: "POST",
    body: "b",
    headers: { cookie: "s=1", "x-forwarded-host": "spoofed.example.com" },
  });
  const answer = await worker.fetch(request, env);
  assert.equal(sent.url, "https://app-origin.example.com/dash/x?y=2");
  assert.equal(sent.method, "POST");
  assert.equal(await sent.text(), "b");
  assert.equal(sent.headers.get("cookie"), "s=1");
  assert.equal(sent.headers.get("x-forwarded-host"), "app.example.com");
  assert.equal(answer.status, 203);
  assert.equal(await answer.text(), "ok");
  assert.equal(answer.headers.get("set-cookie"), "o=1");
});

test("a host with no origin is proxied somewhere", async (t) => {
  t.mock.method(globalThis, "fetch", () => assert.fail("must not be called"));
  assert.equal((await worker.fetch(new Request("https://other.example.com/"), env)).status, 404);
});

test("a down app looks like a lost route, or a redirect looks like the route it left", async (t) => {
  t.mock.method(globalThis, "fetch", () => assert.fail("must not be called"));
  // Addresses a redirect can lead to: another path, query, scheme or port.
  for (const address of ["https://app.example.com/dash", "https://app.example.com/dash/", "https://app.example.com/dash?v=1", "https://app.example.com/dash?", "http://app.example.com/dash", "https://app.example.com:8443/dash"]) {
    const answer = await worker.fetch(new Request(address, { headers: { [env.PROBE_HEADER]: "1" } }), env);
    assert.equal(answer.headers.get(env.PROBE_HEADER), `edge@${address}`);
  }
});
