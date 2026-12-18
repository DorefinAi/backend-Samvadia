// Samvadia media edge (owner, 16 Dec 2026): reporters' photos, videos and audio from the portal are kept in Cloudflare R2
// until the office has them, so a file can be sent while the office PC is off or restarting. Nothing on the office PC
// takes a call from outside: the office collects (GET /office/ready, /office/file/:id) and confirms (POST /office/done),
// and only then is the file deleted here.
//
// Office calls (Bearer OFFICE_KEY):
//   GET  /office/ready?after_t=&after_id=   finished files (state ready or claimed), oldest first, 50 a page; "next"
//                                           carries on past them
//   POST /office/claim  {ids}               the office is fetching these: the reporter can no longer remove them
//   GET  /office/file/:id                   the bytes
//   POST /office/done   {ids}               saved on the drive: deleted here
//   POST /office/reject {ids}               the office can never take these (an entry it cannot read): deleted here
//   GET  /office/stats                      what waits, for the office's hourly check
// A file nobody collects in 7 days is deleted (the story never reached the office, or its download failed for good),
// so R2's free 10 GB is never filled by files that cannot move.
//
// Reporter side (the portal, logged in to Supabase; CORS for ALLOWED_ORIGINS):
//   POST   /uploads                      {submission_id, filename, size}  -> {upload_id, part_size, parts}
//   PUT    /uploads/:id/parts/:n         one part, exactly part_size bytes (the last one: the rest)
//   GET    /uploads/:id                  where it stands, with the parts already sent (to carry on after a drop)
//   POST   /uploads/:id/complete         joins the parts; the file is then "ready" for the office
//   DELETE /uploads/:id                  the reporter removes it (not once the office has it)
//   GET    /uploads?submission_id=...    the story's files
// Every reporter call is checked against Supabase with the reporter's own login, through the can_attach() function:
// true only for a story that login sent in the last 3 days from an active reporter login, so a login can only add
// files to its own recent stories.
const MiB = 1024 * 1024;
const PART_BYTES = 50 * MiB; // under the free plan's 100 MB request limit; R2 wants equal parts (5 MiB at least)
const DEFAULT_MAX_BYTES = 5 * 1024 * MiB;
const MAX_FILES = 30; // per story, at one time
const MAX_TRIES_PER_STORY = 100; // uploads ever started for one story, removed ones included (no create/remove loop)
const DEFAULT_HELD_CAP = 6 * 1024 * MiB; // all files waiting or arriving together; R2 bills above 10 GB, it never refuses
const DEFAULT_HOURLY_UPLOADS = 300; // new uploads per hour, all reporters together
const OFFICE_PAGE = 50;
const STALE_SECONDS = 24 * 3600; // an upload not finished in a day is dropped
const EXPIRE_SECONDS = 7 * 24 * 3600; // a finished file nobody collected in a week is deleted
const FORGET_SECONDS = 30 * 24 * 3600; // finished rows are kept a month for questions, then forgotten
const CRON_BATCH = 10; // per kind per run (every 10 minutes); the free plan allows 50 queries per run
const CHECK_CACHE_MS = 5 * 60 * 1000;
const MAX_TOKEN = 4096;
const HELD = "('uploading', 'ready', 'claimed')"; // states whose bytes are in R2
const TYPES = {
  jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", webp: "image/webp", gif: "image/gif", heic: "image/heic",
  heif: "image/heif", mp4: "video/mp4", mov: "video/quicktime", m4v: "video/x-m4v", "3gp": "video/3gpp",
  mkv: "video/x-matroska", avi: "video/x-msvideo", webm: "video/webm", mts: "video/mp2t", mp3: "audio/mpeg",
  m4a: "audio/mp4", aac: "audio/aac", wav: "audio/wav", ogg: "audio/ogg", opus: "audio/opus", amr: "audio/amr",
};
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const ID = /^[0-9a-f]{32}$/;
const enc = new TextEncoder();

const nowSec = () => Math.floor(Date.now() / 1000);
const text = (body, status = 200) =>
  new Response(body, { status, headers: { "content-type": "text/plain; charset=utf-8", "x-content-type-options": "nosniff" } });
const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), {
    status, headers: { "content-type": "application/json", "cache-control": "no-store", "x-content-type-options": "nosniff" },
  });
const partsFor = (size, partSize) => Math.ceil(size / partSize);

async function sha256(data) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", typeof data === "string" ? enc.encode(data) : data));
}

async function safeEqual(a, b) {
  const [ha, hb] = await Promise.all([sha256(a), sha256(b)]);
  let diff = 0;
  for (let i = 0; i < ha.length; i++) diff |= ha[i] ^ hb[i];
  return diff === 0;
}

async function isOffice(request, env) {
  const m = /^Bearer (.+)$/.exec(request.headers.get("authorization") || "");
  return !!(env.OFFICE_KEY && m && (await safeEqual(m[1], env.OFFICE_KEY)));
}

// --- reporter login -----------------------------------------------------------------------------------------------

// The token's claims, read without checking its signature: Supabase checks it on every call below, and a token it
// refuses never gets this far. Used only for the login's id and to refuse an expired token early.
function claimsOf(token) {
  try {
    const part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(part + "=".repeat((4 - (part.length % 4)) % 4)));
  } catch {
    return null;
  }
}

// A token that is plainly not a live portal login is refused here, without a call to Supabase (junk floods cost one
// Worker request each, not two): it must name a user, be a signed-in user's token, not be expired, and (when it says
// who made it) come from the portal's own Supabase.
function looksLikeLogin(claims, env) {
  if (!claims || typeof claims !== "object" || typeof claims.sub !== "string" || !claims.sub) return false;
  if (claims.role !== "authenticated") return false;
  if (typeof claims.exp !== "number" || claims.exp * 1000 < Date.now()) return false;
  if (claims.iss !== undefined) {
    const want = `${String(env.SUPABASE_URL).replace(/\/$/, "")}/auth/v1`;
    if (claims.iss !== want) return false;
  }
  return true;
}

const allowed = new Map(); // sha256(token + story) -> time the check stops counting (this isolate only)

async function ownsStory(env, token, submissionId) {
  const k = Array.from(await sha256(token + "\n" + submissionId)).join(",");
  const hit = allowed.get(k);
  if (hit && hit > Date.now()) return "ok";
  let r;
  try {
    // can_attach (portal Supabase, 18 Dec 2026): true only for a story this login sent in the last 3 days. The login
    // cannot read stories itself (portal v2), so the check is a yes/no function, never a table read.
    r = await fetch(`${env.SUPABASE_URL.replace(/\/$/, "")}/rest/v1/rpc/can_attach`, {
      method: "POST",
      headers: { apikey: env.SUPABASE_KEY, authorization: `Bearer ${token}`, "content-type": "application/json" },
      body: JSON.stringify({ p_submission: submissionId }),
    });
  } catch {
    return "down";
  }
  if (r.status === 401 || r.status === 403) return "login";
  if (!r.ok) return "down";
  let yes;
  try {
    yes = await r.json();
  } catch {
    return "down";
  }
  if (yes !== true) return "not_yours";
  if (allowed.size > 1000) allowed.clear();
  allowed.set(k, Date.now() + CHECK_CACHE_MS);
  return "ok";
}

async function reporter(request, env, submissionId) {
  if (!env.SUPABASE_URL || !env.SUPABASE_KEY) return text("Uploads are not set up yet.", 503);
  const m = /^Bearer ([A-Za-z0-9._-]+)$/.exec(request.headers.get("authorization") || "");
  const claims = m && m[1].length <= MAX_TOKEN && m[1].split(".").length === 3 && claimsOf(m[1]);
  if (!looksLikeLogin(claims, env)) return text("Log in again.", 401);
  if (!UUID.test(submissionId)) return text("Unknown story.", 404);
  const res = await ownsStory(env, m[1], submissionId);
  if (res === "login") return text("Log in again.", 401);
  if (res === "down") return text("Could not check the login. Try again.", 503);
  if (res === "not_yours") return text("Unknown story.", 404);
  return { user: String(claims.sub) };
}

// --- reporter calls -----------------------------------------------------------------------------------------------

// The file's own name, kept for the newsroom drive (a Windows share): no folders, no control, direction-flipping or
// zero-width characters (a name that shows as "photo.jpg" but is not), none of < > : " | ? *, no trailing dots or
// spaces, no reserved Windows name (CON.jpg), at most 150 characters.
const HIDDEN = /[\u0000-\u001f\u007f-\u009f­؜᠎​-‏‪-‮⁠-⁤⁦-⁯﻿￹-￻�]/gu;
const RESERVED = /^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])$/i;

function cleanName(value) {
  let s = String(value ?? "");
  s = typeof s.toWellFormed === "function" ? s.toWellFormed() : s.replace(/[\ud800-\udfff]/g, "�");
  const last = s.split(/[\\/]/).pop();
  let name = last.replace(HIDDEN, "").replace(/[<>:"|?*]/g, "_").trim();
  name = Array.from(name).slice(0, 150).join("").replace(/[. ]+$/, "");
  const stem = name.split(".")[0];
  if (RESERVED.test(stem)) name = `_${name}`;
  return name || "file";
}

function view(up, partsDone) {
  const out = {
    upload_id: up.id, submission_id: up.submission_id, filename: up.filename, content_type: up.content_type,
    size: up.size, state: up.state, part_size: up.part_size, parts: partsFor(up.size, up.part_size),
  };
  if (partsDone) out.parts_done = partsDone;
  return out;
}

async function create(request, env) {
  let b;
  try {
    b = await request.json();
  } catch {
    return text("Not JSON.", 400);
  }
  const sub = String(b?.submission_id ?? "").toLowerCase();
  const who = await reporter(request, env, sub);
  if (who instanceof Response) return who;
  const name = cleanName(b.filename);
  const ext = name.includes(".") ? name.split(".").pop().toLowerCase() : "";
  const type = TYPES[ext];
  if (!type) return text("Only photos, videos and audio can be sent.", 415);
  const size = Number(b.size);
  const max = Number(env.MAX_BYTES) || DEFAULT_MAX_BYTES;
  if (!Number.isSafeInteger(size) || size < 1) return text("Bad size.", 400);
  if (size > max) return text(`Too large: at most ${Math.round((max / 1024 / MiB) * 10) / 10} GB per file.`, 413);
  const count = await env.DB.prepare(
    "select coalesce(sum(state in ('uploading', 'ready', 'claimed', 'done')), 0) as live, count(*) as ever " +
    "from uploads where submission_id = ?").bind(sub).first();
  if (count.live >= MAX_FILES) return text(`At most ${MAX_FILES} files per story.`, 409);
  if (count.ever >= MAX_TRIES_PER_STORY) return text("Too many uploads for this story. Call the desk.", 409);
  const load = await env.DB.prepare(
    `select coalesce(sum(case when state in ${HELD} then size end), 0) as held, ` +
    "coalesce(sum(created_at > ?), 0) as hour from uploads where state in ('uploading', 'ready', 'claimed') or created_at > ?")
    .bind(nowSec() - 3600, nowSec() - 3600).first();
  const cap = Number(env.HELD_CAP_BYTES) || DEFAULT_HELD_CAP;
  if (load.held + size > cap) return text("Storage is full right now: the office is still collecting. Try again in a while.", 507);
  if (load.hour >= (Number(env.HOURLY_UPLOADS) || DEFAULT_HOURLY_UPLOADS)) {
    return text("Too many uploads this hour. Try again in a while.", 429);
  }
  const partSize = Number(env.PART_BYTES) || PART_BYTES; // tests only; R2 needs 5 MiB parts at least
  const id = crypto.randomUUID().replace(/-/g, "");
  const key = `sub/${sub}/${id}`;
  const mpu = await env.BUCKET.createMultipartUpload(key, { httpMetadata: { contentType: type } });
  await env.DB.prepare(
    "insert into uploads (id, submission_id, user_id, r2_key, r2_upload_id, filename, content_type, size, part_size, state, created_at) " +
    "values (?, ?, ?, ?, ?, ?, ?, ?, ?, 'uploading', ?)")
    .bind(id, sub, who.user, key, mpu.uploadId, name, type, size, partSize, nowSec()).run();
  const up = { id, submission_id: sub, filename: name, content_type: type, size, state: "uploading", part_size: partSize };
  return json(view(up, []), 201);
}

async function list(request, env, url) {
  const sub = String(url.searchParams.get("submission_id") ?? "").toLowerCase();
  const who = await reporter(request, env, sub);
  if (who instanceof Response) return who;
  const { results } = await env.DB.prepare(
    "select * from uploads where submission_id = ? and state in ('uploading', 'ready', 'done') order by created_at, id")
    .bind(sub).all();
  return json({ uploads: results.map((u) => view(u)) });
}

async function partsDone(env, up) {
  const { results } = await env.DB.prepare("select n, etag from parts where upload_id = ? order by n").bind(up.id).all();
  return results;
}

async function putPart(request, env, up, n) {
  if (up.state !== "uploading") return text("This upload is finished or removed.", 409);
  const total = partsFor(up.size, up.part_size);
  if (!Number.isInteger(n) || n < 1 || n > total) return text("Bad part number.", 400);
  const want = n < total ? up.part_size : up.size - up.part_size * (total - 1);
  const len = Number(request.headers.get("content-length"));
  if (!request.body || len !== want) return text(`Part ${n} must be exactly ${want} bytes.`, 400);
  let part;
  try {
    part = await env.BUCKET.resumeMultipartUpload(up.r2_key, up.r2_upload_id).uploadPart(n, request.body);
  } catch {
    return text("Storage did not take this part. Send it again.", 502);
  }
  await env.DB.prepare(
    "insert into parts (upload_id, n, etag, size) values (?, ?, ?, ?) " +
    "on conflict (upload_id, n) do update set etag = excluded.etag, size = excluded.size")
    .bind(up.id, n, part.etag, want).run();
  return json({ n, etag: part.etag });
}

async function markReady(env, up) {
  const r = await env.DB.prepare("update uploads set state = 'ready', completed_at = ? where id = ? and state = 'uploading'")
    .bind(nowSec(), up.id).run();
  await env.DB.prepare("delete from parts where upload_id = ?").bind(up.id).run();
  if (!r.meta || r.meta.changes !== 1) {
    // Removed (or dropped) while the parts were being joined: the joined object would be left behind with no row.
    const now = await env.DB.prepare("select state from uploads where id = ?").bind(up.id).first();
    if (!now || !["ready", "claimed", "done"].includes(now.state)) {
      await env.BUCKET.delete(up.r2_key);
      return text("This upload was removed.", 409);
    }
    return json(view({ ...up, state: now.state }));
  }
  return json(view({ ...up, state: "ready" }));
}

async function complete(env, up) {
  if (["ready", "claimed", "done"].includes(up.state)) return json(view(up)); // asked twice: already joined
  if (up.state !== "uploading") return text("This upload was removed.", 409);
  const done = await partsDone(env, up);
  const total = partsFor(up.size, up.part_size);
  if (done.length !== total) {
    const have = new Set(done.map((p) => p.n));
    const missing = [];
    for (let n = 1; n <= total && missing.length < 200; n++) if (!have.has(n)) missing.push(n);
    return json({ error: "Some parts are missing.", missing }, 409);
  }
  let obj;
  try {
    obj = await env.BUCKET.resumeMultipartUpload(up.r2_key, up.r2_upload_id)
      .complete(done.map((p) => ({ partNumber: p.n, etag: p.etag })));
  } catch {
    // An earlier call may have joined it and then lost its answer: the object is there, so it is done.
    obj = await env.BUCKET.head(up.r2_key);
    if (!obj) return text("Storage could not join the parts. Try again.", 502);
  }
  if (obj.size !== up.size) {
    await env.BUCKET.delete(up.r2_key);
    await env.DB.prepare("update uploads set state = 'aborted' where id = ?").bind(up.id).run();
    await env.DB.prepare("delete from parts where upload_id = ?").bind(up.id).run();
    return text("The file came out the wrong size. Send it again.", 422);
  }
  return markReady(env, up);
}

async function remove(env, up) {
  if (up.state === "done" || up.state === "claimed") {
    return text("The office already has this file. Call the desk to remove it.", 409);
  }
  if (up.state !== "uploading" && up.state !== "ready") return json({ ok: true }); // already gone
  // The row first: once it says cancelled, the office can no longer claim it and a join in flight deletes its object.
  const r = await env.DB.prepare(
    "update uploads set state = 'cancelled', done_at = ? where id = ? and state in ('uploading', 'ready')")
    .bind(nowSec(), up.id).run();
  if (!r.meta || r.meta.changes !== 1) {
    const now = await env.DB.prepare("select state from uploads where id = ?").bind(up.id).first();
    if (now && (now.state === "claimed" || now.state === "done")) {
      return text("The office already has this file. Call the desk to remove it.", 409);
    }
    if (now && (now.state === "ready" || now.state === "uploading")) return text("Busy. Try again.", 409);
  }
  await env.DB.prepare("delete from parts where upload_id = ?").bind(up.id).run();
  if (up.state === "uploading") {
    try {
      await env.BUCKET.resumeMultipartUpload(up.r2_key, up.r2_upload_id).abort();
    } catch {
      // already gone, or joined a moment ago: the delete below frees that
    }
  }
  await env.BUCKET.delete(up.r2_key); // a joined object (ready, or joined while this ran)
  return json({ ok: true });
}

// --- office calls -------------------------------------------------------------------------------------------------

// Finished files, oldest first. The office pages on with after_t/after_id (the last one it saw), so files it cannot take
// yet (story not in the office, download failed) never hide the newer ones behind them.
async function ready(url, env) {
  const asked = Number(url.searchParams.get("limit") || OFFICE_PAGE);
  const limit = Math.min(Math.max(Number.isFinite(asked) ? Math.floor(asked) : OFFICE_PAGE, 1), OFFICE_PAGE);
  const afterT = Number(url.searchParams.get("after_t") || 0);
  const afterId = String(url.searchParams.get("after_id") || "");
  if (!Number.isSafeInteger(afterT) || afterT < 0 || (afterId && !ID.test(afterId))) return text("Bad cursor.", 400);
  const { results } = await env.DB.prepare(
    "select id, submission_id, filename, content_type, size, state, completed_at from uploads " +
    "where state in ('ready', 'claimed') and (completed_at > ? or (completed_at = ? and id > ?)) " +
    "order by completed_at, id limit ?").bind(afterT, afterT, afterId, limit).all();
  const last = results[results.length - 1];
  const next = results.length === limit ? { after_t: last.completed_at, after_id: last.id } : null;
  return json({ items: results, next });
}

async function file(env, id) {
  const up = ID.test(id) ? await env.DB.prepare("select * from uploads where id = ?").bind(id).first() : null;
  if (!up || (up.state !== "ready" && up.state !== "claimed")) return text("Not found.", 404);
  const obj = await env.BUCKET.get(up.r2_key);
  if (!obj) return text("Not found.", 404);
  return new Response(obj.body, {
    headers: {
      "content-type": up.content_type, "content-length": String(obj.size), "cache-control": "no-store",
      "x-content-type-options": "nosniff", "content-disposition": "attachment",
    },
  });
}

async function idsOf(request) {
  let ids;
  try {
    ids = (await request.json()).ids;
  } catch {
    return null;
  }
  if (!Array.isArray(ids) || ids.length > OFFICE_PAGE || !ids.every((i) => typeof i === "string" && ID.test(i))) return null;
  return ids;
}

// The office is fetching these: from now on the reporter cannot remove them (the office keeps what it fetched).
async function claim(request, env) {
  const ids = await idsOf(request);
  if (!ids) return text("Bad ids.", 400);
  if (!ids.length) return json({ claimed: 0 });
  const marks = ids.map(() => "?").join(",");
  const r = await env.DB.prepare(`update uploads set state = 'claimed' where state = 'ready' and id in (${marks})`)
    .bind(...ids).run();
  return json({ claimed: (r.meta && r.meta.changes) || 0 });
}

// Saved on the drive (done) or never takeable (rejected): the R2 object is deleted.
async function finish(request, env, state) {
  const ids = await idsOf(request);
  if (!ids) return text("Bad ids.", 400);
  if (!ids.length) return json({ [state]: 0 });
  const marks = ids.map(() => "?").join(",");
  const { results } = await env.DB.prepare(
    `select id, r2_key from uploads where state in ('ready', 'claimed') and id in (${marks})`).bind(...ids).all();
  if (results.length) {
    await env.BUCKET.delete(results.map((r) => r.r2_key)); // one call for all of them
    await env.DB.prepare(
      `update uploads set state = ?, done_at = ? where state in ('ready', 'claimed') and id in (${marks})`)
      .bind(state, nowSec(), ...ids).run();
  }
  return json({ [state]: results.length });
}

async function stats(env) {
  const row = await env.DB.prepare(
    "select coalesce(sum(state in ('ready', 'claimed')), 0) as ready, coalesce(sum(state = 'uploading'), 0) as uploading, " +
    `coalesce(sum(case when state in ${HELD} then size end), 0) as bytes, ` +
    "min(case when state in ('ready', 'claimed') then completed_at end) as oldest from uploads").first();
  return json({
    ready: row.ready, uploading: row.uploading, bytes_held: row.bytes,
    oldest_ready_age_seconds: row.oldest ? nowSec() - row.oldest : null,
  });
}

// --- routing ------------------------------------------------------------------------------------------------------

function corsHeaders(request, env) {
  const origin = request.headers.get("origin") || "";
  const list = String(env.ALLOWED_ORIGINS || "").split(",").map((o) => o.trim().replace(/\/$/, "").toLowerCase()).filter(Boolean);
  if (!origin || !list.includes(origin.toLowerCase())) return null;
  return {
    "access-control-allow-origin": origin, "access-control-allow-methods": "GET, POST, PUT, DELETE, OPTIONS",
    "access-control-allow-headers": "authorization, content-type", "access-control-max-age": "600", vary: "Origin",
  };
}

async function reporterRoute(request, env, url) {
  const method = request.method;
  const parts = url.pathname.split("/").filter(Boolean); // ["uploads", id?, "parts"|"complete"?, n?]
  if (parts.length === 1) {
    if (method === "POST") return create(request, env);
    if (method === "GET") return list(request, env, url);
    return text("Method not allowed.", 405);
  }
  const id = parts[1];
  const up = ID.test(id) ? await env.DB.prepare("select * from uploads where id = ?").bind(id).first() : null;
  if (!up) return text("Unknown upload.", 404);
  const who = await reporter(request, env, up.submission_id);
  if (who instanceof Response) return who;
  if (parts.length === 2) {
    if (method === "GET") return json(view(up, (await partsDone(env, up)).map((p) => p.n)));
    if (method === "DELETE") return remove(env, up);
    return text("Method not allowed.", 405);
  }
  if (parts.length === 3 && parts[2] === "complete" && method === "POST") return complete(env, up);
  if (parts.length === 4 && parts[2] === "parts" && method === "PUT") {
    return /^\d{1,5}$/.test(parts[3]) ? putPart(request, env, up, Number(parts[3])) : text("Bad part number.", 400);
  }
  return text("Not found.", 404);
}

async function officeRoute(request, env, url) {
  if (!(await isOffice(request, env))) return text("Not allowed.", 401);
  const { pathname } = url;
  const method = request.method;
  if (pathname === "/office/ready" && method === "GET") return ready(url, env);
  if (pathname === "/office/stats" && method === "GET") return stats(env);
  if (pathname === "/office/claim" && method === "POST") return claim(request, env);
  if (pathname === "/office/done" && method === "POST") return finish(request, env, "done");
  if (pathname === "/office/reject" && method === "POST") return finish(request, env, "rejected");
  if (pathname.startsWith("/office/file/") && method === "GET") return file(env, pathname.slice("/office/file/".length));
  return text("Not found.", 404);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const { pathname } = url;
    if (pathname === "/health" && request.method === "GET") return text("ok");
    if (pathname.startsWith("/office/")) return officeRoute(request, env, url);
    if (pathname !== "/uploads" && !pathname.startsWith("/uploads/")) return text("Not found.", 404);
    const cors = corsHeaders(request, env);
    if (request.method === "OPTIONS") return new Response(null, { status: cors ? 204 : 403, headers: cors || {} });
    let res;
    try {
      res = await reporterRoute(request, env, url);
    } catch (e) {
      console.error("upload call failed:", e && e.message);
      res = text("Something went wrong. Try again.", 500);
    }
    if (!cors) return res;
    const out = new Response(res.body, res); // headers of a fetched Response are read-only
    for (const [k, v] of Object.entries(cors)) out.headers.set(k, v);
    return out;
  },

  async scheduled(_event, env) {
    // Finished files nobody collected in a week: deleted, so they never hold R2 space for good.
    const old = await env.DB.prepare(
      "select id, r2_key from uploads where state in ('ready', 'claimed') and completed_at < ? order by completed_at limit ?")
      .bind(nowSec() - EXPIRE_SECONDS, CRON_BATCH).all();
    if (old.results.length) {
      const ids = old.results.map((r) => r.id);
      const marks = ids.map(() => "?").join(",");
      await env.BUCKET.delete(old.results.map((r) => r.r2_key));
      await env.DB.prepare(
        `update uploads set state = 'expired', done_at = ? where state in ('ready', 'claimed') and id in (${marks})`)
        .bind(nowSec(), ...ids).run();
      console.error(`deleted ${ids.length} file(s) not collected in 7 days`);
    }
    // Uploads never finished in a day: free their parts in R2 (a few per run; the free plan caps queries per run).
    const { results } = await env.DB.prepare(
      "select id, r2_key, r2_upload_id from uploads where state = 'uploading' and created_at < ? order by created_at limit ?")
      .bind(nowSec() - STALE_SECONDS, CRON_BATCH).all();
    for (const up of results) {
      try {
        await env.BUCKET.resumeMultipartUpload(up.r2_key, up.r2_upload_id).abort();
      } catch {
        // already gone
      }
    }
    if (results.length) {
      const ids = results.map((r) => r.id);
      const marks = ids.map(() => "?").join(",");
      await env.DB.prepare(`update uploads set state = 'aborted', done_at = ? where id in (${marks})`).bind(nowSec(), ...ids).run();
      await env.DB.prepare(`delete from parts where upload_id in (${marks})`).bind(...ids).run();
      console.error(`dropped ${results.length} upload(s) never finished in 24 h`);
    }
    await env.DB.prepare(
      "delete from uploads where state in ('done', 'cancelled', 'aborted', 'expired', 'rejected') and coalesce(done_at, completed_at, created_at) < ?")
      .bind(nowSec() - FORGET_SECONDS).run();
  },
};
