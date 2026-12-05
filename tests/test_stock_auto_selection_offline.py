"""Offline tests for M4-C: pipelines/stock_auto_selection.py (automatic stock selection).

Fixtures: a temporary project with copies of the baseline rainbow run's storyboard,
requirements and sync manifest (photographic; M4-A selects SHOT_001/005/008), a fake M1
search, synthetic FFmpeg clips served by a fake HTTP GET, and a temporary library and
registry. The saved M3-E jobs are evaluated read-only. Network sockets fail the test;
existing runs, jobs, library, cache and the real registry are hashed before and after.
Run from the project root:
    python -m tests.test_stock_auto_selection_offline
"""

import copy
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_auto_selection as a
from pipelines import stock_video_downloader as dl
from pipelines import stock_video_library as lib
from pipelines import stock_video_review as rv
from pipelines import stock_video_search as m1
from pipelines import stock_video_selector as sel
from tests.test_stock_video_integration_offline import make_clip
from tests.test_stock_video_review_offline import RouteGet
from tests.test_stock_video_selection_job_offline import FakeSearch, hit

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
BASELINE = OUTPUT / "run-20261204-172815"
TRIAL = "output/run-20261202-210519-m3e-trial"
NOW = datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone.utc)
KEY = "TEST-PIXABAY-KEY-9f8e7d"

RAIN = "rainbow, arc, vibrant, curved, sky, rain, clouds, receding, post, warm, sunlight, breaking"
SPRAY = "water, spray, droplets, fine, sunlight, rainbow, color, arcs, mist, bright, backlighting"
FULL = "rainbow, complete, semicircular, arc, grand, red, outer, edge, violet, inner, horizon, sun, observer, silhouette, hill"


def tree(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()} if folder.exists() else {}


def set_duration(sync: dict, shot_id: str, seconds: float) -> dict:
    """Change one measured shot length, keeping P9's consistency rules."""
    cursor = 0.0
    for s in sync["shots"]:
        if s["shot_id"] == shot_id:
            s["audio_duration_seconds"] = s["duration_seconds"] = seconds
        s["start_time_seconds"] = round(cursor, 6)
        s["end_time_seconds"] = round(cursor + s["duration_seconds"], 6)
        cursor = s["end_time_seconds"]
    sync["total_duration_seconds"] = round(cursor, 6)
    return sync


def make_project(tmp: Path, *, sync_change=None) -> dict:
    root = tmp / "project"
    run = root / "output" / "run-20261204-140000"
    run.mkdir(parents=True)
    for name in ("01_video_requirements.json", "06_storyboard.json"):
        shutil.copyfile(BASELINE / name, run / name)
    sync = json.loads((BASELINE / "sync_manifest.json").read_text(encoding="utf-8"))
    if sync_change:
        sync_change(sync)
    (run / "sync_manifest.json").write_text(json.dumps(sync, indent=2), encoding="utf-8")
    board = json.loads((run / "06_storyboard.json").read_text(encoding="utf-8"))
    req = json.loads((run / "01_video_requirements.json").read_text(encoding="utf-8"))
    return {"root": root.resolve(), "run": run.resolve(), "board": board, "req": req,
            "shots": {s["shot_id"]: s for s in board["shots"]}}


def queries(p) -> dict:
    return {sid: sel.build_query(p["shots"][sid]) for sid in ("SHOT_001", "SHOT_005", "SHOT_008")}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    real = {"M3-E jobs": [OUTPUT / f"stock-selection-20261204-{j}" for j in ("113931", "114012", "114153", "115109", "115239")],
            "runs": [BASELINE, ROOT / TRIAL], "library": [ROOT / "assets" / "stock_videos"],
            "cache": [ROOT / "cache" / "stock_video_search"], "registry": [ROOT / "assets" / "stock_review"]}
    before = {k: [tree(f) for f in v] for k, v in real.items()}
    top_before = sorted(p.name for p in OUTPUT.iterdir())
    ffmpeg, _ = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("network access attempted"))

    with mock.patch.object(requests.Session, "request", no_net), \
            mock.patch.object(socket.socket, "connect", no_net), \
            mock.patch.dict(os.environ, {m1.ENV_VAR: KEY}), \
            tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # ================= requirement fingerprint (U7) =================
        base = {"must_show": ["Vibrant curved rainbow arc", "post-rain sky with receding rain clouds"],
                "must_avoid": ["dry desert environment"], "key_concept": "Rainbows appear after rain",
                "visual_description": "A rainbow over a wet meadow.", "estimated_duration_seconds": 4.6}
        fp = a.requirement_fingerprint(a.requirement_terms(base))
        variants = {
            "case and punctuation": dict(base, must_show=["VIBRANT, curved rainbow arc!", "Post-rain sky; with receding rain clouds"]),
            "item order": dict(base, must_show=list(reversed(base["must_show"]))),
            "plural / tense endings": dict(base, must_show=["vibrant curved rainbows arcs", "post-rain skies with receded rain cloud"]),
            "articles and stop words": dict(base, visual_description="The rainbow over the wet meadow"),
            "duration estimate only": dict(base, estimated_duration_seconds=9.9),
            "unicode width (NFKC)": dict(base, key_concept="Ｒainbows appear after rain"),
        }
        for label, v in variants.items():
            check(f"fingerprint unchanged by {label}", a.requirement_fingerprint(a.requirement_terms(v)) == fp)
        reworded = dict(base, visual_description="A vivid rainbow over a wet meadow.")
        terms_b, terms_r = a.requirement_terms(base), a.requirement_terms(reworded)
        sim = a.requirement_similarity(terms_b, terms_r)
        check("a reworded requirement gets a new fingerprint but >= 75% overlap (near-identical)",
              a.requirement_fingerprint(terms_r) != fp and sim >= a.NEAR_MATCH_SIMILARITY, sim)
        other = {"must_show": ["water spray droplets"], "must_avoid": ["cloudy sky"], "key_concept": "spray",
                 "visual_description": "hose spray"}
        check("an unrelated requirement is a different requirement",
              a.requirement_similarity(terms_b, a.requirement_terms(other)) < a.NEAR_MATCH_SIMILARITY)

        # ================= registry =================
        proj = tmp / "reg"
        (proj / "output").mkdir(parents=True)
        check("missing registry -> empty (no file created)", a.load_registry(proj) == a.new_registry()
              and not a.registry_path(proj).exists())
        e1, added = a.add_rejection(pixabay_id=501, shot=base, run="output/run-x", storyboard="output/run-x/06_storyboard.json",
                                    shot_id="SHOT_001", reason="wrong scene", project_root=proj, now=NOW)
        e2, added2 = a.add_rejection(pixabay_id=501, shot=variants["case and punctuation"], run="output/run-y",
                                     storyboard="output/run-y/06_storyboard.json", shot_id="SHOT_003",
                                     reason="again", project_root=proj, now=NOW)
        reg = a.load_registry(proj)
        check("add_rejection writes one validated entry; the same clip + requirement is never duplicated",
              added and not added2 and len(reg["entries"]) == 1 and a.registry_problems(reg) == []
              and e2 == e1)
        check("registry written atomically (no temporary file left)",
              [p.name for p in a.registry_path(proj).parent.iterdir()] == [a.REGISTRY_FILE])
        hits = a.registry_hits(reg, 501, terms_r, a.requirement_fingerprint(terms_r))
        check("near-identical reworded requirement still counts as the same requirement (V1)",
              hits and hits[0]["same_requirement"] and "near-identical" in hits[0]["why"], hits)
        hits = a.registry_hits(reg, 501, a.requirement_terms(other), a.requirement_fingerprint(a.requirement_terms(other)))
        check("same clip, different requirement -> recorded as history, not V1", hits and not hits[0]["same_requirement"])
        bad = copy.deepcopy(reg)
        bad["entries"][0]["requirement_terms"]["must_show"].append("extra")
        check("a tampered entry (fingerprint mismatch) is invalid", a.registry_problems(bad) != [])
        a.registry_path(proj).write_text("{broken", encoding="utf-8")
        try:
            a.load_registry(proj)
            ok = False
        except a.RegistryError:
            ok = True
        check("unreadable registry raises RegistryError (never ignored)", ok)
        for wrong in ({"pixabay_id": 0}, {"reason": " "}, {"source": "auto"}):
            kw = dict(pixabay_id=7, shot=base, run="r", storyboard="s", shot_id="SHOT_001", reason="x",
                      project_root=tmp / "reg2")
            kw.update(wrong)
            try:
                a.add_rejection(**kw)
                ok = False
            except a.RegistryError:
                ok = True
            check(f"add_rejection refuses {wrong}", ok)

        seed = a.load_registry(ROOT)
        trial_board = json.loads((ROOT / TRIAL / "06_storyboard.json").read_text(encoding="utf-8"))
        s6 = next(s for s in trial_board["shots"] if s["shot_id"] == "SHOT_006")
        seed_fp = a.requirement_fingerprint(a.requirement_terms(sel._shot_snapshot(s6)))
        check("U6 seed: real registry has exactly 269147 for the M3-E SHOT_006 requirement",
              [(e["pixabay_id"], e["fingerprint"], e["shot_id"], e["source"]) for e in seed["entries"]]
              == [(269147, seed_fp, "SHOT_006", "seed")])

        # ================= risk points and coverage (D11) =================
        F = lambda kind, phrase, tags: {"kind": kind, "must_avoid": phrase, "tags": tags, "level": "warning"}  # noqa: E731
        cases = [
            ("one partial match", [F("partial", "subterranean rocks", ["rock"])], [], 1),
            ("partial match in the text group", [F("partial", "text labels", ["text"])], [], 2),
            ("related match, one tag", [F("related", "fish or plants", ["tree"])], [], 1),
            ("related match, several tags", [F("related", "fish or plants", ["moss", "reeds"])], [], 2),
            ("related match in the people group", [F("related", "crowds of people", ["man"])], [], 2),
            ("M2 risk tags", [{"kind": "risk_tags", "must_avoid": None, "tags": ["person"], "level": "warning"}], [], 2),
            ("two weak partial matches", [F("partial", "subterranean rocks", ["rock"]), F("partial", "dry desert", ["desert"])], [], 2),
            ("rejected for another requirement", [], [{"same_requirement": False, "run": "r", "shot_id": "S", "reason": "x"}], 1),
            ("exact match (hard check, no points)", [F("exact", "fish or plants", ["fish", "plants"])], [], 0),
        ]
        for label, findings, hits, want in cases:
            got = sum(s["points"] for s in a.risk_signals(findings, hits))
            check(f"risk points: {label} = {want}", got == want, got)
        shot3 = {"must_show": ["pebble impact splash", "clear concentric ripples", "smooth water surface"]}
        check("S1 coverage: 2 of 3 items passes, 1 of 3 fails",
              a._coverage(shot3, {"matched": {"must_show": ["pebbl", "rippl"]}})["passed"]
              and not a._coverage(shot3, {"matched": {"must_show": ["pebbl"]}})["passed"])

        # ================= saved M3-E jobs, read-only, real registry =================
        expect = {"114153": (293242, {269147: "rejected_visual", 293242: "selected", 301821: "ineligible_risk"}),
                  "115109": (233867, {233867: "selected", 11066: "eligible_lower_rank", 2305: "eligible_lower_rank"}),
                  "114012": (973, {973: "selected", 974: "eligible_lower_rank", 251083: "eligible_lower_rank"})}
        for j, (want, outcomes) in expect.items():
            s = a.plan_selection(ROOT / TRIAL, OUTPUT / f"stock-selection-20261204-{j}", project_root=ROOT)[0]
            got = {c["id"]: c["outcome"] for c in s["candidates"]}
            check(f"M3-E job {j}: chooses {want}; every candidate has an outcome", s["selected"] == want and got == outcomes, got)
        s = a.plan_selection(ROOT / TRIAL, OUTPUT / "stock-selection-20261204-114153", project_root=ROOT)[0]
        check("114153: rank 1 (269147) is never auto-selected again; reason names the registry entry",
              "rank 1 (269147) rejected_visual" in s["selection_reason"]
              and "V1: visually rejected" in s["candidates"][0]["reason"], s["selection_reason"])
        check("114153: M2 ranks and scores unchanged in the evaluation",
              [(c["rank"], c["id"], c["score"]) for c in s["candidates"]] == [(1, 269147, 92.45), (2, 293242, 91.46), (3, 301821, 91.34)])
        check("114153: M2-rejected clips are listed with M2's reasons",
              s["m2_rejected"] and all(r["outcome"] == "rejected_by_m2" and r["reasons"] for r in s["m2_rejected"]))
        for j in ("113931", "115239"):
            s = a.plan_selection(ROOT / TRIAL, OUTPUT / f"stock-selection-20261204-{j}", project_root=ROOT)[0]
            check(f"M3-E job {j}: no candidates -> AI image", s["selected"] is None and s["fallback"].startswith("no_suitable_clip"))

        # ================= S1/S2 search stage (temp project) =================
        p = make_project(tmp / "A", sync_change=lambda s: set_duration(s, "SHOT_008", 14.6))
        q = queries(p)
        hits = {q["SHOT_001"]: [hit(101, RAIN, downloads=90000), hit(102, RAIN + ", desert", downloads=100)],
                q["SHOT_005"]: [hit(501, SPRAY, downloads=90000), hit(502, SPRAY, downloads=100),
                                hit(503, SPRAY, duration=8)],
                q["SHOT_008"]: [hit(801, FULL, duration=13, downloads=90000), hit(802, FULL, downloads=100)]}
        fake = FakeSearch(hits=hits)
        info = {"status": "running"}
        saves = []
        state = a.main_search(p["run"], p["board"], p["req"], info, lambda: saves.append(1),
                              project_root=p["root"], search=fake)
        plan = json.loads((p["run"] / "stock_plan.json").read_text(encoding="utf-8"))
        check("S1: stock_plan.json written; SHOT_001/005/008 selected (cap 3 of 8)",
              plan["summary"]["selected"] == ["SHOT_001", "SHOT_005", "SHOT_008"] and plan["limits"]["cap"] == 3)
        check("S2: exactly one search per selected shot, budget = 3, nothing else searched",
              [c["query"] for c in fake.calls] == [q["SHOT_001"], q["SHOT_005"], q["SHOT_008"]]
              and state["search"]["budget"]["max_searches"] == 3)
        job = p["root"] / state["job"]
        cj = json.loads((job / "candidates.json").read_text(encoding="utf-8"))
        check("S2: a normal M2 job outside the run folder, bound to this run's storyboard",
              job.parent == p["root"] / "output" and cj["storyboard"] == f"output/{p['run'].name}/06_storyboard.json")
        check("S2: no download and no approvals yet", not (job / "approvals.json").exists()
              and not (job / "selection.json").exists())
        check("run_info gets a stock block (auto only)", info["stock"]["stages"]["S1-S2 classify + search"] == "completed"
              and info["stock"]["job"] == state["job"] and saves)
        rep = json.loads((p["run"] / a.REPORT).read_text(encoding="utf-8"))
        check("report written after the search (stage 'searched', notice present)",
              rep["stage"] == "searched" and rep["notice"] == a.NOTICE and rep["job"] == state["job"])

        # ================= S3/S4 selection + download (temp project) =================
        a.add_rejection(pixabay_id=501, shot=sel._shot_snapshot(p["shots"]["SHOT_005"]), run="output/old-run",
                        storyboard="output/old-run/06_storyboard.json", shot_id="SHOT_005",
                        reason="checked by eye: garden hose without rainbow", project_root=p["root"], now=NOW)
        media = tmp / "media"
        media.mkdir()
        routes = {}
        for cid, secs in ((101, 20), (102, 20), (501, 20), (502, 20), (801, 13)):
            routes[f"https://cdn.pixabay.com/video/{cid}_medium.mp4"] = make_clip(media / f"{cid}.mp4", ffmpeg, 1280, 720, secs, "testsrc")
        # 802 is deliberately missing from the routes: its download fails (U1)
        get = RouteGet(routes)
        with mock.patch.object(dl.requests, "get", get):
            used_job = a.main_select(p["run"], state, info, lambda: None, project_root=p["root"])
        selmap = {s["shot_id"]: s for s in state["selection"]}
        out = {sid: {c["id"]: c["outcome"] for c in s["candidates"]} for sid, s in selmap.items()}
        check("SHOT_001: best candidate selected; the 'desert' partial-match clip is eligible but lower",
              selmap["SHOT_001"]["selected"] == 101 and out["SHOT_001"][102] == "eligible_lower_rank", out["SHOT_001"])
        check("SHOT_005: registry-rejected 501 skipped (V1), 502 (one partial warning: spray/rainbow, 1 point) selected",
              out["SHOT_005"] == {501: "rejected_visual", 502: "selected"} and selmap["SHOT_005"]["selected"] == 502
              and [r["id"] for r in selmap["SHOT_005"]["m2_rejected"]] == [503], out["SHOT_005"])
        c801 = next(c for c in selmap["SHOT_008"]["candidates"] if c["id"] == 801)
        check("SHOT_008: 13 s clip too short for the measured 14.6 s -> rejected_hard (H2); 802 selected",
              c801["outcome"] == "rejected_hard" and not c801["checks"]["H2"]["passed"]
              and selmap["SHOT_008"]["selected"] == 802, c801["checks"]["H2"])
        ap = json.loads((job / "approvals.json").read_text(encoding="utf-8"))
        check("M2 approvals.json holds only the three automatic choices",
              sorted((d["shot_id"], d["candidate_id"], d["decision"]) for d in ap["decisions"])
              == [("SHOT_001", 101, "approved"), ("SHOT_005", 502, "approved"), ("SHOT_008", 802, "approved")])
        sdoc = json.loads((job / "selection.json").read_text(encoding="utf-8"))
        st = {r["shot_id"]: r["status"] for r in sdoc["shots"]}
        check("U1: 802 download failed, the other clips downloaded, no retry",
              st == {"SHOT_001": "selected", "SHOT_005": "selected", "SHOT_008": "failed"}
              and sum(1 for u in get.calls if "802" in u) == 1, (st, get.calls))
        check("only chosen clips were fetched (never 102/501/801)",
              not any(f"/{c}_" in u for u in get.calls for c in (102, 501, 801)), get.calls)
        check("main_select returns the job for P10 (some clips usable)", used_job == job)
        libdoc = lib.load_library(p["root"] / "assets" / "stock_videos")
        okv = sorted(k for k, v in libdoc["videos"].items() if v["status"] == "ok")
        check("temporary library: 101 and 502 usable; the failed 802 is not (M2 records the failure)",
              okv == ["pixabay:101:1280x720", "pixabay:502:1280x720"]
              and libdoc["videos"].get("pixabay:802:1280x720", {"status": "failed"})["status"] != "ok",
              {k: v["status"] for k, v in libdoc["videos"].items()})
        rep = json.loads((p["run"] / a.REPORT).read_text(encoding="utf-8"))
        r8 = next(s for s in rep["shots"] if s["shot_id"] == "SHOT_008")
        check("report: SHOT_008 fallback = download_failed with M2's error", r8["fallback"] == "download_failed"
              and r8["download"]["status"] == "failed" and r8["download"]["error"])
        fields = {"rank", "id", "score", "checks", "risk", "coverage", "registry_hits", "advisory", "duration",
                  "outcome", "reason", "credit"}
        check("report: every candidate has score, checks H1-H5/V1/S1/S2, risk, outcome and reason",
              all(fields <= set(c) and set(c["checks"]) == {"H1", "H2", "H3", "H4", "H5", "V1", "S1", "S2"}
                  for s in rep["shots"] for c in s["candidates"]))
        check("report: classification of all 8 shots", len(rep["classification"]["shots"]) == 8)
        text = json.dumps(rep) + (p["run"] / "stock_plan.json").read_text(encoding="utf-8")
        check("report has no API key and no query-string URLs", KEY not in text and "key=" not in text and "?" not in
              "".join(x for x in text.split('"') if x.startswith("http")))
        before_bytes = (p["run"] / a.REPORT).read_bytes()
        check("report rewrite with the same state is byte-identical (not rewritten)",
              not a._write_json_atomic(p["run"] / a.REPORT, a.build_report(state))
              and (p["run"] / a.REPORT).read_bytes() == before_bytes)
        a.main_finalise(p["run"], dict(state, stock_job_used=False), info, lambda: None, project_root=p["root"])
        rep2 = json.loads((p["run"] / a.REPORT).read_text(encoding="utf-8"))
        check("finalise without visual_assets (image-only P10): every shot generated_image, stage rendered",
              rep2["stage"] == "rendered" and {s["final_visual"] for s in rep2["shots"]} == {"generated_image"})

        # ----- library reuse: a later job choosing 101 again fetches nothing -----
        p2 = make_project(tmp / "B")
        shutil.copytree(p["root"] / "assets", p2["root"] / "assets")
        f2 = FakeSearch(hits={queries(p2)["SHOT_001"]: [hit(101, RAIN)], queries(p2)["SHOT_005"]: [],
                              queries(p2)["SHOT_008"]: []})
        st2 = a.classify_and_search(p2["run"], p2["board"], p2["req"], project_root=p2["root"], search=f2)
        get2 = RouteGet(routes)
        with mock.patch.object(dl.requests, "get", get2):
            j2 = a.main_select(p2["run"], st2, {}, lambda: None, project_root=p2["root"])
        s2 = json.loads((p2["root"] / st2["job"] / "selection.json").read_text(encoding="utf-8"))
        c101 = st2["selection"][0]["candidates"][0]
        check("library reuse: 101 'already in the library' (H4), fetched as reused, no HTTP call",
              c101["in_library"] and s2["shots"][0]["fetch"] == "reused" and get2.calls == [] and j2 is not None,
              (s2["shots"][0], get2.calls))
        check("no candidates for SHOT_005/008 -> AI image with reason",
              all(s["selected"] is None and s["fallback"].startswith("no_suitable_clip") for s in st2["selection"][1:]))

        # ----- nothing suitable at all -> no approvals, image-only -----
        p3 = make_project(tmp / "C")
        q3 = queries(p3)
        f3 = FakeSearch(hits={q3["SHOT_001"]: [hit(111, "rainbow, arc, vibrant, curved, sky, person"),
                                               hit(112, "rainbow, arc, vibrant, curved")],
                              q3["SHOT_005"]: [hit(511, SPRAY, w=960, h=540)], q3["SHOT_008"]: []})
        st3 = a.classify_and_search(p3["run"], p3["board"], p3["req"], project_root=p3["root"], search=f3)
        with mock.patch.object(dl.requests, "get", no_net):
            j3 = a.main_select(p3["run"], st3, {}, lambda: None, project_root=p3["root"])
        o3 = {c["id"]: c["outcome"] for s in st3["selection"] for c in s["candidates"]}
        check("M2 risk tags (person) -> ineligible_risk; low must_show coverage -> ineligible_coverage",
              o3.get(111) == "ineligible_risk" and o3.get(112) == "ineligible_coverage", o3)
        check("nothing suitable: no approvals.json, no download, image-only P10 (None)",
              j3 is None and not (p3["root"] / st3["job"] / "approvals.json").exists()
              and all(s["fallback"] for s in st3["selection"]))

        # ----- invalid registry at selection time -> images, recorded -----
        p4 = make_project(tmp / "D")
        f4 = FakeSearch(hits={queries(p4)["SHOT_001"]: [hit(101, RAIN)]})
        st4 = a.classify_and_search(p4["run"], p4["board"], p4["req"], project_root=p4["root"], search=f4)
        a.registry_path(p4["root"]).parent.mkdir(parents=True)
        a.registry_path(p4["root"]).write_text("[]", encoding="utf-8")
        with mock.patch.object(dl.requests, "get", no_net):
            j4 = a.main_select(p4["run"], st4, {}, lambda: None, project_root=p4["root"])
        r4 = json.loads((p4["run"] / a.REPORT).read_text(encoding="utf-8"))
        check("invalid registry: selection stops, every shot keeps its AI image, error in report",
              j4 is None and "RegistryError" in r4["selection_error"])

        # ----- non-photographic style -> no search, no job -----
        p5 = make_project(tmp / "E")
        f5 = FakeSearch(hits={})
        st5 = a.classify_and_search(p5["run"], p5["board"], dict(p5["req"], visual_style="flat cartoon illustration"),
                                    project_root=p5["root"], search=f5)
        check("non-photographic style: no search, no job folder, reason recorded",
              f5.calls == [] and st5["job"] is None and "not photographic" in st5["search"]["reason"]
              and not any(x.name.startswith("stock-selection-") for x in (p5["root"] / "output").iterdir()))
        check("main_select with no job -> None (image-only)", a.main_select(p5["run"], st5, {}, lambda: None,
                                                                             project_root=p5["root"]) is None)

        # ================= D7: every search error stops the run =================
        errors = {"missing key": m1.MissingApiKeyError("PIXABAY_API_KEY is not set"),
                  "quota 429": m1.PixabayRateLimitError(f"429 Too Many Requests for https://pixabay.com/api/videos/?key={KEY}&q=x"),
                  "HTTP 500": m1.PixabayHTTPError(f"500 Server Error: https://pixabay.com/api/videos/?key={KEY}", 500),
                  "network": m1.PixabayConnectionError(f"connection refused ({KEY})"),
                  "timeout": m1.PixabayTimeoutError("read timed out"),
                  "unexpected": RuntimeError(f"boom with {KEY}")}
        for label, exc in errors.items():
            p6 = make_project(tmp / f"D7-{label.replace(' ', '_')}")
            q6 = queries(p6)

            class Boom(FakeSearch):
                def __call__(self, query, **kw):
                    self.calls.append(query)
                    raise exc

            f6 = Boom(hits={})
            info6, out_text = {"status": "running"}, []
            with mock.patch("builtins.print", lambda *x, **k: out_text.append(" ".join(map(str, x)))):
                try:
                    a.main_search(p6["run"], p6["board"], p6["req"], info6, lambda: None,
                                  project_root=p6["root"], search=f6)
                    stopped = None
                except a.StockRunStopped as s:
                    stopped = s.code
            text = " ".join(out_text) + json.dumps(info6)
            check(f"D7 {label}: run stops (exit 1), status failed at S2, one search call, no retry",
                  stopped == 1 and info6["status"] == "failed" and info6["failed_pipeline"] == "S2 Stock Search (M4)"
                  and len(f6.calls) == 1, (stopped, info6.get("failed_pipeline"), len(f6.calls)))
            check(f"D7 {label}: key never in console or run_info; P6 outputs kept",
                  KEY not in text and (p6["run"] / "06_storyboard.json").is_file() and "Pixabay" not in KEY, text[:300])

        # ================= hard checks on synthetic candidates =================
        p7 = make_project(tmp / "F")
        f7 = FakeSearch(hits={queries(p7)["SHOT_001"]: [hit(121, RAIN)]})
        st7 = a.classify_and_search(p7["run"], p7["board"], p7["req"], project_root=p7["root"], search=f7)
        sel7 = a.plan_selection(p7["run"], p7["root"] / st7["job"], project_root=p7["root"])[0]
        c = json.loads((p7["root"] / st7["job"] / "candidates.json").read_text(encoding="utf-8"))["shots"][0]["candidates"][0]
        from pipelines import stock_review_advisory as adv
        adv_doc = adv.advise(p7["run"], p7["root"] / st7["job"], project_root=p7["root"])
        ac = adv_doc["shots"][0]["candidates"][0]
        snap = c and json.loads((p7["root"] / st7["job"] / "candidates.json").read_text(encoding="utf-8"))["shots"][0]["shot"]
        terms = a.requirement_terms(snap)
        fpr = a.requirement_fingerprint(terms)

        def ev(cand=None, advice=None, used=0):
            return a.evaluate_candidate(cand or c, advice or ac, snap, terms, fpr, a.new_registry(), used)

        check("baseline synthetic candidate passes everything", ev()["eligible"] and sel7["selected"] == 121)
        low = copy.deepcopy(c)
        low["video"]["selected"].update(width=960, height=540)
        check("H3: below 1280x720 -> rejected_hard", ev(low)["outcome"] == "rejected_hard" and not ev(low)["checks"]["H3"]["passed"])
        badurl = copy.deepcopy(c)
        badurl["video"]["selected"]["url"] = "http://evil.example.com/x.mp4"
        check("H3: non-Pixabay / non-https URL -> rejected_hard", not ev(badurl)["checks"]["H3"]["passed"])
        big = copy.deepcopy(c)
        big["video"]["selected"]["size_bytes"] = dl.MAX_CLIP_BYTES + 1
        check("H4: clip over the 60 MB limit -> rejected_hard", not ev(big)["checks"]["H4"]["passed"])
        check("H4: job total over the 500 MB limit -> rejected_hard", not ev(used=rv.MAX_JOB_BYTES)["checks"]["H4"]["passed"])
        exact = copy.deepcopy(ac)
        exact["must_avoid"]["findings"] = [{"kind": "exact", "must_avoid": "dry desert environment",
                                            "tags": ["dry", "desert", "environment"], "level": "problem"}]
        check("H5: exact must_avoid match -> rejected_hard", ev(advice=exact)["outcome"] == "rejected_hard")
        short = copy.deepcopy(ac)
        short["duration"].update(policy="too_short", level="problem", message="too short")
        check("H2: too short for the measured need -> rejected_hard", ev(advice=short)["outcome"] == "rejected_hard")
        hold = copy.deepcopy(ac)
        hold["duration"].update(policy="hold_last_frame", level="warning", message="held 0.4 s")
        check("borderline/hold warnings never reject", ev(advice=hold)["eligible"] and ev(advice=hold)["risk"]["points"] == 0)
        check("credit recorded (contributor, sanitised page URL, licence)",
              ev()["credit"] == {"contributor": "maker", "page_url": "https://pixabay.com/videos/x-121/",
                                 "license": lib.LICENSE})

        # ================= every M2 candidate is recorded, even without advisory data =================
        pa = make_project(tmp / "ADV")
        qa = queries(pa)
        fa = FakeSearch(hits={qa["SHOT_001"]: [hit(131, RAIN, downloads=90000), hit(132, RAIN, downloads=5000),
                                               hit(133, RAIN, downloads=100), hit(134, RAIN, w=960, h=540)],
                              qa["SHOT_005"]: [hit(531, SPRAY, downloads=90000), hit(532, SPRAY, downloads=100)]})
        sta = a.classify_and_search(pa["run"], pa["board"], pa["req"], project_root=pa["root"], search=fa)
        joba = pa["root"] / sta["job"]
        cja = json.loads((joba / "candidates.json").read_text(encoding="utf-8"))
        m2_ids = {s["shot_id"]: [c["id"] for c in s["candidates"]] for s in cja["shots"]}
        m2_rej = {s["shot_id"]: [r["id"] for r in s.get("rejected") or []] for s in cja["shots"]}
        real_advise = a.adv.advise
        base = a.plan_selection(pa["run"], joba, project_root=pa["root"])
        bmap = {s["shot_id"]: s for s in base}

        def outcomes(selection):
            return {s["shot_id"]: {c["id"]: c["outcome"] for c in s["candidates"]} for s in selection}

        def all_recorded(selection):
            return all([c["id"] for c in s["candidates"]] == m2_ids[s["shot_id"]]
                       and [r["id"] for r in s["m2_rejected"]] == m2_rej[s["shot_id"]]
                       and s["candidate_counts"]["m2_candidates"] == len(m2_ids[s["shot_id"]])
                       for s in selection) and {s["shot_id"] for s in selection} == set(m2_ids)

        def tampered(edit):
            def fake(*args, **kw):
                doc = real_advise(*args, **kw)
                edit(doc)
                return doc
            return fake

        def shot_of(doc, sid):
            return next(s for s in doc["shots"] if s["shot_id"] == sid)

        check("advisory: valid data -> every candidate validated, none skipped",
              all(c["validation"] == "validated" and c["advisory_status"] == "ok" for s in base for c in s["candidates"])
              and all(s["advisory"]["status"] == "ok" and s["candidate_counts"]["skipped_no_advisory"] == 0 for s in base)
              and all_recorded(base), outcomes(base))
        check("advisory: valid data -> rank 1 chosen as before (131, 531)",
              bmap["SHOT_001"]["selected"] == 131 and bmap["SHOT_005"]["selected"] == 531)

        # (a) advisory entry missing for the rank-1 candidate
        def drop_131(doc):
            shot_of(doc, "SHOT_001")["candidates"] = [c for c in shot_of(doc, "SHOT_001")["candidates"] if c["id"] != 131]
        with mock.patch.object(a.adv, "advise", tampered(drop_131)):
            sa_ = a.plan_selection(pa["run"], joba, project_root=pa["root"])
        s1 = {s["shot_id"]: s for s in sa_}["SHOT_001"]
        c131 = s1["candidates"][0]
        check("missing advisory for one candidate: recorded as skipped_no_advisory (id, rank, reason, status)",
              c131["id"] == 131 and c131["rank"] == 1 and c131["outcome"] == "skipped_no_advisory"
              and c131["validation"] == "not_validated" and c131["advisory_status"] == "missing"
              and "no advisory data for this candidate" in c131["reason"] and c131["eligible"] is False, c131)
        check("missing advisory: never selected; next valid candidate 132 chosen, reason names the skip",
              s1["selected"] == 132 and "rank 1 (131) skipped_no_advisory" in s1["selection_reason"], s1["selection_reason"])
        same_132 = next(c for c in s1["candidates"] if c["id"] == 132)
        b132 = next(c for c in bmap["SHOT_001"]["candidates"] if c["id"] == 132)
        check("missing advisory: valid candidates get exactly the same checks as before",
              same_132["checks"] == b132["checks"] and same_132["risk"] == b132["risk"]
              and {s["shot_id"]: s for s in sa_}["SHOT_005"]["candidates"] == bmap["SHOT_005"]["candidates"])
        check("missing advisory: every M2 candidate still recorded, counts add up",
              all_recorded(sa_) and s1["candidate_counts"] == {"m2_candidates": len(m2_ids["SHOT_001"]),
                                                               "validated": len(m2_ids["SHOT_001"]) - 1,
                                                               "skipped_no_advisory": 1,
                                                               "m2_rejected": len(m2_rej["SHOT_001"])},
              s1["candidate_counts"])

        # (b) invalid advisory entries, one kind at a time
        invalid_cases = {
            "duration advice missing": lambda c: c.pop("duration"),
            "duration advice lacks": lambda c: c["duration"].pop("policy"),
            "must_avoid advice missing": lambda c: c.update(must_avoid="none"),
            "must_avoid finding 0 is malformed": lambda c: c["must_avoid"].update(findings=[{"kind": "weird"}]),
            "in_library flag missing": lambda c: c.update(in_library="yes"),
        }
        for want, breaker in invalid_cases.items():
            def bad(doc, breaker=breaker):
                breaker(next(c for c in shot_of(doc, "SHOT_001")["candidates"] if c["id"] == 131))
            with mock.patch.object(a.adv, "advise", tampered(bad)):
                sb = {s["shot_id"]: s for s in a.plan_selection(pa["run"], joba, project_root=pa["root"])}
            cb = sb["SHOT_001"]["candidates"][0]
            check(f"invalid advisory ({want}): 131 skipped as invalid, 132 chosen, nothing omitted",
                  cb["id"] == 131 and cb["outcome"] == "skipped_no_advisory" and cb["advisory_status"] == "invalid"
                  and want in cb["reason"] and sb["SHOT_001"]["selected"] == 132 and all_recorded(sb.values()),
                  cb["reason"])
        check("advisory_problems: a non-object entry is invalid", a.advisory_problems(None) and a.advisory_problems([]))

        # (c) the shot's candidate list is not a list / the shot is absent from the advisory
        with mock.patch.object(a.adv, "advise", tampered(lambda d: shot_of(d, "SHOT_001").update(candidates=None))):
            sc = {s["shot_id"]: s for s in a.plan_selection(pa["run"], joba, project_root=pa["root"])}
        check("invalid advisory shot (no candidate list): every candidate skipped, AI image fallback",
              sc["SHOT_001"]["advisory"]["status"] == "invalid" and sc["SHOT_001"]["selected"] is None
              and all(c["outcome"] == "skipped_no_advisory" for c in sc["SHOT_001"]["candidates"])
              and sc["SHOT_001"]["fallback"].startswith("advisory_unavailable") and all_recorded(sc.values())
              and sc["SHOT_005"]["selected"] == 531, sc["SHOT_001"]["fallback"])
        with mock.patch.object(a.adv, "advise", tampered(lambda d: d.update(shots=[s for s in d["shots"]
                                                                                if s["shot_id"] != "SHOT_005"]))):
            sd = {s["shot_id"]: s for s in a.plan_selection(pa["run"], joba, project_root=pa["root"])}
        check("shot missing from the advisory: still in the report, every candidate skipped as missing",
              "SHOT_005" in sd and sd["SHOT_005"]["advisory"]["status"] == "missing"
              and [c["id"] for c in sd["SHOT_005"]["candidates"]] == m2_ids["SHOT_005"]
              and all(c["advisory_status"] == "missing" for c in sd["SHOT_005"]["candidates"])
              and sd["SHOT_005"]["selected"] is None and sd["SHOT_001"]["selected"] == 131 and all_recorded(sd.values()))

        # (d) the whole advisory is unavailable (real cause: unreadable sync_manifest.json)
        pb = make_project(tmp / "ADV2")
        fb = FakeSearch(hits={queries(pb)["SHOT_001"]: [hit(141, RAIN, downloads=90000), hit(142, RAIN)]})
        stb = a.classify_and_search(pb["run"], pb["board"], pb["req"], project_root=pb["root"], search=fb)
        (pb["run"] / "sync_manifest.json").write_text("{bad json", encoding="utf-8")
        with mock.patch.object(dl.requests, "get", no_net):
            jb = a.main_select(pb["run"], stb, {}, lambda: None, project_root=pb["root"])
        rb = json.loads((pb["run"] / a.REPORT).read_text(encoding="utf-8"))
        rb1 = next(s for s in rb["shots"] if s["shot_id"] == "SHOT_001")
        check("advisory unavailable: every M2 candidate in the report as skipped_no_advisory (unavailable)",
              [c["id"] for c in rb1["candidates"]] == [141, 142]
              and all(c["advisory_status"] == "unavailable" and c["validation"] == "not_validated"
                      and c["rank"] in (1, 2) and "sync_manifest.json" in c["reason"] for c in rb1["candidates"]),
              rb1["candidates"])
        check("advisory unavailable: no approvals, no download, AI images, reason recorded",
              jb is None and not (pb["root"] / stb["job"] / "approvals.json").exists()
              and rb1["fallback"].startswith("advisory_unavailable") and rb1["advisory"]["status"] == "unavailable")
        check("report summary counts every candidate (validated vs skipped)",
              rb["summary"]["candidates"] == 2 and rb["summary"]["validated"] == 0
              and rb["summary"]["skipped_no_advisory"] == 2 and "not_validated" in rb["rules"])

        def boom(*args, **kw):
            raise RuntimeError(f"advisory crashed near key={KEY}")
        with mock.patch.object(a.adv, "advise", boom):
            se = a.plan_selection(pa["run"], joba, project_root=pa["root"])
        check("unexpected advisory error: every candidate skipped (unavailable), key redacted",
              all(c["advisory_status"] == "unavailable" for s in se for c in s["candidates"])
              and all(s["selected"] is None for s in se) and all_recorded(se) and KEY not in json.dumps(se))

        # (e) report written through main_select records skipped candidates with the reason
        with mock.patch.object(a.adv, "advise", tampered(drop_131)), mock.patch.object(dl.requests, "get", no_net), \
                mock.patch.object(a.rv, "download_approved", lambda *x, **k: None):
            a.main_select(pa["run"], sta, {}, lambda: None, project_root=pa["root"])
        ra = json.loads((pa["run"] / a.REPORT).read_text(encoding="utf-8"))
        ra1 = next(s for s in ra["shots"] if s["shot_id"] == "SHOT_001")
        check("report: skipped candidate has id, rank, reason and validation status; nothing omitted",
              {k: ra1["candidates"][0][k] for k in ("id", "rank", "outcome", "validation", "advisory_status")}
              == {"id": 131, "rank": 1, "outcome": "skipped_no_advisory", "validation": "not_validated",
                  "advisory_status": "missing"} and ra1["candidates"][0]["reason"]
              and [c["id"] for c in ra1["candidates"]] == m2_ids["SHOT_001"]
              and ra["summary"]["candidates"] == sum(map(len, m2_ids.values())), ra1["candidates"][0])

        # ================= preflight =================
        p8 = make_project(tmp / "G")
        ok_ff = lambda: ("ffmpeg", None)  # noqa: E731
        check("preflight passes with key, writable library, no lock, valid registry, FFmpeg",
              a.preflight(p8["root"], ffmpeg_finder=ok_ff) == [])
        with mock.patch.dict(os.environ, {m1.ENV_VAR: ""}), mock.patch.object(m1, "PROJECT_ROOT", p8["root"]):
            pr = a.preflight(p8["root"], ffmpeg_finder=ok_ff)
        check("preflight: missing key reported (no value printed)", any("PIXABAY_API_KEY is not set" in x for x in pr), pr)
        check("preflight: FFmpeg problem reported", a.preflight(p8["root"], ffmpeg_finder=lambda: (None, "FFmpeg not found"))
              == ["FFmpeg not found"])
        a.registry_path(p8["root"]).parent.mkdir(parents=True)
        a.registry_path(p8["root"]).write_text("{bad", encoding="utf-8")
        check("preflight: invalid registry reported", any("cannot be read" in x for x in a.preflight(p8["root"], ffmpeg_finder=ok_ff)))
        check("preflight output never contains the key", KEY not in json.dumps(a.preflight(p8["root"], ffmpeg_finder=ok_ff)))

        # ================= reject command =================
        p9 = make_project(tmp / "H")
        out_ = a.reject_command(p9["run"], "SHOT_001", "wrong colours", pixabay_id=4242, project_root=p9["root"])
        check("reject command records a clip for a run's shot (fingerprint from the storyboard)",
              out_[1] and out_[0]["fingerprint"] == a.requirement_fingerprint(
                  a.requirement_terms(sel._shot_snapshot(p9["shots"]["SHOT_001"]))))
        try:
            a.reject_command(p9["run"], "SHOT_001", "x", project_root=p9["root"])
            ok = False
        except a.RegistryError as exc:
            ok = "give --pixabay-id" in str(exc)
        check("reject command without a rendered stock clip asks for --pixabay-id", ok)

    after = {k: [tree(f) for f in v] for k, v in real.items()}
    for k in real:
        check(f"{k} unchanged (SHA-256 of every file)", before[k] == after[k])
    check("no new folders or files in output/", sorted(p.name for p in OUTPUT.iterdir()) == top_before)
    check("network never used", no_net.call_count == 0, no_net.call_args_list)
    diff = subprocess.run(["git", "diff", "--stat", "HEAD", "--", "pipelines/stock_video_search.py",
                           "pipelines/stock_video_selector.py", "pipelines/stock_video_review.py",
                           "pipelines/stock_video_downloader.py", "pipelines/stock_video_library.py",
                           "tools/stock_videos.py", "schemas/", "prompts/"],
                          cwd=ROOT, capture_output=True, text=True).stdout.strip()
    check("M1/M2 code, schemas and prompts unchanged (git diff)", diff == "", diff)
    diff2 = subprocess.run(["git", "diff", "--stat", "HEAD", "--", "pipelines/stock_video_integration.py",
                            "pipelines/video_assembly.py", "tools/render_stock_video.py",
                            "pipelines/stock_shot_classifier.py", "pipelines/stock_review_advisory.py", "main.py"],
                           cwd=ROOT, capture_output=True, text=True).stdout.strip()
    check("M3, M4-A, M4-B and main.py unchanged since the pushed M4-C commit (git diff)", diff2 == "", diff2)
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
