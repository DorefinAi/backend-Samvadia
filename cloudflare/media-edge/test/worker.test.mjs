import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker from "../src/index.js";

// D1 stand-in: the real schema in SQLite, behind D1's prepare/bind/run/all/first.
function d1() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  return {
    raw: db,
    prepare(sql) {
      let args = [];
      return {
        bind(...a) { args = a; return this; },
        async run() { const r = db.prepare(sql).run(...args); return { meta: { changes: r.changes } }; },
        async all() { return { results: db.prepare(sql).all(...args).map((o) => ({ ...o })) }; },
        async first() { const r = db.prepare(sql).get(...args); return r ? { ...r } : null; },
      };
    },
  };
}

// R2 stand-in: multipart uploads and objects in memory.
function r2() {
  const objects = new Map(), mpus = new Map();
  let seq = 0;
  return {
    objects, mpus,
    async createMultipartUpload(key) { const uploadId = "u" + ++seq; mpus.set(uploadId, { key, parts: new Map() }); return { key, uploadId }; },
    resumeMultipartUpload(key, uploadId) {
      return {
        async uploadPart(n, body) {
          const m = mpus.get(uploadId); if (!m) throw new Error("no such upload");
          const buf = Buffer.from(await new Response(body).arrayBuffer());
          const etag = `e${n}-${buf.length}-${seq}`; m.parts.set(n, { etag, buf }); return { partNumber: n, etag };
        },
        async complete(list) {
          const m = mpus.get(uploadId); if (!m) throw new Error("no such upload");
          const data = Buffer.concat(list.map((p) => { const x = m.parts.get(p.partNumber); if (!x || x.etag !== p.etag) throw new Error("bad part"); return x.buf; }));
          objects.set(key, data); mpus.delete(uploadId); return { key, size: data.length };
        },
        async abort() { mpus.delete(uploadId); },
      };
    },
    async head(key) { const d = objects.get(key); return d ? { key, size: d.length } : null; },
    async get(key) { const d = objects.get(key); return d ? { size: d.length, body: new Blob([d]).stream() } : null; },
    async delete(keys) { for (const k of [].concat(keys)) objects.delete(k); },
  };
}

const SUB = "11111111-2222-4333-8444-555555555555", OTHER = "99999999-2222-4333-8444-555555555555";
const ORIGIN = "https://portal.test", KEY = "office-key";
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const jwt = (claims) => `${b64({ alg: "HS256" })}.${b64(claims)}.sig`;
const login = (sub, extra = {}) => jwt({ sub, role: "authenticated", iss: "https://sb.test/auth/v1",
  exp: Math.floor(Date.now() / 1000) + 3600, ...extra });
const GOOD = login("user-1");
const EXPIRED = login("user-1", { exp: Math.floor(Date.now() / 1000) - 10 });
const STRANGER = login("user-2");

// Supabase stand-in: GOOD owns SUB only; STRANGER owns nothing; anything else is not a login.
// A wrong call is recorded, not thrown: the Worker would catch a throw and answer 503, hiding the mistake.
// supabaseAnswer, when set, is the raw body can_attach returns (to test answers other than true/false).
let supabaseDown = false, supabaseCalls = 0, supabaseAnswer = null;
const wrongSupabaseCalls = [];
globalThis.fetch = async (url, init) => {
  supabaseCalls++;
  if (supabaseDown) return new Response("", { status: 503 });
  if (!String(url).endsWith("/rest/v1/rpc/can_attach") || init.method !== "POST") {
    wrongSupabaseCalls.push(`${init.method} ${url}`);
    return new Response("", { status: 400 });
  }
  if (supabaseAnswer !== null) return new Response(supabaseAnswer, { status: 200 });
  const auth = init.headers.authorization;
  if (auth !== `Bearer ${GOOD}` && auth !== `Bearer ${STRANGER}`) return new Response("{}", { status: 401 });
  const yes = auth === `Bearer ${GOOD}` && JSON.parse(init.body).p_submission === SUB;
  return new Response(JSON.stringify(yes), { status: 200 });
};
test.after(() => assert.deepEqual(wrongSupabaseCalls, [], "the Worker called Supabase the wrong way"));

const env = (extra = {}) => ({ DB: d1(), BUCKET: r2(), OFFICE_KEY: KEY, SUPABASE_URL: "https://sb.test", SUPABASE_KEY: "pub",
  ALLOWED_ORIGINS: ORIGIN, PART_BYTES: "10", MAX_BYTES: "1000", ...extra });
const call = (e, method, path, { body, token = GOOD, headers = {} } = {}) => {
  const h = { origin: ORIGIN, ...headers };
  if (token) h.authorization = `Bearer ${token}`;
  if (body !== undefined && !(body instanceof Uint8Array)) { h["content-type"] = "application/json"; body = JSON.stringify(body); }
  if (body instanceof Uint8Array) h["content-length"] = String(body.length);
  return worker.fetch(new Request(`https://media.test${path}`, { method, body, headers: h }), e);
};
const office = (e, method, path, body) => worker.fetch(new Request(`https://media.test${path}`, {
  method, headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json" }, body: body && JSON.stringify(body) }), e);
const bytes = (n, fill = 7) => new Uint8Array(n).fill(fill);

async function started(e, size = 25, filename = "clip.MP4") {
  const r = await call(e, "POST", "/uploads", { body: { submission_id: SUB, filename, size } });
  assert.equal(r.status, 201);
  return r.json();
}

test("health answers; unknown paths are 404", async () => {
  const e = env();
  assert.equal(await (await worker.fetch(new Request("https://media.test/health"), e)).text(), "ok");
  assert.equal((await worker.fetch(new Request("https://media.test/nope"), e)).status, 404);
});

test("a whole file: parts in any order, resume view, join, office collects, then it is deleted", async () => {
  const e = env();
  const up = await started(e, 25);
  assert.deepEqual([up.part_size, up.parts, up.content_type, up.filename], [10, 3, "video/mp4", "clip.MP4"]);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/3`, { body: bytes(5, 3) })).status, 200);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/1`, { body: bytes(10, 1) })).status, 200);
  const mid = await (await call(e, "GET", `/uploads/${up.upload_id}`)).json();
  assert.deepEqual(mid.parts_done, [1, 3]);
  const early = await call(e, "POST", `/uploads/${up.upload_id}/complete`);
  assert.equal(early.status, 409); assert.deepEqual((await early.json()).missing, [2]);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/2`, { body: bytes(10, 2) })).status, 200);
  const fin = await call(e, "POST", `/uploads/${up.upload_id}/complete`);
  assert.equal(fin.status, 200); assert.equal((await fin.json()).state, "ready");
  assert.equal((await call(e, "POST", `/uploads/${up.upload_id}/complete`)).status, 200); // asked twice: fine
  assert.equal(e.DB.raw.prepare("select count(*) as n from parts").get().n, 0);

  const listed = await (await office(e, "GET", "/office/ready")).json();
  assert.equal(listed.items.length, 1); assert.equal(listed.items[0].submission_id, SUB);
  const stats = await (await office(e, "GET", "/office/stats")).json();
  assert.equal(stats.ready, 1); assert.equal(stats.bytes_held, 25);
  const f = await office(e, "GET", `/office/file/${up.upload_id}`);
  assert.equal(f.status, 200); assert.equal(f.headers.get("content-type"), "video/mp4");
  assert.deepEqual([...new Uint8Array(await f.arrayBuffer())], [...bytes(10, 1), ...bytes(10, 2), ...bytes(5, 3)]);

  assert.deepEqual(await (await office(e, "POST", "/office/done", { ids: [up.upload_id] })).json(), { done: 1 });
  assert.equal(e.BUCKET.objects.size, 0);
  assert.equal((await office(e, "GET", `/office/file/${up.upload_id}`)).status, 404);
  assert.equal((await (await office(e, "GET", "/office/ready")).json()).items.length, 0);
  assert.equal((await call(e, "DELETE", `/uploads/${up.upload_id}`)).status, 409); // the office has it
  const mine = await (await call(e, "GET", `/uploads?submission_id=${SUB}`)).json();
  assert.equal(mine.uploads[0].state, "done");
});

test("logins: missing, expired, someone else's story, Supabase down", async () => {
  const e = env();
  const body = { submission_id: SUB, filename: "a.jpg", size: 5 };
  assert.equal((await call(e, "POST", "/uploads", { body, token: null })).status, 401);
  assert.equal((await call(e, "POST", "/uploads", { body, token: EXPIRED })).status, 401);
  assert.equal((await call(e, "POST", "/uploads", { body, token: "not.a.jwt" })).status, 401);
  assert.equal((await call(e, "POST", "/uploads", { body, token: STRANGER })).status, 404);
  assert.equal((await call(e, "POST", "/uploads", { body: { ...body, submission_id: OTHER } })).status, 404);
  assert.equal((await call(e, "POST", "/uploads", { body: { ...body, submission_id: "x" } })).status, 404);
  const up = await started(e, 5);
  assert.equal((await call(e, "GET", `/uploads/${up.upload_id}`, { token: STRANGER })).status, 404);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/1`, { body: bytes(5), token: STRANGER })).status, 404);
  supabaseDown = true;
  try {
    assert.equal((await call(e, "POST", "/uploads", { body: { ...body, submission_id: SUB }, token: login("u9") })).status, 503);
  } finally { supabaseDown = false; }
  assert.equal((await call(env({ SUPABASE_URL: "" }), "POST", "/uploads", { body })).status, 503);
});

test("can_attach: only a JSON true lets a file in", async () => {
  const body = { submission_id: SUB, filename: "a.jpg", size: 5 };
  const cases = [["null", 404], ['"true"', 404], ["1", 404], ["[true]", 404], ["not json", 503]];
  for (const [answer, status] of cases) {
    supabaseAnswer = answer;
    try {
      // a fresh login each time, so the Worker's cache of earlier yes answers does not apply
      const r = await call(env(), "POST", "/uploads", { body, token: login(`u-${answer}`) });
      assert.equal(r.status, status, `can_attach answered ${answer}`);
    } finally { supabaseAnswer = null; }
  }
});

test("a login's check is remembered for a few minutes, not asked on every part", async () => {
  const e = env();
  const up = await started(e, 30);
  const before = supabaseCalls;
  for (const n of [1, 2, 3]) assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/${n}`, { body: bytes(10) })).status, 200);
  assert.equal(supabaseCalls, before);
});

test("files: only photo/video/audio, size limits, part sizes and numbers", async () => {
  const e = env();
  const make = (filename, size) => call(e, "POST", "/uploads", { body: { submission_id: SUB, filename, size } });
  assert.equal((await make("notes.pdf", 5)).status, 415);
  assert.equal((await make("noextension", 5)).status, 415);
  assert.equal((await make("big.mp4", 1001)).status, 413);
  assert.equal((await make("zero.mp4", 0)).status, 400);
  assert.equal((await make("half.mp4", 2.5)).status, 400);
  const odd = await (await make("..\\..\\C:\\evil/pic\u0000.JPG", 5)).json();
  assert.equal(odd.filename, "pic.JPG"); assert.equal(odd.content_type, "image/jpeg");
  const up = await started(e, 25);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/1`, { body: bytes(9) })).status, 400);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/3`, { body: bytes(10) })).status, 400);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/4`, { body: bytes(5) })).status, 400);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/0`, { body: bytes(10) })).status, 400);
  assert.equal((await call(e, "PUT", `/uploads/${up.upload_id}/parts/x`, { body: bytes(10) })).status, 400);
  assert.equal((await call(e, "PUT", `/uploads/${"f".repeat(32)}/parts/1`, { body: bytes(10) })).status, 404);
});

test("at most 30 files per story; removed ones do not count", async () => {
  const e = env();
  let last;
  for (let i = 0; i < 30; i++) last = await started(e, 5, `p${i}.jpg`);
  assert.equal((await call(e, "POST", "/uploads", { body: { submission_id: SUB, filename: "more.jpg", size: 5 } })).status, 409);
  assert.equal((await call(e, "DELETE", `/uploads/${last.upload_id}`)).status, 200);
  await started(e, 5, "again.jpg");
});

test("removing: an unfinished upload is aborted, a ready file is deleted", async () => {
  const e = env();
  const a = await started(e, 25);
  await call(e, "PUT", `/uploads/${a.upload_id}/parts/1`, { body: bytes(10) });
  assert.equal((await call(e, "DELETE", `/uploads/${a.upload_id}`)).status, 200);
  assert.equal(e.BUCKET.mpus.size, 0);
  assert.equal((await call(e, "PUT", `/uploads/${a.upload_id}/parts/2`, { body: bytes(10) })).status, 409);
  const b = await started(e, 5, "b.jpg");
  await call(e, "PUT", `/uploads/${b.upload_id}/parts/1`, { body: bytes(5) });
  await call(e, "POST", `/uploads/${b.upload_id}/complete`);
  assert.equal(e.BUCKET.objects.size, 1);
  assert.equal((await call(e, "DELETE", `/uploads/${b.upload_id}`)).status, 200);
  assert.equal(e.BUCKET.objects.size, 0);
  assert.equal((await (await office(e, "GET", "/office/ready")).json()).items.length, 0);
  assert.equal((await call(e, "POST", `/uploads/${b.upload_id}/complete`)).status, 409);
});

test("a join that R2 did but whose answer was lost counts as done; a wrong size is thrown away", async () => {
  const e = env();
  const up = await started(e, 5, "a.jpg");
  await call(e, "PUT", `/uploads/${up.upload_id}/parts/1`, { body: bytes(5) });
  const row = e.DB.raw.prepare("select * from uploads").get();
  await e.BUCKET.resumeMultipartUpload(row.r2_key, row.r2_upload_id).complete([{ partNumber: 1, etag: e.DB.raw.prepare("select etag from parts").get().etag }]);
  assert.equal((await (await call(e, "POST", `/uploads/${up.upload_id}/complete`)).json()).state, "ready");

  const e2 = env();
  const bad = await started(e2, 5, "b.jpg");
  await call(e2, "PUT", `/uploads/${bad.upload_id}/parts/1`, { body: bytes(5) });
  const r2row = e2.DB.raw.prepare("select * from uploads").get();
  e2.BUCKET.objects.set(r2row.r2_key, Buffer.alloc(4));
  e2.BUCKET.mpus.clear();
  assert.equal((await call(e2, "POST", `/uploads/${bad.upload_id}/complete`)).status, 422);
  assert.equal(e2.BUCKET.objects.size, 0);
  assert.equal(e2.DB.raw.prepare("select state from uploads").get().state, "aborted");
});

test("office calls need the key; bad and unknown ids", async () => {
  const e = env();
  for (const [m, p] of [["GET", "/office/ready"], ["GET", "/office/stats"], ["POST", "/office/done"], ["GET", "/office/file/x"]]) {
    assert.equal((await worker.fetch(new Request(`https://media.test${p}`, { method: m }), e)).status, 401);
    assert.equal((await worker.fetch(new Request(`https://media.test${p}`, { method: m, headers: { authorization: "Bearer nope" } }), e)).status, 401);
  }
  assert.equal((await office(e, "POST", "/office/done", { ids: ["../x"] })).status, 400);
  assert.equal((await office(e, "POST", "/office/done", { ids: Array(51).fill("a".repeat(32)) })).status, 400);
  assert.deepEqual(await (await office(e, "POST", "/office/done", { ids: ["a".repeat(32)] })).json(), { done: 0 });
  assert.equal((await office(e, "GET", "/office/file/../../etc")).status, 404);
  const up = await started(e, 5, "a.jpg"); // not finished: the office cannot take it yet
  assert.equal((await office(e, "GET", `/office/file/${up.upload_id}`)).status, 404);
  assert.equal((await office(e, "POST", "/office/done", { ids: [up.upload_id] })).status, 200);
  assert.equal(e.DB.raw.prepare("select state from uploads").get().state, "uploading");
});

test("CORS: only the portal's origin, on answers and preflight", async () => {
  const e = env();
  const pre = await worker.fetch(new Request("https://media.test/uploads", { method: "OPTIONS", headers: { origin: ORIGIN } }), e);
  assert.equal(pre.status, 204); assert.equal(pre.headers.get("access-control-allow-origin"), ORIGIN);
  const bad = await worker.fetch(new Request("https://media.test/uploads", { method: "OPTIONS", headers: { origin: "https://evil.test" } }), e);
  assert.equal(bad.status, 403); assert.equal(bad.headers.get("access-control-allow-origin"), null);
  const r = await call(e, "POST", "/uploads", { body: { submission_id: SUB, filename: "a.pdf", size: 5 } });
  assert.equal(r.headers.get("access-control-allow-origin"), ORIGIN); // errors carry it too, so the portal can show them
});

test("cron: uploads left unfinished for a day are dropped; old finished rows are forgotten", async () => {
  const e = env();
  const stale = await started(e, 25);
  const fresh = await started(e, 25, "b.mp4");
  const old = Math.floor(Date.now() / 1000) - 2 * 86400;
  e.DB.raw.prepare("update uploads set created_at = ? where id = ?").run(old, stale.upload_id);
  e.DB.raw.prepare("insert into uploads (id, submission_id, user_id, r2_key, r2_upload_id, filename, content_type, size, part_size, state, created_at, done_at) values ('" + "d".repeat(32) + "', ?, 'u', 'k', 'x', 'f', 't', 1, 10, 'done', 0, ?)").run(SUB, old - 40 * 86400);
  await worker.scheduled({}, e);
  const states = Object.fromEntries(e.DB.raw.prepare("select id, state from uploads").all().map((r) => [r.id, r.state]));
  assert.equal(states[stale.upload_id], "aborted"); assert.equal(states[fresh.upload_id], "uploading");
  assert.equal(states["d".repeat(32)], undefined);
  assert.equal(e.BUCKET.mpus.size, 1);
});

async function readyFile(e, size = 5, filename = "a.jpg") {
  const up = await started(e, size, filename);
  await call(e, "PUT", `/uploads/${up.upload_id}/parts/1`, { body: bytes(size) });
  assert.equal((await call(e, "POST", `/uploads/${up.upload_id}/complete`)).status, 200);
  return up;
}

test("junk logins are refused without asking Supabase", async () => {
  const e = env();
  const body = { submission_id: SUB, filename: "a.jpg", size: 5 };
  const before = supabaseCalls;
  for (const token of [jwt({ sub: "u" }), login("u", { role: "anon" }), login("u", { iss: "https://evil.test/auth/v1" }),
    jwt({ sub: "u", role: "authenticated" }), "a".repeat(5000), "x.y"]) {
    assert.equal((await call(e, "POST", "/uploads", { body, token })).status, 401);
  }
  assert.equal(supabaseCalls, before);
});

test("filenames: hidden, direction-flipping and Windows-reserved names are cleaned", async () => {
  const e = env();
  const name = async (filename) => (await (await call(e, "POST", "/uploads", { body: { submission_id: SUB, filename, size: 5 } })).json()).filename;
  assert.equal(await name("pho​to‮gpj.mp4"), "photogpj.mp4");
  assert.equal(await name("CON.jpg"), "_CON.jpg");
  assert.equal(await name("lpt1.mp4"), "_lpt1.mp4");
  assert.equal(await name('a<b>:"c|?*.jpg'), "a_b___c___.jpg");
  assert.equal(await name("x\ud800y.jpg"), "xy.jpg");
  assert.equal(await name("clip.mp4. . "), "clip.mp4");
});

test("caps: total held, uploads per hour, and tries per story", async () => {
  const full = env({ HELD_CAP_BYTES: "30" });
  await started(full, 25);
  assert.equal((await call(full, "POST", "/uploads", { body: { submission_id: SUB, filename: "b.jpg", size: 10 } })).status, 507);
  const busy = env({ HOURLY_UPLOADS: "2" });
  await started(busy, 5, "a.jpg"); await started(busy, 5, "b.jpg");
  assert.equal((await call(busy, "POST", "/uploads", { body: { submission_id: SUB, filename: "c.jpg", size: 5 } })).status, 429);
  const loop = env({ HOURLY_UPLOADS: "1000" });
  for (let i = 0; i < 100; i++) {
    const up = await started(loop, 5, `p${i}.jpg`);
    assert.equal((await call(loop, "DELETE", `/uploads/${up.upload_id}`)).status, 200);
  }
  assert.equal((await call(loop, "POST", "/uploads", { body: { submission_id: SUB, filename: "x.jpg", size: 5 } })).status, 409);
});

test("the office pages past files it cannot take yet", async () => {
  const e = env({ HOURLY_UPLOADS: "1000", HELD_CAP_BYTES: "100000" });
  const ids = [];
  for (let i = 0; i < 3; i++) ids.push((await readyFile(e, 5, `p${i}.jpg`)).upload_id);
  e.DB.raw.prepare("update uploads set completed_at = 100").run();
  const first = await (await office(e, "GET", "/office/ready?limit=2")).json();
  assert.equal(first.items.length, 2);
  assert.ok(first.next);
  const rest = await (await office(e, "GET", `/office/ready?limit=2&after_t=${first.next.after_t}&after_id=${first.next.after_id}`)).json();
  assert.equal(rest.items.length, 1); assert.equal(rest.next, null);
  assert.deepEqual([...first.items, ...rest.items].map((i) => i.id).sort(), ids.sort());
  assert.equal((await office(e, "GET", "/office/ready?after_id=../x")).status, 400);
});

test("claimed files: the reporter cannot remove them; the office still fetches and confirms", async () => {
  const e = env();
  const up = await readyFile(e);
  assert.deepEqual(await (await office(e, "POST", "/office/claim", { ids: [up.upload_id] })).json(), { claimed: 1 });
  assert.equal((await call(e, "DELETE", `/uploads/${up.upload_id}`)).status, 409);
  const f = await office(e, "GET", `/office/file/${up.upload_id}`);
  assert.equal(f.status, 200); assert.equal(f.headers.get("x-content-type-options"), "nosniff");
  assert.equal((await (await office(e, "GET", "/office/ready")).json()).items.length, 1);
  assert.deepEqual(await (await office(e, "POST", "/office/done", { ids: [up.upload_id] })).json(), { done: 1 });
  assert.equal(e.BUCKET.objects.size, 0);
});

test("reject: a file the office can never take is deleted", async () => {
  const e = env();
  const up = await readyFile(e);
  assert.deepEqual(await (await office(e, "POST", "/office/reject", { ids: [up.upload_id] })).json(), { rejected: 1 });
  assert.equal(e.BUCKET.objects.size, 0);
  assert.equal(e.DB.raw.prepare("select state from uploads").get().state, "rejected");
  assert.equal((await office(e, "GET", `/office/file/${up.upload_id}`)).status, 404);
});

test("removed while its parts were being joined: no object is left behind", async () => {
  const e = env();
  const up = await started(e, 5, "a.jpg");
  await call(e, "PUT", `/uploads/${up.upload_id}/parts/1`, { body: bytes(5) });
  const realResume = e.BUCKET.resumeMultipartUpload.bind(e.BUCKET);
  e.BUCKET.resumeMultipartUpload = (key, id) => {
    const m = realResume(key, id);
    return { ...m, async complete(list) {
      const out = await m.complete(list);
      e.DB.raw.prepare("update uploads set state = 'cancelled' where id = ?").run(up.upload_id); // DELETE ran meanwhile
      return out;
    } };
  };
  assert.equal((await call(e, "POST", `/uploads/${up.upload_id}/complete`)).status, 409);
  assert.equal(e.BUCKET.objects.size, 0);
});

test("cron: files not collected in 7 days are deleted", async () => {
  const e = env();
  const old = await readyFile(e, 5, "old.jpg");
  const fresh = await readyFile(e, 5, "new.jpg");
  e.DB.raw.prepare("update uploads set completed_at = ? where id = ?").run(Math.floor(Date.now() / 1000) - 8 * 86400, old.upload_id);
  await worker.scheduled({}, e);
  const states = Object.fromEntries(e.DB.raw.prepare("select id, state from uploads").all().map((r) => [r.id, r.state]));
  assert.equal(states[old.upload_id], "expired"); assert.equal(states[fresh.upload_id], "ready");
  assert.equal(e.BUCKET.objects.size, 1);
});
