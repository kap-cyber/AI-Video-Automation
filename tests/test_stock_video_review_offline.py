"""Offline tests for M2 stage S6: tools/stock_videos.py and pipelines/stock_video_review.py.

The whole workflow runs in a temporary "project" folder: M1 search is replaced by
a fake (S3 test helper), HTTP downloads by a URL-routing fake serving small MP4s
generated locally with FFmpeg. Any real network call fails the test.
Run from the project root:
    python -m tests.test_stock_video_review_offline
"""

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import requests

from pipelines import stock_video_downloader as dl
from pipelines import stock_video_review as rv
from pipelines import stock_video_selector as sel
from tests.test_stock_video_downloader_offline import FakeResponse
from tests.test_stock_video_selection_job_offline import QUAKE, STORM, SUN, FakeSearch, hit
from tools import stock_videos as cli

KEY = "TESTKEY-review-0123456789abcdef"


def make_clip(path: Path, ffmpeg: str, pattern: str):
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"{pattern}=size=1280x720:rate=5:duration=20",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True)
    return path.read_bytes()


class RouteGet:
    """Fake requests.get: serves bytes by URL (query ignored); records every call."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, **kw):
        self.calls.append(url)
        body = self.routes.get(url.split("?")[0])
        if body is None:
            return FakeResponse(b"not found", status=404, ctype="text/html")
        return FakeResponse(body)


def hits():
    sun_a = hit(21, "sun, glint, water, ocean")
    sun_a["videos"]["medium"]["url"] += "?token=SECRET-TOKEN"
    sun_a["videos"]["medium"]["thumbnail"] += "?token=SECRET-THUMB"
    sun_b = hit(22, "water, sea, sunlight, <script>alert(1)</script>")
    sun_b["user"] = 'evil"name<b>bold</b>'
    sun_b["pageURL"] = "https://evil.example.com/phish"
    sun_c = hit(23, "sun, water, sparkle")
    sun_c["videos"]["medium"]["thumbnail"] = "javascript:alert(1)"
    return {"fissured cracked ground surface": [hit(13, "earthquake, ground, crack, stones, fissure"),
                                                hit(11, "earthquake, crack, ground, soil"),
                                                hit(12, "ground, crack, dry, earth")],
            "sun glint water": [sun_a, sun_b, sun_c],
            "thunderstorm clouds": [hit(31, "office, laptop, desk")]}


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def run_cli(*argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    ffmpeg, _ = dl.find_tools()
    no_net = mock.Mock(side_effect=AssertionError("real network call attempted"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / "project"
        (root / "output").mkdir(parents=True)
        (root / "storyboards").mkdir()
        story = {"shots": [QUAKE, SUN, STORM, {**QUAKE, "shot_id": "SHOT_020"}]}
        (root / "storyboards" / "sb.json").write_text(json.dumps(story), encoding="utf-8")
        media = Path(tmp) / "media"
        media.mkdir()
        clips = {i: make_clip(media / f"{i}.mp4", ffmpeg, p)
                 for i, p in ((13, "testsrc"), (11, "testsrc2"), (21, "smptebars"), (22, "rgbtestsrc"))}
        routes = {f"https://cdn.pixabay.com/video/{i}_medium.mp4": b for i, b in clips.items()}
        search = FakeSearch(hits=hits())

        with mock.patch.object(rv, "PROJECT_ROOT", root), mock.patch.object(sel.m1, "search_videos", search), \
                mock.patch.object(requests.Session, "request", no_net), \
                mock.patch.dict("os.environ", {"PIXABAY_API_KEY": KEY}):
            # ---------------- CLI argument validation ----------------
            bad = [(("",), "no command"),
                   (("select", "storyboards/sb.json"), "missing --shots"),
                   (("select", str(Path(tmp) / "elsewhere.json"), "--shots", "SHOT_001"), "storyboard outside project"),
                   (("select", "storyboards/missing.json", "--shots", "SHOT_001"), "missing storyboard"),
                   (("select", "storyboards/sb.json", "--shots", "SHOT_999"), "unknown shot"),
                   (("select", "storyboards/sb.json", "--shots", "SHOT_001,SHOT_001"), "duplicate shot"),
                   (("select", "storyboards/sb.json", "--shots", "SHOT_001", "--query", "SHOT_001"), "bad --query"),
                   (("select", "storyboards/sb.json", "--shots", "SHOT_001", "--query", "SHOT_004=x"),
                    "--query for a shot not chosen"),
                   (("select", "storyboards/sb.json", "--shots", "SHOT_001", "--max-searches", "21"), "budget over 20"),
                   (("review", "output/run-20261202-122533"), "review a run folder"),
                   (("review", str(Path(tmp))), "review outside project"),
                   (("download", "output/stock-selection-missing"), "download unknown job")]
            for argv, label in bad:
                argv = [a for a in argv if a]
                code, _, err = run_cli(*argv)
                check(f"CLI refuses {label} (exit 2, message)", code == 2, (code, err))
            code, _, err = run_cli("select", "storyboards/sb.json", "--shots", "SHOT_999")
            check("unknown shot error lists the storyboard's shots", "SHOT_001" in err and "SHOT_020" in err, err)
            check("no search was made for any invalid command", search.calls == [])

            # ---------------- select ----------------
            code, out, err = run_cli("select", "storyboards/sb.json", "--shots", "SHOT_001,SHOT_004,SHOT_008",
                                     "--query", "SHOT_004=sun glint water")
            jobs = sorted((root / "output").glob("stock-selection-*"))
            job = jobs[0]
            jrel = job.relative_to(root).as_posix()
            check("select: exit 0, one new job folder with candidates.json and review.html",
                  code == 0 and len(jobs) == 1 and (job / "candidates.json").exists() and (job / "review.html").exists(),
                  (code, out, err))
            check("select: only the chosen shots were searched, once each (SHOT_020 not searched)",
                  [c["query"] for c in search.calls] == ["fissured cracked ground surface", "sun glint water",
                                                         "thunderstorm clouds"], search.calls)
            cands = json.loads((job / "candidates.json").read_text(encoding="utf-8"))
            check("select: storyboard recorded as a relative path, override used",
                  cands["storyboard"] == "storyboards/sb.json"
                  and cands["shots"][1]["query_source"] == "override")
            cand_hash = hashlib.sha256((job / "candidates.json").read_bytes()).hexdigest()
            run_cli("select", "storyboards/sb.json", "--shots", "SHOT_001")
            jobs2 = sorted((root / "output").glob("stock-selection-*"))
            check("a second select makes ANOTHER folder; the first job is untouched",
                  len(jobs2) == 2 and hashlib.sha256((job / "candidates.json").read_bytes()).hexdigest() == cand_hash)

            # ---------------- review page ----------------
            page = (job / "review.html").read_text(encoding="utf-8")
            check("page shows each shot: ID, visual description, key concept, must-show, query, status",
                  all(s in page for s in ("SHOT_001", "SHOT_004", "SHOT_008", "Natural open terrain trembles",
                                          "Ground vibration and surface upheaval", "fissured cracked ground surface",
                                          "Search:", "Status:")))
            check("page shows candidates with ID, score, breakdown bars, matched words, tags, duration, size, aspect",
                  all(s in page for s in ("Pixabay <b>13</b>", "Score ", "relevance", "resolution", "popularity",
                                          "Matched words:", "Tags:", "Duration 20 s", "1280&times;720", "1.78:1")))
            check("no_suitable_clip clearly shown (SHOT_008)", "NO SUITABLE CLIP" in page)
            check("nothing approved by default: every candidate 'not reviewed'",
                  page.count("not reviewed") == 6 and "APPROVED" not in page.replace("approved automatically", ""))
            check("thumbnail uses the Pixabay CDN URL (not downloaded) and links to the Pixabay page",
                  "src='https://cdn.pixabay.com/video/13_large.jpg'" in page
                  and "href='https://pixabay.com/videos/x-13/'" in page and "href='https://pixabay.com/users/" in page)
            check("untrusted metadata is escaped (no <script>, quotes/tags in names escaped)",
                  "<script" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
                  and "evil&quot;name&lt;b&gt;bold&lt;/b&gt;" in page)
            check("non-Pixabay or javascript: URLs are not rendered as links or images",
                  "evil.example.com" not in page and "javascript:" not in page)
            check("query strings (tokens) stripped from rendered URLs", "SECRET" not in page)
            check("page is self-contained: no scripts, no external CSS/JS, CSP allows only Pixabay images",
                  "<script" not in page and "<link" not in page and "Content-Security-Policy" in page)

            # ---------------- approvals ----------------
            code, out, _ = run_cli("review", jrel, "--approve", "SHOT_001:13")
            ap = json.loads((job / "approvals.json").read_text(encoding="utf-8"))
            check("approve: approvals.json v1 with job ID, shot, candidate, decision, timestamp",
                  code == 0 and ap["schema"] == "stock_video_approvals" and ap["version"] == 1
                  and ap["job_id"] == job.name and len(ap["decisions"]) == 1
                  and set(ap["decisions"][0]) == {"shot_id", "candidate_id", "decision", "decided_at"}
                  and ap["decisions"][0]["decision"] == "approved", ap)
            code, _, err = run_cli("review", jrel, "--approve", "SHOT_001:11")
            check("only ONE approval per shot (second approval refused with instructions)",
                  code == 2 and "already has approved candidate 13" in err, err)
            for ref, label in (("SHOT_001:99999", "candidate not in the shot"), ("SHOT_020:13", "shot not in the job"),
                               ("SHOT_008:31", "rejected-by-filters clip (not a candidate)"), ("SHOT_001-13", "bad format"),
                               ("SHOT_004:13", "candidate of another shot")):
                code, _, err = run_cli("review", jrel, "--approve", ref)
                check(f"invalid reference refused: {label}", code == 2 and err.startswith("error:"), err)
            code, _, _ = run_cli("review", jrel, "--reject", "SHOT_001:11", "--reject", "SHOT_004:21")
            page = (job / "review.html").read_text(encoding="utf-8")
            check("reject works; page regenerated shows APPROVED / REJECTED / not reviewed",
                  code == 0 and page.count(">APPROVED<") == 1 and page.count(">REJECTED<") == 2
                  and page.count("not reviewed") == 3)
            run_cli("review", jrel)
            ap2 = json.loads((job / "approvals.json").read_text(encoding="utf-8"))
            check("decisions persist when the page is regenerated", len(ap2["decisions"]) == 3)
            check("candidates.json never modified by review", hashlib.sha256((job / "candidates.json").read_bytes())
                  .hexdigest() == cand_hash)

            # ---------------- tampered / outdated approvals refused ----------------
            fake = RouteGet(routes)
            original = (job / "approvals.json").read_text(encoding="utf-8")
            tampering = {
                "candidate not in the shot": lambda d: d["decisions"][0].update(candidate_id=99999),
                "approval moved to another shot": lambda d: d["decisions"][0].update(shot_id="SHOT_004"),
                "wrong job ID": lambda d: d.update(job_id="stock-selection-other"),
                "two approvals for one shot": lambda d: d["decisions"].append(
                    {"shot_id": "SHOT_001", "candidate_id": 12, "decision": "approved", "decided_at": "x"}),
                "unknown decision": lambda d: d["decisions"][0].update(decision="maybe"),
                "extra field": lambda d: d["decisions"][0].update(url="https://evil.com"),
                "wrong schema": lambda d: d.update(schema="other"),
            }
            with mock.patch.object(dl.requests, "get", fake):
                for label, change in tampering.items():
                    d = json.loads(original)
                    change(d)
                    (job / "approvals.json").write_text(json.dumps(d), encoding="utf-8")
                    code, _, err = run_cli("download", jrel)
                    check(f"tampered approvals refused ({label}): exit 2, nothing downloaded",
                          code == 2 and fake.calls == [] and not (job / "selection.json").exists(), err)
                (job / "approvals.json").write_text(original, encoding="utf-8")
                cj = (job / "candidates.json").read_text(encoding="utf-8")
                (job / "candidates.json").write_text(cj + " ", encoding="utf-8")
                code, _, err = run_cli("download", jrel)
                check("approvals made for an older candidates.json are refused as outdated",
                      code == 2 and "outdated" in err and fake.calls == [], err)
                (job / "candidates.json").write_text(cj, encoding="utf-8")

            # ---------------- download only approved ----------------
            fake = RouteGet(routes)
            with mock.patch.object(dl.requests, "get", fake):
                code, out, err = run_cli("download", jrel)
            sel_doc = json.loads((job / "selection.json").read_text(encoding="utf-8"))
            by = {s["shot_id"]: s for s in sel_doc["shots"]}
            check("download: only the approved clip (13) was requested; rejected 11/21 and unreviewed never",
                  code == 0 and fake.calls == ["https://cdn.pixabay.com/video/13_medium.mp4"], (fake.calls, out, err))
            check("selection: SHOT_001 selected; SHOT_004 rejected (none approved); SHOT_008 no_suitable_clip",
                  by["SHOT_001"]["status"] == "selected" and by["SHOT_004"]["status"] == "rejected"
                  and by["SHOT_008"]["status"] == "no_suitable_clip", by)
            s1 = by["SHOT_001"]
            lib_file = root / s1["local_path"]
            check("selection.json v1: job, storyboard, time, library, per-shot id, key, path, SHA-256, duration, size",
                  sel_doc["schema"] == "stock_video_selection" and sel_doc["version"] == 1
                  and sel_doc["job_id"] == job.name and sel_doc["storyboard"] == "storyboards/sb.json"
                  and sel_doc["created_at"] and sel_doc["library_dir"] == "assets/stock_videos"
                  and s1["pixabay_id"] == 13 and s1["library_key"] == "pixabay:13:1280x720"
                  and s1["sha256"] == hashlib.sha256(clips[13]).hexdigest() and s1["duration_seconds"] == 20
                  and (s1["width"], s1["height"]) == (1280, 720) and s1["fetch"] == "downloaded", s1)
            check("paths are relative to the project (no drive letters or absolute paths)",
                  s1["local_path"] == "assets/stock_videos/pixabay/13_1280x720.mp4" and lib_file.is_file()
                  and ":" not in json.dumps([x["local_path"] for x in sel_doc["shots"]])
                  and str(root) not in (job / "selection.json").read_text(encoding="utf-8"))
            lib_doc = json.loads((root / "assets/stock_videos/library.json").read_text(encoding="utf-8"))
            check("clip registered in the S5 library", lib_doc["videos"]["pixabay:13:1280x720"]["status"] == "ok")

            # second round: approve another shot; reuse + history
            run_cli("review", jrel, "--approve", "SHOT_004:22")
            fake = RouteGet(routes)
            with mock.patch.object(dl.requests, "get", fake):
                code, out, _ = run_cli("download", jrel)
            sel2 = {s["shot_id"]: s for s in json.loads((job / "selection.json").read_text(encoding="utf-8"))["shots"]}
            check("re-run: library clip 13 REUSED with no request; newly approved 22 downloaded",
                  code == 0 and fake.calls == ["https://cdn.pixabay.com/video/22_medium.mp4"]
                  and sel2["SHOT_001"]["fetch"] == "reused" and sel2["SHOT_004"]["fetch"] == "downloaded", fake.calls)
            check("the earlier selection.json is kept as selection-<time>.json (not overwritten)",
                  len(list(job.glob("selection-*.json"))) == 1)

            # failures recorded, other shots continue
            run_cli("select", "storyboards/sb.json", "--shots", "SHOT_001,SHOT_004", "--query", "SHOT_004=sun glint water")
            job3 = sorted((root / "output").glob("stock-selection-*"))[-1]
            j3 = job3.relative_to(root).as_posix()
            run_cli("review", j3, "--approve", "SHOT_001:12", "--approve", "SHOT_004:21")
            fake = RouteGet(routes)                                   # 12 has no route -> HTTP 404
            with mock.patch.object(dl.requests, "get", fake):
                code, out, _ = run_cli("download", j3)
            s3 = {s["shot_id"]: s for s in json.loads((job3 / "selection.json").read_text(encoding="utf-8"))["shots"]}
            check("a failed download is recorded as failed (not selected) and the next shot still runs",
                  code == 1 and s3["SHOT_001"]["status"] == "failed"
                  and s3["SHOT_001"]["error"]["type"] == "DownloadHTTPError" and s3["SHOT_001"]["local_path"] is None
                  and s3["SHOT_004"]["status"] == "selected", s3)
            check("failure also recorded in the library as status failed",
                  json.loads((root / "assets/stock_videos/library.json").read_text(encoding="utf-8"))
                  ["videos"]["pixabay:12:1280x720"]["status"] == "failed")

            # unapproved / no approvals
            job2 = jobs2[-1] if jobs2[-1] != job else jobs2[0]
            fake = RouteGet(routes)
            with mock.patch.object(dl.requests, "get", fake):
                code, _, err = run_cli("download", job2.relative_to(root).as_posix())
            check("job with no approvals: download refused, nothing requested",
                  code == 2 and "no approvals yet" in err and fake.calls == [], err)
            fetched = []

            def spy_fetch(cand, library, **kw):
                fetched.append(cand["id"])
                raise dl.DownloadHTTPError("stop here", 500)
            rv.reset(jrel, "SHOT_004", project_root=root)
            rv.decide(jrel, "SHOT_004:21", "rejected", project_root=root)
            rv.download_approved(jrel, project_root=root, fetch=spy_fetch)
            check("only approved candidates are ever passed to fetch_clip (rejected/unreviewed never)", fetched == [13],
                  fetched)

            # limits and paths
            try:
                rv.download_approved(jrel, project_root=root, library_dir=Path(tmp) / "outside-lib")
                refused = False
            except rv.ReviewError:
                refused = True
            check("library folder outside the project is refused", refused)
            fake = RouteGet(routes)
            with mock.patch.object(dl.requests, "get", fake):
                d = rv.download_approved(j3, project_root=root, max_job_bytes=1_000_000)
            st = {s["shot_id"]: s["status"] for s in d["shots"]}
            check("per-job size limit: a new download that would pass it is skipped, not downloaded",
                  st["SHOT_001"] == "skipped_job_limit" and fake.calls == [], (st, fake.calls))

            # reset
            run_cli("review", jrel, "--reset", "SHOT_001")
            ap3 = json.loads((job / "approvals.json").read_text(encoding="utf-8"))
            check("reset one shot removes only that shot's decisions",
                  ap3["decisions"] and all(d["shot_id"] != "SHOT_001" for d in ap3["decisions"]))
            run_cli("review", jrel, "--reset", "all")
            ap4 = json.loads((job / "approvals.json").read_text(encoding="utf-8"))
            check("explicit reset all clears every decision; page back to 'not reviewed'",
                  ap4["decisions"] == [] and (job / "review.html").read_text(encoding="utf-8").count("not reviewed") == 6)

            # leakage
            files = {p: p.read_text(encoding="utf-8", errors="ignore") for p in root.rglob("*")
                     if p.is_file() and p.suffix in (".json", ".html")}
            check("no API key in any written file (candidates, approvals, review, selection, library)",
                  files and not any(KEY in t for t in files.values()), [str(p) for p, t in files.items() if KEY in t])
            s6_files = {p: t for p, t in files.items() if p.name != "candidates.json"}
            check("no URL query tokens in any file S6 writes (review, approvals, selection, library)",
                  s6_files and not any("SECRET" in t for t in s6_files.values()),
                  [str(p) for p, t in s6_files.items() if "SECRET" in t])
            check("no real network call was attempted", no_net.call_count == 0)
            check("existing run folders untouched (none created by the workflow)",
                  not list(root.glob("output/run-*")))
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
