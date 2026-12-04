"""Offline tests for burned-in Hindi subtitles (pipelines/subtitles.py + Pipeline 10).

Zero API calls. Pure checks use synthetic Hindi text and pause lists. Pipeline 10
integration uses the fake FFmpeg from the assembly tests. The last part uses the
real local FFmpeg (skipped if it is not found): pause detection on a synthetic
WAV, the Nirmala UI font check, glyph shaping, bottom-centre position, and a
small real render checked for 1280x720, 30 fps and caption pixels.
Run from the project root:
    python -m tests.test_subtitles_offline
"""

import json
import math
import random
import subprocess
import tempfile
import wave
from array import array
from pathlib import Path
from unittest import mock

from pipelines import subtitles as st
from pipelines import video_assembly as va
from pipelines.storyboard_generation import split_sentences
from tests.test_image_generation_offline import GUIDE, REQUIREMENTS, STORYBOARD
from tests.test_video_assembly_offline import FakeFFmpeg, patched, synced_run, with_ffmpeg

LONG_COMMA = ("जब हवा पंख के ऊपर से तेज़ी से गुज़रती है, तो वहाँ दबाव कम हो जाता है "
              "और नीचे का अधिक दबाव पंख को ऊपर की ओर धकेलता है।")
LONG_JOIN = ("इंजन बहुत तेज़ गति से हवा को पीछे की ओर फेंकता है और इसी प्रतिक्रिया से "
             "विमान आगे बढ़ने के लिए आवश्यक प्रणोद प्राप्त करता है।")
LONG_PLAIN = ("क्षोभमंडल पृथ्वी की सतह के सबसे निकट स्थित वायुमंडलीय परत मानी जाती है जहाँ "
              "मौसम संबंधी लगभग सभी घटनाएँ घटित होती हुई देखी जाती हैं।")
SHORT = ["विमान कैसे उड़ता है?", "यह भौतिकी का कमाल है!", "पंख हवा को नीचे धकेलते हैं।"]


def tone_wav(path: Path, parts: list[tuple[str, float]], rate: int = 24000):
    """WAV from ("tone"|"quiet", seconds) parts: a stand-in for narration with known pauses."""
    samples = array("h")
    for kind, seconds in parts:
        n = int(seconds * rate)
        samples += (array("h", (int(8000 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(n)))
                    if kind == "tone" else array("h", [0] * n))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(samples.tobytes())


def gray_frame(ffmpeg: str, video: Path, seconds: float, w=1280, h=720) -> bytes:
    out = subprocess.run([ffmpeg, "-v", "error", "-ss", str(seconds), "-i", str(video), "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=120).stdout
    return out if len(out) == w * h else b""


def bright_box(frame: bytes, w=1280, h=720, threshold=200):
    """(left, top, right, bottom) of pixels brighter than threshold, or None."""
    xs, ys = [], []
    for y in range(h):
        row = frame[y * w:(y + 1) * w]
        hits = [x for x in range(0, w, 2) if row[x] > threshold]
        if hits:
            ys.append(y)
            xs += (hits[0], hits[-1])
    return (min(xs), min(ys), max(xs), max(ys)) if ys else None


def checks():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    # ---------------- Text: preservation, sentences, splits, lines ----------------
    narration = " ".join(SHORT + [LONG_COMMA, LONG_JOIN, LONG_PLAIN])
    caps = st.shot_captions(narration)
    check("text: captions joined == the narration (Devanagari unchanged, nothing added or lost)",
          " ".join(c["text"] for c in caps) == st.normalize(narration))
    check("text: conjuncts, nukta, chandrabindu kept byte-for-byte",
          all(x in " ".join(c["text"] for c in caps) for x in ("क्षोभमंडल", "तेज़ी", "वहाँ", "प्रतिक्रिया")))
    check("sentences: '?', '!' and '।' each end a caption; short sentences are one caption each",
          [c["text"] for c in caps[:3]] == SHORT
          and [c["boundary_before"] for c in caps[:3]] == ["shot", "sentence", "sentence"])
    comma = st.split_sentence(LONG_COMMA)
    check("long sentence: split after the comma",
          len(comma) == 2 and comma[0][0].endswith("गुज़रती है,") and comma[1][1] == "comma", comma)
    join = st.split_sentence(LONG_JOIN)
    check("long sentence without a comma: split before a joining word (और)",
          len(join) == 2 and join[1][0].startswith("और ") and join[1][1] == "joining word", join)
    phrase = st.split_sentence(LONG_PLAIN)
    check("no comma: a joining word (जहाँ) or phrase end is used before any plain space",
          len(phrase) >= 2 and phrase[1][1] in ("joining word", "phrase boundary"), phrase)
    nouns = ("सूरज चाँद तारे ग्रह उपग्रह धूमकेतु उल्कापिंड आकाशगंगा नीहारिका क्वासर पल्सर "
             "सुपरनोवा अंतरिक्षयान दूरबीन वेधशाला खगोलशास्त्री।")
    plain = st.split_sentence(nouns)
    check("no natural break at all: split at a plain space and flagged",
          len(plain) >= 2 and plain[1][1] == st.PLAIN_SPLIT
          and " ".join(t for t, _ in plain) == st.normalize(nouns), plain)
    tiers = st.split_sentence("आज हम समझेंगे कि हरीकेन कैसे बनता है, इसके बीच में शांत आंख और खतरनाक हवाओं "
                              "की दीवार कैसे तैयार होती है, और तट से टकराकर यह किस तरह तबाही मचाता है।")
    check("long sentence: commas win over a joining word nearer the middle (strict priority)",
          [k for _, k in tiers] == ["sentence", "comma", "comma"]
          and tiers[0][0].endswith("बनता है,") and tiers[2][0].startswith("और तट"), tiers)
    words = set(narration.replace("\u00a0", " ").split())
    check("never splits inside a word (every caption word is a narration word)",
          all(w in words for c in caps for w in c["text"].split()))
    check("captions are at most CAPTION_MAX_CHARS and no part is a tiny fragment",
          all(len(c["text"]) <= st.CAPTION_MAX_CHARS for c in caps)
          and all(len(c["text"]) >= st.MIN_PART_CHARS for c in caps if c["split"]))
    rng, lines_ok = random.Random(7), True
    vocab = (LONG_COMMA + " " + LONG_JOIN + " " + LONG_PLAIN).replace("।", "").replace(",", "").split()
    for _ in range(300):
        sentence = " ".join(rng.choice(vocab) for _ in range(rng.randint(3, 40))) + "।"
        for c in st.shot_captions(sentence):
            lines_ok &= 1 <= len(c["lines"]) <= 2 and " ".join(c["lines"]) == c["text"] \
                and all(len(l) <= st.LINE_MAX_CHARS for l in c["lines"])
    check("two-line maximum: 300 random sentences -> 1-2 lines, each <= 50 chars, text intact", lines_ok)
    # Before/after examples from the first review (hurricane run): related words stay together
    fixed = {
        "हरीकेन की शुरुआत गर्म उष्णकटिबंधीय समंदर से होती है।":
            ["हरीकेन की शुरुआत", "गर्म उष्णकटिबंधीय समंदर से होती है।"],          # was: गर्म | उष्णकटिबंधीय
        "यह गर्म और नम हवा हल्की होने के कारण तेजी से आसमान की ओर जाती है।":
            ["यह गर्म और नम हवा हल्की होने के कारण", "तेजी से आसमान की ओर जाती है।"],  # was: के | कारण
        "साथ ही भीषण हवाएं घरों की छतें उड़ा देती हैं,":
            ["साथ ही भीषण हवाएं", "घरों की छतें उड़ा देती हैं,"],                   # was: घरों | की छतें
        "इस दौरान निकलने वाली गर्मी हवा को और गर्म करके ऊपर धकेलती है।":
            ["इस दौरान निकलने वाली गर्मी हवा को", "और गर्म करके ऊपर धकेलती है।"],   # was: हवा | को
        "दूर तक फैला शांत समंदर अचानक एक भयानक तूफान का रूप कैसे ले लेता है?":
            ["दूर तक फैला शांत समंदर अचानक", "एक भयानक तूफान का रूप कैसे ले लेता है?"],  # was: एक | भयानक
        "साथ ही जमीन की उबड़-खाबड़ सतह, जंगल और इमारतें हवाओं को रोककर धीमा कर देती हैं।":
            ["साथ ही जमीन की उबड़-खाबड़ सतह,", "जंगल और इमारतें हवाओं को रोककर धीमा कर देती हैं।"],
    }
    got = {t: st.wrap_lines(t) for t in fixed}
    check("line breaks: before/after examples now keep related words together", got == fixed,
          {t: g for t, g in got.items() if g != fixed[t]})
    real = [l for t in fixed for l in st.wrap_lines(t)]
    check("line breaks: no line starts with a postposition/auxiliary or ends with का/की/के or a joining word",
          all(st.bare(l.split()[0]) not in st.CLITICS for l in real)
          and all(st.bare(l.split()[-1]) not in st.GENITIVE + st.JOINING_WORDS for l in real))
    check("two lines are balanced and break after a comma when possible",
          st.wrap_lines(comma[0][0]) and len(st.wrap_lines("क " * 10)) == 1
          and st.wrap_lines("पंख हवा को नीचे की ओर तेज़ी से धकेलते हैं, और हवा पंख को ऊपर उठाती है।")[0].endswith(","))

    # Pipeline 4 -> 6 -> captions: shot texts are built from the scene's sentences
    scene = " ".join(SHORT + [LONG_COMMA])
    sentences = split_sentences(scene)
    shots = [" ".join(sentences[0:2]), sentences[2], sentences[3]]
    check("Pipeline 4 narration: captions of a scene's shots rejoin to the exact scene narration",
          " ".join(c["text"] for s in shots for c in st.shot_captions(s)) == st.normalize(scene))

    # ---------------- Timing (pure) ----------------
    three = st.shot_captions(" ".join(SHORT))
    b = st.boundary_times(three, 6.0, [(2.0, 2.5), (3.9, 4.4), (5.8, 6.0)])
    check("timing: boundaries matched to the real pauses (caption starts when speech resumes)",
          [r["source"] for r in b] == ["pause", "pause"] and [r["time"] for r in b] == [2.5, 4.4], b)
    b = st.boundary_times(three, 6.0, [(0.0, 0.2), (5.7, 6.0)])
    check("timing: no inner pause -> text-share estimate (not an equal split), flagged 'estimate'",
          [r["source"] for r in b] == ["estimate", "estimate"]
          and 0.2 < b[0]["time"] < b[1]["time"] < 5.7 and abs(b[0]["time"] - 3.0) > 0.1, b)
    two = st.shot_captions(" ".join(SHORT[:2]))
    b = st.boundary_times(two, 5.0, [(1.6, 1.85), (2.1, 2.75)])
    check("timing: a sentence boundary prefers the longer pause near the estimate",
          b[0]["source"] == "pause" and b[0]["time"] == 2.75, b)
    b = st.boundary_times(three, 6.0, [(0.3, 0.5)])
    check("timing: a pause far from every estimate is not used",
          all(r["source"] == "estimate" for r in b) or b[0]["time"] != 0.5, b)
    b = st.boundary_times(three, 2.4, [(0.75, 0.8)])
    check("timing: boundaries stay ordered with a minimum caption length",
          b[0]["time"] >= st.MIN_CAPTION_SECONDS - 1e-9 and b[1]["time"] - b[0]["time"] >= st.MIN_CAPTION_SECONDS - 1e-9
          and 2.4 - b[1]["time"] >= st.MIN_CAPTION_SECONDS - 1e-9, b)
    b = st.boundary_times(three, 1.2, [])
    check("timing: a shot too short for the minimum still gives ordered, positive captions",
          0 < b[0]["time"] < b[1]["time"] < 1.2, b)
    check("ASS time format (centiseconds)", st.ass_time(3725.456) == "1:02:05.46" and st.ass_time(0) == "0:00:00.00")

    # build_subtitles across shot boundaries
    sync = {"shots": [
        {"shot_id": "A", "start_time_seconds": 0.0, "end_time_seconds": 6.0, "duration_seconds": 6.0},
        {"shot_id": "B", "start_time_seconds": 6.0, "end_time_seconds": 14.5, "duration_seconds": 8.5}]}
    board = mock.Mock(shots=[mock.Mock(shot_id="A", narration_segment=" ".join(SHORT)),
                             mock.Mock(shot_id="B", narration_segment=LONG_COMMA)])
    subs = st.build_subtitles(board, sync, {"A": [(2.0, 2.5), (3.9, 4.4)], "B": [(3.7, 4.0), (8.2, 8.5)]})
    c = subs["captions"]
    check("captions cover each shot exactly: first starts at the shot start, last ends at the shot end",
          c[0]["start"] == 0.0 and c[2]["end"] == 6.0 and c[3]["start"] == 6.0 and c[-1]["end"] == 14.5, c)
    check("shot boundary: the next shot's first caption starts where the previous shot ends",
          c[3]["timing_source"] == "shot" and c[2]["end"] == c[3]["start"])
    check("long caption inside a shot follows the audio pause (absolute time = shot start + pause end)",
          c[4]["timing_source"] == "pause" and c[4]["start"] == 10.0 and c[4]["boundary_before"] == "clause", c[4])
    s = subs["statistics"]
    check("statistics: captions, matched vs estimated, by boundary kind, splits",
          s["captions"] == 5 and s["shot_boundaries"] == 2 and s["matched_to_audio_pause"] == 3
          and s["estimated"] == 0 and s["matched_share"] == 1.0
          and s["by_boundary"]["clause"]["pause"] == 1 and s["long_sentence_splits"] == {"comma": 1}, s)
    check("no hard problems on valid captions", st.subtitle_problems(subs, board, sync) == [])
    bad = json.loads(json.dumps(subs))
    bad["captions"][1]["start"] = 1.0
    bad["captions"][2]["lines"] = ["a", "b", "c"]
    bad["captions"][4]["text"] = "बदला हुआ पाठ"
    bad["captions"][-1]["end"] = 15.0
    p = st.subtitle_problems(bad, board, sync)
    check("validation catches overlap, 3 lines, changed text, caption outside its shot",
          any("overlaps" in x for x in p) and any("3 lines" in x for x in p)
          and any("differs from the narration" in x for x in p) and any("outside its shot" in x for x in p), p)

    # ---------------- ASS document and FFmpeg filter ----------------
    doc = st.ass_document(c)
    style = [l for l in doc.splitlines() if l.startswith("Style: Hindi,")][0].split(",")
    check("ASS style: Nirmala UI 40, white text, black outline + shadow, bottom-centre (2), safe margins",
          style[1] == "Nirmala UI" and style[2] == "40" and style[3] == "&H00FFFFFF" and style[5] == "&H00000000"
          and style[16:19] == ["3", "1.5", "2"] and style[19:22] == ["80", "80", "45"], style)
    check("ASS: 1280x720 canvas, no automatic wrapping, one event per caption, '\\N' between lines",
          "PlayResX: 1280" in doc and "PlayResY: 720" in doc and "WrapStyle: 2" in doc
          and doc.count("Dialogue:") == 5 and r"\N" in doc)
    check("ASS: braces/backslashes in text cannot become override codes",
          st.ass_text(["a{b}\\c"]) == "a(b)\u29f5c")
    fp = st.filter_path(Path("C:/Users/Some Name/run 1/subtitles.ass"))
    check("filter path: forward slashes, drive colon escaped, quoted (space-safe)",
          fp == r"'C\:/Users/Some Name/run 1/subtitles.ass'", fp)
    try:
        st.filter_path(Path("C:/it's/x.ass"))
        check("filter path with an apostrophe is refused", False)
    except st.SubtitleError:
        check("filter path with an apostrophe is refused", True)

    # ---------------- Pipeline 10 integration (fake FFmpeg) ----------------
    with tempfile.TemporaryDirectory() as tmp:
        run, ffmpeg = synced_run(tmp)
        fake = FakeFFmpeg(frames=1531, audio_seconds=51.02)
        problems, sync, plan, _ = patched(with_ffmpeg(ffmpeg, fake),
                                          lambda: va.assembly_problems(STORYBOARD, GUIDE, REQUIREMENTS, run))
        check("P10 validation builds captions for every shot from its narration",
              problems == [] and {x["shot_id"] for x in plan["subtitles"]["captions"]} == {s["shot_id"] for s in sync["shots"]},
              problems)
        check("P10 pause detection runs once per shot WAV (local FFmpeg, read-only)",
              sum(1 for a in fake.calls if any("silencedetect=noise=-35dB:d=0.15" in x for x in a)) == len(sync["shots"]))
        final = va.final_command(plan, [Path(f"{i}.mp4") for i in range(4)], [Path(f"{i}.wav") for i in range(4)],
                                 Path("out.mp4"), Path("C:/x y/subtitles.ass"))
        graph = final[final.index("-filter_complex") + 1].split(";")
        check("final command: ass filter once, on the joined video after the last join, mapped to the output",
              sum("ass=" in g for g in graph) == 1 and graph[-2].startswith("[j2]ass=filename='C\\:/x y/subtitles.ass'")
              and graph[-2].endswith(":shaping=complex[subs]") and final[final.index("-map") + 1] == "[subs]", graph[-2:])
        plain = va.final_command(plan, [Path(f"{i}.mp4") for i in range(4)], [Path(f"{i}.wav") for i in range(4)],
                                 Path("out.mp4"))
        check("final command: same resolution/fps/frames/codecs with and without subtitles",
              [a for a in final if a != final[final.index("-filter_complex") + 1] and a != "[subs]"]
              == [a for a in plain if a != plain[plain.index("-filter_complex") + 1] and a != "[j2]"])

        report = patched(with_ffmpeg(ffmpeg, fake), lambda: va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run))
        encodes = [a for a in fake.calls if a[-1].endswith("final_video.partial.mp4") and "-filter_complex" in a]
        saved = json.loads((run / va.SUBTITLES_NAME).read_text(encoding="utf-8"))
        check("assembly: one final encode, with the subtitles burned in (no extra encode pass)",
              len(encodes) == 1 and "ass=filename=" in encodes[0][encodes[0].index("-filter_complex") + 1])
        t = report["subtitles"]["timing"]
        check("QC report: subtitle timing statistics (matched to audio pauses vs estimated)",
              report["passed"] and report["subtitles"]["burned_in"] and "matched_to_audio_pause" in t
              and "estimated" in t and t["captions"] == len(saved["captions"]), report["subtitles"])
        check("QC report: subtitle checks and a manual-review item for subtitles",
              sum(c["check"].startswith("subtitles:") for c in report["checks"]) == 3
              and any("subtitles" in m for m in report["manual_review"]))
        check("subtitles.json published next to the final video; no .ass left behind",
              saved["captions"] and not list(run.rglob("*.ass")))

        for label, stderr in (("another font", "fontselect: (Nirmala UI, 700, 0) -> Arial-BoldMT, 0, Arial"),
                              ("a missing glyph", "fontselect: (Nirmala UI, 700, 0) -> NirmalaUI-Bold, 1, X\n"
                                                  "Glyph 0x93F not found, selecting one more font")):
            class BadFont(FakeFFmpeg):
                def __call__(self, cmd, **kw):
                    if any(a.startswith("ass=") for a in cmd):
                        self.calls.append(cmd[1:])
                        return mock.Mock(stdout="", stderr=stderr, returncode=0)
                    return super().__call__(cmd, **kw)
            before = (run / va.FINAL_NAME).read_bytes()
            bad = BadFont(frames=1531, audio_seconds=51.02)
            try:
                patched(with_ffmpeg(ffmpeg, bad), lambda: va.assemble_video(STORYBOARD, GUIDE, REQUIREMENTS, run))
                check(f"font check: {label} stops before rendering", False)
            except va.AssemblyError as error:
                check(f"font check: {label} stops before rendering (no clip rendered, video kept)",
                      not any(a[-1].endswith(".mp4") for a in bad.calls)
                      and (run / va.FINAL_NAME).read_bytes() == before, error.problems)

    # ---------------- Real local FFmpeg ----------------
    ffmpeg, problem = va.find_ffmpeg()
    if not ffmpeg:
        check(f"real FFmpeg checks skipped ({problem})", True)
        return results
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        wav = tmp / "shot.wav"
        three_parts = st.shot_captions(LONG_COMMA + " " + SHORT[2])
        w = [st.weight(c["text"]) for c in three_parts]
        speech = [round(9.0 * x / sum(w), 2) for x in w]        # speech time proportional to the text
        tone_wav(wav, [("tone", speech[0]), ("quiet", 0.3), ("tone", speech[1]), ("quiet", 0.55),
                       ("tone", speech[2]), ("quiet", 0.3)])
        pauses = st.speech_pauses(ffmpeg, wav)
        b = st.boundary_times(three_parts, sum(speech) + 1.15, pauses)
        expected = [speech[0] + 0.3, speech[0] + speech[1] + 0.85]
        check("real silencedetect: comma and sentence pauses found; boundaries land when speech resumes",
              [r["source"] for r in b] == ["pause", "pause"]
              and all(abs(r["time"] - e) < 0.06 for r, e in zip(b, expected)), (pauses, b, expected))

        all_text = [{"text": narration + " ऋषि ज्ञान श्री द्वार क्ष त्र ॐ ०१२३४५६७८९"}]
        problems, used = st.font_check(ffmpeg, all_text, tmp / "fc")
        check("real font check: Nirmala UI selected for all Devanagari text, no missing glyphs",
              problems == [] and used.startswith("NirmalaUI"), (problems, used))

        def render(text_lines, shaping="complex"):
            ass = tmp / f"t_{shaping}.ass"
            ass.write_text(st.ass_document([{"start": 0, "end": 2, "lines": text_lines}]), encoding="utf-8")
            vf = st.ass_filter(ass).replace("shaping=complex", f"shaping={shaping}")
            out = subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=30:d=1",
                                  "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                                 capture_output=True, timeout=120).stdout
            return out if len(out) == 1280 * 720 else b""

        two_lines = st.wrap_lines(st.split_sentence(LONG_JOIN)[0][0])
        check("fixture: the test caption really has two lines", len(two_lines) == 2, two_lines)
        frame = render(two_lines)
        box = bright_box(frame) if frame else None
        check("real render: caption is bottom-centre inside the safe margins",
              box is not None and abs((box[0] + box[2]) / 2 - 640) <= 12 and box[0] >= st.MARGIN_SIDE - 5
              and box[2] <= 1280 - st.MARGIN_SIDE + 5 and box[3] <= 720 - st.MARGIN_BOTTOM + 12
              and box[1] >= 720 - 200, box)
        one = bright_box(render(["विमान कैसे उड़ता है?"])) if frame else None
        check("real render: two lines are taller than one line, same bottom edge",
              box and one and (box[3] - box[1]) > 1.6 * (one[3] - one[1]) and abs(box[3] - one[3]) <= 6, (box, one))
        shaped, unshaped = render(["क्षत्रिय श्रद्धा द्वितीय"]), render(["क्षत्रिय श्रद्धा द्वितीय"], "simple")
        check("real render: conjuncts are shaped by HarfBuzz (complex shaping differs from simple)",
              shaped and unshaped and shaped != unshaped)

        # Small real final encode through Pipeline 10's final_command
        clips, wavs = [], []
        for i, secs in enumerate((2.0, 2.5)):
            clip = tmp / f"c{i}.mp4"
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"color=c=0x203040:s=1280x720:r=30:d={secs}",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], capture_output=True, timeout=120)
            w = tmp / f"a{i}.wav"
            tone_wav(w, [("tone", secs)])
            clips.append(clip), wavs.append(w)
        plan = {"fps": 30, "width": 1280, "height": 720, "transition_seconds": 0.5, "total_frames": 135,
                "video_seconds": 4.5, "joins": [{"type": "cut", "offset_seconds": 2.0}]}
        caps2 = [{"start": 0.0, "end": 2.0, "lines": ["विमान कैसे उड़ता है?"]},
                 {"start": 2.0, "end": 4.5, "lines": two_lines}]
        ass = tmp / "dir with space" / "subtitles.ass"
        ass.parent.mkdir()
        ass.write_text(st.ass_document(caps2), encoding="utf-8")
        out = tmp / "final.mp4"
        result = subprocess.run([ffmpeg, *va.final_command(plan, clips, wavs, out, ass)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        from pipelines.video_qc import run_qc
        qc = run_qc(ffmpeg, out, {**plan, "narration_seconds": 4.5}) if result.returncode == 0 else {"passed": False}
        check("real final encode with subtitles: 1280x720, 30 fps, 135 frames, H.264/AAC, QC passed",
              result.returncode == 0 and qc["passed"], result.stderr[-300:] if result.returncode else
              [c for c in qc["checks"] if not c["passed"]])
        f1, f2 = gray_frame(ffmpeg, out, 1.0), gray_frame(ffmpeg, out, 3.0)
        b1, b2 = (bright_box(f1) if f1 else None), (bright_box(f2) if f2 else None)
        check("real final encode: caption 1 on screen at 1.0 s, caption 2 (two lines) at 3.0 s, bottom-centre",
              b1 and b2 and (b2[3] - b2[1]) > 1.6 * (b1[3] - b1[1]) and abs((b2[0] + b2[2]) / 2 - 640) <= 12, (b1, b2))
    return results


def main():
    results = checks()
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok or detail in ("", None) else f"\n         {detail}"))
    passed = sum(ok for _, ok, _ in results)
    print(f"{passed}/{len(results)} checks passed")
    raise SystemExit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
