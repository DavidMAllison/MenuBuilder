"""Mediterranean-inspired tag, healthy swaps, and main-dish salads (Dec 19 2026).

One doctor recommended a Mediterranean diet and both adults want to lose some
weight, so the weekly menu leans healthier with one cheat meal. Three fields
on each recipe_metadata.json entry carry that:

  med_inspired   bool -- eats like a Mediterranean meal (see MED_RUBRIC). Any
                 cuisine counts; the dish just has to follow the guidelines,
                 as written or after its healthy_swaps.
  healthy_swaps  [{"swap", "replace", "with"}] -- only on recipes that need
                 them to qualify. "swap" is the line a person reads. "replace"
                 is a short phrase copied from the ingredient line it changes
                 (matched case-insensitively against structured names or raw
                 lines); null for a technique-only swap or an added
                 ingredient. "with" is the new {name, quantity, unit,
                 category}, or null to drop the ingredient.
  is_salad       bool -- a salad you eat as the dinner, not a side salad.

Swaps are always on: the shopping list buys the swapped ingredients, the prep
guide lists them, and the recipe page shows a "Healthier Swaps" section.
"""

import json
import re
from typing import Optional

MED_RUBRIC = """A recipe is med_inspired if it eats like a Mediterranean meal, whatever its cuisine:
- Mostly vegetables, legumes, whole grains or salad; protein is part of the plate, not the whole thing.
- Lean protein: fish, seafood, chicken, turkey, beans, eggs, pork tenderloin or loin.
- Olive oil, herbs, citrus, spices and yogurt sauces carry the flavor.
- Fine in moderation: white rice, pasta or tortillas when vegetables are still the bulk; cheese as an accent (feta, parmesan, cotija); a little butter to finish a sauce.
- NOT med_inspired: deep-fried or breaded (even baked or air-fried breading); cream, cheese or butter as the base of the dish; red meat or cured/fatty pork (beef, lamb, sausage, pork belly, ribs, pork shoulder) as the main protein; a big plate of refined carbs with little vegetable (pasta-centric dishes, burgers, pizza).
- A recipe that misses only by a little qualifies WITH swaps: less butter or cheese, Greek yogurt for sour cream/mayo/crema, light coconut milk, half-and-half for heavy cream, brown rice or whole-wheat pasta/tortillas, lean protein for a fatty cut, baked instead of fried tortilla strips. The dish must stay recognizable -- if it would need an overhaul, it is simply not med_inspired."""

SWAPS_HEADING = "## Healthier Swaps"

_SIDE_SALAD_RE = re.compile(r"\bwith\b.*\bsalad\b", re.IGNORECASE)


def infer_is_salad(title: str) -> bool:
    """Main-dish salad by title. "X with Y Salad" is a side salad; wraps are
    wraps. Title-only, like is_soup -- correct misses by hand in the JSON."""
    t = title.lower()
    return "salad" in t and "wrap" not in t and not _SIDE_SALAD_RE.search(title)


def _with_text(w: dict) -> str:
    return " ".join(str(w.get(k, "")).strip() for k in ("quantity", "unit", "name") if str(w.get(k, "")).strip())


def apply_swaps(ingredients: list, swaps: Optional[list], raw: bool = False) -> list:
    """The ingredient list with a recipe's healthy_swaps applied -- what to buy.
    Structured lists ({name, quantity, unit, category}) or raw strings (raw=True).
    A swap whose phrase matches nothing is skipped rather than guessed at."""
    if not swaps:
        return list(ingredients)
    out = list(ingredients)
    for s in swaps:
        rep, new = s.get("replace"), s.get("with")
        if not rep:
            if new:  # an added ingredient
                out.append(_with_text(new) if raw else dict(new))
            continue
        for i, ing in enumerate(out):
            text = ing if raw else str(ing.get("name", ""))
            if rep.lower() in str(text).lower():
                if new is None:
                    out.pop(i)
                elif raw:
                    out[i] = _with_text(new)
                else:
                    out[i] = {**ing, **{k: v for k, v in new.items() if v or k == "quantity"}}
                break
    return out


def swap_lines(recipe: dict) -> list:
    return [s["swap"] for s in recipe.get("healthy_swaps") or [] if s.get("swap")]


def annotate_prep(steps: list, swaps: Optional[list]) -> list:
    """Prep steps that name a swapped-out ingredient get "(use X)" appended, so
    "Cook white rice" doesn't send someone to the wrong bag."""
    out = []
    for step in steps:
        for s in swaps or []:
            rep, new = s.get("replace"), s.get("with")
            if rep and new and new.get("name", "").lower() != rep.lower() and rep.lower() in step.lower():
                step = f"{step} (use {new['name']})"
                break
        out.append(step)
    return out


def swaps_md_section(swaps: Optional[list]) -> str:
    lines = swap_lines({"healthy_swaps": swaps})
    if not lines:
        return ""
    return "\n".join([SWAPS_HEADING, "", *[f"- {line}" for line in lines], ""])


def upsert_swaps_section(md: str, swaps: Optional[list]) -> str:
    """Replace (or add, at the end) the Healthier Swaps section of a recipe
    .md, leaving everything else in the file as it was."""
    pattern = re.compile(rf"\n*^{re.escape(SWAPS_HEADING)}\n.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)
    if not swaps and not pattern.search(md):
        return md  # nothing to add or remove: leave the file byte-for-byte
    body = pattern.sub("\n", md).rstrip("\n") + "\n"
    section = swaps_md_section(swaps)
    return f"{body}\n{section}" if section else body


def validate_swaps(swaps: list, ingredient_lines: list) -> list:
    """Keep only swaps whose replace phrase hits exactly one ingredient line --
    an ambiguous phrase would swap the wrong thing on the shopping list."""
    lowered = [str(x).lower() for x in ingredient_lines]
    good = []
    for s in swaps or []:
        if not isinstance(s, dict) or not s.get("swap"):
            continue
        rep = s.get("replace")
        if rep and sum(rep.lower() in line for line in lowered) != 1:
            continue
        w = s.get("with")
        if w is not None and not (isinstance(w, dict) and w.get("name")):
            continue
        good.append({"swap": s["swap"], "replace": rep or None, "with": w})
    return good


_DIET_PROMPT = """Classify this recipe. Reply with JSON only -- no prose.

health: one of Heart-Healthy, Moderate, Indulgent.
- Heart-Healthy: lean protein (chicken breast, fish, legumes), low saturated fat, low sodium, vegetable-heavy
- Moderate: regular chicken or pork, some cream/cheese, restaurant-style but not excessive
- Indulgent: fried foods, red meat, heavy cream/butter sauces, high sodium, treat-meal territory

med_inspired: true or false.
{rubric}

healthy_swaps: [] if the recipe qualifies as written or does not qualify at all. Otherwise the swaps that make it qualify, each:
  {{"swap": "Greek yogurt instead of sour cream (1/2 cup)",
    "replace": "<short phrase copied exactly from the ONE ingredient line it changes, or null for a technique-only change>",
    "with": {{"name": "plain greek yogurt", "quantity": "0.5", "unit": "cup"}} or null to drop the ingredient}}

Recipe: {title}
Ingredients:
{ingredients}
Instructions (start):
{instructions}

Reply format:
{{"health": "...", "med_inspired": true, "healthy_swaps": []}}"""


def classify_diet(title: str, ingredients: list, instructions: Optional[list] = None,
                  client=None) -> Optional[dict]:
    """One model call at intake: {"health", "med_inspired", "healthy_swaps"}.
    Replaces the separate health-only call each intake path made, so tagging
    a new recipe costs no extra call. None on failure -- the caller falls back
    to health "Moderate" and leaves med_inspired out, so it reads as untagged
    rather than as a confident "no"."""
    lines = [i if isinstance(i, str) else _with_text(i) for i in ingredients]
    try:
        if client is None:
            import anthropic
            client = anthropic.Anthropic()
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=800,
            messages=[{"role": "user", "content": _DIET_PROMPT.format(
                rubric=MED_RUBRIC, title=title,
                ingredients="\n".join(f"- {x}" for x in lines),
                instructions="\n".join(f"- {x}" for x in (instructions or [])[:6]),
            )}],
        )
        m = re.search(r"\{.*\}", resp.content[0].text, re.DOTALL)
        data = json.loads(m.group()) if m else {}
    except Exception as e:
        print(f"  [!] diet classification failed for {title}: {e}")
        return None
    health = data.get("health")
    if health not in ("Heart-Healthy", "Moderate", "Indulgent"):
        health = "Moderate"
    med = bool(data.get("med_inspired"))
    swaps = validate_swaps(data.get("healthy_swaps") or [], lines) if med else []
    return {"health": health, "med_inspired": med, "healthy_swaps": swaps}


def diet_fields(title: str, diet: Optional[dict]) -> dict:
    """The recipe_metadata.json fields for a classify_diet result."""
    out = {"is_salad": infer_is_salad(title)}
    if diet is not None:
        out["med_inspired"] = diet["med_inspired"]
        if diet["healthy_swaps"]:
            out["healthy_swaps"] = diet["healthy_swaps"]
    return out
