import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker from "../src/index.js";

// A tiny stand-in for D1: only the statements the worker uses.
function fakeDb() {
  const rows = [];
  let next = 1;
  const stmt = (sql) => ({
    args: [],
    bind(...a) { this.args = a; return this; },
    async run() {
      if (sql.startsWith("insert")) rows.push({ id: next++, body: this.args[0], received_at: this.args[1] });
      else if (sql.includes("where id in")) { for (let i = rows.length - 1; i >= 0; i--) if (this.args.includes(rows[i].id)) rows.splice(i, 1); }
      else if (sql.includes("received_at <")) { let n = 0; for (let i = rows.length - 1; i >= 0; i--) if (rows[i].received_at < this.args[0]) { rows.splice(i, 1); n++; } return { meta: { changes: n } }; }
      return {};
    },
    async all() { return { results: rows.slice(0, this.args[0]).map(({ id, body }) => ({ id, body })) }; },
    async first() { return { waiting: rows.length, oldest: rows.length ? Math.min(...rows.map((r) => r.received_at)) : null }; },
  });
  return { rows, prepare: stmt };
}

const SECRET = "app-secret", TOKEN = "verify-me", KEY = "pull-key";
const env = () => ({ DB: fakeDb(), APP_SECRET: SECRET, VERIFY_TOKEN: TOKEN, PULL_KEY: KEY });
const sig = (body) => "sha256=" + createHmac("sha256", SECRET).update(body).digest("hex");
const post = (body, headers = {}) => new Request("https://wa.test/webhooks/whatsapp", { method: "POST", body, headers });
const office = { authorization: `Bearer ${KEY}` };

test("handshake answers the challenge only for the right token", async () => {
  const e = env();
  const ok = await worker.fetch(new Request("https://wa.test/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=verify-me&hub.challenge=42"), e);
  assert.equal(ok.status, 200); assert.equal(await ok.text(), "42");
  const no = await worker.fetch(new Request("https://wa.test/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=nope&hub.challenge=42"), e);
  assert.equal(no.status, 403);
  const none = await worker.fetch(new Request("https://wa.test/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=&hub.challenge=42"), { ...e, VERIFY_TOKEN: undefined });
  assert.equal(none.status, 403);
});

test("a signed delivery is kept; bad signature, missing signature and non-JSON are refused", async () => {
  const e = env(); const body = JSON.stringify({ entry: [] });
  assert.equal((await worker.fetch(post(body, { "x-hub-signature-256": sig(body) }), e)).status, 200);
  assert.equal(e.DB.rows.length, 1);
  assert.equal((await worker.fetch(post(body, { "x-hub-signature-256": "sha256=00" }), e)).status, 401);
  assert.equal((await worker.fetch(post(body), e)).status, 401);
  assert.equal((await worker.fetch(post("not json", { "x-hub-signature-256": sig("not json") }), e)).status, 400);
  assert.equal(e.DB.rows.length, 1);
});

test("signature variants: wrong prefix, uppercase hex, missing secret", async () => {
  const e = env(); const body = "{}";
  assert.equal((await worker.fetch(post(body, { "x-hub-signature-256": sig(body).replace("sha256=", "sha1=") }), e)).status, 401);
  assert.equal((await worker.fetch(post(body, { "x-hub-signature-256": "sha256=" + sig(body).slice(7).toUpperCase() }), e)).status, 401);
  assert.equal((await worker.fetch(post(body, { "x-hub-signature-256": sig(body) }), { ...e, APP_SECRET: undefined })).status, 401);
  assert.equal(e.DB.rows.length, 0);
});

test("an oversized body is refused before anything is kept, with or without Content-Length", async () => {
  const e = env(); const big = "x".repeat(1024 * 1024 + 1);
  assert.equal((await worker.fetch(post(big, { "x-hub-signature-256": sig(big) }), e)).status, 413);
  const stream = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode(big)); c.close(); } });
  const chunked = new Request("https://wa.test/webhooks/whatsapp", { method: "POST", body: stream, duplex: "half", headers: { "x-hub-signature-256": sig(big) } });
  assert.equal((await worker.fetch(chunked, e)).status, 413);
  assert.equal(e.DB.rows.length, 0);
});

test("a database failure answers 500 so Meta sends it again", async () => {
  const e = env(); e.DB.prepare = () => ({ bind() { return { run: async () => { throw new Error("down"); } }; } });
  const body = "{}";
  assert.equal((await worker.fetch(post(body, { "x-hub-signature-256": sig(body) }), e)).status, 500);
});

test("pull and ack need the office key; ack removes only what it names, in order", async () => {
  const e = env();
  for (const n of [1, 2, 3]) { const b = JSON.stringify({ n }); await worker.fetch(post(b, { "x-hub-signature-256": sig(b) }), e); }
  assert.equal((await worker.fetch(new Request("https://wa.test/pull"), e)).status, 401);
  assert.equal((await worker.fetch(new Request("https://wa.test/pull", { headers: { authorization: "Bearer wrong" } }), e)).status, 401);
  const got = await (await worker.fetch(new Request("https://wa.test/pull?limit=2", { headers: office }), e)).json();
  assert.deepEqual(got.items.map((i) => JSON.parse(i.body).n), [1, 2]);
  const ack = await worker.fetch(new Request("https://wa.test/ack", { method: "POST", headers: office, body: JSON.stringify({ ids: got.items.map((i) => i.id) }) }), e);
  assert.equal((await ack.json()).deleted, 2);
  const left = await (await worker.fetch(new Request("https://wa.test/pull", { headers: office }), e)).json();
  assert.deepEqual(left.items.map((i) => JSON.parse(i.body).n), [3]);
});

test("ack refuses more than 50 ids and non-integers; pull clamps its limit; stats needs the key", async () => {
  const e = env();
  const many = Array.from({ length: 51 }, (_, i) => i + 1);
  assert.equal((await worker.fetch(new Request("https://wa.test/ack", { method: "POST", headers: office, body: JSON.stringify({ ids: many }) }), e)).status, 400);
  assert.equal((await worker.fetch(new Request("https://wa.test/ack", { method: "POST", headers: office, body: JSON.stringify({ ids: [1.5] }) }), e)).status, 400);
  for (let n = 0; n < 60; n++) { const b = JSON.stringify({ n }); await worker.fetch(post(b, { "x-hub-signature-256": sig(b) }), e); }
  assert.equal((await (await worker.fetch(new Request("https://wa.test/pull?limit=999", { headers: office }), e)).json()).items.length, 50);
  assert.equal((await (await worker.fetch(new Request("https://wa.test/pull?limit=abc", { headers: office }), e)).json()).items.length, 50);
  assert.equal((await worker.fetch(new Request("https://wa.test/stats"), e)).status, 401);
  assert.equal((await (await worker.fetch(new Request("https://wa.test/stats", { headers: office }), e)).json()).waiting, 60);
});

test("the daily clean-up deletes only deliveries older than seven days, and says so", async () => {
  const e = env(); const now = Math.floor(Date.now() / 1000);
  e.DB.rows.push({ id: 1, body: "{}", received_at: now - 8 * 24 * 3600 }, { id: 2, body: "{}", received_at: now - 3600 });
  const orig = console.error; const logged = []; console.error = (m) => logged.push(m);
  try { await worker.scheduled({}, e); } finally { console.error = orig; }
  assert.deepEqual(e.DB.rows.map((r) => r.id), [2]);
  assert.equal(logged.length, 1);
});

test("other paths and methods are refused", async () => {
  const e = env();
  assert.equal((await worker.fetch(new Request("https://wa.test/health"), e)).status, 200);
  assert.equal((await worker.fetch(new Request("https://wa.test/nope"), e)).status, 404);
  assert.equal((await worker.fetch(new Request("https://wa.test/webhooks/whatsapp", { method: "PUT" }), e)).status, 405);
});

test("a chunked body is dropped as soon as it passes the limit, not read to the end", async () => {
  const e = env(); let pulled = 0;
  const piece = new Uint8Array(256 * 1024).fill(120);
  const endless = new ReadableStream({ pull(c) { pulled++; if (pulled > 400) c.close(); else c.enqueue(piece); } });
  const r = new Request("https://wa.test/webhooks/whatsapp", { method: "POST", body: endless, duplex: "half", headers: { "x-hub-signature-256": "sha256=" + "0".repeat(64) } });
  assert.equal((await worker.fetch(r, e)).status, 413);
  assert.ok(pulled < 10, `read ${pulled} pieces`);
  assert.equal(e.DB.rows.length, 0);
});
