# Stock video search (M1: Pixabay) — `pipelines/stock_video_search.py`

Status: **M1 approved and frozen as V1 on 2026-12-03.** Search only: this module
never downloads video files. It is used by M2 (`tools/stock_videos.py select`,
[stock_video_workflow.md](stock_video_workflow.md)) and, through M2, by the automatic
stock mode in `main.py` (M4, [stock_auto_mode.md](stock_auto_mode.md)).

## Configuration

| Setting | Where | Notes |
|---|---|---|
| `PIXABAY_API_KEY` | project `.env` (or the process environment) | Required for live searches only. Never hard-coded, printed, logged, cached or written to run files. |

`.gitignore` ignores `.env` and `.env.*` (but allows the key-free `.env.example`
template), `credentials*.json`, `*.pem`, `cache/`, `.venv/` and `__pycache__/`.
If the key is missing or blank, `search_videos` raises `MissingApiKeyError`
before any request is made (cached results still work without a key).

## Usage

```python
from pipelines.stock_video_search import search_videos, StockVideoSearchError

try:
    result = search_videos("ocean waves", per_page=10)
except StockVideoSearchError as error:   # every failure is a subclass of this
    print(error)                          # messages are already key-free
else:
    for video in result["videos"]:
        best = video["selected"]          # rendition chosen by real width/height
        print(video["id"], best["width"], best["height"], best["url"])
```

## Filters

Sent to Pixabay (part of the cache key):

| Argument | Default | Allowed |
|---|---|---|
| `query` | — | 1–100 characters; whitespace collapsed |
| `video_type` | `"film"` | `all`, `film`, `animation` |
| `category` | `None` | Pixabay categories (`nature`, `science`, `education`, …) |
| `min_width`, `min_height` | `0` | non-negative ints |
| `editors_choice` | `False` | bool |
| `safesearch` | `True` | bool |
| `order` | `"popular"` | `popular`, `latest` |
| `per_page` | `10` | 3–50 |
| `page` | `1` | 1–10 (500 results max) |
| `lang` | `"en"` | language code |

Applied locally to the response (the video API has no orientation parameter):

| Argument | Default | Effect |
|---|---|---|
| `landscape_only` | `True` | skip videos whose largest rendition is not wider than tall |
| `prefer_min_resolution` | `True` | videos with a rendition ≥ target are listed first |
| `min_duration`, `max_duration` | `None` | skip videos outside the range (seconds) |
| `target_width`, `target_height` | `1280`, `720` | resolution target for selection |

Invalid values raise `InvalidSearchError` before any request.

## Resolution selection

Pixabay's labels (`large`, `medium`, `small`, `tiny`) do not mean fixed sizes
(a 4K video's `tiny` can be 1280×720). Selection therefore uses each rendition's
actual `width` and `height`: the **smallest rendition with width ≥ 1280 and
height ≥ 720**; if none qualifies, the largest available, marked
`meets_target: false`. Renditions without an https URL or integer width/height
are dropped; a video with none left is listed in `skipped`.

## Returned structure

```json
{
  "source": "pixabay",
  "query": "ocean waves",
  "filters": {"q": "ocean waves", "video_type": "film", "per_page": 10, "...": "..."},
  "total": 17573, "total_hits": 500,
  "from_cache": false,
  "fetched_at": "2026-12-03T10:15:00+00:00",
  "cache_expires_at": "2026-12-04T10:15:00+00:00",
  "videos": [{
    "id": 283533,
    "page_url": "https://pixabay.com/videos/...-283533/",
    "type": "film", "tags": ["wave", "sea"], "duration_seconds": 20,
    "contributor": {"name": "...", "user_id": 42,
                    "profile_url": "https://pixabay.com/users/<name>-<id>/", "image_url": "..."},
    "stats": {"views": 0, "downloads": 0, "likes": 0, "comments": 0},
    "renditions": [{"label": "large", "width": 1920, "height": 1080, "size_bytes": 12345678,
                    "format": "mp4", "url": "https://cdn.pixabay.com/...mp4",
                    "thumbnail_url": "https://cdn.pixabay.com/...jpg"}],
    "max_width": 1920, "max_height": 1080, "landscape": true,
    "aspect_ratio": 1.778, "is_16_9": true, "meets_min_resolution": true,
    "selected": {"label": "medium", "width": 1280, "height": 720, "...": "...", "meets_target": true},
    "thumbnail_url": "https://cdn.pixabay.com/...jpg"
  }],
  "skipped": [{"id": 3, "reason": "not landscape (1080x1920)"}],
  "license_note": "Pixabay Content License; ..."
}
```

The result is plain JSON-serialisable data.

## Caching

- Responses are cached for **24 hours** in `cache/stock_video_search/<hash>.json`.
- The cache key is a SHA-256 of the normalised request parameters (query
  lower-cased, whitespace collapsed); the API key is never part of it or of the file.
- The key covers every parameter sent to Pixabay (query, video_type, category,
  min_width, min_height, editors_choice, safesearch, order, per_page, page, lang),
  so changing any of them makes a new request. The cache stores the raw,
  unfiltered response; local filters (landscape_only, min/max_duration, target
  size, prefer_min_resolution) are re-applied on every read, so they never need
  their own entry and can never return another filter's results.
- An identical query + filters within 24 h makes **no** API call; expired or
  corrupt entries are refetched once. Errors are never cached.
- `use_cache=False`, `cache_dir=` and `ttl_seconds=` override this (tests use a temp folder).

## API limits and error handling

- Pixabay allows 100 requests per 60 s per key. A client-side limiter refuses
  (does not sleep) the 101st request in a window, and honours
  `X-RateLimit-Remaining: 0` / `X-RateLimit-Reset` from responses.
- Exactly one HTTP attempt per search, no automatic retries. Timeouts are
  10 s connect / 30 s read.
- Errors: `MissingApiKeyError`, `InvalidSearchError`, `PixabayAuthError` (400/401/403
  about the key), `PixabayRateLimitError` (429 or local limit, with
  `retry_after_seconds`), `PixabayHTTPError` (other non-200), `PixabayTimeoutError`,
  `PixabayConnectionError`, `PixabayResponseError` (not JSON / no `hits` list).
- The key travels in the query string, so every error message and the
  `urllib3`/`requests` log records are redacted (`key=***REDACTED***`). The
  module itself logs only the query and hit count.
- No bulk searching: `per_page` ≤ 50, `page` ≤ 10, one query per call.

## Licensing (verify before publishing)

Pixabay content is under the Pixabay Content License
(https://pixabay.com/service/license-summary/). In summary: free to use and
modify, attribution not required but appreciated; do not sell unaltered copies,
do not imply endorsement by people/brands shown, and be careful with
identifiable people, logos and trademarks. The API terms ask that videos are
downloaded to your own server rather than hotlinked, and forbid systematic mass
downloading. Keep `page_url` and `contributor` with every used clip so credit
can be given. Check the current terms before any public release.

## Tests

```
PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m tests.test_stock_video_search_offline
```

71 offline checks with a mocked HTTP layer (any real network call fails the test).
