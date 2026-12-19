"""
plan_utils.py -- Plan helpers shared by the MCP server and meal_swap.py.

meal_swap.execute_swap runs inside Keanu's process, which can't import the MCP
server, so anything both need to agree on (recipe-name resolution, the shopping
CSV, day-before reminders) lives here instead of being re-implemented in each.
The agent pipeline and suggest_meals share is_condiment_title from here too.
"""

import csv
import difflib
import io
import json
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path

try:
    _PARTNER_NAME = json.loads((Path(__file__).parent / "config.json").read_text()).get("partner_name", "Partner")
except (OSError, ValueError):
    _PARTNER_NAME = "Partner"
from typing import Callable, Optional

from healthy_swaps import VEG_SIDE_ITEM, apply_swaps
from intake_checks import buy_ahead_days, day_before_note

DAYS_ORDER = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def day_meals(val) -> list:
    """Normalize a selected_meals day value to a list of recipe name strings."""
    if isinstance(val, list):
        return [str(v) for v in val if v]
    return [str(val)] if val else []


def day_date_map(week_start: date) -> dict:
    """week_start is the plan's Monday; Sunday is the day before."""
    m = {"Sun": week_start - timedelta(days=1)}
    for i, day in enumerate(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]):
        m[day] = week_start + timedelta(days=i)
    return m


# ---------------------------------------------------------------------------
# Recipe-name resolution
# ---------------------------------------------------------------------------

# Words too generic to tie a name to one recipe.
_NAME_STOPWORDS = {"with", "and", "the", "style", "easy", "quick", "simple", "recipe"}


def current_plan_file(plan_dir: Path, today: Optional[date] = None) -> Optional[Path]:
    """The plan to show as "this week": the one whose week covers today, else
    the next upcoming one, else None. Files are named by the Monday and the
    week runs Sun-Sat. The old "file date <= tomorrow" rule hid a plan
    finalized on Saturday until Sunday and showed a stale week instead.
    A week that has ended is never "this week": the old latest-past fallback
    showed last week's meals on planning Sunday (Dec 6 2026) and a swap was
    aimed at it. Not for last week's meal logging -- that must never pick an
    upcoming plan."""
    today = today or date.today()
    weeks = []
    for f in plan_dir.glob("mealplan_*.json"):
        try:
            monday = date.fromisoformat(f.stem.replace("mealplan_", ""))
        except ValueError:
            continue
        weeks.append((monday - timedelta(days=1), monday + timedelta(days=5), f))
    covering = [w for w in weeks if w[0] <= today <= w[1]]
    if covering:
        return max(covering)[2]
    upcoming = [w for w in weeks if w[0] > today]
    if upcoming:
        return min(upcoming)[2]
    return None


def _norm_name(s: str) -> str:
    # Drop plan annotations ("[Heart-Healthy] *NEW*"), then punctuation, so
    # "Honey Tahini" == "Honey-Tahini" and "&" == "and" differences don't matter.
    # Accents folded: some keys are stored decomposed (e + combining accent), so
    # "Sautéed" in two Unicode forms -- or typed "Sauteed" -- never matched (Dec 2026).
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = re.sub(r"\[[^\]]*\]|\*[^*]*\*", " ", s.lower()).replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", s))


def _name_words(s: str) -> set:
    return {w for w in _norm_name(s).split() if len(w) >= 4 and w not in _NAME_STOPWORDS}


def find_recipe_key(name: str, recipes: dict) -> Optional[str]:
    """Resolve a name to its recipe_metadata key: exact, or exact apart from case
    and punctuation ("Honey Tahini" == "Honey-Tahini"). Anything looser is a
    guess, and guesses sent "Chicken and Radicchio Salad..." to Cumin-Cardamom
    Spiced Chicken ... Salad (Oct 2026) -- a name a person typed goes through
    name_candidates() and gets confirmed instead.
    """
    name_lower = name.lower().strip()
    for key in recipes:
        if key.lower() == name_lower:
            return key
    norm = _norm_name(name)
    if not norm:
        return None
    for key in recipes:
        if _norm_name(key) == norm:
            return key
    return None


def name_candidates(name: str, recipes: dict, limit: int = 3) -> list:
    """Recipes a typed name could mean, best first -- to put in front of a person
    ("Is this the right lemon chicken?"), never to pick from automatically. Two
    recipes can share every word of "lemon chicken"."""
    pool = {k: v for k, v in recipes.items()
            if isinstance(v, dict) and v.get("status") not in ("disliked", "ignored")}
    exact = find_recipe_key(name, pool)
    if exact:
        return [exact]
    norm, words = _norm_name(name), _name_words(name)
    if words:
        hits = [k for k in pool if words <= _name_words(k)]
    else:
        hits = [k for k in pool if norm and norm in _norm_name(k)]
    hits.sort(key=lambda k: -difflib.SequenceMatcher(None, norm, _norm_name(k)).ratio())
    return hits[:limit]


# ---------------------------------------------------------------------------
# Shopping CSV
# ---------------------------------------------------------------------------

# Canonical ingredient aliases — normalizes pantry staples before deduplication
_ING_ALIASES: dict[str, str] = {
    # Olive oil variants
    "extra-virgin olive oil":   "olive oil",
    "extra virgin olive oil":   "olive oil",
    # Salt variants
    "table salt":               "salt",
    "kosher salt":              "salt",
    "kosher or sea salt":       "salt",
    "fine salt":                "salt",
    "sea salt":                 "salt",
    "fleur de sel":             "salt",
    "flaky salt":               "salt",
    # Pepper variants
    "black pepper":             "pepper",
    "ground black pepper":      "pepper",
    "freshly ground pepper":    "pepper",
    "freshly ground black pepper": "pepper",
    "cracked black pepper":     "pepper",
    "white pepper":             "pepper",
    "ground white pepper":      "pepper",
    # Garlic variants
    "garlic clove":             "garlic",
    "garlic cloves":            "garlic",
    "minced garlic":            "garlic",
    # Ginger variants (fresh only — "ground ginger" is a dried spice, not aliased)
    "fresh ginger":             "ginger",
    "ginger root":              "ginger",
    "minced ginger":            "ginger",
    # Neutral oil variants
    "vegetable oil":            "neutral oil",
    "canola oil":               "neutral oil",
    "peanut oil":               "neutral oil",
    "grapeseed oil":            "neutral oil",
    "sunflower oil":            "neutral oil",
    "corn oil":                 "neutral oil",
    "oil":                      "neutral oil",
    # Chicken broth variants
    "chicken stock":            "chicken broth",
    "chicken bouillon":         "chicken broth",
    "low sodium chicken stock": "chicken broth",
    "low-sodium chicken stock": "chicken broth",
    "low sodium chicken broth": "chicken broth",
    "low-sodium chicken broth": "chicken broth",
    # Vegetable broth variants
    "vegetable stock":          "vegetable broth",
    "low sodium vegetable broth": "vegetable broth",
    "low-sodium vegetable broth": "vegetable broth",
    # Soy sauce variants
    "low sodium soy sauce":     "soy sauce",
    "low-sodium soy sauce":     "soy sauce",
    "tamari soy sauce":         "soy sauce",
    # Rice vinegar variants
    "natural rice vinegar":     "rice vinegar",
    "unseasoned rice vinegar":  "rice vinegar",
    "seasoned rice vinegar":    "rice vinegar",
    # Scallion / green onion variants
    "scallion":                 "green onions",
    "scallions":                "green onions",
    "green onion":              "green onions",
    # Cilantro variants
    "fresh cilantro":           "cilantro",
    "chopped cilantro":         "cilantro",
    "cilantro leaves":          "cilantro",
    # Parsley variants
    "fresh parsley":            "parsley",
    "chopped parsley":          "parsley",
    "flat-leaf parsley":        "parsley",
    "italian parsley":          "parsley",
    "fresh flat-leaf parsley":  "parsley",
    # Butter variants
    "unsalted butter":          "butter",
    "salted butter":            "butter",
    # Heavy cream variants
    "heavy whipping cream":     "heavy cream",
    "whipping cream":           "heavy cream",
    # Lemon juice variants
    "fresh lemon juice":        "lemon juice",
    "freshly squeezed lemon juice": "lemon juice",
    # Lime juice variants
    "fresh lime juice":         "lime juice",
    "freshly squeezed lime juice": "lime juice",
    # Flour variants
    "unbleached all-purpose flour": "all-purpose flour",
    "unbleached flour":         "all-purpose flour",
    "plain flour":              "all-purpose flour",
    # Onion variants
    "yellow onion":             "onion",
    "white onion":              "onion",
    "diced onion":              "onion",
    "chopped onion":            "onion",
    "chopped white onion":      "onion",
    "chopped yellow onion":     "onion",
    "medium onion":             "onion",
    # Red onion variants
    "red onion":                "red onions",
    # Chicken thigh variants
    "boneless, skinless chicken thighs":             "boneless skinless chicken thighs",
    "chicken thighs boneless skinless":             "boneless skinless chicken thighs",
    "skinless boneless chicken thighs":             "boneless skinless chicken thighs",
    # Either cut (intake_checks.apply_cut_swap) -- one Grocery item, buyer picks
    "boneless, skinless chicken breasts or thighs":  "boneless skinless chicken breasts or thighs",
    "boneless skinless chicken breast or thighs":    "boneless skinless chicken breasts or thighs",
    "boneless skinless chicken thighs or breast cutlets": "boneless skinless chicken breasts or thighs",
    # Chicken breast variants
    "boneless, skinless chicken breasts":           "boneless skinless chicken breasts",
    "boneless skinless chicken breast":             "boneless skinless chicken breasts",
    # Mint variants (fresh only — "dried mint" is distinct, don't merge)
    "fresh mint":               "mint",
    "mint leaves":              "mint",
    # Basil variants (fresh only — dried basil is distinct)
    "fresh basil":              "basil",
    "basil leaves":             "basil",
    # NOTE: fresh thyme/rosemary intentionally NOT aliased to "thyme"/"rosemary"
    # because "dried thyme" and "dried rosemary" are different shopping items.
    # NOTE: cumin seeds, coriander seeds, ground ginger intentionally NOT aliased
    # to ground cumin / coriander / ginger — different products.
    # NOTE: plain "chopped tomatoes" intentionally NOT aliased — could be fresh or canned.
    # Only explicitly-canned variants are merged.
    "canned diced tomatoes":    "diced tomatoes",
    "canned chopped tomatoes":  "diced tomatoes",
}


def cuisine_name(value, known=None) -> str:
    """One cuisine string for recipe_metadata.json. ld+json recipeCuisine can be a
    list (butterjoykitchen: ["Chinese", "Taiwanese"]) or one joined string (ATK:
    "Chinese, Asia", "Mexican, American, Latin America & Caribbean, US & Canada")
    -- variety rules map one cuisine to a family, and readers (Keanu's similarity
    check) join it as a string. Keeps the first part found in `known` (the
    cuisine family map), else the first part."""
    if isinstance(value, (list, tuple)):
        parts = [v for v in value if isinstance(v, str)]
    elif isinstance(value, str):
        parts = re.split(r"[,;/]", value)
    else:
        return ""
    parts = [p.strip() for p in parts if p and p.strip()]
    if not parts:
        return ""
    known_lower = {k.lower(): k for k in (known or ())}
    return next((known_lower[p.lower()] for p in parts if p.lower() in known_lower), parts[0])


def canonical_ing(name: str) -> str:
    lower = name.lower().strip()
    return _ING_ALIASES.get(lower, lower)


def display_ing(name: str) -> str:
    """Return canonical alias if one exists, else the original name (preserves case)."""
    lower = name.lower().strip()
    return _ING_ALIASES.get(lower, name)


def build_shopping_csv(selected: dict, week_start: date, recipes: dict,
                       condiment_ingredients: Callable[[str], list] = lambda name: [],
                       lunch_state_file: Optional[Path] = None,
                       garden_herbs: frozenset = frozenset()) -> str:
    """
    Generate shopping CSV content, aggregating duplicate ingredients across recipes.
    Format: Item, Notes (qty + meal context), Date (earliest date needed as YYYY-MM-DD)

    Ingredient fallback order per CLAUDE.md:
      1. structured `ingredients` array
      2. `ingredients_raw` strings
      3. no ingredients → skip recipe
    """
    day_to_date = day_date_map(week_start)

    # Collect all occurrences: (canonical_key, display_name, qty_unit, meal_label, date_str)
    occurrences: list[tuple] = []

    def _add_structured(ing_list, meal_label, date_str):
        for ing in ing_list:
            ing_name = str(ing.get("name", "")).strip()
            if not ing_name:
                continue
            if garden_herbs and any(herb in ing_name.lower() for herb in garden_herbs):
                continue
            qty  = str(ing.get("quantity", "")).strip()
            unit = str(ing.get("unit", "")).strip()
            qty_unit = f"{qty} {unit}".strip()
            occurrences.append((canonical_ing(ing_name), display_ing(ing_name), qty_unit, meal_label, date_str))

    def _add_raw(raw_list, meal_label, date_str):
        for raw in raw_list:
            raw = str(raw).strip()
            if raw and not (garden_herbs and any(herb in raw.lower() for herb in garden_herbs)):
                occurrences.append((canonical_ing(raw), display_ing(raw), "", meal_label, date_str))

    for day in DAYS_ORDER:
        if day not in selected:
            continue
        cook_date = day_to_date.get(day)
        if not cook_date:
            continue
        for name in day_meals(selected[day]):
            key = find_recipe_key(name, recipes)
            if not key:
                continue
            # A 24h marinade means the ingredients are needed the day before.
            date_str = (cook_date - timedelta(days=buy_ahead_days(recipes[key]))).isoformat()
            # Healthy swaps are always on: buy brown rice, not the white rice
            # the source calls for (see healthy_swaps.py).
            swaps = recipes[key].get("healthy_swaps")
            structured = recipes[key].get("ingredients", [])
            if structured:
                _add_structured(apply_swaps(structured, swaps), name, date_str)
            else:
                _add_raw(apply_swaps(recipes[key].get("ingredients_raw", []), swaps, raw=True), name, date_str)
            if recipes[key].get("needs_veg_side"):
                _add_structured([VEG_SIDE_ITEM], f"side salad for {name}", date_str)
            for cdep in recipes[key].get("condiment_deps", []):
                cing = condiment_ingredients(cdep)
                if cing:
                    _add_structured(cing, f"{cdep} (for {name})", date_str)

    # Append lunch ingredients if the partner has picked THIS week (set within 7 days of week_start)
    if lunch_state_file and lunch_state_file.exists():
        try:
            lunch = json.loads(lunch_state_file.read_text())
            pick = lunch.get("current_pick")
            set_date_str = lunch.get("set_date", "")
            cutoff = (week_start - timedelta(days=7)).isoformat()
            if pick and lunch.get("status") == "selected" and set_date_str >= cutoff:
                key = find_recipe_key(pick, recipes)
                if key:
                    sat_date = (week_start - timedelta(days=2)).isoformat()
                    structured = recipes[key].get("ingredients", [])
                    swaps = recipes[key].get("healthy_swaps")  # always on, like dinners
                    if structured:
                        _add_structured(apply_swaps(structured, swaps), f"{_PARTNER_NAME}'s lunch", sat_date)
                    else:
                        _add_raw(apply_swaps(recipes[key].get("ingredients_raw", []), swaps, raw=True),
                                 f"{_PARTNER_NAME}'s lunch", sat_date)
        except Exception:
            pass

    # Aggregate: group by canonical key, earliest date wins
    grouped: dict[str, dict] = {}
    for canon, display, qty_unit, meal_label, date_str in occurrences:
        if canon not in grouped:
            grouped[canon] = {"display": display, "date": date_str, "parts": []}
        elif date_str < grouped[canon]["date"]:
            grouped[canon]["date"] = date_str
        grouped[canon]["parts"].append((qty_unit, meal_label))

    # Build final rows
    rows = []
    for canon, g in grouped.items():
        parts = g["parts"]
        if len(parts) == 1:
            qty_unit, meal_label = parts[0]
            notes = f"{qty_unit} | {meal_label}".strip(" |") if qty_unit else meal_label
        else:
            note_parts = []
            seen: set = set()
            for qty_unit, meal_label in parts:
                short = meal_label.split(" with ")[0][:28]
                entry = f"{qty_unit} ({short})" if qty_unit else short
                if entry not in seen:
                    note_parts.append(entry)
                    seen.add(entry)
            notes = " + ".join(note_parts)
        rows.append({"Item": g["display"], "Notes": notes, "Date": g["date"]})

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["Item", "Notes", "Date"])
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def load_condiment_ingredients(condiments_path: Path) -> Callable[[str], list]:
    """condiment_ingredients callable for build_shopping_csv, reading condiments.json."""
    def _get(name: str) -> list:
        try:
            return json.loads(condiments_path.read_text()).get(name, {}).get("ingredients", [])
        except Exception:
            return []
    return _get


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------

def add_day_before_reminders(meals_info: list, recipes: dict) -> None:
    """Put "Start X tonight (needs 24 hours marinating)" on the day *before* any
    meal with a long required wait -- the LLM reminder for X's own day is too late
    (Miso Chicken, Oct 2026). Deterministic, so it can't be dropped or misplaced."""
    by_day = {m["day"]: m for m in meals_info}
    for m in meals_info:
        for title in m["title"].split(" + "):
            key = find_recipe_key(title, recipes)
            note = day_before_note(title, recipes[key]) if key else ""
            if not note:
                continue
            idx = DAYS_ORDER.index(m["day"])
            prev = by_day.get(DAYS_ORDER[idx - 1]) if idx > 0 else None
            if prev is not None:
                prev["reminder"] = f"{note}. {prev['reminder']}".strip()
            else:  # first night of the plan -- nothing earlier to hang it on
                m["reminder"] = f"Needs a head start: {note[len('Start '):]}. {m['reminder']}".strip()


# Words whose presence as the final noun indicate a standalone condiment, not a meal
_CONDIMENT_TERMINAL = {
    "sauce", "salsa", "dressing", "marinade", "rub", "glaze", "vinaigrette",
    "relish", "chutney", "gravy", "dip", "spread", "jam", "compote", "paste",
    "aioli", "mayo", "mayonnaise", "pesto", "tapenade", "hummus", "tzatziki",
    "brine", "pickle", "pickles", "oil",
}

# If any of these appear in the title it's a full dish, not a condiment
_DISH_ANCHORS = {
    "chicken", "beef", "pork", "lamb", "fish", "salmon", "tuna", "cod",
    "halibut", "tilapia", "shrimp", "prawn", "scallop", "clam", "mussel",
    "tofu", "paneer", "lentil", "lentils", "dal", "bean", "beans",
    "chickpea", "chickpeas", "egg", "eggs", "pasta", "noodle", "noodles",
    "rice", "quinoa", "farro", "barley", "stew", "soup", "salad", "taco",
    "tacos", "bowl", "burger", "sandwich", "pizza", "casserole", "bake",
    "roast", "chili", "curry", "wrap", "dumpling", "meatball", "meatloaf",
    "sausage", "turkey", "duck", "tenderloin", "thigh", "breast", "chop",
    "rib", "ribs", "fillet", "steak", "cutlet", "schnitzel",
}


def is_condiment_title(title: str) -> bool:
    """Return True if the title describes a standalone condiment, not a dinner recipe.
    Used by the agent pipeline (fill_menu_ideas) to route sauces to condiments.json
    and by suggest_meals' needs-review report.

    Logic: the last meaningful word is a condiment type AND no main dish anchor
    (protein, grain, stew, etc.) appears anywhere in the title AND the sauce
    isn't served "with"/"in" something -- "Cheese Ravioli with Pumpkin Cream
    Sauce" and "Neapolitan Braciole in Sauce" are dinners (Nov 1 2026: eight
    such dinners had been filed as condiments and skipped review).
    """
    words = re.sub(r"[^\w\s]", "", title.lower()).split()
    if not words:
        return False
    if words[-1] not in _CONDIMENT_TERMINAL:
        return False
    if "with" in words or "in" in words:
        return False
    title_lower = title.lower()
    return not any(anchor in title_lower for anchor in _DISH_ANCHORS)
