"""Offline regression test: no claim can ever be marked verified in V1.

No API calls. Uses the pipeline's real post-processing
(drop_unsupported_citations + build_report) on cases found in review:
  - a citation to the wrong article (LIGO claim, excerpt never names LIGO)
  - a FALSE claim that shares the right words with its excerpt
    (positional encodings "added at every layer"), which word matching keeps

Run from the project root:
    python -m tests.test_research_report_labels
"""

import sys

from pydantic import ValidationError

from pipelines.research_report import build_report, drop_unsupported_citations
from schemas.research_report_schema import ResearchReport, ResearchReportDraft, UNVERIFIED

# Short excerpts written for this test (same wording pattern as the real ones)
SOURCES = [
    {"id": 1, "title": "Transformer (deep learning)",
     "url": "https://en.wikipedia.org/wiki/Transformer_(deep_learning)",
     "excerpt": "Self-attention cannot see order on its own, so transformers add positional "
                "encodings to keep information about the order of tokens across the network layers."},
    {"id": 2, "title": "Binary black hole",
     "url": "https://en.wikipedia.org/wiki/Binary_black_hole",
     "excerpt": "Merging pairs of black holes release energy as gravitational waves, making "
                "binary black holes a potential source of such waves."},
]

FALSE_CLAIM = "Positional encodings are added at every layer to preserve order information across the network."
WRONG_ARTICLE_CLAIM = "Gravitational waves from merging black holes are detected by observatories like LIGO."


def make_draft():
    return ResearchReportDraft(
        topic="Regression test",
        overview="Test report.",
        sections=[{"title": "Positional encoding", "explanation": FALSE_CLAIM,
                   "question_numbers": [1], "related_source_ids": [1]}],
        key_facts=[
            {"statement": FALSE_CLAIM, "source_ids": [1]},
            {"statement": WRONG_ARTICLE_CLAIM, "source_ids": [2]},
        ],
        examples=[{"example": "Translating a sentence", "concept_explained": "word order",
                   "source_ids": [1]}],
        misconceptions=[{"misconception": "Order does not matter",
                         "correction": "Transformers add positional encodings to keep order information.",
                         "source_ids": [1]}],
        uncertainties=[],
    )


def run_checks():
    draft = make_draft()
    drop_unsupported_citations(draft, SOURCES)
    report = build_report(draft, SOURCES)
    claims = [*report.key_facts, *report.examples, *report.misconceptions]
    facts = {f.statement: f for f in report.key_facts}

    checks = {
        "false claim with matching words keeps its citation (shows matching is not verification)":
            facts[FALSE_CLAIM].source_ids == [1],
        "...but that false claim is still labelled Unverified":
            facts[FALSE_CLAIM].status == UNVERIFIED,
        "wrong-article citation (LIGO not in excerpt) is removed by matching":
            facts[WRONG_ARTICLE_CLAIM].source_ids == [],
        "every claim in the final report is labelled Unverified":
            all(c.status == UNVERIFIED for c in claims),
        "no claim status contains the word 'verified' without 'un'":
            all(c.status.lower().startswith("unverified") for c in claims),
        "the LLM schema has no status field (the model cannot set it)":
            "status" not in str(ResearchReportDraft.model_json_schema()),
    }

    # The final schema must reject any other status value
    data = report.model_dump()
    data["key_facts"][0]["status"] = "Verified"
    try:
        ResearchReport.model_validate(data)
        checks["status 'Verified' is rejected by the schema"] = False
    except ValidationError:
        checks["status 'Verified' is rejected by the schema"] = True

    failures = 0
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        failures += 0 if passed else 1
    print(f"\nTotal failed checks: {failures}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_checks() else 0)
