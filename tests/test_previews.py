"""Thumbnail and preview generation (app/services/previews.py), on files made here: a Pillow image and short ffmpeg
lavfi test clips. Video tests skip when ffmpeg/ffprobe are not installed."""
import json
import shutil
import subprocess
import uuid
from datetime import datetime, timezone

import pytest
from PIL import Image

from app.config import get_settings
from app.models import Media
from app.services import previews

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not installed")


def _clip(path, size="640x360", seconds=2.0, audio=True):
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={size}:rate=25:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(args, check=True, timeout=60)
    return path


def _streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
                         capture_output=True, check=True, timeout=30).stdout
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


# --- images -----------------------------------------------------------------------------------------

def test_image_thumb_and_preview_upright(tmp_path, work):
    """A phone photo stored sideways (EXIF orientation 6) comes out upright, and is never scaled up."""
    src = tmp_path / "photo.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (400, 200), (200, 30, 30)).save(src, "JPEG", exif=exif)
    out = previews.make(str(src), str(work), "image")
    assert (out.width, out.height) == (200, 400)
    assert out.duration_seconds is None
    with Image.open(out.thumb_path) as t:
        assert t.format == "JPEG" and t.size == (160, 320)
    with Image.open(out.preview_path) as p:
        assert p.format == "JPEG" and p.size == (200, 400)


def test_big_png_with_alpha(tmp_path, work):
    src = tmp_path / "big.png"
    Image.new("RGBA", (4000, 1000), (0, 0, 0, 0)).save(src)
    out = previews.make(str(src), str(work), "image")
    assert (out.width, out.height) == (4000, 1000)
    with Image.open(out.thumb_path) as t:
        assert t.size == (320, 80) and t.getpixel((5, 5)) == (255, 255, 255)  # transparency on white
    with Image.open(out.preview_path) as p:
        assert p.size == (1600, 400)


def test_broken_image_gives_nothing(tmp_path, work):
    src = tmp_path / "bad.jpg"
    src.write_bytes(b"not an image")
    out = previews.make(str(src), str(work), "image")
    assert out.thumb_path is None and out.preview_path is None


def test_documents_get_nothing(tmp_path, work):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF-1.4")
    assert previews.make(str(src), str(work), "document") == previews.Derived()


@pytest.mark.parametrize("content_type, name, kind", [
    ("image/jpeg", None, "image"), ("video/mp4", "x.bin", "video"),
    ("application/octet-stream", "clip.MP4", "video"), ("application/octet-stream", "a.pdf", "document"),
    (None, None, "other"), ("audio/ogg; codecs=opus", None, "audio"),
])
def test_kind_for(content_type, name, kind):
    assert previews.kind_for(content_type, name) == kind


# --- video and audio --------------------------------------------------------------------------------

@needs_ffmpeg
def test_video_thumb_and_480p_preview(tmp_path, work):
    src = _clip(tmp_path / "clip.mp4", size="1280x720", seconds=2)
    out = previews.make(str(src), str(work), "video")
    assert (out.width, out.height) == (1280, 720)
    assert 1.8 <= out.duration_seconds <= 2.3
    with Image.open(out.thumb_path) as t:
        assert t.format == "JPEG" and t.size == (320, 180)
    streams = _streams(out.preview_path)
    assert streams["video"]["codec_name"] == "h264" and streams["video"]["pix_fmt"] == "yuv420p"
    assert (streams["video"]["width"], streams["video"]["height"]) == (854, 480)
    assert streams["audio"]["codec_name"] == "aac"
    data = open(out.preview_path, "rb").read()
    assert data.index(b"moov") < data.index(b"mdat")  # +faststart: playable before the whole file is in


@needs_ffmpeg
def test_short_portrait_clip_without_sound(tmp_path, work):
    """Under a second: the frame comes from 0 s. Portrait: the short edge (width) is the one capped; never scaled up."""
    src = _clip(tmp_path / "short.mp4", size="360x640", seconds=0.5, audio=False)
    out = previews.make(str(src), str(work), "video")
    assert (out.width, out.height) == (360, 640)
    assert out.duration_seconds < 1
    with Image.open(out.thumb_path) as t:
        assert t.size == (180, 320)
    streams = _streams(out.preview_path)
    assert (streams["video"]["width"], streams["video"]["height"]) == (360, 640)
    assert "audio" not in streams


@needs_ffmpeg
def test_video_over_size_limit_gets_thumb_only(tmp_path, work, monkeypatch):
    monkeypatch.setattr(get_settings(), "preview_video_max_mb", 1)
    src = _clip(tmp_path / "clip.mp4", seconds=1)
    out = previews.make(str(src), str(work), "video", size_bytes=2 * 1024 * 1024)
    assert out.thumb_path and out.preview_path is None


@needs_ffmpeg
def test_audio_gets_length_only(tmp_path, work):
    src = tmp_path / "note.m4a"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=1.5", "-c:a", "aac", str(src)], check=True, timeout=60)
    out = previews.make(str(src), str(work), "audio")
    assert 1.4 <= out.duration_seconds <= 1.7
    assert out.thumb_path is None and out.preview_path is None and out.width is None


@needs_ffmpeg
def test_transcode_timeout_keeps_thumb(tmp_path, work, monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "preview_video_timeout_seconds", 0.001)
    src = _clip(tmp_path / "clip.mp4", seconds=1)
    out = previews.make(str(src), str(work), "video")
    assert out.thumb_path and out.preview_path is None
    assert "timed out" in caplog.text


def test_missing_ffmpeg_is_logged_once_and_skipped(tmp_path, work, monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "ffmpeg_path", "no-such-ffmpeg-xyz")
    monkeypatch.setattr(get_settings(), "ffprobe_path", "no-such-ffprobe-xyz")
    monkeypatch.setattr(previews, "_missing_logged", set())
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"\x00" * 100)
    for _ in range(2):
        out = previews.make(str(src), str(work), "video")
        assert out == previews.Derived()
    assert caplog.text.count("no-such-ffmpeg-xyz not found") == 1
    assert caplog.text.count("no-such-ffprobe-xyz not found") == 1


# --- attach: storing, recording, never raising -------------------------------------------------------

class FakeDB:
    def __init__(self, fail_commit=False):
        self.fail_commit, self.commits, self.rollbacks, self.added = fail_commit, 0, 0, []

    def add(self, row):
        self.added.append(row)

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("database went away")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _media(content_type="image/jpeg", name="p.jpg"):
    return Media(id=uuid.uuid4(), item_id=uuid.uuid4(), source="whatsapp", content_type=content_type,
                 original_name=name, state="in_storage", size_bytes=10, received_at=datetime.now(timezone.utc))


def _photo(tmp_path):
    workdir = tmp_path / "vai-x"
    workdir.mkdir(exist_ok=True)
    src = workdir / "f"
    Image.new("RGB", (2000, 1000), (10, 120, 10)).save(src, "JPEG")
    return src


def test_attach_stores_and_records(tmp_path, monkeypatch):
    stored = {}
    monkeypatch.setattr(previews.storage, "upload_file", lambda key, path, ct: stored.update({key: ct}))
    media, db = _media(), FakeDB()
    previews.attach(db, media, str(_photo(tmp_path)))
    assert stored == {f"previews/{media.id}/thumb.jpg": "image/jpeg", f"previews/{media.id}/preview.jpg": "image/jpeg"}
    assert media.thumb_key == f"previews/{media.id}/thumb.jpg"
    assert media.preview_key == f"previews/{media.id}/preview.jpg"
    days = (media.preview_expires_at - datetime.now(timezone.utc)).total_seconds() / 86400
    assert get_settings().preview_keep_days - 0.01 < days <= get_settings().preview_keep_days
    assert (media.width, media.height) == (2000, 1000)
    assert db.commits == 1 and [e.type for e in db.added] == ["media.preview"]
    assert not (tmp_path / "vai-x" / "previews").exists()  # its scratch folder is gone


def test_attach_preview_upload_fails_thumb_still_recorded(tmp_path, monkeypatch):
    def upload(key, path, ct):
        if "preview" in key.rsplit("/", 1)[-1]:
            raise OSError("storage full")
    monkeypatch.setattr(previews.storage, "upload_file", upload)
    media = _media()
    previews.attach(FakeDB(), media, str(_photo(tmp_path)))
    assert media.thumb_key and media.preview_key is None and media.preview_expires_at is None


def test_attach_never_raises(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(previews.storage, "upload_file", lambda *a: None)
    db = FakeDB(fail_commit=True)
    previews.attach(db, _media(), str(_photo(tmp_path)))  # no exception
    assert db.rollbacks == 1 and "previews for media" in caplog.text

    def boom(*a, **k):
        raise MemoryError("huge")
    monkeypatch.setattr(previews, "make", boom)
    previews.attach(FakeDB(), _media(), str(_photo(tmp_path)))


def test_attach_skips_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(previews, "make", lambda *a, **k: pytest.fail("make() called for a PDF"))
    db = FakeDB()
    previews.attach(db, _media("application/pdf", "a.pdf"), str(_photo(tmp_path)))
    assert db.commits == 0


# --- playlists: never followed ----------------------------------------------------------------------

def _refuse_further_steps(monkeypatch):
    def never(*a, **k):
        raise AssertionError("a playlist must not get a frame or a preview")
    monkeypatch.setattr(previews, "_video_frame", never)
    monkeypatch.setattr(previews, "_video_preview", never)


@needs_ffmpeg
@pytest.mark.parametrize("text", [
    "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{target}\n#EXT-X-ENDLIST\n",  # HLS named .mp4
    "ffconcat version 1.0\nfile '{target}'\n",  # concat named .mp4
    "\ufeff  #EXTM3U\n{target}\n",  # a BOM and blanks in front
])
def test_a_playlist_named_mp4_stops_the_video_work(tmp_path, work, monkeypatch, text):
    target = _clip(tmp_path / "secret.mp4", seconds=1)  # what the playlist points at: must never be read
    src = tmp_path / "rally.mp4"
    src.write_text(text.format(target=target.as_posix()), encoding="utf-8")
    _refuse_further_steps(monkeypatch)
    out = previews.make(str(src), str(work), "video")
    assert out.thumb_path is None and out.preview_path is None and out.width is None
    assert any("playlist" in e for e in out.errors), out.errors


@needs_ffmpeg
def test_ffprobe_refusing_a_demuxer_is_a_playlist_refusal(tmp_path, work, monkeypatch):
    """Past the header check, -format_whitelist still refuses a format that is not a video (an SDP file, which would
    open RTP streams), and that refusal stops the work too."""
    src = tmp_path / "x.mp4"
    sdp = ["v=0", "o=- 0 0 IN IP4 127.0.0.1", "s=x", "c=IN IP4 127.0.0.1", "t=0 0", "m=video 5004 RTP/AVP 96", ""]
    src.write_text(chr(10).join(sdp))
    assert not previews._looks_like_playlist(str(src))
    with pytest.raises(previews.PlaylistRefused):
        previews.probe(str(src))
    _refuse_further_steps(monkeypatch)
    out = previews.make(str(src), str(work), "video")
    assert out.thumb_path is None and "not a video" in out.errors[0]


def test_playlist_refusal_skips_frame_and_preview_without_ffmpeg(tmp_path, work, monkeypatch):
    def playlist(src):
        raise previews.PlaylistRefused("refused a playlist file (hls)")
    monkeypatch.setattr(previews, "probe", playlist)
    _refuse_further_steps(monkeypatch)
    src = tmp_path / "v.mp4"
    src.write_bytes(b"\x00" * 100)
    out = previews.make(str(src), str(work), "video")
    assert out.errors == ["ffprobe: refused a playlist file (hls)"] and out.thumb_path is None


@needs_ffmpeg
def test_a_broken_video_still_tries_the_frame(tmp_path, work, monkeypatch):
    """A non-playlist ffprobe failure does not stop the work: the frame step still runs (and fails on its own)."""
    calls = []
    real = previews._video_frame
    monkeypatch.setattr(previews, "_video_frame", lambda *a: calls.append(1) or real(*a))
    src = tmp_path / "broken.mp4"
    src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 500)
    out = previews.make(str(src), str(work), "video")
    assert calls and out.thumb_path is None
    assert any(e.startswith("ffprobe:") for e in out.errors)


def test_store_failure_is_recorded(tmp_path, monkeypatch):
    def refused(*a, **k):
        raise RuntimeError("bucket full")
    monkeypatch.setattr(previews.storage, "upload_file", refused)
    thumb = tmp_path / "thumb.jpg"
    Image.new("RGB", (10, 10)).save(thumb, "JPEG")
    out = previews.Derived(thumb_path=str(thumb))
    assert previews.store("footage/abc", out) == (None, None)
    assert out.errors == ["store: RuntimeError: bucket full"]


def test_ffmpeg_gets_the_demuxer_whitelist_and_threads(monkeypatch):
    monkeypatch.setattr(get_settings(), "preview_threads", 3)
    args = previews._ffmpeg_args("ffmpeg")
    assert args[args.index("-format_whitelist") + 1] == previews.DEMUXERS
    assert "hls" not in previews.DEMUXERS.split(",") and "concat" not in previews.DEMUXERS.split(",")
    assert "image2" not in previews.DEMUXERS.split(",")
    assert args[args.index("-threads") + 1] == "3"
