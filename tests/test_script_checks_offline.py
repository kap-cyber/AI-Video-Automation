"""Offline unit test for Pipeline 4's deterministic checks (no API calls).

Run from the project root:
    python -m tests.test_script_checks_offline
"""

import sys

from pipelines.script_generation import (
    audience_mentions, target_audience_category, voiceover_symbols, word_range, word_target,
)
from tests.test_script_generation import load_fixture

BEGINNER, _ = load_fixture("ai_beginners")      # target_audience: Beginners
ADVANCED, _ = load_fixture("transformers")      # target_audience: Experienced software developers


def run_checks():
    other_b, same_b = audience_mentions("यह वीडियो डेवलपर्स के लिए है।", BEGINNER)
    other_a, same_a = audience_mentions("शुरुआती लोगों के लिए आसान भाषा।", ADVANCED)
    # Real sentence from the saved Transformers script
    other_s, same_s = audience_mentions(
        "इन आंतरिक तंत्रों की स्पष्ट समझ सॉफ्टवेयर डेवलपर्स को आधुनिक गहन शिक्षण "
        "मॉडलों को अधिक कुशलता से लागू करने और अनुकूलित करने में सक्षम बनाती है।", ADVANCED)
    clean_other, clean_same = audience_mentions("दिल चार कमरों में बंटा होता है।", BEGINNER)

    # Normal content that mentions people but does not address an audience
    content_sentences = [
        "विशेषज्ञों का मानना है कि यह पूरी तरह साबित नहीं हुआ है।",
        "शुरुआती चरण में दिल की धड़कन धीमी होती है।",
        "इंजीनियरों को गति और गुणवत्ता के बीच संतुलन बनाने के लिए विधि चुननी होती है।",
        "जब बच्चे दौड़ते हैं तो उनकी धड़कन तेज़ हो जाती है।",
        "पेशेवर खिलाड़ियों का दिल ज़्यादा मज़बूत होता है।",
        "जैसे छात्र अभ्यास से सीखते हैं, वैसे ही मॉडल सीखता है।",
    ]
    false_positives = [s for s in content_sentences
                       for req in (BEGINNER, ADVANCED) if any(audience_mentions(s, req))]

    checks = {
        "audience categories: Beginners -> beginners, developers -> experts/developers":
            target_audience_category(BEGINNER) == "beginners"
            and target_audience_category(ADVANCED) == "experts/developers",
        "beginner video addressed to developers -> different audience detected":
            bool(other_b) and not same_b,
        "developer video addressed to beginners -> different audience detected":
            bool(other_a) and not same_a,
        "developer video naming developers -> same audience named (prompt forbids)":
            bool(same_s) and not other_s,
        "ordinary narration -> no audience found": not clean_other and not clean_same,
        f"content mentioning experts/engineers/children/students is not flagged "
        f"(false positives: {false_positives})": not false_positives,
        "students addressed in a beginner video -> different audience detected":
            bool(audience_mentions("यह वीडियो छात्रों के लिए बनाया गया है।", BEGINNER)[0]),
        "underscore and slash detected as voiceover symbols":
            voiceover_symbols("एक बटा वर्गमूल डी_के, यानी 1/2") == ["/", "_"],
        "plain Hindi narration has no voiceover symbols":
            voiceover_symbols("दिल, खून और धड़कन — यही असली कहानी है।") == [],
        "length targets: 2/5/10 min -> 260/650/1300 words, +-10%":
            [word_target(m) for m in (2, 5, 10)] == [260, 650, 1300]
            and word_range(5) == (585, 715) and word_range(10) == (1170, 1430),
    }
    failures = 0
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        failures += 0 if passed else 1
    print(f"\nTotal failed checks: {failures}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_checks() else 0)
