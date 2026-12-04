"""Offline tests for M2 stage S5: pipelines/stock_video_library.py (library.json,
reuse, duplicates, locking, cleanup).

Downloads go through the REAL S4 download_clip with a faked HTTP layer serving
small MP4s generated locally with FFmpeg. Any real network call fails the test.
Everything happens in temp folders. Run from the project root:
    python -m tests.test_stock_video_library_offline
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_video_downloader as dl
from pipelines import stock_video_library as lib
from tests.test_stock_video_downloader_offline import FakeGet, FakeResponse, candidate


def make_clip(path: Path, ffmpeg: str, pattern="testsrc"):
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size=1280x720:rate=10:duration=6",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True)
    return path.read_bytes()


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

    ffmpeg, _ = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(requests.Session, "request", no_net):
        tmp = Path(tmp)
        (tmp / "media").mkdir()
        clip_a = make_clip(tmp / "media" / "a.mp4", ffmpeg, "testsrc")
        clip_b = make_clip(tmp / "media" / "b.mp4", ffmpeg, "testsrc2")
        clip_c = make_clip(tmp / "media" / "c.mp4", ffmpeg, "smptebars")
        counter = [0]

        def new_lib():
            counter[0] += 1
            return tmp / f"lib{counter[0]}"

        def fetch(library, fake, cand=None, **kw):
            with mock.patch.object(dl.requests, "get", fake):
                return lib.fetch_clip(cand or candidate(), library, approved=True, **kw)

        def manifest(library):
            return json.loads((library / "library.json").read_text(encoding="utf-8"))

        def files(library):
            d = library / "pixabay"
            return sorted(p.name for p in d.iterdir()) if d.exists() else []

        # ---------------- New library ----------------
        library = new_lib()
        check("load_library on a missing library -> empty v1 library, nothing created",
              lib.load_library(library) == lib.new_library() and not library.exists())
        fake = FakeGet(FakeResponse(clip_a))
        r = fetch(library, fake)
        m = manifest(library)
        e = m["videos"].get("pixabay:123:1280x720", {})
        check("first fetch downloads once and creates library.json (schema stock_video_library v1)",
              r["status"] == "downloaded" and len(fake.calls) == 1 and m["schema"] == "stock_video_library"
              and m["version"] == 1 and list(m["videos"]) == ["pixabay:123:1280x720"], r)
        check("entry has every schema field", set(lib.REQUIRED) <= set(e), sorted(set(lib.REQUIRED) - set(e)))
        check("entry values: ok, relative path, size, SHA-256, codec, probe, license, no error",
              e["status"] == "ok" and e["local_path"] == "pixabay/123_1280x720.mp4"
              and e["file_size_bytes"] == len(clip_a) and e["sha256"] == lib.sha256_of(library / e["local_path"])
              and e["codec"] == "h264" and e["probe"]["width"] == 1280 and e["license"] == "Pixabay Content License"
              and e["error"] is None and e["contributor"]["name"] == "maker" and e["tags"], e)
        check("library layout: library.json + pixabay/<id>_<w>x<h>.mp4, lock released",
              sorted(p.name for p in library.iterdir()) == ["library.json", "pixabay"]
              and files(library) == ["123_1280x720.mp4"])

        # ---------------- Reuse without network ----------------
        fake = FakeGet()
        r = fetch(library, fake)
        check("existing valid clip reused: status reused, NO request", r["status"] == "reused" and fake.calls == [], r)
        check("reuse is verified, not trusted: verify_entry checks file + size + SHA-256",
              lib.verify_entry(library, e) == (True, None))
        err = raises(lambda: fetch(library, FakeGet(), shot_duration_seconds=10), dl.FileValidationError)
        check("reused clip too short for the shot -> refused, no request", isinstance(err, dl.FileValidationError), err)

        # ---------------- Missing file ----------------
        (library / "pixabay" / "123_1280x720.mp4").unlink()
        check("missing file detected", lib.verify_entry(library, manifest(library)["videos"]["pixabay:123:1280x720"])
              == (False, "file is missing"))
        fake = FakeGet(FakeResponse(clip_a))
        r = fetch(library, fake)
        check("status 'ok' with a missing file is NOT trusted: marked invalid, downloaded again once",
              r["status"] == "downloaded" and len(fake.calls) == 1 and any("file is missing" in n for n in r["notes"])
              and manifest(library)["videos"]["pixabay:123:1280x720"]["status"] == "ok", r["notes"])

        # ---------------- Hash mismatch ----------------
        path = library / "pixabay" / "123_1280x720.mp4"
        data = bytearray(path.read_bytes())
        data[-100] ^= 0xFF                                   # same size, different content
        path.write_bytes(bytes(data))
        check("hash mismatch detected (same size, one byte changed)",
              lib.verify_entry(library, manifest(library)["videos"]["pixabay:123:1280x720"])
              == (False, "SHA-256 differs from the library record"))
        fake = FakeGet(FakeResponse(clip_a))
        r = fetch(library, fake)
        aside = [f for f in files(library) if ".invalid-" in f]
        check("hash mismatch: entry invalidated, bad file moved aside (not deleted), fresh download",
              r["status"] == "downloaded" and len(fake.calls) == 1 and len(aside) == 1
              and (library / "pixabay" / aside[0]).read_bytes() == bytes(data)
              and lib.sha256_of(path) == manifest(library)["videos"]["pixabay:123:1280x720"]["sha256"], files(library))

        # ---------------- Duplicate content under another key ----------------
        fake = FakeGet(FakeResponse(clip_a))
        r = fetch(library, fake, cand=candidate(id_=500))
        m = manifest(library)
        dup = m["videos"]["pixabay:500:1280x720"]
        check("identical content (same SHA-256) under a new key: new copy removed, entry points to existing file",
              r["status"] == "duplicate_reused" and dup["duplicate_of"] == "pixabay:123:1280x720"
              and dup["local_path"] == "pixabay/123_1280x720.mp4" and "500_1280x720.mp4" not in files(library)
              and dup["sha256"] == m["videos"]["pixabay:123:1280x720"]["sha256"], (r["notes"], files(library)))
        fake = FakeGet()
        check("the duplicate key is then reused without a request",
              fetch(library, fake, cand=candidate(id_=500))["status"] == "reused" and fake.calls == [])
        fake = FakeGet(FakeResponse(clip_b))
        r = fetch(library, fake, cand=candidate(id_=600))
        check("different content gets its own file (no false duplicate)",
              r["status"] == "downloaded" and "600_1280x720.mp4" in files(library)
              and manifest(library)["videos"]["pixabay:600:1280x720"].get("duplicate_of") is None)
        check("unrelated entries preserved across updates",
              set(manifest(library)["videos"]) == {"pixabay:123:1280x720", "pixabay:500:1280x720",
                                                   "pixabay:600:1280x720"})

        # ---------------- Failed download status ----------------
        fake = FakeGet(FakeResponse(b"nope", status=404, ctype="text/html"))
        err = raises(lambda: fetch(library, fake, cand=candidate(id_=700)), dl.DownloadHTTPError)
        f = manifest(library)["videos"].get("pixabay:700:1280x720", {})
        check("failed download: error re-raised, recorded as status failed with type and message, one request",
              isinstance(err, dl.DownloadHTTPError) and len(fake.calls) == 1 and f.get("status") == "failed"
              and f["error"]["type"] == "DownloadHTTPError" and "404" in f["error"]["message"]
              and f["local_path"] is None and "700_1280x720.mp4" not in files(library), f)
        fetch_err = raises(lambda: fetch(library, FakeGet(FakeResponse(b"\x00" * 3000)), cand=candidate(id_=701)),
                           dl.FileValidationError)
        check("failed validation also recorded as failed (FileValidationError)",
              isinstance(fetch_err, dl.FileValidationError)
              and manifest(library)["videos"]["pixabay:701:1280x720"]["error"]["type"] == "FileValidationError")
        fake = FakeGet(FakeResponse(clip_c))
        r = fetch(library, fake, cand=candidate(id_=700))
        check("a later successful attempt (run again by the user) replaces the failed entry with ok",
              r["status"] == "downloaded" and manifest(library)["videos"]["pixabay:700:1280x720"]["status"] == "ok"
              and len(fake.calls) == 1)
        fake = FakeGet()
        with mock.patch.object(dl.requests, "get", fake):
            err = raises(lambda: lib.fetch_clip(candidate(id_=800), library), dl.NotApprovedError)
        check("not approved -> refused before lock, no request, library unchanged",
              isinstance(err, dl.NotApprovedError) and fake.calls == []
              and "pixabay:800:1280x720" not in manifest(library)["videos"] and not (library / "library.lock").exists())

        # ---------------- Schema validation ----------------
        good = manifest(library)
        base = good["videos"]["pixabay:123:1280x720"]
        bad_docs = {
            "wrong schema name": {**good, "schema": "other"},
            "wrong version": {**good, "version": 2},
            "videos not an object": {**good, "videos": []},
            "entry missing a field": {**good, "videos": {base["key"]: {k: v for k, v in base.items() if k != "sha256"}}},
            "ok without sha256": {**good, "videos": {base["key"]: {**base, "sha256": None}}},
            "absolute local_path": {**good, "videos": {base["key"]: {**base, "local_path": "C:/x/123.mp4"}}},
            "path escaping the library": {**good, "videos": {base["key"]: {**base, "local_path": "pixabay/../../x.mp4"}}},
            "query string in source_url": {**good, "videos": {base["key"]: {**base, "source_url": base["source_url"] + "?key=abc"}}},
            "bad sha256": {**good, "videos": {base["key"]: {**base, "sha256": "xyz"}}},
            "key does not match id/size": {**good, "videos": {"pixabay:999:1280x720": {**base, "key": "pixabay:999:1280x720"}}},
            "unknown status": {**good, "videos": {base["key"]: {**base, "status": "maybe"}}},
            "failed without error": {**good, "videos": {base["key"]: {**base, "status": "failed"}}},
        }
        wrong = [k for k, d in bad_docs.items()
                 if not isinstance(raises(lambda: lib.validate_library(d), lib.LibrarySchemaError), lib.LibrarySchemaError)]
        check("schema validation rejects 12 kinds of bad manifest", wrong == [], wrong)
        check("the real manifest passes validation", raises(lambda: lib.validate_library(good), Exception) is None)
        doc = lib.load_library(library)
        err = raises(lambda: lib.add_entry(doc, {**base, "key": "pixabay:1:1x1"}), lib.LibrarySchemaError)
        check("add_entry refuses an invalid entry and leaves the library unchanged",
              isinstance(err, lib.LibrarySchemaError) and "pixabay:1:1x1" not in doc["videos"])
        lib.set_status(doc, base["key"], "invalid", {"type": "manual", "message": "test"})
        check("set_status updates one entry only", doc["videos"][base["key"]]["status"] == "invalid"
              and doc["videos"]["pixabay:600:1280x720"]["status"] == "ok")

        # ---------------- Atomic, validated writes ----------------
        before = (library / "library.json").read_bytes()
        with mock.patch.object(lib.os, "replace", side_effect=OSError("disk error")):
            err = raises(lambda: lib.save_library(library, lib.load_library(library)), OSError)
        check("write failure: library.json unchanged and no temporary file left",
              isinstance(err, OSError) and (library / "library.json").read_bytes() == before
              and not list(library.glob("library.json.tmp-*")))
        broken = lib.load_library(library)
        broken["videos"]["pixabay:123:1280x720"]["status"] = "weird"
        err = raises(lambda: lib.save_library(library, broken), lib.LibrarySchemaError)
        check("invalid data is never written (validated before writing)",
              isinstance(err, lib.LibrarySchemaError) and (library / "library.json").read_bytes() == before)
        check("previous manifest kept as library.json.bak", (library / "library.json.bak").exists()
              and json.loads((library / "library.json.bak").read_text(encoding="utf-8"))["schema"] == "stock_video_library")

        # ---------------- Corruption ----------------
        for label, content, cls in (("not JSON", "{broken", lib.LibraryCorruptError),
                                    ("wrong structure", json.dumps({"schema": "stock_video_library", "version": 1,
                                                                    "videos": {"x": 1}}), lib.LibrarySchemaError)):
            corrupt = new_lib()
            corrupt.mkdir()
            (corrupt / "library.json").write_text(content, encoding="utf-8")
            fake = FakeGet(FakeResponse(clip_a))
            err = raises(lambda: fetch(corrupt, fake), cls)
            check(f"corrupt library ({label}) -> {cls.__name__} with recovery advice; file unchanged, no request, "
                  "lock released",
                  isinstance(err, cls) and "Recovery" in str(err) and fake.calls == []
                  and (corrupt / "library.json").read_text(encoding="utf-8") == content
                  and not (corrupt / "library.lock").exists(), err)

        # ---------------- Locking ----------------
        lk = new_lib()
        first = lib.LibraryLock(lk).acquire()
        err = raises(lambda: lib.LibraryLock(lk).acquire(), lib.LibraryLockedError)
        check("lock: a second holder is refused at once (LibraryLockedError, no waiting)",
              isinstance(err, lib.LibraryLockedError), err)
        fake = FakeGet(FakeResponse(clip_a))
        err = raises(lambda: fetch(lk, fake), lib.LibraryLockedError)
        check("fetch while another job holds the lock -> refused, no request, nothing written",
              isinstance(err, lib.LibraryLockedError) and fake.calls == [] and not (lk / "library.json").exists())
        other = lib.LibraryLock(lk)
        other.release()
        check("release only removes the holder's own lock", (lk / "library.lock").exists())
        first.release()
        check("lock released by its holder", not (lk / "library.lock").exists())
        with lib.LibraryLock(lk):
            inside = (lk / "library.lock").exists()
        check("lock works as a context manager", inside and not (lk / "library.lock").exists())

        # ---------------- Lock safety: ownership verified, never age alone ----------------
        host = socket.gethostname()
        sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]

        def write_lock(folder, pid, host=host, epoch="now", minutes_old=0, token="other-job"):
            folder.mkdir(parents=True, exist_ok=True)
            data = {"version": 1, "token": token, "pid": pid, "host": host, "created_at": "2026-12-03T00:00:00+00:00"}
            if epoch is not None:
                data["created_epoch"] = time.time() if epoch == "now" else epoch
            (folder / "library.lock").write_text(json.dumps(data), encoding="utf-8")
            if minutes_old:
                old = time.time() - minutes_old * 60
                os.utime(folder / "library.lock", (old, old))
            return (folder / "library.lock").read_text(encoding="utf-8")

        with mock.patch.object(lib.os, "kill", side_effect=AssertionError("os.kill must never be used")):
            live = subprocess.Popen(sleeper)
            try:
                check("process_state: a running process is 'alive' (read-only check, os.kill never called)",
                      lib.process_state(live.pid) == "alive" and lib.process_state(os.getpid()) == "alive")
                ended = subprocess.Popen(sleeper)
                ended_pid, ended_epoch = ended.pid, time.time()
                ended.kill()
                ended.wait()
                check("process_state: an ended process is 'dead'", lib.process_state(ended_pid) == "dead")
                check("process_state: invalid PIDs are 'unknown'",
                      [lib.process_state(p) for p in (0, -5, True, "123", None)] == ["unknown"] * 5)

                # active lock older than 30 minutes
                old_lock = new_lib()
                before = write_lock(old_lock, live.pid, epoch=None, minutes_old=120)
                fake = FakeGet(FakeResponse(clip_a))
                err = raises(lambda: fetch(old_lock, fake), lib.LibraryLockedError)
                check("ACTIVE lock 2 hours old (owner still running) -> refused, lock untouched, no request",
                      isinstance(err, lib.LibraryLockedError) and "still running" in str(err) and fake.calls == []
                      and (old_lock / "library.lock").read_text(encoding="utf-8") == before, err)
                with mock.patch.object(lib, "process_state", return_value="alive"):
                    err = raises(lambda: fetch(old_lock, FakeGet()), lib.LibraryLockedError)
                check("age is never used: even a very old lock stays while its owner is alive",
                      isinstance(err, lib.LibraryLockedError) and not list(old_lock.glob("library.lock.*")))

                # confirmed abandoned
                dead_lock = new_lib()
                write_lock(dead_lock, ended_pid, epoch=ended_epoch)
                fake = FakeGet(FakeResponse(clip_a))
                r = fetch(dead_lock, fake)
                kept = list(dead_lock.glob("library.lock.abandoned-*"))
                check("CONFIRMED abandoned lock (owner process ended) -> set aside (kept) and taken over; job runs",
                      r["status"] == "downloaded" and len(kept) == 1 and "other-job" in kept[0].read_text(encoding="utf-8")
                      and any("process had ended" in n for n in r["notes"]) and not (dead_lock / "library.lock").exists(),
                      r["notes"])
                reused = new_lib()
                write_lock(reused, live.pid, epoch=time.time() - 3600)
                r = fetch(reused, FakeGet(FakeResponse(clip_a)))
                check("PID reused by a newer process (started after the lock was made) counts as abandoned",
                      r["status"] == "downloaded" and len(list(reused.glob("library.lock.abandoned-*"))) == 1)

                # unknown / unverifiable
                for label, setup in (("unreadable lock file", lambda f: (f.mkdir(parents=True),
                                                                         (f / "library.lock").write_text("garbage"))),
                                     ("no PID in lock", lambda f: write_lock(f, None)),
                                     ("process check fails", lambda f: write_lock(f, 4242))):
                    folder = new_lib()
                    setup(folder)
                    before = (folder / "library.lock").read_text(encoding="utf-8")
                    with mock.patch.object(lib, "_windows_process_state", side_effect=OSError("no access")), \
                            mock.patch.object(lib, "_posix_process_state", side_effect=OSError("no access")):
                        err = raises(lambda: fetch(folder, FakeGet()), lib.LibraryLockedError)
                    check(f"UNVERIFIABLE owner ({label}) -> refused with manual recovery instruction, lock untouched",
                          isinstance(err, lib.LibraryLockedError) and "release_abandoned_lock" in str(err)
                          and (folder / "library.lock").read_text(encoding="utf-8") == before, err)

                # another hostname
                other = new_lib()
                before = write_lock(other, ended_pid, host="OTHER-PC", epoch=ended_epoch)
                err = raises(lambda: fetch(other, FakeGet()), lib.LibraryLockedError)
                check("lock from ANOTHER HOSTNAME (even with a dead local PID) -> refused, cannot be checked",
                      isinstance(err, lib.LibraryLockedError) and "another computer" in str(err)
                      and (other / "library.lock").read_text(encoding="utf-8") == before, err)

                # manual recovery
                err = raises(lambda: lib.release_abandoned_lock(other), lib.LibraryError)
                check("manual recovery needs explicit confirmation", isinstance(err, lib.LibraryError)
                      and (other / "library.lock").exists())
                name = lib.release_abandoned_lock(other, confirm_no_job_running=True)
                check("manual recovery renames the unverifiable lock aside (kept, not deleted)",
                      name and (other / name).exists() and not (other / "library.lock").exists())
                active = new_lib()
                write_lock(active, live.pid, epoch=None)
                err = raises(lambda: lib.release_abandoned_lock(active, confirm_no_job_running=True),
                             lib.LibraryLockedError)
                check("manual recovery refuses a lock whose owner is verified running",
                      isinstance(err, lib.LibraryLockedError) and (active / "library.lock").exists())
            finally:
                live.kill()
                live.wait()

        # takeover race: two jobs see the same dead lock at once -> exactly one wins
        race = new_lib()
        write_lock(race, 999_999_999, token="dead-owner")
        state = lambda pid, epoch=None: "dead" if pid == 999_999_999 else lib.process_state(pid, epoch)
        barrier, won = threading.Barrier(2), []

        def contender():
            barrier.wait()
            try:
                lock = lib.LibraryLock(race, state=state).acquire()
                won.append(lock)
            except lib.LibraryLockedError:
                won.append(None)
        threads = [threading.Thread(target=contender) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [w for w in won if w]
        check("two jobs recovering the same dead lock at once: exactly one takes it over",
              len(winners) == 1 and len(list(race.glob("library.lock.abandoned-*"))) == 1
              and lib.lock_owner(race)["token"] == winners[0].token, won)
        winners[0].release()
        write_lock(race, 999_999_999, token="dead-owner")
        (race / "library.lock.takeover").write_text("{}")
        err = raises(lambda: lib.LibraryLock(race, state=state).acquire(), lib.LibraryLockedError)
        check("an interrupted recovery (leftover .takeover) is refused with an instruction",
              isinstance(err, lib.LibraryLockedError) and "library.lock.takeover" in str(err), err)
        (race / "library.lock.takeover").unlink()
        (race / "library.lock").unlink()
        mine = lib.LibraryLock(race).acquire()
        write_lock(race, os.getpid(), token="someone-else")          # lock replaced behind our back
        mine.release()
        check("a job releases only its OWN lock (token checked; another holder's lock stays)",
              lib.lock_owner(race)["token"] == "someone-else")
        (race / "library.lock").unlink()
        meta = lib.LibraryLock(race)
        meta.acquire()
        owner = lib.lock_owner(race)
        meta.release()
        check("lock stores ownership metadata: token, PID, hostname, creation time and epoch",
              owner["pid"] == os.getpid() and owner["host"] == host and owner["token"] == meta.token
              and owner["created_at"] and isinstance(owner["created_epoch"], float))

        # concurrent jobs
        conc = new_lib()
        outcomes, started = [], threading.Event()

        def slow_download(cand, library_dir, **kw):
            started.set()
            time.sleep(0.6)
            folder = Path(library_dir) / "pixabay"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / "123_1280x720.mp4"
            target.write_bytes(clip_a)
            plan = dl.plan_download(cand)
            ff, fp = dl.find_tools()
            return {"status": "downloaded", "pixabay_id": 123, "page_url": plan["page_url"],
                    "contributor": plan["contributor"], "tags": plan["tags"], "rendition_label": "medium",
                    "source_url": "https://cdn.pixabay.com/video/123.mp4", "width": 1280, "height": 720,
                    "duration_seconds": 6.0, "file_size_bytes": len(clip_a), "sha256": lib.sha256_of(target),
                    "local_path": str(target), "downloaded_at": "2026-12-03T00:00:00+00:00",
                    "probe": dl.validate_file(target, plan, ffmpeg=ff, ffprobe=fp)}

        def job():
            try:
                outcomes.append(lib.fetch_clip(candidate(), conc, approved=True, download=slow_download)["status"])
            except lib.LibraryLockedError:
                outcomes.append("locked")
        t1 = threading.Thread(target=job)
        t1.start()
        started.wait(5)
        t2 = threading.Thread(target=job)
        t2.start()
        t1.join()
        t2.join()
        check("two jobs at once: one downloads, the other is refused (no double download, no corruption)",
              sorted(outcomes) == ["downloaded", "locked"] and list(manifest(conc)["videos"]) == ["pixabay:123:1280x720"],
              outcomes)

        # ---------------- Cleanup and preservation ----------------
        cl = new_lib()
        fetch(cl, FakeGet(FakeResponse(clip_a)))
        (cl / "pixabay" / "999_1280x720.mp4.part").write_bytes(b"partial")
        (cl / "library.json.tmp-deadbeef").write_text("{")
        (cl / "pixabay" / "777_1280x720.mp4").write_bytes(b"finished but unrecorded")
        (cl / "pixabay" / "321_1280x720.mp4.invalid-20261203").write_bytes(b"set aside")
        r = fetch(cl, FakeGet())
        check("startup cleanup removes abandoned .part and temporary manifest files only",
              r["cleaned"] == ["library.json.tmp-deadbeef", "pixabay/999_1280x720.mp4.part"], r["cleaned"])
        check("finished videos (recorded or not) and set-aside files are kept",
              files(cl) == ["123_1280x720.mp4", "321_1280x720.mp4.invalid-20261203", "777_1280x720.mp4"], files(cl))
        check("referenced clip still verifies after cleanup",
              lib.verify_entry(cl, manifest(cl)["videos"]["pixabay:123:1280x720"]) == (True, None))

        # unrecorded file at the expected path
        ad = new_lib()
        (ad / "pixabay").mkdir(parents=True)
        (ad / "pixabay" / "123_1280x720.mp4").write_bytes(clip_a)
        fake = FakeGet()
        r = fetch(ad, fake)
        check("valid unrecorded file at the expected name is adopted after full S4 checks (no request, not overwritten)",
              r["status"] == "adopted" and fake.calls == [] and manifest(ad)["videos"]["pixabay:123:1280x720"]["sha256"]
              == lib.sha256_of(ad / "pixabay" / "123_1280x720.mp4"), r)
        ad2 = new_lib()
        (ad2 / "pixabay").mkdir(parents=True)
        (ad2 / "pixabay" / "123_1280x720.mp4").write_bytes(b"not a video")
        fake = FakeGet(FakeResponse(clip_a))
        r = fetch(ad2, fake)
        kept = [f for f in files(ad2) if ".invalid-" in f]
        check("invalid unrecorded file is moved aside (kept), then a fresh download is made",
              r["status"] == "downloaded" and len(fake.calls) == 1 and len(kept) == 1
              and (ad2 / "pixabay" / kept[0]).read_bytes() == b"not a video")

        # ---------------- No secrets ----------------
        sec = new_lib()
        url = "https://cdn.pixabay.com/video/123_medium.mp4?token=SECRET-TOKEN&key=SECRET-KEY"
        fetch(sec, FakeGet(FakeResponse(clip_a)), cand=candidate(url=url))
        raises(lambda: fetch(sec, FakeGet(FakeResponse(b"x", status=403, ctype="text/html")),
                             cand=candidate(id_=124, url=url)), dl.DownloadHTTPError)
        text = (sec / "library.json").read_text(encoding="utf-8")
        check("no keys or tokens in library.json (ok and failed entries store the URL without its query)",
              "SECRET" not in text and "?" not in json.dumps([v["source_url"] for v in json.loads(text)["videos"].values()]))
        check("no real network call was attempted", no_net.call_count == 0)

    # ---------------- .gitignore ----------------
    gitignore = Path(__file__).resolve().parents[1] / ".gitignore"
    with tempfile.TemporaryDirectory() as repo:
        shutil.copy(gitignore, Path(repo) / ".gitignore")
        subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)

        def ignored(name):
            return subprocess.run(["git", "-C", repo, "check-ignore", "-q", "--no-index", name],
                                  capture_output=True).returncode == 0
        check(".gitignore: library manifest, lock and clips are ignored",
              all(ignored(n) for n in ("assets/stock_videos/library.json", "assets/stock_videos/library.lock",
                                       "assets/stock_videos/pixabay/283533_1280x720.mp4")))
        check(".gitignore: existing rules unchanged (.env ignored, .env.example kept, cache ignored)",
              ignored(".env") and ignored(".env.local") and not ignored(".env.example") and ignored("cache/x.json"))
        check(".gitignore: only the stock library is ignored, not all of assets/ or the code",
              not ignored("assets/logo.png") and not ignored("pipelines/stock_video_library.py"))
    src = Path(lib.__file__).read_text(encoding="utf-8")
    check("S6 not implemented: no review page or CLI in the library module",
          "review.html" not in src and "argparse" not in src)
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
