# Reporter file Worker (media.vartamaanai.com)

Reporters' photos, videos and audio from the portal wait in Cloudflare R2 until the office has saved them on the
newsroom drive. A file can be sent while the office PC is off or restarting. Nothing on the office PC takes a call from
outside: the office worker asks the Worker for finished files, outbound only (`app/services/media_edge.py`).

```
portal (browser) ── 50 MB parts ──► Worker ──► R2 bucket samvadia-reporter-media
office worker ── GET /office/ready (paged), POST /office/claim (every MEDIA_EDGE_SECONDS)
              ── GET /office/file/:id (queue portal_media, a loop of its own) ──► Storage ──► ftp_upload
              ── POST /office/done, once the file is on the drive ──► the R2 copy is deleted
```

- A file becomes a `Media` row (source `portal`, `external_ref` `r2:<upload id>`) on the story its submission became
  (`portal:<submission id>`, or the story it was merged into). Job `fetch_portal_media` stores it; the usual upload writes
  it into the story's folder (Vartamaan_DND on arrival). A story already saved goes back to collecting for it.
- A new file is claimed at once: from then on the reporter cannot remove it (the office keeps what it fetches).
- A file whose story is not in the office yet waits in R2 (logged hourly); the office pages past it, so it never holds up
  newer files. A file nobody collects in 7 days is deleted (`expired`). An entry the office can never read is rejected
  (deleted). A file that is gone fails visibly; the desk's Retry works on a failed portal file.
- The download waits (no attempt used) while `MEDIA_EDGE_URL`/`MEDIA_EDGE_KEY` are missing or a disk lacks room for the
  file plus 1 GB. A story the desk holds is tried again next round (3 s lock wait); a database outage ends the round.
- R2 keeps the file until the office confirms it is on the drive. Unfinished uploads are dropped after 24 hours (and by an
  R2 lifecycle rule after 1 day; any object after 10 days); finished rows are forgotten after 30 days. The cron runs every
  10 minutes. The office warns above `MEDIA_EDGE_ALERT_GB` (6) held in R2, or a file waiting 6 hours.

## Limits

5 GiB per file (`MAX_BYTES`), 30 files per story at a time and 100 uploads per story ever (removed ones count), 6 GiB
waiting or arriving in all (`HELD_CAP_BYTES`), 300 new uploads an hour in all (`HOURLY_UPLOADS`), photos/videos/audio only (by extension: jpg jpeg png webp gif heic
heif mp4 mov m4v 3gp mkv avi webm mts mp3 m4a aac wav ogg opus amr). Free plan: R2 holds 10 GB (shared by all buckets
on the account), Worker requests up to 100 MB (hence 50 MB parts).

## API for the portal (the Attach button)

Every call: `Authorization: Bearer <the reporter's Supabase access token>`. A token that is not a signed-in user's live
token from the portal's Supabase (`role` authenticated, `exp`, `iss`) is refused at once. Otherwise the Worker asks Supabase, with that token,
`rpc/can_attach(p_submission)`: only a story this login sent in the last 3 days, while the login is active, can get files
(the login cannot read stories itself; `send_story` returns the new story's `id`). CORS is open to `ALLOWED_ORIGINS`
only (wrangler.toml). Errors are plain text, meant to be shown to the reporter.

| Call | Body | Answer |
|---|---|---|
| `POST /uploads` | `{"submission_id", "filename", "size"}` | 201 `{upload_id, part_size, parts, parts_done: [], state: "uploading", ...}` |
| `PUT /uploads/:id/parts/:n` | part n (1-based), exactly `part_size` bytes; the last part the rest | `{n, etag}` |
| `GET /uploads/:id` | | `{state, parts, parts_done: [1, 2, ...], ...}`: send only the missing parts |
| `POST /uploads/:id/complete` | | `{state: "ready"}`; 409 `{missing: [...]}` when parts are missing |
| `DELETE /uploads/:id` | | `{ok: true}`; 409 once the office has started fetching it (`claimed`) or has it |
| `GET /uploads?submission_id=` | | `{uploads: [...]}`: the story's files, for the list under the story |

States: `uploading` → `ready` (in Cloudflare, waiting for the office) → `claimed` (the office is fetching it) → `done`
(saved at the office). Answers: 401 log in again · 404 unknown story or upload · 409 see the text · 413 too large ·
415 not a photo/video/audio · 429 too many uploads this hour, try later · 503 try again · 507 storage full, try later.

Send parts one or two at a time and retry a failed part (it may be sent again). After a reload, list the story's files
and `GET` each unfinished one to carry on. The file is not "sent" until `complete` answers.

## Office calls (Bearer OFFICE_KEY)

`GET /office/ready?limit=50&after_t=&after_id=` (`{items, next}`; pass `next` back for the following page),
`POST /office/claim {"ids": [...]}`, `GET /office/file/:id`, `POST /office/done {"ids": [...]}`,
`POST /office/reject {"ids": [...]}`, `GET /office/stats`.

## Settings

Office: `MEDIA_EDGE_URL`, `MEDIA_EDGE_KEY`, `MEDIA_EDGE_SECONDS` (15), `PORTAL_MEDIA_MAX_MB` (5120),
`MEDIA_EDGE_ALERT_GB` (6). On this PC the URL and key live in `testing\local-dev\media.env` (stack.py reads it).

Worker secrets: `OFFICE_KEY`, `SUPABASE_URL`, `SUPABASE_KEY` (the portal's public publishable key). `deploy.ps1` makes
the bucket, the D1 database `samvadia-media`, the tables, the Worker and its secrets, then checks it. Never prints a secret.

## Tests

`npm test` (Node 22+, uses `node:sqlite` for the real schema) and `tests/integration/test_media_edge.py`.
