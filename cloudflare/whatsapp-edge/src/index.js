// Samvadia WhatsApp edge: Meta's webhook as a Cloudflare Worker (owner, 16 Dec 2026). Nothing on the office PC takes
// Meta's calls. It answers Meta's handshake, checks the signature, keeps each raw delivery in D1 and answers 200. The
// office collects the deliveries (GET /pull) and confirms them (POST /ack); nothing here knows the office or its database.
const MAX_BODY = 1024 * 1024; // Meta deliveries are a few KB; D1 keeps at most ~2 MB in a row, so a larger one could never be kept
const PULL_MAX = 50;
const KEEP_SECONDS = 7 * 24 * 3600;
const enc = new TextEncoder();

const text = (body, status = 200) =>
  new Response(body, { status, headers: { "content-type": "text/plain; charset=utf-8", "x-content-type-options": "nosniff" } });
const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json", "cache-control": "no-store" } });

async function sha256(data) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", typeof data === "string" ? enc.encode(data) : data));
}

// Equal-time comparison: both sides are hashed first, so length does not leak either.
async function safeEqual(a, b) {
  const [ha, hb] = await Promise.all([sha256(a), sha256(b)]);
  let diff = 0;
  for (let i = 0; i < ha.length; i++) diff |= ha[i] ^ hb[i];
  return diff === 0;
}

async function signatureOk(secret, raw, header) {
  if (!secret || !header || !header.startsWith("sha256=")) return false;
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, raw));
  const expected = Array.from(mac, (b) => b.toString(16).padStart(2, "0")).join("");
  return safeEqual(expected, header.slice("sha256=".length));
}

async function isOffice(request, env) {
  const m = /^Bearer (.+)$/.exec(request.headers.get("authorization") || "");
  return !!(env.PULL_KEY && m && (await safeEqual(m[1], env.PULL_KEY)));
}

async function verify(url, env) {
  const mode = url.searchParams.get("hub.mode") || "";
  const token = url.searchParams.get("hub.verify_token") || "";
  const challenge = url.searchParams.get("hub.challenge") || "";
  if (mode === "subscribe" && env.VERIFY_TOKEN && challenge.length <= 200 && (await safeEqual(token, env.VERIFY_TOKEN))) {
    return text(challenge);
  }
  return text("Verification failed.", 403);
}

// The body, read piece by piece and dropped as soon as it passes max (a chunked body has no content-length to check
// first): null when too large, so an unsigned flood is never held whole in memory.
async function readCapped(request, max) {
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  const pieces = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > max) {
      await reader.cancel().catch(() => {});
      return null;
    }
    pieces.push(value);
  }
  const out = new Uint8Array(total);
  let at = 0;
  for (const p of pieces) {
    out.set(p, at);
    at += p.byteLength;
  }
  return out;
}

async function receive(request, env) {
  const signature = request.headers.get("x-hub-signature-256");
  if (!signature || !signature.startsWith("sha256=") || !env.APP_SECRET) return text("Bad signature.", 401);
  if (Number(request.headers.get("content-length") || 0) > MAX_BODY) return text("Too large.", 413);
  const raw = await readCapped(request, MAX_BODY);
  if (!raw) return text("Too large.", 413);
  if (!(await signatureOk(env.APP_SECRET, raw, signature))) return text("Bad signature.", 401);
  let body;
  try {
    body = new TextDecoder("utf-8", { fatal: true }).decode(raw);
    JSON.parse(body);
  } catch {
    return text("Not JSON.", 400);
  }
  try {
    await env.DB.prepare("insert into deliveries (body, received_at) values (?, ?)")
      .bind(body, Math.floor(Date.now() / 1000)).run();
  } catch {
    // Cannot keep it: answer 500 so Meta sends it again, rather than 200 for something we lost.
    return text("Could not keep the delivery.", 500);
  }
  return json({ ok: true });
}

async function stats(env) {
  const row = await env.DB.prepare("select count(*) as waiting, min(received_at) as oldest from deliveries").first();
  return json({ waiting: row.waiting, oldest_age_seconds: row.oldest ? Math.floor(Date.now() / 1000) - row.oldest : null });
}

async function pull(url, env) {
  const asked = Number(url.searchParams.get("limit") || PULL_MAX);
  const limit = Math.min(Math.max(Number.isFinite(asked) ? Math.floor(asked) : PULL_MAX, 1), PULL_MAX);
  const { results } = await env.DB.prepare("select id, body from deliveries order by id limit ?").bind(limit).all();
  return json({ items: results });
}

async function ack(request, env) {
  let ids;
  try {
    ids = (await request.json()).ids;
  } catch {
    return text("Not JSON.", 400);
  }
  if (!Array.isArray(ids) || ids.length > PULL_MAX || !ids.every((i) => Number.isInteger(i))) return text("Bad ids.", 400);
  if (!ids.length) return json({ deleted: 0 });
  // One statement, not one per id: a Worker call on the free plan may make at most 50 queries.
  await env.DB.prepare(`delete from deliveries where id in (${ids.map(() => "?").join(",")})`).bind(...ids).run();
  return json({ deleted: ids.length });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const { pathname } = url;
    const method = request.method;
    if (pathname === "/health" && method === "GET") return text("ok");
    if (pathname === "/webhooks/whatsapp") {
      if (method === "GET") return verify(url, env);
      if (method === "POST") return receive(request, env);
      return text("Method not allowed.", 405);
    }
    if (pathname === "/pull" || pathname === "/ack" || pathname === "/stats") {
      if (!(await isOffice(request, env))) return text("Not allowed.", 401);
      if (pathname === "/stats" && method === "GET") return stats(env);
      if (pathname === "/pull" && method === "GET") return pull(url, env);
      if (pathname === "/ack" && method === "POST") return ack(request, env);
      return text("Method not allowed.", 405);
    }
    return text("Not found.", 404);
  },

  async scheduled(_event, env) {
    const res = await env.DB.prepare("delete from deliveries where received_at < ?")
      .bind(Math.floor(Date.now() / 1000) - KEEP_SECONDS).run();
    const gone = res?.meta?.changes || 0;
    // Visible in the Worker's logs: these deliveries were never collected by the office and are lost.
    if (gone) console.error(`deleted ${gone} WhatsApp deliveries the office never collected in 7 days`);
  },
};
