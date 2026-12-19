#!/usr/bin/env python3
"""
candidate_scoring.py -- Shared meal-candidate filtering, scoring, and
inventory-matching logic.

Used by both suggest_meals.py (manual weekly planning) and
mcp/menu_server.py (automated SMS/MCP workflow) so candidate ranking,
inventory matching, and cuisine resolution can't drift between the two
paths (Phase 4.3, architecture_review_and_fix_plan.md).
"""

import json
import math
import random
import re

from intake_checks import is_quick_blocked
from healthy_swaps import apply_swaps
from datetime import date, datetime

RECENCY_WEEKS = 3          # avoid meals cooked within this many weeks
DECLINE_COOLDOWN_WEEKS = RECENCY_WEEKS  # avoid resurfacing a swapped-out/not_cooked meal this soon
QUICK_THRESHOLD = 35       # minutes -- "quick" meals for practice nights
SPRING_SUMMER = (4, 9)     # months April-September: prioritize grill
# Anything unmade this long is fully "due". Was 52 -- a never-cooked recipe
# counted as a year overdue, ~90 points ahead of every proven meal, so weekday
# picks only ever came from the ~55 never-cooked Heart-Healthy recipes
AGE_CAP_WEEKS = 8
TIMES_COOKED_PENALTY_CAP = 5  # so a family favorite isn't buried for being cooked a lot
# Score points per e-fold of pick weight in weighted_pick(): Heart-Healthy's
# 15 points is ~6x the odds, an inventory match (7) ~2.4x
PICK_TEMPERATURE = 8.0
# Added to a candidate's score for each night this week that already has its
# protein. A soft brake, not a cap: 42% of the pool is chicken, so without it
# a week averaged 4.5 chicken nights (Dec 15 2026 simulation); at 12 it's ~2.4
REPEAT_PROTEIN_PENALTY = 12
TRACKED_FRESH_HERBS = ['cilantro', 'mint', 'dill', 'parsley', 'tarragon', 'chives']

# Proteins currently excluded from candidates entirely. Empty for now --
# salmon was removed 2026-07-22 (back in rotation per CLAUDE.md, max 1/week
# enforced at proposal review, not here).
HIATUS_PROTEINS: list = []

# Proteins to group meals by (keyword -> label), checked in order.
PROTEIN_KEYWORDS = [
    ('salmon', 'Salmon'),
    ('fish', 'Fish'),
    ('shrimp', 'Shrimp'),
    ('cod', 'Fish'),
    ('tilapia', 'Fish'),
    ('pork', 'Pork'),
    ('lamb', 'Lamb'),
    ('beef', 'Beef'),
    ('chicken', 'Chicken'),
    ('turkey', 'Turkey'),
    ('tofu', 'Vegetarian'),
    ('chickpea', 'Vegetarian'),
    ('mushroom', 'Vegetarian'),
    ('lentil', 'Vegetarian'),
    ('bean', 'Vegetarian'),
    ('vegetarian', 'Vegetarian'),
    ('pasta', 'Pasta/Veg'),
    ('spaghetti', 'Pasta/Veg'),
    ('noodle', 'Pasta/Veg'),
]

# Words to strip when extracting food keywords from inventory item names.
INVENTORY_STOPWORDS = {
    "oz", "lb", "lbs", "pkg", "bag", "box", "can", "jar", "bottle", "fresh", "frozen", "dried",
    "costco", "package", "packages", "individual", "pieces", "piece", "thawed", "homemade",
    "batch", "bags", "kg", "g", "and", "the", "a", "an", "in", "bone", "boneless", "skinless",
    "country", "style",
    # brand names -- strip so they don't pollute keyword matching
    "kroger", "private", "selection", "prego", "cecco", "martins", "rosarita",
    "driscolls", "fage", "kind", "thomas", "stacys", "lgm", "saint", "humboldt",
    "pirate", "angel", "food", "chiquita", "stouffers", "mila",
}

PANTRY_CATEGORIES = {"Pantry", "Pantry/Asian", "Dry Goods", "Dairy"}


def resolve_cuisine(r: dict, default: str = 'Unknown') -> str:
    """Return a recipe's cuisine, preferring the live 'cuisine' key over the
    mostly-vestigial 'cuisine_type' key. Some entries have 'cuisine_type'
    present but set to null, which breaks a naive `.get(a, .get(b))` fallback
    since dict.get only falls back on a *missing* key, not a None value."""
    return r.get('cuisine') or r.get('cuisine_type') or default


def resolve_health(r: dict, default: str = 'Moderate') -> str:
    """Return a recipe's health classification, preferring the live 'health'
    key over the vestigial 'health_classification' key (same null-fallback
    hazard as resolve_cuisine -- see there)."""
    return r.get('health') or r.get('health_classification') or default


def parse_minutes(time_str: str) -> int:
    if not time_str:
        return 999
    # Active time only: "25 minutes plus 24 hours marinating" / "20 min + 4 hours" is the first part.
    time_str = re.split(r"\s*(?:\bplus\b|\+|\()", time_str, maxsplit=1)[0]
    mins = 0
    h = re.search(r'(\d+)\s*hour', time_str, re.IGNORECASE)
    if h:
        mins += int(h.group(1)) * 60
    m = re.search(r'(\d+)\s*min', time_str, re.IGNORECASE)
    if m:
        mins += int(m.group(1))
    return mins if mins > 0 else 999


def protein_label(name: str) -> str:
    """Title-only guess. Kept for text that has no recipe behind it; anything
    with a metadata entry should use recipe_protein(), which reads ingredients."""
    lower = name.lower()
    for keyword, label in PROTEIN_KEYWORDS:
        if keyword in lower:
            return label
    return 'Other'


# Meat and fish, in priority order: when a recipe has several, the first one
# listed here wins unless the title names one of the others. Main proteins
# come before the pork accents (bacon, pancetta...), so chicken thighs with
# bacon is Chicken while a pasta whose only meat is pancetta is Pork.
_MAIN_PROTEINS = [
    ('Salmon', r'\bsalmon'),
    ('Fish', r'\b(?:tuna|fish|cod|tilapia|halibut|snapper|mahi|sea bass|branzino|trout|swordfish|catfish|haddock|sardine'
             r'|flounder|pollock|grouper|mackerel|barramundi|hake|sea bream|orata|rockfish|striped bass|sole\b)'),
    ('Shrimp', r'\b(?:shrimp|prawn|scallop|squid|calamari|clams?\b|mussel|crab|lobster|octopus|seafood)'),
    ('Beef', r'\b(?:beef|chuck|short ribs?|brisket|sirloin|flank|ribeye|rib-eye|oxtail|veal)|(?<!cauliflower )\bsteaks?\b'),
    ('Lamb', r'\b(?:lamb|mutton)\b|\bgoat\b(?! cheese)'),
    ('Turkey', r'\bturkey'),
    ('Chicken', r'\b(?:chicken|pollo|poulet)'),
    ('Pork', r'\b(?:pork|baby back|spare ?ribs?|country[- ]style ribs?|sausages?|chorizo|kielbasa)'),
]
_ACCENT_PROTEINS = [
    ('Pork', r'\b(?:bacon|pancetta|guanciale|prosciutto|hams?|salami|lardons?|nduja|speck)\b'),
]
# Lines that name an animal but aren't a serving of meat: broth, stock and
# bouillon (including "chicken or vegetable broth"), plus fish/oyster sauce
# and anchovy, which season a dish rather than make it a meat night.
# A comma list of stock words counts too: "mushroom, beef, or chicken stock
# base" in a vegetarian stroganoff made it Beef (Dec 2026).
_STOCK_WORD = r'(?:chicken|beef|pork|turkey|fish|seafood|bone|vegetable|veggie|mushroom)'
_NOT_MEAT = re.compile(
    r'\b(?:chicken|beef|pork|turkey|fish|seafood|bone|vegetable|veggie)'
    r'(?:,?\s+(?:or\s+|and\s+)?' + _STOCK_WORD + r')*'
    r'(?:\s+or\s+\w+)?[- ](?:broth|stock|bouillon|base|demi-glace)'
    r'|\b(?:fish|oyster) sauce|\bfish[- ]fingers?[- ]sized|\banchov\w*|\bdashi')


def _proteins_in(text: str) -> list:
    """Labels found in text, main proteins first, then accents."""
    found = [label for label, pat in _MAIN_PROTEINS if re.search(pat, text)]
    if not found:
        found = [label for label, pat in _ACCENT_PROTEINS if re.search(pat, text)]
    return found


_PASTA = re.compile(
    r'\b(?:pasta|spaghetti|linguine|fettuccine|rigatoni|penne|orzo|ziti|pappardelle|tagliatelle'
    r'|bucatini|orecchiette|farfalle|fusilli|ditalini|macaroni|lasagnae?|tortellini|ravioli|gnocchi'
    r'|maltagliati|cavatappi|paccheri|campanelle|conchiglie|vermicelli|fideos?|noodles?|udon|ramen'
    r'|soba|lo mein|chow mein)\b')


def is_pasta(name: str, recipe: dict) -> bool:
    """Pasta or noodle dish: named in the title or a required ingredient
    (lines marked "(optional)" or "for serving" don't count). Not a protein
    group -- a swap asking for "pasta" filters on this instead."""
    if _PASTA.search(name.lower()):
        return True
    # Raw lines first: they keep "for serving" notes the parsed names drop
    lines = [str(x) for x in (recipe.get('ingredients_raw') or [])] or [
        str(i.get('name', '')) for i in (recipe.get('ingredients') or []) if isinstance(i, dict)]
    return any(_PASTA.search(ln.lower()) for ln in lines
               if 'optional' not in ln.lower() and 'for serving' not in ln.lower())


def recipe_protein(name: str, recipe: dict) -> str:
    """Protein group for a recipe, decided by its ingredients.

    No meat or fish in the ingredients means Vegetarian -- that's what makes a
    dal, a bean soup or a meatless pasta count as a vegetarian night. The
    title can only add meat, never take it away: a title naming beef keeps
    the recipe Beef even when its ingredient list is missing the beef line
    (Spicy Beef Bulgogi, Dec 2026). Returns 'Other' only for a recipe with no
    ingredient data at all and no protein in its title."""
    # Swaps are always on (healthy_swaps.py): Sopa de Albondigas is cooked with
    # turkey, so it's Turkey -- reading the original lines made it one of the
    # few "healthy beef" recipes and the repeat-protein brake kept picking it.
    swaps = recipe.get('healthy_swaps')
    lines = [str(x) for x in apply_swaps(recipe.get('ingredients_raw') or [], swaps, raw=True)]
    lines += [str(i.get('name', '')) for i in apply_swaps(recipe.get('ingredients') or [], swaps)
              if isinstance(i, dict)]
    title = name.lower()
    title_found = _proteins_in(_NOT_MEAT.sub(' ', title))
    if not lines:
        return title_found[0] if title_found else 'Other'
    text = _NOT_MEAT.sub(' ', ' | '.join(lines).lower())
    found = _proteins_in(text)
    if not found:
        return title_found[0] if title_found else 'Vegetarian'
    for label in title_found:
        if label in found:
            return label
    return found[0]


def is_hiatus(name: str) -> bool:
    lower = name.lower()
    return any(h in lower for h in HIATUS_PROTEINS)


def weeks_since(date_str) -> float:
    if not date_str:
        return 999
    try:
        cooked = datetime.strptime(date_str, '%Y-%m-%d').date()
        return (date.today() - cooked).days / 7
    except (ValueError, TypeError):
        return 999


def compute_adult_score(feedback: list, adult_names: set):
    """Fraction of adult feedback entries that are 'liked', or None if no adult feedback."""
    adult = [f for f in feedback if f.get('person', '').lower() in adult_names]
    if not adult:
        return None
    liked = sum(1 for f in adult if f.get('sentiment') == 'liked')
    return liked / len(adult)


def compute_kid_friendly(feedback: list, adult_names: set):
    """True if majority of kid feedback entries are 'liked', False if majority
    disliked, or None if no kid feedback."""
    kids = [f for f in feedback if f.get('person', '').lower() not in adult_names]
    if not kids:
        return None
    liked = sum(1 for f in kids if f.get('sentiment') == 'liked')
    return liked > len(kids) / 2


def herbs_in_recipe(r: dict, herb_list: list) -> list:
    """Return list of herbs from herb_list found in recipe's ingredients."""
    found = []
    structured = r.get('ingredients', [])
    if structured:
        for ing in structured:
            ing_name = str(ing.get('name', '')).lower()
            for herb in herb_list:
                if herb in ing_name and herb not in found:
                    found.append(herb)
    else:
        for raw in r.get('ingredients_raw', []):
            raw_lower = str(raw).lower()
            for herb in herb_list:
                if herb in raw_lower and herb not in found:
                    found.append(herb)
    return found


def load_inventory_keywords(inventory_path: str) -> list:
    """Return list of {name, keywords, category} from inventory.json."""
    if not inventory_path:
        return []
    try:
        with open(inventory_path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []

    items = []
    for item in data.get('items', []):
        name = item.get('name', '').lower()
        qty = item.get('quantity', 0)
        if not name or qty == 0:
            continue
        words = [w for w in name.split() if w not in INVENTORY_STOPWORDS and len(w) > 2]
        items.append({
            'name': name,
            'keywords': words,
            'category': item.get('category', ''),
            'quantity': qty,
            'unit': item.get('unit', ''),
        })
    return items


def load_out_of_stock_proteins(inventory_path: str) -> list:
    """Return list of {name, keywords} for Proteins-category inventory items sitting
    at quantity 0 -- e.g. chicken breast explicitly zeroed out in a recount, not just
    absent from the file. Used to deprioritize recipes whose protein isn't actually
    available, distinct from load_inventory_keywords() which only returns in-stock
    items (and would otherwise silently drop this zeroed-out signal)."""
    if not inventory_path:
        return []
    try:
        with open(inventory_path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []

    items = []
    for item in data.get('items', []):
        if item.get('category') != 'Proteins' or item.get('quantity', 0) != 0:
            continue
        name = item.get('name', '').lower()
        if not name:
            continue
        words = [w for w in name.split() if w not in INVENTORY_STOPWORDS and len(w) > 2]
        if words:
            items.append({'name': name, 'keywords': words})
    return items


def load_family_preferences(preferences_path: str) -> list:
    """Return the raw list of {date, person, preference} entries from
    family_preferences.json, or [] if the file is missing/unreadable."""
    if not preferences_path:
        return []
    try:
        with open(preferences_path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    return data if isinstance(data, list) else []


def preference_flags_recipe(recipe_name: str, preferences: list) -> bool:
    """True if any family_preferences.json entry names this recipe by title.

    Deliberately a plain substring check, not fuzzy/NLP matching -- the
    convention (see CLAUDE.md) is that an "avoid this recipe" preference
    names the recipe's exact title in the preference text. A preference like
    "can we have less pasta" won't match anything here, which is correct:
    it's a category-level note, not a specific-recipe avoid signal."""
    name_lower = recipe_name.lower()
    for entry in preferences:
        note = str(entry.get('preference', '')).lower()
        if name_lower in note:
            return True
    return False


def inventory_match(recipe_name: str, ingredients: list, inventory_items: list,
                     out_of_stock_items: list = None) -> tuple:
    """
    Check if a recipe matches any inventory items.
    Returns (broad_match, protein_specific, pantry_specific, protein_out_of_stock)
      - broad_match: recipe protein category matches a stocked protein type
      - protein_specific: protein inventory items that specifically match (e.g. 'pork tenderloin')
      - pantry_specific: pantry/dry goods/dairy items that match (e.g. 'rigatoni', 'heavy cream')
      - protein_out_of_stock: zeroed-out protein inventory items that specifically match
        (e.g. recipe calls for 'chicken breast' and that's explicitly at qty 0) -- only
        meaningful when broad_match/protein_specific are both empty, i.e. no stocked
        form of the protein was found either
    """
    if not inventory_items:
        return False, [], [], []

    name_lower = recipe_name.lower()
    ing_text = ' '.join(
        i.get('name', '') if isinstance(i, dict) else str(i)
        for i in ingredients
    ).lower()
    searchable = f"{name_lower} {ing_text}"

    protein_specific = []
    pantry_specific = []
    broad = False

    for item in inventory_items:
        keywords = item['keywords']
        if not keywords:
            continue

        if item['category'] == 'Proteins':
            if all(kw in searchable for kw in keywords):
                protein_specific.append(item['name'])
            elif any(kw in searchable for kw in keywords):
                broad = True
        elif item['category'] in PANTRY_CATEGORIES:
            if len(keywords) >= 2 and all(kw in searchable for kw in keywords):
                pantry_specific.append(item['name'])
            elif len(keywords) == 1 and len(keywords[0]) >= 5 and keywords[0] in searchable:
                pantry_specific.append(item['name'])

    protein_out_of_stock = []
    if not protein_specific and not broad:
        for item in (out_of_stock_items or []):
            keywords = item['keywords']
            if keywords and all(kw in searchable for kw in keywords):
                protein_out_of_stock.append(item['name'])

    return broad, protein_specific, pantry_specific, protein_out_of_stock


def candidate_score(c: dict) -> float:
    """Lower score = better candidate."""
    s = 0.0
    # Prefer not-recently-cooked (older = better)
    s -= min(c.get('age_weeks', 0), AGE_CAP_WEEKS) * 2
    # Prefer heart-healthy
    health = c.get('health', 'Moderate')
    if health == 'Heart-Healthy':
        s -= 15
    elif health == 'Indulgent':
        s += 10
    # Prefer less-cooked (new/underused recipes)
    s += min(c.get('times_cooked', 0), TIMES_COOKED_PENALTY_CAP) * 2
    # Prefer grill in season
    if c.get('is_grill') and c.get('is_grill_season'):
        s -= 4
    # Family feedback signals
    adult_score = c.get('adult_score')
    if adult_score is not None:
        if adult_score < 0.5:
            s += 15   # adults didn't like it -- deprioritize
        elif adult_score >= 0.9:
            s -= 6    # family hit -- bring back sooner
    if c.get('kid_approved'):
        s -= 3
    # Inventory: lean toward recipes using what's on hand.
    # Capped lower than health bonus so freezer contents don't override health goals.
    if c.get('inv_specific'):
        s -= 7    # specific ingredient match (e.g. pork tenderloin in stock)
    elif c.get('inv_broad'):
        s -= 3    # broad protein match (e.g. any chicken recipe when chicken is stocked)
    if c.get('inv_pantry'):
        s -= 2    # pantry/dry goods match (e.g. rigatoni or heavy cream in stock)
    # Recipe's protein is explicitly zeroed out in the freezer (and no other stocked
    # form of it was found) -- deprioritize rather than recommending something that
    # would require an unplanned grocery trip.
    if c.get('protein_out_of_stock'):
        s += 8
    # Garden herb bonus (free fresh herb from garden)
    if c.get('garden_herbs'):
        s -= 4
    # Family preference says to avoid this specific recipe (family_preferences.json).
    # A strong penalty rather than a hard exclude -- so it all but never gets picked
    # while the preference stands, but doesn't silently vanish forever if the
    # preference entry is stale and nobody's pruned it yet.
    if c.get('preference_flagged'):
        s += 25
    return s


def weighted_pick(cands: list, temperature: float = PICK_TEMPERATURE) -> dict:
    """Random pick across all of cands, weighted by c['score'] (lower = likelier).
    Every candidate keeps a real chance -- unlike taking the top few by score,
    which locks in whichever group the score happens to put first."""
    best = min(c['score'] for c in cands)
    weights = [math.exp((best - c['score']) / temperature) for c in cands]
    return random.choices(cands, weights=weights, k=1)[0]


def load_candidates(recipes: dict, *, adult_names: set, garden_herbs: list,
                     inventory_items: list, family_preferences: list = None,
                     out_of_stock_items: list = None) -> tuple:
    """Build the filtered candidate list from recipe_metadata.json's 'recipes' dict.

    Returns (candidates, is_grill_season). Candidates are NOT jitter-shuffled,
    scored, or sorted -- callers apply candidate_score() and their own
    tie-breaking (both current callers add small random jitter to the base
    score so near-equal candidates rotate week to week)."""
    today = date.today()
    is_grill_season = SPRING_SUMMER[0] <= today.month <= SPRING_SUMMER[1]
    family_preferences = family_preferences or []

    candidates = []
    for name, r in recipes.items():
        if r.get('status') != 'active':
            continue
        if r.get('recommend_hold'):
            continue
        if r.get('needs_review'):
            continue  # unverified content (e.g. truncated instructions) -- clear the flag after a read-through
        if is_hiatus(name):
            continue
        if str(r.get('meal_type', '')).strip().lower() == 'lunch':
            continue  # lunch-only recipes aren't dinner candidates
        if r.get('side_dish'):
            continue  # a side or dip (intake classification), not a dinner

        age_weeks = weeks_since(r.get('last_cooked_date'))
        if age_weeks < RECENCY_WEEKS:
            continue

        # A recipe that was swapped out mid-week or logged not_cooked gets a
        # short cooldown too -- otherwise its age_weeks keeps climbing (since
        # last_cooked_date never moved) and it scores *better* every week it's
        # declined, so it keeps resurfacing with no signal that it was passed on.
        if weeks_since(r.get('last_declined_date')) < DECLINE_COOLDOWN_WEEKS:
            continue

        minutes = parse_minutes(r.get('time', ''))
        is_slow = r.get('cooking_method') == 'slow_cooker'
        is_quick = (minutes <= QUICK_THRESHOLD or is_slow) and r.get('weeknight_effort') == 'low'
        is_quick = is_quick and not is_quick_blocked(r)  # e.g. 24h marinade
        is_grill = r.get('cooking_method') == 'grill'
        protein = recipe_protein(name, r)
        feedback = r.get('feedback', [])

        adult_score = compute_adult_score(feedback, adult_names)
        kid_friendly = compute_kid_friendly(feedback, adult_names)
        kid_approved = bool(r.get('kid_approved')) or bool(kid_friendly)

        ingredients = r.get('ingredients', [])
        inv_broad, inv_specific, inv_pantry, protein_out_of_stock = inventory_match(
            name, ingredients, inventory_items, out_of_stock_items)
        garden = herbs_in_recipe(r, garden_herbs)
        preference_flagged = preference_flags_recipe(name, family_preferences)

        candidates.append({
            'name': name,
            'cuisine': resolve_cuisine(r),
            'health': resolve_health(r),
            'protein': protein,
            'minutes': minutes,
            'time_str': r.get('time', ''),
            'is_quick': is_quick,
            'is_grill': is_grill,
            'is_grill_season': is_grill_season,
            'times_cooked': r.get('times_cooked', 0),
            'last_cooked': r.get('last_cooked_date') or 'never',
            'age_weeks': age_weeks,
            'meal_type': r.get('meal_type', 'Weeknight'),
            'method': r.get('cooking_method', ''),
            'weeknight_effort': r.get('weeknight_effort', ''),
            'adult_score': adult_score,
            'kid_approved': kid_approved,
            'inv_broad': inv_broad,
            'inv_specific': inv_specific,
            'inv_pantry': inv_pantry,
            'protein_out_of_stock': protein_out_of_stock,
            'garden_herbs': garden,
            'preference_flagged': preference_flagged,
            # Mediterranean-inspired diet (Dec 19 2026): untagged = the week's cheat night
            'med_inspired': r.get('med_inspired') is True,
            'is_salad': bool(r.get('is_salad')),
            'needs_veg_side': bool(r.get('needs_veg_side')),
        })

    return candidates, is_grill_season
