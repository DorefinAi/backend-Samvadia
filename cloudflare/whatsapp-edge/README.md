# WhatsApp edge (Cloudflare Worker)

Meta's webhook lives here, on Cloudflare. Nothing on the office PC takes Meta's calls (owner, 16 Dec 2026: the local
receiver on :8002 was removed). Restarting the PC, the API, the worker or the tunnel never stops Meta's messages being
accepted.

```
Meta ──POST──► Worker (wa.vartamaanai.com) ── signature ok ──► D1 table `deliveries` ──► 200 to Meta
office worker ── GET /pull (every WHATSAPP_EDGE_SECONDS, outbound) ──► WHATSAPP_SPOOL_DIR ──► POST /ack
                                                   whatsapp_spool.drain stores them (duplicates ignored by message id)
```

- `GET /webhooks/whatsapp`: Meta's verify handshake (secret `VERIFY_TOKEN`).
- `POST /webhooks/whatsapp`: checks `X-Hub-Signature-256` with `APP_SECRET`, keeps the raw body in D1, answers 200. No
  signature, a bad one, a body over 1 MiB or non-JSON is refused; a D1 failure answers 500 so Meta sends it again.
- `GET /pull`, `POST /ack`, `GET /stats`: the office only, `Authorization: Bearer <PULL_KEY>`. A delivery is deleted only
  when the office confirms it, after writing it to the spool folder. Unconfirmed ones are deleted after 7 days (daily
  cron, logged in the Worker's logs).
- Only `wa.vartamaanai.com` answers (`workers_dev = false`).
- Free plan: Workers 100,000 requests a day (the office check is ~8,600); D1 100,000 rows written a day (about 6 per
  delivery with its index, so ~16,000 deliveries a day; Meta's status updates count as deliveries).

Office side: `app/services/whatsapp_edge.py` (a 15 s budget per run, so it never holds up the worker), settings
`WHATSAPP_EDGE_URL`, `WHATSAPP_EDGE_KEY`, `WHATSAPP_EDGE_SECONDS` (default 10). On this PC they live in
`testing/local-dev/whatsapp.env`, with `WHATSAPP_EDGE_VERIFY_TOKEN`; stack.py passes them on.

Test: `npm test` (Node, no Cloudflare needed). Deploy: `.\deploy.ps1` (log in to Cloudflare when asked).
