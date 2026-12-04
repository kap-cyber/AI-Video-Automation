"""Phase 2A - environmental effects for Pipeline 10 (local FFmpeg only, no APIs).

Effects (applied AFTER the camera move, on the 1280x720 frame, so they behave
like atmosphere in front of the lens):
    fog, dust, rain, snow      generated particle / noise layers, alpha-blended
    light_flicker, lightning   time-varying brightness (and a cool tint for lightning)

Selection is rule based (no LLM): conservative keyword rules over each shot's
English fields, with exclusions for diagrams / cross-sections / close-ups and
for phrases like "after the rain". At most MAX_EFFECTS_PER_SHOT per shot.
The plan is saved as effects_plan.json in the run folder; an existing plan file
is used as is (it can be reviewed or edited before rendering).

Every random element is seeded from the shot ID and effect name, so the same
inputs always give the same frames.
"""

import hashlib
import json
import re
from pathlib import Path

EFFECT_TYPES = ("fog", "dust", "rain", "snow", "light_flicker", "lightning")
PRIORITY = ("lightning", "rain", "snow", "light_flicker", "fog", "dust")
MAX_EFFECTS_PER_SHOT = 2
INTENSITIES = ("light", "medium")
PLAN_NAME = "effects_plan.json"

# --- Selection rules (English shot text; whole words) ---
KEYWORDS = {
    "lightning": r"lightning|thunderstorm|thunder",
    "rain": r"rain|raining|rainy|rainfall|rainstorm|downpour|drizzle|monsoon|storm",
    "snow": r"snow|snowing|snowy|snowfall|snowflakes?|blizzard",
    "light_flicker": r"candles?|candlelight|lanterns?|torch(?:es)?|campfire|bonfire|fireplace|"
                     r"flickering|firelight",
    "fog": r"fog|foggy|mist|misty|haze|hazy|eerie|haunted|murky",
    "dust": r"dust|dusty|dust motes|abandoned|attic|ruins|ancient library|sunbeams? through",
}
# Rain words that do NOT mean it is raining now
NOT_RAINING = re.compile(r"\b(after|post)[- ](the )?(rain|rainfall|storm|rainstorm)\b|\bwet\b(?! weather)",
                         re.IGNORECASE)
# Shots where atmosphere would distract or be physically wrong
EXCLUDE = re.compile(
    r"\b(diagram|schematic|infographic|chart|graph|cross[- ]section|cutaway|cut-away|macro|"
    r"microscopic|molecules?|atoms?|cells?|inside (the|a|an) |interior of|close[- ]up of)\b",
    re.IGNORECASE)


def shot_text(shot) -> str:
    """The English fields of a storyboard shot used for selection."""
    parts = [shot.visual_description, shot.image_prompt, getattr(shot, "key_concept", "") or ""]
    parts += list(getattr(shot, "must_show", []) or [])
    parts += [f.label for f in getattr(shot, "focus_points", []) or []]
    return " ".join(parts)


def select_effects(shot) -> list[dict]:
    """[{type, intensity, seed}] for one shot (empty for diagrams, close-ups, etc.)."""
    text = shot_text(shot)
    if EXCLUDE.search(text):
        return []
    found = []
    for effect in PRIORITY:
        if not re.search(rf"\b(?:{KEYWORDS[effect]})\b", text, re.IGNORECASE):
            continue
        if effect == "rain" and NOT_RAINING.search(text) and not re.search(
                r"\b(raining|downpour|rainstorm|heavy rain|falling rain)\b", text, re.IGNORECASE):
            continue
        found.append(effect)
    if "lightning" in found and "rain" not in found and re.search(r"\bstorm|thunderstorm\b", text, re.IGNORECASE):
        found.insert(1, "rain")
    return [{"type": e, "intensity": "medium", "seed": effect_seed(shot.shot_id, e)}
            for e in found[:MAX_EFFECTS_PER_SHOT]]


def effect_seed(shot_id: str, effect: str) -> int:
    return int(hashlib.sha256(f"{shot_id}:{effect}".encode()).hexdigest()[:8], 16) % 2_000_000_000


def plan_effects(storyboard) -> dict:
    return {"version": 1, "note": "Phase 2A environmental effects; edit before rendering if needed.",
            "shots": {s.shot_id: select_effects(s) for s in storyboard.shots}}


def plan_problems(plan: dict, shot_ids: list[str]) -> list[str]:
    """Validation of a (possibly hand-edited) effects plan."""
    problems = []
    if not isinstance(plan, dict) or not isinstance(plan.get("shots"), dict):
        return [f"{PLAN_NAME} has no 'shots' mapping"]
    for shot_id, effects in plan["shots"].items():
        if shot_id not in shot_ids:
            problems.append(f"{PLAN_NAME}: {shot_id} is not in the storyboard")
            continue
        if not isinstance(effects, list) or len(effects) > MAX_EFFECTS_PER_SHOT:
            problems.append(f"{PLAN_NAME}: {shot_id} needs a list of at most {MAX_EFFECTS_PER_SHOT} effects")
            continue
        for e in effects:
            if not isinstance(e, dict) or e.get("type") not in EFFECT_TYPES:
                problems.append(f"{PLAN_NAME}: {shot_id} has an unknown effect {e!r}")
            elif e.get("intensity", "medium") not in INTENSITIES:
                problems.append(f"{PLAN_NAME}: {shot_id} {e['type']} intensity must be one of {INTENSITIES}")
            elif not isinstance(e.get("seed", 0), int):
                problems.append(f"{PLAN_NAME}: {shot_id} {e['type']} seed must be an integer")
    return problems


def load_or_create_plan(run_dir: Path, storyboard) -> tuple[dict, bool]:
    """(plan, created). An existing effects_plan.json is used unchanged."""
    path = Path(run_dir) / PLAN_NAME
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8")), False
    plan = plan_effects(storyboard)
    path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    return plan, True


# ---------------- FFmpeg filter builders (pure) ----------------
# Each builder returns (graph_lines, output_label) turning [inp] into [out].
# W x H is the camera output frame; all layers loop a single generated frame,
# scrolled for motion, so cost is low and output is deterministic.

STRENGTH = {"light": 0.6, "medium": 1.0}


def particle_mask(tag: str, seed: int, w: int, h: int, threshold: int, rows: int | None = None) -> str:
    """One frame of sparse white dots on black (two seeded noise frames multiplied,
    then thresholded), as filter text producing [tag]. `rows` < h stretches dots
    vertically into streaks (rain)."""
    gen_h = rows or h
    return (f"color=c=black:s={w}x{gen_h}:r=30:d=0.04,format=gray,split[{tag}a][{tag}b];"
            f"[{tag}a]noise=alls=100:all_seed={seed % 2_000_000_000}[{tag}n1];"
            f"[{tag}b]noise=alls=100:all_seed={(seed * 7 + 13) % 2_000_000_000}[{tag}n2];"
            f"[{tag}n1][{tag}n2]blend=all_mode=multiply,lut=c0='if(gt(val\\,{threshold})\\,255\\,0)'"
            + (f",scale={w}:{h}:flags=neighbor" if rows else "") + f"[{tag}]")


def layer(tag: str, mask_chain: str, colour: str, opacity: float, w: int, h: int) -> list[str]:
    """Colour layer whose alpha is the processed mask, as [tag]."""
    return [f"[{tag}m]{mask_chain},lut=c0='val*{opacity:.3f}'[{tag}alpha]",
            f"color=c={colour}:s={w}x{h}:r=30,format=yuva420p[{tag}col]",
            f"[{tag}col][{tag}alpha]alphamerge[{tag}]"]


def build_effect(effect: dict, inp: str, out: str, w: int, h: int, fps: int, frames: int) -> list[str]:
    kind, seed = effect["type"], int(effect.get("seed", 0))
    k = STRENGTH[effect.get("intensity", "medium")]
    tag = f"fx{kind[:3]}{abs(seed) % 10000}"
    if kind == "rain":
        lines = []
        for i, (thr, rows, speed, op, blur) in enumerate(((40, h // 10, 0.050, 0.55, 1), (46, h // 6, 0.030, 0.35, 0))):
            t = f"{tag}{i}"
            lines.append(particle_mask(f"{t}m", seed + i, w, h, thr, rows))
            lines += layer(t, f"loop=loop=-1:size=1,scroll=v={-speed},gblur=sigma={0.4 + blur * 0.4}",
                           "0xDDE6F0", op * k, w, h)
        return lines + [f"[{inp}][{tag}0]overlay=format=auto[{tag}x]", f"[{tag}x][{tag}1]overlay=format=auto[{out}]"]
    if kind in ("snow", "dust"):
        lines = []
        cfg = (((55, -0.0040, 0.0008, 1.6, 0.85), (60, -0.0022, -0.0005, 1.0, 0.6)) if kind == "snow"
               else ((60, 0.0005, 0.0004, 1.0, 0.45), (62, 0.0003, -0.0003, 0.7, 0.35)))
        colour = "0xFFFFFF" if kind == "snow" else "0xF2DDB8"
        for i, (thr, v, hz, sigma, op) in enumerate(cfg):
            t = f"{tag}{i}"
            lines.append(particle_mask(f"{t}m", seed + i, w, h, thr))
            lines += layer(t, f"gblur=sigma={sigma},lut=c0='min(val*{9 if kind == 'snow' else 7}\\,255)',"
                              f"loop=loop=-1:size=1,scroll=v={v}:h={hz}", colour, op * k, w, h)
        return lines + [f"[{inp}][{tag}0]overlay=format=auto[{tag}x]", f"[{tag}x][{tag}1]overlay=format=auto[{out}]"]
    if kind == "fog":
        # large soft patches (perlin scale 3), contrast-stretched, drifting sideways
        return [f"perlin=s=320x180:r={fps}:octaves=4:persistence=0.55:xscale=2.6:yscale=3:tscale=0.2:"
                f"random_mode=seed:random_seed={seed},format=gray,lut=c0='clip((val-95)*2.4\\,0\\,255)',scroll=h=0.0007,"
                f"gblur=sigma=2,scale={w}:{h}:flags=bicubic,lut=c0='val*{0.55 * k:.3f}'[{tag}alpha]",
                f"color=c=0xD9DEE3:s={w}x{h}:r={fps},format=yuva420p[{tag}col]",
                f"[{tag}col][{tag}alpha]alphamerge[{tag}]",
                f"[{inp}][{tag}]overlay=format=auto[{out}]"]
    if kind == "light_flicker":
        p1, p2 = (seed % 628) / 100, (seed // 7 % 628) / 100
        a = 0.035 * k
        return [f"[{inp}]eq=brightness='{a:.4f}*(0.6*sin(2*PI*1.3*t+{p1})+0.4*sin(2*PI*3.7*t+{p2}))'"
                f":eval=frame[{out}]"]
    if kind == "lightning":
        seconds = frames / fps
        t1 = round(seconds * (0.25 + (seed % 35) / 100), 2)
        flashes = [(t1, 0.22 * k), (round(t1 + 0.14, 2), 0.12 * k)]
        if seconds > 7:
            t2 = round(seconds * (0.72 + (seed // 11 % 12) / 100), 2)
            flashes.append((t2, 0.18 * k))
        bright = "+".join(f"{b:.3f}*between(t\\,{s}\\,{round(s + 0.07, 2)})" for s, b in flashes)
        window = "+".join(f"between(t\\,{s}\\,{round(s + 0.2, 2)})" for s, _ in flashes)
        return [f"[{inp}]eq=brightness='{bright}':eval=frame,"
                f"colortemperature=temperature=9000:mix=0.6:enable='{window}'[{out}]"]
    raise ValueError(f"unknown effect: {kind!r}")


def effects_graph(effects: list[dict], inp: str, w: int, h: int, fps: int, frames: int) -> tuple[list[str], str]:
    """All effects of one shot chained after [inp]; returns (graph lines, final label)."""
    lines, current = [], inp
    for i, effect in enumerate(effects):
        out = f"fxout{i}"
        lines += build_effect(effect, current, out, w, h, fps, frames)
        current = out
    return lines, current
