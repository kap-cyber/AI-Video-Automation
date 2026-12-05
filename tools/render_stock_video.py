"""Re-render a completed run's video with its approved stock clips (M3, offline).

    .venv\\Scripts\\python.exe tools\\render_stock_video.py RUN_DIRECTORY M2_JOB_DIRECTORY

    e.g. tools\\render_stock_video.py output\\run-20261205-101500 output\\stock-selection-20261205-111500

Runs Pipeline 10 only (local FFmpeg). No API calls of any kind: no text model, no image
or TTS generation, no Pixabay search or download; Pipelines 1-9 are never re-run.

Before anything is written it checks, and refuses (exit 2) on any problem:
  - the run folder is a completed run inside output/ (01/05/06 JSON, P7/P8/P9
    manifests, a QC-passed final_video.mp4 + qc_report.json);
  - P9: sync_manifest.json is exactly what Pipeline 9 rebuilds from the current
    storyboard, images and audio (all images/WAVs present and valid);
  - the M2 job (candidates, approvals, selection) was made from THIS run's
    06_storyboard.json and its shots are unchanged; library records, files and
    SHA-256 verified (pipelines/stock_video_integration.py, M3-B);
  - at least one shot can actually use a stock clip.
Then it copies the current outputs (final_video.mp4, qc_report.json, subtitles.json,
assembly_log.txt, clips/, visual_assets.json) to
    RUN/backups/before-stock-render-<UTC time>/   (+ backup.json with SHA-256s)
and renders. P10 publishes atomically and only after QC passes, so if rendering fails
the existing final_video.mp4 stays as it was (exit 1). Phase 2A effects are used
exactly as when the run was made (qc_report.json "environment_effects.enabled").
The run's images, audio, manifests and the M2 job/library are verified unchanged.

Exit codes: 0 rendered and QC passed · 1 rendering failed (previous video kept) · 2 refused.
"""

import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipelines import stock_video_integration as si  # noqa: E402
from pipelines import stock_video_review as rv  # noqa: E402
from pipelines import video_assembly as va  # noqa: E402
from schemas.storyboard_schema import Storyboard  # noqa: E402
from schemas.video_requirements_schema import VideoRequirements  # noqa: E402
from schemas.visual_style_guide_schema import VisualStyleGuide  # noqa: E402

REQUIRED = ("01_video_requirements.json", "05_visual_style_guide.json", "06_storyboard.json", "manifest.json",
            "audio_manifest.json", "sync_manifest.json", va.FINAL_NAME, va.QC_REPORT)
BACKUP_FILES = (va.FINAL_NAME, va.QC_REPORT, va.SUBTITLES_NAME, va.LOG_NAME, si.VISUAL_ASSETS)
BACKUPS_DIR, BACKUP_PREFIX = "backups", "before-stock-render-"
SOURCE_GLOBS = ("01_*.json", "02_*.json", "03_*.json", "04_*.json", "05_*.json", "06_*.json", "manifest.json",
                "audio_manifest.json", "sync_manifest.json", "effects_plan.json", "images/*", "audio/*")


class Refused(Exception):
    """Invalid input: nothing was written."""

    def __init__(self, problems):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def digest_files(folder: Path, globs=("**/*",)) -> dict:
    files = sorted({p for g in globs for p in folder.glob(g) if p.is_file()})
    return {p.relative_to(folder).as_posix(): sha256(p) for p in files}


def load_run(run_arg, root: Path):
    """(run folder, storyboard, guide, requirements, environment_effects) of a completed run."""
    try:
        run = si.run_path(Path(run_arg).resolve(), root)
    except si.IntegrationError as exc:
        raise Refused(exc.problems) from None
    missing = [name for name in REQUIRED if not (run / name).is_file()]
    if missing:
        raise Refused(f"{rv._rel(run, root)} is not a completed run (missing {missing}); "
                      "finish it with main.py or tools/resume_run.py first")
    try:
        qc = json.loads((run / va.QC_REPORT).read_text(encoding="utf-8"))
        requirements = VideoRequirements.model_validate_json((run / REQUIRED[0]).read_text(encoding="utf-8"))
        guide = VisualStyleGuide.model_validate_json((run / REQUIRED[1]).read_text(encoding="utf-8"))
        storyboard = Storyboard.model_validate_json((run / REQUIRED[2]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"run files cannot be read: {type(exc).__name__}: {str(exc)[:300]}") from None
    if not isinstance(qc, dict) or qc.get("passed") is not True:
        raise Refused(f"the run's {va.QC_REPORT} does not show a QC-passed video; re-render it image-only first")
    effects = bool((qc.get("environment_effects") or {}).get("enabled", False))
    return run, storyboard, guide, requirements, effects


def backup_outputs(run: Path) -> Path:
    """Copy the current outputs to RUN/backups/before-stock-render-<UTC>/ (unique; never overwritten)
    and verify every copy by SHA-256."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    folder, n = run / BACKUPS_DIR / f"{BACKUP_PREFIX}{stamp}", 2
    while folder.exists():
        folder, n = run / BACKUPS_DIR / f"{BACKUP_PREFIX}{stamp}-{n}", n + 1
    folder.mkdir(parents=True)
    copied = {}
    for name in BACKUP_FILES:
        if (run / name).is_file():
            shutil.copy2(run / name, folder / name)
            copied[name] = sha256(run / name)
    if (run / va.CLIPS_DIR).is_dir():
        shutil.copytree(run / va.CLIPS_DIR, folder / va.CLIPS_DIR)
        for clip in sorted((run / va.CLIPS_DIR).glob("*")):
            if clip.is_file():
                copied[f"{va.CLIPS_DIR}/{clip.name}"] = sha256(clip)
    bad = [name for name, h in copied.items() if sha256(folder / name) != h]
    if bad:
        raise RuntimeError(f"backup copies do not match the originals: {bad}; nothing rendered")
    (folder / "backup.json").write_text(json.dumps({
        "reason": "outputs before tools/render_stock_video.py", "created_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds"), "was_stock_render": (run / si.VISUAL_ASSETS).is_file(),
        "files": copied}, indent=2), encoding="utf-8")
    return folder


def main(argv=None, *, project_root=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if len(argv) != 2 or any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        return 2 if len(argv) != 2 else 0
    root = rv._root(project_root)
    try:
        run, storyboard, guide, requirements, effects = load_run(argv[0], root)
        job = Path(argv[1]).resolve()
        try:
            job_label = rv._rel(job, root)
        except ValueError:
            job_label = job.name                      # outside the project: refused by M3-B below
        print(f"run: {rv._rel(run, root)}\nstock selection job: {job_label}\n"
              f"environment effects (as in the original render): {'on' if effects else 'off'}\n"
              "checking run, P9 sync, M2 job, library and FFmpeg (no API calls) ...")
        problems, _, plan, _ = va.assembly_problems(storyboard, guide, requirements, run,
                                                    environment_effects=effects, stock_selection=job)
        if problems:
            raise Refused(problems)
        visual = plan["visual_assets"]
        planned = visual["summary"]["planned"]
        for s in visual["shots"]:
            note = (f"stock {s['stock']['pixabay_id']} ({s['stock']['duration_policy']})" if s["stock"]
                    else s["planned"]["reason"])
            print(f"  {s['shot_id']}: {s['planned']['visual']:<15} {note}")
        if not planned["stock_video"]:
            raise Refused("no shot can use a stock clip (see the reasons above); nothing to render")
    except Refused as exc:
        print("REFUSED (nothing was written):\n  - " + "\n  - ".join(exc.problems), file=sys.stderr)
        return 2

    sources_before = digest_files(run, SOURCE_GLOBS)
    m2_before = digest_files(job) | {f"library/{k}": v for k, v in digest_files(root / visual["stock_selection"]
                                                                               ["library_dir"]).items()}
    backup = backup_outputs(run)
    print(f"backup of current outputs: {rv._rel(backup, root)}")
    print(f"rendering {planned['stock_video']} stock + {planned['generated_image']} image shots (P10 only) ...")
    try:
        report = va.assemble_video(storyboard, guide, requirements, run, environment_effects=effects,
                                   stock_selection=job)
        failed = None
    except va.AssemblyError as exc:
        report, failed = None, exc.problems
    sources_ok = digest_files(run, SOURCE_GLOBS) == sources_before
    m2_ok = (digest_files(job) | {f"library/{k}": v for k, v in digest_files(
        root / visual["stock_selection"]["library_dir"]).items()}) == m2_before
    print(f"run images/audio/manifests unchanged: {sources_ok} | M2 job and library unchanged: {m2_ok}")
    if failed:
        print("RENDER FAILED; the previous final_video.mp4 was not replaced (copy also in the backup):\n  - "
              + "\n  - ".join(failed), file=sys.stderr)
        return 1
    if not (sources_ok and m2_ok):
        print("ERROR: source files changed during rendering; check the run", file=sys.stderr)
        return 1
    sv = report["stock_video"]
    print(f"QC passed: {sum(c['passed'] for c in report['checks'])}/{len(report['checks'])} checks")
    print(f"rendered: {sv['summary']['rendered']['stock_video']} stock, {sv['summary']['rendered']['generated_image']} "
          f"image ({sv['summary']['rendered']['fallback_to_image']} fallbacks)")
    for f in sv["fallbacks"]:
        print(f"  render fallback {f['shot_id']} (clip {f['pixabay_id']}): {f['reason']}")
    print(f"final video: {rv._rel(run / va.FINAL_NAME, root)}\n"
          f"visual assets / credits: {rv._rel(run / si.VISUAL_ASSETS, root)}\n"
          f"previous outputs: {rv._rel(backup, root)}")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
