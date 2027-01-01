"""Every setting in one place, read from environment variables (or a local .env)."""
import re
from datetime import datetime
from functools import lru_cache
from uuid import UUID

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://postgres:postgres@localhost:5432/vartmaan"
    org_id: UUID = UUID("00000000-0000-0000-0000-000000000001")

    cors_origins: str = "http://localhost:3000"
    api_docs_enabled: bool = False  # /docs, /redoc and /openapi.json; keep off on a public address
    cookie_secure: bool = True
    session_days: int = 7  # reporters, in the portal
    desk_session_hours: int = Field(default=24, ge=1)  # desk staff sign in again after this (owner, 2 Jan 2027)
    # Who is on the desk and which story they have open; admins with page.live also see page, cursor and last action
    # (app/live.py, in memory only). Off: POST /live/here answers 404 and the streams carry stories only.
    live_people: bool = True

    supabase_url: str = ""
    supabase_service_key: str = ""
    storage_bucket: str = "intake"
    max_upload_mb: int = 500
    # The desk's file uploads (app/services/desk_uploads.py): at most this many GB announced by uploads still being
    # sent or joined, all together, so the parts never fill the disk (review, 19 Dec 2026)
    desk_upload_open_gb: float = 6.0
    # "local" keeps files in LOCAL_STORAGE_DIR instead of Supabase (python -m app.devstack sets it)
    storage_backend: str = "supabase"
    local_storage_dir: str = ".local/storage"
    # Where browsers reach this API; local upload links point here
    public_api_url: str = "http://localhost:8000"

    # Reporter portal in the cloud (portal_cloud/README.md): stories are pulled from its Supabase project and their
    # status pushed back. Off by default. The service key stays here only; the portal has the public key.
    portal_pull_enabled: bool = False
    portal_supabase_url: str = ""
    portal_service_key: str = ""
    portal_pull_seconds: int = 30

    ftp_protocol: str = "ftp"  # ftp | ftps | sftp
    ftp_host: str = ""
    ftp_port: int = 21
    ftp_user: str = ""
    ftp_password: str = ""
    # A separate login for story uploads, for servers where the read login (listings, footage) cannot write. Both empty:
    # uploads use FTP_USER / FTP_PASSWORD. Its login root may differ, so set FTP_BASE_DIR / FTP_WRITE_ROOT to match.
    ftp_write_user: str = ""
    ftp_write_password: str = ""
    # The newsroom share mounted on this PC (for example A:\), read in place of the FTP for listings and footage
    # downloads, because the FTP login cannot download. Writes stay limited to FTP_WRITE_ROOT / FOOTAGE_PREVIEW_DIR.
    newsroom_drive_dir: str = ""
    # Where WhatsApp deliveries collected from the Cloudflare edge wait until the worker stores them: written by
    # whatsapp_edge.pull and read by whatsapp_spool.drain, both in the worker.
    whatsapp_spool_dir: str = ".local/whatsapp-spool"
    # Samvadia's own uploads go to FTP_BASE_DIR/<slug>/. Everything outside FTP_WRITE_ROOT is read-only:
    # makedirs, put, rename and delete there are refused in code (app/services/ftp.py).
    ftp_base_dir: str = "/Vartamaan_DND"
    ftp_write_root: str = "/Vartamaan_DND"
    ftp_passive: bool = True
    # When story files go to FTP_BASE_DIR/<slug>: "close" (as soon as the story closes, before the desk decides) or
    # "approve" (only once the desk approves; until then the story waits in intake state "ready").
    ftp_upload_on: str = "close"
    # Story files may be saved in the districts' own folders on the real FTP (save_place: <District>/<Month>/<Day>/<SLUG>).
    # Off: only FTP_WRITE_ROOT is written, and an approved story's files go to FTP_BASE_DIR/<slug>. The local test
    # folder (FTP_UPLOAD_DIR) always lays them out by district.
    ftp_district_writes: bool = False
    # Portal v2 stories are saved on arrival in Vartamaan_DND (items.arrival_save). With this ON, approving one moves its whole
    # folder (video files and the story text) on the newsroom drive (NEWSROOM_DRIVE_DIR, A:\) to the district's real folder,
    # in that district's own style, and the story enters the feed only after the move. OFF: the folder stays in Vartamaan_DND.
    portal_move_on_approve: bool = False
    # Portal v2: also save the story text as <SLUG>.txt beside the files on arrival (the feed text comes from the database either way).
    portal_save_text_file: bool = True
    # Testing: story uploads and folder renames go to this local folder instead of the FTP, laid out as on the FTP
    # (FTP_UPLOAD_DIR/Vartamaan_DND/<slug>/...). The newsroom FTP is still read for footage. Empty = the FTP.
    # SAVE_ON_NEWSROOM_DRIVE (below) wins over it.
    ftp_upload_dir: str = ""
    # Owner, 19 Dec 2026: approved stories' own files are saved on the newsroom share itself (NEWSROOM_DRIVE_DIR, A:\),
    # the same drive the district folders and footage are read from, in <District>\<Month>\<Day>\<SLUG> named the way
    # each district already names its folders (app/services/save_place.py). The share must be there: when it is not, a
    # save waits and tries again, it never writes anywhere else.
    save_on_newsroom_drive: bool = False
    # Owner, 23 Dec 2026: nothing is saved in Vartamaan_DND. ON: a story needs a district whose folder can take it before it
    # is approved (409 district_needed says why), "No district" is refused, and a reporter-app story waits for Approve.
    save_in_districts_only: bool = False
    # With SAVE_ON_NEWSROOM_DRIVE: a test folder on the share (for example Vartamaan_DND\SAMVADIA_TEST) that gets the same
    # district layout inside it. Empty = the real district folders.
    save_test_folder: str = ""
    # Live save test (owner, 21 Dec 2026): added to the end of the story's own folder name at Approve, for example
    # _VARTAMAAN_TESTING -> <District>\<Month>\<Day>\<SLUG>_VARTAMAAN_TESTING, so test saves in the real district
    # folders are easy to find and delete by hand. Letters, digits, _ and - only. Empty = the plain slug.
    save_folder_suffix: str = ""
    # Who gets SAVE_FOLDER_SUFFIX: the desk logins (usernames, comma separated) whose approvals are test approvals. Only
    # their approvals are tagged; everyone else's save as usual. Empty = nobody is tagged (owner, 21 Dec 2026: a real
    # story approved on the shared desk login during the test was tagged too).
    save_folder_suffix_users: str = ""
    # The Windows folder the FTP's "/" is on disk, and the longest full path a saved file may have there
    # (FTP_DISK_ROOT\<District>\<Month>\<DDMMYY>\<SLUG>\<file>, 40 characters allowed for the file name). A story whose
    # folder would go past it is parked for the desk to type a shorter slug, before anything is written
    # (app/tasks.py _ftp_upload); Windows refuses paths near 260 characters.
    ftp_disk_root: str = r"D:\SamvadiaFTP"
    ftp_path_max: int = 240
    sftp_host_key: str = ""
    sftp_allow_any_host_key: bool = False

    default_story_type: str = "AV"
    slug_subject_max_words: int = 3
    # Slug subject words from the local LLM (app/services/slug_llm.py) for a story without a typed slug; the rules
    # (slug_subject.py) answer whenever the LLM fails, is slower than the timeout or gives junk. Off: rules only.
    slug_llm_enabled: bool = False
    slug_llm_url: str = "http://localhost:11434"  # Ollama
    slug_llm_model: str = "samvadia-slug:latest"  # one model for Samvadia (owner, 22 Dec 2026)
    slug_llm_timeout_seconds: float = 20
    # The TRAINED slug model (app/services/slug_model.py, Ollama model samvadia-slug) and its mix with the rules; asked
    # before slug_llm_enabled's stock model. Off: rules (and the stock model if slug_llm_enabled) only.
    slug_model_enabled: bool = False
    # A date typed in a slug is trusted only this many days before / after the day the story came in (else that day is used)
    slug_date_before_days: int = 3
    slug_date_after_days: int = 1
    slug_model_name: str = "samvadia-slug"
    slug_model_context_file: str = ""  # default C:\vartmaan\data\samvadia-cache\slug-model\context.json

    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_token: str = ""
    # Meta's webhook is a Cloudflare Worker (cloudflare/whatsapp-edge/README.md); nothing on this PC takes Meta's calls.
    # The worker collects the kept deliveries from it. Empty URL = not used.
    whatsapp_edge_url: str = ""
    whatsapp_edge_key: str = ""
    whatsapp_edge_seconds: int = 10
    # Reporters' photos/videos/audio from the portal wait in Cloudflare R2 (cloudflare/media-edge/README.md) until the
    # worker collects them onto their story (app/services/media_edge.py). Empty URL = not used.
    media_edge_url: str = ""
    media_edge_key: str = ""
    media_edge_seconds: int = 15
    portal_media_max_mb: int = 5120  # the Worker's MAX_BYTES; a portal file is never cut at MAX_UPLOAD_MB
    media_edge_alert_gb: float = 6.0  # warn when this much waits in R2 (the free plan holds 10 GB, shared by all buckets)
    graph_api_version: str = "v21.0"
    # Messages from one number join the same story while they come within this many seconds of the story's FIRST
    # message (and their photos, videos and voice notes are saved into it); a later message starts a new story in the
    # same chat. A fixed window: messages in a row do not stretch it (desk module B, 8 Dec 2026; was 240 s of quiet
    # since the last message). The story closes (finalize) when the window ends. The desk merges by hand beyond it.
    # Owner, 19 Dec 2026: 0 by default. The desk clubs messages by hand (select several, Merge), so every WhatsApp
    # message is its own story and closes at once. Set a number of seconds to group a burst automatically again.
    whatsapp_merge_seconds: int = 0

    # The desk's decisions, comma-separated codes of decision_actions. Owner, 2 Dec 2026: only approve (send to
    # Octopus) and reject (with a reason); a duplicate is the reject reason "duplicate". 24 Dec 2026: reopen too, so a
    # reject can be undone. The others (hold, needs_more, duplicate) are refused with 409 until listed here again.
    desk_actions: str = "approve,reject,reopen"

    # Octopus RSS feed: GET /feed/{FEED_SECRET}/feed.xml. Empty secret = feed off.
    feed_secret: str = ""
    octopus_allowed_ips: str = ""  # comma-separated; empty = no IP check (set it in production)
    # Each item's <link>: FEED_LINK_BASE/<slug> (Octopus ignores it; it only has to be ours and stable)
    feed_link_base: str = "https://samvadia.vartamaanai.com/wire"
    feed_limit: int = 200
    # A JSON file of test stories added to the feed as they are (tags and keywords test in Octopus, 26 Dec 2026). They are
    # not in the database. Empty, or no such file = none.
    feed_test_file: str = ""
    # Only stories that entered the feed at or after this time (ISO 8601 with offset) are listed. Set it when the
    # feed moves to a new address, so Octopus never imports the older stories a second time. Empty = all.
    feed_since: str = ""
    # A new day (IST) starts with a cleared feed: only today's stories are listed, each for at least FEED_MIN_HOURS.
    # Nothing is deleted. false = every ready story stays listed, up to FEED_LIMIT.
    feed_daily: bool = True
    feed_min_hours: int = Field(default=2, ge=0)
    feed_title: str = "Vartamaan AI News Wire"
    # Which X-Forwarded-For entry is the real client: 0 = the last one (added by Render's proxy).
    trusted_proxy_hops: int = 0

    blind_rate: float = 0.10

    # Owner console (Sentry): /owner/* is on only when this is set and at least 32 characters long.
    # Server-to-server only; it never goes into a browser bundle.
    owner_api_key: str = ""
    # Ops log (dev-docs/ops-logs-contract.md): log lines at this level and up go to ops_log for Sentry's Logs page,
    # and each process beats in ops_heartbeat. false turns both off (stderr logging is unchanged either way).
    ops_log_enabled: bool = True
    ops_log_level: str = "INFO"
    ops_log_keep_days: int = 90
    # Sign-in log (GET /owner/ops/logins): the reporter portal's origin(s), comma-separated. A sign-in with an
    # unknown username has no user kind, so it is put down as reporter-portal only when its Origin is listed here
    # (assignment-desk otherwise). Known users are told apart by role whatever this says.
    reporter_portal_origins: str = ""

    ms_tenant_id: str = ""
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_mailbox: str = ""
    mail_poll_seconds: int = 60
    # Only mail received at or after this time is taken (ISO 8601, e.g. 2026-10-27T00:00:00+05:30).
    # Empty: the time of the first fetch is stored (kv mail_fetch_since) and used, so the first sync never
    # imports the old inbox.
    mail_fetch_since: str = ""
    # Outlook folders read besides the Inbox (Graph well-known names or folder ids, comma-separated): mail a rule or
    # the spam filter moved away is news too. Empty = Inbox only.
    mail_extra_folders: str = "junkemail"
    # Images pasted into the email body this big or bigger are kept as files (smaller ones are logos and icons)
    mail_inline_min_kb: int = 40
    # Every MAIL_RECONCILE_SECONDS the mailbox's last MAIL_RECONCILE_HOURS are listed and any email not stored is
    # fetched again, so nothing the sync skipped stays missing (0 = off)
    mail_reconcile_seconds: int = 3600
    mail_reconcile_hours: int = 26

    # Nothing missed (app/services/missed.py): a WhatsApp message or email that cannot be stored is kept in
    # intake_failures and tried again every few minutes; after INTAKE_RETRY_HOURS it becomes a warning story on the
    # desk with what could be read, so nothing disappears without the desk seeing it.
    intake_retry_hours: float = 2
    # No WhatsApp message for this many hours (between 07:00 and 23:00 IST) is logged as an error: the tunnel or the
    # Meta webhook may be down, and Meta cannot resend old messages. 0 = off.
    whatsapp_silence_alert_hours: float = 3

    # FTP footage matcher: a story is looked for on the newsroom FTP until received + FOOTAGE_WAIT_HOURS.
    footage_wait_hours: float = 4
    footage_check_seconds: int = 60  # how often the worker queues a footage scan (0 = never); it reads only what is due
    footage_recheck_seconds: int = 180  # one check per item in this time, for its first FOOTAGE_FAST_MINUTES
    footage_fast_minutes: int = 10
    footage_slow_seconds: int = 900  # and after that, until FOOTAGE_WAIT_HOURS
    footage_list_cache_seconds: int = 60  # an FTP directory listing is reused for this long
    footage_batch: int = 200  # items per scan

    # Thumbnails and previews for the desk's chat view (app/services/previews.py). Made from the temp copy when a
    # WhatsApp/Outlook file lands in Storage, kept in Storage under previews/<media id>/ after the original has
    # gone to FTP, and deleted by the purge_previews job once these many days have passed.
    preview_keep_days: int = 7  # the larger image / 480p video
    thumb_keep_days: int = 90
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    preview_thumb_timeout_seconds: int = 30  # ffprobe, one frame, one image
    preview_video_timeout_seconds: int = 600  # the 480p transcode
    preview_video_max_mb: int = 300  # bigger videos get a thumbnail but no playable preview
    # ffmpeg threads for decoding and encoding (-threads before and after -i). 1 keeps a 1080p transcode near
    # 200 MB of RAM, which the 512 MB Render starter worker can afford; raise it on a bigger box for speed.
    preview_threads: int = 1
    # Camera ingest (app/services/camera.py): the share the ingest team saves camera cards and Live U recordings on, read
    # only. CAMERA_DRIVE_DIR: how this PC reaches it (empty = off). CAMERA_DRIVE_SHOWN: the address editors open, written in
    # the story text for Octopus. CAMERA_AUTO: attach a video by itself when the message or the slug names it exactly.
    camera_drive_dir: str = ""
    camera_drive_shown: str = ""
    camera_auto: bool = True
    camera_scan_seconds: int = Field(default=180, ge=0)  # 0 = only when the desk looks
    camera_list_cache_seconds: int = 60
    camera_still_dir: str = ".local/camera-stills"
    camera_still_mb: int = 1024  # oldest go first beyond this
    # FTP footage previews (app/services/footage_previews.py), on the worker's "previews" queue: the reporter's own
    # files are read from the newsroom FTP (RETR only) into a temp file, one at a time.
    footage_preview_max_files: int = 40  # image/video files per item; the rest get no thumbnail
    footage_download_max_mb: int = 1024  # a bigger video is not downloaded at all (state skipped)
    footage_preview_job_seconds: int = 600  # one job run stops after this and continues as a new run
    footage_download_timeout_seconds: int = 900  # one file's whole download (the socket timeout is per read)
    footage_preview_retry_hours: float = 6  # FTP unreachable: retry every 5 min this long, then mark failed
    # Where footage thumbnails and previews are kept: "ftp" (owner, 2 Dec 2026: on the newsroom FTP, in
    # FOOTAGE_PREVIEW_DIR, so every system that reads the FTP can use them; never Supabase) or "storage" (Storage).
    footage_preview_store: str = "ftp"
    # Where the preview maker writes <key>_thumb.jpg and <key>_preview.{jpg,mp4}; writable only for the preview code
    # (ftp.preview_writes), never for story uploads (it is inside FTP_WRITE_ROOT in production). Empty: none made.
    footage_preview_dir: str = "/Vartamaan_DND/_previews"
    # The API's local copy of what it served from the FTP, so a clip is fetched from the FTP once, not per view.
    footage_preview_cache_dir: str = ".local/footage-previews"
    footage_preview_cache_mb: int = 2048  # oldest files go first beyond this
    footage_preview_cache_days: int = 7  # and nothing stays longer than this after it was last served or made
    # The preview maker also drops what it made into that local copy. Right where the API runs on the same disk (this
    # PC's stack); false for a separate worker machine (Render vartmaan-previews), whose copy nothing would serve.
    footage_preview_cache_on_make: bool = True

    # Duplicate check (app/services/duplicates.py): each closed story against the same reporter's stories of the last
    # DUPLICATE_WINDOW_HOURS, by the share of words in common (slug line, headline, text). A pair is kept from
    # DUPLICATE_POSSIBLE up; from DUPLICATE_LIKELY up it is "likely". The desk decides: nothing is rejected by this.
    duplicate_window_hours: float = 48
    duplicate_possible: float = 0.85
    duplicate_likely: float = 0.95

    # Brain, phase 1 (app/brain). Every switch is off: the desk works exactly as without the brain.
    brain_assist_enabled: bool = False  # show AI suggestions on the desk (stage D)
    # The desk's tag row, Edit tags and the "Tags are right" tick (stage A2). Off: the desk looks as before; the API
    # still keeps tags and saves labels, so turning it on loses nothing.
    brain_tags_ui_enabled: bool = False
    brain_training_enabled: bool = False
    layer2_producer_memory_enabled: bool = False
    layer3_past_examples_enabled: bool = False
    editorial_brain_enabled: bool = False
    brain_llm_url: str = "http://127.0.0.1:8081"  # llama-server (llama.cpp)
    brain_llm_timeout_seconds: float = 60
    brain_config_path: str = ""  # default: app/brain/brain_config.json
    brain_districts_path: str = ""  # default: app/brain/districts.json
    brain_serving_dir: str = ""  # holds champion.txt and adapters/<version>/train_meta.json; empty = base model
    event_candidate_window_hours: float = 72  # events offered to the model: same district, last seen this recently
    dedup_window_hours: float = 6  # stage B: other reporters' copies, same district, received this close together
    dedup_threshold: float = 0.86  # stage B: cosine similarity of the bge-m3 embeddings
    brain_embeddings_enabled: bool = False  # compute bge-m3 embeddings on the gpu queue (GPU machine only)
    brain_dedup_enabled: bool = False  # stage B suggestions (written and tested; not run on real stories in phase 1)

    # A story's district at Approve (Part C2 + C3). Both off: the desk works exactly as before.
    # DISTRICT_SUGGEST_ENABLED: work out a district suggestion for a story with none (app/services/district_suggest.py)
    # and show it to the desk; it is never set by itself.
    district_suggest_enabled: bool = False
    # DISTRICT_AT_APPROVE: a story with no district is approved only once the desk picked one or chose "No district"
    # (its files then go to Vartamaan_DND); otherwise approve answers 409 district_needed.
    district_at_approve: bool = False

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix):]
        return url

    @property
    def owner_api_enabled(self) -> bool:
        return len(self.owner_api_key.strip()) >= 32

    @property
    def reporter_portal_origin_list(self) -> list[str]:
        return [o.strip().rstrip("/").lower() for o in self.reporter_portal_origins.split(",") if o.strip()]

    @field_validator("ftp_upload_on")
    @classmethod
    def _upload_on_is_known(cls, value: str) -> str:
        value = (value or "close").strip().lower()
        if value not in ("close", "approve"):
            raise ValueError(f"FTP_UPLOAD_ON {value!r}: use close or approve")
        return value

    @field_validator("save_folder_suffix")
    @classmethod
    def _suffix_is_plain(cls, value: str) -> str:
        value = (value or "").strip()
        if value and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value):
            raise ValueError(f"SAVE_FOLDER_SUFFIX {value!r}: letters, digits, _ and - only (at most 40)")
        return value

    @property
    def save_folder_suffix_user_list(self) -> set[str]:
        return {u.strip().casefold() for u in self.save_folder_suffix_users.split(",") if u.strip()}

    @field_validator("feed_since")
    @classmethod
    def _feed_since_is_a_time(cls, value: str) -> str:
        """A typo here must stop the start, not answer 500 to every Octopus poll (review, 2 Dec 2026)."""
        value = (value or "").strip()
        if value:
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"FEED_SINCE {value!r} is not a time; use e.g. 2026-12-03T10:00:00+05:30") from None
        return value

    @property
    def desk_action_list(self) -> list[str]:
        return [a.strip() for a in self.desk_actions.split(",") if a.strip()]

    @property
    def octopus_ip_list(self) -> list[str]:
        return [ip.strip() for ip in self.octopus_allowed_ips.split(",") if ip.strip()]

    @property
    def mail_enabled(self) -> bool:
        return all([self.ms_tenant_id, self.ms_client_id, self.ms_client_secret, self.ms_mailbox])

    @property
    def whatsapp_enabled(self) -> bool:
        return bool(self.whatsapp_token and self.whatsapp_app_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
