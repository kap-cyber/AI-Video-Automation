
import json
import os
import re
import shutil
import sys
import traceback
import unicodedata
from datetime import datetime
from pathlib import Path

import pipelines.research_planning
import pipelines.research_report
import pipelines.script_generation
import pipelines.storyboard_generation
import pipelines.video_requirements
import pipelines.visual_style_guide
from pipelines.video_requirements import create_video_requirements_chain
from pipelines.research_planning import create_research_planning_chain
from pipelines.research_report import create_research_report_chain
from pipelines.script_generation import create_script_generation_chain
from pipelines.visual_style_guide import create_visual_style_guide_chain
from pipelines.storyboard_generation import create_storyboard_chain
from pipelines.image_generation import (
    PROVIDERS, generate_images, image_generator, plan_images, run_folder, validate_run,
)
from pipelines.audio_generation import (
    DEFAULT_VOICE, PROVIDERS as TTS_PROVIDERS, generate_audio, plan_audio, tts_generator,
    validate_audio_run,
)
from pipelines.shot_synchronization import SyncError, synchronize
from pipelines.video_assembly import AssemblyError, assemble_video

# ==========================================
# TEXT MODEL SETTINGS (Pipelines 1-6)
# ==========================================
# "groq" = each pipeline's own default (Groq openai/gpt-oss-20b).
# "gemini" = one Gemini model for all six pipelines (GOOGLE_API_KEY), chosen
# here in the orchestrator; the pipeline files are not changed. No SDK
# retries, and a provider/API error stops the run (it is never retried and
# there is no switch to another provider).
TEXT_LLM_PROVIDER = "gemini"
GEMINI_TEXT_MODEL = "gemini-3.8-flash"
GEMINI_THINKING_LEVEL = "medium"
GEMINI_TIMEOUT_SECONDS = 300

# ==========================================
# IMAGE GENERATION SETTINGS (Pipeline 7)
# ==========================================
# Opt-in: a normal run does NOT generate images. Set to True to generate one
# image per storyboard shot.
GENERATE_IMAGES = True
# Gemini is the only image provider: gemini-3.1-flash-lite-image (GOOGLE_API_KEY, Standard mode),
# native 16:9 at 1K (1376x768). PAID, no free tier: ~$0.034 per image.
# A provider error stops the run; there is no other provider to switch to.
IMAGE_PROVIDER = "gemini"
IMAGE_MODEL = PROVIDERS[IMAGE_PROVIDER]["model"]   # gemini-3.1-flash-lite-image
# Every run writes to output/<IMAGE_RUN_NAME>/ (all pipeline outputs, images,
# audio, video). Leave empty for a new timestamped folder (output/run-<time>/).
# A folder that already holds a run (run_info.json) is never reused.
IMAGE_RUN_NAME = ""

# ==========================================
# AUDIO GENERATION SETTINGS (Pipeline 8)
# ==========================================
# Opt-in: a normal run does NOT generate audio. Set to True to make one Hindi
# narration WAV per storyboard shot (Gemini 3.8 Flash-Lite TTS, GOOGLE_API_KEY;
# free tier, or ~$0.009 per minute of audio if billed). Clips go to the same run
# folder as the images: output/<run>/audio/SHOT_###.wav + audio_manifest.json.
GENERATE_AUDIO = True
TTS_PROVIDER = "gemini"
TTS_VOICE = DEFAULT_VOICE   # "Kore"

# ==========================================
# VIDEO ASSEMBLY SETTINGS (Pipeline 10)
# ==========================================
# Opt-in: local FFmpeg render (no API calls) of output/<run>/final_video.mp4
# from sync_manifest.json, followed by automated QC. Needs FFmpeg via
# FFMPEG_PATH in .env or on PATH.
ASSEMBLE_VIDEO = True
# Phase 2A: local FFmpeg environmental effects (fog, dust, rain, snow, light
# flicker, lightning), chosen per shot by keyword rules and saved to
# output/<run>/effects_plan.json (edit it before rendering if needed). Off by
# default. A shot whose effects fail to render is re-rendered without them.
ENVIRONMENT_EFFECTS = True
# M3 stock video: must stay None. main.py always makes a NEW run, and an M2 stock
# selection can only be made from a run's own 06_storyboard.json after that run exists.
# To add approved stock clips to a finished run, use the offline tool (P10 only, no API calls):
#   .venv\Scripts\python.exe tools\render_stock_video.py output\run-XXXX output\stock-selection-XXXX
STOCK_VIDEO_SELECTION = None
# M4 automatic stock video (separate from the frozen M3-D guard above).
#   "off"  = image-only, unchanged (default).
#   "auto" = after P6, search Pixabay (<= 3 shots labelled `stock`, M1 cache); after P9,
#            automatically choose and download the first M2-ranked clip per shot that passes
#            hard checks, the visual-rejection registry and the suitability rules; P10
#            renders stock + AI images. No manual approval. Any Pixabay SEARCH error stops
#            the run (D7). Every decision: output/<run>/stock_auto_report.json.
#            Clips are NOT visually reviewed: watch the result. Needs PIXABAY_API_KEY in .env.
STOCK_MODE = "off"  # "off" | "auto"


# ==========================================
# ORCHESTRATION HELPERS (no pipeline logic)
# ==========================================

class ProviderError(BaseException):
    """A text-model API/provider error (HTTP, quota, rate limit, auth, timeout,
    connection). It derives from BaseException on purpose: the pipelines'
    retry wrappers only retry Exception subclasses, so a provider error is
    never retried (not even by Pipeline 1's retry-on-any-error wrapper) and
    stops the run. Output-validation retries are unaffected."""


TEXT_PIPELINE_MODULES = (pipelines.video_requirements, pipelines.research_planning,
                         pipelines.research_report, pipelines.script_generation,
                         pipelines.visual_style_guide, pipelines.storyboard_generation)


def gemini_text_llm():
    """One Gemini chat model for Pipelines 1-6. The key is read from .env and never printed."""
    from dotenv import load_dotenv
    from langchain_google_genai import ChatGoogleGenerativeAI

    class StopOnProviderErrorGemini(ChatGoogleGenerativeAI):
        def _generate(self, *args, **kwargs):
            try:
                return super()._generate(*args, **kwargs)
            except Exception as error:      # anything raised while calling the API
                raise ProviderError(f"{type(error).__name__}: {str(error)[:300]}") from None

    load_dotenv()
    if not os.getenv("GOOGLE_API_KEY"):
        raise ValueError("GOOGLE_API_KEY is missing in .env")
    return StopOnProviderErrorGemini(
        model=GEMINI_TEXT_MODEL, temperature=0, thinking_level=GEMINI_THINKING_LEVEL,
        google_api_key=os.getenv("GOOGLE_API_KEY"), max_retries=0,
        timeout=GEMINI_TIMEOUT_SECONDS)


def use_text_provider(provider: str):
    """Returns the llm to inject into Pipelines 4-6 (None = their own default).
    Pipelines 1-3 have no llm parameter: in Gemini mode their module-level
    get_groq_llm name is pointed at the Gemini model for this process (same for
    4-6, so Groq cannot be reached from any text pipeline)."""
    if provider == "groq":
        return None
    if provider != "gemini":
        raise ValueError(f"unknown TEXT_LLM_PROVIDER: {provider!r}")
    llm = gemini_text_llm()
    for module in TEXT_PIPELINE_MODULES:
        module.get_groq_llm = lambda *args, **kwargs: llm
    return llm


class Tee:
    """Copy console output to run_console.txt."""
    def __init__(self, stream, path):
        self.stream, self.file = stream, open(path, "a", encoding="utf-8")

    def write(self, text):
        self.stream.write(text)
        self.file.write(text)
        self.file.flush()

    def flush(self):
        self.stream.flush()
        self.file.flush()


def text_model_label() -> str:
    return (f"gemini / {GEMINI_TEXT_MODEL} (thinking {GEMINI_THINKING_LEVEL})"
            if TEXT_LLM_PROVIDER == "gemini" else "groq / openai/gpt-oss-20b (pipeline default)")


PIPELINES = ["1 Video Requirements", "2 Research Planning", "3 Research Report",
             "4 Script Generation", "5 Visual Style Guide", "6 Storyboard Generation",
             "7 Image Generation", "8 Audio Generation", "9 Shot Synchronization",
             "10 Video Assembly & QC"]
TITLES = ["VIDEO REQUIREMENTS", "RESEARCH PLANNING", "RESEARCH REPORT", "HINDI SCRIPT GENERATION",
          "VISUAL STYLE GUIDE", "STORYBOARD GENERATION", "IMAGE GENERATION", "HINDI TEXT-TO-SPEECH",
          "SHOT SYNCHRONIZATION", "VIDEO ASSEMBLY & QC"]
VIDEOS_DIR = Path(__file__).resolve().parent / "videos"   # project root, next to main.py
RULE = "━" * 60

# UTF-8 console so Hindi (Devanagari) text and the status symbols print correctly on Windows
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

# Fail fast, before any folder is made or any paid API call: stock clips are never part
# of a main.py run (see STOCK_VIDEO_SELECTION above).
if STOCK_VIDEO_SELECTION is not None:
    sys.exit("STOCK_VIDEO_SELECTION must be None in main.py (nothing was run, no API calls made).\n"
             "main.py always creates a new run, and an M2 stock selection can only match a run that\n"
             "already exists. Run main.py image-only, make the M2 selection from that run's\n"
             "06_storyboard.json (tools/stock_videos.py), then render offline with:\n"
             "  .venv\\Scripts\\python.exe tools\\render_stock_video.py output\\run-XXXX "
             "output\\stock-selection-XXXX")

# M4: validate STOCK_MODE (and, in auto mode, preflight) before any folder or paid API call.
if STOCK_MODE not in ("off", "auto"):
    sys.exit(f'STOCK_MODE must be "off" or "auto", not {STOCK_MODE!r} (nothing was run, no API calls made).')
if STOCK_MODE == "auto":
    from pipelines import stock_auto_selection as stock_auto
    stock_problems = stock_auto.preflight()
    if stock_problems:
        sys.exit("STOCK_MODE = \"auto\" cannot start (nothing was run, no API calls made):\n  - "
                 + "\n  - ".join(stock_problems))

out_dir = run_folder("run", IMAGE_RUN_NAME)
if (out_dir / "run_info.json").exists():
    sys.exit(f"{out_dir} already holds a run (run_info.json). Choose a new IMAGE_RUN_NAME.")
out_dir.mkdir(parents=True, exist_ok=True)
sys.stdout = Tee(sys.stdout, out_dir / "run_console.txt")

run_info = {
    "run_name": out_dir.name,
    "run_folder": out_dir.as_posix(),
    "user_prompt": None,
    "start_time": datetime.now().isoformat(timespec="seconds"),
    "end_time": None,
    "status": "running",
    "configuration": {
        "text_llm_provider": TEXT_LLM_PROVIDER, "text_model": text_model_label(),
        "generate_images": GENERATE_IMAGES, "image_provider": IMAGE_PROVIDER, "image_model": IMAGE_MODEL,
        "generate_audio": GENERATE_AUDIO, "tts_provider": TTS_PROVIDER,
        "tts_model": TTS_PROVIDERS[TTS_PROVIDER]["model"], "tts_voice": TTS_VOICE,
        "assemble_video": ASSEMBLE_VIDEO,
    },
    "pipelines": {name: {"status": "not started"} for name in PIPELINES},
    "completed_pipelines": [],
    "failed_pipeline": None,
    "error": None,
    "final_video": None,
    "final_video_destination": None,
}
if STOCK_MODE == "auto":                      # "off" adds nothing to run_info
    run_info["configuration"]["stock_mode"] = STOCK_MODE


def save_run_info():
    tmp = out_dir / "run_info.json.tmp"
    tmp.write_text(json.dumps(run_info, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out_dir / "run_info.json")


def start(index: int, provider: str, *details: str):
    print(f"\n🚀 Starting Pipeline {index} — {PIPELINES[index - 1].split(' ', 1)[1]}")
    print(f"   Provider/model: {provider}")
    for line in details:
        print(f"   {line}")
    run_info["pipelines"][PIPELINES[index - 1]] = {
        "status": "running", "provider": provider,
        "started": datetime.now().isoformat(timespec="seconds")}
    save_run_info()


def show(index: int, output, *details: str):
    """Print a pipeline's complete output (Pydantic model or dict) in readable form."""
    print(f"\n{RULE}\n✅ PIPELINE {index} — {TITLES[index - 1]}\n{RULE}")
    if hasattr(output, "model_dump_json"):
        print(output.model_dump_json(indent=2))
    elif output is not None:
        print(json.dumps(output, indent=2, ensure_ascii=False))
    for line in details:
        print(line)


def finish(index: int, status: str = "completed", output=None, note=None):
    entry = run_info["pipelines"][PIPELINES[index - 1]]
    entry.update(status=status, finished=datetime.now().isoformat(timespec="seconds"))
    if output:
        entry["output"] = output
    if note:
        entry["note"] = note
    if status == "completed":
        run_info["completed_pipelines"].append(PIPELINES[index - 1])
        print(f"\n✅ Pipeline {index} completed successfully")
    else:
        print(f"\n⏭️  Pipeline {index} {status}: {note}")
    save_run_info()


def save_output(index: int, filename: str, model):
    """Save a pipeline's output as soon as it succeeds, then print it."""
    (out_dir / filename).write_text(model.model_dump_json(indent=2), encoding="utf-8")
    show(index, model, f"\n   Saved: {out_dir / filename}")
    finish(index, output=filename)


def fail(index: int, error):
    run_info["pipelines"][PIPELINES[index - 1]]["status"] = "failed"
    run_info["failed_pipeline"] = PIPELINES[index - 1]
    run_info["error"] = str(error)[:2000]
    run_info["status"] = "failed"
    save_run_info()


def load_json(name: str) -> dict:
    return json.loads((out_dir / name).read_text(encoding="utf-8"))


WINDOWS_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                          *(f"lpt{i}" for i in range(1, 10))}


def video_folder_name(topic: str, fallback: str, max_length: int = 60) -> str:
    """Filesystem-safe folder name from the video topic, e.g. "How black holes work"
    -> "how-black-holes-work". Lowercase ASCII letters, digits and hyphens only;
    long names are cut at a word boundary. A topic with no usable characters
    (e.g. only Devanagari) falls back to the run name."""
    def slug(text: str) -> str:
        ascii_text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
        return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")

    name = slug(topic) or slug(fallback) or "video"
    if len(name) > max_length:
        name = name[:max_length].rsplit("-", 1)[0] if "-" in name[:max_length] else name[:max_length]
    name = name.strip("-")
    return f"{name}-video" if name in WINDOWS_RESERVED_NAMES else name


def free_video_folder(base: str) -> Path:
    """videos/<base>/, or <base>-2, <base>-3, ... if that folder already holds a
    final video: an existing video is never overwritten."""
    for n in range(1, 1000):
        folder = VIDEOS_DIR / (base if n == 1 else f"{base}-{n}")
        if not (folder / "final_video.mp4").exists():
            return folder
    raise FileExistsError(f"no free folder for {base!r} in {VIDEOS_DIR}")


def copy_final_video(topic: str) -> None:
    """Copy the QC-approved final video to videos/<topic-folder>/final_video.mp4
    (temporary file, then rename). A copy error is reported but does not
    invalidate the published original."""
    source = out_dir / "final_video.mp4"
    target = tmp = None
    try:
        base = video_folder_name(topic, out_dir.name)
        folder = free_video_folder(base)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "final_video.mp4"
        tmp = folder / "final_video.mp4.partial"
        shutil.copy2(source, tmp)
        if target.exists():                      # appeared meanwhile: never overwrite
            raise FileExistsError(f"{target} already exists")
        os.rename(tmp, target)
        run_info["final_video_destination"] = target.as_posix()
        if folder.name != base:
            print(f"   ℹ️  videos/{base}/ already holds a video; using videos/{folder.name}/ instead")
        print(f"   🎬 Final video saved to: {target}")
    except OSError as error:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        run_info["final_video_destination"] = None
        run_info["video_copy_error"] = f"{type(error).__name__}: {error}"
        print(f"   ⚠️  Could not copy the final video to {target or VIDEOS_DIR}: {type(error).__name__}: {error}\n"
              f"      The QC-approved original is intact: {source}")


save_run_info()
current = 0

try:
    text_llm = use_text_provider(TEXT_LLM_PROVIDER)
    print(f"\nRun folder: {out_dir}  |  text model: {text_model_label()}")

    # ==========================================
    # STEP 1: VIDEO REQUIREMENTS
    # ==========================================

    user_prompt = input("\nEnter your video topic or prompt: ")
    run_info["user_prompt"] = user_prompt
    current = 1
    start(1, text_model_label())

    requirements_chain = create_video_requirements_chain()

    video_requirements = requirements_chain.invoke({
        "user_prompt": user_prompt
    })
    save_output(1, "01_video_requirements.json", video_requirements)

    # ==========================================
    # STEP 2: RESEARCH PLANNING
    # ==========================================

    current = 2
    start(2, text_model_label())

    research_planning_chain = create_research_planning_chain()

    research_plan = research_planning_chain.invoke({
        "user_request": video_requirements.model_dump_json(indent=2)
    })
    save_output(2, "02_research_plan.json", research_plan)

    # ==========================================
    # STEP 3: RESEARCH REPORT
    # ==========================================

    current = 3
    start(3, text_model_label() + " + Wikipedia")

    research_report_chain = create_research_report_chain()

    # Per the workflow, the report receives BOTH VideoRequirements and ResearchPlan
    research_report = research_report_chain.invoke({
        "video_requirements": video_requirements.model_dump_json(),
        "research_plan": research_plan.model_dump_json()
    })
    save_output(3, "03_research_report.json", research_report)

    # ==========================================
    # STEP 4: SCRIPT GENERATION
    # ==========================================

    current = 4
    start(4, text_model_label())

    script_generation_chain = create_script_generation_chain(text_llm)

    # Per the workflow, the script receives BOTH VideoRequirements and ResearchReport
    video_script = script_generation_chain.invoke({
        "video_requirements": video_requirements.model_dump_json(),
        "research_report": research_report.model_dump_json()
    })
    save_output(4, "04_video_script.json", video_script)

    # ==========================================
    # STEP 5: VISUAL STYLE GUIDE
    # ==========================================

    current = 5
    start(5, text_model_label())

    visual_style_guide_chain = create_visual_style_guide_chain(text_llm)

    # Per the workflow: VideoRequirements + ResearchReport + VideoScript
    visual_style_guide = visual_style_guide_chain.invoke({
        "video_requirements": video_requirements.model_dump_json(),
        "research_report": research_report.model_dump_json(),
        "video_script": video_script.model_dump_json()
    })
    save_output(5, "05_visual_style_guide.json", visual_style_guide)

    # ==========================================
    # STEP 6: STORYBOARD GENERATION
    # ==========================================

    current = 6
    start(6, text_model_label())

    storyboard_chain = create_storyboard_chain(text_llm)

    # Per the workflow: VideoRequirements + VideoScript + VisualStyleGuide
    storyboard = storyboard_chain.invoke({
        "video_requirements": video_requirements.model_dump_json(),
        "video_script": video_script.model_dump_json(),
        "visual_style_guide": visual_style_guide.model_dump_json()
    })
    save_output(6, "06_storyboard.json", storyboard)
    print(f"   Shots: {len(storyboard.shots)} | estimated narration: "
          f"{sum(s.estimated_duration_seconds for s in storyboard.shots):.1f} s")

    stock_state, stock_job = None, None
    if STOCK_MODE == "auto":   # M4 S1-S2: classify + search; a search error stops the run (D7)
        stock_state = stock_auto.main_search(out_dir, storyboard, video_requirements, run_info, save_run_info)

    # ==========================================
    # STEP 7: IMAGE GENERATION (opt-in)
    # ==========================================

    current = 7
    plan = plan_images(storyboard, visual_style_guide, video_requirements, out_dir,
                       provider=IMAGE_PROVIDER)
    if GENERATE_IMAGES:
        start(7, f"{IMAGE_PROVIDER} / {IMAGE_MODEL}",
              f"Shots: {len(storyboard.shots)} | to generate: {plan['n_generate']} | "
              f"to skip (existing): {len(plan['skip'])} | estimated ${plan['estimated_cost_usd']:.2f}")
        generate_images(storyboard, visual_style_guide, video_requirements, out_dir,
                        image_generator(IMAGE_PROVIDER, video_requirements.orientation),
                        provider=IMAGE_PROVIDER)
        problems = validate_run(out_dir, storyboard, video_requirements.orientation)
        show(7, load_json("manifest.json"),
             f"\n   Images: {len(list((out_dir / 'images').glob('SHOT_*.*')))} in {out_dir / 'images'}",
             f"   Manifest: {out_dir / 'manifest.json'}",
             f"   Image check: {'OK' if not problems else problems}")
        if problems:
            raise RuntimeError(f"image check failed: {problems}")
        finish(7, output="images/ + manifest.json")
    else:
        finish(7, "skipped", note="GENERATE_IMAGES = False (no images were made)")

    # ==========================================
    # STEP 8: AUDIO GENERATION (opt-in)
    # ==========================================

    current = 8
    audio_plan = plan_audio(storyboard, out_dir, provider=TTS_PROVIDER, voice=TTS_VOICE)
    if GENERATE_AUDIO:
        start(8, f"{TTS_PROVIDER} / {TTS_PROVIDERS[TTS_PROVIDER]['model']} / voice {TTS_VOICE}",
              f"Shots: {len(storyboard.shots)} | to generate: {audio_plan['n_generate']} | "
              f"to skip (existing): {len(audio_plan['skip'])} | ~{audio_plan['estimated_audio_seconds']} s | "
              f"estimated ${audio_plan['estimated_cost_usd']:.4f} if billed")
        generate_audio(storyboard, out_dir, tts_generator(TTS_PROVIDER, TTS_VOICE),
                       provider=TTS_PROVIDER, voice=TTS_VOICE)
        audio_problems = validate_audio_run(out_dir, storyboard)
        audio_manifest = load_json("audio_manifest.json")
        measured = sum(e["measured_duration_seconds"] or 0 for e in audio_manifest["shots"].values())
        show(8, audio_manifest,
             f"\n   Audio clips: {len(list((out_dir / 'audio').glob('SHOT_*.wav')))} in {out_dir / 'audio'}",
             f"   Total measured narration: {measured:.2f} s",
             f"   Manifest: {out_dir / 'audio_manifest.json'}",
             f"   Audio check: {'OK' if not audio_problems else audio_problems}")
        if audio_problems:
            raise RuntimeError(f"audio check failed: {audio_problems}")
        finish(8, output="audio/ + audio_manifest.json")
    else:
        finish(8, "skipped", note="GENERATE_AUDIO = False (no audio was made)")

    # ==========================================
    # STEP 9: SHOT SYNCHRONIZATION (offline, no API calls)
    # ==========================================

    current = 9
    if (out_dir / "manifest.json").is_file() and (out_dir / "audio_manifest.json").is_file():
        start(9, "local Python (no API calls)")
        sync = synchronize(storyboard, visual_style_guide, video_requirements, out_dir)
        show(9, sync, f"\n   Shots: {sync['n_shots']} | total: {sync['total_duration_seconds']} s",
             f"   Saved: {out_dir / 'sync_manifest.json'}")
        finish(9, output="sync_manifest.json")
    else:
        finish(9, "skipped", note="images and/or audio not generated")

    if stock_state is not None and (out_dir / "sync_manifest.json").is_file():
        # M4 S3-S4: automatic choice + M2 download; problems fall back to AI images (U1)
        stock_job = stock_auto.main_select(out_dir, stock_state, run_info, save_run_info)

    # ==========================================
    # STEP 10: VIDEO ASSEMBLY & QC (opt-in, local FFmpeg)
    # ==========================================

    current = 10
    if not ASSEMBLE_VIDEO:
        finish(10, "skipped", note="ASSEMBLE_VIDEO = False (no video was made)")
    elif not (out_dir / "sync_manifest.json").is_file():
        finish(10, "skipped", note="no sync_manifest.json")
    else:
        start(10, "local FFmpeg (no API calls)", "Rendering clips, joining, encoding, then automated QC...")
        if stock_job is None:
            qc = assemble_video(storyboard, visual_style_guide, video_requirements, out_dir,
                                environment_effects=ENVIRONMENT_EFFECTS)
        else:                  # M4 auto: M3-C stock path with the automatically chosen clips
            qc = assemble_video(storyboard, visual_style_guide, video_requirements, out_dir,
                                environment_effects=ENVIRONMENT_EFFECTS, stock_selection=stock_job)
        if stock_state is not None:
            stock_auto.main_finalise(out_dir, stock_state, run_info, save_run_info)
        run_info["final_video"] = (out_dir / "final_video.mp4").as_posix()
        show(10, qc, f"\n   QC: {'PASSED' if qc['passed'] else 'FAILED'} "
                     f"({sum(c['passed'] for c in qc['checks'])}/{len(qc['checks'])} checks)",
             f"   Final video: {out_dir / 'final_video.mp4'}",
             f"   QC report: {out_dir / 'qc_report.json'}  |  log: {out_dir / 'assembly_log.txt'}",
             "   Manual review still needed: watch and listen to the video.")
        copy_final_video(video_requirements.topic)   # only reached when Pipeline 10 published a QC-passed video
        finish(10, output="final_video.mp4 + qc_report.json")

    run_info["status"] = "completed"

except (Exception, ProviderError) as e:
    print(f"\n❌ Pipeline {current} FAILED" if current else "\n❌ Run FAILED before Pipeline 1")
    print(f"   {type(e).__name__}: {e}")
    print("\nFull error:")
    print("".join(traceback.format_exception(e)))
    print("Workflow stopped. Completed outputs are kept in", out_dir)
    if current:
        fail(current, f"{type(e).__name__}: {e}")
    else:
        run_info["status"], run_info["error"] = "failed", f"{type(e).__name__}: {e}"

finally:
    run_info["end_time"] = datetime.now().isoformat(timespec="seconds")
    save_run_info()
    print(f"\nRun status: {run_info['status']}  |  details: {out_dir / 'run_info.json'}")

