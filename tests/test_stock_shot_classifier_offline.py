"""Offline tests for M4-A: pipelines/stock_shot_classifier.py.

Uses the saved storyboards of the existing runs read-only (they are hashed before and
after) plus small in-memory storyboards. stock_plan.json is only written inside a
temporary project. Network access fails the test. Run from the project root:
    python -m tests.test_stock_shot_classifier_offline
"""

import copy
import hashlib
import json
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_shot_classifier as c
from schemas.storyboard_schema import Storyboard

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
BASELINE = "run-20261204-172815"          # rainbow, realistic documentary photography
HURRICANE = "run-20261201-150753"         # 30 shots, cinematic realistic
EARTHQUAKE = "run-20261202-210519"        # realistic 3D geological animation
BLACK_HOLES = "run-20261130-121641"       # documentary, but nothing a camera can film


def load(run: str):
    folder = OUTPUT / run
    return (json.loads((folder / "06_storyboard.json").read_text(encoding="utf-8")),
            json.loads((folder / "01_video_requirements.json").read_text(encoding="utf-8")))


def runs_with_storyboards() -> list[str]:
    return sorted(p.name for p in OUTPUT.glob("run-*")
                  if (p / "06_storyboard.json").is_file() and (p / "01_video_requirements.json").is_file())


def tree(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def shot(sid="SHOT_001", **fields):
    base = {"shot_id": sid, "script_scene_number": 1, "narration_segment": "परीक्षण वाक्य।",
            "visual_description": "", "image_prompt": "A clear image.", "camera_movement": "static", "transition": "cut",
            "estimated_duration_seconds": 5.0}
    base.update(fields)
    return base


def board(*shots):
    return {"shots": [dict(s, shot_id=f"SHOT_{i + 1:03d}") for i, s in enumerate(shots)]}


PHOTO = {"visual_style": "realistic documentary photography"}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    runs = runs_with_storyboards()
    before = {r: tree(OUTPUT / r) for r in runs}
    no_net = mock.Mock(side_effect=AssertionError("network access attempted"))
    with mock.patch.object(requests.Session, "request", no_net), \
            mock.patch.object(socket.socket, "connect", no_net):

        # ---------------- every existing storyboard ----------------
        plans = {}
        for r in runs:
            sb, req = load(r)
            a, b = c.build_stock_plan(sb, req), c.build_stock_plan(Storyboard.model_validate(sb), req)
            plans[r] = a
            check(f"{r}: valid plan, deterministic (dict vs model input, byte-identical JSON)",
                  not c.validate_stock_plan(a) and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
                  and len(a["shots"]) == len(sb["shots"]), c.validate_stock_plan(a))
        check("every shot has a label, reasons and at most the D3 number selected",
              all(s["label"] in c.LABELS and s["reasons"] for p in plans.values() for s in p["shots"])
              and all(len(p["summary"]["selected"]) <= p["limits"]["cap"] for p in plans.values()))
        non_photo = [r for r, p in plans.items() if not p["visual_style"]["photographic"]]
        check("all 3D / animation / illustration runs are image-only (no eligible shot)",
              len(non_photo) >= 8 and all(plans[r]["summary"]["eligible"] == 0 for r in non_photo), non_photo)

        base = {s["shot_id"]: s for s in plans[BASELINE]["shots"]}
        check("baseline (rainbow): photographic style", plans[BASELINE]["visual_style"]["photographic"])
        check("baseline: selected SHOT_001, SHOT_005, SHOT_008 (rainbow landscape, hose spray, rainbow arc)",
              plans[BASELINE]["summary"]["selected"] == ["SHOT_001", "SHOT_005", "SHOT_008"],
              plans[BASELINE]["summary"])
        check("baseline: droplet cross-section (SHOT_006) and macro droplet (SHOT_004) need AI images",
              base["SHOT_006"]["label"] == "ai" and "cross section" in base["SHOT_006"]["ai_terms"]
              and base["SHOT_004"]["label"] == "ai")
        check("baseline: colour-angle close-up (SHOT_007) is 'either' with a precise-detail penalty",
              base["SHOT_007"]["label"] == "either"
              and [p["code"] for p in base["SHOT_007"]["penalties"]] == ["precise_detail"])
        check("baseline: sunbeams in mist (SHOT_003) is stock but not selected (limit reached)",
              base["SHOT_003"]["label"] == "stock" and base["SHOT_003"]["eligible"] and not base["SHOT_003"]["selected"]
              and any("limit" in r for r in base["SHOT_003"]["reasons"]))

        hur = {s["shot_id"]: s for s in plans[HURRICANE]["shots"]}
        check("hurricane (30 shots): limit 3, three selected out of more eligible shots",
              plans[HURRICANE]["limits"]["cap"] == 3 and len(plans[HURRICANE]["summary"]["selected"]) == 3
              and plans[HURRICANE]["summary"]["eligible"] > 3)
        check("hurricane: invisible processes and space views need AI (pressure, Coriolis, satellite, cross-section)",
              all(hur[s]["label"] == "ai" for s in ("SHOT_002", "SHOT_003", "SHOT_009", "SHOT_014", "SHOT_017", "SHOT_022")))
        check("hurricane: filmable scenes are stock (flooded streets, river flooding, wind damage)",
              all(hur[s]["label"] == "stock" for s in ("SHOT_024", "SHOT_026", "SHOT_027")))
        horror = {s["shot_id"]: s for s in plans["run-20261201-145645"]["shots"]}
        check("horror cabin: the 'unseen breath' close-up (SHOT_006) is ai; storm forest, smoke, lightning selected",
              horror["SHOT_006"]["label"] == "ai"
              and plans["run-20261201-145645"]["summary"]["selected"] == ["SHOT_001", "SHOT_005", "SHOT_007"])
        check("hurricane: 'hurricane-force winds' is not an invisible-process term (SHOT_021 stays stock)",
              hur["SHOT_021"]["label"] == "stock", hur["SHOT_021"])
        check("black holes: documentary style but every shot needs AI (black hole, accretion disk ...)",
              plans[BLACK_HOLES]["visual_style"]["photographic"] and plans[BLACK_HOLES]["summary"]["eligible"] == 0)
        check("earthquake: realistic 3D animation is not photographic",
              not plans[EARTHQUAKE]["visual_style"]["photographic"]
              and "3d" in plans[EARTHQUAKE]["visual_style"]["non_photo_terms"])

        # ---------------- style rule ----------------
        styles = {"realistic documentary photography": True, "cinematic realistic visuals": True,
                  "Realistic 3D aviation illustrations": False, "clean 2D technical illustration": False,
                  "Colorful 3D educational animation": False, "watercolour storybook": False,
                  "cinematic": False, "": False, "photorealistic cartoon": False}
        got = {s: c.style_check(s)["photographic"] for s in styles}
        check("style rule: photographic only with a photo word and no non-photo word", got == styles, got)
        sb, req = load(BASELINE)
        cartoon = c.build_stock_plan(sb, {**req, "visual_style": "bright cartoon animation"})
        check("same storyboard in a cartoon style: labels kept, nothing eligible or selected, reason given",
              [s["label"] for s in cartoon["shots"]] == [s["label"] for s in plans[BASELINE]["shots"]]
              and cartoon["summary"]["eligible"] == 0 and not cartoon["summary"]["selected"]
              and any("not photographic" in r for s in cartoon["shots"] for r in s["reasons"] if s["label"] == "stock"))

        # ---------------- shot rules ----------------
        lake = shot(visual_description="A calm lake under a sunset sky", must_show=["lake shore", "sunset"])
        r = c.classify_shot(lake)
        check("stock words -> stock with matched terms", r["label"] == "stock" and r["stock_terms"] == ["lake", "shore", "sky", "sunset"], r)
        r = c.classify_shot(shot(visual_description="A calm lake under a sunset sky", must_avoid=["cross-section", "diagram"]))
        check("must_avoid is ignored (a forbidden diagram does not make the shot AI)", r["label"] == "stock", r)
        for text in ("a cross-section of the lake bed", "a cross section of the lake bed", "a CROSS_SECTION of the lake"):
            r = c.classify_shot(shot(visual_description=f"{text} beside a river under the sky"))
            check(f"AI term wins over stock words, spelling-independent ({text!r})", r["label"] == "ai" and r["ai_terms"], r)
        r = c.classify_shot(shot(visual_description="A river"))
        check("one stock term -> either", r["label"] == "either" and r["score"] == 1, r)
        r = c.classify_shot(shot(visual_description="A man reads a letter in a quiet room"))
        check("no signals -> ai", r["label"] == "ai" and r["score"] == 0, r)
        r = c.classify_shot(shot(visual_description="Rain over the river under a grey sky at an angle"))
        check("precise detail costs one point", r["score"] == len(r["stock_terms"]) - 1
              and r["penalties"][0]["code"] == "precise_detail", r)
        beats = [{"sentence": 1, "focus": "a"}, {"sentence": 2, "focus": "b"}]
        r1 = c.classify_shot(shot(visual_description="Rain over the river under a grey sky"))
        r2 = c.classify_shot(shot(visual_description="Rain over the river under a grey sky", beats=beats))
        check("a multi-sentence focus sequence (Phase 1 beats) costs one point",
              r2["score"] == r1["score"] - 1 and "multi_sentence_focus" in [p["code"] for p in r2["penalties"]])
        # condensation: visible -> stock/either; microscopic or explained -> ai
        cond = {
            "visible breath in cold air": (shot(
                visual_description="A hiker's visible breath forms a small cloud of condensation in the cold air",
                must_show=["visible breath", "cold morning air"]), ("stock", "either")),
            "visible mist / water vapour": (shot(
                visual_description="Water vapour condenses into mist rising from a lake at sunrise",
                must_show=["rising mist", "visible water vapour"]), ("stock", "either")),
            "steam and dew": (shot(visual_description="Steam rises from a hot spring while dew covers the grass",
                                   must_show=["steam", "dew drops"]), ("stock", "either")),
            "microscopic condensation process": (shot(
                visual_description="Microscopic view of water molecules condensing onto a tiny dust particle",
                must_show=["water molecules", "dust particle"]), ("ai",)),
            "condensation cross-section": (shot(
                visual_description="Cross-section of a cloud showing condensation of rising water vapour",
                must_show=["cloud interior", "condensation"]), ("ai",)),
            "condensation explanatory diagram": (shot(
                visual_description="An explanatory diagram of condensation with arrows from vapour to droplets",
                must_show=["water vapour", "droplets"]), ("ai",)),
        }
        for label, (s, allowed) in cond.items():
            r = c.classify_shot(s)
            check(f"condensation: {label} -> {' or '.join(allowed)}", r["label"] in allowed,
                  (r["label"], r["stock_terms"], r["ai_terms"]))
        r = c.classify_shot(shot(visual_description="Sunbeams through mist full of microscopic water droplets",
                                 must_show=["misty sunbeams"]))
        check("'microscopic' as an adjective (tiny droplets in mist) is not a microscope view",
              r["label"] in ("stock", "either") and r["ai_terms"] == [], r)
        r = c.classify_shot(shot(visual_description="An icy unseen breath brushes the traveler's neck in the dark mist"))
        check("an 'unseen' / invisible breath stays ai (genuinely invisible)", r["label"] == "ai"
              and "unseen" in r["ai_terms"], r)
        r = c.classify_shot(shot(visual_description="Condensation"))
        check("the word 'condensation' alone is no AI signal", r["ai_terms"] == [], r)
        r = c.classify_shot(shot(visual_description="Waves on the sea", image_prompt="photorealistic, 3D render style, cinematic"))
        check("style words in image_prompt are not shot signals", r["ai_terms"] == [] and r["label"] == "stock", r)

        # ---------------- D3 limit and selection ----------------
        caps = {n: c.stock_cap(n) for n in (0, 1, 2, 3, 4, 5, 7, 8, 10, 30)}
        check("D3 limit = min(3, floor(40% of shots))",
              caps == {0: 0, 1: 0, 2: 0, 3: 1, 4: 1, 5: 2, 7: 2, 8: 3, 10: 3, 30: 3}, caps)
        many = board(*[shot(visual_description=d) for d in (
            "river", "rain over the river under a grey sky", "storm clouds over the ocean waves at sunset",
            "a forest by a lake", "city street traffic at night under the stars")])
        p = c.build_stock_plan(many, PHOTO)
        check("selection takes the highest scores, ties in storyboard order, within the limit (5 shots -> 2)",
              p["summary"]["selected"] == ["SHOT_003", "SHOT_005"] and p["limits"]["cap"] == 2, p["summary"])
        two = c.build_stock_plan(board(shot(visual_description="storm clouds over the ocean waves"),
                                       shot(visual_description="rain on a lake")), PHOTO)
        check("very short videos (2 shots) get no stock shot", two["summary"]["selected"] == [] and two["limits"]["cap"] == 0)

        # ---------------- validation ----------------
        good = plans[BASELINE]

        def broken(change):
            d = copy.deepcopy(good)
            change(d)
            return c.validate_stock_plan(d)
        tamper = {
            "ai shot selected": lambda d: d["shots"][5].update(selected=True),
            "eligible in non-photographic video": lambda d: d["visual_style"].update(photographic=False),
            "wrong cap": lambda d: d["limits"].update(cap=5),
            "summary mismatch": lambda d: d["summary"].update(selected=["SHOT_002"]),
            "unknown label": lambda d: d["shots"][0].update(label="maybe"),
            "missing reasons": lambda d: d["shots"][1].update(reasons=[]),
            "too many selected": lambda d: [s.update(selected=True) for s in d["shots"] if s["eligible"]],
            "wrong schema": lambda d: d.update(schema="other"),
        }
        bad = {k: broken(f) for k, f in tamper.items()}
        check("validation rejects tampered plans", all(bad.values()), {k: v[:1] for k, v in bad.items()})

        # ---------------- writing stock_plan.json (temporary project only) ----------------
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            run = root / "output" / "run-20261204-180000"
            run.mkdir(parents=True)
            sb, req = load(BASELINE)
            (run / "06_storyboard.json").write_text(json.dumps(sb, ensure_ascii=False, indent=2), encoding="utf-8")
            doc = c.build_stock_plan(sb, req, run_dir=run, project_root=root)
            check("plan records the run as a project-relative path", doc["run"] == "output/run-20261204-180000", doc["run"])
            path = c.write_stock_plan(run, doc, project_root=root)
            first = path.read_bytes()
            check("stock_plan.json written in the run folder, valid JSON equal to the plan",
                  path == run / c.STOCK_PLAN and json.loads(first) == doc and not list(run.glob(".*.tmp")))
            c.write_stock_plan(run, doc, project_root=root)
            check("writing the same plan again changes nothing (no extra files)",
                  path.read_bytes() == first and sorted(p.name for p in run.iterdir()) == ["06_storyboard.json", c.STOCK_PLAN])
            doc2 = c.build_stock_plan(sb, {**req, "visual_style": "cartoon"}, run_dir=run, project_root=root)
            c.write_stock_plan(run, doc2, project_root=root)
            kept = list(run.glob("stock_plan-*.json"))
            check("a different plan keeps the earlier one as stock_plan-<UTC>.json (never overwritten)",
                  len(kept) == 1 and kept[0].read_bytes() == first and json.loads(path.read_bytes()) == doc2)
            errs = {}
            for label, call in {
                "run outside output/": lambda: c.write_stock_plan(root, doc, project_root=root),
                "folder without 06_storyboard.json": lambda: c.write_stock_plan(
                    (root / "output" / "run-x").mkdir() or root / "output" / "run-x", doc, project_root=root),
                "plan made for another run": lambda: c.write_stock_plan(
                    run, {**doc, "run": "output/run-other"}, project_root=root),
                "invalid plan": lambda: c.write_stock_plan(run, {**doc, "schema": "x"}, project_root=root),
            }.items():
                snapshot = tree(root)
                try:
                    call()
                    errs[label] = "accepted"
                except (ValueError, Exception) as exc:   # IntegrationError is a ValueError
                    errs[label] = "ok" if tree(root) == snapshot or label == "folder without 06_storyboard.json" else "wrote"
                    errs[label] += f" ({type(exc).__name__})"
            check("writer refuses bad targets and invalid plans without writing",
                  all(v.startswith("ok") for v in errs.values()), errs)

    check("no network access happened", no_net.call_count == 0)
    check("existing run folders unchanged (all files hashed before and after)",
          all(tree(OUTPUT / r) == before[r] for r in runs) and not list(OUTPUT.glob("run-*/stock_plan*.json")))

    # ---------------- isolation ----------------
    code = ("import sys, json\nfrom pipelines import stock_shot_classifier as c\n"
            f"sb = json.load(open(r'{OUTPUT / BASELINE / '06_storyboard.json'}', encoding='utf-8'))\n"
            f"rq = json.load(open(r'{OUTPUT / BASELINE / '01_video_requirements.json'}', encoding='utf-8'))\n"
            "c.build_stock_plan(sb, rq)\n"
            "mods = ['pipelines.stock_video_search', 'pipelines.stock_video_downloader', 'pipelines.stock_video_selector',"
            " 'pipelines.stock_video_review', 'google.genai', 'google.generativeai', 'langchain_google_genai', 'groq',"
            " 'langchain_groq', 'requests']\n"
            "print(json.dumps([m for m in mods if m in sys.modules]))\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    loaded = json.loads(out.stdout.strip().splitlines()[-1]) if out.returncode == 0 else out.stderr[-300:]
    check("building a plan loads no Pixabay, download, Gemini, Groq or HTTP module", loaded == [], loaded)
    diff = subprocess.run(["git", "diff", "--stat", "HEAD", "--", "schemas/", "pipelines/storyboard_generation.py",
                           "prompts/"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    check("P6 prompts and storyboard schema unchanged", diff == "", diff)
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
