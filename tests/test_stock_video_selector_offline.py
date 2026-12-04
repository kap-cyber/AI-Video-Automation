"""Offline tests for M2 stage S1: build_query() in pipelines/stock_video_selector.py.

Pure-function tests: no network (requests is patched to fail), no files, no AI.
Run from the project root:
    python -m tests.test_stock_video_selector_offline
"""

import copy
import sys
from unittest import mock

import requests

from pipelines import stock_video_selector as sel

# A real-shaped shot (from the earthquake storyboard format).
SHOT = {
    "shot_id": "SHOT_001",
    "visual_description": "Natural open terrain trembles with fresh fissures splitting the dry soil.",
    "key_concept": "Ground vibration and surface upheaval during an earthquake",
    "must_show": ["fissured cracked ground surface", "dislodged tumbling stones and soil particles"],
    "must_avoid": ["subterranean cross-section", "text labels"],
    "estimated_duration_seconds": 3.7,
}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    no_net = mock.Mock(side_effect=AssertionError("network call attempted"))
    with mock.patch.object(requests, "get", no_net), mock.patch.object(requests.Session, "request", no_net):
        # ---------------- Source priority ----------------
        d = sel.query_details(SHOT)
        check("priority 1: must_show[0] is used when it has meaningful words",
              d == {"query": "fissured cracked ground surface", "source": "must_show", "words": 4}, d)
        s = {**SHOT, "must_show": []}
        d = sel.query_details(s)
        check("priority 2: key_concept when must_show is empty",
              d["source"] == "key_concept" and d["query"] == "ground vibration upheaval earthquake", d)
        s = {**SHOT, "must_show": None, "key_concept": ""}
        d = sel.query_details(s)
        check("priority 3: visual_description when must_show and key_concept are unusable",
              d["source"] == "visual_description" and d["query"] == "terrain trembles splitting soil", d)
        s = {**SHOT, "must_show": ["the view of a scene", "lava flow"]}
        d = sel.query_details(s)
        check("must_show[0] that is all filler falls through to key_concept (not must_show[1])",
              d["source"] == "key_concept", d)
        s = {**SHOT, "must_show": ["volcano"]}
        d = sel.query_details(s)
        check("a 1-word must_show[0] yields to a later source that has 2+ words",
              d["source"] == "key_concept" and d["words"] >= 2, d)
        d = sel.query_details({"must_show": ["volcano"], "key_concept": "the", "visual_description": "a view"})
        check("if no source has 2 words, the first source with any meaningful word is used",
              d == {"query": "volcano", "source": "must_show", "words": 1}, d)
        d = sel.query_details({"must_show": "erupting volcano crater"})
        check("must_show given as a single string is accepted", d["query"] == "erupting volcano crater", d)

        # ---------------- Filler removal and length in words ----------------
        q = sel.build_query({"must_show": ["A close-up view of the erupting volcano with lava in the background"]})
        check("filler and camera words removed; subject and context kept",
              q == "erupting volcano lava", q)
        q = sel.build_query({"must_show": ["Ocean, ocean WAVES; waves crashing!! on 3 rocks"]})
        check("lower-cased, punctuation breaks phrases, repeated words removed",
              q == "ocean waves", q)
        q = sel.build_query({"must_show": ["dislodged tumbling stones and soil particles"]})
        check("groups joined by 'and' share the 4 words (last words first)", q == "tumbling stones soil particles", q)
        q = sel.build_query({"must_show": ["massive dark grey thunderstorm cloud formation"]})
        check("a phrase over 4 words keeps its LAST 4 (main noun kept)", q == "grey thunderstorm cloud formation", q)
        q = sel.build_query({"must_show": ["two adjacent tectonic crustal slabs"]})
        check("number words are filler; the main noun survives", q == "adjacent tectonic crustal slabs", q)
        q = sel.build_query({"must_show": ["lava, flowing into the sea at night"]})
        check("a 1-word first clause is extended by the next clause", q == "lava flowing sea night", q)
        q = sel.build_query({"must_show": ["3 storm 4 cloud"]})
        check("digits are dropped", q == "storm cloud", q)

        # ---------------- Context kept after prepositions (review examples) ----------------
        context_cases = [
            ("sun glint on water", "sun glint water"),
            ("interlocking jagged rock teeth along a fault line", "rock teeth fault line"),
            ("cluster of thunderheads", "thunderstorm clouds"),
            ("surface layer with buildings and vegetation", "surface layer buildings vegetation"),
            ("fish swimming under the ice", "fish swimming ice"),
            ("smoke rising in the night sky", "smoke rising night sky"),
            ("boats along the river bank", "boats river bank"),
            ("deep underground fault rupture point", "underground fault rupture point"),
            ("pebble impact splash at center", "pebble impact splash"),
            ("a group of elephants near a waterhole", "elephants waterhole"),
            ("towering cumulonimbus over the plains", "towering storm clouds plains"),
            ("ground-level view of cracked earth's crust", "ground cracked earth crust"),
        ]
        for text, expected in context_cases:
            q = sel.build_query({"must_show": [text]})
            check(f"context: '{text}' -> '{expected}'", q == expected, q)
        q = sel.build_query({"must_show": ["Sun glint ON water."]})
        check("context rule is case- and punctuation-insensitive at the ends", q == "sun glint water", q)
        q = sel.build_query({"must_show": ["waves on rocks, birds in the sky"]})
        check("a comma ends the phrase when the first clause already has 2+ words", q == "waves rocks", q)
        q = sel.build_query({"must_show": ["clusters of stars", "x"]})
        check("collective word dropped only before 'of'", q == "stars", q)
        q = sel.build_query({"must_show": ["star cluster in space"]})
        check("collective word kept when not followed by 'of'", q == "star cluster space", q)
        q = sel.build_query({"must_show": ["the thunderheadsx forming"]})
        check("technical-term swap matches whole words only", q == "thunderheadsx forming", q)
        check("every automatic query has at most 4 words",
              all(len((sel.build_query({"must_show": [t]}) or "").split()) <= 4 for t, _ in context_cases))
        q = sel.build_query({"must_show": ["x y z storm cloud"]})
        check("1-letter tokens ignored", q == "storm cloud", q)
        words = [sel.meaningful_words(t) for t in ("the of and with", "showing a wide angle view", "")]
        check("text made only of filler gives no words", words == [[], [], []], words)

        # ---------------- Override ----------------
        d = sel.query_details(SHOT, override="  Tectonic   Plates  ")
        check("override wins over every field, kept as written (spacing tidied, case kept)",
              d == {"query": "Tectonic Plates", "source": "override", "words": 2}, d)
        d = sel.query_details(SHOT, override="the view of a volcano")
        check("override is not filler-stripped (the user's exact words are respected)",
              d["query"] == "the view of a volcano", d)
        d = sel.query_details(SHOT, override="   ")
        check("blank override falls back to automatic generation", d["source"] == "must_show", d)
        d = sel.query_details(None, override="lightning storm")
        check("override works even when the shot itself is malformed", d["query"] == "lightning storm", d)
        try:
            sel.query_details(SHOT, override=123)
            err = None
        except sel.InvalidQueryError as e:
            err = e
        check("non-string override raises InvalidQueryError (not silently ignored)",
              isinstance(err, sel.InvalidQueryError), err)

        # ---------------- Empty, missing, malformed, non-string ----------------
        empties = [{}, {"must_show": [], "key_concept": "", "visual_description": "   "},
                   {"must_show": [""], "key_concept": None}, {"shot_id": "SHOT_009"}]
        out = [sel.query_details(s) for s in empties]
        check("empty or missing fields -> query None, source None (no exception)",
              all(o == {"query": None, "source": None, "words": 0} for o in out), out)
        malformed = [None, "SHOT_001", 42, ["must_show"], ("a",), 3.5, True]
        out = [sel.build_query(m) for m in malformed]
        check("malformed shot (None, str, int, list, tuple, float, bool) -> None", out == [None] * len(malformed), out)
        weird = {"must_show": [123, "lava flow"], "key_concept": {"text": "x"}, "visual_description": ["a", "b"]}
        d = sel.query_details(weird)
        check("non-string must_show[0] / dict / list values are skipped safely",
              d == {"query": None, "source": None, "words": 0}, d)
        weird2 = {"must_show": {"0": "lava"}, "key_concept": 7.5, "visual_description": "glowing lava river flows"}
        d = sel.query_details(weird2)
        check("non-string fields skipped, next string field used", d["source"] == "visual_description"
              and d["query"] == "glowing lava river flows", d)
        d = sel.query_details({"must_show": ["भूकंप से धरती फटती है"], "key_concept": "earthquake damage"})
        check("non-English text gives no words and falls back (queries stay English)",
              d == {"query": "earthquake damage", "source": "key_concept", "words": 2}, d)

        # ---------------- Character limit ----------------
        long_words = {"must_show": [" ".join(["a" * 40 + c for c in "bcde"])]}
        q = sel.build_query(long_words)
        check("automatic query never exceeds 100 characters (words dropped from the end)",
              q is not None and len(q) <= 100 and q == " ".join(["a" * 40 + "b", "a" * 40 + "c"]), (len(q or ""), q))
        q = sel.build_query({"must_show": ["z" * 250]})
        check("a single word over 100 characters is cut to 100", q == "z" * 100)
        long_override = " ".join(["word%02d" % i for i in range(30)])
        q = sel.build_query(SHOT, override=long_override)
        check("override cut to 100 characters at a word boundary",
              len(q) <= 100 and long_override.startswith(q) and not q.endswith(" ")
              and long_override[len(q)] == " ", (len(q), q))
        q = sel.build_query(SHOT, override="y" * 150)
        check("override with no spaces is hard-cut to 100", q == "y" * 100)
        check("limit matches M1/Pixabay (100 characters)", sel.MAX_QUERY_CHARS == 100)

        # ---------------- Determinism and purity ----------------
        before = copy.deepcopy(SHOT)
        runs = {sel.build_query(SHOT) for _ in range(50)}
        check("deterministic: 50 calls give the identical query", runs == {"fissured cracked ground surface"}, runs)
        check("the shot dict is not modified", SHOT == before)
        reordered = dict(reversed(list(SHOT.items())))
        check("dict key order does not change the result", sel.build_query(reordered) == sel.build_query(SHOT))
        check("no network call was attempted", no_net.call_count == 0)
    src = open(sel.__file__, encoding="utf-8").read()
    check("module has no direct network/AI imports (requests, genai, urllib); M1 is the only search path",
          not any(m in src for m in ("import requests", "genai", "urllib")))
    check("no download stage yet (S4+): no download functions in the selector",
          not any(hasattr(sel, n) for n in ("score", "hard_filter", "download_clip", "download_selection")))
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
