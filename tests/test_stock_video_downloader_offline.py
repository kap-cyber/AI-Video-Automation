"""Offline tests for M2 stage S4: pipelines/stock_video_downloader.py.

Small MP4 files are generated locally with FFmpeg (testsrc/sine); HTTP is a fake
that serves those bytes. Any real network call fails the test. Everything is
written to temp folders. Run from the project root:
    python -m tests.test_stock_video_downloader_offline
"""

import hashlib
import io
import logging
import subprocess
import sys
import tempfile
from collections import namedtuple
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_video_downloader as dl

URL = "https://cdn.pixabay.com/video/2024/01/01/123_medium.mp4?token=SECRET-TOKEN-XYZ"
Usage = namedtuple("Usage", "total used free")


def make_media(folder: Path, ffmpeg: str) -> dict:
    """Generate the test files once."""
    specs = {
        "good": ["-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=6", "-c:v", "libx264",
                 "-pix_fmt", "yuv420p", "-movflags", "+faststart"],
        "mpeg4": ["-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=6", "-c:v", "mpeg4"],
        "hevc": ["-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=6", "-c:v", "libx265",
                 "-x265-params", "log-level=error", "-tag:v", "hvc1"],
        "small": ["-f", "lavfi", "-i", "testsrc=size=960x540:rate=10:duration=6", "-c:v", "libx264",
                  "-pix_fmt", "yuv420p"],
        "short": ["-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=3", "-c:v", "libx264",
                  "-pix_fmt", "yuv420p"],
        "audio": ["-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-c:a", "aac"],
    }
    files = {}
    for name, args in specs.items():
        out = folder / f"{name}.mp4"
        subprocess.run([ffmpeg, "-v", "error", "-y", *args, str(out)], check=True, capture_output=True)
        files[name] = out.read_bytes()
    webm = folder / "clip.webm"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=6",
                    "-c:v", "libvpx-vp9", "-deadline", "realtime", str(webm)], check=True, capture_output=True)
    files["webm"] = webm.read_bytes()
    return files


class FakeResponse:
    def __init__(self, body=b"", status=200, ctype="video/mp4", length="auto", headers=None,
                 fail_after=None, fail_with=None):
        self.status_code, self.body = status, body
        self.headers = {}
        if ctype is not None:
            self.headers["Content-Type"] = ctype
        if length == "auto":
            self.headers["Content-Length"] = str(len(body))
        elif length is not None:
            self.headers["Content-Length"] = str(length)
        self.headers.update(headers or {})
        self.fail_after, self.fail_with, self.closed, self.read = fail_after, fail_with, False, 0

    def iter_content(self, chunk_size=1):
        chunk_size = min(chunk_size, 4096)        # small pieces so failures can happen mid-file
        for i in range(0, len(self.body), chunk_size):
            if self.fail_after is not None and i >= self.fail_after:
                raise self.fail_with
            self.read += len(self.body[i:i + chunk_size])
            yield self.body[i:i + chunk_size]

    def close(self):
        self.closed = True


class FakeGet:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, url, **kw):
        self.calls.append({"url": url, **kw})
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


def candidate(id_=123, w=1280, h=720, duration=6, size=None, url=URL, approved=None, fmt="mp4"):
    video = {"id": id_, "page_url": f"https://pixabay.com/videos/x-{id_}/", "type": "film",
             "tags": ["earthquake", "ground"], "duration_seconds": duration,
             "contributor": {"name": "maker", "user_id": 7, "profile_url": "https://pixabay.com/users/maker-7/"},
             "selected": {"label": "medium", "width": w, "height": h, "size_bytes": size, "format": fmt,
                          "url": url, "thumbnail_url": "https://cdn.pixabay.com/video/123_medium.jpg",
                          "meets_target": True}}
    c = {"rank": 1, "id": id_, "score": 80.0, "video": video}
    if approved is not None:
        c["approved"] = approved
    return c


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def raises(fn, cls):
        try:
            fn()
        except cls as e:
            return e
        except BaseException as e:
            return AssertionError(f"{type(e).__name__}: {e}")
        return None

    ffmpeg, ffprobe = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(requests.Session, "request", no_net):
        tmp = Path(tmp)
        media = make_media(tmp / "media", ffmpeg) if (tmp / "media").mkdir() is None else None
        counter = [0]

        def lib():
            counter[0] += 1
            return tmp / f"lib{counter[0]}"

        def run(fake, cand=None, library=None, **kw):
            library = library or lib()
            with mock.patch.object(dl.requests, "get", fake):
                result = dl.download_clip(cand or candidate(), library, approved=True, **kw)
            return result, library

        def folder_files(library):
            d = library / "pixabay"
            return sorted(p.name for p in d.iterdir()) if d.exists() else []

        def fail(fake, cls, cand=None, **kw):
            library = lib()
            with mock.patch.object(dl.requests, "get", fake):
                err = raises(lambda: dl.download_clip(cand or candidate(), library, approved=True, **kw), cls)
            return err, library

        # ---------------- Success ----------------
        good = media["good"]
        fake = FakeGet(FakeResponse(good))
        res, library = run(fake, shot_duration_seconds=4.0)
        final = library / "pixabay" / "123_1280x720.mp4"
        check("success: downloaded, validated and moved to <library>/pixabay/<id>_<w>x<h>.mp4",
              res["status"] == "downloaded" and final.exists() and Path(res["local_path"]) == final, res)
        check("success: no .part file left, only the final file", folder_files(library) == ["123_1280x720.mp4"],
              folder_files(library))
        check("success: SHA-256 equals the hash of the served bytes and of the file on disk",
              res["sha256"] == hashlib.sha256(good).hexdigest() == hashlib.sha256(final.read_bytes()).hexdigest())
        check("success: byte count recorded", res["file_size_bytes"] == len(good) == final.stat().st_size)
        check("success: probe facts recorded (mp4, h264, 1280x720, ~6 s, video stream)",
              res["probe"]["codec"] == "h264" and (res["probe"]["width"], res["probe"]["height"]) == (1280, 720)
              and abs(res["probe"]["duration_seconds"] - 6) < 0.2 and "mp4" in res["probe"]["container"], res["probe"])
        check("success: streaming GET with 10 s connect / 60 s read timeouts, redirects handled manually",
              len(fake.calls) == 1 and fake.calls[0]["stream"] is True and fake.calls[0]["timeout"] == (10, 60)
              and fake.calls[0]["allow_redirects"] is False, fake.calls)
        check("success: metadata kept for S5 (id, page, contributor, tags, rendition, license)",
              res["pixabay_id"] == 123 and res["page_url"] and res["contributor"]["name"] == "maker"
              and res["rendition_label"] == "medium" and res["license"] == "Pixabay Content License")
        check("success: recorded source URL has no query string (token not stored)",
              "SECRET" not in str(res) and res["source_url"] == "https://cdn.pixabay.com/video/2024/01/01/123_medium.mp4")
        check("no library.json or other files created (S5 not implemented)",
              not (library / "library.json").exists() and sorted(p.name for p in library.iterdir()) == ["pixabay"])

        # ---------------- Approval and candidate ----------------
        fake = FakeGet()
        with mock.patch.object(dl.requests, "get", fake):
            err = raises(lambda: dl.download_clip(candidate(), lib()), dl.NotApprovedError)
        check("not approved -> NotApprovedError, no request", isinstance(err, dl.NotApprovedError) and not fake.calls, err)
        res2, _ = run(FakeGet(FakeResponse(good)), cand=candidate(approved=True))
        check("approval may come from the candidate's own 'approved': true", res2["status"] == "downloaded")
        for label, cand in (("no id", {"video": {"selected": {}}}), ("no selected", {"video": {"id": 5, "duration_seconds": 6}}),
                            ("bad width", candidate(w=0)), ("not mp4", candidate(fmt="webm")),
                            ("no duration", candidate(duration=None)), ("not a dict", "clip")):
            fake = FakeGet()
            with mock.patch.object(dl.requests, "get", fake):
                err = raises(lambda: dl.download_clip(cand, lib(), approved=True), dl.InvalidCandidateError)
            check(f"invalid candidate ({label}) -> InvalidCandidateError, no request",
                  isinstance(err, dl.InvalidCandidateError) and not fake.calls, err)

        # ---------------- URL security ----------------
        ok_urls = ["https://cdn.pixabay.com/video/a.mp4", "https://pixabay.com/a.mp4",
                   "https://CDN.Pixabay.COM./video/a.mp4", "https://cdn.pixabay.com:443/v.mp4"]
        check("URL: pixabay.com and subdomains such as cdn.pixabay.com accepted",
              all(dl.check_url(u) == u for u in ok_urls))
        bad_urls = ["http://cdn.pixabay.com/a.mp4", "https://pixabay.com.evil.com/a.mp4",
                    "https://evilpixabay.com/a.mp4", "https://cdn.pixabay.com.attacker.net/a.mp4",
                    "https://cdn.pixabay.com@evil.com/a.mp4", "https://user:pw@cdn.pixabay.com/a.mp4",
                    "https://127.0.0.1/a.mp4", "https://[::1]/a.mp4", "https://10.0.0.5/a.mp4",
                    "https://localhost/a.mp4", "https://cdn.pixabay.com:8443/a.mp4", "ftp://cdn.pixabay.com/a.mp4",
                    "file:///C:/Windows/win.ini", "", None, "https://", "https://pixabay.co/a.mp4"]
        wrong = [u for u in bad_urls if not isinstance(raises(lambda: dl.check_url(u), dl.UnsafeURLError),
                                                         dl.UnsafeURLError)]
        check("URL: other domains, look-alikes, http, credentials, IPs, localhost, odd ports rejected", wrong == [], wrong)
        fake = FakeGet()
        err, library = fail(fake, dl.UnsafeURLError, cand=candidate(url="https://evil.com/123.mp4"))
        check("URL: unsafe candidate URL -> no request at all", isinstance(err, dl.UnsafeURLError) and not fake.calls)
        fake = FakeGet(FakeResponse(status=302, ctype=None, length=None,
                                    headers={"Location": "https://cdn2.pixabay.com/video/123.mp4"}),
                       FakeResponse(good))
        res3, _ = run(fake)
        check("redirect to another pixabay.com host is followed (each hop checked)",
              res3["status"] == "downloaded" and fake.calls[1]["url"] == "https://cdn2.pixabay.com/video/123.mp4"
              and res3["source_url"] == "https://cdn2.pixabay.com/video/123.mp4")
        fake = FakeGet(FakeResponse(status=301, ctype=None, length=None, headers={"Location": "/video/moved.mp4"}),
                       FakeResponse(good))
        run(fake)
        check("relative redirect resolved against the same pixabay host",
              fake.calls[1]["url"] == "https://cdn.pixabay.com/video/moved.mp4")
        for target in ("https://evil.com/x.mp4", "http://cdn.pixabay.com/x.mp4", "https://169.254.169.254/latest",
                       "https://pixabay.com.evil.com/x.mp4"):
            fake = FakeGet(FakeResponse(status=302, ctype=None, length=None, headers={"Location": target}))
            err, library = fail(fake, dl.UnsafeURLError)
            check(f"redirect to {target} is refused before it is requested",
                  isinstance(err, dl.UnsafeURLError) and len(fake.calls) == 1 and folder_files(library) == [], err)
        loop = [FakeResponse(status=302, ctype=None, length=None, headers={"Location": URL}) for _ in range(4)]
        fake = FakeGet(*loop)
        err, _ = fail(fake, dl.DownloadHTTPError)
        check("more than 3 redirects -> DownloadHTTPError", isinstance(err, dl.DownloadHTTPError)
              and len(fake.calls) == 4, err)
        err, _ = fail(FakeGet(FakeResponse(status=302, ctype=None, length=None)), dl.DownloadHTTPError)
        check("redirect without Location -> DownloadHTTPError", isinstance(err, dl.DownloadHTTPError), err)

        # ---------------- HTTP errors (no retry) ----------------
        for status in (403, 404, 500):
            fake = FakeGet(FakeResponse(b"denied", status=status, ctype="text/html"), FakeResponse(good))
            err, library = fail(fake, dl.DownloadHTTPError)
            check(f"HTTP {status} -> DownloadHTTPError(status={status}), exactly one request, nothing left",
                  isinstance(err, dl.DownloadHTTPError) and err.status == status and len(fake.calls) == 1
                  and folder_files(library) == [], err)
        for label, resp in (("text/html", FakeResponse(good, ctype="text/html")),
                            ("missing", FakeResponse(good, ctype=None)),
                            ("application/octet-stream", FakeResponse(good, ctype="application/octet-stream"))):
            err, library = fail(FakeGet(resp), dl.DownloadHTTPError)
            check(f"content type {label} rejected (MP4 expected), nothing written",
                  isinstance(err, dl.DownloadHTTPError) and folder_files(library) == [], err)
        res4, _ = run(FakeGet(FakeResponse(good, ctype="video/mp4; charset=binary")))
        check("content type with parameters ('video/mp4; ...') accepted", res4["status"] == "downloaded")

        # ---------------- Timeouts and interruptions ----------------
        cases = [("connection timeout", requests.ConnectTimeout("connect timed out"), dl.DownloadTimeoutError),
                 ("read timeout before data", requests.ReadTimeout("read timed out"), dl.DownloadTimeoutError),
                 ("connection refused", requests.ConnectionError("refused"), dl.DownloadHTTPError)]
        for label, exc, cls in cases:
            fake = FakeGet(exc, FakeResponse(good))
            err, library = fail(fake, cls)
            check(f"{label} -> {cls.__name__}, one attempt only", isinstance(err, cls) and len(fake.calls) == 1, err)
        mid = [("read timeout mid-download", requests.ConnectionError("Read timed out."), dl.DownloadTimeoutError),
               ("connection dropped mid-download", requests.exceptions.ChunkedEncodingError("broken"),
                dl.DownloadInterruptedError),
               ("connection reset mid-download", requests.ConnectionError("Connection reset by peer"),
                dl.DownloadInterruptedError)]
        for label, exc, cls in mid:
            resp = FakeResponse(good, fail_after=len(good) // 2, fail_with=exc)
            err, library = fail(FakeGet(resp), cls)
            check(f"{label} -> {cls.__name__}, partial file removed, response closed",
                  isinstance(err, cls) and folder_files(library) == [] and resp.closed, err)
        err, library = fail(FakeGet(FakeResponse(good[:-1000], length=len(good))), dl.DownloadInterruptedError)
        check("Content-Length larger than bytes received -> interrupted, partial file removed",
              isinstance(err, dl.DownloadInterruptedError) and folder_files(library) == [], err)
        err, library = fail(FakeGet(FakeResponse(good, length=len(good) - 10)), dl.DownloadInterruptedError)
        check("Content-Length smaller than bytes received -> rejected", isinstance(err, dl.DownloadInterruptedError), err)
        err, _ = fail(FakeGet(FakeResponse(good, length="abc")), dl.DownloadHTTPError)
        check("invalid Content-Length header -> DownloadHTTPError", isinstance(err, dl.DownloadHTTPError), err)
        res5, _ = run(FakeGet(FakeResponse(good, length=None)))
        check("missing Content-Length is allowed (size still limited while streaming)", res5["status"] == "downloaded")

        # ---------------- Size limit ----------------
        fake = FakeGet()
        err, _ = fail(fake, dl.SizeLimitError, cand=candidate(size=70_000_000))
        check("candidate over 60 MB -> SizeLimitError before any request, message says no smaller rendition chosen",
              isinstance(err, dl.SizeLimitError) and not fake.calls and "no smaller rendition" in str(err), err)
        resp = FakeResponse(good, length=61_000_000)
        err, library = fail(FakeGet(resp), dl.SizeLimitError)
        check("Content-Length over the limit -> SizeLimitError, nothing streamed",
              isinstance(err, dl.SizeLimitError) and resp.read == 0 and folder_files(library) == [], err)
        resp = FakeResponse(good, length=None)
        err, library = fail(FakeGet(resp), dl.SizeLimitError, max_clip_bytes=len(good) // 3)
        check("no Content-Length and the stream passes the limit -> stopped early, partial file removed",
              isinstance(err, dl.SizeLimitError) and resp.read < len(good) and folder_files(library) == [], err)
        res6, _ = run(FakeGet(FakeResponse(good)), max_clip_bytes=len(good))
        check("limit is configurable (exactly at the limit passes)", res6["status"] == "downloaded")
        check("default per-clip limit is 60 MB", dl.MAX_CLIP_BYTES == 60_000_000)

        # ---------------- Disk space ----------------
        fake = FakeGet(FakeResponse(good))
        with mock.patch.object(dl.shutil, "disk_usage", return_value=Usage(10**9, 10**9 - 5_000_000, 5_000_000)):
            err, library = fail(fake, dl.DiskSpaceError)
        check("not enough free disk space -> DiskSpaceError before any request",
              isinstance(err, dl.DiskSpaceError) and not fake.calls and folder_files(library) == [], err)

        # ---------------- File validation ----------------
        def bad_file(body, cls=dl.FileValidationError, **kw):
            err, library = fail(FakeGet(FakeResponse(body)), cls, **kw)
            return err, library

        err, library = bad_file(media["webm"])
        check("wrong MP4 signature (WebM bytes served as video/mp4) -> FileValidationError, removed",
              isinstance(err, dl.FileValidationError) and "ftyp" in str(err) and folder_files(library) == [], err)
        err, _ = bad_file(b"\x00" * 5000)
        check("random bytes -> FileValidationError (no ftyp)", isinstance(err, dl.FileValidationError), err)
        err, library = bad_file(media["audio"])
        check("MP4 without a video stream -> FileValidationError", isinstance(err, dl.FileValidationError)
              and "no video stream" in str(err) and folder_files(library) == [], err)
        err, _ = bad_file(media["small"])
        check("dimension mismatch (960x540 file for a 1280x720 rendition) -> FileValidationError",
              isinstance(err, dl.FileValidationError) and "960x540" in str(err), err)
        err, _ = bad_file(media["short"])
        check("duration mismatch (3 s file, Pixabay says 6 s) -> FileValidationError",
              isinstance(err, dl.FileValidationError) and "differs" in str(err), err)
        err, _ = bad_file(good[: len(good) // 2])
        check("truncated MP4 -> FileValidationError", isinstance(err, dl.FileValidationError), err)
        fake = FakeGet()
        err, _ = fail(fake, dl.FileValidationError, shot_duration_seconds=10)
        check("clip shorter than shot + margin (6 s < 11 s) -> refused before any request",
              isinstance(err, dl.FileValidationError) and not fake.calls, err)
        err, library = fail(FakeGet(FakeResponse(good)), dl.FileValidationError, cand=candidate(duration=7),
                            shot_duration_seconds=5.5)
        check("ACTUAL duration checked against the shot (Pixabay says 7 s, file is 6 s, shot needs 6.5 s)",
              isinstance(err, dl.FileValidationError) and "shorter than the 6.5 s" in str(err)
              and folder_files(library) == [], err)
        probe_ok, _ = run(FakeGet(FakeResponse(good)), cand=candidate(w=1282, h=722))
        check("dimension tolerance ±4 px (1282x722 rendition vs 1280x720 file) passes", probe_ok["status"] == "downloaded")

        # ---------------- Codec policy ----------------
        for name, codec in (("mpeg4", "mpeg4"), ("hevc", "hevc")):
            r, _ = run(FakeGet(FakeResponse(media[name])))
            check(f"codec policy: non-H.264 codec '{codec}' accepted (installed FFmpeg decodes it)",
                  r["probe"]["codec"] == codec, r["probe"])
        with mock.patch.object(dl, "decodable_video_codecs", return_value=frozenset({"vp9"})):
            err, library = bad_file(good)
        check("codec policy: codec not decodable by the installed FFmpeg -> rejected",
              isinstance(err, dl.FileValidationError) and "cannot be decoded" in str(err) and folder_files(library) == [],
              err)
        with mock.patch.object(dl, "decodable_video_codecs", side_effect=OSError("ffmpeg missing")):
            err, _ = bad_file(good)
        check("codec policy: if the codec list cannot be read -> rejected (compatibility not established)",
              isinstance(err, dl.FileValidationError) and "could not be established" in str(err), err)
        real_run = subprocess.run

        def failing_decode(cmd, *a, **kw):
            if "-f" in cmd and "null" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "Invalid data found when processing input")
            return real_run(cmd, *a, **kw)
        with mock.patch.object(dl.subprocess, "run", failing_decode):
            err, _ = bad_file(good)
        check("codec policy: test decode errors -> rejected with the decoder message",
              isinstance(err, dl.FileValidationError) and "test decode" in str(err), err)
        codecs = dl.decodable_video_codecs(ffmpeg)
        check("installed FFmpeg decoder list parsed (h264, hevc, vp9, av1, mpeg4 present)",
              {"h264", "hevc", "vp9", "av1", "mpeg4"} <= codecs, sorted(codecs)[:20])

        # ---------------- Tools required ----------------
        fake = FakeGet()
        with mock.patch.dict("os.environ", {"FFMPEG_PATH": "", "FFPROBE_PATH": ""}), \
                mock.patch.object(dl.shutil, "which", return_value=None):
            err, _ = fail(fake, dl.ToolMissingError)
        check("ffprobe/ffmpeg missing -> ToolMissingError before any download", isinstance(err, dl.ToolMissingError)
              and not fake.calls, err)

        # ---------------- Atomic rename and file safety ----------------
        seen = {}
        real_validate = dl.validate_file

        def spy_validate(path, plan, **kw):
            seen["part_exists"] = Path(path).exists() and str(path).endswith(".part")
            seen["final_exists"] = (Path(path).parent / plan["filename"]).exists()
            return real_validate(path, plan, **kw)
        with mock.patch.object(dl, "validate_file", spy_validate):
            run(FakeGet(FakeResponse(good)))
        check("atomic: validation runs on the .part file; the final name appears only after it passes",
              seen == {"part_exists": True, "final_exists": False}, seen)
        library = lib()
        (library / "pixabay").mkdir(parents=True)
        existing = library / "pixabay" / "123_1280x720.mp4"
        existing.write_bytes(b"someone else's file")
        fake = FakeGet(FakeResponse(good))
        with mock.patch.object(dl.requests, "get", fake):
            err = raises(lambda: dl.download_clip(candidate(), library, approved=True), dl.DestinationExistsError)
        check("existing final file -> DestinationExistsError, no request, file untouched",
              isinstance(err, dl.DestinationExistsError) and not fake.calls
              and existing.read_bytes() == b"someone else's file", err)
        library = lib()
        (library / "pixabay").mkdir(parents=True)
        (library / "pixabay" / "123_1280x720.mp4.part").write_bytes(b"stale")
        r, _ = run(FakeGet(FakeResponse(good)), library=library)
        check("stale .part from an earlier failed attempt is replaced",
              r["status"] == "downloaded" and folder_files(library) == ["123_1280x720.mp4"])
        real_rename, attempts = dl.os.rename, []

        def locked_once(src, dst):
            attempts.append(1)
            if len(attempts) == 1:
                raise PermissionError("file in use")
            return real_rename(src, dst)
        with mock.patch.object(dl.os, "rename", locked_once), mock.patch.object(dl.time, "sleep") as slept:
            r, library = run(FakeGet(FakeResponse(good)))
        check("Windows lock on rename: exactly one short retry, then success",
              r["status"] == "downloaded" and len(attempts) == 2 and slept.call_count == 1
              and folder_files(library) == ["123_1280x720.mp4"])
        with mock.patch.object(dl.os, "rename", side_effect=PermissionError("locked")), \
                mock.patch.object(dl.time, "sleep") as slept:
            err, library = fail(FakeGet(FakeResponse(good)), PermissionError)
        check("rename still locked after the one retry -> error, partial file removed, no further retries",
              isinstance(err, PermissionError) and slept.call_count == 1 and folder_files(library) == [], err)
        with mock.patch.object(dl, "_stream_to", side_effect=KeyboardInterrupt):
            err, library = fail(FakeGet(FakeResponse(good)), KeyboardInterrupt)
        check("even an interrupt (Ctrl+C) during download leaves no partial file",
              isinstance(err, KeyboardInterrupt) and folder_files(library) == [], err)

        # ---------------- No secrets in logs or errors ----------------
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logging.getLogger(dl.__name__).addHandler(handler)
        logging.getLogger(dl.__name__).setLevel(logging.DEBUG)
        try:
            run(FakeGet(FakeResponse(good)))
            e403, _ = fail(FakeGet(FakeResponse(b"x", status=403, ctype="text/html")), dl.DownloadHTTPError)
            eto, _ = fail(FakeGet(requests.ConnectTimeout(f"timeout for {URL}")), dl.DownloadTimeoutError)
        finally:
            logging.getLogger(dl.__name__).removeHandler(handler)
            logging.getLogger(dl.__name__).setLevel(logging.NOTSET)
        check("query strings/tokens never appear in logs or error messages",
              "SECRET" not in stream.getvalue() + str(e403) + str(eto) and "123" in stream.getvalue(),
              stream.getvalue() + str(e403) + str(eto))
        fake = FakeGet(FakeResponse(good))
        run(fake)
        check("thumbnails are never requested (exactly one request, to the selected rendition URL)",
              [c["url"] for c in fake.calls] == [URL])
        check("no real network call was attempted", no_net.call_count == 0)
    src = Path(dl.__file__).read_text(encoding="utf-8")
    check("S5+ not implemented: no library.json handling or multi-clip download in the downloader",
          "library.json" not in src and not hasattr(dl, "download_selection"))
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail in ("", None) else f"\n         {detail}"))
    passed = sum(ok for _, ok, _ in results)
    print(f"{passed}/{len(results)} checks passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
