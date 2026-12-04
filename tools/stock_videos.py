"""Stock video workflow (M2): select -> review -> download.

    python tools\\stock_videos.py select STORYBOARD.json --shots SHOT_001,SHOT_004 [--query SHOT_004="sun glint water"]
        Search Pixabay once per chosen shot (max 20 searches per job, M1's 24 h cache reused),
        rank the results and write a NEW job folder output/stock-selection-<time>/candidates.json.

    python tools\\stock_videos.py review JOB [--approve SHOT_ID:PIXABAY_ID] [--reject SHOT_ID:PIXABAY_ID]
                                         [--reset SHOT_ID|all]
        Record decisions (approvals.json; one approved clip per shot; nothing approved automatically)
        and (re)generate JOB/review.html. Open review.html in a browser to compare candidates.

    python tools\\stock_videos.py download JOB [--library assets/stock_videos] [--max-clip-mb 60] [--max-job-mb 500]
        Download ONLY approved clips into the shared library (valid clips are reused) and write
        JOB/selection.json. Rejected or unreviewed clips are never downloaded.

Exit codes: 0 done, 1 some shots failed or the job stopped on an error, 2 invalid input.
The Pixabay API key is read from .env by M1 and is never printed.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipelines import stock_video_review as rv  # noqa: E402
from pipelines import stock_video_search as m1  # noqa: E402
from pipelines import stock_video_selector as sel  # noqa: E402


def _overrides(items) -> dict:
    out = {}
    for item in items or []:
        shot, sep, query = item.partition("=")
        if not sep or not shot.strip() or not query.strip():
            raise rv.ReviewError(f'use --query SHOT_ID="search words" (got {item!r})')
        if shot.strip() in out:
            raise rv.ReviewError(f"two --query values for {shot.strip()}")
        out[shot.strip()] = query.strip()
    return out


def cmd_select(args) -> int:
    shot_ids = [s for s in (args.shots or "").split(",") if s.strip()]
    shots, story = rv.load_shots(args.storyboard, shot_ids)
    overrides = _overrides(args.query)
    extra = sorted(set(overrides) - {s["shot_id"] for s in shots})
    if extra:
        raise rv.ReviewError(f"--query given for shots not in --shots: {extra}")
    try:
        doc = sel.select_for_shots(shots, overrides=overrides, storyboard_path=story,
                                   max_searches=args.max_searches, output_root=rv.PROJECT_ROOT / "output")
    except sel.SelectionJobError as exc:
        raise rv.ReviewError(str(exc)) from None
    except m1.InvalidSearchError as exc:
        raise rv.ReviewError(str(exc)) from None
    job = Path(doc["job_dir"])
    page = rv.write_review(job)
    budget = doc["search_budget"]
    print(f"job: {rv._rel(job, rv._root())}")
    print(f"searches: {budget['searches_used']} of {budget['max_searches']} "
          f"({budget['api_requests']} sent to Pixabay, {budget['cache_hits']} from cache)")
    for s in doc["shots"]:
        print(f"  {s['shot_id'] or '#' + str(s['index'])}: {s['status']}  query={s['query']!r}  "
              f"candidates={[c['id'] for c in s['candidates']]}")
    if doc["error"]:
        print(f"stopped on a search error ({doc['error']['type']}): {doc['error']['message']}")
    print(f"review page: {rv._rel(page, rv._root())}")
    print(f"next: python tools\\stock_videos.py review {rv._rel(job, rv._root())} --approve SHOT_ID:PIXABAY_ID")
    return 1 if doc["error"] else 0


def cmd_review(args) -> int:
    if args.reset:
        rv.reset(args.job, args.reset)
        print(f"decisions reset: {args.reset}")
    for ref in args.reject or []:
        rv.decide(args.job, ref, "rejected")
        print(f"rejected {ref}")
    for ref in args.approve or []:
        rv.decide(args.job, ref, "approved")
        print(f"approved {ref}")
    page = rv.write_review(args.job)
    job = rv.job_path(args.job)
    approvals = rv.load_approvals(job, rv.load_candidates(job))
    decided = rv.decision_map(approvals)
    print(f"review page: {rv._rel(page, rv._root())}")
    print(f"approved: {sorted(f'{s}:{c}' for (s, c), d in decided.items() if d == 'approved') or 'none yet'}")
    return 0


def cmd_download(args) -> int:
    doc = rv.download_approved(args.job, library_dir=args.library, max_clip_bytes=int(args.max_clip_mb * 1_000_000),
                               max_job_bytes=int(args.max_job_mb * 1_000_000))
    for s in doc["shots"]:
        extra = f" {s['fetch']} -> {s['local_path']}" if s["status"] == "selected" else \
            (f" ({s['error']['type']}: {s['error']['message']})" if s["error"] else "")
        print(f"  {s['shot_id']}: {s['status']}{extra}")
    print(f"selection: {rv._rel(rv.job_path(args.job) / rv.SELECTION, rv._root())}  status={doc['status']}")
    return 0 if doc["status"] == "complete" else 1


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stock_videos.py", description="Stock video select / review / download (M2).")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("select", help="search and rank clips for chosen storyboard shots")
    s.add_argument("storyboard")
    s.add_argument("--shots", required=True, help="comma-separated shot IDs, e.g. SHOT_001,SHOT_004")
    s.add_argument("--query", action="append", metavar='SHOT_ID="words"', help="your own search for one shot")
    s.add_argument("--max-searches", type=int, default=sel.MAX_SEARCHES_PER_JOB)
    r = sub.add_parser("review", help="approve/reject candidates and (re)generate review.html")
    r.add_argument("job")
    r.add_argument("--approve", action="append", metavar="SHOT_ID:PIXABAY_ID")
    r.add_argument("--reject", action="append", metavar="SHOT_ID:PIXABAY_ID")
    r.add_argument("--reset", metavar="SHOT_ID|all", help="clear decisions for one shot or all")
    d = sub.add_parser("download", help="download approved clips into the shared library")
    d.add_argument("job")
    d.add_argument("--library", default=None, help="library folder inside the project (default assets/stock_videos)")
    d.add_argument("--max-clip-mb", type=float, default=60.0)
    d.add_argument("--max-job-mb", type=float, default=500.0)
    return p


def main(argv=None) -> int:
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        return {"select": cmd_select, "review": cmd_review, "download": cmd_download}[args.command](args)
    except rv.ReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
