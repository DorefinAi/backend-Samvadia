"""Thumbnails and viewable previews for the desk's chat view.

Made once, in the worker, from the temp copy a WhatsApp/Outlook file already has on disk when it lands in Storage
(tasks._to_storage): ftp_upload later moves the original to FTP and deletes it from Storage, after which there is
nothing left to read. The derived files stay in Storage under previews/<media id>/ until purge() drops them:

    thumb.jpg      ~320px long edge, JPEG q75          kept THUMB_KEEP_DAYS (from media.created_at)
    preview.jpg    images: ~1600px long edge           kept PREVIEW_KEEP_DAYS (media.preview_expires_at)
    preview.mp4    videos: 480p H.264/AAC, +faststart   same; skipped over PREVIEW_VIDEO_MAX_MB

Images go through Pillow (EXIF orientation applied); videos through ffmpeg/ffprobe, run as argument lists (no
shell) with timeouts, no stdin, a lower CPU priority and PREVIEW_THREADS threads (decode and encode). Audio gets its
length only; documents get nothing. Nothing here may hold up a file on its way to FTP: attach() logs and swallows
every failure.

The reporter's own footage on the newsroom FTP gets the same files through the same make() and store(), under
previews/footage/<file key>/ (app/services/footage_previews.py).
"""
import logging
import mimetypes
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.events import emit
from app.models import Media
from app.services import storage
from app.services.filenames import kind_of

log = logging.getLogger("previews")

THUMB_EDGE = 320
THUMB_QUALITY = 75
PREVIEW_EDGE = 1600
PREVIEW_QUALITY = 82
VIDEO_LINES = 480  # the short edge of the 480p preview
PURGE_BATCH = 500
_missing_logged: set[str] = set()  # each missing tool is logged once per process, not once per file


@dataclass
class Derived:
    """What make() produced. Paths are local files in the caller's workdir; None = not made."""
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    thumb_path: str | None = None
    preview_path: str | None = None
    errors: list[str] = field(default_factory=list)  # why a step failed (also logged), for a caller that records it


# --- keys and expiry --------------------------------------------------------------------------------

def thumb_key(owner: uuid.UUID | str) -> str:
    """owner: a media id, or footage/<file key> for FTP footage."""
    return f"previews/{owner}/thumb.jpg"


def preview_key(owner: uuid.UUID | str, ext: str) -> str:
    return f"previews/{owner}/preview.{ext}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def preview_live(media: Media, at: datetime | None = None) -> bool:
    """The preview exists and has not passed its keep time (purge_previews may not have run yet)."""
    return bool(media.preview_key and media.preview_expires_at and media.preview_expires_at > (at or _now()))


def preview_content_type(key: str) -> str:
    return "video/mp4" if key.endswith(".mp4") else "image/jpeg"


# --- what kind of file ------------------------------------------------------------------------------

def kind_for(content_type: str | None, name: str | None) -> str:
    """image / video / audio / document / other. Outlook often labels a video application/octet-stream, so a
    generic type falls back to the file name's extension."""
    kind = kind_of(content_type)
    if kind in ("image", "video", "audio") or not name:
        return kind
    guessed, _ = mimetypes.guess_type(name)
    return kind_of(guessed) if guessed and kind_of(guessed) in ("image", "video", "audio") else kind


# --- external tools ---------------------------------------------------------------------------------

def _tool(path: str) -> str | None:
    """The full path of ffmpeg/ffprobe, or None (logged once) when it is not installed."""
    found = shutil.which(path)
    if found is None and path not in _missing_logged:
        _missing_logged.add(path)
        log.warning("%s not found: no video thumbnails or previews until it is installed (FFMPEG_PATH/FFPROBE_PATH)",
                    path)
    return found


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run a tool with no shell, no stdin and below normal priority, so a transcode never starves the worker."""
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.BELOW_NORMAL_PRIORITY_CLASS
    elif shutil.which("nice"):
        args = ["nice", "-n", "10", *args]
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=True, **kwargs)


_PLAYLIST_FORMATS = ("hls", "applehttp", "concat", "dash", "m3u", "m3u8", "ffconcat")
# The only demuxers ffprobe/ffmpeg may use on a sender's file (-format_whitelist): phone, camera and WhatsApp
# formats. No playlist (hls, concat, dash) and no image2 (its file patterns can read other files), whatever the
# file is named; together with -protocol_whitelist file this is the defence in depth behind PlaylistRefused.
DEMUXERS = ("mov,mp4,m4a,3gp,3g2,mj2,mpegts,matroska,webm,avi,flv,asf,mpeg,mpegvideo,mxf,dv,h264,hevc,m4v,"
            "ogg,mp3,aac,wav,amr,flac")


_BLANKS = bytes([0xEF, 0xBB, 0xBF, 0x20, 0x09, 0x0D, 0x0A])  # a UTF-8 BOM and whitespace
_PLAYLIST_HEADERS = (b"#EXTM3U", b"#EXT-X-", b"ffconcat", b"<?xml", b"<MPD")  # HLS, concat, DASH: text files


class PlaylistRefused(ValueError):
    """The file is a playlist (it points at other files), named like a video or not: no frame and no preview are
    made from it."""


def _looks_like_playlist(src: str) -> bool:
    """A text playlist (HLS, concat, DASH) whatever its name: its first bytes say so. ffprobe is never run on it."""
    with open(src, "rb") as f:
        head = f.read(64).lstrip(_BLANKS)
    return head.startswith(_PLAYLIST_HEADERS) or head.lower().startswith(b"file ")


MAX_IMAGE_PIXELS = 50_000_000  # a 50 MP photo is the largest a phone makes; bigger is a decompression bomb


def _ffmpeg_args(ffmpeg: str) -> list[str]:
    # -protocol_whitelist file: the input is a sender's file, so ffmpeg may open only that file, never a playlist's
    # http/https/other references (it applies to the -i that follows). -threads here sets the decoder's threads
    # (also for the -i that follows); _threads() again after -i sets the encoder's.
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-protocol_whitelist", "file",
            "-format_whitelist", DEMUXERS, *_threads()]


def _threads() -> list[str]:
    """PREVIEW_THREADS (default 1): each extra thread costs RAM, and the Render worker has 512 MB."""
    return ["-threads", str(max(1, get_settings().preview_threads))]


# --- images -----------------------------------------------------------------------------------------

def _image(src: str, thumb_out: str, preview_out: str | None) -> tuple[int, int]:
    """Thumbnail (and preview) of an image, upright. Returns the upright size of the original."""
    from PIL import Image, ImageOps  # imported here: the API process never needs Pillow

    with Image.open(src) as im:  # lazy: the size is read from the header, nothing decoded yet
        width, height = im.size
        if width * height > MAX_IMAGE_PIXELS:
            raise ValueError(f"image too large to preview ({width}x{height})")
        if im.getexif().get(0x0112) in (5, 6, 7, 8):  # EXIF orientation: stored on its side
            width, height = height, width
        im.draft("RGB", (PREVIEW_EDGE, PREVIEW_EDGE))  # JPEG: decode at a reduced scale, much faster for big photos
        upright = ImageOps.exif_transpose(im)
        rgb = _flatten(upright)
        if preview_out:
            big = rgb.copy()
            big.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.Resampling.LANCZOS)
            big.save(preview_out, "JPEG", quality=PREVIEW_QUALITY, optimize=True, progressive=True)
        rgb.thumbnail((THUMB_EDGE, THUMB_EDGE), Image.Resampling.LANCZOS)
        rgb.save(thumb_out, "JPEG", quality=THUMB_QUALITY, optimize=True)
    return width, height


def _flatten(im):
    """JPEG has no transparency: put a PNG/WebP with alpha on white instead of black."""
    from PIL import Image

    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        background = Image.new("RGB", im.size, (255, 255, 255))
        background.paste(im, mask=im.getchannel("A"))
        return background
    return im.convert("RGB")


# --- video and audio --------------------------------------------------------------------------------

def probe(src: str) -> tuple[int | None, int | None, float | None]:
    """(width, height, duration) as the viewer sees it: a phone video stored sideways reports its turned size."""
    import json

    if _looks_like_playlist(src):
        raise PlaylistRefused("refused a playlist file (its first line names other files)")
    ffprobe = _tool(get_settings().ffprobe_path)
    if ffprobe is None:
        return None, None, None
    try:
        done = _run([ffprobe, "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
                     "-print_format", "json", "-show_format", "-show_streams", src],
                    get_settings().preview_thumb_timeout_seconds)
    except subprocess.CalledProcessError as e:
        if b"not on whitelist" in (e.stderr or b""):  # a concat/hls/dash demuxer, caught by -format_whitelist
            raise PlaylistRefused(f"refused a file in a format that is not a video ({describe(e)})") from e
        raise
    info = json.loads(done.stdout or b"{}")
    fmt = str((info.get("format") or {}).get("format_name") or "")
    if any(p in fmt.split(",") for p in _PLAYLIST_FORMATS):
        raise PlaylistRefused(f"refused a playlist file ({fmt})")  # a playlist points at other files: never open it
    duration = _float((info.get("format") or {}).get("duration"))
    video = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    if video is None:
        return None, None, duration
    width, height = video.get("width"), video.get("height")
    if width and height and abs(_rotation(video)) % 180 == 90:
        width, height = height, width
    return width, height, duration or _float(video.get("duration"))


def _rotation(stream: dict) -> float:
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            return _float(side["rotation"]) or 0.0
    return _float((stream.get("tags") or {}).get("rotate")) or 0.0


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _video_frame(src: str, out: str, duration: float | None) -> bool:
    """One frame at ~1 s (the first frame is often black), or at 0 when the clip is shorter or the seek found
    nothing. ffmpeg turns a sideways phone video upright on its own."""
    ffmpeg = _tool(get_settings().ffmpeg_path)
    if ffmpeg is None:
        return False
    timeout = get_settings().preview_thumb_timeout_seconds
    tries = [1.0, 0.0] if duration is None or duration > 1.0 else [0.0]
    for at in tries:
        try:
            _run([*_ffmpeg_args(ffmpeg), "-ss", f"{at:.2f}", "-i", src, "-frames:v", "1", "-q:v", "2", out], timeout)
        except subprocess.CalledProcessError:
            if at == tries[-1]:
                raise  # the last try: let make() log why
            continue
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            return True
    return False


def _video_preview(src: str, out: str) -> bool:
    """480p H.264 (main profile, yuv420p: plays in every browser) with AAC sound, moov atom first (+faststart) so
    playback starts before the whole file is in. Never scaled up; both edges kept even for the encoder."""
    ffmpeg = _tool(get_settings().ffmpeg_path)
    if ffmpeg is None:
        return False
    short = VIDEO_LINES
    scale = (f"scale=w='if(gte(iw,ih),-2,min({short},trunc(iw/2)*2))'"
             f":h='if(gte(iw,ih),min({short},trunc(ih/2)*2),-2)'")
    _run([*_ffmpeg_args(ffmpeg), "-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-vf", scale,
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-profile:v", "main", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", *_threads(), out],
         get_settings().preview_video_timeout_seconds)
    return os.path.isfile(out) and os.path.getsize(out) > 0


# --- making them ------------------------------------------------------------------------------------

def make(src: str, workdir: str, kind: str, size_bytes: int | None = None) -> Derived:
    """Derived files for one local file. Each step fails on its own (logged): a video whose transcode times out
    still keeps its thumbnail and size."""
    out = Derived()
    thumb, preview = os.path.join(workdir, "thumb.jpg"), os.path.join(workdir, "preview")
    if kind == "image":
        try:
            out.width, out.height = _image(src, thumb, preview + ".jpg")
            out.thumb_path, out.preview_path = thumb, preview + ".jpg"
        except Exception as e:
            log.warning("image thumbnail failed: %s: %s", type(e).__name__, e)
            out.errors.append(f"image: {type(e).__name__}: {e}")
        return out
    if kind not in ("video", "audio"):
        return out
    try:
        out.width, out.height, out.duration_seconds = probe(src)
    except PlaylistRefused as e:  # it points at other files: nothing more is read from it
        log.warning("ffprobe: %s", e)
        out.errors.append(f"ffprobe: {e}")
        return out
    except Exception as e:  # not readable as a video: the frame and preview steps still try (and log) on their own
        log.warning("ffprobe failed: %s", describe(e))
        out.errors.append(f"ffprobe: {describe(e)}")
    if kind == "audio":
        return out
    frame = os.path.join(workdir, "frame.jpg")
    try:
        if _video_frame(src, frame, out.duration_seconds):
            _image(frame, thumb, None)
            out.thumb_path = thumb
    except Exception as e:
        log.warning("video thumbnail failed: %s", describe(e))
        out.errors.append(f"thumbnail: {describe(e)}")
    size = size_bytes if size_bytes is not None else os.path.getsize(src)
    if size > get_settings().preview_video_max_mb * 1024 * 1024:
        log.info("video of %s MB: thumbnail only, no preview (PREVIEW_VIDEO_MAX_MB)", size // (1024 * 1024))
        return out
    try:
        if _video_preview(src, preview + ".mp4"):
            out.preview_path = preview + ".mp4"
    except Exception as e:
        log.warning("video preview failed: %s", describe(e))
        out.errors.append(f"preview: {describe(e)}")
    return out


def describe(e: Exception) -> str:
    if isinstance(e, subprocess.CalledProcessError):
        tail = (e.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        return f"exit {e.returncode}: {tail}"
    if isinstance(e, subprocess.TimeoutExpired):
        return f"timed out after {e.timeout:.0f} s"
    return f"{type(e).__name__}: {e}"


def _store(key: str, path: str | None, errors: list[str] | None = None) -> str | None:
    """Upload one derived file; its key, or None when there is none or the upload failed (logged, and added to
    errors), so a thumbnail already stored is still recorded when the preview upload fails."""
    if not path:
        return None
    try:
        storage.upload_file(key, path, preview_content_type(key))
        return key
    except Exception as e:
        log.warning("storing %s failed: %s", key, describe(e))
        if errors is not None:
            errors.append(f"store: {describe(e)}")
        return None


def store(owner: uuid.UUID | str, out: Derived) -> tuple[str | None, str | None]:
    """Upload what make() produced under previews/<owner>/: (thumb key, preview key), None for each not made or not
    stored (logged, and the reason added to out.errors)."""
    thumb = _store(thumb_key(owner), out.thumb_path, out.errors)
    preview = None
    if out.preview_path:
        preview = _store(preview_key(owner, out.preview_path.rsplit(".", 1)[-1]), out.preview_path, out.errors)
    return thumb, preview


def attach(db: Session, media: Media, src: str) -> None:
    """Make, store and record the derived files of a media row whose original is at src. Commits its own changes.
    Never raises: a failure here must not fail or retry the download job, and the file still goes to FTP."""
    workdir = os.path.join(os.path.dirname(src), "previews")
    uploaded: list[str] = []
    recorded = {media.thumb_key, media.preview_key}  # from an earlier attempt (the desk's retry)
    try:
        kind = kind_for(media.content_type, media.original_name)
        if kind not in ("image", "video", "audio"):
            return
        os.makedirs(workdir, exist_ok=True)
        out = make(src, workdir, kind, media.size_bytes)
        thumb, preview = store(media.id, out)
        uploaded = [k for k in (thumb, preview) if k]
        media.width, media.height, media.duration_seconds = out.width, out.height, out.duration_seconds
        # Nothing new made: keep what an earlier attempt stored, so purge() still finds those files
        if thumb:
            media.thumb_key = thumb
        if preview:
            media.preview_key = preview
            media.preview_expires_at = _now() + timedelta(days=get_settings().preview_keep_days)
        if thumb or preview:
            emit(db, "desk", "media.preview", {"item_id": str(media.item_id), "media_id": str(media.id)})
        db.commit()
    except Exception as e:
        log.warning("previews for media %s failed: %s", media.id, describe(e), extra={"item_id": str(media.item_id)})
        try:
            db.rollback()
        except Exception:
            log.exception("rollback after a failed preview")
        uploaded = [k for k in uploaded if k not in recorded]  # an earlier attempt's files are still recorded
        if uploaded:  # stored but not recorded: purge() would never find them, so they go now
            try:
                storage.delete(uploaded)
            except Exception as e:
                log.warning("orphaned preview files %s left in Storage: %s", uploaded, describe(e))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# --- retention --------------------------------------------------------------------------------------

def purge(db: Session, at: datetime | None = None) -> int:
    """Delete previews past preview_expires_at and thumbnails older than THUMB_KEEP_DAYS, then forget their keys.
    One batch of each per call; the job runs hourly. Returns how many files were deleted."""
    at = at or _now()
    s = get_settings()
    previews = db.scalars(select(Media).where(Media.preview_key.isnot(None), Media.preview_expires_at <= at)
                          .order_by(Media.preview_expires_at).limit(PURGE_BATCH)).all()
    thumbs = db.scalars(select(Media).where(Media.thumb_key.isnot(None),
                                            Media.created_at <= at - timedelta(days=s.thumb_keep_days))
                        .order_by(Media.created_at).limit(PURGE_BATCH)).all()
    keys = [m.preview_key for m in previews] + [m.thumb_key for m in thumbs]
    storage.delete(keys)  # raises on failure: the keys stay, and the next run tries again
    for m in previews:
        m.preview_key, m.preview_expires_at = None, None
    for m in thumbs:
        m.thumb_key = None
    return len(keys)
