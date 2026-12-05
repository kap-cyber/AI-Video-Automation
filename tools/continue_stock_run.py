"""M4-D: continue an interrupted main.py run (STOCK_MODE "auto" or image-only) from its saved state.

    .venv\\Scripts\\python.exe tools\\continue_stock_run.py output\\run-YYYYMMDD-HHMMSS [--dry-run] [--confirm-stopped]

1. Checks the run folder and every saved output (no API calls). A missing or corrupt file,
   a storyboard hash mismatch, an orphaned image/WAV, changed provider settings or a clip
   choice the rules would now change stops here with exit code 2 and nothing written.
2. Prints the plan: what is complete, what runs, paid image/TTS counts and estimated cost,
   Pixabay searches (24 h cache vs API requests), clips reused vs downloaded.
3. --dry-run stops after the plan. Otherwise ONLY the unfinished stages run, with no prompt
   and no stock approval gate (M4 is auto-only). Pipelines 1-6 are never run again.
4. Ends with the run status, QC result and a check that completed outputs (SHA-256) are
   unchanged. Exit codes: 0 completed or nothing to do, 1 failed/stopped, 2 refused.

--confirm-stopped is needed only when run_info.json still says "running" with no end time
(the process was killed): it states that the original process is certainly not running.

tools/resume_run.py is image-only and must NOT be used to continue STOCK_MODE "auto" runs
(it would render without the chosen stock clips). Use this tool instead.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipelines import stock_run_continuation as cr  # noqa: E402


class Tee:
    """Copy console output to the run's run_console.txt (appended, like main.py)."""

    def __init__(self, stream, path: Path):
        self.stream, self.file = stream, open(path, "a", encoding="utf-8")

    def write(self, text):
        self.stream.write(text)
        self.file.write(text)
        self.file.flush()

    def flush(self):
        self.stream.flush()
        self.file.flush()


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Continue an interrupted run from its saved state (M4-D).")
    ap.add_argument("run", help="run folder, e.g. output/run-20261205-101500")
    ap.add_argument("--dry-run", action="store_true", help="show the recovery plan only; write nothing")
    ap.add_argument("--confirm-stopped", action="store_true",
                    help="the run's original process is certainly not running (needed after a hard kill)")
    args = ap.parse_args(argv)

    try:
        st = cr.inspect_run(Path(args.run), confirm_stopped=args.confirm_stopped)
    except cr.ContinuationRefused as exc:
        print(str(exc))
        print("Nothing was changed.")
        return 2
    print(cr.format_plan(st))
    if args.dry_run:
        print("Dry run: nothing was changed.")
        return 0
    if not st["todo"]:
        return 0
    stdout = sys.stdout
    sys.stdout = Tee(stdout, st["run"] / "run_console.txt")
    try:
        print(f"\n{'=' * 60}\nCONTINUE (tools/continue_stock_run.py, {cr.CONTINUER_VERSION}) from "
              f"{st['todo'][0]}\n{'=' * 60}")
        res = cr.execute(st["run"], confirm_stopped=args.confirm_stopped, expected_todo=st["todo"])
        if res["status"] == "refused":
            print("continuation refused:\n  - " + "\n  - ".join(res["problems"]) + "\nNothing was changed.")
        else:
            qc = st["run"] / "qc_report.json"
            print(f"\nFinal status: {res['status']}" + (f" (stopped at {res.get('failed_at')})" if res["exit"] else "")
                  + (f" | QC report: {qc}" if qc.is_file() else ""))
        return res["exit"]
    finally:
        sys.stdout = stdout


if __name__ == "__main__":
    sys.exit(main())
