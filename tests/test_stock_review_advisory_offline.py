"""Offline tests for M4-B: pipelines/stock_review_advisory.py.

Part 1 uses the five existing M3-E selection jobs and the M3-E trial run read-only
(jobs, run folders, library and search cache are hashed before and after). Part 2 builds
synthetic projects in a temporary folder (copies of the trial storyboard and sync
manifest, edited candidates and library) for the duration and binding edge cases.
Network access, Pixabay search, downloads and M2 writers all fail the test.
Run from the project root:
    python -m tests.test_stock_review_advisory_offline
"""

import copy
import hashlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_review_advisory as adv
from pipelines import stock_video_downloader as dl
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_search as m1
from pipelines import stock_video_selector as sel

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
TRIAL = "run-20261202-210519-m3e-trial"             # M3-E trial copy (has sync_manifest.json)
ORIGINAL = "run-20261202-210519"                    # the earthquake run the trial was copied from
BASELINE = "run-20261204-172815"                    # end-to-end baseline (must stay untouched)
JOBS = {"113931": "SHOT_007", "114012": "SHOT_008", "114153": "SHOT_006", "115109": "SHOT_006",
        "115239": "SHOT_001"}
LIBRARY = ROOT / "assets" / "stock_videos"
CACHE = ROOT / "cache" / "stock_video_search"


def job(j: str) -> str:
    return f"output/stock-selection-20261204-{j}"


def tree(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()} if folder.exists() else {}


# ---------------- synthetic project (temporary folder) ----------------

def make_project(tmp: Path, shots: dict, *, approvals=None, library_probe=None) -> dict:
    """Temp project with output/run-syn (trial storyboard + sync copies) and a job with the
    given {shot_id: [video overrides...]} candidates. Returns paths."""
    run = tmp / "output" / "run-syn"
    run.mkdir(parents=True)
    for name in ("06_storyboard.json", "sync_manifest.json"):
        shutil.copyfile(OUTPUT / TRIAL / name, run / name)
    board = {s["shot_id"]: s for s in json.loads((run / "06_storyboard.json").read_text(encoding="utf-8"))["shots"]}
    template = json.loads((ROOT / job("114153") / "candidates.json").read_text(encoding="utf-8"))
    cand_t = template["shots"][0]["candidates"][0]
    jdir = tmp / "output" / "stock-selection-syn"
    jdir.mkdir(parents=True)
    doc = copy.deepcopy(template)
    doc.update(job_id=jdir.name, storyboard="output/run-syn/06_storyboard.json")
    doc["shots"] = []
    for i, (sid, videos) in enumerate(shots.items()):
        entry = copy.deepcopy(template["shots"][0])
        entry.update(index=i, shot_id=sid, shot=sel._shot_snapshot(board[sid]), rejected=[],
                     status="ranked" if videos else "no_suitable_clip",
                     reason=None if videos else "no candidate passed the filters and relevance threshold")
        entry["candidates"] = []
        for rank, over in enumerate(videos, 1):
            c = copy.deepcopy(cand_t)
            c.update(rank=rank, id=over.get("id", 900000 + rank), risk_tags=over.get("risk_tags", []))
            c["video"].update(id=c["id"], **{k: v for k, v in over.items() if k not in ("id", "risk_tags")})
            entry["candidates"].append(c)
        doc["shots"].append(entry)
    (jdir / "candidates.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    if approvals is not None:
        ap = rv.new_approvals(jdir, doc)
        ap["decisions"] = [{"shot_id": s, "candidate_id": cid, "decision": d, "decided_at": "2026-12-04T12:00:00+00:00"}
                           for s, cid, d in approvals]
        (jdir / "approvals.json").write_text(json.dumps(ap, indent=2), encoding="utf-8")
    libdir = tmp / "assets" / "stock_videos"
    libdir.mkdir(parents=True)
    ldoc = json.loads((LIBRARY / "library.json").read_text(encoding="utf-8"))
    if library_probe is not None:
        ldoc["videos"]["pixabay:269147:1280x720"]["probe"]["duration_seconds"] = library_probe
    (libdir / "library.json").write_text(json.dumps(ldoc, indent=2), encoding="utf-8")
    return {"root": tmp, "run": run, "job": jdir, "library": libdir}


def run_syn(p, **kw):
    return adv.advise(p["run"], p["job"], project_root=p["root"], **kw)


def refusal(fn) -> list[str]:
    try:
        fn()
    except adv.AdvisoryError as exc:
        return exc.problems
    return []


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    watched = {f"job {j}": OUTPUT / f"stock-selection-20261204-{j}" for j in JOBS}
    watched.update({"trial run": OUTPUT / TRIAL, "original run": OUTPUT / ORIGINAL, "baseline run": OUTPUT / BASELINE,
                    "library": LIBRARY, "search cache": CACHE})
    before = {k: tree(v) for k, v in watched.items()}
    top_before = sorted(p.name for p in OUTPUT.iterdir())

    blocked = mock.Mock(side_effect=AssertionError("forbidden call"))
    with mock.patch.object(requests.Session, "request", blocked), \
            mock.patch.object(socket.socket, "connect", blocked), \
            mock.patch.object(m1, "search_videos", blocked), \
            mock.patch.object(dl, "download_clip", blocked), \
            mock.patch.object(rv, "download_approved", blocked), \
            mock.patch.object(rv, "_write_json", blocked), \
            mock.patch.object(rv, "write_review", blocked), \
            mock.patch.object(rv, "decide", blocked), \
            mock.patch.object(lib, "save_library", blocked), \
            mock.patch.object(sel, "_write_json", blocked):

        # ================= Part 1: existing M3-E jobs (read-only) =================
        docs = {j: adv.advise(OUTPUT / TRIAL, job(j)) for j in JOBS}
        check("advice produced for all five M3-E jobs",
              all(d["shots"] and d["shots"][0]["shot_id"] == JOBS[j] for j, d in docs.items()))
        check("advice is deterministic", adv.advise(OUTPUT / TRIAL, job("114153")) == docs["114153"])
        check("advice is marked advisory-only and versioned",
              all(d["advisory_only"] and d["schema"] == adv.SCHEMA and d["advisor_version"] == "m4b-1"
                  for d in docs.values()))

        s6 = docs["114153"]["shots"][0]
        t = s6["timing"]
        check("SHOT_006: measured 8.07 s + 0.5 s crossfade overlap = 258 frames / 8.6 s",
              (t["measured_seconds"], t["transition"], t["overlap_seconds"], t["required_frames"],
               t["required_seconds"]) == (8.07, "crossfade", 0.5, 258, 8.6), t)
        check("SHOT_006: storyboard estimate and M2 minimum shown beside the measured need",
              t["estimated_seconds"] == 8.8 and t["m2_minimum_seconds"] == 9.8, t)
        check("checklist shows must_show / must_avoid / key concept / visual description from the job",
              s6["checklist"]["must_avoid"] == ["subterranean rocks", "fish or plants", "text"]
              and len(s6["checklist"]["must_show"]) == 3 and s6["checklist"]["key_concept"]
              and s6["checklist"]["visual_description"], s6["checklist"])
        by_id = {c["id"]: c for c in s6["candidates"]}
        check("job 114153: ranks, scores and M2 order kept", [c["id"] for c in s6["candidates"]] == [269147, 293242, 301821]
              and [c["rank"] for c in s6["candidates"]] == [1, 2, 3] and by_id[269147]["score"] == 92.45)
        c269 = by_id[269147]
        check("269147: approval decision read from approvals.json", c269["decision"] == "approved"
              and by_id[301821]["decision"] is None)
        check("269147: exact probed length from the library (19.267 s), trimmed, ok",
              c269["in_library"] and c269["duration"]["source"] == "library_probe"
              and c269["duration"]["clip_seconds"] == 19.267 and c269["duration"]["policy"] == "trim"
              and c269["duration"]["level"] == "ok", c269["duration"])
        check("293242: not in library -> Pixabay-reported 20 s", by_id[293242]["duration"]["source"] == "pixabay_reported"
              and by_id[293242]["duration"]["clip_seconds"] == 20.0 and not by_id[293242]["in_library"])
        f301 = by_id[301821]["must_avoid"]["findings"]
        check("301821: reeds / moss / forest flagged as related to 'fish or plants'",
              any(f["kind"] == "related" and f["must_avoid"] == "fish or plants"
                  and {"reeds", "moss", "forest"} <= set(f["tags"]) for f in f301), f301)
        f269 = c269["must_avoid"]["findings"]
        check("269147: 'rock' tag gives a partial warning for 'subterranean rocks'",
              any(f["kind"] == "partial" and f["must_avoid"] == "subterranean rocks" and f["tags"] == ["rock"]
                  for f in f269), f269)
        check("269147: no vegetation found in its tags (known limit: foliage seen only in the preview)",
              not any(f["must_avoid"] == "fish or plants" for f in f269), f269)
        check("every candidate carries the 'tags are not visual proof' note",
              all("not visual proof" in c["must_avoid"]["note"] for d in docs.values()
                  for s in d["shots"] for c in s["candidates"]))
        check("page and thumbnail URLs are sanitised pixabay links",
              all((c["page_url"] or "").startswith("https://pixabay.com/") and "?" not in (c["page_url"] or "")
                  and (c["thumbnail_url"] is None or "?" not in c["thumbnail_url"])
                  for d in docs.values() for s in d["shots"] for c in s["candidates"]))
        check("review.html pointer given", docs["114153"]["review_html"] == job("114153") + "/review.html")

        s8 = docs["114012"]["shots"][0]
        check("SHOT_008 is the last shot: no transition overlap",
              s8["timing"]["last_shot"] and s8["timing"]["overlap_seconds"] == 0.0
              and s8["timing"]["required_frames"] == 183, s8["timing"])
        c8 = {c["id"]: c for c in s8["candidates"]}
        check("973: 7 s reported vs 6.1 s needed -> borderline warning",
              c8[973]["duration"]["level"] == "warning" and "borderline" in c8[973]["duration"]["message"],
              c8[973]["duration"])
        check("974: already in library (14.165 s), ok", c8[974]["in_library"] and c8[974]["duration"]["level"] == "ok")
        check("job 114012: nothing approved", docs["114012"]["summary"]["approved"] == 0)
        s6b = docs["115109"]["shots"][0]
        check("job 115109: three Pixabay-reported candidates, all long enough",
              len(s6b["candidates"]) == 3 and all(c["duration"]["policy"] == "trim" for c in s6b["candidates"]))
        for j in ("113931", "115239"):
            s = docs[j]["shots"][0]
            check(f"job {j}: no candidates -> status and reason shown, shot keeps its AI image",
                  s["status"] == "no_suitable_clip" and s["candidates"] == [] and s["level"] == "ok"
                  and "keeps its AI image" in adv.format_advice(docs[j]))
        s7 = docs["113931"]["shots"][0]["timing"]
        check("SHOT_007 is a cut: no overlap", s7["transition"] == "cut" and s7["overlap_seconds"] == 0.0)

        text = adv.format_advice(docs["114153"])
        check("console text lists every must_show and must_avoid item as a checklist",
              all(f"[ ] {x}" in text for x in s6["checklist"]["must_show"] + s6["checklist"]["must_avoid"]))
        check("console text shows decision, library status, required time and advisory notice",
              "[APPROVED]" in text and "already in library" in text and "needs 8.600 s" in text
              and "Advisory only" in text and "not visual proof" in text.replace("\n", " "))
        check("console text contains no API key parameter or query string",
              "key=" not in text and "?" not in "".join(l for l in text.splitlines() if "http" in l))

        p = refusal(lambda: adv.advise(OUTPUT / ORIGINAL, job("114153")))
        check("job made from the trial storyboard is refused for the original run",
              any("candidates.json was made for storyboard" in x for x in p), p)
        p = refusal(lambda: adv.advise(OUTPUT / TRIAL, OUTPUT / TRIAL))
        check("a run folder is refused as a job", p != [], p)
        p = refusal(lambda: adv.advise(job("114153"), job("114153")))
        check("a job folder is refused as a run", p != [], p)

        # ================= Part 2: synthetic projects =================
        with tempfile.TemporaryDirectory() as td:
            def project(name, shots, **kw):
                return make_project(Path(td) / name, shots, **kw)

            durations = {"SHOT_006": [{"duration_seconds": 20}, {"duration_seconds": 9},
                                      {"duration_seconds": 8.6}, {"duration_seconds": 8},
                                      {"duration_seconds": 7}, {"duration_seconds": None}],
                         "SHOT_007": [{"duration_seconds": 7}], "SHOT_008": [{"duration_seconds": 6}]}
            p1 = project("dur", durations)
            d = run_syn(p1)
            c = {s["shot_id"]: s["candidates"] for s in d["shots"]}
            got = [(x["duration"]["policy"], x["duration"]["level"]) for x in c["SHOT_006"]]
            check("20 s -> trim ok", got[0] == ("trim", "ok"), got)
            check("9 s (0.4 s spare, reported) -> trim, borderline warning", got[1] == ("trim", "warning")
                  and "borderline" in c["SHOT_006"][1]["duration"]["message"], got)
            check("exactly 8.6 s reported -> borderline warning", got[2] == ("trim", "warning"), got)
            check("8 s -> hold last frame 0.6 s, warning that it may fall back",
                  got[3] == ("hold_last_frame", "warning") and c["SHOT_006"][3]["duration"]["hold_seconds"] == 0.6
                  and "could fall back" in c["SHOT_006"][3]["duration"]["message"], c["SHOT_006"][3]["duration"])
            check("7 s -> too short (1.6 s), problem, AI image fallback",
                  got[4] == ("too_short", "problem") and "AI image" in c["SHOT_006"][4]["duration"]["message"]
                  and c["SHOT_006"][4]["duration"]["hold_seconds"] == 0.0, c["SHOT_006"][4]["duration"])
            check("missing duration -> warning, unknown", got[5] == (None, "warning"), got)
            sync = json.loads((p1["run"] / "sync_manifest.json").read_text(encoding="utf-8"))
            frames = {s["shot_id"]: s for s in d["shots"]}
            check("cut shot SHOT_007 needs only its own window (7.3 s), so 7 s is a 0.3 s hold",
                  frames["SHOT_007"]["timing"]["required_seconds"] == 7.3
                  and c["SHOT_007"][0]["duration"]["policy"] == "hold_last_frame", frames["SHOT_007"]["timing"])
            check("last shot SHOT_008 needs 6.1 s; 6 s holds 0.1 s",
                  frames["SHOT_008"]["timing"]["last_shot"] and c["SHOT_008"][0]["duration"]["hold_seconds"] == 0.1)
            check("shot level is the worst candidate level", frames["SHOT_006"]["level"] == "problem"
                  and d["summary"]["problem"] == 1)
            check("synthetic SHOT_007 sync duration is the measured one",
                  frames["SHOT_007"]["timing"]["measured_seconds"] == sync["shots"][6]["duration_seconds"])

            p2 = project("lib", {"SHOT_006": [{"id": 269147, "duration_seconds": 30}]}, library_probe=8.65)
            x = run_syn(p2, library_dir=p2["library"])["shots"][0]["candidates"][0]["duration"]
            check("library probe 8.65 s overrides Pixabay's 30 s; exact, so 0.05 s spare is ok (no borderline)",
                  x["source"] == "library_probe" and x["clip_seconds"] == 8.65 and x["level"] == "ok", x)
            p3 = project("lib2", {"SHOT_006": [{"id": 269147}]}, library_probe=8.0)
            x = run_syn(p3, library_dir=p3["library"])["shots"][0]["candidates"][0]["duration"]
            check("library probe 8.0 s -> hold 0.6 s without the 'may differ' caveat",
                  x["policy"] == "hold_last_frame" and "could fall back" not in x["message"], x)
            p4 = project("lib3", {"SHOT_006": [{"id": 269147, "duration_seconds": 20}]})
            (p4["library"] / "library.json").write_text("{broken", encoding="utf-8")
            dd = run_syn(p4, library_dir=p4["library"])
            x = dd["shots"][0]["candidates"][0]["duration"]
            check("unreadable library -> note, Pixabay-reported length used, nothing repaired",
                  x["source"] == "pixabay_reported" and dd["notes"] and "cannot be read" in dd["notes"][0]
                  and (p4["library"] / "library.json").read_text(encoding="utf-8") == "{broken", dd["notes"])

            p5 = project("appr", {"SHOT_006": [{"duration_seconds": 20}, {"duration_seconds": 20}]},
                         approvals=[("SHOT_006", 900001, "rejected"), ("SHOT_006", 900002, "approved")])
            d5 = run_syn(p5)
            check("approved / rejected decisions shown", [c["decision"] for c in d5["shots"][0]["candidates"]]
                  == ["rejected", "approved"] and d5["summary"]["approved"] == 1)
            p6 = project("noap", {"SHOT_006": [{"duration_seconds": 20}]})
            run_syn(p6)
            check("no approvals.json -> none created", not (p6["job"] / "approvals.json").exists())

            # ----- binding refusals -----
            p7 = project("story", {"SHOT_006": [{"duration_seconds": 20}]})
            cj = json.loads((p7["job"] / "candidates.json").read_text(encoding="utf-8"))
            cj["storyboard"] = "output/run-other/06_storyboard.json"
            (p7["job"] / "candidates.json").write_text(json.dumps(cj), encoding="utf-8")
            check("job made for another storyboard is refused",
                  any("was made for storyboard" in x for x in refusal(lambda: run_syn(p7))))
            p8 = project("snap", {"SHOT_006": [{"duration_seconds": 20}]})
            cj = json.loads((p8["job"] / "candidates.json").read_text(encoding="utf-8"))
            cj["shots"][0]["shot"]["must_avoid"] = ["something else"]
            (p8["job"] / "candidates.json").write_text(json.dumps(cj), encoding="utf-8")
            check("shot changed since the selection is refused",
                  any("SHOT_006 changed in the storyboard" in x for x in refusal(lambda: run_syn(p8))))
            p9 = project("unknown", {"SHOT_006": [{"duration_seconds": 20}]})
            cj = json.loads((p9["job"] / "candidates.json").read_text(encoding="utf-8"))
            cj["shots"][0]["shot_id"] = "SHOT_099"
            (p9["job"] / "candidates.json").write_text(json.dumps(cj), encoding="utf-8")
            check("job shot missing from the storyboard is refused",
                  any("SHOT_099 is in the selection job" in x for x in refusal(lambda: run_syn(p9))))
            p10 = project("nosync", {"SHOT_006": [{"duration_seconds": 20}]})
            (p10["run"] / "sync_manifest.json").unlink()
            pr = refusal(lambda: run_syn(p10))
            check("missing sync_manifest.json is refused (measured durations required)",
                  any("sync_manifest.json" in x and "missing" in x for x in pr), pr)
            p11 = project("hash", {"SHOT_006": [{"duration_seconds": 20}]})
            sm = json.loads((p11["run"] / "sync_manifest.json").read_text(encoding="utf-8"))
            sm["storyboard_hash"] = "0" * 16
            (p11["run"] / "sync_manifest.json").write_text(json.dumps(sm), encoding="utf-8")
            check("sync manifest for another storyboard is refused",
                  any("storyboard_hash mismatch" in x for x in refusal(lambda: run_syn(p11))))
            p12 = project("badsync", {"SHOT_006": [{"duration_seconds": 20}]})
            sm = json.loads((p12["run"] / "sync_manifest.json").read_text(encoding="utf-8"))
            sm["shots"][2]["start_time_seconds"] += 1
            (p12["run"] / "sync_manifest.json").write_text(json.dumps(sm), encoding="utf-8")
            check("inconsistent sync manifest is refused",
                  any("sync_manifest.json: SHOT_003" in x for x in refusal(lambda: run_syn(p12))))
            p13 = project("badappr", {"SHOT_006": [{"duration_seconds": 20}]}, approvals=[])
            (p13["job"] / "approvals.json").write_text("{bad", encoding="utf-8")
            check("unreadable approvals.json is refused (M2's own check), not repaired",
                  any("approvals.json" in x for x in refusal(lambda: run_syn(p13)))
                  and (p13["job"] / "approvals.json").read_text(encoding="utf-8") == "{bad")
            p14 = project("all", {"SHOT_006": [{"duration_seconds": 20}]})
            cj = json.loads((p14["job"] / "candidates.json").read_text(encoding="utf-8"))
            cj["storyboard"] = "output/run-other/06_storyboard.json"
            cj["shots"][0]["shot"]["key_concept"] = "changed"
            (p14["job"] / "candidates.json").write_text(json.dumps(cj), encoding="utf-8")
            check("every binding problem is listed together", len(refusal(lambda: run_syn(p14))) == 2)
            snap = {k: tree(Path(td) / k) for k in ("dur", "lib", "appr", "story")}
            run_syn(p1), run_syn(p5)
            check("synthetic projects unchanged by advising", snap == {k: tree(Path(td) / k) for k in snap})

        # ================= must_avoid unit cases =================
        shot = {"must_avoid": ["fish or plants", "text labels", "crowds of people"]}
        a = adv.avoid_advice({"tags": ["fish", "plants", "pond"]}, shot)
        check("all words of a phrase in the tags -> exact match, problem (same rule as M2)",
              a["level"] == "problem" and a["findings"][0]["kind"] == "exact"
              and sel.avoid_matches({"tags": ["fish", "plants", "pond"]}, shot) == ["fish or plants"], a)
        a = adv.avoid_advice({"tags": ["fish", "pond"]}, shot)
        check("one word of a phrase -> partial warning", a["level"] == "warning"
              and a["findings"][0]["kind"] == "partial" and a["findings"][0]["tags"] == ["fish"], a)
        a = adv.avoid_advice({"tags": ["pond", "leaves", "Trees"]}, shot)
        check("stemmed related terms (leaves, Trees) -> related warning",
              any(f["kind"] == "related" and set(f["tags"]) == {"leaves", "Trees"} for f in a["findings"]), a)
        a = adv.avoid_advice({"tags": ["logo", "watermark"]}, shot)
        check("text group: logo / watermark related to 'text labels'",
              any(f["must_avoid"] == "text labels" and f["kind"] == "related" for f in a["findings"]), a)
        a = adv.avoid_advice({"tags": ["man", "street"]}, shot)
        check("people group: 'man' related to 'crowds of people'",
              any(f["must_avoid"] == "crowds of people" and f["tags"] == ["man"] for f in a["findings"]), a)
        a = adv.avoid_advice({"tags": ["water", "ripple"]}, shot, ["person"])
        check("M2 risk tags -> warning", a["level"] == "warning" and a["findings"][-1]["kind"] == "risk_tags", a)
        a = adv.avoid_advice({"tags": ["water", "ripple", "surface"]}, shot)
        check("no conflicting tag -> ok, note still present", a["level"] == "ok" and a["findings"] == []
              and "not visual proof" in a["note"], a)
        check("string must_avoid, missing tags and junk handled",
              adv.avoid_advice({"tags": ["fish"]}, {"must_avoid": "fish"})["level"] == "problem"
              and adv.avoid_advice({"tags": None}, shot)["level"] == "ok"
              and adv.avoid_advice({"tags": ["fish", 3]}, {"must_avoid": [None, "fish"]})["level"] == "problem")
        check("a related term already counted as partial is not repeated",
              not any(f["kind"] == "related" and "plants" in f["tags"]
                      for f in adv.avoid_advice({"tags": ["plants"]}, {"must_avoid": ["fish or plants"]})["findings"]))
        check("advice never changes M2's candidate order or score", [c["score"] for c in s6["candidates"]]
              == [92.45, 91.46, 91.34])

    check("network, search, download and M2 writers never called", blocked.call_count == 0, blocked.call_args_list)
    after = {k: tree(v) for k, v in watched.items()}
    for k in watched:
        check(f"{k} unchanged (SHA-256 of every file)", before[k] == after[k] and (before[k] or k == "search cache"))
    check("no new folders or files in output/", sorted(p.name for p in OUTPUT.iterdir()) == top_before)

    # ---------------- isolation ----------------
    # The Gemini/Groq SDKs are imported transitively (M3-B and P9 import the image and
    # audio pipelines, as in M4-A), so the check is that no client is built and no socket opens.
    code = ("import json, socket\ncalls = []\n"
            "def stop(name):\n    def f(*a, **k):\n        calls.append(name)\n        raise RuntimeError(name)\n    return f\n"
            "socket.socket.connect = stop('socket')\n"
            "from google import genai\ngenai.Client.__init__ = stop('gemini client')\n"
            "import groq\ngroq.Groq.__init__ = stop('groq client')\n"
            "from pipelines import stock_review_advisory as a\n"
            f"a.format_advice(a.advise(r'{OUTPUT / TRIAL}', r'{OUTPUT / 'stock-selection-20261204-114153'}'))\n"
            "print(json.dumps(calls))\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    made = json.loads(out.stdout.strip().splitlines()[-1]) if out.returncode == 0 else out.stderr[-300:]
    check("advising builds no Gemini or Groq client and opens no socket", made == [], made)
    diff = subprocess.run(["git", "diff", "--stat", "HEAD", "--", "pipelines/stock_video_search.py",
                           "pipelines/stock_video_selector.py", "pipelines/stock_video_review.py",
                           "pipelines/stock_video_downloader.py", "pipelines/stock_video_library.py",
                           "tools/stock_videos.py", "schemas/", "prompts/"],
                          cwd=ROOT, capture_output=True, text=True).stdout.strip()
    check("M1/M2 code, schemas and prompts unchanged (git diff)", diff == "", diff)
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
