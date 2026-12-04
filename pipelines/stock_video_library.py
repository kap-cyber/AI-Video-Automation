"""M2 stage S5: shared stock-video library (library.json) and duplicate handling.

    assets/stock_videos/
        library.json          versioned manifest (schema "stock_video_library", version 1)
        library.json.bak      previous manifest, kept on every save (recovery)
        library.lock          held while one job reads/changes the library
        pixabay/<id>_<w>x<h>.mp4

fetch_clip(candidate, library_dir, approved=True, ...) is the library-aware way
to get one approved clip. Under the lock it:
  0. takes library.lock; a held lock is taken over only if its owner process is
     verified dead on this computer (never by age); otherwise refused;
  1. removes abandoned .part / temporary manifest files (never finished videos);
  2. loads and validates library.json (a corrupt manifest stops everything,
     unchanged, with a recovery hint);
  3. reuses an entry only if its file exists AND its size and SHA-256 match;
     otherwise marks it invalid, moves the bad file aside (never deleted) and
     allows one fresh download;
  4. adopts a valid file that is already at the expected path but not recorded
     (e.g. after a crash between rename and manifest write);
  5. downloads with S4's download_clip (all S4 URL/HTTP/file/codec checks apply);
     a failure is recorded as status "failed" and re-raised (no retries);
  6. after a download, if identical content (same SHA-256) is already in the
     library under another key, the new copy is removed and the entry points to
     the existing verified file ("duplicate_of").
Manifest writes are atomic (temp file + rename) and validated before writing;
unrelated entries are always preserved. The S4 downloader itself is unchanged.
"""

import hashlib
import json
import os
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pipelines import stock_video_downloader as dl

SCHEMA, VERSION = "stock_video_library", 1
MANIFEST = "library.json"
BACKUP = "library.json.bak"
LOCK = "library.lock"
TEMP_PREFIX = "library.json.tmp-"
STATUSES = ("ok", "failed", "invalid")
LICENSE = "Pixabay Content License"
KEY_PATTERN = re.compile(r"^pixabay:(\d+):(\d+)x(\d+)$")
SHA_PATTERN = re.compile(r"^[0-9a-f]{64}$")
REQUIRED = ("key", "source", "pixabay_id", "page_url", "contributor", "tags", "duration_seconds", "width",
            "height", "rendition_label", "source_url", "file_size_bytes", "sha256", "local_path", "probe",
            "codec", "status", "error", "downloaded_at", "license", "updated_at")
RECOVERY_HINT = ("library.json was NOT changed. Recovery: restore it from library.json.bak, or move the "
                 "broken file aside so a new library is started (valid clips in pixabay/ are re-adopted "
                 "automatically when requested again).")


# ---------------- Errors ----------------

class LibraryError(RuntimeError):
    pass


class LibraryCorruptError(LibraryError):
    """library.json cannot be read as JSON."""


class LibrarySchemaError(LibraryError):
    """library.json (or an update to it) does not match the schema."""


class LibraryLockedError(LibraryError):
    """Another job holds the library lock."""


# ---------------- Small helpers ----------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def library_key(pixabay_id: int, width: int, height: int) -> str:
    return f"pixabay:{int(pixabay_id)}:{int(width)}x{int(height)}"


def sha256_of(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def new_library() -> dict:
    return {"schema": SCHEMA, "version": VERSION, "updated_at": None, "videos": {}}


def _abs(library_dir: Path, relative: str) -> Path:
    return Path(library_dir) / Path(relative)


# ---------------- Schema ----------------

def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def entry_problems(key, entry) -> list[str]:
    """Schema problems of one entry ([] = valid)."""
    p = []
    if not isinstance(entry, dict):
        return [f"{key}: entry is not an object"]
    missing = [f for f in REQUIRED if f not in entry]
    if missing:
        return [f"{key}: missing fields {missing}"]
    m = KEY_PATTERN.match(str(key))
    if not m or entry["key"] != key:
        p.append(f"{key}: key must be 'pixabay:<id>:<w>x<h>' and equal the entry's 'key'")
    elif (entry["pixabay_id"], entry["width"], entry["height"]) != tuple(int(g) for g in m.groups()):
        p.append(f"{key}: pixabay_id/width/height do not match the key")
    if entry["source"] != "pixabay":
        p.append(f"{key}: source must be 'pixabay'")
    for f in ("pixabay_id", "width", "height"):
        if not _is_int(entry[f]) or entry[f] <= 0:
            p.append(f"{key}: {f} must be a positive integer")
    if not isinstance(entry["duration_seconds"], (int, float)) or isinstance(entry["duration_seconds"], bool) \
            or entry["duration_seconds"] <= 0:
        p.append(f"{key}: duration_seconds must be a positive number")
    if not isinstance(entry["tags"], list) or not all(isinstance(t, str) for t in entry["tags"]):
        p.append(f"{key}: tags must be a list of strings")
    if entry["contributor"] is not None and not isinstance(entry["contributor"], dict):
        p.append(f"{key}: contributor must be an object or null")
    for f in ("page_url", "source_url", "rendition_label", "codec", "downloaded_at"):
        if entry[f] is not None and not isinstance(entry[f], str):
            p.append(f"{key}: {f} must be a string or null")
    url = entry["source_url"] or ""
    if "?" in url or "#" in url or "key=" in url.lower():
        p.append(f"{key}: source_url must not contain a query string")
    if entry["status"] not in STATUSES:
        p.append(f"{key}: status must be one of {STATUSES}")
    if entry["license"] != LICENSE:
        p.append(f"{key}: license must be '{LICENSE}'")
    lp = entry["local_path"]
    if lp is not None:
        path = Path(str(lp))
        if not isinstance(lp, str) or path.is_absolute() or ".." in path.parts or not lp.startswith("pixabay/"):
            p.append(f"{key}: local_path must be a relative path inside pixabay/")
    if entry["sha256"] is not None and not (isinstance(entry["sha256"], str) and SHA_PATTERN.match(entry["sha256"])):
        p.append(f"{key}: sha256 must be 64 lowercase hex characters")
    if entry["file_size_bytes"] is not None and (not _is_int(entry["file_size_bytes"]) or entry["file_size_bytes"] <= 0):
        p.append(f"{key}: file_size_bytes must be a positive integer")
    if entry["probe"] is not None and not isinstance(entry["probe"], dict):
        p.append(f"{key}: probe must be an object or null")
    if entry["error"] is not None and not (isinstance(entry["error"], dict) and "message" in entry["error"]):
        p.append(f"{key}: error must be null or an object with a message")
    if entry["status"] == "ok":
        for f in ("sha256", "file_size_bytes", "local_path", "probe", "codec", "downloaded_at"):
            if entry[f] is None:
                p.append(f"{key}: status ok needs {f}")
        if entry["error"] is not None:
            p.append(f"{key}: status ok must not carry an error")
    elif entry["error"] is None:
        p.append(f"{key}: status {entry['status']} needs an error")
    dup = entry.get("duplicate_of")
    if dup is not None and not KEY_PATTERN.match(str(dup)):
        p.append(f"{key}: duplicate_of must be a library key")
    return p


def validate_library(doc) -> None:
    """Raise LibrarySchemaError listing every problem."""
    if not isinstance(doc, dict):
        raise LibrarySchemaError("library is not a JSON object. " + RECOVERY_HINT)
    problems = []
    if doc.get("schema") != SCHEMA or doc.get("version") != VERSION:
        problems.append(f"schema/version must be '{SCHEMA}' / {VERSION}")
    if not isinstance(doc.get("videos"), dict):
        problems.append("'videos' must be an object")
    else:
        for key, entry in doc["videos"].items():
            problems += entry_problems(key, entry)
    if problems:
        raise LibrarySchemaError("library.json is invalid: " + "; ".join(problems[:10]) + ". " + RECOVERY_HINT)


# ---------------- Load / save ----------------

def load_library(library_dir) -> dict:
    """The validated library, or a new empty one if library.json does not exist yet."""
    path = Path(library_dir) / MANIFEST
    if not path.exists():
        return new_library()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LibraryCorruptError(f"library.json cannot be read ({type(exc).__name__}). " + RECOVERY_HINT) from None
    validate_library(doc)
    return doc


def save_library(library_dir, doc) -> None:
    """Validate, then write atomically (temp file + rename); keep the previous file as .bak."""
    validate_library(doc)
    folder = Path(library_dir)
    folder.mkdir(parents=True, exist_ok=True)
    doc = {**doc, "updated_at": _now()}
    target, tmp = folder / MANIFEST, folder / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        if target.exists():
            (folder / BACKUP).write_bytes(target.read_bytes())
        try:
            os.replace(tmp, target)
        except PermissionError:                      # Windows lock: one short retry (approved)
            time.sleep(dl.RENAME_RETRY_WAIT_SECONDS)
            os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


# ---------------- Lock ----------------

ALIVE, DEAD, UNKNOWN = "alive", "dead", "unknown"
PID_REUSE_SLACK_SECONDS = 2.0       # a process started this long after the lock cannot own it


def _windows_process_state(pid: int, lock_created_epoch: float | None) -> str:
    """Query a PID on Windows without touching the process (read-only OpenProcess)."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE = 0x1000, 259
    ERROR_ACCESS_DENIED, ERROR_INVALID_PARAMETER = 5, 87
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        if err == ERROR_INVALID_PARAMETER:
            return DEAD                              # no process with this PID
        return ALIVE if err == ERROR_ACCESS_DENIED else UNKNOWN
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return UNKNOWN
        if code.value != STILL_ACTIVE:
            return DEAD                              # process object exists but has exited
        if lock_created_epoch is not None:
            times = [wintypes.FILETIME() for _ in range(4)]
            if kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                started = ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 1e7 - 11644473600
                if started > lock_created_epoch + PID_REUSE_SLACK_SECONDS:
                    return DEAD                      # PID was reused by a newer process
        return ALIVE
    finally:
        kernel32.CloseHandle(handle)


def _posix_process_state(pid: int, lock_created_epoch: float | None) -> str:
    try:
        os.kill(pid, 0)                              # signal 0 only checks existence on POSIX
    except ProcessLookupError:
        return DEAD
    except PermissionError:
        return ALIVE
    except OSError:
        return UNKNOWN
    return ALIVE


def process_state(pid, lock_created_epoch=None) -> str:
    """'alive', 'dead' or 'unknown' for a PID on THIS machine. Never signals or ends a
    process (on Windows os.kill would terminate it, so a read-only query is used)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return UNKNOWN
    if pid == os.getpid():
        return ALIVE
    try:
        if os.name == "nt":
            return _windows_process_state(pid, lock_created_epoch)
        return _posix_process_state(pid, lock_created_epoch)
    except Exception:                                # any failure to verify -> unknown (refuse)
        return UNKNOWN


def lock_owner(library_dir) -> dict | None:
    """The current lock file's metadata, {} if unreadable, None if there is no lock."""
    path = Path(library_dir) / LOCK
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def lock_status(library_dir, *, state=None) -> dict:
    """{"locked", "owner", "state": alive/dead/unknown, "reason"} for the current lock."""
    state = state or process_state
    owner = lock_owner(library_dir)
    if owner is None:
        return {"locked": False, "owner": None, "state": None, "reason": "no lock"}
    if not owner or not isinstance(owner.get("token"), str):
        return {"locked": True, "owner": owner, "state": UNKNOWN, "reason": "lock file is unreadable"}
    if owner.get("host") != socket.gethostname():
        return {"locked": True, "owner": owner, "state": UNKNOWN,
                "reason": f"lock belongs to another computer ({owner.get('host')!r}); it cannot be checked from here"}
    epoch = owner.get("created_epoch")
    epoch = float(epoch) if isinstance(epoch, (int, float)) and not isinstance(epoch, bool) else None
    s = state(owner.get("pid"), epoch)
    reason = {ALIVE: f"process {owner.get('pid')} is still running",
              DEAD: f"process {owner.get('pid')} is no longer running",
              UNKNOWN: f"process {owner.get('pid')} could not be checked"}[s]
    return {"locked": True, "owner": owner, "state": s, "reason": reason}


def _manual_hint(library_dir) -> str:
    return (f"If you are sure no stock-video job is running, recover manually: "
            f"release_abandoned_lock(r'{Path(library_dir)}', confirm_no_job_running=True), "
            f"or rename {LOCK} in that folder.")


class LibraryLock:
    """Exclusive lock file created atomically (O_CREAT|O_EXCL), holding token, PID,
    hostname and creation time. A held lock is never waited on. It is taken over
    ONLY when its owner is verified dead on this same computer (never by age).
    Takeovers are serialised by a second lock file so two jobs cannot both
    replace it, and the lock is re-checked just before it is moved aside (kept,
    not deleted). Unreadable locks, other-host locks and unverifiable PIDs are
    refused with a manual recovery instruction."""

    def __init__(self, library_dir, *, state=None):
        self.folder, self.state = Path(library_dir), state or process_state
        self.path, self.token, self.broke_stale = self.folder / LOCK, uuid.uuid4().hex, None

    def _metadata(self) -> dict:
        return {"version": 1, "token": self.token, "pid": os.getpid(), "host": socket.gethostname(),
                "created_at": _now(), "created_epoch": time.time()}

    def _create(self, path=None) -> bool:
        try:
            fd = os.open(path or self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self._metadata(), handle)
        return True

    def _take_over_if_dead(self, seen: dict) -> bool:
        guard = self.folder / f"{LOCK}.takeover"
        if not self._create(guard):
            return False                             # someone else is recovering; refuse
        try:
            now = lock_status(self.folder, state=self.state)
            if now["state"] != DEAD or now["owner"].get("token") != seen.get("token"):
                return False                         # changed or no longer provably dead
            aside = self.path.with_name(f"{LOCK}.abandoned-{int(time.time())}-{self.token[:8]}")
            os.rename(self.path, aside)
            self.broke_stale = aside.name
            return self._create()
        finally:
            guard.unlink()

    def acquire(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        if self._create():
            return self
        status = lock_status(self.folder, state=self.state)
        if not status["locked"] and self._create():   # released meanwhile
            return self
        if status["state"] == DEAD:
            if self._take_over_if_dead(status["owner"]):
                return self
            if (self.folder / f"{LOCK}.takeover").exists():
                raise LibraryLockedError(f"another job is recovering the library lock, or a recovery was "
                                         f"interrupted ({LOCK}.takeover). If no stock-video job is running, "
                                         f"rename {LOCK}.takeover in {self.folder} and try again.")
            raise LibraryLockedError("the library lock changed while it was being checked; try again.")
        owner = status["owner"] or {}
        if status["state"] == ALIVE:
            raise LibraryLockedError(f"the stock video library is in use by another job ({status['reason']}, "
                                     f"since {owner.get('created_at')}). Try again when it finishes.")
        raise LibraryLockedError(f"the stock video library is locked and the owner cannot be verified "
                                 f"({status['reason']}). " + _manual_hint(self.folder))

    def release(self):
        owner = lock_owner(self.folder)
        if owner and owner.get("token") == self.token:
            self.path.unlink()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()
        return False


def release_abandoned_lock(library_dir, *, confirm_no_job_running: bool = False) -> str | None:
    """Manual recovery for a lock that cannot be verified automatically (other computer,
    unreadable file, unknown PID). Requires explicit confirmation; refuses if the owner is
    verified alive. The lock is renamed aside (kept), never deleted. Returns the new name."""
    if confirm_no_job_running is not True:
        raise LibraryError("manual lock recovery needs confirm_no_job_running=True")
    status = lock_status(library_dir)
    if not status["locked"]:
        return None
    if status["state"] == ALIVE:
        raise LibraryLockedError(f"refusing to release: {status['reason']}")
    path = Path(library_dir) / LOCK
    aside = path.with_name(f"{LOCK}.released-{int(time.time())}-{uuid.uuid4().hex[:8]}")
    os.rename(path, aside)
    return aside.name


# ---------------- Cleanup ----------------

def cleanup_abandoned(library_dir) -> list[str]:
    """Remove leftover *.part downloads and temporary manifest files. Call only while
    holding the lock (then nothing else can be writing them). Finished videos, the
    manifest, its backup and set-aside files are never touched."""
    folder, removed = Path(library_dir), []
    candidates = list((folder / dl.SOURCE_DIR).glob("*.part")) if (folder / dl.SOURCE_DIR).exists() else []
    candidates += list(folder.glob(f"{TEMP_PREFIX}*"))
    for path in candidates:
        if path.is_file():
            path.unlink()
            removed.append(str(path.relative_to(folder)).replace("\\", "/"))
    return sorted(removed)


# ---------------- Entries ----------------

def get_entry(doc: dict, key: str) -> dict | None:
    return doc["videos"].get(key)


def file_exists(library_dir, entry: dict) -> bool:
    return bool(entry.get("local_path")) and _abs(library_dir, entry["local_path"]).is_file()


def verify_entry(library_dir, entry: dict) -> tuple[bool, str | None]:
    """An entry is usable only if status is ok AND its file exists AND size and SHA-256 match."""
    if entry.get("status") != "ok":
        return False, f"status is {entry.get('status')}"
    if not file_exists(library_dir, entry):
        return False, "file is missing"
    path = _abs(library_dir, entry["local_path"])
    if path.stat().st_size != entry["file_size_bytes"]:
        return False, "file size differs from the library record"
    if sha256_of(path) != entry["sha256"]:
        return False, "SHA-256 differs from the library record"
    return True, None


def _error(kind: str, message: str) -> dict:
    return {"type": kind, "message": message, "at": _now()}


def entry_from_plan(plan: dict, status: str, error: dict | None) -> dict:
    """A failed/invalid entry from the S4 download plan (no file facts)."""
    url = plan.get("url")
    return {"key": library_key(plan["pixabay_id"], plan["width"], plan["height"]), "source": "pixabay",
            "pixabay_id": plan["pixabay_id"], "page_url": plan.get("page_url"), "contributor": plan.get("contributor"),
            "tags": [t for t in plan.get("tags") or [] if isinstance(t, str)],
            "duration_seconds": plan["duration_seconds"], "width": plan["width"], "height": plan["height"],
            "rendition_label": plan.get("rendition_label"), "source_url": dl.safe_url(url) if url else None,
            "file_size_bytes": None, "sha256": None, "local_path": None, "probe": None, "codec": None,
            "status": status, "error": error, "downloaded_at": None, "license": LICENSE, "updated_at": _now()}


def entry_from_download(result: dict, library_dir) -> dict:
    """An ok entry from an S4 download_clip result."""
    local = Path(result["local_path"]).resolve().relative_to(Path(library_dir).resolve()).as_posix()
    probe = result.get("probe") or {}
    return {"key": library_key(result["pixabay_id"], result["width"], result["height"]), "source": "pixabay",
            "pixabay_id": result["pixabay_id"], "page_url": result.get("page_url"),
            "contributor": result.get("contributor"),
            "tags": [t for t in result.get("tags") or [] if isinstance(t, str)],
            "duration_seconds": result["duration_seconds"], "width": result["width"], "height": result["height"],
            "rendition_label": result.get("rendition_label"), "source_url": dl.safe_url(result.get("source_url")),
            "file_size_bytes": result["file_size_bytes"], "sha256": result["sha256"], "local_path": local,
            "probe": probe, "codec": probe.get("codec"), "status": "ok", "error": None,
            "downloaded_at": result.get("downloaded_at") or _now(), "license": LICENSE, "updated_at": _now()}


def add_entry(doc: dict, entry: dict) -> dict:
    """Add or replace ONE entry after validating it; other entries are untouched."""
    problems = entry_problems(entry.get("key"), entry)
    if problems:
        raise LibrarySchemaError("refusing to record an invalid entry: " + "; ".join(problems))
    doc["videos"][entry["key"]] = entry
    return entry


def set_status(doc: dict, key: str, status: str, error: dict | None = None) -> dict:
    entry = doc["videos"].get(key)
    if entry is None:
        raise LibraryError(f"no library entry {key}")
    updated = {**entry, "status": status, "error": error, "updated_at": _now()}
    return add_entry(doc, updated)


def find_identical(doc: dict, library_dir, sha256: str, exclude_key: str) -> dict | None:
    """Another ok entry with the same SHA-256 whose own file verifies."""
    for key in sorted(doc["videos"]):
        entry = doc["videos"][key]
        if key != exclude_key and entry.get("status") == "ok" and entry.get("sha256") == sha256 \
                and not entry.get("duplicate_of") and verify_entry(library_dir, entry)[0]:
            return entry
    return None


def _set_aside(path: Path) -> str:
    """Move a bad file out of the way (never deleted) so a fresh download can use the name."""
    aside = path.with_name(f"{path.name}.invalid-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
                           f"-{uuid.uuid4().hex[:6]}")
    os.rename(path, aside)
    return aside.name


# ---------------- Library-aware fetch ----------------

def fetch_clip(candidate, library_dir=None, *, approved: bool = False, shot_duration_seconds: float | None = None,
               duration_margin: float = dl.DEFAULT_DURATION_MARGIN, max_clip_bytes: int = dl.MAX_CLIP_BYTES,
               disk_reserve_bytes: int = dl.DISK_RESERVE_BYTES, download=None, lock_state=None) -> dict:
    """Get one approved clip through the shared library (reuse, adopt, or download once).

    Returns {"status": "reused" | "adopted" | "downloaded" | "duplicate_reused", "key", "entry",
    "local_path" (absolute), "cleaned": [...], "notes": [...]}. Download errors are recorded
    in library.json as status "failed" and re-raised; nothing is retried.
    """
    if not (approved is True or (isinstance(candidate, dict) and candidate.get("approved") is True)):
        raise dl.NotApprovedError("candidate is not approved; nothing downloaded")
    plan = dl.plan_download(candidate)
    library_dir = Path(library_dir or dl.DEFAULT_LIBRARY_DIR)
    key = library_key(plan["pixabay_id"], plan["width"], plan["height"])
    download = download or dl.download_clip
    shot = shot_duration_seconds if isinstance(shot_duration_seconds, (int, float)) \
        and not isinstance(shot_duration_seconds, bool) and shot_duration_seconds > 0 else 0.0
    needed = shot + duration_margin if shot else 0.0

    with LibraryLock(library_dir, state=lock_state) as lock:
        notes = [f"took over a lock whose process had ended ({lock.broke_stale})"] if lock.broke_stale else []
        cleaned = cleanup_abandoned(library_dir)
        doc = load_library(library_dir)
        final = library_dir / dl.SOURCE_DIR / plan["filename"]

        def done(status, entry):
            return {"status": status, "key": key, "entry": entry,
                    "local_path": str(_abs(library_dir, entry["local_path"])), "cleaned": cleaned, "notes": notes}

        entry = get_entry(doc, key)
        if entry is not None and entry["status"] == "ok":
            ok, why = verify_entry(library_dir, entry)
            if ok:
                if needed and entry["duration_seconds"] < needed:
                    raise dl.FileValidationError(f"library clip {key} is {entry['duration_seconds']:g} s; "
                                                 f"the shot needs {needed:g} s")
                return done("reused", entry)
            set_status(doc, key, "invalid", _error("verification", why))
            if not entry.get("duplicate_of") and final.exists():
                notes.append(f"set aside {final.name} as {_set_aside(final)} ({why})")
            save_library(library_dir, doc)
            notes.append(f"{key} was invalid ({why}); downloading again")
        elif final.exists():
            # A file at the expected name that the library does not vouch for: adopt it only if
            # it passes every S4 file check; otherwise move it aside (never overwrite, never delete).
            ffmpeg, ffprobe = dl.find_tools()
            try:
                probe = dl.validate_file(final, plan, ffmpeg=ffmpeg, ffprobe=ffprobe, min_duration_seconds=needed)
            except dl.FileValidationError as exc:
                notes.append(f"set aside unrecorded invalid file {final.name} as {_set_aside(final)} ({exc})")
            else:
                adopted = entry_from_download({**plan, "source_url": plan["url"], "local_path": str(final),
                                               "file_size_bytes": final.stat().st_size, "sha256": sha256_of(final),
                                               "probe": probe, "downloaded_at": _now()}, library_dir)
                add_entry(doc, adopted)
                save_library(library_dir, doc)
                return done("adopted", adopted)

        try:
            result = download(candidate, library_dir, approved=True, shot_duration_seconds=shot_duration_seconds,
                              duration_margin=duration_margin, max_clip_bytes=max_clip_bytes,
                              disk_reserve_bytes=disk_reserve_bytes)
        except (dl.NotApprovedError, dl.InvalidCandidateError):
            raise
        except dl.DownloadError as exc:
            add_entry(doc, entry_from_plan(plan, "failed", _error(type(exc).__name__, str(exc))))
            save_library(library_dir, doc)
            raise
        new = entry_from_download(result, library_dir)
        twin = find_identical(doc, library_dir, new["sha256"], key)
        if twin is not None:
            Path(result["local_path"]).unlink()      # identical bytes already stored and verified
            new = {**new, "local_path": twin["local_path"], "duplicate_of": twin["key"]}
            add_entry(doc, new)
            save_library(library_dir, doc)
            notes.append(f"identical content (SHA-256) already stored as {twin['key']}; new copy removed")
            return done("duplicate_reused", new)
        add_entry(doc, new)
        save_library(library_dir, doc)
        return done("downloaded", new)
