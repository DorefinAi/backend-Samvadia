# Reporter portal in the cloud

The portal (finreporter.vartamaanai.com, the `samvadia/reporterportal` app) runs in the cloud: a static site on
Cloudflare Pages that talks only to Supabase. The office (Samvadia, this backend) stays the source of truth. It pulls
new stories out of Supabase and pushes their status back. The office opens no new inbound connection.

```
reporter's phone ── text ──► Supabase: submissions ◄── portal_pull (every PORTAL_PULL_SECONDS) ── office
                  ◄─ status, slug ─┘                 ◄── portal_status (on every desk action)      │
reporter's video ─────────────── FTP (as today, never the cloud) ─────► footage search links it by slug
```

## Cloud tables (`schema.sql`)

- **`portal_reporters`**: one row per reporter allowed in. It holds the Supabase login (`user_id`), the office
  reporter it stands for (`office_reporter_id`), `username` (the slug code, e.g. `KAMALKANT`), names, district and
  the district's `ftp_folder`. Only the office writes it (`python -m app.cli portal-login`).
- **`submissions`**: one row per story.
  - The reporter inserts the text columns once: `client_id`, `headline`, `body`, `slug_subject`, `story_type`,
    `notes`, `urgent`.
  - The office writes `pulled_at`, `office_item_id`, `status`, `status_note`, `slug`, `ftp_folder` and `status_at`.

### Access rules

- A reporter can read only their own profile and their own stories.
- A reporter can insert only the text columns, and only while their profile is active. Updates and deletes are not
  allowed.
- The office uses the service-role key (the project's secret key, `sb_secret_…`), kept only in the office's
  environment. Newer Supabase projects grant tables to `service_role` only when told: `schema.sql` ends with the grant,
  and `grant_office.sql` holds it alone for a project set up without it. Without it every office call answers 403
  "permission denied" (16 Dec 2026). The publishable key (`sb_publishable_…`) is the portal's, never the office's.

## Login

The username is the slug code. Supabase logs in by e-mail, so the portal signs in with
`<username lower case>@reporters.vartamaanai.com`. No mail is ever sent: users are created confirmed by the office,
and public sign-up must be switched off in the Supabase project (Authentication → Providers → Email: "Allow new users
to sign up" off).

## Supabase settings to check before go-live

Authentication:
- Sign-ups off: both "Allow new users to sign up" and Email "Allow new users to sign up".
- Anonymous sign-ins off.
- Every provider other than Email off: phone, magic link / OTP, social logins.
- Minimum password length 12. Leaked-password protection on.
- "Secure password change" on or off. If it is on, the portal asks a reporter to sign in again before a password
  change.
- `reporters.vartamaanai.com` must have **no** mailbox, MX record or catch-all. Anyone who can receive mail there
  could reset a reporter's password.

Then, with the public (anon) key, check that `signUp`, `signInAnonymously` and `resetPasswordForEmail` all fail or do
nothing.

Logins: `python -m app.cli portal-login --code KAMALKANT --out <file outside git>`.
- New passwords are 12 characters. They are written to that file, one row per login as each is made, and are never
  printed.
- Hand the passwords out, then delete the file.
- `--reset` gives a new password. `--disable` switches a login off. Sending stops at once, and a session already
  open can still read its own stories for at most an hour.

## Status values (`submissions.status`)

| status      | meaning for the reporter                                    | set when |
|-------------|-------------------------------------------------------------|----------|
| `sent`      | stored in the cloud, the office has not picked it up yet    | insert |
| `received`  | in the office; the slug is being made                       | pull |
| `with_desk` | the desk has it (slug and FTP folder are filled when built; "The desk is setting the slug" when the office could not build it) | slug built / reopened / needs the desk |
| `held`      | the desk is holding it                                      | hold |
| `sent_back` | the desk wants more: `status_note` says what                | send back |
| `approved`  | approved for broadcast                                      | approve |
| `rejected`  | not used: `status_note` says why                            | reject / duplicate |
| `refused`   | the office could not take it (login not linked to a reporter): call the desk | pull |

## Office settings (`.env`, all off by default)

- `PORTAL_PULL_ENABLED=false`: the switch. When it is off, nothing is pulled or pushed.
- `PORTAL_SUPABASE_URL=https://<project>.supabase.co`
- `PORTAL_SERVICE_KEY=`: the service-role key. Never put it in the portal or in git.
- `PORTAL_PULL_SECONDS=30`

## The portal's settings (build time, public)

- `NEXT_PUBLIC_SUPABASE_URL`
- `NEXT_PUBLIC_SUPABASE_ANON_KEY`: the public key. The access rules above are what protect the data.

With neither set, the portal runs on its demo data.
