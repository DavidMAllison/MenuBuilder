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


_SOUP_KEYWORDS = [
    "soup", "stew", "chowder", "bisque", "gumbo", "posole", "pozole",
    "minestrone", "jjigae",
]
# "chili" deliberately excluded -- too often a spice modifier ("chili-rubbed",
# "chili oil", "chili powder") rather than the dish. Tag actual chili
# recipes manually.


def infer_is_soup(title: str) -> bool:
    """Keyword match on title -- soup and stew are treated as one tag per
    David's request; a stew is soup enough for this purpose."""
    t = title.lower()
    return any(w in t for w in _SOUP_KEYWORDS)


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


# Protein-only dinners (needs_veg_side, set by hand Dec 19 2026) get a green
# side salad: on the shopping list, in the prep guide and the day's reminder.
VEG_SIDE_LINE = "Serve with a side salad (greens, olive oil and lemon)"
VEG_SIDE_ITEM = {"name": "salad greens", "quantity": "1", "unit": "bag", "category": "Produce"}


def swap_lines(recipe: dict) -> list:
    lines = [s["swap"] for s in recipe.get("healthy_swaps") or [] if s.get("swap")]
    if recipe.get("needs_veg_side"):
        lines.append(VEG_SIDE_LINE)
    return lines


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

side_dish: true only if this is a side, starter or dip that is not a dinner on its own (a green salad with no protein, a vegetable side, a dip). Main-dish salads, soups, stews and bean dishes are false.

Recipe: {title}
Ingredients:
{ingredients}
Instructions (start):
{instructions}

Reply format:
{{"health": "...", "med_inspired": true, "healthy_swaps": [], "side_dish": false}}"""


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
    return {"health": health, "med_inspired": med, "healthy_swaps": swaps,
            "side_dish": bool(data.get("side_dish"))}


def diet_fields(title: str, diet: Optional[dict]) -> dict:
    """The recipe_metadata.json fields for a classify_diet result."""
    out = {"is_salad": infer_is_salad(title), "is_soup": infer_is_soup(title)}
    if diet is not None:
        out["med_inspired"] = diet["med_inspired"]
        if diet["healthy_swaps"]:
            out["healthy_swaps"] = diet["healthy_swaps"]
        if diet.get("side_dish"):
            out["side_dish"] = True
    return out


_BATCH_PROMPT = """Classify each recipe below. Reply with a JSON array only -- no prose, one object per recipe, using its [number] as "id".

health: one of Heart-Healthy, Moderate, Indulgent.
- Heart-Healthy: lean protein (chicken breast, fish, legumes), low saturated fat, low sodium, vegetable-heavy
- Moderate: regular chicken or pork, some cream/cheese, restaurant-style but not excessive
- Indulgent: fried foods, red meat, heavy cream/butter sauces, high sodium, treat-meal territory

med_inspired: true or false.
{rubric}

healthy_swaps: [] if the recipe qualifies as written or does not qualify at all. Otherwise the swaps that make it qualify, each
  {{"swap": "...", "replace": "<short phrase copied exactly from the ONE ingredient line it changes, or null>", "with": {{"name": "...", "quantity": "...", "unit": "..."}} or null}}

side_dish: true only if this is a side, starter or dip that is not a dinner on its own (a green salad with no protein, a vegetable side, a dip). Main-dish salads, soups, stews and bean dishes are false.

Recipes:
{recipes}

Reply format:
[{{"id": 1, "health": "...", "med_inspired": true, "healthy_swaps": [], "side_dish": false}}, ...]"""

BATCH_SIZE = 10


def classify_diet_batch(recipes: list, client=None) -> dict:
    """classify_diet for many recipes, BATCH_SIZE per call (the unattended
    Saturday pipeline). recipes: [{"title", "ingredients"}]. Returns
    {index: diet}; recipes a call failed on are simply absent."""
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    out = {}
    for start in range(0, len(recipes), BATCH_SIZE):
        chunk = recipes[start:start + BATCH_SIZE]
        lines = [[i if isinstance(i, str) else _with_text(i) for i in r.get("ingredients") or []] for r in chunk]
        block = "\n\n".join(f"[{n}] {r.get('title', '')}\n" + "\n".join(f"- {x}" for x in ings)
                            for n, (r, ings) in enumerate(zip(chunk, lines), 1))
        try:
            resp = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=4000,
                messages=[{"role": "user", "content": _BATCH_PROMPT.format(rubric=MED_RUBRIC, recipes=block)}],
            )
            m = re.search(r"\[.*\]", resp.content[0].text, re.DOTALL)
            items = json.loads(m.group()) if m else []
        except Exception as e:
            print(f"  [!] diet batch failed ({len(chunk)} recipes): {e}")
            continue
        for item in items:
            try:
                n = int(item.get("id")) - 1
            except (TypeError, ValueError):
                continue
            if not 0 <= n < len(chunk):
                continue
            health = item.get("health")
            med = bool(item.get("med_inspired"))
            out[start + n] = {
                "health": health if health in ("Heart-Healthy", "Moderate", "Indulgent") else "Moderate",
                "med_inspired": med,
                "healthy_swaps": validate_swaps(item.get("healthy_swaps") or [], lines[n]) if med else [],
                "side_dish": bool(item.get("side_dish")),
            }
    return out


def stored_diet(entry: dict) -> Optional[dict]:
    """A classification already saved on an agent result (or email token
    payload), so Add to Collection doesn't classify it a second time."""
    if not isinstance(entry.get("med_inspired"), bool) or not entry.get("health"):
        return None
    return {"health": entry["health"], "med_inspired": entry["med_inspired"],
            "healthy_swaps": entry.get("healthy_swaps") or [], "side_dish": bool(entry.get("side_dish"))}


def tag_agent_results(results_dir, classify=classify_diet_batch) -> int:
    """Classify every agent_results/*_agent_results.json entry that has no
    med_inspired yet and write health/med_inspired/healthy_swaps back into
    the file. The weekly email, the partner's SMS batch and the menu site's
    New view all read these files. Returns the number tagged."""
    from pathlib import Path
    files = sorted(Path(results_dir).glob("*_agent_results.json"))
    todo = []  # (file, index, entry)
    loaded = {}
    for f in files:
        try:
            loaded[f] = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        todo += [(f, i, r) for i, r in enumerate(loaded[f]) if "med_inspired" not in r]
    if not todo:
        return 0
    got = classify([{"title": r.get("title", ""), "ingredients": r.get("ingredients") or []} for _, _, r in todo])
    changed = set()
    for n, (f, i, r) in enumerate(todo):
        if n in got:
            d = got[n]
            r.update(health=d["health"], med_inspired=d["med_inspired"])
            if d["healthy_swaps"]:
                r["healthy_swaps"] = d["healthy_swaps"]
            if d.get("side_dish"):
                r["side_dish"] = True
            changed.add(f)
    for f in changed:
        f.write_text(json.dumps(loaded[f], indent=2, ensure_ascii=False), encoding="utf-8")
    return len(got)
