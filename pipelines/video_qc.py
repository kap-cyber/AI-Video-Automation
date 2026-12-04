"""Pipeline 10 - automated quality control for the assembled MP4 (V1).

Uses only the ffmpeg executable (ffprobe is not required):
  - probe:  `ffmpeg -hide_banner -i FILE`          stream info from stderr
  - decode: `ffmpeg -v error -stats -i FILE -map 0:v:0 -f null -`  (and 0:a:0)
            full decode with no output file; gives the frame count / duration
            and lists any decoding errors.
Nothing is written by QC.

Automated checks cannot judge visual or audio quality; see MANUAL_REVIEW.
"""

import re
import subprocess
from pathlib import Path

MANUAL_REVIEW = [
    "Camera motion is smooth (no jitter or sudden jumps)",
    "Crop keeps the important subject in frame (16:9 centre crop of square images)",
    "Crossfades / fades look intentional and land when the narration moves on",
    "Image changes feel in sync with the Hindi narration",
    "Narration is clear, complete and correctly pronounced",
    "No text, letters or logos inside the images; style is consistent",
    "The MP4 plays correctly in a normal video player",
]

DURATION = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")
STREAM = re.compile(r"Stream #\d+:\d+\S*: (Video|Audio): (.*)")
SIZE = re.compile(r", (\d{2,5})x(\d{2,5})")
SAR_DAR = re.compile(r"\[SAR (\d+):(\d+) DAR (\d+):(\d+)\]")
FPS = re.compile(r", ([\d.]+) fps")
RATE = re.compile(r"(\d+) Hz")
FRAME = re.compile(r"frame=\s*(\d+)")
TIME = re.compile(r"time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def hms(h, m, s) -> float:
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_probe(text: str) -> dict:
    """Container duration plus the first video and audio stream from `ffmpeg -i` output."""
    info = {"duration": None, "video": None, "audio": None}
    if match := DURATION.search(text):
        info["duration"] = hms(*match.groups())
    for kind, rest in STREAM.findall(text):
        key = kind.lower()
        if info[key] is not None:
            continue
        stream = {"codec": rest.split()[0].rstrip(",")}
        if key == "video":
            parts = rest.split(", ")
            stream["pix_fmt"] = parts[1].split("(")[0].strip() if len(parts) > 1 else None
            if size := SIZE.search(rest):
                stream["width"], stream["height"] = int(size.group(1)), int(size.group(2))
            if sd := SAR_DAR.search(rest):
                stream["sar"], stream["dar"] = f"{sd.group(1)}:{sd.group(2)}", f"{sd.group(3)}:{sd.group(4)}"
            if fps := FPS.search(rest):
                stream["fps"] = float(fps.group(1))
        else:
            if rate := RATE.search(rest):
                stream["sample_rate"] = int(rate.group(1))
        info[key] = stream
    return info


def parse_decode(text: str) -> dict:
    """Last frame count / time from a `-stats` decode, plus any error lines."""
    lines = [l.strip() for l in re.split(r"[\r\n]+", text) if l.strip()]
    stats = [l for l in lines if "time=" in l or l.startswith("frame=") or l.startswith("size=")]
    errors = [l for l in lines if l not in stats]
    frames = FRAME.findall(" ".join(stats))
    times = TIME.findall(" ".join(stats))
    return {"frames": int(frames[-1]) if frames else None,
            "time": hms(*times[-1]) if times else None,
            "errors": errors}


def run(ffmpeg: str, args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run([ffmpeg, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def run_qc(ffmpeg: str, video: Path, plan: dict, pre_checks: list[tuple[str, bool, str]] = ()) -> dict:
    """All automated checks on `video` against the assembly plan. Returns a report dict;
    report["passed"] is True only if every check passed."""
    video = Path(video)
    checks = [{"check": n, "passed": bool(ok), "detail": d} for n, ok, d in pre_checks]

    def check(name, ok, detail=""):
        checks.append({"check": name, "passed": bool(ok), "detail": detail})

    exists = video.is_file()
    size = video.stat().st_size if exists else 0
    check("output file exists", exists, str(video.name))
    check("output file is not empty", size > 0, f"{size} bytes")
    measured = {"size_bytes": size}
    if exists and size:
        probe = parse_probe(run(ffmpeg, ["-hide_banner", "-i", str(video)]).stderr)
        v, a = probe["video"] or {}, probe["audio"] or {}
        measured.update(container_duration=probe["duration"], video=v, audio=a)
        check("video can be probed", probe["duration"] is not None and bool(v), f"duration {probe['duration']}")
        check("video stream exists", bool(v))
        check("audio stream exists", bool(a))
        check("video codec is H.264", v.get("codec") == "h264", v.get("codec"))
        check("audio codec is AAC", a.get("codec") == "aac", a.get("codec"))
        check(f"resolution is {plan['width']}x{plan['height']}",
              (v.get("width"), v.get("height")) == (plan["width"], plan["height"]),
              f"{v.get('width')}x{v.get('height')}")
        check("aspect ratio is 16:9 with square pixels",
              v.get("width", 0) * 9 == v.get("height", -1) * 16 and v.get("sar", "1:1") == "1:1",
              f"SAR {v.get('sar')} DAR {v.get('dar')}")
        check(f"frame rate is {plan['fps']} fps", abs((v.get("fps") or 0) - plan["fps"]) < 0.01, str(v.get("fps")))
        check("pixel format is yuv420p (widely playable)", v.get("pix_fmt") == "yuv420p", str(v.get("pix_fmt")))

        vdec = parse_decode(run(ffmpeg, ["-hide_banner", "-v", "error", "-stats", "-i", str(video),
                                         "-map", "0:v:0", "-f", "null", "-"]).stderr)
        adec = parse_decode(run(ffmpeg, ["-hide_banner", "-v", "error", "-stats", "-i", str(video),
                                         "-map", "0:a:0", "-f", "null", "-"]).stderr)
        frame_s = 1 / plan["fps"]
        video_s = vdec["frames"] / plan["fps"] if vdec["frames"] is not None else None
        narration = plan["narration_seconds"]
        measured.update(decoded_frames=vdec["frames"], video_seconds=video_s,
                        audio_seconds=adec["time"], narration_seconds=narration)
        check("video decodes with no errors", not vdec["errors"] and not adec["errors"],
              "; ".join((vdec["errors"] + adec["errors"])[:3]))
        check("decoded frame count = planned frames (no missing shots or frames)",
              vdec["frames"] == plan["total_frames"], f"{vdec['frames']} vs {plan['total_frames']}")
        check("video duration matches narration (within 1 frame, never shorter)",
              video_s is not None and -1e-6 <= video_s - narration <= frame_s + 1e-6,
              f"video {video_s} s, narration {narration} s")
        check("audio covers the whole narration (no cut-off)",
              adec["time"] is not None and adec["time"] >= narration - 0.02,
              f"audio {adec['time']} s")
        check("audio and video durations agree (within 0.05 s)",
              adec["time"] is not None and video_s is not None and abs(adec["time"] - video_s) <= 0.05,
              f"audio {adec['time']} s, video {video_s} s")
    return {"passed": all(c["passed"] for c in checks), "checks": checks, "measured": measured,
            "manual_review": MANUAL_REVIEW}
