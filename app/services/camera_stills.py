"""A still picture and a short clip of a camera video, made when the desk asks (browsers cannot play MXF). Read straight from
the camera drive with a seek, so a 30 GB recording is not copied. One at a time, at low priority, on the CPU: the graphics
card is the slug model's. Kept in CAMERA_STILL_DIR, oldest deleted first beyond CAMERA_STILL_MB."""
import hashlib
import logging
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from app.config import get_settings
from app.services import camera, previews

log = logging.getLogger("camera")
CLIP_SECONDS = 20
WAIT_SECONDS = 45
_one = threading.BoundedSemaphore(1)
_waiting = threading.BoundedSemaphore(4)  # each holds one of the API's request threads: the rest are told to come back


class Busy(Exception):
    pass


class NotMade(Exception):
    pass


def make(video: camera.Video, clip: bool) -> Path:
    s = get_settings()
    folder = Path(s.camera_still_dir)
    name = hashlib.sha256(f"{video.path}|{video.size}|{video.modified}".encode()).hexdigest()[:40]
    out = folder / (name + (".mp4" if clip else ".jpg"))
    if out.is_file():
        os.utime(out)
        return out
    if not _waiting.acquire(blocking=False):
        raise Busy()
    try:
        mine = _one.acquire(timeout=WAIT_SECONDS)
    finally:
        _waiting.release()
    if not mine:
        raise Busy()
    try:
        if out.is_file():  # made while waiting
            return out
        src = camera.file_to_play(video)
        ffmpeg = previews._tool(s.ffmpeg_path)
        if src is None or ffmpeg is None:
            raise NotMade("no recording in this folder" if src is None else "ffmpeg is not installed")
        if previews._looks_like_playlist(str(src)):
            raise NotMade("not a video")
        folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=out.suffix, dir=folder)
        os.close(fd)
        try:
            for at in ("3", "0"):  # the first pictures of a recording are often black; a very short one has no 3rd second
                _ffmpeg(ffmpeg, str(src), at, tmp, clip)
                if os.path.getsize(tmp):
                    os.replace(tmp, out)
                    _prune(folder, keep=out)
                    return out
            raise NotMade("no picture in this file")
        finally:
            Path(tmp).unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError) as e:
        log.info("no camera preview of %s: %s", video.path, type(e).__name__)
        raise NotMade(type(e).__name__) from e
    finally:
        _one.release()


def _ffmpeg(ffmpeg: str, src: str, at: str, out: str, clip: bool) -> None:
    args = [*previews._ffmpeg_args(ffmpeg), "-ss", at, "-i", src]
    if clip:
        args += ["-t", str(CLIP_SECONDS), "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=-2:360", "-c:v", "libx264",
                 "-preset", "veryfast", "-crf", "30", "-profile:v", "main", "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-b:a", "64k", "-ac", "2", "-movflags", "+faststart"]
    else:
        args += ["-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5"]
    previews._run([*args, *previews._threads(), out], 90 if clip else 30)


_OWN = re.compile(r"[0-9a-f]{40}\.(?:jpg|mp4)")  # only pictures made here are ever deleted, whatever folder is set


def _prune(folder: Path, keep: Path) -> None:
    files = sorted((f for f in folder.iterdir() if _OWN.fullmatch(f.name) and f != keep), key=lambda f: f.stat().st_mtime)
    left = sum(f.stat().st_size for f in files) - get_settings().camera_still_mb * 1024 * 1024
    for f in files:
        if left <= 0:
            return
        left -= f.stat().st_size
        f.unlink(missing_ok=True)
