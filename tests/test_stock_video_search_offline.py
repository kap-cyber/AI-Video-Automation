"""Offline tests for pipelines/stock_video_search.py (M1: Pixabay video search).

Zero network calls: requests.get is replaced by a fake that returns recorded-style
Pixabay responses, and any real HTTP request fails the test. Each check uses its
own temporary cache folder; the project cache and .env are never touched.
Run from the project root:
    python -m tests.test_stock_video_search_offline
"""

import io
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests

from pipelines import stock_video_search as svs

KEY = "TESTKEY-1234567890abcdef-not-real"


def rendition(w, h, mb=10.0, name="x"):
    return {"url": f"https://cdn.pixabay.com/video/2024/01/01/{name}_{w}.mp4", "width": w, "height": h,
            "size": int(mb * 1e6), "thumbnail": f"https://cdn.pixabay.com/video/{name}_{w}.jpg"}


def hit(id_, renditions: dict, duration=20, user="waves_maker", user_id=42):
    return {"id": id_, "pageURL": f"https://pixabay.com/videos/ocean-{id_}/", "type": "film",
            "tags": "wave, sea, ocean", "duration": duration, "views": 10, "downloads": 5, "likes": 1,
            "comments": 0, "videos": renditions, "user_id": user_id, "user": user,
            "userImageURL": "https://cdn.pixabay.com/user/42.jpg"}


# Labels deliberately disagree with sizes (Pixabay's "medium" can be 720p or 1440p).
RESPONSE = {"total": 17573, "totalHits": 500, "hits": [
    hit(1, {"large": rendition(1920, 1080), "medium": rendition(1280, 720), "small": rendition(960, 540),
            "tiny": rendition(640, 360)}),
    hit(2, {"large": rendition(3840, 2160), "medium": rendition(2560, 1440), "small": rendition(1920, 1080),
            "tiny": rendition(1280, 720)}, duration=46),
    hit(3, {"large": rendition(1080, 1920), "medium": rendition(720, 1280)}),                  # portrait
    hit(4, {"large": rendition(960, 540), "medium": rendition(640, 360)}, duration=8),          # below 720p
    hit(5, {"large": {"url": "", "width": 1920, "height": 1080}, "tiny": {"width": 640}}),     # unusable
]}


class FakeResponse:
    def __init__(self, status=200, body=RESPONSE, text=None, headers=None):
        self.status_code, self._body = status, body
        self.text = text if text is not None else json.dumps(body)
        self.reason = {200: "OK", 400: "Bad Request", 429: "Too Many Requests", 500: "Server Error"}.get(status, "")
        self.headers = {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "99", "X-RateLimit-Reset": "60",
                        **(headers or {})}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeGet:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, url, params=None, timeout=None, **kw):
        self.calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        r = self.responses.pop(0) if self.responses else FakeResponse()
        if isinstance(r, Exception):
            raise r
        return r


def run(fake, fn, key=KEY):
    """Run fn with the fake HTTP layer, a fixed key, no .env loading and no real network."""
    env = {svs.ENV_VAR: key} if key is not None else {}
    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with mock.patch.object(svs.requests, "get", fake), mock.patch("dotenv.load_dotenv"), \
            mock.patch.dict("os.environ", env, clear=False), \
            mock.patch.object(requests.Session, "request", no_net):
        if key is None:
            import os
            os.environ.pop(svs.ENV_VAR, None)
        return fn()


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def expect_error(fn, cls):
        try:
            fn()
        except cls as error:
            return error
        except Exception as error:  # wrong type
            return AssertionError(f"{type(error).__name__}: {error}")
        return None

    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "cache"
        lim = lambda: svs.RateLimiter()

        # ---------------- Successful response parsing ----------------
        fake = FakeGet(FakeResponse())
        res = run(fake, lambda: svs.search_videos("  Ocean   Waves ", per_page=5, cache_dir=cache, limiter=lim()))
        v = {x["id"]: x for x in res["videos"]}
        check("success: one request to the official video endpoint with the query and filters",
              len(fake.calls) == 1 and fake.calls[0]["url"] == "https://pixabay.com/api/videos/"
              and fake.calls[0]["params"]["q"] == "Ocean Waves" and fake.calls[0]["params"]["per_page"] == 5
              and fake.calls[0]["params"]["video_type"] == "film" and fake.calls[0]["params"]["safesearch"] == "true"
              and fake.calls[0]["timeout"] == (svs.CONNECT_TIMEOUT, svs.READ_TIMEOUT), fake.calls)
        one = v.get(1, {})
        check("success: metadata parsed (id, page URL, contributor + profile, duration, tags, totals)",
              one.get("page_url") == "https://pixabay.com/videos/ocean-1/" and one.get("duration_seconds") == 20
              and one["contributor"] == {"name": "waves_maker", "user_id": 42,
                                         "profile_url": "https://pixabay.com/users/waves_maker-42/",
                                         "image_url": "https://cdn.pixabay.com/user/42.jpg"}
              and one.get("tags") == ["wave", "sea", "ocean"] and res["total_hits"] == 500
              and res["source"] == "pixabay" and res["from_cache"] is False, one)
        check("success: every rendition has width, height, size, MP4 format, https URL and thumbnail",
              all(r["format"] == "mp4" and r["url"].startswith("https://") and r["size_bytes"] and r["thumbnail_url"]
                  for x in res["videos"] for r in x["renditions"]) and len(one["renditions"]) == 4)
        check("success: result is plain JSON-serialisable data", json.loads(json.dumps(res)) == res)

        # ---------------- Resolution selection by actual size ----------------
        check("selection: 1080p video -> the 1280x720 rendition (smallest >= target), labels ignored",
              one["selected"]["width"] == 1280 and one["selected"]["height"] == 720
              and one["selected"]["label"] == "medium" and one["selected"]["meets_target"])
        two = v.get(2, {})
        check("selection: 4K video -> its 1280x720 rendition even though it is labelled 'tiny'",
              two["selected"]["width"] == 1280 and two["selected"]["label"] == "tiny"
              and two["max_width"] == 3840 and two["is_16_9"])
        four = v.get(4, {})
        check("selection: nothing >= 1280x720 -> largest available, flagged meets_target=False",
              four["selected"]["width"] == 960 and four["selected"]["meets_target"] is False
              and four["meets_min_resolution"] is False)
        check("preference: videos >= 1280x720 come first, Pixabay order kept within groups",
              [x["id"] for x in res["videos"]] == [1, 2, 4])
        mixed = svs.select_rendition(svs.renditions_of(hit(9, {"a": rendition(1280, 1280), "b": rendition(1366, 720),
                                                              "c": rendition(1300, 700)})))
        check("selection: needs BOTH width >= 1280 and height >= 720 (1300x700 rejected)",
              (mixed["width"], mixed["height"]) == (1366, 720), mixed)

        # ---------------- Missing resolutions / malformed hits ----------------
        check("missing resolutions: a video without any usable rendition is skipped with a reason",
              {"id": 5, "reason": "no usable renditions (missing URL, width or height)"} in res["skipped"])
        partial = svs.parse_video(hit(6, {"large": rendition(1920, 1080), "medium": {"url": "https://x/y.mp4"},
                                          "small": None}))
        check("missing resolutions: incomplete renditions are dropped, complete ones kept",
              [r["width"] for r in partial["renditions"]] == [1920] and partial["selected"]["width"] == 1920)
        videos, skipped = svs.parse_response({"hits": [{"no_id": True}, "junk"]})
        check("malformed hits are skipped, not fatal", videos == [] and len(skipped) == 2)

        # ---------------- Landscape filtering ----------------
        check("landscape: portrait video (1080x1920) skipped by default",
              3 not in v and any(s["id"] == 3 and s["reason"].startswith("not landscape") for s in res["skipped"]))
        allv, _ = svs.parse_response(RESPONSE, landscape_only=False)
        check("landscape: landscape_only=False keeps the portrait video, marked landscape=False",
              any(x["id"] == 3 and x["landscape"] is False for x in allv))
        dur, dskip = svs.parse_response(RESPONSE, min_duration=10, max_duration=30)
        check("duration filters: 8 s and 46 s videos skipped by min 10 / max 30",
              [x["id"] for x in dur] == [1] and {s["id"] for s in dskip} >= {2, 4})

        # ---------------- Cache hit and expiry ----------------
        fake2 = FakeGet()
        again = run(fake2, lambda: svs.search_videos("ocean waves", per_page=5, cache_dir=cache, limiter=lim()))
        check("cache hit: same query (case/spacing ignored) + filters -> no API call, same videos",
              fake2.calls == [] and again["from_cache"] and again["videos"] == res["videos"])
        nokey = run(FakeGet(), lambda: svs.search_videos("ocean waves", per_page=5, cache_dir=cache, limiter=lim()),
                    key=None)
        check("cache hit works without the key (no credentials needed, no call)", nokey["from_cache"])
        fake3 = FakeGet(FakeResponse())
        run(fake3, lambda: svs.search_videos("ocean waves", per_page=6, cache_dir=cache, limiter=lim()))
        check("cache: different filters -> a new request", len(fake3.calls) == 1)
        later = svs.time.time() + svs.CACHE_TTL_SECONDS + 5
        fake4 = FakeGet(FakeResponse())
        exp = run(fake4, lambda: svs.search_videos("ocean waves", per_page=5, cache_dir=cache, limiter=lim(), now=later))
        check("cache expiry: after 24 h the same search makes one new request and refreshes the cache",
              len(fake4.calls) == 1 and exp["from_cache"] is False)
        files = list(cache.glob("*.json"))
        check("cache files never contain the API key",
              files and all(KEY not in f.read_text(encoding="utf-8") for f in files))
        check("cache TTL is at least 24 hours", svs.CACHE_TTL_SECONDS >= 24 * 3600)
        bad = cache / f"{svs.cache_key(svs.search_params('corrupt', per_page=5))}.json"
        bad.write_text("{not json", encoding="utf-8")
        fake5 = FakeGet(FakeResponse())
        run(fake5, lambda: svs.search_videos("corrupt", per_page=5, cache_dir=cache, limiter=lim()))
        check("corrupt cache file is ignored and replaced", len(fake5.calls) == 1
              and json.loads(bad.read_text(encoding="utf-8"))["response"]["totalHits"] == 500)

        # ---------------- Missing key ----------------
        err = expect_error(lambda: run(FakeGet(), lambda: svs.search_videos("no key here", cache_dir=cache,
                                                                            limiter=lim()), key=None),
                           svs.MissingApiKeyError)
        check("missing key: clear MissingApiKeyError, no request", isinstance(err, svs.MissingApiKeyError)
              and "PIXABAY_API_KEY" in str(err), err)
        err = expect_error(lambda: run(FakeGet(), lambda: svs.search_videos("blank key", cache_dir=cache,
                                                                            limiter=lim()), key="   "),
                           svs.MissingApiKeyError)
        check("missing key: a blank value counts as missing", isinstance(err, svs.MissingApiKeyError), err)

        # ---------------- Invalid responses ----------------
        cases = [("not JSON", FakeResponse(body=ValueError("bad json"), text="<html>oops</html>")),
                 ("JSON without hits", FakeResponse(body={"total": 3})),
                 ("hits is not a list", FakeResponse(body={"hits": "nope"}))]
        for label, response in cases:
            err = expect_error(lambda: run(FakeGet(response), lambda: svs.search_videos(
                f"invalid {label}", cache_dir=cache, limiter=lim())), svs.PixabayResponseError)
            check(f"invalid response ({label}): PixabayResponseError, nothing cached",
                  isinstance(err, svs.PixabayResponseError)
                  and not (cache / f"{svs.cache_key(svs.search_params(f'invalid {label}'))}.json").exists(), err)

        # ---------------- HTTP errors and timeouts (never retried) ----------------
        http_cases = [
            ("400 invalid key", FakeResponse(400, None, text=f"[ERROR 400] Invalid or missing API key ({KEY})"),
             svs.PixabayAuthError),
            ("500 server error", FakeResponse(500, None, text="internal error"), svs.PixabayHTTPError),
            ("429 rate limit", FakeResponse(429, None, text="Too many requests",
                                            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "42"}),
             svs.PixabayRateLimitError),
            ("timeout", requests.Timeout(f"Read timed out. (url: {svs.API_URL}?key={KEY}&q=x)"),
             svs.PixabayTimeoutError),
            ("connection error", requests.ConnectionError(
                f"HTTPSConnectionPool: Max retries exceeded with url: /api/videos/?key={KEY}&q=x"),
             svs.PixabayConnectionError),
        ]
        for label, response, cls in http_cases:
            fake = FakeGet(response, FakeResponse())
            err = expect_error(lambda: run(fake, lambda: svs.search_videos(f"http {label}", cache_dir=cache,
                                                                           limiter=lim())), cls)
            check(f"{label}: {cls.__name__}, exactly one attempt (no retry), key not in message",
                  isinstance(err, cls) and len(fake.calls) == 1 and KEY not in str(err)
                  and "key=" + KEY not in repr(err), f"{type(err).__name__}: {err}")
        err429 = expect_error(lambda: run(FakeGet(FakeResponse(429, None, text="x", headers={"X-RateLimit-Reset": "42"})),
                                          lambda: svs.search_videos("retry after", cache_dir=cache, limiter=lim())),
                              svs.PixabayRateLimitError)
        check("429 reports how long to wait (X-RateLimit-Reset)", getattr(err429, "retry_after_seconds", None) == 42.0)

        # ---------------- Rate limiting ----------------
        clock = [1000.0]
        limiter = svs.RateLimiter(limit=3, window=60, clock=lambda: clock[0])
        fake = FakeGet()
        for i in range(3):
            run(fake, lambda: svs.search_videos(f"limit {i}", cache_dir=cache, limiter=limiter))
        err = expect_error(lambda: run(fake, lambda: svs.search_videos("limit 4", cache_dir=cache, limiter=limiter)),
                           svs.PixabayRateLimitError)
        check("rate limit: the request over the per-minute limit is refused before it is sent",
              isinstance(err, svs.PixabayRateLimitError) and len(fake.calls) == 3, err)
        clock[0] += 61
        run(fake, lambda: svs.search_videos("limit 4", cache_dir=cache, limiter=limiter))
        check("rate limit: allowed again once the 60 s window has passed", len(fake.calls) == 4)
        limiter2 = svs.RateLimiter(clock=lambda: clock[0])
        fake = FakeGet(FakeResponse(headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "30"}))
        run(fake, lambda: svs.search_videos("remaining zero", cache_dir=cache, limiter=limiter2))
        err = expect_error(lambda: run(fake, lambda: svs.search_videos("next one", cache_dir=cache, limiter=limiter2)),
                           svs.PixabayRateLimitError)
        check("rate limit: 'X-RateLimit-Remaining: 0' blocks further requests until the reset time",
              isinstance(err, svs.PixabayRateLimitError) and len(fake.calls) == 1, err)
        check("rate limit: Pixabay's published default is 100 requests per 60 s",
              (svs.RATE_LIMIT_REQUESTS, svs.RATE_LIMIT_WINDOW) == (100, 60.0))

        # ---------------- Search limits (no bulk harvesting) ----------------
        for label, kwargs in (("empty query", {"query": "   "}), ("query > 100 chars", {"query": "a" * 101}),
                              ("per_page above 50", {"query": "x", "per_page": 200}),
                              ("page above 10", {"query": "x", "page": 11}),
                              ("unknown video_type", {"query": "x", "video_type": "gif"}),
                              ("unknown category", {"query": "x", "category": "weather"})):
            fake = FakeGet()
            err = expect_error(lambda: run(fake, lambda: svs.search_videos(cache_dir=cache, limiter=lim(), **kwargs)),
                               svs.InvalidSearchError)
            check(f"invalid search ({label}): refused before any request",
                  isinstance(err, svs.InvalidSearchError) and fake.calls == [], err)
        p = svs.search_params("x", category="nature", min_width=1280, min_height=720, editors_choice=True,
                              order="latest", video_type="animation", safesearch=False)
        check("filters: category, min_width, min_height, editors_choice, order, video_type, safesearch sent",
              p == {"q": "x", "lang": "en", "video_type": "animation", "order": "latest", "safesearch": "false",
                    "per_page": 10, "page": 1, "category": "nature", "min_width": 1280, "min_height": 720,
                    "editors_choice": "true"}, p)

        # ---------------- Redaction in errors and logs ----------------
        check("redact(): literal key and any key= URL parameter removed",
              svs.redact(f"GET /api/videos/?key={KEY}&q=x", KEY) == f"GET /api/videos/?key={svs.REDACTED}&q=x"
              and svs.redact("https://pixabay.com/api/videos/?q=a&key=OTHERSECRET&x=1")
              == f"https://pixabay.com/api/videos/?q=a&key={svs.REDACTED}&x=1")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.DEBUG)
        loggers = [logging.getLogger("urllib3.connectionpool"), logging.getLogger(svs.__name__)]
        for lg in loggers:
            lg.addHandler(handler)
            lg.setLevel(logging.DEBUG)
        try:
            def fake_with_library_log(url, params=None, **kw):
                logging.getLogger("urllib3.connectionpool").debug(
                    '%s "GET /api/videos/?key=%s&q=ocean HTTP/1.1" 200 None', "https://pixabay.com:443", params["key"])
                return FakeResponse()
            run(fake_with_library_log, lambda: svs.search_videos("log check", cache_dir=cache, limiter=lim()))
        finally:
            for lg in loggers:
                lg.removeHandler(handler)
                lg.setLevel(logging.NOTSET)
        text = stream.getvalue()
        check("logs: library request-URL logs are redacted; module logs only the query",
              KEY not in text and "key=" + svs.REDACTED in text and "log check" in text, text)
        module_text = Path(svs.__file__).read_text(encoding="utf-8")
        check("no API key hard-coded in the module (reads PIXABAY_API_KEY from the environment)",
              "os.getenv(ENV_VAR)" in module_text and not any(len(t) >= 30 and t.isalnum()
                                                             for t in module_text.replace('"', " ").split()))

        # ---------------- Cache key covers every parameter that changes results ----------------
        import inspect
        api_args = set(inspect.signature(svs.search_params).parameters) - {"query"}
        local_args = {"landscape_only", "prefer_min_resolution", "min_duration", "max_duration",
                      "target_width", "target_height"}
        runtime_args = {"use_cache", "cache_dir", "ttl_seconds", "limiter", "now"}
        search_args = set(inspect.signature(svs.search_videos).parameters) - {"query"}
        check("cache key: every search_videos argument is classified (API filter, local filter or runtime)",
              search_args == api_args | local_args | runtime_args and not api_args & local_args,
              search_args ^ (api_args | local_args | runtime_args))
        base = dict(video_type="film", category=None, min_width=0, min_height=0, editors_choice=False,
                    safesearch=True, order="popular", per_page=10, page=1, lang="en")
        variants = {"video_type": "animation", "category": "nature", "min_width": 1920, "min_height": 1080,
                    "editors_choice": True, "safesearch": False, "order": "latest", "per_page": 20, "page": 2,
                    "lang": "hi"}
        check("cache key: a changed value is tested for every API filter", set(variants) == api_args,
              api_args ^ set(variants))
        base_key = svs.cache_key(svs.search_params("filter check", **base))
        same = [n for n, val in variants.items()
                if svs.cache_key(svs.search_params("filter check", **{**base, n: val})) == base_key]
        check("cache key: changing any single API filter gives a different key", same == [], same)
        keys = {svs.cache_key(svs.search_params(q, **base)) for q in ("filter check", "filter checks", "check filter")}
        check("cache key: different queries give different keys", len(keys) == 3)
        check("cache key: same filters in a different order or spacing/case give the same key",
              svs.cache_key(svs.search_params("  Filter   CHECK ", **base)) == base_key
              and svs.cache_key(dict(reversed(list(svs.search_params("filter check", **base).items())))) == base_key)
        for name, val in variants.items():
            fake = FakeGet(FakeResponse())
            run(fake, lambda: svs.search_videos("api filter", cache_dir=cache, limiter=lim(), **base))
            fake = FakeGet(FakeResponse())
            r = run(fake, lambda: svs.search_videos("api filter", cache_dir=cache, limiter=lim(),
                                                    **{**base, name: val}))
            check(f"cache: changing API filter '{name}' makes a new request, not a cache hit",
                  len(fake.calls) == 1 and r["from_cache"] is False
                  and fake.calls[0]["params"].get(name, None) is not None, fake.calls)
        # Local filters reuse the cached raw response but are re-applied, so results still differ.
        fresh = FakeGet(FakeResponse())
        first = run(fresh, lambda: svs.search_videos("local filter", cache_dir=cache, limiter=lim()))
        local_cases = [("landscape_only=False", {"landscape_only": False}, lambda r: 3 in [x["id"] for x in r["videos"]]),
                       ("min_duration=10", {"min_duration": 10}, lambda r: 4 not in [x["id"] for x in r["videos"]]),
                       ("max_duration=30", {"max_duration": 30}, lambda r: 2 not in [x["id"] for x in r["videos"]]),
                       ("target 1920x1080", {"target_width": 1920, "target_height": 1080},
                        lambda r: next(x for x in r["videos"] if x["id"] == 1)["selected"]["width"] == 1920)]
        for label, kwargs, expected in local_cases:
            fake = FakeGet()
            r = run(fake, lambda: svs.search_videos("local filter", cache_dir=cache, limiter=lim(), **kwargs))
            check(f"cache: local filter {label} reuses the raw response (no request) and is re-applied",
                  fake.calls == [] and r["from_cache"] and expected(r) and r["videos"] != first["videos"],
                  [x["id"] for x in r["videos"]])
        low_first = {**RESPONSE, "hits": [RESPONSE["hits"][3], *RESPONSE["hits"][:3]]}   # 960x540 video first
        run(FakeGet(FakeResponse(body=low_first)), lambda: svs.search_videos("prefer check", cache_dir=cache,
                                                                              limiter=lim()))
        fake = FakeGet()
        off = run(fake, lambda: svs.search_videos("prefer check", cache_dir=cache, limiter=lim(),
                                                  prefer_min_resolution=False))
        on = run(fake, lambda: svs.search_videos("prefer check", cache_dir=cache, limiter=lim()))
        check("cache: local filter prefer_min_resolution reuses the raw response (no request) and is re-applied",
              fake.calls == [] and [x["id"] for x in off["videos"]] == [4, 1, 2]
              and [x["id"] for x in on["videos"]] == [1, 2, 4],
              ([x["id"] for x in off["videos"]], [x["id"] for x in on["videos"]]))
        again = run(FakeGet(), lambda: svs.search_videos("local filter", cache_dir=cache, limiter=lim()))
        check("cache: stored response is the unfiltered Pixabay page (local filters never baked in)",
              again["videos"] == first["videos"] and all(
                  len(json.loads(f.read_text(encoding="utf-8"))["response"]["hits"]) == len(RESPONSE["hits"])
                  for f in cache.glob("*.json") if "local filter" in f.read_text(encoding="utf-8")))
        check("result 'filters' records both API and local filters",
              {"landscape_only", "min_duration", "max_duration", "target", "per_page", "video_type"}
              <= set(again["filters"]))

    # ---------------- .gitignore: secrets ignored, template allowed ----------------
    import shutil
    import subprocess
    gitignore = Path(__file__).resolve().parents[1] / ".gitignore"
    if shutil.which("git"):
        with tempfile.TemporaryDirectory() as repo:
            shutil.copy(gitignore, Path(repo) / ".gitignore")
            subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)

            def ignored(name):
                return subprocess.run(["git", "-C", repo, "check-ignore", "-q", "--no-index", name],
                                      capture_output=True).returncode == 0
            should_ignore = [".env", ".env.local", ".env.production", "sub/.env", "credentials.json",
                             "credentials-gcp.json", "service.pem", "cache/stock_video_search/x.json",
                             ".venv/Scripts/python.exe", "pipelines/__pycache__/a.pyc"]
            should_keep = [".env.example", "sub/.env.example", "pipelines/stock_video_search.py",
                           "docs/stock_video_search.md", "tests/test_stock_video_search_offline.py"]
            wrong = [n for n in should_ignore if not ignored(n)] + [n for n in should_keep if ignored(n)]
            check(".gitignore (checked with git): .env, .env.*, credential files, cache ignored",
                  not [n for n in should_ignore if not ignored(n)], wrong)
            check(".gitignore (checked with git): .env.example and project code are NOT ignored",
                  not [n for n in should_keep if ignored(n)], wrong)
    else:
        check(".gitignore: git not installed, rules checked as text only",
              {".env", ".env.*", "!.env.example", "cache/"} <= set(gitignore.read_text().split()))
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail in ("", None) else f"\n         {detail}"))
    passed = sum(ok for _, ok, _ in results)
    print(f"{passed}/{len(results)} checks passed")
    raise SystemExit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
