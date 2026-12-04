"""Live test for the Script Generation pipeline (calls the real Groq API).

Run from the project root:
    python -m tests.test_script_generation            # all scenarios
    python -m tests.test_script_generation heart      # one scenario

Tests 1-3 use VideoRequirements + ResearchReports produced by the frozen
Pipelines 1-3 (tests/fixtures/research_reports.json).
Test 4 uses the SAVED outputs of a live Pipeline 1 -> 2 -> 3 run (no Groq calls).
Scenarios with a saved script are re-scored offline; use --regenerate to call the LLM.

Many checks below are simple proxies (keywords, counts). They catch clear
failures; they do NOT prove the narration is natural or accurate. The saved
scripts in tests/output/scripts.json must also be read by a person.
"""

import json
import re
import sys
from pathlib import Path

from groq import APIStatusError, APIConnectionError, BadRequestError

from pipelines.script_generation import (
    FORBIDDEN_IN_NARRATION, ScriptCheckError, all_script_text, audience_mentions,
    check_script, create_script_generation_chain, voiceover_symbols, word_target,
    latin_words, narration_words, scene_range, word_range,
)
from schemas.research_report_schema import ResearchReport
from schemas.script_schema import VideoScript
from schemas.video_requirements_schema import VideoRequirements

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "research_reports.json").read_text(encoding="utf-8")
)

HINDI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


# ---------------- Helpers ----------------

def narration_text(script):
    return " ".join(s.narration for s in script.scenes)


def hindi_labels(script):
    return " ".join(f"{s.scene_title} {s.key_message}" for s in script.scenes)


def report_text(report):
    return " ".join([report.overview, *(f"{s.title} {s.explanation}" for s in report.sections),
                     *(f.statement for f in report.key_facts),
                     *(f"{e.example} {e.concept_explained}" for e in report.examples),
                     *(f"{m.misconception} {m.correction}" for m in report.misconceptions),
                     *report.uncertainties])


def sentences(text):
    return [s.strip() for s in re.split(r"[।?!.]+", text) if len(s.split()) >= 3]


# ---------------- Checks ----------------

def common_checks(script, requirements, report):
    minutes = requirements.duration_minutes
    scenes = script.scenes
    types = [s.scene_type for s in scenes]
    narration = narration_text(script)
    words = narration_words(script)
    w_low, w_high = word_range(minutes)
    s_low, s_high = scene_range(minutes)

    # Repetition: identical sentences, or 8-word sequences repeated
    sents = [re.sub(r"\s+", " ", s) for s in sentences(narration)]
    duplicate_sentences = len(sents) - len(set(sents))
    tokens = narration.split()
    grams = [" ".join(tokens[i:i + 8]) for i in range(len(tokens) - 7)]
    repeated_grams = len(grams) - len(set(grams))

    # Numbers in narration must appear somewhere in the research report
    source = report_text(report)
    numbers = re.findall(r"\d+(?:[.,]\d+)?", narration.translate(HINDI_DIGITS))
    unsupported_numbers = sorted({n for n in numbers if n not in source})

    english = sorted(set(latin_words(all_script_text(script))))
    found_forbidden = [w for w in FORBIDDEN_IN_NARRATION if w in narration]
    other_audience, same_audience = audience_mentions(narration, requirements)
    symbols = voiceover_symbols(narration)
    est_minutes = words / 130
    short_scenes = [s.scene_number for s in scenes if len(s.narration.split()) < 20]

    return {
        "title present": bool(script.title.strip()),
        "language is Hindi": script.language == "Hindi",
        f"scene numbers 1..{len(scenes)} in order": [s.scene_number for s in scenes]
            == list(range(1, len(scenes) + 1)),
        f"structure intro -> main_content -> conclusion (got {types})":
            types[0] == "introduction" and types[-1] == "conclusion"
            and all(t == "main_content" for t in types[1:-1]) and len(scenes) >= 3,
        f"scene count {s_low}-{s_high} for {minutes} min (got {len(scenes)})":
            s_low <= len(scenes) <= s_high,
        f"no near-empty scenes (<20 words: {short_scenes})": not short_scenes,
        f"length {word_target(minutes)} words +-10% = {w_low}-{w_high} "
        f"(got {words} = ~{est_minutes:.1f} min at 130 wpm for {minutes} min)":
            w_low <= words <= w_high,
        f"Devanagari Hindi only, no Latin script in any field (found {english[:10]})": not english,
        f"no meta or verification wording (found {found_forbidden})": not found_forbidden,
        f"no different audience targeted (found {other_audience})": not other_audience,
        f"requested audience not named (found {same_audience})": not same_audience,
        f"voiceover-safe: no symbols like _ / * = in narration (found {symbols})": not symbols,
        f"no repeated sentences (duplicates: {duplicate_sentences})": duplicate_sentences == 0,
        f"little repeated phrasing (repeated 8-word runs: {repeated_grams} <= 3)": repeated_grams <= 3,
        f"numbers come from the report (unsupported: {unsupported_numbers})": not unsupported_numbers,
        "no unrequested call to action (like/subscribe)":
            not any(w in narration for w in ["सब्सक्राइब", "लाइक", "कमेंट"]),
        "examples present when required (proxy: example wording in narration)":
            (not requirements.examples_required)
            or bool(re.search(r"उदाहरण|जैसे|मान लीजिए|सोचिए|सोचें|कल्पना", narration)),
    }


def key_point_checks(script, key_points):
    """Proxy: each requested key point appears (in any listed Hindi wording)
    in the Hindi labels or narration. {"key point": ["Hindi wording", ...]}"""
    text = hindi_labels(script) + " " + narration_text(script)
    return {f"key point '{k}' covered (keyword proxy: {'/'.join(v)})": any(w in text for w in v)
            for k, v in key_points.items()}


def beginner_checks(script):
    sents = sentences(narration_text(script))
    avg = sum(len(s.split()) for s in sents) / max(len(sents), 1)
    return {f"beginner: short sentences (avg {avg:.1f} words <= 22)": avg <= 22}


def friendly_checks(script):
    """Weak proxy: friendly scripts talk to the viewer ('आप', 'दोस्तों', 'चलिए', 'हम')."""
    text = narration_text(script)
    cues = sum(text.count(w) for w in ["आप", "दोस्तों", "चलिए", "हम "])
    return {f"friendly: talks to the viewer ({cues} cues >= 3, weak proxy)": cues >= 3}


# Technical vocabulary in Hindi or Devanagari (any spelling variant counts once)
TECH_TERMS = [["अटेंशन", "ध्यान"], ["क्वेरी"], ["वैल्यू", "मान"], ["सॉफ्टमैक्स"],
              ["एम्बेडिंग", "एंबेडिंग"], ["पोज़िशनल", "पोजिशनल", "स्थितीय"], ["टोकन"],
              ["वेक्टर", "सदिश"], ["लेयर", "परत"], ["डिकोडर"], ["एनकोडर"],
              ["बीम सर्च"], ["सैंपलिंग"], ["मैट्रिक्स", "आव्यूह"], ["समानांतर", "पैरेलल"]]
ELEMENTARY = ["एआई क्या है", "आर्टिफिशियल इंटेलिजेंस क्या है", "कृत्रिम बुद्धिमत्ता क्या है",
              "मशीन लर्निंग क्या है", "न्यूरल नेटवर्क क्या है"]


def advanced_checks(script):
    text = narration_text(script)
    terms = [v[0] for v in TECH_TERMS if any(w in text for w in v)]
    elementary = [p for p in ELEMENTARY if p in text]
    return {
        f"advanced: technical terms in narration ({len(terms)} >= 6: {terms})": len(terms) >= 6,
        f"advanced: no basic AI definitions (found {elementary})": not elementary,
    }


# ---------------- Runner ----------------

def classify(error):
    from google.genai.errors import APIError as GeminiAPIError
    if isinstance(error, BadRequestError) and "json_validate_failed" in str(error):
        return "MODEL OUTPUT ERROR"
    if isinstance(error, (APIStatusError, APIConnectionError, GeminiAPIError)):
        return "PROVIDER ERROR"
    return "MODEL OUTPUT ERROR" if isinstance(error, ValueError) else "ERROR"


def score(name, script, requirements, report, extra_checks):
    """All deterministic checks, run locally (no API calls)."""
    words = narration_words(script)
    print(f"  VideoScript schema valid: {len(script.scenes)} scenes, {words} words, "
          f"~{words / 130:.1f} min at 130 wpm (requested {requirements.duration_minutes} min)")
    try:
        check_script(script, requirements)
        pipeline_check = (True, "")
    except ScriptCheckError as error:
        pipeline_check = (False, f"({error})")
    checks = {f"pipeline code check passes {pipeline_check[1]}".strip(): pipeline_check[0],
              **common_checks(script, requirements, report), **extra_checks(script)}
    failures = 0
    for check_name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check_name}")
        failures += 0 if passed else 1
    return failures


def load_fixture(key):
    data = FIXTURES[key]
    return (VideoRequirements.model_validate(data["video_requirements"]),
            ResearchReport.model_validate(data["research_report"]))


GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_THINKING_LEVEL = "medium"


def gemini_llm():
    """Gemini for Pipeline 4 tests only (the pipeline's default stays Groq).
    The key is read from .env and never printed. No SDK retries, and a
    5-minute request timeout so a hung call fails instead of blocking."""
    import os
    from dotenv import load_dotenv
    from langchain_google_genai import ChatGoogleGenerativeAI
    load_dotenv()
    return ChatGoogleGenerativeAI(
        model=GEMINI_MODEL, temperature=0, thinking_level=GEMINI_THINKING_LEVEL,
        google_api_key=os.getenv("GOOGLE_API_KEY"), max_retries=0, timeout=300,
    )


CASES = [
    ("Test 1 - Human heart (beginner, 5 min)", "heart",
     lambda s: {**beginner_checks(s),
                **key_point_checks(s, {"chambers": ["कक्ष", "चैंबर", "कमरे", "कमरों", "आलिंद", "निलय"],
                                       "valves": ["वाल्व", "वॉल्व", "कपाट"],
                                       "circulation": ["संचार", "परिसंचरण", "बहाव", "सर्किट"],
                                       "heartbeat": ["धड़कन"]})}),
    ("Test 2 - AI for beginners (2 min, friendly)", "ai_beginners",
     lambda s: {**beginner_checks(s), **friendly_checks(s),
                **key_point_checks(s, {"machine learning": ["मशीन लर्निंग", "यंत्र अधिगम", "मशीनें सीख"],
                                       "training data": ["ट्रेनिंग डेटा", "प्रशिक्षण", "डेटा"],
                                       "predictions": ["भविष्यवाणी", "अनुमान", "प्रेडिक्शन"]})}),
    ("Test 3 - Transformers (advanced, 10 min)", "transformers",
     lambda s: {**advanced_checks(s),
                **key_point_checks(s, {"attention": ["अटेंशन", "ध्यान"],
                                       "embeddings": ["एम्बेडिंग", "एंबेडिंग"],
                                       "positional encoding": ["पोज़िशनल", "पोजिशनल", "स्थिति"],
                                       "inference": ["इन्फ़रेंस", "इनफेरेंस", "इन्फरेंस", "अनुमान", "निष्कर्ष"]})}),
    # Saved Pipeline 1 -> 2 -> 3 outputs (no Groq calls); Pipeline 4 runs on them
    ("Test 4 - Integration (saved P1-P3 outputs -> P4)", "integration",
     lambda s: {**beginner_checks(s),
                **key_point_checks(s, {"black hole": ["ब्लैक होल", "कृष्ण विवर"],
                                       "event horizon": ["इवेंट होराइजन", "इवेंट होराइज़न", "घटना क्षितिज"],
                                       "singularity": ["सिंगुलैरिटी", "विलक्षणता"],
                                       "Hawking radiation": ["हॉकिंग"]})}),
]


def run_tests(only=None, use_gemini=False, regenerate=False):
    """Saved scripts are re-scored offline. A scenario is generated (exactly one
    LLM call, no retries) ONLY when --regenerate is given; scenarios without a
    saved script are skipped otherwise. The run stops at the first API error."""
    model_label = (f"{GEMINI_MODEL} (thinking_level={GEMINI_THINKING_LEVEL})" if use_gemini
                   else "openai/gpt-oss-20b on Groq (reasoning_effort=low)")
    out_file = Path("tests/output") / ("scripts_gemini.json" if use_gemini else "scripts.json")
    out_file.parent.mkdir(exist_ok=True)
    saved = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {}
    saved["model"] = model_label
    print(f"Pipeline 4 model: {model_label}")

    chain, failures, api_calls = None, 0, 0
    for name, key, extra in CASES:
        if only and key != only:
            continue
        print(f"\n========== {name} ==========")
        requirements, report = load_fixture(key)

        if name in saved and not regenerate:
            print("  [REUSED] saved script, no API call")
            script = VideoScript.model_validate(saved[name]["script"])
        elif not regenerate:
            # Never spend an API call unless asked for explicitly
            print("  [SKIPPED] no saved script; run this scenario with --regenerate to generate it")
            continue
        else:
            if chain is None:
                chain = create_script_generation_chain(
                    gemini_llm() if use_gemini else None, max_attempts=1, check_in_pipeline=False)
            api_calls += 1
            try:
                script = chain.invoke({"video_requirements": requirements.model_dump_json(),
                                       "research_report": report.model_dump_json()})
            except Exception as e:
                # Only the error type and a short message (never the API key). Stop here.
                print(f"  [FAIL] {classify(e)}: {type(e).__name__}: {str(e)[:300]}")
                print("  Stopping: no further API calls in this run.")
                failures += 1
                break
            saved[name] = {"video_requirements": requirements.model_dump(),
                           "research_report_topic": report.topic,
                           "script": script.model_dump()}
            out_file.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
            print("  [PASS] generated with one API call and saved")
        failures += score(name, script, requirements, report, extra)

    out_file.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nScripts saved to {out_file.as_posix()} | API calls this run: {api_calls}")
    print(f"Total failed checks: {failures}")
    return failures


if __name__ == "__main__":
    # Usage: python -m tests.test_script_generation [scenario] [--gemini] [--regenerate]
    args = sys.argv[1:]
    scenario = next((a for a in args if not a.startswith("--")), None)
    sys.exit(1 if run_tests(scenario, use_gemini="--gemini" in args,
                            regenerate="--regenerate" in args) else 0)
