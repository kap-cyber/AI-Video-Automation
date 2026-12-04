"""Burned-in Hindi subtitles for Pipeline 10. Local only: no API calls.

Text   : each shot's narration_segment, which Pipeline 6 builds from Pipeline 4's
         exact sentences. Captions are cut only between words; the text is never
         changed (captions joined with spaces == the shot's narration).
         One sentence = one caption; a sentence longer than CAPTION_MAX_CHARS is
         split at a comma, else before a joining word (और, लेकिन, क्योंकि ...),
         else at the space nearest its middle (flagged). Each caption has at
         most two lines (lines are broken here, never by the renderer).
Timing : shot windows are exact (sync_manifest.json, measured audio). Inside a
         shot, each caption boundary is estimated from its share of the text and
         matched, in order, to a real pause in the shot's WAV (FFmpeg
         silencedetect). Unmatched boundaries keep the estimate and are counted.
         A caption starts when speech resumes after its pause and stays until the
         next caption starts; a shot's last caption ends at the shot's end.
Render : one ASS file, burned in by the `ass` filter (libass + HarfBuzz) in
         Pipeline 10's final encode. Font: Nirmala UI (Windows, Devanagari),
         verified before rendering.
"""

import re
import subprocess
from pathlib import Path

from pipelines.storyboard_generation import split_sentences

# ---------------- Style (1280x720) ----------------
FONT_NAME = "Nirmala UI"
FONT_FILE_PREFIX = "NirmalaUI"          # libass "fontselect" result must start with this
FONT_SIZE = 40
OUTLINE, SHADOW = 3, 1.5
MARGIN_SIDE, MARGIN_BOTTOM = 80, 45
LINE_TARGET_CHARS = 42                  # one line up to this; longer captions get two lines
LINE_MAX_CHARS = 50                     # hard limit per line (codepoints; Devanagari renders narrower)
CAPTION_MAX_CHARS = 84                  # longer sentences are split into several captions
MIN_PART_CHARS = 15                     # never split off a tiny fragment
MIN_CAPTION_SECONDS = 0.7
MAX_READING_CPS = 25                    # characters per second above this -> warning only

# ---------------- Timing ----------------
SILENCE_FILTER = "silencedetect=noise=-35dB:d=0.15"   # catches comma pauses (~0.27 s) too
EDGE_SECONDS = 0.05                     # a pause touching the clip start/end is lead-in/trailing
MATCH_TOLERANCE_SECONDS = 0.8           # pause centre this close to the estimate (or 12% of speech)
MATCH_TOLERANCE_SHARE = 0.12

# Joining words a long sentence may be split before (the word starts the next caption).
JOINING_WORDS = ("और", "लेकिन", "परंतु", "परन्तु", "किंतु", "किन्तु", "क्योंकि", "इसलिए", "जबकि",
                 "ताकि", "जिससे", "जिसके", "जिसे", "जिसमें", "जिसका", "जिसकी", "जिन्हें", "जो", "जब", "तब",
                 "तो", "कि", "या", "अथवा", "यानी", "जहाँ", "जहां", "वहाँ", "वहां", "जैसे-जैसे", "वैसे-वैसे")


class SubtitleError(RuntimeError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("subtitles:\n  - " + "\n  - ".join(problems))


# ---------------- Text: captions and lines (pure) ----------------

def normalize(text: str) -> str:
    return " ".join(text.split())


# Line and caption breaks are scored, best first: after a comma; before a joining
# word; at a phrase end (after a postposition, a verb ending or a -कर participle);
# a plain space only as a last resort. Breaks that tear closely related words
# apart (before a postposition/auxiliary, before a light verb, after का/की/के,
# after a determiner, number or adjective) are penalised.
POSTPOSITIONS = ("में", "से", "को", "ने", "पर", "तक", "लिए", "द्वारा", "दौरान", "कारण", "बाद",
                 "साथ", "तरह", "ओर", "तरफ", "तरफ़", "बीच", "पास", "बिना", "अंदर", "बाहर", "ऊपर", "नीचे")
GENITIVE = ("का", "की", "के", "रा", "री", "रे")
VERB_ENDINGS = ("है", "हैं", "था", "थी", "थे", "हूँ", "हूं", "गा", "गी", "गे")
CLITICS = ("का", "की", "के", "में", "से", "को", "ने", "पर", "तक", "है", "हैं", "था", "थी", "थे",
           "ही", "भी", "वाला", "वाली", "वाले", "लिए", "जैसे", "जैसा", "जैसी", "सकता", "सकती", "सकते")
LIGHT_VERBS = ("जाता", "जाती", "जाते", "जाना", "जाए", "जाएगा", "जाएगी", "गया", "गई", "गए", "लेता", "लेती",
               "लेते", "लिया", "ले", "देता", "देती", "देते", "दिया", "दे", "रहा", "रही", "रहे", "चुका", "चुकी",
               "लगता", "लगती", "लगते", "लगी", "होता", "होती", "होते", "होने", "हो", "करता", "करती", "करते",
               "करके", "करना", "कर", "बनाती", "बनाता", "पातीं", "पाती", "पाता", "उठता", "उठती", "आती", "आता")
MODIFIERS = ("एक", "यह", "वह", "ये", "वे", "इस", "उस", "इन", "उन", "हर", "कई", "कुछ", "सभी", "सबसे", "बहुत",
             "काफी", "काफ़ी", "अधिक", "ज्यादा", "ज़्यादा", "कम", "बेहद", "अत्यंत", "पूरी", "पूरा", "पूरे",
             "दो", "तीन", "चार", "पांच", "पाँच", "छह", "सात", "आठ", "नौ", "दस", "सौ", "हजार", "हज़ार",
             "लाख", "करोड़", "सैकड़ों", "हजारों", "हज़ारों", "लाखों", "करोड़ों", "गर्म", "ठंडी", "ठंडा", "ठंडे",
             "शांत", "भयानक", "विशाल", "तेज", "तेज़", "भारी", "बड़ा", "बड़ी", "बड़े", "छोटा", "छोटी", "छोटे",
             "नया", "नई", "नए", "घने", "घना", "घनी", "ऊंची", "ऊँची", "ऊंचा", "ऊँचा", "गहरा", "गहरी", "गहरे",
             "ताकतवर", "शक्तिशाली", "खतरनाक", "मजबूत", "मज़बूत", "साधारण", "सामान्य", "विभिन्न", "अलग",
             "न्यू", "अगस्त", "सूखी", "सूखा", "नम", "हल्की", "हल्का", "मूसलाधार", "भीषण",
             "बिल्कुल", "ठीक", "एकदम", "लगभग", "करीब", "असामान्य", "अंदरूनी", "बाहरी", "चौड़ा", "चौड़ी",
             "चौड़े", "घुमावदार", "वाला", "वाली", "वाले")
WRAP_KIND_SCORE = {"comma": -24, "joining word": -16, "phrase boundary": -14, "plain": 0}
LIST_JOINERS = ("और", "या")            # often join two nouns: a plain space for line breaks
PLAIN_SPLIT = "word boundary (no natural break)"


def bare(word: str) -> str:
    return word.strip(",;:!?।\"'()")


def break_kind(words: list[str], i: int) -> tuple[str, int]:
    """(kind, penalty) of a break between words[i-1] and words[i]."""
    before, after = bare(words[i - 1]), bare(words[i])
    if words[i - 1].endswith((",", ";", ":")):
        kind = "comma"
    elif after in JOINING_WORDS:
        kind = "joining word"
    elif (before in POSTPOSITIONS or before in VERB_ENDINGS or before in ("ही", "भी")
          or (before.endswith("कर") and len(before) > 3)):
        kind = "phrase boundary"
    else:
        kind = "plain"
    penalty = 0
    if kind != "comma":
        if after in CLITICS:
            penalty += 40
        if after in LIGHT_VERBS:
            penalty += 25
        if before in GENITIVE:
            penalty += 20
        if before in MODIFIERS or before.endswith("ीय"):
            penalty += 20
        if before in JOINING_WORDS:          # a joining word starts the next line, never ends one
            penalty += 30
    return kind, penalty


def split_points(words: list[str]) -> list[tuple[int, str]]:
    """(index of the first word of the second part, kind) for every natural split."""
    return [(i, kind) for i in range(1, len(words))
            for kind, penalty in [break_kind(words, i)] if kind != "plain" and penalty == 0]


def split_sentence(sentence: str, max_chars: int = CAPTION_MAX_CHARS) -> list[tuple[str, str]]:
    """[(caption text, how it was split from the previous part)]; the first part is 'sentence'."""
    words = sentence.split()
    text = " ".join(words)
    if len(text) <= max_chars or len(words) < 2:
        return [(text, "sentence")]
    middle = len(text) / 2

    def position(i):  # character offset where the second part starts
        return len(" ".join(words[:i])) + 1

    candidates = [i for i in range(1, len(words))
                  if min(position(i) - 1, len(text) - position(i)) >= MIN_PART_CHARS] or list(range(1, len(words)))
    # Strict priority: a comma if there is one, else a joining word, else a phrase end
    # (each without a penalty), closest to the middle; a plain space only as a last resort.
    i = None
    for tier in ("comma", "joining word", "phrase boundary"):
        tiered = [j for j in candidates if break_kind(words, j) == (tier, 0)]
        if tiered:
            i = min(tiered, key=lambda j: abs(position(j) - middle))
            break
    if i is None:
        i = min(candidates, key=lambda j: break_kind(words, j)[1] + 0.6 * abs(position(j) - middle))
    kind = break_kind(words, i)[0]
    first = split_sentence(" ".join(words[:i]), max_chars)
    second = split_sentence(" ".join(words[i:]), max_chars)
    second[0] = (second[0][0], PLAIN_SPLIT if kind == "plain" else kind)
    return first + second


def wrap_lines(text: str, target: int = LINE_TARGET_CHARS, hard: int = LINE_MAX_CHARS) -> list[str]:
    """One line, or two lines broken at the best-scored space (balance + natural break)."""
    if len(text) <= target:
        return [text]
    words = text.split()
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        kind, penalty = break_kind(words, i)
        if kind == "joining word" and bare(words[i]) in LIST_JOINERS:
            kind = "plain"
        natural = WRAP_KIND_SCORE[kind]
        score = abs(len(a) - len(b)) + natural + penalty + (1000 if max(len(a), len(b)) > hard else 0)
        if best is None or score < best[0]:
            best = (score, [a, b])
    return best[1] if best else [text]


def shot_captions(narration: str) -> list[dict]:
    """Captions of one shot, in order: text, lines, and the kind of boundary before each."""
    out = []
    for n, sentence in enumerate(split_sentences(normalize(narration))):
        for k, (text, kind) in enumerate(split_sentence(sentence)):
            out.append({"text": text, "lines": wrap_lines(text),
                        "boundary_before": "shot" if not out else ("sentence" if k == 0 else "clause"),
                        "split": kind if k else None})
    return out


# ---------------- Timing (pure, plus one local FFmpeg read) ----------------

def speech_pauses(ffmpeg: str, wav: Path) -> list[tuple[float, float]] | None:
    """(start, end) of pauses in a narration WAV via FFmpeg silencedetect (reads only).
    None if FFmpeg could not be run (timing then uses estimates only)."""
    try:
        result = subprocess.run([ffmpeg, "-hide_banner", "-i", str(wav), "-af", SILENCE_FILTER, "-f", "null", "-"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    text = result.stderr or ""
    starts = [float(v) for v in re.findall(r"silence_start: (-?[\d.]+)", text)]
    ends = [float(v) for v in re.findall(r"silence_end: (-?[\d.]+)", text)]
    return list(zip(starts, ends))


def weight(text: str) -> int:
    """Spoken-length proxy: letters and marks only (spaces and punctuation are not spoken)."""
    return sum(1 for ch in text if ch.isalnum() or "ऀ" <= ch <= "ॿ" and ch not in "।॥")


def boundary_times(captions: list[dict], duration: float,
                   pauses: list[tuple[float, float]] | None) -> list[dict]:
    """Start time (from the shot start) of captions 2..n, each matched to a pause or estimated.
    Pauses are matched in order (dynamic programming) so boundaries never cross."""
    n = len(captions) - 1
    if n <= 0:
        return []
    pauses = sorted(pauses or [])
    lead = [p for p in pauses if p[0] <= EDGE_SECONDS]
    tail = [p for p in pauses if p[1] >= duration - EDGE_SECONDS]
    speech_start = lead[0][1] if lead else 0.0
    speech_end = tail[-1][0] if tail else duration
    if speech_end - speech_start < 0.5:
        speech_start, speech_end = 0.0, duration
    inner = [p for p in pauses if p not in lead and p not in tail]
    weights = [max(weight(c["text"]), 1) for c in captions]
    total, done, estimates = sum(weights), 0, []
    for w in weights[:-1]:
        done += w
        estimates.append(speech_start + (speech_end - speech_start) * done / total)
    tolerance = max(MATCH_TOLERANCE_SECONDS, MATCH_TOLERANCE_SHARE * (speech_end - speech_start))

    def cost(k, p):
        mid = (p[0] + p[1]) / 2
        distance = abs(mid - estimates[k])
        if distance > tolerance:
            return None
        length = p[1] - p[0]
        bonus = (0.6 if captions[k + 1]["boundary_before"] == "sentence" else 0.3) * min(length / 0.6, 1)
        return distance / tolerance - bonus

    INF = float("inf")
    m = len(inner)
    # best[k][j]: minimal cost for boundaries 0..k-1 using pauses 0..j-1; choice for backtracking
    best = [[INF] * (m + 1) for _ in range(n + 1)]
    choice = [[None] * (m + 1) for _ in range(n + 1)]
    for j in range(m + 1):
        best[0][j] = 0.0
    for k in range(1, n + 1):
        for j in range(m + 1):
            # boundary k-1 estimated (cost 1), or skip pause j-1, or match pause j-1
            options = [(best[k - 1][j] + 1.0, ("estimate", j))]
            if j > 0:
                options.append((best[k][j - 1], ("skip", j - 1)))
                c = cost(k - 1, inner[j - 1])
                if c is not None:
                    options.append((best[k - 1][j - 1] + c, ("match", j - 1)))
            best[k][j], choice[k][j] = min(options, key=lambda o: o[0])
    result, k, j = [None] * n, n, m
    while k > 0:
        kind, idx = choice[k][j]
        if kind == "skip":
            j = idx
            continue
        if kind == "match":
            p = inner[idx]
            result[k - 1] = {"time": p[1], "source": "pause", "pause": [round(p[0], 3), round(p[1], 3)]}
            j = idx
        else:
            result[k - 1] = {"time": estimates[k - 1], "source": "estimate", "pause": None}
        k -= 1
    # Keep order and a minimum caption length inside the shot.
    floor = 0.0
    for k, r in enumerate(result):
        ceiling = duration - MIN_CAPTION_SECONDS * (n - k)
        r["time"] = round(min(max(r["time"], floor + MIN_CAPTION_SECONDS), max(ceiling, floor + 0.04)), 3)
        floor = r["time"]
    return result


def build_subtitles(storyboard, sync: dict, pauses: dict) -> dict:
    """All captions with absolute times (video time = narration time), plus statistics."""
    board = {s.shot_id: s for s in storyboard.shots}
    captions, stats = [], {"pause": 0, "estimate": 0, "shot": 0}
    by_kind = {"sentence": {"pause": 0, "estimate": 0}, "clause": {"pause": 0, "estimate": 0}}
    splits, warnings = {}, []
    for s in sync["shots"]:
        shot = board[s["shot_id"]]
        items = shot_captions(shot.narration_segment)
        start, duration = s["start_time_seconds"], s["duration_seconds"]
        bounds = boundary_times(items, duration, pauses.get(s["shot_id"]))
        local = [0.0] + [b["time"] for b in bounds] + [duration]
        for i, item in enumerate(items):
            b = bounds[i - 1] if i else None
            source = b["source"] if b else "shot"
            stats[source] += 1
            if b:
                by_kind[item["boundary_before"]][source] += 1
            if item["split"]:
                splits[item["split"]] = splits.get(item["split"], 0) + 1
            caption = {"index": len(captions) + 1, "shot_id": s["shot_id"],
                       "start": round(start + local[i], 3), "end": round(start + local[i + 1], 3),
                       "text": item["text"], "lines": item["lines"],
                       "boundary_before": item["boundary_before"], "timing_source": source,
                       "pause": b["pause"] if b else None}
            seconds = caption["end"] - caption["start"]
            caption["chars_per_second"] = round(len(item["text"]) / seconds, 1) if seconds > 0 else None
            if seconds < MIN_CAPTION_SECONDS - 1e-6:
                warnings.append(f"caption {caption['index']} ({s['shot_id']}) is on screen only {seconds:.2f} s")
            if caption["chars_per_second"] and caption["chars_per_second"] > MAX_READING_CPS:
                warnings.append(f"caption {caption['index']} ({s['shot_id']}) needs "
                                f"{caption['chars_per_second']} chars/s to read")
            if item["split"] and item["split"].startswith("word boundary"):
                warnings.append(f"caption {caption['index']} ({s['shot_id']}) was split at a plain space "
                                "(no natural break)")
            captions.append(caption)
    inner = stats["pause"] + stats["estimate"]
    statistics = {
        "captions": len(captions),
        "shot_boundaries": stats["shot"],
        "inner_boundaries": inner,
        "matched_to_audio_pause": stats["pause"],
        "estimated": stats["estimate"],
        "matched_share": round(stats["pause"] / inner, 3) if inner else None,
        "by_boundary": by_kind,
        "long_sentence_splits": splits,
        "two_line_captions": sum(len(c["lines"]) == 2 for c in captions),
        "max_line_chars": max((len(l) for c in captions for l in c["lines"]), default=0),
        "max_chars_per_second": max((c["chars_per_second"] or 0 for c in captions), default=0),
        "pause_detection": ("ffmpeg silencedetect " + SILENCE_FILTER.split("=", 1)[1]
                            if any(v is not None for v in pauses.values()) else "unavailable (estimates only)"),
    }
    return {"font": FONT_NAME, "style": style_summary(), "statistics": statistics,
            "warnings": warnings, "captions": captions}


def style_summary() -> dict:
    return {"font": FONT_NAME, "size": FONT_SIZE, "bold": True, "colour": "white", "outline": OUTLINE,
            "shadow": SHADOW, "alignment": "bottom centre", "margin_bottom": MARGIN_BOTTOM,
            "margin_sides": MARGIN_SIDE, "max_lines": 2}


# ---------------- Validation (pure) ----------------

def subtitle_problems(subs: dict, storyboard, sync: dict) -> list[str]:
    """Hard errors: text changed, more than two lines, bad timing, caption outside its shot."""
    problems = []
    windows = {s["shot_id"]: (s["start_time_seconds"], s["end_time_seconds"]) for s in sync["shots"]}
    board = {s.shot_id: s for s in storyboard.shots}
    previous_end = 0.0
    for c in subs["captions"]:
        label = f"caption {c['index']} ({c['shot_id']})"
        if not 1 <= len(c["lines"]) <= 2:
            problems.append(f"{label} has {len(c['lines'])} lines")
        if " ".join(c["lines"]) != c["text"]:
            problems.append(f"{label}: lines do not add up to the caption text")
        if any(len(line) > LINE_MAX_CHARS for line in c["lines"]):
            problems.append(f"{label}: a line is longer than {LINE_MAX_CHARS} characters")
        if not c["start"] < c["end"]:
            problems.append(f"{label}: start {c['start']} is not before end {c['end']}")
        if c["start"] < previous_end - 1e-6:
            problems.append(f"{label} overlaps the previous caption")
        a, b = windows[c["shot_id"]]
        if c["start"] < a - 1e-6 or c["end"] > b + 1e-6:
            problems.append(f"{label} is outside its shot ({a}-{b} s)")
        previous_end = c["end"]
    for shot_id, (a, b) in windows.items():
        texts = [c["text"] for c in subs["captions"] if c["shot_id"] == shot_id]
        if " ".join(texts) != normalize(board[shot_id].narration_segment):
            problems.append(f"{shot_id}: caption text differs from the narration")
    return problems


# ---------------- ASS file and font check ----------------

def ass_time(seconds: float) -> str:
    cs = round(seconds * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_text(lines: list[str]) -> str:
    # Braces and backslashes would be read as ASS override codes.
    return r"\N".join(l.replace("\\", "⧵").replace("{", "(").replace("}", ")") for l in lines)


def ass_document(captions: list[dict], width: int = 1280, height: int = 720) -> str:
    header = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}",
        "WrapStyle: 2", "ScaledBorderAndShadow: yes", "YCbCr Matrix: TV.709", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Hindi,{FONT_NAME},{FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,"
        f"100,100,0,0,1,{OUTLINE},{SHADOW},2,{MARGIN_SIDE},{MARGIN_SIDE},{MARGIN_BOTTOM},1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events = [f"Dialogue: 0,{ass_time(c['start'])},{ass_time(c['end'])},Hindi,,0,0,0,,{ass_text(c['lines'])}"
              for c in captions]
    return "\n".join(header + events) + "\n"


def filter_path(path: Path) -> str:
    """A path as an FFmpeg filter option value: forward slashes, ':' escaped, quoted
    (the project path contains a space)."""
    text = Path(path).resolve().as_posix()
    if "'" in text:
        raise SubtitleError([f"the subtitle path cannot contain an apostrophe: {text}"])
    return "'" + text.replace(":", r"\:") + "'"


def ass_filter(path: Path) -> str:
    return f"ass=filename={filter_path(path)}:shaping=complex"


def font_check(ffmpeg: str, captions: list[dict], work: Path) -> tuple[list[str], str]:
    """Render every caption once (one frame, no output file) and read libass's font choice.
    Problems if the font is not Nirmala UI or any glyph is missing."""
    work.mkdir(parents=True, exist_ok=True)
    probe = work / "font_check.ass"
    # One event holding every caption, so every character is shaped once.
    probe.write_text(ass_document([{"start": 0, "end": 1, "lines": [" ".join(c["text"] for c in captions)]}]),
                     encoding="utf-8")
    try:
        result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "info", "-f", "lavfi", "-i",
                                 "color=c=black:s=1280x720:r=30:d=1", "-vf", ass_filter(probe),
                                 "-frames:v", "1", "-f", "null", "-"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        return [f"font check could not run FFmpeg: {type(error).__name__}: {error}"], ""
    log = result.stderr or ""
    chosen = re.findall(r"fontselect: \(([^,]+), \d+, \d+\) -> ([^,\s]+)", log)
    problems = []
    if result.returncode != 0:
        problems.append(f"font check: FFmpeg exit {result.returncode}")
    if not chosen:
        problems.append("font check: libass reported no font selection")
    wrong = [f"{a} -> {b}" for a, b in chosen if not b.startswith(FONT_FILE_PREFIX)]
    if wrong:
        problems.append(f"font check: a font other than {FONT_NAME} was used: {wrong}")
    missing = re.findall(r"Glyph 0x([0-9A-Fa-f]+) not found|failed to find any fallback with glyph 0x([0-9A-Fa-f]+)", log)
    if missing:
        codes = sorted({a or b for a, b in missing})
        problems.append(f"font check: missing glyphs {['U+' + c.upper() for c in codes]}")
    detail = ", ".join(sorted({b for _, b in chosen})) or "none"
    return problems, detail
