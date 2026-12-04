"""Live test for the Research Report pipeline (real Groq API + real Wikipedia).

Run from the project root:
    python -m tests.test_research_report

Tests 1-3 use fixed VideoRequirements and the ResearchPlans produced by the
frozen Pipeline 2 (tests/fixtures/research_plans.json).
Test 4 runs Pipeline 1 -> Pipeline 2 -> Pipeline 3 like main.py.

Failures are reported as:
  PROVIDER ERROR      - quota, rate limit, auth, network (not a code problem)
  MODEL OUTPUT ERROR  - malformed / invalid output after all retries
  [FAIL] <check>      - the report was produced but broke a quality rule
"""

import json
import re
import sys
from pathlib import Path

from groq import APIStatusError, APIConnectionError, BadRequestError

from pipelines.research_planning import create_research_planning_chain
from pipelines.research_report import (
    create_research_report_chain, ReportCheckError, content_words,
    excerpt_matches_claim, is_related, UNCERTAINTY_MARKERS,
)
from pipelines.video_requirements import create_video_requirements_chain
from schemas.research_report_schema import ResearchReport, UNVERIFIED
from schemas.research_schema import ResearchPlan
from tests.test_research_planning import HEART, AI_BEGINNERS, TRANSFORMERS

PLANS = json.loads(
    (Path(__file__).parent / "fixtures" / "research_plans.json").read_text(encoding="utf-8")
)

# ---------------- Helpers ----------------

def section_items(report):
    """(text, related_source_ids) for every section."""
    return [(f"{s.title} {s.explanation}", s.related_source_ids) for s in report.sections]


def claim_items(report):
    """(text, source_ids) for every single claim: facts, examples, misconceptions."""
    items = [(f.statement, f.source_ids) for f in report.key_facts]
    items += [(f"{e.example}. {e.concept_explained}", e.source_ids) for e in report.examples]
    items += [(f"{m.misconception}. {m.correction}", m.source_ids) for m in report.misconceptions]
    return items


def report_items(report):
    return section_items(report) + claim_items(report)


def all_text(report):
    return " ".join([report.overview, *(t for t, _ in report_items(report)), *report.uncertainties])


def word_range(minutes):
    """Prompt word targets with 30% tolerance either way."""
    low, high = (250, 500) if minutes <= 3 else (450, 900) if minutes <= 7 else (800, 1600)
    return int(low * 0.7), int(high * 1.3)


# ---------------- Checks ----------------

def common_checks(report, requirements, plan):
    excerpt_by_id = {s.id: s.excerpt for s in report.sources}
    claims = claim_items(report)
    cited = [(text, ids) for text, ids in claims if ids]
    n_words = len(all_text(report).split())
    low, high = word_range(plan.video_duration_minutes)

    # Every key area should have a section whose title shares a word with it
    titles = [content_words(s.title) for s in report.sections]
    uncovered_areas = [a for a in plan.key_areas
                       if not any(content_words(a) & t for t in titles)]

    answered = {n for s in report.sections for n in s.question_numbers}
    unanswered = sorted(set(range(1, len(plan.research_questions) + 1)) - answered)

    # Citation support, checked against the actual Wikipedia excerpts:
    # claims need the strict test, sections only the "related" test
    weak_citations = [
        text[:60] for text, ids in cited
        if not all(excerpt_matches_claim(text, excerpt_by_id[i]) for i in ids)
    ]
    weak_related = [
        text[:40] for text, ids in section_items(report)
        if not all(is_related(text, excerpt_by_id[i]) for i in ids)
    ]

    # Numbers (2+ digits) in any item with sources must appear in those excerpts
    falsely_sourced_numbers = []
    for text, ids in report_items(report):
        cited_text = " ".join(excerpt_by_id[i] for i in ids)
        if ids:
            falsely_sourced_numbers += [n for n in re.findall(r"\d[\d,.]*\d", text)
                                        if n not in cited_text]

    # The report's own wording vs its uncertainties list
    body = " ".join([report.overview, *(s.explanation for s in report.sections),
                     *(f.statement for f in report.key_facts)])
    flagged = sorted({m.group(0).lower() for m in UNCERTAINTY_MARKERS.finditer(body)})

    checks = {
        "topic matches requirements": report.topic.strip().lower() == requirements.topic.strip().lower()
        or report.topic.strip().lower() == plan.topic.strip().lower(),
        f"all {len(plan.research_questions)} research questions answered (missing {unanswered})": not unanswered,
        f"every key area has a section (missing {uncovered_areas})": not uncovered_areas,
        f"Wikipedia sources fetched ({len(report.sources)})": len(report.sources) > 0
        if requirements.research_required else True,
        f"some claims linked to sources ({len(cited)}/{len(claims)} claims cited)":
            len(cited) >= 1 if report.sources else True,
        f"claim citations pass the word-matching relevance test (weak: {weak_citations})":
            not weak_citations,
        "every claim labelled 'Unverified — requires manual review'": all(
            c.status == UNVERIFIED
            for c in (*report.key_facts, *report.examples, *report.misconceptions)
        ),
        f"section related-sources pass the related test (weak: {weak_related})": not weak_related,
        f"planned misconceptions addressed ({len(report.misconceptions)} in report)":
            bool(report.misconceptions) or not plan.misconceptions_to_clarify,
        f"uncertain wording is listed in uncertainties (flagged {flagged})":
            bool(report.uncertainties) or not flagged,
        f"no number presented as sourced unless in its excerpt (found {falsely_sourced_numbers})":
            not falsely_sourced_numbers,
        f"length fits {plan.video_duration_minutes} min ({low}-{high} words, got {n_words})":
            low <= n_words <= high,
        "examples match examples_required": bool(report.examples) == requirements.examples_required,
    }

    # Content hygiene: no meta text, no audience mentions, no LaTeX/control chars
    text = all_text(report)
    meta = re.findall(r"answers? (?:research )?questions?|research question \d|key points:", text.lower())
    audience_terms = {"beginner", requirements.target_audience.lower()} - {"general audience"}
    audience = [t for t in audience_terms if t in text.lower()]
    formatting = [c for c in ["\\", "\t", "^{", "_{"] if c in text]
    checks[f"no meta text (found {meta})"] = not meta
    checks[f"audience not mentioned in content (found {audience})"] = not audience
    checks[f"no LaTeX or control characters (found {formatting!r})"] = not formatting
    return checks


def beginner_checks(report):
    sentences = [s for s in re.split(r"[.!?]+\s", all_text(report)) if s.strip()]
    avg = sum(len(s.split()) for s in sentences) / max(len(sentences), 1)
    heavy = [w for w in ["equation", "derivation", "calculus", "differential", "tensor"]
             if w in all_text(report).lower()]
    return {
        f"beginner: short sentences (avg {avg:.1f} words <= 24)": avg <= 24,
        f"beginner: no math-heavy terms (found {heavy})": not heavy,
    }


TECH_TERMS = ["query", "key", "value", "softmax", "multi-head", "embedding", "positional",
              "sinusoidal", "residual", "normalization", "decoder", "encoder", "autoregressive",
              "cache", "token", "vector", "matrix", "dot product"]

ELEMENTARY = ["what is artificial intelligence", "what is machine learning",
              "what is a neural network", "introduction to ai", "ai is a field"]


def advanced_checks(report):
    text = all_text(report).lower()
    terms = [t for t in TECH_TERMS if t in text]
    elementary = [p for p in ELEMENTARY if p in text]
    return {
        f"advanced: technical depth ({len(terms)} of {len(TECH_TERMS)} terms, need 8)": len(terms) >= 8,
        f"advanced: no elementary AI definitions (found {elementary})": not elementary,
    }


def key_point_checks(report, terms):
    text = " ".join(f"{s.title} {s.explanation}" for s in report.sections).lower()
    return {f"key point '{t}' explained in sections": t in text for t in terms}


# ---------------- Runner ----------------

def classify(error):
    if isinstance(error, BadRequestError) and "json_validate_failed" in str(error):
        return "MODEL OUTPUT ERROR"
    if isinstance(error, (APIStatusError, APIConnectionError)):
        return "PROVIDER ERROR"
    return "MODEL OUTPUT ERROR" if isinstance(error, (ReportCheckError, ValueError)) else "ERROR"


def run_case(name, chain, requirements, plan, extra_checks, log):
    print(f"\n========== {name} ==========")
    try:
        report = chain.invoke({
            "video_requirements": requirements.model_dump_json(),
            "research_plan": plan.model_dump_json(),
        })
    except Exception as e:
        # Only the error type and a short message (never the API key).
        # For malformed JSON, the END of the generation shows where it broke.
        message = str(e)
        print(f"  [FAIL] {classify(e)}: {type(e).__name__}: {message[:200]}")
        reason = re.search(r"Error: (jsonschema:[^\"']*)", message)
        if reason:
            print(f"         schema reason: {reason.group(1)[:300]}")
        if "failed_generation" in message:
            print(f"         ...generation tail: {message[-500:]}")
        return 1

    if not isinstance(report, ResearchReport):
        print(f"  [FAIL] expected ResearchReport, got {type(report).__name__}")
        return 1

    # Save the inputs with the report so every scenario can be reviewed later
    # (including the live Pipeline 1 -> 2 plan used by the integration test)
    log[name] = {
        "video_requirements": requirements.model_dump(),
        "research_plan": plan.model_dump(),
        "report": report.model_dump(),
    }
    print(f"  [PASS] API call succeeded and ResearchReport validated "
          f"({len(report.sections)} sections, {len(report.sources)} sources)")

    failures = 0
    checks = {**common_checks(report, requirements, plan), **extra_checks(report)}
    for check_name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {check_name}")
        failures += 0 if passed else 1

    # Warnings: reported for review, not counted as failures
    uncited_numbers = [n for text, ids in report_items(report) if not ids
                       for n in re.findall(r"\d[\d,.]*\d", text)]
    if uncited_numbers:
        print(f"  [WARN] numbers from model knowledge (unverified, uncited): {uncited_numbers}")
    if not report.uncertainties:
        print("  [WARN] uncertainties is empty (check whether the topic has debated points)")
    return failures


def run_tests(only=None):
    chain = create_research_report_chain()
    log, failures = {}, 0

    cases = [
        ("Test 1 - Beginner (heart)", HEART, "heart", beginner_checks),
        ("Test 2 - Short video (AI for beginners)", AI_BEGINNERS, "ai_beginners",
         lambda r: {**beginner_checks(r),
                    **key_point_checks(r, ["machine learning", "training data", "prediction"]),
                    f"2-4 examples for special instructions (got {len(r.examples)})":
                        2 <= len(r.examples) <= 4}),
        ("Test 3 - Advanced (transformers)", TRANSFORMERS, "transformers",
         lambda r: {**advanced_checks(r),
                    **key_point_checks(r, ["attention", "embedding", "positional", "inference"])}),
    ]
    for name, requirements, plan_key, extra in cases:
        if only and plan_key != only:
            continue
        plan = ResearchPlan.model_validate(PLANS[plan_key])
        failures += run_case(name, chain, requirements, plan, extra, log)

    if not only or only == "integration":
        print("\n========== Test 4 - Integration (Pipeline 1 -> 2 -> 3) ==========")
        try:
            requirements = create_video_requirements_chain().invoke({"user_prompt": "Explain black holes."})
            plan = create_research_planning_chain().invoke(
                {"user_request": requirements.model_dump_json(indent=2)})
            print(f"  P1: {requirements.duration_minutes} min, {requirements.depth_level}, "
                  f"{requirements.target_audience} | P2: {len(plan.research_questions)} questions")
        except Exception as e:
            print(f"  [FAIL] {classify(e)} in Pipeline 1/2: {type(e).__name__}: {str(e)[:300]}")
            failures += 1
        else:
            extra = beginner_checks if requirements.depth_level == "beginner" else (lambda r: {})
            failures += run_case("Test 4 - Research report", chain, requirements, plan, extra, log)

    Path("tests/output").mkdir(exist_ok=True)
    Path("tests/output/research_reports.json").write_text(
        json.dumps(log, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nReports saved to tests/output/research_reports.json")
    print(f"Total failed checks: {failures}")
    return failures


if __name__ == "__main__":
    # Optional: run one scenario, e.g. `python -m tests.test_research_report heart`
    sys.exit(1 if run_tests(sys.argv[1] if len(sys.argv) > 1 else None) else 0)
