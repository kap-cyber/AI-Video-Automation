"""Offline unit test for Pipeline 6's sentence splitting, assembly and checks (no API calls).

Run from the project root:
    python -m tests.test_storyboard_generation_offline
"""

import json
import sys
from pathlib import Path

from pipelines.storyboard_generation import (
    TARGET_SHOT_SECONDS, assemble_storyboard, scene_sentences, spoken_seconds,
    split_sentences, storyboard_problems,
)
from schemas.script_schema import VideoScript
from schemas.storyboard_schema import ShotDraft, StoryboardDraft
from schemas.visual_style_guide_schema import VisualStyleGuide

FIXTURES = Path(__file__).parent / "fixtures"
SCRIPTS = {k: VideoScript.model_validate(v) for k, v in
           json.loads((FIXTURES / "video_scripts.json").read_text(encoding="utf-8")).items()
           if k != "note"}
GUIDES = json.loads((FIXTURES / "style_guides.json").read_text(encoding="utf-8"))


def shot(scene, first, last, **changes):
    data = dict(script_scene_number=scene, first_sentence=first, last_sentence=last,
                visual_description="A cross-section of the human heart in a dark studio.",
                image_prompt="Cross-section of a human heart showing four chambers, centred, "
                             "dark background",
                camera_movement="zoom_in", transition="crossfade",
                # Phase 1 visual plan (valid by default)
                key_concept="The four chambers of the human heart",
                must_show=["four heart chambers"], must_avoid=["a cartoon heart shape"],
                focus_points=[{"label": "heart", "x": 0.5, "y": 0.5}], animation="push_to_focus")
    return ShotDraft(**{**data, **changes})


def greedy_draft(script):
    """A realistic draft: group consecutive sentences up to 2 per shot and the target length."""
    shots = []
    for number, sentences in scene_sentences(script).items():
        i = 1
        while i <= len(sentences):
            last = i
            if (i < len(sentences) and spoken_seconds(" ".join(sentences[i - 1:i + 1]))
                    <= TARGET_SHOT_SECONDS[1]):
                last = i + 1
            shots.append(shot(number, i, last))
            i = last + 1
    return StoryboardDraft(shots=shots)


def errors_of(draft, script, guide=None):
    return storyboard_problems(draft, script, guide)[0]


def synthetic_case(word_counts, ranges):
    """(errors, warnings) for a 3-scene script whose scene 1 has sentences of the
    given word counts, shot with the given (first, last) ranges. Scenes 2-3 are
    one short sentence each and get one shot each."""
    sentence = lambda n: " ".join(["शब्द"] * (n - 1) + ["अंत।"])
    script = VideoScript(title="परीक्षण", language="Hindi", scenes=[
        {"scene_number": 1, "scene_title": "शुरुआत", "scene_type": "introduction",
         "narration": " ".join(sentence(n) for n in word_counts), "key_message": "संदेश"},
        {"scene_number": 2, "scene_title": "मुख्य", "scene_type": "main_content",
         "narration": sentence(10), "key_message": "संदेश"},
        {"scene_number": 3, "scene_title": "अंत", "scene_type": "conclusion",
         "narration": sentence(10), "key_message": "संदेश"},
    ])
    shots = [shot(1, a, b) for a, b in ranges] + [shot(2, 1, 1), shot(3, 1, 1)]
    return storyboard_problems(StoryboardDraft(shots=shots), script)


def run_checks():
    heart, transformers = SCRIPTS["heart"], SCRIPTS["transformers"]
    good = greedy_draft(heart)
    board = assemble_storyboard(good, heart)

    rebuilt = {}
    for s in board.shots:
        rebuilt.setdefault(s.script_scene_number, []).append(s.narration_segment)
    exact = all(" ".join(rebuilt[sc.scene_number]) == " ".join(sc.narration.split())
                for sc in heart.scenes)

    def broken(transform):
        shots = list(good.shots)
        transform(shots)
        return errors_of(StoryboardDraft(shots=shots), heart)

    first_scene = heart.scenes[0].scene_number
    n_first = len(scene_sentences(heart)[first_scene])
    trans_errors, trans_warnings = storyboard_problems(greedy_draft(transformers), transformers)
    guide = VisualStyleGuide.model_validate(GUIDES["heart"])

    checks = {
        "splitter keeps every script exactly (rejoin == original)": all(
            " ".join(split_sentences(sc.narration)) == " ".join(sc.narration.split())
            for script in SCRIPTS.values() for sc in script.scenes),
        "realistic draft on heart: no errors": errors_of(good, heart, guide) == [],
        "assembled narration_segments rebuild every scene exactly": exact,
        "shot_ids are SHOT_001.. sequential": [s.shot_id for s in board.shots]
            == [f"SHOT_{i:03d}" for i in range(1, len(board.shots) + 1)],
        "last transition is 'none' (set in code)": board.shots[-1].transition == "none",
        "durations computed from words at 130 wpm": all(
            abs(s.estimated_duration_seconds - spoken_seconds(s.narration_segment)) < 0.1
            for s in board.shots),
        "gap detected": any("missing" in e for e in broken(lambda s: s.pop(1))),
        "overlap detected": any("twice" in e for e in broken(
            lambda s: s.insert(1, shot(first_scene, 1, 1)))),
        "missing sentences at scene end detected": any(
            "at the end" in e or "no shots" in e for e in broken(lambda s: s.pop())),
        "reversed range detected": any("reversed" in e for e in broken(
            lambda s: s.__setitem__(0, shot(first_scene, 2, 1)))),
        "range past the scene end detected": any("only" in e for e in broken(
            lambda s: s.insert(0, shot(first_scene, n_first + 1, n_first + 1)))),
        "scene order enforced": any("order" in e for e in broken(lambda s: s.reverse())),
        "unknown scene detected": any("do not exist" in e for e in broken(
            lambda s: s.append(shot(99, 1, 1)))),
        "multi-sentence shot over 12 s is an error": any("groups" in e for e in errors_of(
            StoryboardDraft(shots=[shot(sc.scene_number, 1, len(scene_sentences(heart)[sc.scene_number]))
                                   for sc in heart.scenes]), heart)),
        "realistic transformers draft has no errors": trans_errors == [],
        # 13 s tolerance on the 12 s target (durations are estimates)
        "multi-sentence shot of 12-13 s (27 words, ~12.5 s) is accepted":
            synthetic_case([13, 14], [(1, 2)]) == ([], []),
        "multi-sentence shot above 13 s (30 words, ~13.8 s) is an error":
            any("groups" in e for e in synthetic_case([15, 15], [(1, 2)])[0]),
        "single sentence above 13 s (35 words, ~16.2 s) is only a warning":
            (lambda r: r[0] == [] and len(r[1]) == 1)(synthetic_case([35], [(1, 1)])),
        "single sentence of 12-13 s (27 words) gives no warning":
            synthetic_case([27], [(1, 1)]) == ([], []),
        "Hindi in image_prompt rejected": any("English" in e for e in broken(
            lambda s: s.__setitem__(0, shot(first_scene, s[0].first_sentence, s[0].last_sentence,
                                            image_prompt="दिल का चित्र")))),
        "text/label wording in image_prompt rejected": any("must not mention" in e for e in broken(
            lambda s: s.__setitem__(0, shot(first_scene, s[0].first_sentence, s[0].last_sentence,
                                            image_prompt="Heart diagram with labels and text")))),
        "style repeated in image_prompt rejected": any("repeat the style" in e for e in errors_of(
            StoryboardDraft(shots=[shot(good.shots[0].script_scene_number, good.shots[0].first_sentence,
                                        good.shots[0].last_sentence,
                                        image_prompt="Heart, deep red #D32F2F")] + list(good.shots[1:])),
            heart, guide)),
        "long visual_description rejected": any("one short sentence" in e for e in broken(
            lambda s: s.__setitem__(0, shot(first_scene, s[0].first_sentence, s[0].last_sentence,
                                            visual_description="A heart. It beats. Blood flows.")))),
    }
    failures = 0
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        failures += 0 if passed else 1
    print(f"\n  info: realistic drafts -> shots per script: "
          + ", ".join(f"{k}={len(greedy_draft(v).shots)}" for k, v in SCRIPTS.items()))
    print(f"  info: transformers warnings: {trans_warnings}")
    print(f"\nTotal failed checks: {failures}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_checks() else 0)
