"""Pipeline 10 - Video Assembly & QC (V1). Local FFmpeg only: no API calls.

Workflow nodes: FFmpeg Image Animation -> Animated Clips -> Transition
Processing -> (Audio Mixer: narration only in V1) -> Join -> Video Assembly.

Input: a run folder whose sync_manifest.json (Pipeline 9) is current for the
given storyboard. Output (only after every QC check passes):
    output/<run>/final_video.mp4      H.264 + AAC, 1280x720, 16:9, 30 fps
    output/<run>/clips/SHOT_###.mp4   one silent animated clip per shot
    output/<run>/qc_report.json       automated checks + manual-review list
                                      (+ subtitle timing statistics)
    output/<run>/subtitles.json       the burned-in Hindi captions (text, times, shot IDs)
    output/<run>/assembly_log.txt     FFmpeg commands and results
Work files go to output/<run>/_assembly_work/ and are always removed. A
failed run raises AssemblyError and never replaces an existing final video.
Source images, WAVs and manifests are only read.

Timing (source of truth: sync_manifest.json, i.e. measured narration):
  - Frame boundaries come from the cumulative end times, rounded once each:
    boundary_i = round(end_time_i * fps); the last boundary is rounded UP so
    narration is never cut. Error stays under half a frame and never adds up.
  - A crossfade/fade into the next shot starts exactly at the boundary; the
    outgoing clip is rendered `transition_frames` longer, so transitions do not
    shorten the video. The transition after the final shot is ignored.
  - Narration = the WAVs concatenated unchanged (resampled for AAC), padded
    with silence to the exact video length.
  - Hindi subtitles (pipelines/subtitles.py) are burned in by the final encode,
    timed from pauses in each shot's WAV inside the shot's measured window.

M3 stock video (opt-in: stock_selection=<M2 job folder>; default None = image-only,
unchanged): pipelines/stock_video_integration.py validates the job and decides per
shot_id. A stock shot is rendered by stock_clip_command (same frame count, 1280x720,
30 fps, silent, no camera move or effects); if FFmpeg fails on it, the shot is
rendered from its own image instead. The outcome is published as visual_assets.json.
"""

import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import get_args

from pipelines.image_generation import crop_16x9, image_info
from pipelines.shot_synchronization import (
    SyncError, load_sync_manifest, storyboard_hash, sync_manifest_problems, synchronize,
)
from pipelines.environment_effects import effects_graph, load_or_create_plan, plan_problems
from pipelines.storyboard_generation import split_sentences
from pipelines.subtitles import (ass_document, ass_filter, build_subtitles, font_check, speech_pauses,
                                 subtitle_problems)
from pipelines.video_qc import MANUAL_REVIEW, run_qc
from schemas.storyboard_schema import CameraMovement, Storyboard, Transition
from schemas.video_requirements_schema import VideoRequirements
from schemas.visual_style_guide_schema import VisualStyleGuide

WIDTH, HEIGHT, FPS = 1280, 720, 30          # workflow: 1280x720 16:9; 30 fps (approved)
UPSCALE = 2                                 # zoompan works on 2560x1440 for smoother motion
MAX_ZOOM = 1.15                             # zoom range / pan margin; never < 1 (no borders)
# Phase 1 animations (storyboard `animation` field)
FOCUS_ZOOM = 1.25                           # push_to_focus / pull_back_reveal
SEQUENCE_ZOOM = 1.2                         # focus_sequence
DRIFT_ZOOM = (1.10, 1.18)                   # slow_drift between 2+ focus points (start, end)
PAUSE_SNAP_SECONDS = 0.8                    # snap estimated sentence starts to a pause this close
SILENCE_FILTER = "silencedetect=noise=-35dB:d=0.25"
TRANSITION_SECONDS = 0.5
XFADE = {"crossfade": "fade", "fade": "fadeblack"}   # "cut" and "none" are hard cuts
CLIP_CRF, CLIP_PRESET = 12, "veryfast"      # near-lossless intermediate clips
CRF, PRESET = 20, "medium"                  # final H.264 encode
AUDIO_RATE, AUDIO_BITRATE = 48000, "128k"   # AAC, mono (narration is mono)
MIN_FREE_BYTES = 1_000_000_000
FFMPEG_TIMEOUT_SECONDS = 1800

FINAL_NAME, CLIPS_DIR, WORK_DIR = "final_video.mp4", "clips", "_assembly_work"
QC_REPORT, LOG_NAME = "qc_report.json", "assembly_log.txt"
SUBTITLES_NAME, SUBTITLES_ASS = "subtitles.json", "subtitles.ass"   # burned-in Hindi captions
REQUIRED_FILTERS = ("crop", "scale", "zoompan", "format", "setsar", "settb", "fps", "xfade",
                    "concat", "aresample", "apad", "ass")
REQUIRED_ENCODERS = ("libx264", "aac")
CAMERA_MOVES = get_args(CameraMovement)
TRANSITIONS = get_args(Transition)
# M3 stock video (opt-in, stock_selection=<M2 job folder>; off = unchanged image-only P10)
STOCK_FILTERS = ("tpad",)                   # needed only when stock clips are rendered
STOCK_PAD_SECONDS = 0.1                     # last-frame safety margin; -frames:v cuts it off unless
                                            # frame-rate rounding left the clip a frame short
STOCK_MANUAL_REVIEW = [
    "Stock clips show what their narration describes and sit well next to the generated images",
    "Stock footage has no visible text, logos or watermarks competing with the subtitles",
    "Stock motion looks smooth after the conversion to 30 fps (no stutter); held last frames are not distracting",
]


class AssemblyError(RuntimeError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("video assembly stopped:\n  - " + "\n  - ".join(problems))


# ---------------- FFmpeg location (no installs, no global Python packages) ----------------

def find_ffmpeg() -> tuple[str | None, str | None]:
    """(path, problem). FFMPEG_PATH in .env/environment, else `ffmpeg` on PATH."""
    from dotenv import load_dotenv
    load_dotenv()
    configured = os.getenv("FFMPEG_PATH")
    if configured:
        return (configured, None) if Path(configured).is_file() else \
            (None, f"FFMPEG_PATH is set but the file does not exist: {configured}")
    found = shutil.which("ffmpeg")
    return (found, None) if found else \
        (None, "FFmpeg not found: set FFMPEG_PATH in .env or put ffmpeg on PATH")


def find_ffprobe(ffmpeg: str | None) -> str | None:
    """Reported only; QC does not need ffprobe."""
    if os.getenv("FFPROBE_PATH") and Path(os.getenv("FFPROBE_PATH")).is_file():
        return os.getenv("FFPROBE_PATH")
    if ffmpeg:
        sibling = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
        if sibling.is_file():
            return str(sibling)
    return shutil.which("ffprobe")


def run_ffmpeg(ffmpeg: str, args: list[str], timeout: int = FFMPEG_TIMEOUT_SECONDS):
    """One FFmpeg process: argument list (no shell), output captured, no retries."""
    return subprocess.run([ffmpeg, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def ffmpeg_capability_problems(ffmpeg: str) -> list[str]:
    try:
        filters = run_ffmpeg(ffmpeg, ["-hide_banner", "-filters"], 60).stdout
        encoders = run_ffmpeg(ffmpeg, ["-hide_banner", "-encoders"], 60).stdout
    except (OSError, subprocess.SubprocessError) as error:
        return [f"FFmpeg could not be run: {type(error).__name__}: {error}"]
    names = lambda text: {line.split()[1] for line in text.splitlines() if len(line.split()) > 1}
    missing = [f for f in REQUIRED_FILTERS if f not in names(filters)]
    missing += [e for e in REQUIRED_ENCODERS if e not in names(encoders)]
    return [f"FFmpeg lacks required filters/encoders: {missing}"] if missing else []


# ---------------- Planning (pure, deterministic) ----------------

def boundary_frames(sync: dict, fps: int = FPS) -> list[int]:
    """Frame index where each shot starts, plus the total. Integer-millisecond
    arithmetic; each boundary rounded once (half up), the last rounded up."""
    shots = sync["shots"]
    ends_ms = [round(s["end_time_seconds"] * 1000) for s in shots]
    bounds = [0] + [(ms * fps + 500) // 1000 for ms in ends_ms[:-1]]
    total_ms = round(sync["total_duration_seconds"] * 1000)
    bounds.append(-(-(total_ms * fps) // 1000))          # ceil: never cut narration
    return bounds


def camera_expressions(move: str, frames: int, max_zoom: float = MAX_ZOOM) -> dict:
    """zoompan z/x/y expressions (also valid Python arithmetic, for tests). `on` is
    the output frame number, iw/ih the (upscaled) input size, zoom the current zoom.
    Linear motion across the whole clip; zoom >= 1 and x/y inside the image."""
    if move not in CAMERA_MOVES:
        raise ValueError(f"unknown camera movement: {move!r}")
    p = f"on/{max(frames - 1, 1)}"
    dz = round(max_zoom - 1, 4)
    cx, cy = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    return {
        "zoom_in": {"z": f"1+{dz}*{p}", "x": cx, "y": cy},
        "zoom_out": {"z": f"{1 + dz}-{dz}*{p}", "x": cx, "y": cy},
        "pan_left": {"z": f"{1 + dz}", "x": f"(iw-iw/zoom)*(1-{p})", "y": cy},
        "pan_right": {"z": f"{1 + dz}", "x": f"(iw-iw/zoom)*{p}", "y": cy},
        "pan_up": {"z": f"{1 + dz}", "x": cx, "y": f"(ih-ih/zoom)*(1-{p})"},
        "pan_down": {"z": f"{1 + dz}", "x": cx, "y": f"(ih-ih/zoom)*{p}"},
        "static": {"z": "1", "x": "0", "y": "0"},
    }[move]


# ---------------- Phase 1: sentence beats + eased, focus-aware animation (pure) ----------------

def detect_pauses(ffmpeg: str, wav: Path) -> list[tuple[float, float]]:
    """(start, end) of the pauses in a narration WAV (FFmpeg silencedetect; reads only).
    Any failure returns [] so timing falls back to estimates."""
    try:
        text = run_ffmpeg(ffmpeg, ["-hide_banner", "-i", str(wav), "-af", SILENCE_FILTER,
                                   "-f", "null", "-"], 120).stderr
    except (OSError, subprocess.SubprocessError):
        return []
    starts = [float(v) for v in re.findall(r"silence_start: (-?[\d.]+)", text or "")]
    ends = [float(v) for v in re.findall(r"silence_end: (-?[\d.]+)", text or "")]
    return list(zip(starts, ends))


def sentence_start_frames(sentences: list[str], duration: float,
                          pauses: list[tuple[float, float]], fps: int = FPS) -> list[int]:
    """Frame (from the shot start) where each sentence starts. Estimated from each
    sentence's share of the text, then snapped to the end of the nearest pause
    within PAUSE_SNAP_SECONDS (comma pauses further away are ignored)."""
    total = sum(len(s) for s in sentences) or 1
    starts, done = [0.0], 0
    for sentence in sentences[:-1]:
        done += len(sentence)
        estimate = duration * done / total
        near = [p for p in pauses if abs((p[0] + p[1]) / 2 - estimate) <= PAUSE_SNAP_SECONDS]
        t = min(near, key=lambda p: abs((p[0] + p[1]) / 2 - estimate))[1] if near else estimate
        starts.append(min(max(t, starts[-1] + 0.3), max(duration - 0.3, starts[-1] + 0.3)))
    return [round(t * fps) for t in starts]


def centred(z: float, c: float) -> float:
    """Keep the view (1/z of the frame) inside the image when centred on c."""
    half = 0.5 / z
    return round(min(max(c, half), 1 - half), 4)


def animation_keyframes(animation: str, frames: int, fps: int = FPS,
                        focus_points: list = (), beats: list = (), beat_frames: list = ()) -> list:
    """[(frame, zoom, centre_x, centre_y), ...] from frame 0 to frames-1; values
    between keyframes are eased (smoothstep). Centres are fractions of the image."""
    last = max(frames - 1, 1)
    points = {label.strip().lower(): (x, y) for label, x, y in focus_points}
    first = (focus_points[0][1], focus_points[0][2]) if focus_points else (0.5, 0.5)
    hold = min(round(0.5 * fps), last // 6)

    def key(f, z, p):
        return (int(f), round(z, 4), centred(z, p[0]), centred(z, p[1]))

    if animation == "push_to_focus":
        keys = [key(0, 1.0, (0.5, 0.5)), key(hold, 1.0, (0.5, 0.5)),
                key(max(hold + 1, round(0.85 * last)), FOCUS_ZOOM, first), key(last, FOCUS_ZOOM, first)]
    elif animation == "pull_back_reveal":
        keys = [key(0, FOCUS_ZOOM, first), key(max(1, round(0.15 * last)), FOCUS_ZOOM, first),
                key(max(2, round(0.9 * last)), 1.0, (0.5, 0.5)), key(last, 1.0, (0.5, 0.5))]
    elif animation == "focus_sequence":
        order = [(x, y) for _, x, y in focus_points] or [(0.5, 0.5)]
        n = max(len(beat_frames), 1)
        if beats:  # focus point per sentence; unnamed sentences keep the previous one
            chosen = {b[0]: points.get(b[1].strip().lower(), first) for b in beats}
            seq, current = [], chosen.get(1, first)
            for s in range(1, n + 1):
                current = chosen.get(s, current)
                seq.append(current)
            changes = [(beat_frames[i], seq[i - 1], seq[i]) for i in range(1, n) if seq[i] != seq[i - 1]]
        elif n >= 2:  # one focus point per sentence, in order
            seq = [order[min(i, len(order) - 1)] for i in range(n)]
            changes = [(beat_frames[i], seq[i - 1], seq[i]) for i in range(1, n) if seq[i] != seq[i - 1]]
        else:  # one sentence: share the shot evenly between the focus points
            seq = order
            changes = [(round(last * i / len(order)), order[i - 1], order[i]) for i in range(1, len(order))]
        keys, half = [key(0, SEQUENCE_ZOOM, seq[0])], max(1, round(0.6 * fps))  # 1.2 s eased move
        for frame, a, b in changes:
            start, end = max(keys[-1][0] + 1, frame - half), min(last, frame + half)
            if end > start:
                keys += [key(start, SEQUENCE_ZOOM, a), key(end, SEQUENCE_ZOOM, b)]
        if keys[-1][0] < last:
            keys.append((last, *keys[-1][1:]))
    elif animation == "slow_drift" and len(focus_points) >= 2:
        # Two or more subjects: drift from the first focus point towards the last
        # (P6 lists them in narration order), slowly and eased. The zoom gives the
        # room to travel; the framing clamp keeps the view inside the image.
        end = (focus_points[-1][1], focus_points[-1][2])
        keys = [key(0, DRIFT_ZOOM[0], first), key(last, DRIFT_ZOOM[1], end)]
    elif animation == "slow_drift":  # one subject: unchanged
        target = (0.5 + 0.5 * (first[0] - 0.5), 0.5 + 0.5 * (first[1] - 0.5))
        keys = [key(0, 1.05, (0.5, 0.5)), key(last, 1.12, target)]
    elif animation == "static_hold":
        keys = [key(0, 1.0, (0.5, 0.5)), key(last, 1.03, (0.5, 0.5))]
    else:
        raise ValueError(f"unknown animation: {animation!r}")
    out = []
    for k in keys:  # strictly increasing frames
        if not out or k[0] > out[-1][0]:
            out.append(k)
    return out


def eased_expression(keys: list, index: int) -> str:
    """Piecewise smoothstep expression of keyframe value `index` over the output
    frame number `on` (valid FFmpeg expression; also plain arithmetic for tests)."""
    def segment(a, b):
        f0, v0, f1, v1 = a[0], a[index], b[0], b[index]
        if v0 == v1:
            return f"{v0}"
        p = f"((on-{f0})/{f1 - f0})"
        return f"({v0}+({round(v1 - v0, 4)})*{p}*{p}*(3-2*{p}))"
    expr = f"{keys[-1][index]}"
    for a, b in reversed(list(zip(keys, keys[1:]))):
        expr = f"if(lt(on,{b[0]}),{segment(a, b)},{expr})"
    return f"if(lt(on,{keys[0][0]}),{keys[0][index]},{expr})" if keys[0][0] > 0 else expr


def animation_expressions(shot: dict, fps: int = FPS) -> dict:
    """zoompan z/x/y for a Phase 1 shot; x/y are clamped so the view stays inside the image."""
    keys = animation_keyframes(shot["animation"], shot["render_frames"], fps, shot.get("focus_points", []),
                               shot.get("beats", []), shot.get("beat_frames", []))
    cx, cy = eased_expression(keys, 2), eased_expression(keys, 3)
    return {"z": eased_expression(keys, 1),
            "x": f"max(0,min(iw-iw/zoom,{cx}*iw-iw/zoom/2))",
            "y": f"max(0,min(ih-ih/zoom,{cy}*ih-ih/zoom/2))"}


def plan_assembly(sync: dict, run_dir: Path, fps: int = FPS,
                  transition_seconds: float = TRANSITION_SECONDS, storyboard: Storyboard | None = None,
                  pauses: dict | None = None) -> dict:
    """Everything needed to render, from sync_manifest.json. plan['problems'] lists
    anything that makes the plan unusable."""
    run_dir = Path(run_dir)
    shots, problems = sync["shots"], []
    by_id = {s.shot_id: s for s in storyboard.shots} if storyboard is not None else {}
    bounds = boundary_frames(sync, fps)
    t_frames = round(transition_seconds * fps)
    planned = []
    for i, s in enumerate(shots):
        last = i == len(shots) - 1
        if s.get("camera_move") not in CAMERA_MOVES:
            problems.append(f"{s['shot_id']}: unknown camera movement {s.get('camera_move')!r}")
        if s.get("transition") not in TRANSITIONS:
            problems.append(f"{s['shot_id']}: unknown transition {s.get('transition')!r}")
        xfade = None if last else XFADE.get(s.get("transition"))
        frames = bounds[i + 1] - bounds[i]
        info = None
        image = run_dir / s["image_path"]
        if image.is_file():
            info = image_info(image.read_bytes())
        if not info:
            problems.append(f"{s['shot_id']}: image cannot be read ({s['image_path']})")
        planned.append({
            "shot_id": s["shot_id"], "image": s["image_path"], "audio": s["audio_path"],
            "camera_move": s.get("camera_move"),
            "transition": s.get("transition"),
            "transition_applied": "ignored (final shot)" if last else (xfade or "cut"),
            "start_frame": bounds[i], "end_frame": bounds[i + 1], "frames": frames,
            "render_frames": frames + (t_frames if xfade else 0),
            "image_size": [info[1], info[2]] if info else None,
            "crop": list(crop_16x9(info[1], info[2], "landscape")) if info else None,
        })
        if xfade and (t_frames >= frames or t_frames >= bounds[i + 2] - bounds[i + 1]):
            problems.append(f"{s['shot_id']}: {transition_seconds} s transition is not shorter "
                            "than the shots it joins")
        board_shot = by_id.get(s["shot_id"])
        if board_shot is not None and board_shot.animation:  # Phase 1 shot: planned animation + beats
            sentences = split_sentences(board_shot.narration_segment)
            planned[-1].update(
                animation=board_shot.animation,
                focus_points=[(f.label, f.x, f.y) for f in board_shot.focus_points],
                beats=[(b.sentence, b.focus) for b in board_shot.beats],
                beat_frames=sentence_start_frames(sentences, s["duration_seconds"],
                                                  (pauses or {}).get(s["shot_id"], []), fps))
    joins = [{"from": a["shot_id"], "to": b["shot_id"],
              "type": XFADE.get(a["transition"]) or "cut",
              "offset_seconds": round(b["start_frame"] / fps, 6)}
             for a, b in zip(planned, planned[1:])]
    return {"fps": fps, "width": WIDTH, "height": HEIGHT, "transition_seconds": transition_seconds,
            "transition_frames": t_frames, "total_frames": bounds[-1],
            "video_seconds": round(bounds[-1] / fps, 6),
            "narration_seconds": sync["total_duration_seconds"],
            "shots": planned, "joins": joins, "problems": problems}


# ---------------- FFmpeg commands (pure) ----------------

def clip_command(shot: dict, image_path: Path, out_path: Path, fps: int = FPS) -> list[str]:
    """Still image -> silent animated clip: centre 16:9 crop, 2x upscale, zoompan."""
    w, h = shot["image_size"]
    cw, ch = shot["crop"]
    # Phase 1 shots use their planned eased animation; older storyboards the 7 linear moves
    cam = (animation_expressions(shot, fps) if shot.get("animation")
           else camera_expressions(shot["camera_move"], shot["render_frames"]))
    vf = (f"crop={cw}:{ch}:{(w - cw) // 2}:{(h - ch) // 2},"
          # out_range=tv: JPEGs are full range (yuvj420p); convert to standard
          # limited-range yuv420p, which every player handles.
          f"scale={WIDTH * UPSCALE}:{HEIGHT * UPSCALE}:flags=lanczos:out_range=tv,"
          f"zoompan=z='{cam['z']}':x='{cam['x']}':y='{cam['y']}':d=1:s={WIDTH}x{HEIGHT}:fps={fps},"
          f"format=yuv420p,setsar=1")
    if shot.get("effects"):  # Phase 2A: environmental effects after the camera move
        lines, final = effects_graph(shot["effects"], "cam", WIDTH, HEIGHT, fps, shot["render_frames"])
        graph = ";".join([f"[0:v]{vf}[cam]", *lines, f"[{final}]format=yuv420p,setsar=1[clip]"])
        return ["-hide_banner", "-y", "-loop", "1", "-framerate", str(fps), "-i", str(image_path),
                "-filter_complex", graph, "-map", "[clip]", "-frames:v", str(shot["render_frames"]),
                "-r", str(fps), "-c:v", "libx264", "-preset", CLIP_PRESET, "-crf", str(CLIP_CRF),
                "-pix_fmt", "yuv420p", "-an", str(out_path)]
    return ["-hide_banner", "-y", "-loop", "1", "-framerate", str(fps), "-i", str(image_path),
            "-vf", vf, "-frames:v", str(shot["render_frames"]), "-r", str(fps),
            "-c:v", "libx264", "-preset", CLIP_PRESET, "-crf", str(CLIP_CRF),
            "-pix_fmt", "yuv420p", "-an", str(out_path)]


def stock_clip_command(shot: dict, source_path: Path, out_path: Path, fps: int = FPS) -> list[str]:
    """Approved stock MP4 -> silent clip with the same contract as clip_command: exactly
    render_frames frames, 1280x720, `fps`, yuv420p, SAR 1:1. Plays from 0 s (D6), scales to
    cover 1280x720 and centre-crops (no bars), converts the frame rate by dropping/duplicating
    frames (no interpolation, never slowed down or looped), holds the last frame for the
    planned shortfall (<= 1 s, D2). No camera move, no Phase 1 animation, no effects (D3).
    Only the first video stream is mapped and -an is set: stock audio never leaves this step."""
    stock = shot["stock"]
    hold = stock["hold_seconds"] if stock["duration_policy"] == "hold_last_frame" else 0.0
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos:out_range=tv,"
          f"crop={WIDTH}:{HEIGHT},fps={fps},"
          f"tpad=stop_mode=clone:stop_duration={round(hold + STOCK_PAD_SECONDS, 3)},"
          f"format=yuv420p,setsar=1")
    return ["-hide_banner", "-y", "-ss", "0", "-i", str(source_path), "-map", "0:v:0",
            "-vf", vf, "-frames:v", str(shot["render_frames"]), "-r", str(fps),
            "-c:v", "libx264", "-preset", CLIP_PRESET, "-crf", str(CLIP_CRF),
            "-pix_fmt", "yuv420p", "-an", str(out_path)]


def final_command(plan: dict, clip_paths: list[Path], audio_paths: list[Path],
                  out_path: Path, subtitles_path: Path | None = None) -> list[str]:
    """Join clips (xfade / concat) + concatenated narration -> H.264/AAC MP4.
    With subtitles_path, the Hindi captions (ASS) are burned in last, on the joined
    video (after camera moves, effects and transitions), in this same encode."""
    n, fps = len(clip_paths), plan["fps"]
    # settb=AVTB: concat outputs a 1/1000000 timebase, and xfade refuses inputs whose
    # timebases differ, so every clip is put on the same timebase first.
    graph = [f"[{i}:v]fps={fps},format=yuv420p,setsar=1,settb=AVTB[v{i}]" for i in range(n)]
    current = "v0"
    for j, join in enumerate(plan["joins"]):
        out = f"j{j}"
        if join["type"] == "cut":
            graph.append(f"[{current}][v{j + 1}]concat=n=2:v=1:a=0[{out}]")
        else:
            graph.append(f"[{current}][v{j + 1}]xfade=transition={join['type']}:"
                         f"duration={plan['transition_seconds']}:offset={join['offset_seconds']}[{out}]")
        current = out
    if subtitles_path is not None:
        graph.append(f"[{current}]{ass_filter(subtitles_path)}[subs]")
        current = "subs"
    graph.append("".join(f"[{n + i}:a]" for i in range(n))
                 + f"concat=n={n}:v=0:a=1,aresample={AUDIO_RATE},"
                   f"apad=whole_dur={plan['video_seconds']}[aout]")
    args = ["-hide_banner", "-y"]
    for path in [*clip_paths, *audio_paths]:
        args += ["-i", str(path)]
    return args + ["-filter_complex", ";".join(graph), "-map", f"[{current}]", "-map", "[aout]",
                   "-frames:v", str(plan["total_frames"]), "-r", str(fps),
                   "-c:v", "libx264", "-preset", PRESET, "-crf", str(CRF), "-profile:v", "high",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE),
                   "-ac", "1", "-movflags", "+faststart", str(out_path)]


# ---------------- Validation (before any rendering) ----------------

def assembly_problems(storyboard: Storyboard, guide: VisualStyleGuide,
                      requirements: VideoRequirements, run_dir: Path,
                      check_ffmpeg: bool = True, environment_effects: bool = False,
                      stock_selection=None) -> tuple[list[str], dict | None, dict | None, str | None]:
    """(problems, sync manifest, plan, ffmpeg path). Empty problems = ready to render.
    stock_selection (M3, opt-in): an M2 job folder; None keeps the image-only behaviour."""
    run_dir = Path(run_dir)
    problems, plan, ffmpeg = [], None, None
    try:
        sync = load_sync_manifest(run_dir)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return [f"sync_manifest.json is not valid JSON: {error}"], None, None, None
    if not sync:
        return ["sync_manifest.json is missing: run Pipeline 9 first"], None, None, None
    problems += [f"sync manifest: {p}" for p in sync_manifest_problems(sync)]
    if problems:
        return problems, sync, None, None
    if sync.get("storyboard_hash") != storyboard_hash(storyboard):
        problems.append("sync_manifest.json was made for a different storyboard (storyboard_hash mismatch)")
    if requirements.orientation != "landscape":
        problems.append(f"V1 assembles 1280x720 landscape only, not {requirements.orientation}")
    ids = [s["shot_id"] for s in sync["shots"]]
    try:
        rebuilt = synchronize(storyboard, guide, requirements, run_dir, ids, write=False)
        if rebuilt != sync:
            problems.append("sync_manifest.json is stale or was edited: re-run Pipeline 9")
    except SyncError as error:
        problems += [f"inputs: {p}" for p in error.problems]
    if check_ffmpeg:
        ffmpeg, problem = find_ffmpeg()
        problems += [problem] if problem else ffmpeg_capability_problems(ffmpeg)
        free = shutil.disk_usage(run_dir).free
        if free < MIN_FREE_BYTES:
            problems.append(f"only {free // 2**20} MB free disk space (need {MIN_FREE_BYTES // 2**20} MB)")
    # Sentence pauses (local FFmpeg, read-only) for Phase 1 shots with 2+ sentences;
    # without FFmpeg the sentence beats use the text-share estimate only.
    pauses = {}
    if ffmpeg and not problems:
        board = {s.shot_id: s for s in storyboard.shots}
        for s in sync["shots"]:
            shot = board.get(s["shot_id"])
            if shot is not None and shot.animation and len(split_sentences(shot.narration_segment)) > 1:
                pauses[s["shot_id"]] = detect_pauses(ffmpeg, run_dir / s["audio_path"])
    plan = plan_assembly(sync, run_dir, storyboard=storyboard, pauses=pauses)
    problems += plan["problems"]
    # Burned-in Hindi subtitles: caption timing from real pauses in every shot's WAV
    # (local FFmpeg, read-only); without FFmpeg the boundaries are estimated.
    if not problems:
        speech = {s["shot_id"]: speech_pauses(ffmpeg, run_dir / s["audio_path"]) if ffmpeg else None
                  for s in sync["shots"]}
        plan["subtitles"] = build_subtitles(storyboard, sync, speech)
        problems += [f"subtitles: {p}" for p in subtitle_problems(plan["subtitles"], storyboard, sync)]
    if environment_effects and not problems:  # Phase 2A (off by default)
        effects_plan, created = load_or_create_plan(run_dir, storyboard)
        plan_errors = plan_problems(effects_plan, [s.shot_id for s in storyboard.shots])
        problems += plan_errors
        if not plan_errors:
            plan["effects_plan"] = {"file": "effects_plan.json", "created": created}
            for shot in plan["shots"]:
                effects = effects_plan["shots"].get(shot["shot_id"]) or []
                if effects:
                    shot["effects"] = effects
    if stock_selection is not None and not problems:
        problems += attach_stock_plan(plan, storyboard, sync, run_dir, stock_selection, ffmpeg)
    return problems, sync, plan, ffmpeg


def attach_stock_plan(plan: dict, storyboard: Storyboard, sync: dict, run_dir: Path, stock_selection,
                      ffmpeg: str | None) -> list[str]:
    """M3: the M3-B visual plan (validated, read-only) decides per shot_id whether the shot
    renders its approved stock clip; problems stop the run before anything is rendered."""
    from pipelines import stock_video_integration as si   # lazy: that module imports this one
    try:
        visual = si.build_visual_plan(run_dir, storyboard, sync, stock_selection, ffmpeg=ffmpeg)
    except si.IntegrationError as error:
        return [f"stock video: {p}" for p in error.problems]
    problems = []
    if ffmpeg:
        try:
            listed = run_ffmpeg(ffmpeg, ["-hide_banner", "-filters"], 60).stdout
        except (OSError, subprocess.SubprocessError) as error:
            return [f"FFmpeg could not be run: {type(error).__name__}: {error}"]
        names = {line.split()[1] for line in listed.splitlines() if len(line.split()) > 1}
        missing = [f for f in STOCK_FILTERS if f not in names]
        if missing:
            problems.append(f"FFmpeg lacks filters needed for stock clips: {missing}")
    root = si.rv._root()
    for shot, v in zip(plan["shots"], visual["shots"]):
        if shot["shot_id"] != v["shot_id"] or shot["render_frames"] != v["required_frames"]:
            problems.append(f"{shot['shot_id']}: stock plan does not match the assembly plan")
            continue
        if v["planned"]["visual"] != "stock_video":
            continue
        shot.update(visual="stock_video", stock=v["stock"], stock_file=str(root / v["stock"]["local_path"]))
        if shot.get("effects"):              # D3: no Phase 2A on stock; kept for an image fallback
            shot["image_effects"] = shot.pop("effects")
    if len(plan["shots"]) != len(visual["shots"]):
        problems.append("stock plan and assembly plan have different shots")
    plan["visual_assets"] = visual
    return problems


def image_shot(shot: dict) -> dict:
    """The image-only version of a stock shot (render-time fallback, D5): its own P7 image,
    Phase 1 / camera move and its planned Phase 2A effects, exactly like any image shot."""
    plain = {k: v for k, v in shot.items() if k not in ("visual", "stock", "stock_file", "image_effects")}
    if shot.get("image_effects"):
        plain["effects"] = shot["image_effects"]
    return plain


# ---------------- Assembly ----------------

def assemble_video(storyboard: Storyboard, guide: VisualStyleGuide,
                   requirements: VideoRequirements, run_dir: Path,
                   environment_effects: bool = False, stock_selection=None) -> dict:
    """Validate, render, QC, then publish. Returns the QC report. Raises
    AssemblyError (nothing published, previous final video untouched).
    stock_selection (M3, opt-in): M2 job folder whose approved clips replace their own
    shots' images; None (default) = image-only, unchanged."""
    run_dir = Path(run_dir)
    problems, sync, plan, ffmpeg = assembly_problems(storyboard, guide, requirements, run_dir,
                                                     environment_effects=environment_effects,
                                                     stock_selection=stock_selection)
    if problems:
        raise AssemblyError(problems)

    work = run_dir / WORK_DIR
    shutil.rmtree(work, ignore_errors=True)            # only our own work folder
    (work / CLIPS_DIR).mkdir(parents=True)
    log = []

    def ffmpeg_step(label: str, args: list[str], output: Path):
        log.append(f"$ ffmpeg {' '.join(args)}")
        try:
            result = run_ffmpeg(ffmpeg, args)
        except (OSError, subprocess.SubprocessError) as error:
            raise AssemblyError([f"{label}: FFmpeg failed to run: {type(error).__name__}: {error}"])
        log.append(f"  exit {result.returncode}")
        if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            lines = result.stderr.strip().splitlines()
            log.extend(f"  {line}" for line in lines[-40:])      # full error context in the log
            key = [l for l in lines if "rror" in l or "Invalid" in l or "not match" in l][:3]
            raise AssemblyError([f"{label}: FFmpeg exit {result.returncode}: "
                                 + " | ".join(key or lines[-3:])])

    try:
        subs = plan["subtitles"]
        font_problems, font_used = font_check(ffmpeg, subs["captions"], work / "font_check")
        log.append(f"subtitle font check: {font_used} {'OK' if not font_problems else font_problems}")
        if font_problems:
            raise AssemblyError(font_problems)
        ass_path = work / SUBTITLES_ASS
        ass_path.write_text(ass_document(subs["captions"], plan["width"], plan["height"]), encoding="utf-8")
        log.append(f"subtitles: {subs['statistics']['captions']} captions, "
                   f"{subs['statistics']['matched_to_audio_pause']} boundaries matched to audio pauses, "
                   f"{subs['statistics']['estimated']} estimated")
        log.extend(f"subtitle warning: {w}" for w in subs["warnings"])
        clips, fallbacks, stock_fallbacks = [], [], []
        visual = plan.get("visual_assets")             # M3 only (stock_selection given)

        def render_image(shot: dict, clip: Path):
            try:
                ffmpeg_step(f"clip {shot['shot_id']}", clip_command(shot, run_dir / shot["image"], clip), clip)
            except AssemblyError as error:
                if not shot.get("effects"):
                    raise
                # Phase 2A fallback: render this shot again on the original path, without effects
                failed = ", ".join(e["type"] for e in shot["effects"])
                warning = (f"WARNING {shot['shot_id']}: environmental effect(s) [{failed}] failed "
                           f"({'; '.join(error.problems)[:300]}); rendered without effects")
                log.append(warning)
                print(f"   ⚠️  {warning}")
                plain = {k: v for k, v in shot.items() if k != "effects"}
                ffmpeg_step(f"clip {shot['shot_id']} (fallback, no effects)",
                            clip_command(plain, run_dir / shot["image"], clip), clip)
                fallbacks.append({"shot_id": shot["shot_id"], "failed_effects": failed})

        for shot in plan["shots"]:
            clip = work / CLIPS_DIR / f"{shot['shot_id']}.mp4"
            if shot.get("visual") != "stock_video":
                render_image(shot, clip)
                if visual is not None:
                    from pipelines.stock_video_integration import record_render
                    record_render(visual, shot["shot_id"], "generated_image")
                clips.append(clip)
                continue
            from pipelines.stock_video_integration import record_render
            stock = shot["stock"]
            try:
                ffmpeg_step(f"clip {shot['shot_id']} (stock {stock['pixabay_id']})",
                            stock_clip_command(shot, Path(shot["stock_file"]), clip), clip)
                record_render(visual, shot["shot_id"], "stock_video")
            except AssemblyError as error:
                # D5: re-render this shot from its own generated image; other shots continue
                reason = "; ".join(error.problems)[:300]
                warning = (f"WARNING {shot['shot_id']}: stock clip {stock['pixabay_id']} failed to render "
                           f"({reason}); rendered from the shot's generated image")
                log.append(warning)
                print(f"   ⚠️  {warning}")
                clip.unlink(missing_ok=True)
                try:
                    render_image(image_shot(shot), clip)
                except AssemblyError as image_error:
                    raise AssemblyError([f"{shot['shot_id']}: the stock clip and the generated image both "
                                         "failed to render", *error.problems, *image_error.problems]) from None
                record_render(visual, shot["shot_id"], "generated_image", fallback_code="render_failed",
                              message=reason)
                stock_fallbacks.append({"shot_id": shot["shot_id"], "pixabay_id": stock["pixabay_id"],
                                        "reason": reason})
            clips.append(clip)
        partial = work / "final_video.partial.mp4"
        audio = [run_dir / s["audio"] for s in plan["shots"]]
        ffmpeg_step("final encode", final_command(plan, clips, audio, partial, ass_path), partial)

        pre = [("sync manifest matches the storyboard (hash + Pipeline 9 rebuild)", True, sync["storyboard_hash"]),
               ("all source images and audio exist and are valid (Pipeline 7/8/9 checks)", True, ""),
               ("every synchronized shot is in the plan, in storyboard order",
                [s["shot_id"] for s in plan["shots"]] == [s["shot_id"] for s in sync["shots"]],
                f"{len(plan['shots'])} shots"),
               (f"subtitles: Devanagari font verified ({font_used}, no missing glyphs)", True, ""),
               ("subtitles: Hindi text unchanged, max 2 lines, ordered, no overlaps, inside each shot", True,
                f"{subs['statistics']['captions']} captions"),
               ("subtitles: burned into the final encode (ass filter, after camera, effects and transitions)",
                True, SUBTITLES_ASS)]
        if visual is not None:
            from pipelines.stock_video_integration import validate_visual_assets
            validate_visual_assets(visual)
            n_stock = visual["summary"]["rendered"]["stock_video"]
            pre += [("stock video: every clip is the one approved for its own shot; library record, file and "
                     "SHA-256 verified (M3-B)", True, f"{visual['summary']['planned']['stock_video']} planned"),
                    ("stock video: clips rendered silent (-an, video stream only); final audio is narration only",
                     True, f"{n_stock} stock clips"),
                    ("stock video: render outcome recorded for every shot",
                     visual["render_status"] == "rendered", visual["render_status"])]
        report = run_qc(ffmpeg, partial, plan, pre)
        log.append(f"QC passed: {report['passed']}")
        if not report["passed"]:
            raise AssemblyError([f"QC failed: {c['check']} ({c['detail']})"
                                 for c in report["checks"] if not c["passed"]])

        # Publish: clips, then the final video (atomic replace), then the report
        (run_dir / CLIPS_DIR).mkdir(exist_ok=True)
        for clip in clips:
            os.replace(clip, run_dir / CLIPS_DIR / clip.name)
        os.replace(partial, run_dir / FINAL_NAME)
        tmp = run_dir / (SUBTITLES_NAME + ".tmp")
        tmp.write_text(json.dumps(subs, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, run_dir / SUBTITLES_NAME)
        report["manual_review"] = report["manual_review"] + [
            "Hindi subtitles are readable and change when the narration does"]
        if visual is not None:
            from pipelines.stock_video_integration import VISUAL_ASSETS, write_visual_assets
            write_visual_assets(run_dir, visual)          # atomic; an earlier file is kept aside
            if visual["summary"]["rendered"]["stock_video"]:
                report["manual_review"] = report["manual_review"] + STOCK_MANUAL_REVIEW
            report["stock_video"] = {
                "enabled": True, "selection_job": visual["stock_selection"]["job"], "visual_assets": VISUAL_ASSETS,
                "summary": visual["summary"], "fallbacks": stock_fallbacks, "warnings": visual["warnings"],
                "shots": {s["shot_id"]: {"planned": s["planned"]["visual"], "rendered": s["rendered"]["visual"],
                                         "reason": s["planned"]["reason"],
                                         "fallback": (s["rendered"]["fallback"] or s["planned"]["fallback"] or {}).get("code"),
                                         **({k: s["stock"][k] for k in ("pixabay_id", "library_key", "contributor",
                                                                        "page_url", "license")} if s["stock"] else {})}
                          for s in visual["shots"]}}
        report.update(final_video=FINAL_NAME,
                      subtitles={"burned_in": True, "file": SUBTITLES_NAME, "font": font_used,
                                 "style": subs["style"], "timing": subs["statistics"],
                                 "warnings": subs["warnings"]}, clips=[f"{CLIPS_DIR}/{c.name}" for c in clips],
                      environment_effects={"enabled": environment_effects,
                                           "shots": {s["shot_id"]: [e["type"] for e in s["effects"]]
                                                     for s in plan["shots"] if s.get("effects")},
                                           "fallbacks": fallbacks},
                      storyboard_hash=sync["storyboard_hash"],
                      plan={k: plan[k] for k in ("fps", "width", "height", "total_frames", "video_seconds",
                                                 "narration_seconds", "transition_seconds", "joins")})
        tmp = run_dir / (QC_REPORT + ".tmp")
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, run_dir / QC_REPORT)
        return report
    finally:
        (run_dir / LOG_NAME).write_text("\n".join(log) + "\n", encoding="utf-8")
        shutil.rmtree(work, ignore_errors=True)


def dry_run(storyboard: Storyboard, guide: VisualStyleGuide, requirements: VideoRequirements,
            run_dir: Path, environment_effects: bool = False, stock_selection=None) -> dict:
    """Validation + plan + commands, without rendering anything (FFmpeg is only asked
    for its filter/encoder lists if it is found)."""
    problems, sync, plan, ffmpeg = assembly_problems(storyboard, guide, requirements, run_dir,
                                                     environment_effects=environment_effects,
                                                     stock_selection=stock_selection)
    commands = []
    if plan and not plan["problems"]:
        work = Path(run_dir) / WORK_DIR
        clips = [work / CLIPS_DIR / f"{s['shot_id']}.mp4" for s in plan["shots"]]
        commands = [stock_clip_command(s, Path(s["stock_file"]), c) if s.get("visual") == "stock_video"
                    else clip_command(s, Path(run_dir) / s["image"], c) for s, c in zip(plan["shots"], clips)]
        commands.append(final_command(plan, clips, [Path(run_dir) / s["audio"] for s in plan["shots"]],
                                      work / "final_video.partial.mp4", work / SUBTITLES_ASS))
    return {"problems": problems, "plan": plan, "commands": commands, "ffmpeg": ffmpeg,
            "ffprobe": find_ffprobe(ffmpeg), "manual_review": MANUAL_REVIEW}
