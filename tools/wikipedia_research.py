"""Simple Wikipedia research helper used by the Research Report pipeline.

Uses the public Wikipedia API through `requests` (no API key needed).
Each source is a short, relevant excerpt so the report prompt stays small
(Groq's free tier allows about 8,000 tokens per minute).
"""

import re
import time

import requests

API_URL = "https://en.wikipedia.org/w/api.php"
HEADERS = {"User-Agent": "edu-video-generator/0.1 (educational research pipeline)"}

# Search results we never want as a factual source
EXCLUDED_TITLE_PATTERNS = re.compile(
    r"\((film|tv series|band|album|song|novel|magazine|video game)\)|^list of|wikipedia",
    re.IGNORECASE,
)

STOPWORDS = {
    "the", "and", "for", "are", "how", "what", "why", "does", "with", "from",
    "into", "that", "this", "its", "their", "works", "work", "explain",
    "about", "between", "role", "basic", "concept", "concepts", "process",
}


def _api(params: dict) -> dict:
    """Call the Wikipedia API politely and return the JSON response.

    Wikipedia rate-limits anonymous clients (HTTP 429 + Retry-After),
    so wait and retry a couple of times before giving up.
    """
    for attempt in range(4):
        response = requests.get(
            API_URL, params={**params, "format": "json"}, headers=HEADERS, timeout=10
        )
        if response.status_code == 429 and attempt < 3:
            time.sleep(min(int(response.headers.get("retry-after", "5")), 20))
            continue
        response.raise_for_status()
        time.sleep(1)  # space out requests
        return response.json()
    return {}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 2 and w not in STOPWORDS}


def search_titles(query: str, limit: int = 3) -> list[str]:
    """Top article titles for a query, in search order, without disambiguation pages."""
    data = _api({
        "action": "query", "generator": "search", "gsrsearch": query,
        "gsrlimit": limit, "prop": "pageprops", "ppprop": "disambiguation",
    })
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    return [
        p["title"] for p in pages
        if "disambiguation" not in p.get("pageprops", {})
        and not EXCLUDED_TITLE_PATTERNS.search(p["title"])
    ]


def get_article_text(title: str) -> str:
    data = _api({
        "action": "query", "prop": "extracts", "explaintext": 1,
        "redirects": 1, "titles": title,
    })
    pages = data.get("query", {}).get("pages", {})
    return next(iter(pages.values()), {}).get("extract", "") if pages else ""


def best_excerpt(text: str, focus: str, max_chars: int = 700, lead_first: bool = False) -> str:
    """Pick the paragraphs that share the most words with `focus`.

    With lead_first=True the article's opening (summary) paragraph comes first.
    """
    paragraphs = [
        p.strip() for p in text.split("\n")
        if len(p.strip()) > 80 and not p.strip().startswith("==")
    ]
    if not paragraphs:
        return ""

    focus_words = _words(focus)
    ranked = sorted(paragraphs, key=lambda p: len(focus_words & _words(p)), reverse=True)
    if lead_first:
        ranked = [paragraphs[0]] + [p for p in ranked if p is not paragraphs[0]]

    excerpt = ""
    for paragraph in ranked:
        if len(excerpt) + len(paragraph) > max_chars:
            break
        excerpt += paragraph + " "
    if not excerpt:  # best paragraph alone is too long: cut it at a sentence end
        cut = ranked[0][:max_chars]
        excerpt = cut[: cut.rfind(". ") + 1] or cut
    return excerpt.strip()


def collect_sources(topic: str, key_areas: list[str], focus_text: str = "",
                    max_sources: int = 6, max_chars: int = 1100) -> list[dict]:
    """Return up to `max_sources` Wikipedia excerpts for the topic and key areas.

    `focus_text` (e.g. the plan's facts and questions) helps pick the
    paragraphs that contain the specific details the report needs.
    Each source: {"id", "title", "url", "excerpt"}. Network or API errors for a
    single query are skipped, so the result may be shorter (or empty).
    """
    topic_core = " ".join(w for w in re.findall(r"\w+", topic) if w.lower() not in STOPWORDS)
    queries = [(topic_core, topic_core)] + [(f"{area} {topic_core}", area) for area in key_areas]

    sources, used_titles = [], set()
    for index, (query, focus) in enumerate(queries):
        if len(sources) >= max_sources:
            break
        try:
            candidates = []
            if index > 0:
                # First look for an article titled after the key area,
                # e.g. "Attention (machine learning)" for "Attention" + transformers.
                # Keep only titles that really contain a key-area word
                # (redirects can match without it, e.g. "California AI laws").
                candidates = [
                    t for t in search_titles(f'{topic_core} intitle:"{focus}"')
                    if _words(focus) & _words(t)
                ]
            candidates = [
                t for t in candidates or search_titles(query) if t not in used_titles
            ]
            title = candidates[0] if candidates else None
            if title is None:
                continue
            excerpt = best_excerpt(
                get_article_text(title), f"{focus} {topic_core} {focus_text}",
                max_chars=max_chars, lead_first=(index == 0),
            )
        except (requests.RequestException, ValueError) as error:
            status = getattr(getattr(error, "response", None), "status_code", "")
            print(f"[wikipedia] skipped '{query}': {type(error).__name__} {status}")
            continue
        if excerpt:
            used_titles.add(title)
            sources.append({
                "id": len(sources) + 1,
                "title": title,
                "url": "https://en.wikipedia.org/wiki/" + title.replace(" ", "_"),
                "excerpt": excerpt,
            })
    return sources
