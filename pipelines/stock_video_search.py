"""Stock video search (M1): Pixabay video search, metadata only. No downloads.

Independent module: no other pipeline imports it yet. It searches Pixabay's
official video endpoint (https://pixabay.com/api/videos/) and returns plain,
JSON-serialisable dicts that later steps can consume.

    from pipelines.stock_video_search import search_videos
    result = search_videos("ocean waves", per_page=5)
    for video in result["videos"]:
        print(video["id"], video["duration_seconds"], video["selected"]["width"])

Safeguards
  - Key: PIXABAY_API_KEY from the environment / .env, never hard-coded. It is
    never printed or logged, and it is removed from every error message. The
    request URL (which carries the key, as Pixabay requires) is never shown.
  - Cache: every successful response is cached on disk for 24 hours (Pixabay
    asks API users to cache results for 24 h). The same query + filters inside
    that time make no API call. The key is never part of the cache.
  - Rate limit: Pixabay allows 100 requests per 60 s. A client-side limiter
    refuses a request that would exceed that, and a response showing no
    requests remaining (X-RateLimit-Remaining: 0) blocks further calls until
    its reset time. HTTP 429 is never retried.
  - One page per call, at most MAX_PER_PAGE results, no automatic paging: no
    bulk searches or harvesting.
  - Errors (missing key, HTTP errors, timeouts, invalid responses) raise a
    StockVideoSearchError subclass; nothing is retried automatically.

Renditions are chosen by their actual width and height, never by Pixabay's
labels (large/medium/small/tiny), whose sizes differ from video to video.
"""

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import requests

API_URL = "https://pixabay.com/api/videos/"
ENV_VAR = "PIXABAY_API_KEY"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE_DIR = PROJECT_ROOT / "cache" / "stock_video_search"
CACHE_TTL_SECONDS = 24 * 3600                 # Pixabay: cache requests for 24 hours
RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW = 100, 60.0   # Pixabay: 100 requests per 60 s
CONNECT_TIMEOUT, READ_TIMEOUT = 10, 30
TARGET_WIDTH, TARGET_HEIGHT = 1280, 720       # the video output frame (Pipeline 10)
MIN_PER_PAGE, MAX_PER_PAGE, MAX_PAGE = 3, 50, 10
MAX_QUERY_CHARS = 100                         # Pixabay limit for q
VIDEO_TYPES = ("all", "film", "animation")
ORDERS = ("popular", "latest")
CATEGORIES = ("backgrounds", "fashion", "nature", "science", "education", "feelings", "health",
              "people", "religion", "places", "animals", "industry", "computer", "food", "sports",
              "transportation", "travel", "buildings", "business", "music")
REDACTED = "***REDACTED***"

log = logging.getLogger(__name__)


# ---------------- Errors (messages are always redacted) ----------------

class StockVideoSearchError(RuntimeError):
    """Base error. The message never contains the API key or the request URL."""


class MissingApiKeyError(StockVideoSearchError):
    pass


class InvalidSearchError(StockVideoSearchError):
    """Bad query or filter value (checked before any request)."""


class PixabayHTTPError(StockVideoSearchError):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class PixabayAuthError(PixabayHTTPError):
    """400/401/403 that names the API key."""


class PixabayRateLimitError(StockVideoSearchError):
    def __init__(self, message: str, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class PixabayTimeoutError(StockVideoSearchError):
    pass


class PixabayConnectionError(StockVideoSearchError):
    pass


class PixabayResponseError(StockVideoSearchError):
    """The response was not the JSON structure Pixabay documents."""


# ---------------- Key handling and redaction ----------------

def get_api_key() -> str:
    """PIXABAY_API_KEY from the environment, after loading the project .env (never printed)."""
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
    key = (os.getenv(ENV_VAR) or "").strip()
    if not key:
        raise MissingApiKeyError(f"{ENV_VAR} is not set: add it to the project .env file")
    return key


KEY_IN_URL = re.compile(r"(key=)[^&\s'\"]+", re.IGNORECASE)


def redact(text, key: str | None = None) -> str:
    """Text with the API key removed: the literal key and any 'key=...' URL parameter."""
    text = str(text)
    if key:
        text = text.replace(key, REDACTED)
    return KEY_IN_URL.sub(r"\1" + REDACTED, text)


class _RedactKeyFilter(logging.Filter):
    """Removes 'key=...' from log records of libraries that log request URLs
    (urllib3 logs 'GET /api/videos/?key=...' at DEBUG level)."""
    def filter(self, record):
        message = record.getMessage()
        if "key=" in message.lower():
            record.msg, record.args = redact(message), ()
        return True


_URL_LOGGERS = ("urllib3.connectionpool", "requests")


def _install_log_redaction():
    for name in _URL_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactKeyFilter) for f in logger.filters):
            logger.addFilter(_RedactKeyFilter())


# ---------------- Rate limiting (in-process) ----------------

class RateLimiter:
    """At most `limit` requests per `window` seconds; also obeys a server 'no requests
    remaining' signal until its reset time. Raises instead of sleeping."""
    def __init__(self, limit: int = RATE_LIMIT_REQUESTS, window: float = RATE_LIMIT_WINDOW, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.sent = deque()
        self.blocked_until = 0.0
        self.lock = threading.Lock()

    def acquire(self):
        with self.lock:
            now = self.clock()
            if now < self.blocked_until:
                wait = self.blocked_until - now
                raise PixabayRateLimitError(f"Pixabay rate limit reached; try again in {wait:.0f} s", wait)
            while self.sent and now - self.sent[0] >= self.window:
                self.sent.popleft()
            if len(self.sent) >= self.limit:
                wait = self.window - (now - self.sent[0])
                raise PixabayRateLimitError(
                    f"client-side limit of {self.limit} requests per {self.window:.0f} s reached; "
                    f"try again in {wait:.0f} s", wait)
            self.sent.append(now)

    def update_from_headers(self, headers):
        try:
            remaining = int(headers.get("X-RateLimit-Remaining"))
            reset = float(headers.get("X-RateLimit-Reset") or self.window)
        except (TypeError, ValueError):
            return
        if remaining <= 0:
            with self.lock:
                self.blocked_until = max(self.blocked_until, self.clock() + reset)


_LIMITER = RateLimiter()


# ---------------- Filters and cache ----------------

def search_params(query: str, *, video_type: str = "film", category: str | None = None,
                  min_width: int = 0, min_height: int = 0, editors_choice: bool = False,
                  safesearch: bool = True, order: str = "popular", per_page: int = 10, page: int = 1,
                  lang: str = "en") -> dict:
    """Validated Pixabay query parameters (without the key)."""
    q = " ".join((query or "").split())
    if not q:
        raise InvalidSearchError("the search query is empty")
    if len(q) > MAX_QUERY_CHARS:
        raise InvalidSearchError(f"the search query is longer than {MAX_QUERY_CHARS} characters")
    if video_type not in VIDEO_TYPES:
        raise InvalidSearchError(f"video_type must be one of {VIDEO_TYPES}")
    if category is not None and category not in CATEGORIES:
        raise InvalidSearchError(f"category must be one of {CATEGORIES}")
    if order not in ORDERS:
        raise InvalidSearchError(f"order must be one of {ORDERS}")
    if not MIN_PER_PAGE <= per_page <= MAX_PER_PAGE:
        raise InvalidSearchError(f"per_page must be {MIN_PER_PAGE}-{MAX_PER_PAGE} (no bulk searches)")
    if not 1 <= page <= MAX_PAGE:
        raise InvalidSearchError(f"page must be 1-{MAX_PAGE} (no systematic harvesting)")
    if min_width < 0 or min_height < 0:
        raise InvalidSearchError("min_width and min_height must not be negative")
    params = {"q": q, "lang": lang, "video_type": video_type, "order": order,
              "safesearch": "true" if safesearch else "false", "per_page": per_page, "page": page}
    if category:
        params["category"] = category
    if min_width:
        params["min_width"] = int(min_width)
    if min_height:
        params["min_height"] = int(min_height)
    if editors_choice:
        params["editors_choice"] = "true"
    return params


def cache_key(params: dict) -> str:
    """Same query (case and spacing ignored) + same filters -> same key. Never includes the API key."""
    normal = {k: (v.lower() if k == "q" else v) for k, v in params.items() if k != "key"}
    return hashlib.sha256(json.dumps(normal, sort_keys=True).encode("utf-8")).hexdigest()[:32]


def _cache_read(path: Path, ttl: float, now: float):
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        fetched = float(entry["fetched_at_epoch"])
        if 0 <= now - fetched < ttl and isinstance(entry.get("response"), dict):
            return entry
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _cache_write(path: Path, params: dict, response: dict, now: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"params": params, "fetched_at_epoch": now,
             "fetched_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
             "response": response}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# ---------------- Parsing (pure) ----------------

def renditions_of(hit: dict) -> list[dict]:
    """Usable renditions (an MP4 URL and positive width and height), largest first."""
    out = []
    for label, v in (hit.get("videos") or {}).items():
        if not isinstance(v, dict):
            continue
        url, width, height = v.get("url"), v.get("width"), v.get("height")
        if not (isinstance(url, str) and url.startswith("https://")
                and isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0):
            continue
        out.append({"label": label, "width": width, "height": height,
                    "size_bytes": v.get("size") if isinstance(v.get("size"), int) else None,
                    "format": (Path(url.split("?")[0]).suffix.lstrip(".") or "unknown").lower(),
                    "url": url, "thumbnail_url": v.get("thumbnail") or None})
    return sorted(out, key=lambda r: (r["width"] * r["height"], r["width"]), reverse=True)


def select_rendition(renditions: list[dict], min_width: int = TARGET_WIDTH,
                     min_height: int = TARGET_HEIGHT) -> dict | None:
    """The smallest rendition that is at least min_width x min_height (by actual pixels);
    if none is that large, the largest one, marked meets_target=False."""
    if not renditions:
        return None
    big_enough = [r for r in renditions if r["width"] >= min_width and r["height"] >= min_height]
    chosen = min(big_enough, key=lambda r: (r["width"] * r["height"], r["width"])) if big_enough \
        else max(renditions, key=lambda r: (r["width"] * r["height"], r["width"]))
    return {**chosen, "meets_target": bool(big_enough)}


def parse_video(hit: dict, min_width: int = TARGET_WIDTH, min_height: int = TARGET_HEIGHT) -> dict:
    renditions = renditions_of(hit)
    largest = renditions[0] if renditions else None
    user, user_id = hit.get("user"), hit.get("user_id")
    profile = f"https://pixabay.com/users/{user}-{user_id}/" if user and user_id else None
    return {
        "id": hit.get("id"),
        "page_url": hit.get("pageURL"),
        "type": hit.get("type"),
        "tags": [t.strip() for t in str(hit.get("tags") or "").split(",") if t.strip()],
        "duration_seconds": hit.get("duration") if isinstance(hit.get("duration"), (int, float)) else None,
        "contributor": {"name": user, "user_id": user_id, "profile_url": profile,
                        "image_url": hit.get("userImageURL") or None},
        "stats": {k: hit.get(k) for k in ("views", "downloads", "likes", "comments")},
        "renditions": renditions,
        "max_width": largest["width"] if largest else None,
        "max_height": largest["height"] if largest else None,
        "landscape": bool(largest and largest["width"] > largest["height"]),
        "aspect_ratio": round(largest["width"] / largest["height"], 4) if largest else None,
        "is_16_9": bool(largest and abs(largest["width"] / largest["height"] - 16 / 9) < 0.01),
        "meets_min_resolution": bool(largest and largest["width"] >= min_width and largest["height"] >= min_height),
        "selected": select_rendition(renditions, min_width, min_height),
        "thumbnail_url": next((r["thumbnail_url"] for r in renditions if r["thumbnail_url"]), None),
    }


def parse_response(data, landscape_only: bool = True, prefer_min_resolution: bool = True,
                   min_duration: float | None = None, max_duration: float | None = None,
                   min_width: int = TARGET_WIDTH, min_height: int = TARGET_HEIGHT) -> tuple[list, list]:
    """(videos, skipped) from a Pixabay JSON response. Raises PixabayResponseError if the
    structure is wrong. Videos are ordered: >= target resolution first, then Pixabay's order."""
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise PixabayResponseError("Pixabay response has no 'hits' list")
    videos, skipped = [], []
    for hit in data["hits"]:
        if not isinstance(hit, dict) or hit.get("id") is None:
            skipped.append({"id": None, "reason": "malformed hit"})
            continue
        video = parse_video(hit, min_width, min_height)
        reason = None
        if not video["renditions"]:
            reason = "no usable renditions (missing URL, width or height)"
        elif landscape_only and not video["landscape"]:
            reason = f"not landscape ({video['max_width']}x{video['max_height']})"
        elif min_duration is not None and (video["duration_seconds"] or 0) < min_duration:
            reason = f"shorter than {min_duration} s"
        elif max_duration is not None and (video["duration_seconds"] or 0) > max_duration:
            reason = f"longer than {max_duration} s"
        if reason:
            skipped.append({"id": video["id"], "reason": reason})
        else:
            videos.append(video)
    if prefer_min_resolution:  # stable: keeps Pixabay's relevance order within each group
        videos.sort(key=lambda v: not v["meets_min_resolution"])
    return videos, skipped


# ---------------- Search ----------------

def _request(params: dict, key: str, limiter: RateLimiter) -> dict:
    """Exactly one GET. Never retried. Every error message is redacted."""
    limiter.acquire()
    _install_log_redaction()
    try:
        response = requests.get(API_URL, params={"key": key, **params},
                                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    except requests.Timeout:
        raise PixabayTimeoutError(f"Pixabay did not respond within {READ_TIMEOUT} s") from None
    except requests.RequestException as error:
        raise PixabayConnectionError(f"could not reach Pixabay: {type(error).__name__}: "
                                     f"{redact(error, key)[:300]}") from None
    limiter.update_from_headers(response.headers)
    status = response.status_code
    if status == 429:
        retry = response.headers.get("X-RateLimit-Reset") or response.headers.get("Retry-After")
        try:
            retry = float(retry)
        except (TypeError, ValueError):
            retry = None
        raise PixabayRateLimitError("Pixabay rate limit exceeded (HTTP 429)", retry)
    if status != 200:
        body = redact((response.text or "")[:200], key).strip()
        cls = PixabayAuthError if status in (400, 401, 403) and "key" in body.lower() else PixabayHTTPError
        raise cls(f"Pixabay HTTP {status}: {body or response.reason}", status)
    try:
        data = response.json()
    except ValueError:
        raise PixabayResponseError("Pixabay response is not valid JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise PixabayResponseError("Pixabay response has no 'hits' list")
    return data


def search_videos(query: str, *, video_type: str = "film", category: str | None = None,
                  min_width: int = 0, min_height: int = 0, editors_choice: bool = False,
                  safesearch: bool = True, order: str = "popular", per_page: int = 10, page: int = 1,
                  lang: str = "en", landscape_only: bool = True, prefer_min_resolution: bool = True,
                  min_duration: float | None = None, max_duration: float | None = None,
                  target_width: int = TARGET_WIDTH, target_height: int = TARGET_HEIGHT,
                  use_cache: bool = True, cache_dir: Path | None = None, ttl_seconds: float = CACHE_TTL_SECONDS,
                  limiter: RateLimiter | None = None, now: float | None = None) -> dict:
    """Search Pixabay videos (one request, or none on a cache hit). Returns metadata only.

    API filters (sent to Pixabay): video_type, category, min_width, min_height,
    editors_choice, safesearch, order, per_page (3-50), page (1-10), lang.
    Local filters (applied to the returned page): landscape_only, min_duration,
    max_duration; prefer_min_resolution puts videos >= target size first.
    """
    params = search_params(query, video_type=video_type, category=category, min_width=min_width,
                           min_height=min_height, editors_choice=editors_choice, safesearch=safesearch,
                           order=order, per_page=per_page, page=page, lang=lang)
    now = time.time() if now is None else now
    path = Path(cache_dir or DEFAULT_CACHE_DIR) / f"{cache_key(params)}.json"
    entry = _cache_read(path, ttl_seconds, now) if use_cache else None
    from_cache = entry is not None
    if from_cache:
        data, fetched_epoch = entry["response"], entry["fetched_at_epoch"]
        log.info("stock video search %r: cache hit", params["q"])
    else:
        key = get_api_key()
        data = _request(params, key, limiter or _LIMITER)
        fetched_epoch = now
        if use_cache:
            _cache_write(path, params, data, now)
        log.info("stock video search %r: %d hits from Pixabay", params["q"], len(data["hits"]))
    videos, skipped = parse_response(data, landscape_only, prefer_min_resolution,
                                     min_duration, max_duration, target_width, target_height)
    return {
        "source": "pixabay",
        "query": params["q"],
        "filters": {**{k: v for k, v in params.items() if k != "q"}, "landscape_only": landscape_only,
                    "min_duration": min_duration, "max_duration": max_duration,
                    "target": f"{target_width}x{target_height}"},
        "total": data.get("total"),
        "total_hits": data.get("totalHits"),
        "from_cache": from_cache,
        "fetched_at": datetime.fromtimestamp(fetched_epoch, timezone.utc).isoformat(timespec="seconds"),
        "cache_expires_at": datetime.fromtimestamp(fetched_epoch + ttl_seconds, timezone.utc).isoformat(timespec="seconds"),
        "videos": videos,
        "skipped": skipped,
        "license_note": ("Pixabay Content License; check https://pixabay.com/service/license-summary/ "
                         "before publishing. Credit Pixabay and the contributor where possible."),
    }
