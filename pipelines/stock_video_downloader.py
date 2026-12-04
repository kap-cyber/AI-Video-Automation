"""M2 stage S4: download ONE approved Pixabay clip and validate it.

download_clip(candidate, library_dir, approved=True, shot_duration_seconds=...)
  1. checks the candidate, approval, ffprobe/ffmpeg, the URL, the size limit and
     free disk space BEFORE any network request;
  2. streams the selected M1 rendition (10 s connect / 60 s read timeouts) into
     <library>/pixabay/<id>_<w>x<h>.mp4.part, counting bytes and hashing (SHA-256);
     redirects are followed by hand (max 3) and every hop must pass the URL check;
  3. validates HTTP (200, MP4 content type, Content-Length), the MP4 signature,
     and the file with ffprobe/ffmpeg (container, video stream, size, duration,
     codec decodable by the installed FFmpeg plus a short test decode);
  4. renames .part -> .mp4 only after everything passed, never over an existing file.
Any failure removes the .part file. No automatic retries (only one short retry of
the final rename when Windows reports the file as locked). Thumbnails are never
downloaded. No library index / duplicate handling here (that is S5).

Codec policy: a codec is accepted when the installed FFmpeg lists a decoder for
it (`ffmpeg -codecs`, flags D and V) AND decoding the first seconds of the file
with that FFmpeg finishes without errors. If FFmpeg/ffprobe are missing or the
check cannot run, the file is rejected (compatibility not established).
"""

import hashlib
import ipaddress
import json
import logging
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LIBRARY_DIR = PROJECT_ROOT / "assets" / "stock_videos"
SOURCE_DIR = "pixabay"

MAX_CLIP_BYTES = 60_000_000             # 60 MB per clip (configurable per call)
DISK_RESERVE_BYTES = 200_000_000        # keep this much free beyond the clip
CONNECT_TIMEOUT, READ_TIMEOUT = 10, 60
CHUNK_BYTES = 256 * 1024
MAX_REDIRECTS = 3
DURATION_TOLERANCE_SECONDS = 1.0        # actual vs Pixabay-reported duration
DIMENSION_TOLERANCE_PX = 4              # actual vs selected rendition width/height
DEFAULT_DURATION_MARGIN = 1.0           # clip must be >= shot duration + this (same as S2)
PROBE_TIMEOUT_SECONDS = 60
TEST_DECODE_SECONDS = 2
RENAME_RETRY_WAIT_SECONDS = 1.0
ALLOWED_DOMAIN = "pixabay.com"
MP4_CONTENT_TYPES = ("video/mp4", "application/mp4", "video/x-m4v")
USER_AGENT = "video-generation-stock-downloader/1"


# ---------------- Errors ----------------

class DownloadError(RuntimeError):
    """Base class; messages never contain query strings, headers or keys."""


class InvalidCandidateError(DownloadError):
    pass


class NotApprovedError(DownloadError):
    pass


class UnsafeURLError(DownloadError):
    pass


class ToolMissingError(DownloadError):
    pass


class DestinationExistsError(DownloadError):
    pass


class DownloadHTTPError(DownloadError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class DownloadTimeoutError(DownloadError):
    pass


class DownloadInterruptedError(DownloadError):
    pass


class SizeLimitError(DownloadError):
    pass


class DiskSpaceError(DownloadError):
    pass


class FileValidationError(DownloadError):
    pass


# ---------------- URL safety ----------------

def safe_url(url) -> str:
    """URL for messages: scheme, host and path only (no query string or fragment)."""
    try:
        parts = urlsplit(str(url))
        return f"{parts.scheme}://{parts.hostname or ''}{parts.path}"
    except ValueError:
        return "<invalid url>"


def check_url(url) -> str:
    """Return the URL if it is https on pixabay.com or a subdomain of it; else raise."""
    if not isinstance(url, str) or not url:
        raise UnsafeURLError("download URL is missing")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeURLError("download URL is malformed") from None
    if parts.scheme != "https":
        raise UnsafeURLError(f"download URL must use https: {safe_url(url)}")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("download URL must not contain credentials")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError("download URL has no host")
    try:
        ipaddress.ip_address(host)
        raise UnsafeURLError(f"download URL must use a pixabay.com host name, not an IP address: {host}")
    except ValueError:
        pass
    if not (host == ALLOWED_DOMAIN or host.endswith("." + ALLOWED_DOMAIN)):
        raise UnsafeURLError(f"download host is not pixabay.com: {host}")
    if port not in (None, 443):
        raise UnsafeURLError(f"download URL uses a non-standard port: {port}")
    return url


# ---------------- Tools ----------------

def find_tools() -> tuple[str, str]:
    """(ffmpeg, ffprobe) paths: FFMPEG_PATH / FFPROBE_PATH, the ffprobe next to ffmpeg,
    else PATH. Raises ToolMissingError if either is missing (D7: required)."""
    ffmpeg = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg")
    ffprobe = os.getenv("FFPROBE_PATH")
    if not ffprobe and ffmpeg:
        sibling = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
        ffprobe = str(sibling) if sibling.is_file() else None
    ffprobe = ffprobe or shutil.which("ffprobe")
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise ToolMissingError("ffmpeg not found (set FFMPEG_PATH or put ffmpeg on PATH); nothing downloaded")
    if not ffprobe or not Path(ffprobe).is_file():
        raise ToolMissingError("ffprobe not found (set FFPROBE_PATH or put ffprobe on PATH); nothing downloaded")
    return ffmpeg, ffprobe


_DECODERS_CACHE: dict[str, frozenset] = {}


def decodable_video_codecs(ffmpeg: str) -> frozenset:
    """Video codec names the installed FFmpeg can decode (from `ffmpeg -codecs`)."""
    if ffmpeg not in _DECODERS_CACHE:
        out = subprocess.run([ffmpeg, "-hide_banner", "-codecs"], capture_output=True, text=True,
                             timeout=PROBE_TIMEOUT_SECONDS).stdout
        names = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] == "D" and parts[0][2] == "V":
                names.add(parts[1])
        _DECODERS_CACHE[ffmpeg] = frozenset(names)
    return _DECODERS_CACHE[ffmpeg]


# ---------------- Candidate ----------------

def _video_of(candidate) -> dict:
    if isinstance(candidate, dict) and isinstance(candidate.get("video"), dict):
        return candidate["video"]          # an S3 candidates.json entry
    if isinstance(candidate, dict):
        return candidate                   # a bare M1 video dict
    raise InvalidCandidateError("candidate is not a dict")


def plan_download(candidate) -> dict:
    """The facts needed to download, taken from the candidate's selected M1 rendition."""
    video = _video_of(candidate)
    vid, sel = video.get("id"), video.get("selected")
    if isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0:
        raise InvalidCandidateError("candidate has no valid Pixabay id")
    if not isinstance(sel, dict):
        raise InvalidCandidateError(f"candidate {vid} has no selected rendition")
    w, h = sel.get("width"), sel.get("height")
    if not all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in (w, h)):
        raise InvalidCandidateError(f"candidate {vid} selected rendition has no valid width/height")
    if str(sel.get("format", "")).lower() != "mp4":
        raise InvalidCandidateError(f"candidate {vid} selected rendition is not MP4")
    size = sel.get("size_bytes")
    duration = video.get("duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0:
        raise InvalidCandidateError(f"candidate {vid} has no valid duration")
    return {"pixabay_id": vid, "url": sel.get("url"), "width": w, "height": h,
            "rendition_label": sel.get("label"),
            "size_bytes": size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else None,
            "duration_seconds": float(duration), "page_url": video.get("page_url"),
            "contributor": video.get("contributor"), "tags": video.get("tags"),
            "filename": f"{vid}_{w}x{h}.mp4"}


# ---------------- HTTP ----------------

def _open(url: str):
    """GET with streaming, manual redirects (each hop re-checked). Returns (response, final_url)."""
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url)
        try:
            response = requests.get(url, stream=True, allow_redirects=False,
                                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), headers={"User-Agent": USER_AGENT})
        except requests.ConnectTimeout:
            raise DownloadTimeoutError(f"connection timed out after {CONNECT_TIMEOUT} s: {safe_url(url)}") from None
        except requests.Timeout:
            raise DownloadTimeoutError(f"no data for {READ_TIMEOUT} s: {safe_url(url)}") from None
        except requests.RequestException as exc:
            raise DownloadHTTPError(f"request failed ({type(exc).__name__}): {safe_url(url)}") from None
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise DownloadHTTPError(f"redirect without a Location header: {safe_url(url)}",
                                        response.status_code)
            url = urljoin(url, location)
            continue
        return response, url
    raise DownloadHTTPError(f"more than {MAX_REDIRECTS} redirects")


def _content_length(response):
    value = response.headers.get("Content-Length")
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise DownloadHTTPError(f"invalid Content-Length header: {value!r}") from None
    if n < 0:
        raise DownloadHTTPError(f"invalid Content-Length header: {value!r}")
    return n


def _stream_to(response, part: Path, max_bytes: int) -> tuple[int, str]:
    digest, received = hashlib.sha256(), 0
    with open(part, "xb") as handle:
        try:
            for chunk in response.iter_content(chunk_size=CHUNK_BYTES):
                if not chunk:
                    continue
                received += len(chunk)
                if received > max_bytes:
                    raise SizeLimitError(f"download exceeded the per-clip limit of {max_bytes:,} bytes; stopped")
                digest.update(chunk)
                handle.write(chunk)
        except requests.Timeout:
            raise DownloadTimeoutError(f"no data for {READ_TIMEOUT} s during download") from None
        except (requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            text = str(exc).lower()
            if "timed out" in text or "timeout" in text:
                raise DownloadTimeoutError(f"no data for {READ_TIMEOUT} s during download") from None
            raise DownloadInterruptedError(f"download interrupted after {received:,} bytes") from None
        handle.flush()
        os.fsync(handle.fileno())
    return received, digest.hexdigest()


# ---------------- File validation ----------------

def _probe(ffprobe: str, path: Path) -> dict:
    try:
        run = subprocess.run([ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FileValidationError(f"ffprobe could not run ({type(exc).__name__})") from None
    if run.returncode != 0:
        raise FileValidationError("ffprobe could not read the file: " + (run.stderr.strip()[:200] or "no details"))
    try:
        return json.loads(run.stdout)
    except ValueError:
        raise FileValidationError("ffprobe returned unreadable output") from None


def _fps(rate) -> float | None:
    try:
        num, den = str(rate).split("/")
        return round(int(num) / int(den), 3) if int(den) else None
    except (ValueError, TypeError):
        return None


def validate_file(path, plan: dict, *, ffmpeg: str, ffprobe: str, min_duration_seconds: float = 0.0) -> dict:
    """Validate a downloaded file against the plan. Returns probe facts or raises FileValidationError."""
    path = Path(path)
    with open(path, "rb") as handle:
        head = handle.read(12)
    if len(head) < 12 or head[4:8] != b"ftyp":
        raise FileValidationError("not an MP4 file (no 'ftyp' box at the start)")
    info = _probe(ffprobe, path)
    fmt = info.get("format") or {}
    if "mp4" not in str(fmt.get("format_name", "")).split(","):
        raise FileValidationError(f"container is not MP4 ({fmt.get('format_name')})")
    video = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), None)
    if video is None:
        raise FileValidationError("the file has no video stream")
    width, height = video.get("width"), video.get("height")
    if not (isinstance(width, int) and isinstance(height, int)) or \
            abs(width - plan["width"]) > DIMENSION_TOLERANCE_PX or abs(height - plan["height"]) > DIMENSION_TOLERANCE_PX:
        raise FileValidationError(f"video is {width}x{height}, expected {plan['width']}x{plan['height']} "
                                  f"(±{DIMENSION_TOLERANCE_PX} px)")
    try:
        duration = float(fmt.get("duration") or video.get("duration"))
    except (TypeError, ValueError):
        raise FileValidationError("ffprobe reports no duration") from None
    if abs(duration - plan["duration_seconds"]) > DURATION_TOLERANCE_SECONDS:
        raise FileValidationError(f"duration {duration:.2f} s differs from Pixabay's {plan['duration_seconds']:g} s "
                                  f"by more than {DURATION_TOLERANCE_SECONDS:g} s")
    if duration < min_duration_seconds:
        raise FileValidationError(f"duration {duration:.2f} s is shorter than the {min_duration_seconds:g} s "
                                  "the shot needs")
    codec = video.get("codec_name")
    try:
        decodable = decodable_video_codecs(ffmpeg)
    except (OSError, subprocess.SubprocessError):
        raise FileValidationError("codec compatibility could not be established (ffmpeg -codecs failed)") from None
    if not codec or codec not in decodable:
        raise FileValidationError(f"video codec '{codec}' cannot be decoded by the installed FFmpeg")
    try:
        test = subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
                               "-t", str(TEST_DECODE_SECONDS), "-f", "null", "-"],
                              capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FileValidationError(f"codec compatibility could not be established ({type(exc).__name__})") from None
    if test.returncode != 0 or test.stderr.strip():
        raise FileValidationError(f"test decode of '{codec}' failed: " + (test.stderr.strip()[:200] or "no details"))
    return {"container": fmt.get("format_name"), "codec": codec, "profile": video.get("profile"),
            "pix_fmt": video.get("pix_fmt"), "width": width, "height": height,
            "duration_seconds": round(duration, 3), "fps": _fps(video.get("avg_frame_rate")),
            "has_audio": any(s.get("codec_type") == "audio" for s in info.get("streams") or [])}


# ---------------- Rename ----------------

def _finalize(part: Path, final: Path):
    """Move .part to the final name; never over an existing file. One short retry on a
    Windows lock (PermissionError), as approved; nothing else is retried."""
    if final.exists():
        raise DestinationExistsError(f"{final.name} already exists; not overwritten")
    try:
        os.rename(part, final)
    except PermissionError:
        time.sleep(RENAME_RETRY_WAIT_SECONDS)
        if final.exists():
            raise DestinationExistsError(f"{final.name} already exists; not overwritten") from None
        os.rename(part, final)


# ---------------- Public entry point ----------------

def download_clip(candidate, library_dir=None, *, approved: bool = False,
                  shot_duration_seconds: float | None = None,
                  duration_margin: float = DEFAULT_DURATION_MARGIN,
                  max_clip_bytes: int = MAX_CLIP_BYTES, disk_reserve_bytes: int = DISK_RESERVE_BYTES) -> dict:
    """Download and validate ONE approved candidate. Returns a result dict (no library index is written)."""
    if not (approved is True or (isinstance(candidate, dict) and candidate.get("approved") is True)):
        raise NotApprovedError("candidate is not approved; nothing downloaded")
    if isinstance(max_clip_bytes, bool) or not isinstance(max_clip_bytes, int) or max_clip_bytes <= 0:
        raise ValueError("max_clip_bytes must be a positive integer")
    plan = plan_download(candidate)
    ffmpeg, ffprobe = find_tools()
    check_url(plan["url"])
    if plan["size_bytes"] and plan["size_bytes"] > max_clip_bytes:
        raise SizeLimitError(f"clip {plan['pixabay_id']} is {plan['size_bytes']:,} bytes, over the per-clip limit "
                             f"of {max_clip_bytes:,}; not downloaded (no smaller rendition is chosen automatically)")
    shot = shot_duration_seconds if isinstance(shot_duration_seconds, (int, float)) \
        and not isinstance(shot_duration_seconds, bool) and shot_duration_seconds > 0 else 0.0
    needed = shot + duration_margin if shot else 0.0
    if needed and plan["duration_seconds"] < needed:
        raise FileValidationError(f"clip is {plan['duration_seconds']:g} s; the shot needs {needed:g} s")

    folder = Path(library_dir or DEFAULT_LIBRARY_DIR) / SOURCE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    final, part = folder / plan["filename"], folder / (plan["filename"] + ".part")
    if final.exists():
        raise DestinationExistsError(f"{final.name} already exists; not overwritten")
    expected = plan["size_bytes"] or max_clip_bytes
    free = shutil.disk_usage(folder).free
    if free < expected + disk_reserve_bytes:
        raise DiskSpaceError(f"not enough free disk space: {free:,} bytes free, need {expected + disk_reserve_bytes:,}")
    if part.exists():
        part.unlink()                    # stale partial download of this same clip

    response = None
    try:
        response, final_url = _open(plan["url"])
        if response.status_code != 200:
            raise DownloadHTTPError(f"HTTP {response.status_code} for {safe_url(final_url)}", response.status_code)
        ctype = str(response.headers.get("Content-Type", "")).split(";")[0].strip().lower()
        if ctype not in MP4_CONTENT_TYPES:
            raise DownloadHTTPError(f"unexpected content type '{ctype or 'missing'}' (MP4 expected)", 200)
        length = _content_length(response)
        if length is not None and length > max_clip_bytes:
            raise SizeLimitError(f"server reports {length:,} bytes, over the per-clip limit of {max_clip_bytes:,}; "
                                 "not downloaded")
        received, sha256 = _stream_to(response, part, max_clip_bytes)
        if length is not None and received != length:
            raise DownloadInterruptedError(f"received {received:,} bytes but Content-Length was {length:,}")
        if received == 0:
            raise FileValidationError("downloaded file is empty")
        probe = validate_file(part, plan, ffmpeg=ffmpeg, ffprobe=ffprobe, min_duration_seconds=needed)
        _finalize(part, final)
    except BaseException:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
        raise
    finally:
        if response is not None:
            response.close()
    log.info("stock clip %s downloaded (%dx%d, %d bytes)", plan["pixabay_id"], plan["width"], plan["height"], received)
    return {"status": "downloaded", "source": "pixabay", "pixabay_id": plan["pixabay_id"],
            "page_url": plan["page_url"], "contributor": plan["contributor"], "tags": plan["tags"],
            "rendition_label": plan["rendition_label"], "source_url": safe_url(final_url),
            "width": plan["width"], "height": plan["height"], "duration_seconds": plan["duration_seconds"],
            "file_size_bytes": received, "sha256": sha256, "local_path": str(final), "probe": probe,
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "license": "Pixabay Content License"}
