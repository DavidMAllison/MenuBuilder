#!/usr/bin/env python3
"""
MenuBuilder MCP Server — weekly menu workflow tools.

Transport: stdio
Run via:  /Users/davidallison/projects/personal/MenuBuilder/.venv/bin/python3.12 mcp/menu_server.py

Tools:
  get_workflow_state       — current activity state
  start_menu_workflow      — initialize workflow, drain feedback, load last week
  log_meal_feedback        — record last-week ratings; "done" advances state
  get_meal_suggestions     — run candidate filter, auto-select 7 meals
  advance_to_meal_approval — hand off from local SMS phase to bridge phase with pre-selected meals
  swap_meal                — replace one day's meal (pre-signoff)
  approve_menu             — send selected meals to the partner via Keanu
  handle_partner_reply      — process the partner's approval or swap request
  activate_idea_recipe     — activate a pending idea from provided markdown content
  generate_shopping_list   — write shopping CSV from finalized meals (authoritative — sms-assistant calls this)
  finalize_plan            — generate plan + shopping CSV, launch apps
  process_recipe_url       — check for similar recipe, add if new, optionally swap into day
  process_recipe_image     — extract recipe from a photo (cookbook page), add to collection
  set_recipe_image         — store a user-submitted photo as the image for an existing recipe
  get_prep_guide           — on-demand prep guide (mode: weekly | tonight | auto)
  sync_atk_recipes         — import new recipes from ATK favorite collections
"""
# ruff: noqa: E402  -- imports below need MENUBUILDER_DIR on sys.path first

import difflib
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

MENUBUILDER_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(MENUBUILDER_DIR))

from mcp.server.fastmcp import FastMCP

import candidate_scoring as cs
from candidate_scoring import (
    HIATUS_PROTEINS, QUICK_THRESHOLD, INVENTORY_STOPWORDS,
    resolve_cuisine, resolve_health, parse_minutes as _parse_minutes,
)
from github_sync import request_publish
from gui_launch import request_gui_launch
from healthy_swaps import annotate_prep, apply_swaps, classify_diet, diet_fields, swap_lines
from intake_checks import condiment_links, day_before_note, is_quick_blocked, run_intake_checks
from recipe_fetch import HEADERS as _FETCH_HEADERS
from recipe_fetch import fetch_recipe as _fetch_recipe_data
from plan_utils import (
    add_day_before_reminders, build_shopping_csv, canonical_ing, cuisine_name, current_plan_file, day_date_map,
    day_meals, display_ing, find_recipe_key, name_candidates,
)

# ---------------------------------------------------------------------------
# Config and paths
# ---------------------------------------------------------------------------

_CONFIG_PATH = MENUBUILDER_DIR / "config.json"
_CONFIG = json.loads(_CONFIG_PATH.read_text())
METADATA_PATH = Path(_CONFIG["metadata_path"])
_CUISINE_FAMILY_MAP: dict[str, str] = _CONFIG.get("cuisine_family_map", {})
STATE_DIR = Path(_CONFIG.get("state_dir", "/Users/Shared/cooking-state"))
WEEKLYPLAN_DIR = STATE_DIR / "weeklyplan"
RECIPES_DIR = METADATA_PATH.parent / "recipes"
RECIPE_IMAGES_DIR = METADATA_PATH.parent / "recipe_images"
CONDIMENTS_PATH   = METADATA_PATH.parent / "condiments.json"
FEEDBACK_CURRENT_FILE = WEEKLYPLAN_DIR / "feedback_current.json"

ACTIVITY_FILE = STATE_DIR / "menu_activity.json"
OUTBOX_DIR = STATE_DIR / "outbox"
PENDING_FILE = Path("/Users/Shared/sms-assistant/menu_feedback_pending.json")
LUNCH_STATE_FILE = STATE_DIR / "lunch_state.json"
MENU_QUEUE_FILE = STATE_DIR / "menu_queue.json"

# sms_feedback wording that means "this meal was never cooked" -- log_meal_feedback
# skips logging and sets last_declined_date. Deliberately excludes "didn't eat":
# "kids didn't eat it" means it was cooked and flopped. "not made" was missing on
# 2026-11-29 and four skipped meals were logged as cooked.
NOT_COOKED_PHRASES = (
    "not cooked", "not made", "never made", "wasn't made", "wasnt made",
    "did not make", "did not cook", "didn't make", "didn't cook", "didnt make", "didnt cook",
    "never cooked", "skipped", "didn't get to", "didnt get to", "did not get to",
    "never got to",
)


def _is_not_cooked(feedback: str) -> bool:
    """True if a meal's sms_feedback says it was never cooked."""
    fb = (feedback or "").lower().replace("’", "'")
    return fb.startswith("not_cooked") or any(p in fb for p in NOT_COOKED_PHRASES)

PARTNER_HANDLE = _CONFIG.get("partner_handle", "")
PARTNER_NAME = _CONFIG.get("partner_name", "Partner")
ADMIN_HANDLE = _CONFIG.get("admin_handle", "")              # David (optional in config)

GITHUB_BASE_URL = _CONFIG.get("github_pages_base_url", "")
DROPBOX_BASE_URL = _CONFIG.get("dropbox_recipe_base_url", "")

DAYS_ORDER = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
ADULT_NAMES = set(n.lower() for n in _CONFIG.get("adult_names", []))
_GARDEN_HERBS = set(h.lower() for h in _CONFIG.get("garden_herbs", []))

# ---------------------------------------------------------------------------
# Process staleness detection — this server is a long-lived stdio subprocess
# per Claude Code session/terminal. If the source file changes on disk after
# the process started (e.g. a bug fix mid-session), the running process keeps
# serving the OLD code until it's killed and respawned. get_workflow_state()
# surfaces this so a stale session is obvious instead of silently confusing.
# ---------------------------------------------------------------------------
_SERVER_STARTED_AT = datetime.now().isoformat()
_SERVER_FILE_MTIME_AT_START = os.path.getmtime(__file__)

# ---------------------------------------------------------------------------
# Test mode — set via set_test_mode() MCP tool; redirects all file I/O
# ---------------------------------------------------------------------------
_TEST_DIR: Optional[Path] = None

# Day-of-week helpers (date.weekday(): Mon=0 … Sun=6)
_WD_TO_ABBREV = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_ABBREV_TO_DOW = {day: i for i, day in enumerate(DAYS_ORDER)}  # Sun=0 … Sat=6

# Food-safety classification for prep timing
_DAYOF_NOTE_PATTERNS = [
    r"day.of\s+only",
    r"don'?t\s+(?:start|marinate)\s+more\s+than\s+[1-4]\s+h",
    r"max\s+[1-4]\s+hours?",
    r"marinate\s+day.of",
    r"within\s+[1-4]\s+hours?",
    r"no\s+more\s+than\s+[1-4]\s+h",
]
_SAME_DAY_NOTE   = r"same[\s-]day|(?:no more than|within) (?:a few|[1-4]|[1-4]\s*-\s*[1-4]) hours?"
_MAKE_AHEAD_NOTE = r"\bkeeps?\b|\bahead\b|up to \d+\s*(?:-\s*\d+\s*)?(?:days?|hours?)|\d+\s*(?:-\s*\d+\s*)?days?\b"
_CITRUS_TERMS    = ["lime", "lemon juice", "lemon zest", "orange juice"]
_MARINATE_KW     = ["marinate", "marinade", "toss in"]
_DAYOF_COMP_KW   = ["batter", "dredge", "bread the", "coat in", "guacamole", "avocado"]


def _recipe_is_dayof(prep_components: list, prep_notes: str, recipe_data: dict) -> bool:
    """
    Return True if this recipe's prep should be done day-of rather than prepped ahead.

    Priority order:
    1. Explicit timing constraint in prep_notes (e.g. "day-of only", "max 2 hours")
    2. Citrus marinade heuristic: recipe has lime/lemon + a marination step
    3. Component text: batter, dredge, avocado/guacamole (spoils/goes soggy)
    """
    notes_lower = prep_notes.lower()
    if any(re.search(p, notes_lower) for p in _DAYOF_NOTE_PATTERNS):
        return True
    # "Prepared shrimp should be cooked the same day" (Shrimp Piccata showed under
    # prep-now, Dec 2026). Only when nothing in the note keeps ahead -- "glaze
    # keeps 3 days; cook the pork same day" still has real make-ahead prep.
    if (re.search(_SAME_DAY_NOTE, notes_lower)
            and not re.search(_MAKE_AHEAD_NOTE, notes_lower)):
        return True

    has_citrus = any(
        any(c in (ing.get("name", "") + " " + ing.get("unit", "")).lower() for c in _CITRUS_TERMS)
        for ing in recipe_data.get("ingredients", [])
    ) or any(
        any(c in raw.lower() for c in _CITRUS_TERMS)
        for raw in recipe_data.get("ingredients_raw", [])
    )
    has_marinate = any(
        any(kw in comp.lower() for kw in _MARINATE_KW)
        for comp in prep_components
    )
    if has_citrus and has_marinate:
        return True

    for comp in prep_components:
        if any(kw in comp.lower() for kw in _DAYOF_COMP_KW):
            return True

    return False

DAY_NAME_MAP = {
    "monday": "Mon", "tuesday": "Tue", "wednesday": "Wed", "thursday": "Thu",
    "friday": "Fri", "saturday": "Sat", "sunday": "Sun",
    "mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu",
    "fri": "Fri", "sat": "Sat", "sun": "Sun",
}

APPROVAL_PHRASES = (
    "looks good", "good", "ok", "okay", "approved", "go ahead", "perfect",
    "great", "sounds good", "yes", "yep", "yeah", "love it", "fine", "sure",
    "we're good", "all good", "\U0001f44d"
)

# ---------------------------------------------------------------------------
# Activity state I/O
# ---------------------------------------------------------------------------

def _load_activity() -> dict:
    path = (_TEST_DIR / "menu_activity.json") if _TEST_DIR else ACTIVITY_FILE
    if path.exists():
        try:
            activity = json.loads(path.read_text())
        except Exception:
            return {"state": "idle"}
        return activity
    return {"state": "idle"}


def _save_activity(activity: dict) -> None:
    path = (_TEST_DIR / "menu_activity.json") if _TEST_DIR else ACTIVITY_FILE
    path.write_text(json.dumps(activity, indent=2))


# ---------------------------------------------------------------------------
# Menu queue I/O — partner-facing "prioritize for next week" list, managed from
# the Recipe Review UI (recipe_review_server.py owns the write path there;
# this side only reads it during plan generation and prunes it at finalize).
# ---------------------------------------------------------------------------

def _load_menu_queue() -> list:
    path = (_TEST_DIR / "menu_queue.json") if _TEST_DIR else MENU_QUEUE_FILE
    if path.exists():
        try:
            return json.loads(path.read_text()).get("queue", [])
        except Exception:
            pass
    return []


def _save_menu_queue(queue: list) -> None:
    path = (_TEST_DIR / "menu_queue.json") if _TEST_DIR else MENU_QUEUE_FILE
    path.write_text(json.dumps({"queue": queue}, indent=2))


# ---------------------------------------------------------------------------
# Metadata helpers
# ---------------------------------------------------------------------------

def _load_metadata() -> dict:
    if _TEST_DIR:
        test_copy = _TEST_DIR / "recipe_metadata_test.json"
        if test_copy.exists():
            return json.loads(test_copy.read_text()).get("recipes", {})
    return json.loads(METADATA_PATH.read_text()).get("recipes", {})


def _metadata_file() -> Path:
    """The recipe_metadata.json to read/write whole: the test copy in test mode."""
    return (_TEST_DIR / "recipe_metadata_test.json") if _TEST_DIR else METADATA_PATH


def _save_metadata(recipes: dict) -> None:
    if _TEST_DIR:
        target = _TEST_DIR / "recipe_metadata_test.json"
        raw = json.loads(target.read_text()) if target.exists() else {}
        raw["recipes"] = recipes
        raw["last_updated"] = date.today().isoformat()
        target.write_text(json.dumps(raw, indent=2))
        return
    raw = json.loads(METADATA_PATH.read_text()) if METADATA_PATH.exists() else {}
    raw["recipes"] = recipes
    raw["last_updated"] = date.today().isoformat()
    METADATA_PATH.write_text(json.dumps(raw, indent=2))


def _chmod_shared(path) -> None:
    """Best-effort 666 on a shared plan/shopping file. Access between
    davidallison and allisonbot actually comes from the inherited group:staff
    ACL on cooking-state/ -- chmod is only a belt-and-braces extra, and it
    raises PermissionError for whichever account doesn't own the file (only
    the owner may chmod), which used to abort finalize/swap mid-write."""
    try:
        os.chmod(path, 0o666)
    except PermissionError:
        pass


_day_meals = day_meals


def _get_protein(name: str, recipes: dict) -> str:
    """Protein group of a recipe by name, read from its ingredients
    (cs.recipe_protein). Pass the metadata you already loaded."""
    return cs.recipe_protein(name, recipes.get(name, {}))


def _planned(selected: dict) -> list:
    """Every recipe name in selected_meals; a night can hold a list (two on one night)."""
    return [n for v in selected.values() for n in _day_meals(v)]


_HEALTH_ORDER = {"Heart-Healthy": 0, "Moderate": 1, "Indulgent": 2}


def _combined_health(healths: list) -> str:
    """Return the worst health classification from a list."""
    ranked = [h for h in healths if h in _HEALTH_ORDER]
    return max(ranked, key=lambda h: _HEALTH_ORDER[h]) if ranked else (healths[0] if healths else "Moderate")


_find_recipe_key = find_recipe_key


def _find_recipe_best_match(name: str, recipes: dict) -> Optional[tuple]:
    """
    Returns (key, score) for the best fuzzy match >= 0.80, else falls back to
    Sonnet (_match_named_dishes) and returns (key, 0.0) for its top pick, else None.

    The Sonnet fallback catches shorthand names that difflib scores far too low --
    "Soy Salmon" vs "Soy-Ginger-Garlic Salmon" is 0.59. Every caller turns the
    result into a "Did you mean X?" confirmation, so a looser match never
    swaps anything in without a yes.
    """
    name_lower = name.lower().strip()
    best_key, best_score = None, 0.0
    for key in recipes:
        score = difflib.SequenceMatcher(None, name_lower, key.lower()).ratio()
        if score > best_score:
            best_key, best_score = key, score
    if best_score >= 0.80:
        return (best_key, best_score)
    live_names = [k for k, r in recipes.items() if r.get("status") not in ("disliked", "ignored")]
    matches = _match_named_dishes(name, live_names)
    if matches:
        return (matches[0], 0.0)
    return None


def _title_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def _find_similar_recipe(title: str, url: str, recipes: dict) -> Optional[tuple]:
    """
    Check if an existing recipe is similar to the given title or URL.
    Returns (recipe_name, score) if found (score 1.0 = exact URL match), else None.
    Threshold: 0.75 fuzzy title match.
    """
    if url:
        for name, r in recipes.items():
            if r.get("source_url") == url or r.get("url") == url:
                return (name, 1.0)
    if title:
        best_name, best_score = None, 0.0
        for name in recipes:
            score = _title_similarity(title, name)
            if score > best_score:
                best_name, best_score = name, score
        if best_score >= 0.75:
            return (best_name, round(best_score, 2))
        # Substring check: catches resubmissions where vision extracts a shorter title
        # than the stored name (e.g. "Chicken Fricassee" vs the full stored title).
        title_lower = title.lower()
        if len(title_lower) > 8:
            for name in recipes:
                name_k = name.lower()
                if title_lower in name_k or name_k in title_lower:
                    return (name, 0.85)
    return None


_DAY_ALIASES: dict[str, str] = {
    "monday": "Mon", "mon": "Mon",
    "tuesday": "Tue", "tue": "Tue", "tues": "Tue",
    "wednesday": "Wed", "wed": "Wed",
    "thursday": "Thu", "thu": "Thu", "thur": "Thu", "thurs": "Thu",
    "friday": "Fri", "fri": "Fri",
    "saturday": "Sat", "sat": "Sat",
    "sunday": "Sun", "sun": "Sun",
}


def _extract_day_from_text(text: str) -> str:
    """Return the first day abbreviation found in free text, or ''."""
    lower = text.lower()
    for word, abbrev in _DAY_ALIASES.items():
        # s? allows plural/possessive-ish phrasing ("Thursdays", "Mondays") --
        # missed "Make Thursdays a going out to eat night" on 2026-08-23,
        # silently dropping the partner's request instead of extracting the day.
        if re.search(r'\b' + word + r's?\b', lower):
            return abbrev
    return ""


def _classify_and_write(
    title: str,
    fetched_data: dict,
    source_url: str,
    source_name: str,
    source_credit: str = "",
    needs_review: bool = False,
    recipes: Optional[dict] = None,
    lunch: bool = False,
) -> dict:
    """
    Shared final stage of recipe intake: health classify, write .md, save metadata.
    Called by both _full_recipe_add (URL path) and process_recipe_image (image path).

    source_url / source_name: populated for URL-sourced recipes.
    source_credit:            plain-text attribution for book/non-URL recipes.
    needs_review:             True for image-extracted recipes (vision can misread).
    recipes:                  pass in if already loaded to avoid a double load.
    lunch:                    tag the new entry for lunch (add_lunch_recipe_url).

    Returns {title, health, time} on success.
    """
    import anthropic as _anthropic

    ings_raw = fetched_data.get("ingredients", [])

    # One call for health + the Mediterranean-inspired tag + healthy swaps
    # (healthy_swaps.py) -- it replaced the health-only call, so no extra spend.
    try:
        _client = _anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
    except Exception:
        _client = None
    diet = classify_diet(title, ings_raw, fetched_data.get("instructions", []), client=_client) if _client else None
    health = diet["health"] if diet else "Moderate"

    title_en: Optional[str] = None
    try:
        client = _anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        trans_resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=60,
            messages=[{"role": "user", "content": (
                "If this recipe title is a full sentence or phrase in a non-English language "
                "(e.g. Spanish, Italian, French), provide a concise English translation. "
                "If it is already in English, or if it is an internationally recognized dish name "
                "used in English cooking contexts (e.g. yakisoba, bulgogi, mapo tofu, pad thai, "
                "ramen, pho, bibimbap), reply with exactly: null\n"
                f"Title: {title}"
            )}],
        )
        trans_text = trans_resp.content[0].text.strip()
        title_en = None if trans_text.lower() == "null" else trans_text
    except Exception:
        title_en = None

    # Required waits (24h marinade) and linked sub-recipes the page's ld+json
    # doesn't surface -- see intake_checks.py. Runs before the .md write so the
    # recipe file can link its sub-recipes.
    checks: dict = {
        "time": fetched_data.get("time", ""),
        "instructions": fetched_data.get("instructions", []),
        "ingredients_raw": ings_raw,
    }
    new_condiment_mds = run_intake_checks(title, checks, source_url, source_name)
    # The chicken-cut check may have rewritten these.
    ings_raw = checks["ingredients_raw"]
    fetched_data = {**fetched_data, "ingredients": ings_raw, "instructions": checks["instructions"]}

    md_path = _write_recipe_md(title, fetched_data, source_url, source_name, source_credit,
                               condiments=condiment_links(checks),
                               swaps=(diet or {}).get("healthy_swaps"))

    if recipes is None:
        recipes = _load_metadata()

    if not any(k.lower() == title.lower() for k in recipes):
        time_str = checks["time"]
        mins = _parse_minutes(time_str)
        entry: dict = {
            "status": "active",
            "source": source_name or source_credit or "user submission",
            "source_url": source_url,
            "url": source_url,
            "filename": md_path.name,
            "time": time_str,
            "cuisine": cuisine_name(fetched_data.get("cuisine"), known=_CUISINE_FAMILY_MAP),
            "health": health,
            "meal_type": "Weekend" if mins > 60 else "Weeknight",
            "times_cooked": 0,
            "last_cooked_date": None,
            "ingredients_raw": ings_raw,
            "instructions": fetched_data.get("instructions", []),
            "ingredients": [],
            "title_en": title_en,
            **diet_fields(title, diet),
        }
        if needs_review:
            entry["needs_review"] = True
        if lunch:
            entry.update(meal_type="lunch", lunch_suitable=True,
                         times_eaten_lunch=0, last_lunch_date=None)
        for k in ("advance_prep_hours", "condiment_deps", "needs_review", "intake_warnings"):
            if checks.get(k):
                entry[k] = checks[k]
        # Prep list for get_prep_guide. SMS intake skipped this until Dec 15 2026,
        # so those recipes read "no prep" in the guide. A failed call leaves the
        # keys out -- backfill_prep.py retries recipes without them.
        try:
            from prep_utils import classify_prep_single
            prep = classify_prep_single(title, ings_raw, fetched_data.get("instructions", []))
            if prep:
                entry["prep_components"] = prep.get("prep_components", [])
                entry["prep_notes"] = prep.get("prep_notes", "")
        except Exception as e:
            print(f"prep classification failed for {title}: {e}", file=sys.stderr)
        recipes[title] = entry
        _save_metadata(recipes)

    _publish([md_path.name], new_condiment_mds)
    return {"title": title, "health": health, "time": checks["time"]}


def _full_recipe_add(url: str, fetched_data: Optional[dict], lunch: bool = False) -> dict:
    """
    Full parse-and-add pipeline for a new recipe URL.
    fetched_data may already be populated from a prior _fetch_recipe_data call.
    Returns {title, health, time} on success or {error: ...} on failure.
    """
    import anthropic as _anthropic

    # Fall back to Haiku HTML extraction if ld+json was missing or incomplete.
    # ld+json often has a title but empty recipeIngredient/recipeInstructions.
    _needs_extraction = (
        not fetched_data
        or not fetched_data.get("title")
        or not fetched_data.get("ingredients")
        or not fetched_data.get("instructions")
    )
    if _needs_extraction:
        try:
            resp = httpx.get(url, headers=_FETCH_HEADERS, timeout=20, follow_redirects=True)
            resp.raise_for_status()
            html = resp.text[:40000]
        except Exception as e:
            return {"error": f"Could not fetch URL: {e}"}

        client = _anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        try:
            extraction = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=2000,
                messages=[{"role": "user", "content": (
                    "Extract this recipe from the HTML. Return valid JSON only with keys: "
                    "title (string), ingredients (list of strings), "
                    "instructions (list of step strings), time (e.g. '45 minutes'), "
                    "servings (string), cuisine (string).\n\nHTML:\n" + html
                )}],
            )
            extracted = json.loads(extraction.content[0].text)
            # Merge: keep ld+json title if we had one, fill missing fields from Haiku
            if fetched_data and fetched_data.get("title"):
                extracted["title"] = fetched_data["title"]
            fetched_data = extracted
        except Exception as e:
            return {"error": f"Could not extract recipe: {e}"}

    if not fetched_data or not fetched_data.get("title"):
        return {"error": "Could not determine recipe title from page"}

    # Guard against paywalled/JS-rendered pages that return a 200 with a title
    # but no real recipe content (e.g. ATK ld+json ships instruction objects
    # with empty text for non-subscribers) -- don't write a naked stub. Filter
    # blank entries before counting -- a list can be non-empty while every
    # element is "" (that's the exact shape ATK's ld+json returns), so a raw
    # len() check alone is not a reliable guard.
    ingredients_clean  = [i.strip() for i in (fetched_data.get("ingredients") or []) if (i or "").strip()]
    instructions_clean = [i.strip() for i in (fetched_data.get("instructions") or []) if (i or "").strip()]
    if len(ingredients_clean) < 2 or len(instructions_clean) < 2:
        return {"error": (
            "Fetched the page but couldn't find full ingredients/instructions "
            "(site may be paywalled or JS-rendered). Not adding a partial entry -- "
            "paste the recipe content directly or use an authenticated source."
        )}
    fetched_data["ingredients"] = ingredients_clean
    fetched_data["instructions"] = instructions_clean

    title = fetched_data["title"].strip()
    source_name = urlparse(url).netloc.replace("www.", "")
    return _classify_and_write(title, fetched_data, url, source_name, lunch=lunch)


# ---------------------------------------------------------------------------
# Meal plan parsing
# ---------------------------------------------------------------------------

_PLAN_LINE_RE = re.compile(
    r"^(Sun|Mon|Tue|Wed|Thu|Fri|Sat)\s+\d+/\d+\s+(.+?)\s*(?:\[|$)"
)

# Meal names containing these terms are not real recipes — skip feedback prompts
_SKIP_FEEDBACK_KEYWORDS = frozenset([
    "takeout", "eating out", "restaurant", "leftovers", "leftover",
    "friends", "no cooking", "out to dinner", "pizza delivery",
    "going out to eat", "going out",
])


def _parse_last_plan() -> list:
    plan_dir = (_TEST_DIR / "weeklyplan") if _TEST_DIR else WEEKLYPLAN_DIR
    if not plan_dir.exists():
        return []
    today = date.today()
    dated = []
    for f in plan_dir.glob("mealplan_*.json"):
        try:
            d = date.fromisoformat(f.stem.replace("mealplan_", ""))
            dated.append((d, f))
        except ValueError:
            continue
    dated.sort(key=lambda x: x[0], reverse=True)
    # Plan filename is the Monday date; week starts Sunday (d-1). Allow d up to tomorrow
    # so Sunday is covered by the current week's plan rather than falling back to last week.
    plan_file = next((f for d, f in dated if d <= today + timedelta(days=1)), None)
    if not plan_file:
        return []
    try:
        data = json.loads(plan_file.read_text())
    except Exception:
        return []
    meals = []
    for m in data.get("meals", []):
        name = m.get("title", "")
        if not name:
            continue
        if any(kw in name.lower() for kw in _SKIP_FEEDBACK_KEYWORDS):
            continue
        meals.append({"name": name, "day": m.get("day", ""), "date": m.get("date", ""), "sms_feedback": None})
    return meals


def _merge_feedback(meals: list) -> list:
    if not FEEDBACK_CURRENT_FILE.exists():
        return meals
    try:
        data = json.loads(FEEDBACK_CURRENT_FILE.read_text())
        for entry in data.get("entries", []):
            recipe = entry.get("recipe", "")
            note = entry.get("note", "")
            sentiment = entry.get("sentiment", "")
            if not recipe:
                continue
            for meal in meals:
                if recipe.lower() in meal["name"].lower() or meal["name"].lower() in recipe.lower():
                    if not meal["sms_feedback"]:
                        meal["sms_feedback"] = f"{sentiment}: {note}" if sentiment else note
                    break
    except Exception:
        pass
    return meals


def _subtract_entries(current: list, snapshot: list) -> list:
    """Remove one occurrence of each snapshot entry from current (multiset diff).

    Used to clear only the feedback entries that existed when the workflow
    started, so anything appended afterward (e.g. by the hourly feedbacksync
    job, or a live SMS message arriving mid-conversation) survives instead of
    being silently wiped by an unconditional clear.
    """
    remaining = list(current)
    for entry in snapshot:
        for i, r in enumerate(remaining):
            if r == entry:
                del remaining[i]
                break
    return remaining


# ---------------------------------------------------------------------------
# Week date helpers
# ---------------------------------------------------------------------------

def _get_week_start() -> date:
    today = date.today()
    days_ahead = (0 - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return today + timedelta(days=days_ahead)


_day_date_map = day_date_map


# ---------------------------------------------------------------------------
# Candidate loading and scoring  (shared with suggest_meals.py via candidate_scoring.py)
# ---------------------------------------------------------------------------

KNOWN_CUISINES: set[str] = {k.lower() for k in _CUISINE_FAMILY_MAP}
KNOWN_FAMILIES: set[str] = {v.lower() for v in _CUISINE_FAMILY_MAP.values()}


# Source-name → cuisine-type aliases for cuisine_direction normalization.
# Keys are lowercase substrings to match against; values are canonical cuisine types.
_SOURCE_CUISINE_ALIASES: list[tuple[str, str]] = [
    ("serious eats",              "American"),
    ("america's test kitchen",    "American"),
    ("americastestkitchen",       "American"),
    ("atk",                       "American"),
    ("alton brown",               "American"),
    ("good eats",                 "American"),
    ("smitten kitchen",           "American"),
    ("deb perelman",              "American"),
    ("kenji",                     "American"),
    ("maangchi",                  "Korean"),
    ("korean bapsang",            "Korean"),
    ("koreanbapsang",             "Korean"),
    ("hot thai kitchen",          "Thai"),
    ("hot thai",                  "Thai"),
    ("woks of life",              "Chinese"),
    ("woksoflife",                "Chinese"),
    ("just one cookbook",         "Japanese"),
    ("joc",                       "Japanese"),
    ("viet world kitchen",        "Vietnamese"),
    ("indian healthy recipes",    "Indian"),
    ("hebbars kitchen",           "Indian"),
    ("hebbars",                   "Indian"),
    ("ranveer brar",              "Indian"),
    ("archana's kitchen",         "Indian"),
    ("archanaskitchen",           "Indian"),
    ("chetna makan",              "Indian"),
    ("chetna",                    "Indian"),
    ("kannamma cooks",            "Indian"),
    ("mediterranean dish",        "Mediterranean"),
    ("themediterraneandish",      "Mediterranean"),
    ("my greek dish",             "Greek"),
    ("mygreekdish",               "Greek"),
    ("feasting at home",          "Mediterranean"),
    ("feastingathome",            "Mediterranean"),
    ("mediterranean living",      "Mediterranean"),
    ("mediterraneanliving",       "Mediterranean"),
    ("olive tomato",              "Mediterranean"),
    ("olivetomato",               "Mediterranean"),
    ("giallozafferano",           "Italian"),
    ("cucchiaio",                 "Italian"),
    ("memorie di angelina",       "Italian"),
    ("memoriediangelina",         "Italian"),
    ("frank fariello",            "Italian"),
    ("cooking con claudia",       "Mexican"),
    ("pati jinich",               "Mexican"),
    ("patijinich",                "Mexican"),
    ("rick bayless",              "Mexican"),
    ("rickbayless",               "Mexican"),
    ("mexico in my kitchen",      "Mexican"),
    ("mexicoinmykitchen",         "Mexican"),
]


def _normalize_cuisine_direction(direction: str) -> tuple[str, Optional[str]]:
    """
    Normalize a cuisine_direction string, mapping source names to cuisine types.

    Returns (normalized_direction, note_for_caller).
    - If direction is empty → ("", None)
    - If direction matches a source alias → (cuisine_type, "Recognized 'X' as Y cuisine")
    - If direction contains a known cuisine keyword → (direction, None)
    - Otherwise → (direction, "Unrecognized cuisine direction 'X' — passing through")
    """
    if not direction or not direction.strip():
        return ("", None)

    d_lower = direction.strip().lower()

    # Check source aliases first (more specific)
    for alias, cuisine in _SOURCE_CUISINE_ALIASES:
        if alias in d_lower:
            note = f"Recognized '{direction}' as {cuisine} cuisine."
            return (cuisine, note)

    # Check if it already contains a known cuisine or family keyword
    for kc in KNOWN_CUISINES | KNOWN_FAMILIES:
        if kc in d_lower:
            return (direction.strip(), None)

    # Unknown — pass through without persisting. Writing config.json at
    # request time crossed the davidallison/allisonbot permission boundary
    # (a top Sunday-failure cause) and let free-text SMS input pollute
    # cuisine_family_map with garbage entries. See architecture_review_and_fix_plan.md.
    note = f"Unrecognized cuisine direction '{direction.strip()}' — passing through."
    return (direction.strip(), note)


# Keywords in a swap reason -> the group they ask for. Most are
# cs.recipe_protein() labels; "Seafood" and "Pasta" are wider groups that
# _in_reason_group() resolves (pasta isn't a protein, so no recipe is ever
# labeled Pasta -- before Dec 15 2026 a "pasta" request matched nothing, and
# "salmon" mapped to Fish, which excludes the Salmon-labeled recipes).
_REASON_PROTEIN_MAP = [
    ("grilled fish", "Fish"), ("fish", "Fish"), ("salmon", "Salmon"), ("cod", "Fish"),
    ("tilapia", "Fish"), ("seafood", "Seafood"), ("shrimp", "Shrimp"),
    ("chicken", "Chicken"), ("beef", "Beef"), ("pork", "Pork"), ("ribs", "Pork"), ("lamb", "Lamb"),
    ("vegetarian", "Vegetarian"), ("veggie", "Vegetarian"), ("meatless", "Vegetarian"),
    ("pasta", "Pasta"), ("noodle", "Pasta"),
]
_REASON_GROUP_LABELS = {"Fish": {"Fish", "Salmon"}, "Seafood": {"Fish", "Salmon", "Shrimp"}}


def _in_reason_group(c: dict, group: str, recipes: dict) -> bool:
    """Does candidate c belong to the group a swap reason asked for?"""
    if group == "Pasta":
        return cs.is_pasta(c["name"], recipes.get(c["name"], {}))
    return c.get("protein") in _REASON_GROUP_LABELS.get(group, {group})

# Multi-word phrases that flip a _REASON_PROTEIN_MAP match from "give me this" to
# "not this again" — e.g. "too much shrimp" still contains "shrimp" but means the
# opposite. Safe as plain substrings (multi-word, low false-positive risk).
_PROTEIN_NEGATION_PHRASES = (
    "too much", "too many", "no more", "not more",
    "sick of", "tired of", "avoid", "no thanks",
    "not again", "had enough", "already had", "already have",
)
# Single negation words ("no shrimp", "not shrimp", "don't want shrimp", "skip the
# shrimp") are common enough as bare words that a plain substring check would
# false-positive constantly (e.g. "no" inside "Monday"), so these need \b word
# boundaries — and are only checked within the clause that actually names the
# protein, so an unrelated negation elsewhere in the sentence ("not too hard,
# chicken please") doesn't wrongly exclude the protein actually being requested.
_PROTEIN_NEGATION_WORDS = re.compile(r"\b(no|not|don'?t|dont|skip|without)\b")


def _reason_negates_protein(reason_lower: str, protein_kw: str) -> bool:
    clauses = re.split(r"[,.;]", reason_lower)
    target_clause = next((c for c in clauses if protein_kw in c), reason_lower)
    if any(p in target_clause for p in _PROTEIN_NEGATION_PHRASES):
        return True
    return bool(_PROTEIN_NEGATION_WORDS.search(target_clause))

# Multi-word generic complaints/preferences that carry no dish specifics --
# stripped out before checking if anything food-specific remains in a reason
# string. See _text_names_specific_dish().
_GENERIC_REASON_SIGNALS = (
    "too much", "too many", "had a lot of", "sick of", "tired of",
    "low effort", "not too hard", "quick and easy",
    "something different", "haven't tried", "never had",
    "change of pace", "switch it up", "mix it up", "more variety", "what we've got",
)

# Single words that are filler, not dish content, once generic phrases and
# bare protein-family keywords have already been stripped.
_DISH_GATE_STOPWORDS = frozenset((
    "the", "a", "an", "for", "to", "on", "of", "and", "or", "this", "that",
    "week", "weeks", "day", "days", "please", "want", "swap", "force",
    "recipe", "meal", "dinner", "instead", "use", "with", "some", "our",
    "had", "have", "lets", "prefer", "idea", "ideas", "new", "let",
    "one", "night", "nights", "also", "maybe",
    *DAY_NAME_MAP.keys(),
))


def _text_names_specific_dish(text: str) -> bool:
    """
    Cheap heuristic gate before spending a Haiku call: does `text` plausibly
    name a specific dish/cut/ingredient (e.g. "pork belly", "country ribs"),
    vs. a generic complaint/preference with no food specifics (e.g. "too
    much chicken this week", "something easy", "prefer ideas")?

    Deliberately errs toward True -- a spurious Haiku call costs a fraction
    of a cent and adds well under a second of latency to an already
    human-paced SMS exchange; silently ignoring a named dish is the bug
    this exists to prevent.
    """
    return bool(_dish_words(text))


def _dish_words(text: str, keep_proteins: bool = False) -> list:
    """Content words of `text` that could name a dish, after dropping generic
    phrases and filler. The gate also drops bare protein-family keywords
    ("too much chicken" names no dish); the matcher's keyword prefilter keeps
    them (keep_proteins=True) so "red curry shrimp" still finds the shrimp."""
    t = re.sub(r"[^a-z\s']", " ", (text or "").strip().lower())
    if not t:
        return []
    for sig in _GENERIC_REASON_SIGNALS:
        t = t.replace(sig, " ")
    if not keep_proteins:
        for kw, _ in _REASON_PROTEIN_MAP:
            t = t.replace(kw, " ")
    # Deliberately split on apostrophes (not [a-z']) rather than trying to
    # normalize contractions to match the stopword list's apostrophe-free
    # spellings -- "we've" -> "we"/"ve", both under the 3-char floor and
    # dropped, same net effect with less to keep in sync.
    words = re.findall(r"[a-z]{3,}", t)
    return [w for w in words if w not in _DISH_GATE_STOPWORDS]


# Category keywords for plan-wide tally (e.g. pasta-heavy detection)
_CATEGORY_KEYWORDS = {
    "pasta": ["pasta", "spaghetti", "linguine", "penne", "rigatoni", "noodle", "fettuccine", "tagliatelle", "orzo"],
    "salad": ["salad"],
    "tacos": ["taco", "tinga"],
    "soup": ["soup", "stew", "chili"],
}

def _load_inventory_keywords() -> list:
    """Return list of {name, keywords, category, quantity, unit} from inventory.json."""
    return cs.load_inventory_keywords(_CONFIG.get("inventory_path", ""))


def _deduct_inventory_protein(ingredients: list) -> list:
    """
    Deduct 1 unit from the best-matching protein inventory item for each protein
    ingredient in the recipe. Always 1 unit regardless of recipe quantity — everything
    is frozen in meal-sized portions.

    Returns list of {"item", "from_qty", "to_qty"} for each deduction made.
    """
    if _TEST_DIR:
        inv_path = _TEST_DIR / "inventory_test.json"
    else:
        inv_path_str = _CONFIG.get("inventory_path", "")
        if not inv_path_str:
            return []
        inv_path = Path(inv_path_str)
    if not inv_path.exists():
        return []

    try:
        inv = json.loads(inv_path.read_text())
    except Exception:
        return []

    items = inv.get("items", [])
    protein_ingredients = [i for i in ingredients if i.get("category") == "Proteins"]
    deductions = []

    def _kw(name: str) -> set:
        """Extract match-ready keywords: strip stopwords, normalise plurals."""
        words = set()
        for w in name.lower().split():
            if w in INVENTORY_STOPWORDS or len(w) <= 2:
                continue
            words.add(w)
            if w.endswith("s") and len(w) > 4:
                words.add(w[:-1])  # "tenderloins" → also add "tenderloin"
        return words

    for ing in protein_ingredients:
        ing_words = _kw(ing.get("name", ""))
        if not ing_words:
            continue

        best_item = None
        best_score = 0
        for item in items:
            if item.get("category") != "Proteins":
                continue
            if item.get("quantity", 0) <= 0:
                continue
            item_words = _kw(item.get("name", ""))
            score = len(ing_words & item_words)
            if score > best_score:
                best_score = score
                best_item = item

        if best_item and best_score >= 1:
            old_qty = best_item["quantity"]
            best_item["quantity"] = max(0, old_qty - 1)
            deductions.append({
                "item": best_item["name"],
                "from_qty": old_qty,
                "to_qty": best_item["quantity"],
            })

    if deductions:
        inv["last_updated"] = date.today().isoformat()
        try:
            inv_path.write_text(json.dumps(inv, indent=2))
        except Exception:
            pass

    return deductions


def _inventory_boost(recipe_name: str, ingredients: list, inventory: list) -> int:
    """Return a score bonus (negative = better) if recipe uses inventory items."""
    if not inventory:
        return 0
    name_lower = recipe_name.lower()
    ing_text = " ".join(
        i.get("name", "") if isinstance(i, dict) else str(i) for i in ingredients
    ).lower()
    searchable = f"{name_lower} {ing_text}"
    bonus = 0
    for item in inventory:
        kws = item["keywords"]
        if not kws:
            continue
        if item["category"] == "Proteins" and all(kw in searchable for kw in kws):
            bonus -= 12
        elif any(kw in searchable for kw in kws):
            bonus -= 5
    return bonus


def _plan_tallies(selected: dict, recipes: dict) -> dict:
    """Return cuisine counts and category counts for the current plan."""
    cuisine_counts: dict = {}
    category_counts: dict = {}
    for name in _planned(selected):
        key = _find_recipe_key(name, recipes)
        r = recipes.get(key, {}) if key else {}
        cuisine = resolve_cuisine(r, default="").lower()
        if cuisine:
            cuisine_counts[cuisine] = cuisine_counts.get(cuisine, 0) + 1
        name_lower = name.lower()
        for cat, keywords in _CATEGORY_KEYWORDS.items():
            if any(kw in name_lower for kw in keywords):
                category_counts[cat] = category_counts.get(cat, 0) + 1
    return {"cuisine": cuisine_counts, "category": category_counts}

def _load_candidates() -> list:
    recipes = _load_metadata()
    inventory = _load_inventory_keywords()  # loaded once for the whole pass
    out_of_stock = cs.load_out_of_stock_proteins(_CONFIG.get("inventory_path", ""))
    family_preferences = cs.load_family_preferences(_CONFIG.get("family_preferences_path", ""))
    candidates, _ = cs.load_candidates(
        recipes,
        adult_names=ADULT_NAMES,
        garden_herbs=_GARDEN_HERBS,
        inventory_items=inventory,
        family_preferences=family_preferences,
        out_of_stock_items=out_of_stock,
    )

    # Small jitter so near-equal candidates rotate week to week instead of
    # the same argmin winning forever; kept below the health bonus (15) so big
    # factors still rule. _pick() samples by score, so this mostly shuffles order
    for c in candidates:
        c["score"] = cs.candidate_score(c) + random.uniform(-4, 4)

    # Shuffle before the stable sort so score ties (common among never-cooked
    # recipes, which share the capped age bonus) don't resolve to metadata file
    # order and clump by same-cuisine import batch
    random.shuffle(candidates)
    candidates.sort(key=lambda c: c["score"])
    return candidates


def _direction_matches_cuisine(cuisine: str, direction_lower: str) -> bool:
    """Return True if direction names this cuisine directly or by family.
    A recipe with no cuisine matches nothing: "" is a substring of every
    direction, so untagged recipes (Quick Green Chicken Chili, Shrimp Piccata)
    took the top tier whenever any direction was given (Dec 13 2026)."""
    if not cuisine.strip() or not direction_lower.strip():
        return False
    if cuisine.lower() in direction_lower:
        return True
    fam = _CUISINE_FAMILY_MAP.get(cuisine, "")
    return bool(fam) and fam.lower() in direction_lower


def _parse_cuisine_slots(direction: str) -> dict:
    """Parse 'one Asian, one Mexican' → {'Asian': 1, 'Mexican': 1}.
    Keys are family names. Matches both specific cuisines and family names."""
    if not direction:
        return {}
    d_lower = direction.lower()
    for word, digit in (("two", "2"), ("three", "3"), ("four", "4"), ("five", "5")):
        d_lower = re.sub(rf"\b{word}\b", digit, d_lower)
    slots: dict = {}

    def _set_slot(family: str, count: int) -> None:
        slots[family] = min(slots.get(family, count), count)

    # Specific cuisines → key by their family
    for cuisine, family in _CUISINE_FAMILY_MAP.items():
        c_lower = cuisine.lower()
        if re.search(rf"\bone\s+{re.escape(c_lower)}\b", d_lower):
            _set_slot(family, 1)
        else:
            m = re.search(rf"\b(\d+)\s+{re.escape(c_lower)}\b", d_lower)
            if m:
                _set_slot(family, int(m.group(1)))

    # Family names directly (e.g. "one Asian")
    for family in set(_CUISINE_FAMILY_MAP.values()):
        f_lower = family.lower()
        if re.search(rf"\bone\s+{re.escape(f_lower)}\b", d_lower):
            _set_slot(family, 1)
        else:
            m = re.search(rf"\b(\d+)\s+{re.escape(f_lower)}\b", d_lower)
            if m:
                _set_slot(family, int(m.group(1)))

    return slots


# Max meals per cuisine family per week unless the direction explicitly
# quantifies that family (e.g. "three Mexican") via _parse_cuisine_slots
_DEFAULT_CUISINE_FAMILY_CAP = 2


_DAY_WORDS = "|".join(sorted(DAY_NAME_MAP, key=len, reverse=True))
_DAY_WORD_RE = re.compile(rf"\b({_DAY_WORDS})\b", re.IGNORECASE)
# "Thursday, Friday, and Saturday" -> "Thursday and Friday and Saturday", so the
# clause split below doesn't cut a day list apart and strand the early days
# in clauses without the signal (Nov 1 2026: only Saturday went out)
_DAY_LIST_COMMA_RE = re.compile(rf"\b({_DAY_WORDS})\s*,\s*(?:and\s+)?(?=(?:{_DAY_WORDS})\b)", re.IGNORECASE)
_OUT_SIGNALS = ("eating out", "going out", "out to eat", "out to dinner", "eat out")


def _schedule_clauses(text: str) -> list:
    """Split a schedule note into single-fact clauses, keeping day lists whole."""
    return re.split(r"[;,.\n]", _DAY_LIST_COMMA_RE.sub(r"\1 and ", text))


def _days_in(text: str) -> list:
    """Day abbreviations named in text, whole words only ("lemon" isn't Monday)."""
    days = []
    for m in _DAY_WORD_RE.finditer(text):
        abbrev = DAY_NAME_MAP[m.group(1).lower()]
        if abbrev not in days:
            days.append(abbrev)
    return days


def _parse_eating_out_days(constraints: str, schedule_notes: list) -> list:
    """Extract day abbreviations for eating-out days from constraints + schedule notes.

    Schedule notes pack multiple day-facts into one string, e.g. "Going out
    Friday; kid soccer practice Monday 5:00-6:30 PM" -- an out-signal
    anywhere in the text used to sweep in every day name in the whole text
    (including unrelated practice-night days). Scope the day lookup to the
    clause containing the signal instead.
    """
    eating_out = []
    texts = [constraints] + list(schedule_notes)
    for text in texts:
        if not text:
            continue
        for clause in _schedule_clauses(text):
            if any(sig in clause.lower() for sig in _OUT_SIGNALS):
                for abbrev in _days_in(clause):
                    if abbrev not in eating_out:
                        eating_out.append(abbrev)
    return eating_out


_HOME_DISH_PROMPT = """Schedule notes for a family's dinner week:
{notes}

Which nights do the notes say the family is already cooking or eating something
specific at home? For example "Sunday: rotisserie lamb", "making tacos Tuesday",
"Monday: gyros from the lamb leftovers".

Rules:
- Skip going out, restaurants and takeout -- those are handled elsewhere.
- Skip activities that aren't food (practice, games, appointments).
- Use the dish wording from the notes, minus asides like "no need to plan".

Return a JSON object only, day abbreviation to dish, e.g.
{{"Sun": "rotisserie lamb", "Mon": "gyros from the lamb leftovers"}}, or {{}} if none."""


def _parse_home_dish_days(schedule_notes: list) -> dict:
    """{day: dish} for nights the notes say are already decided at home.

    Keyword gate, then Haiku: no call unless some clause names a day without
    an eating-out signal. A regex can't tell "Monday: gyros" from "Monday:
    soccer until 6:30", so the reading is left to the model.
    """
    notes = [n for n in schedule_notes if n]
    if not any(
        _days_in(clause) and not any(sig in clause.lower() for sig in _OUT_SIGNALS)
        for n in notes for clause in _schedule_clauses(n)
    ):
        return {}
    import anthropic as _anthropic
    try:
        client = _anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=300,
            messages=[{"role": "user", "content": _HOME_DISH_PROMPT.format(notes="\n".join(notes))}],
        )
        text = resp.content[0].text.strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        parsed = json.loads(text)
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        day: str(dish).strip()
        for day, dish in parsed.items()
        if day in DAYS_ORDER and str(dish).strip()
    }


def _resolve_home_dishes(home_dishes: dict, recipes: dict) -> tuple[dict, list]:
    """What each decided night puts in selected_meals, plus notes to show the user.

    An exact collection title becomes that recipe (link + shopping). Anything
    else stays in the user's own words -- no link, no shopping, no first-cook
    question next week. Recipes it could mean are listed for the user to swap
    in, never picked for them.
    """
    selected, notes = {}, []
    for day, dish in home_dishes.items():
        key = _find_recipe_key(dish, recipes)
        if key:
            selected[day] = key
            notes.append(f"{day}: {key} - {_url_for_name(key, recipes)}")
            continue
        selected[day] = dish
        confirm = _confirm_recipe(dish, recipes)
        if confirm:
            notes.append(f"{day}: kept as \"{dish}\" (no recipe). {confirm['message']} "
                         "Swap it in if one of those is right.")
        else:
            notes.append(f"{day}: kept as \"{dish}\" (no recipe in the collection).")
    return selected, notes


def _reconcile_eating_out(activity: dict) -> list:
    """Force "Going Out to Eat" on every day the schedule notes say is out.

    _parse_eating_out_days only runs when meals are first picked, so a
    "we're going out Sunday" note recorded AFTER that (record_schedule_note
    just appends text) never reached selected_meals and the day finalized with
    a real recipe. Days the user later gave a real recipe via swap_meal are
    listed in activity["eating_out_overrides"] and left alone. Mutates
    `activity`; returns the days it changed.
    """
    overrides = set(activity.get("eating_out_overrides", []))
    out_days = [
        d for d in _parse_eating_out_days("", activity.get("schedule_notes", []))
        if d not in overrides
    ]
    selected = dict(activity.get("selected_meals", {}))
    changed = [d for d in out_days if selected.get(d) != "Going Out to Eat"]
    if out_days:
        for d in changed:
            selected[d] = "Going Out to Eat"
        activity["selected_meals"] = selected
        activity["eating_out_days"] = sorted(set(activity.get("eating_out_days", [])) | set(out_days))
    return changed


def _resolve_named_dishes(direction_text: str, candidates: list) -> Optional[list]:
    """
    Ask the model which real recipe titles are the dishes named in
    `direction_text` ("mix it up, with red curry pasta one night") -- one best
    match per named dish, best-first. _select_meals() puts each on its own
    night. Searches the full recipe collection, not just this week's scored
    candidate pool, since matches are often never-cooked ideas that wouldn't
    otherwise rank highly enough to appear there.

    The prompt is capped at 150 titles, so titles sharing a word with the
    direction go first: a random 150 of ~335 left Thai Red Curry Noodles out
    of the list 3 runs in 4 and the model matched Red Curry Shrimp instead
    (Nov 22 2026). Pasta-family words expand to each other ("pasta" finds
    "noodles").

    Returns matching titles, or None if nothing specific was named, nothing
    matched, or the call failed.
    """
    if not direction_text or not _text_names_specific_dish(direction_text):
        return None
    recipes = _load_metadata()
    pool_names = {c["name"] for c in candidates}
    eligible_names = [
        name for name, meta in recipes.items()
        if meta.get("status") not in ("disliked", "ignored")
        and not meta.get("recommend_hold")
        and not meta.get("needs_review")
        and str(meta.get("meal_type", "")).strip().lower() != "lunch"
        and not any(h in name.lower() for h in HIATUS_PROTEINS)
    ]
    random.shuffle(eligible_names)

    words = set(_dish_words(direction_text, keep_proteins=True))
    for kws in _CATEGORY_KEYWORDS.values():
        if any(k in w or w in k for w in words for k in kws):
            words.update(kws)
    keyword_hits = [
        n for n in eligible_names
        if any(t.startswith(w) for w in words for t in re.findall(r"[a-z]+", n.lower()))
    ][:100]
    # Fill the rest of the 150 with this week's pool first, then everything
    # else (mirrors _claude_swap's 50+50 split for the same reason).
    rest = [n for n in eligible_names if n not in keyword_hits]
    rest = [n for n in rest if n in pool_names] + [n for n in rest if n not in pool_names]
    names = keyword_hits + rest[:150 - len(keyword_hits)]
    return _match_named_dishes(direction_text, names, best_per_dish=True)


_CHEAT_NIGHTS_PER_WEEK = 1  # nights not tagged med_inspired (Dec 19 2026)
_CHEAT_REASON_WORDS = ("cheat", "treat", "something fun", "indulg", "splurge", "comfort food")


def _select_meals(
    candidates: list,
    quick_days: list,
    cuisine_direction: Optional[str],
    eating_out_days: Optional[list] = None,
    named_dishes: Optional[list] = None,
    home_dishes: Optional[dict] = None,
) -> tuple[dict, list]:
    """Returns (selected_meals, queue_recipe_names_placed). home_dishes
    ({day: name}, from _resolve_home_dishes) are nights already decided.
    named_dishes (from _resolve_named_dishes) each get a night of their own."""
    pool = list(candidates)
    eating_out_set = set(eating_out_days or [])

    if cuisine_direction and cuisine_direction.lower() not in ("what we've got", ""):
        c_lower = cuisine_direction.lower()
        pool.sort(key=lambda c: (0 if _direction_matches_cuisine(c.get("cuisine", ""), c_lower) else 1, c["score"]))

    # No separate injection of never-tried recipes here: they are already in the
    # pool, so that step only ever added recipes the filters had rejected --
    # on decline cooldown or cooked within 3 weeks (Dec 13 2026).
    recipes = _load_metadata()

    cuisine_slots = _parse_cuisine_slots(cuisine_direction or "")
    quick_set = {d.lower() for d in quick_days}
    # Pre-fill eating-out and already-decided days so _pick skips them
    selected: dict = {day: "Going Out to Eat" for day in eating_out_set}
    for day, name in (home_dishes or {}).items():
        selected.setdefault(day, name)
    cuisine_family_counts: dict = {}
    indulgent_count = 0
    # Mediterranean-inspired week (Dec 19 2026): every night tagged med_inspired
    # except one cheat night. Queued/named dishes still go in but use it up.
    cheat_count = 0

    # Queue-priority placement — recipes explicitly queued via the Recipe Review
    # UI (the partner's "prioritize for next week" flow) get first claim on an open
    # day slot, before the normal randomized _pick() loop below runs. Only the
    # hard weekday/weekend rule applies here; the softer cuisine-family and
    # indulgent caps are intentionally skipped — a queued recipe is an explicit
    # request, not a candidate being balanced against others. Bookkeeping
    # (cuisine_family_counts, indulgent_count) is still updated so the caps DO
    # apply correctly to the remaining open days.
    #
    # Entries can be pinned to a specific day ("day": "Wed") or left unassigned
    # ("day": "" — the Review UI's default "Unassigned" bucket). Day-pinned
    # entries are placed first, each only trying its own exact day — if that
    # day's already taken or the dish is weekend-only but pinned to a weekday,
    # it's simply left in the queue rather than silently placed elsewhere
    # against the explicit choice. Unassigned entries then fill any open day,
    # same as before day-pinning existed.
    queue_placed_names: list = []

    def _try_place_queue_entry(entry: dict, candidate_days: list) -> None:
        nonlocal indulgent_count, cheat_count
        q_title = entry.get("title", "")
        if not q_title:
            return
        rkey = _find_recipe_key(q_title, recipes)
        if not rkey or rkey in _planned(selected):
            return
        meta = recipes[rkey]
        if meta.get("status") in ("disliked", "ignored") or meta.get("recommend_hold"):
            return
        if str(meta.get("meal_type", "")).strip().lower() == "lunch":
            return
        is_weekend_dish = str(meta.get("meal_type", "")).strip().lower() == "weekend"
        for day in candidate_days:
            if day in selected:
                continue
            if is_weekend_dish and day not in ("Sat", "Sun"):
                continue
            selected[day] = rkey
            queue_placed_names.append(rkey)
            fam = _CUISINE_FAMILY_MAP.get(resolve_cuisine(meta, default=""), resolve_cuisine(meta, default=""))
            cuisine_family_counts[fam] = cuisine_family_counts.get(fam, 0) + 1
            if meta.get("health") == "Indulgent":
                indulgent_count += 1
            if meta.get("med_inspired") is not True:
                cheat_count += 1
            return
        # No valid day among candidates -- entry stays in the queue, unplaced this week.

    menu_queue = _load_menu_queue()
    for entry in menu_queue:
        day = entry.get("day", "")
        if day in DAYS_ORDER:
            _try_place_queue_entry(entry, [day])
    for entry in menu_queue:
        if not entry.get("day", ""):
            _try_place_queue_entry(entry, DAYS_ORDER)

    # Dishes the direction names ("red curry pasta one night") each get a
    # night, after the queue and before random picks. A pool-wide boost used
    # to stand in for this and let a near-miss (Red Curry Shrimp) take the
    # night. Weekend-only dishes go on Sat/Sun; a slow dish skips quick nights.
    for name in named_dishes or []:
        meta = recipes.get(name)
        if not meta or name in _planned(selected):
            continue
        minutes = _parse_minutes(meta.get("time", ""))
        is_quick = ((minutes <= QUICK_THRESHOLD or meta.get("cooking_method") == "slow_cooker")
                    and not is_quick_blocked(meta))
        open_days = [d for d in DAYS_ORDER if d not in selected]
        random.shuffle(open_days)
        if str(meta.get("meal_type", "")).strip().lower() == "weekend":
            days = [d for d in open_days if d in ("Sat", "Sun")]
        else:
            # Weeknights first, so the weekend stays free for weekend dishes
            days = sorted(
                (d for d in open_days if is_quick or d.lower() not in quick_set),
                key=lambda d: d in ("Sat", "Sun"),
            )
        if not days:
            continue
        selected[days[0]] = name
        fam = _CUISINE_FAMILY_MAP.get(resolve_cuisine(meta, default=""), resolve_cuisine(meta, default=""))
        cuisine_family_counts[fam] = cuisine_family_counts.get(fam, 0) + 1
        if meta.get("health") == "Indulgent":
            indulgent_count += 1
        if meta.get("med_inspired") is not True:
            cheat_count += 1

    direction_lower = (cuisine_direction or "").lower()
    if direction_lower == "what we've got":
        direction_lower = ""

    def _tier(c):
        # Same precedence the pool sort encodes: cuisine match > rest
        return 0 if direction_lower and _direction_matches_cuisine(c.get("cuisine", ""), direction_lower) else 1

    def _pick(days_subset, require_quick=False, require_weekend=False, require_new=False,
              require_veg=False, require_salad=False):
        nonlocal indulgent_count, cheat_count
        for day in days_subset:
            if day in selected:
                continue
            # Weighted pick across every eligible candidate in the best tier.
            # Picking among only the top 3 by score kept weekday picks inside
            # the same ~55 recipes week after week
            eligible = []
            for c in pool:
                if c["name"] in _planned(selected):
                    continue
                if require_quick and not c["is_quick"]:
                    continue
                if require_new and c.get("times_cooked", 0) != 0:
                    continue
                if require_veg and c.get("protein") != "Vegetarian":
                    continue
                if require_salad and not c.get("is_salad"):
                    continue
                meal_type_norm = str(c.get("meal_type", "")).strip().lower()
                if require_weekend and meal_type_norm != "weekend":
                    continue
                # Weekend-only dishes (e.g. multi-hour, high-effort) never belong on a weekday
                if not require_weekend and meal_type_norm == "weekend":
                    continue
                # Cap Indulgent at 1 per week
                if c.get("health") == "Indulgent" and indulgent_count >= 1:
                    continue
                # One cheat (not Mediterranean-inspired) night a week
                if not c.get("med_inspired") and cheat_count >= _CHEAT_NIGHTS_PER_WEEK:
                    continue
                # Cuisine family cap: default 2/week, overridden when the
                # direction explicitly quantifies a family ("three Mexican")
                fam = _CUISINE_FAMILY_MAP.get(c.get("cuisine", ""), c.get("cuisine", ""))
                slot_cap = cuisine_slots.get(fam, _DEFAULT_CUISINE_FAMILY_CAP)
                if cuisine_family_counts.get(fam, 0) >= slot_cap and len(pool) > len(days_subset) * 2:
                    continue
                eligible.append(c)
            if not eligible:
                continue
            best_tier = min(_tier(c) for c in eligible)
            # Each night already holding a protein makes that protein less
            # likely again -- a soft brake on chicken, not a cap (no protein
            # cap by design, Jul 2026). Scored on copies; c is the original.
            week_proteins = [_get_protein(n, recipes) for n in _planned(selected)]
            tier = [c for c in eligible if _tier(c) == best_tier]
            adjusted = [
                dict(c, score=c["score"] + cs.REPEAT_PROTEIN_PENALTY * week_proteins.count(c.get("protein")))
                for c in tier
            ]
            c = tier[adjusted.index(cs.weighted_pick(adjusted))]
            fam = _CUISINE_FAMILY_MAP.get(c.get("cuisine", ""), c.get("cuisine", ""))
            selected[day] = c["name"]
            cuisine_family_counts[fam] = cuisine_family_counts.get(fam, 0) + 1
            if c.get("health") == "Indulgent":
                indulgent_count += 1
            if not c.get("med_inspired"):
                cheat_count += 1

    _pick(["Sat", "Sun"], require_weekend=True)
    quick_abbrevs = [a for a in DAYS_ORDER if a.lower() in quick_set or a[:3].lower() in quick_set]
    _pick(quick_abbrevs, require_quick=True)

    # One vegetarian night a week (standing family rule, Apr 2026), on a
    # weeknight when one is open. "Vegetarian" is read from ingredients, so a
    # dal, bean soup or meatless pasta all count.
    if not any(_get_protein(n, recipes) == "Vegetarian" for n in _planned(selected)):
        open_days = [d for d in DAYS_ORDER if d not in selected]
        random.shuffle(open_days)
        open_days.sort(key=lambda d: d in ("Sat", "Sun"))
        for day in open_days:
            _pick([day], require_veg=True, require_quick=day in quick_abbrevs)
            if day in selected:
                break

    # One main-dish salad night a week (Dec 19 2026, "more salads"), on a
    # weeknight when one is open; skipped when no salad is eligible.
    if not any(recipes.get(n, {}).get("is_salad") for n in _planned(selected)):
        open_days = [d for d in DAYS_ORDER if d not in selected]
        random.shuffle(open_days)
        open_days.sort(key=lambda d: d in ("Sat", "Sun"))
        for day in open_days:
            _pick([day], require_salad=True, require_quick=day in quick_abbrevs)
            if day in selected:
                break

    # New-recipe pressure (CLAUDE.md: at least 1 untried meal a week) is its
    # own slot now, not a score bonus -- the old 52-week age bonus did this by
    # crowding proven meals out of every slot
    if not any(recipes.get(n, {}).get("times_cooked", 1) == 0 for n in _planned(selected)):
        open_days = [d for d in DAYS_ORDER if d not in selected]
        random.shuffle(open_days)
        for day in open_days:
            _pick([day], require_new=True)
            if day in selected:
                break

    _pick(DAYS_ORDER)

    # Last-resort fill for any day _pick() couldn't satisfy (thin pool after caps).
    # Relaxes the cuisine cap as a last resort, but the weekday/weekend guard is
    # never relaxed — a multi-hour weekend dish should never land on a weekday
    # no matter how thin the remaining pool is. No protein cap by design —
    # protein variety is left to natural randomness, not an enforced limit.
    for day in DAYS_ORDER:
        if day in selected:
            continue
        is_weekend_day = day in ("Sat", "Sun")
        chosen = None
        # Relax the cuisine cap first; the cheat limit only as a last resort
        for relax_cuisine, relax_cheat in ((False, False), (True, False), (True, True)):
            if chosen:
                break
            for c in pool:
                if c["name"] in _planned(selected):
                    continue
                meal_type_norm = str(c.get("meal_type", "")).strip().lower()
                if not is_weekend_day and meal_type_norm == "weekend":
                    continue
                if not relax_cheat and not c.get("med_inspired") and cheat_count >= _CHEAT_NIGHTS_PER_WEEK:
                    continue
                if not relax_cuisine:
                    fam = _CUISINE_FAMILY_MAP.get(c.get("cuisine", ""), c.get("cuisine", ""))
                    slot_cap = cuisine_slots.get(fam, _DEFAULT_CUISINE_FAMILY_CAP)
                    if cuisine_family_counts.get(fam, 0) >= slot_cap:
                        continue
                chosen = c
                break
        if chosen:
            fam = _CUISINE_FAMILY_MAP.get(chosen.get("cuisine", ""), chosen.get("cuisine", ""))
            selected[day] = chosen["name"]
            cuisine_family_counts[fam] = cuisine_family_counts.get(fam, 0) + 1
            if chosen.get("health") == "Indulgent":
                indulgent_count += 1
            if not chosen.get("med_inspired"):
                cheat_count += 1

    return selected, queue_placed_names


# ---------------------------------------------------------------------------
# Swap helpers  (structured parse + Claude fallback, mirrors menu_workflow.py)
# ---------------------------------------------------------------------------

def _parse_swap(text: str, selected: dict, week_start: date) -> Optional[dict]:
    """Parse structured swap: 'swap 3 to pasta', 'change tuesday to tacos'."""
    lowered = text.lower()
    ordered = [(day, selected[day]) for day in DAYS_ORDER if day in selected]

    # Numbered swap: "swap 3 to X"
    num_m = re.search(r'(?:swap|change|replace)\s+(\d+)\s+(?:to|with|for)\s+(.+)', lowered)
    if num_m:
        idx = int(num_m.group(1)) - 1
        new_name = num_m.group(2).strip().rstrip(".").title()
        if 0 <= idx < len(ordered):
            day = ordered[idx][0]
            new_selected = dict(selected)
            new_selected[day] = new_name
            return new_selected

    # Day-named swap: "change tuesday to X"
    for day_name, abbrev in DAY_NAME_MAP.items():
        if day_name in lowered and abbrev in selected:
            day_m = re.search(rf'{re.escape(day_name)}\s+(?:to|with|for)\s+(.+)', lowered)
            if day_m:
                new_name = day_m.group(1).strip().rstrip(".").title()
                new_selected = dict(selected)
                new_selected[abbrev] = new_name
                return new_selected

    return None


def _claude_swap(text: str, selected: dict, cuisine_direction: Optional[str]) -> Optional[dict]:
    """Use Claude Haiku to interpret natural language swap requests."""
    import anthropic as _anthropic

    ordered = [(day, selected[day]) for day in DAYS_ORDER if day in selected]
    meal_list = "\n".join(f"{i + 1}. {day}: {name}" for i, (day, name) in enumerate(ordered))
    already_selected = set(_planned(selected))
    direction_lower = (cuisine_direction or "").lower()

    want_idea = any(kw in text.lower() for kw in ("idea", "new", "something different", "haven't tried", "never had"))

    recipes = _load_metadata()

    # Same dinner gates as the planner: no unreviewed, held, lunch-only or
    # side-dish recipes. And one cheat night a week (Dec 19 2026): once the
    # plan holds one, only Mediterranean-inspired replacements are offered,
    # unless she asks for a treat.
    cheat_used = sum(1 for n in already_selected
                     if (k := _find_recipe_key(n, recipes)) and recipes[k].get("med_inspired") is not True)
    healthy_only = (cheat_used >= _CHEAT_NIGHTS_PER_WEEK
                    and not any(kw in text.lower() for kw in _CHEAT_REASON_WORDS))

    def _dinner_ok(name, meta):
        return (meta.get("status") not in ("disliked", "ignored")
                and name not in already_selected
                and not any(h in name.lower() for h in HIATUS_PROTEINS)
                and not meta.get("needs_review") and not meta.get("recommend_hold")
                and not meta.get("side_dish")
                and str(meta.get("meal_type", "")).strip().lower() != "lunch"
                and (not healthy_only or meta.get("med_inspired") is True))

    active_candidates = [
        (name, meta) for name, meta in recipes.items()
        if _dinner_ok(name, meta) and meta.get("times_cooked", 0) > 0
    ]
    # "idea_candidates" = untried recipes (times_cooked == 0), regardless of status
    idea_candidates = [
        (name, meta) for name, meta in recipes.items()
        if _dinner_ok(name, meta) and meta.get("times_cooked", 0) == 0
    ]

    def _score(item):
        name, meta = item
        times = meta.get("times_cooked", 0)
        cuisine_bonus = -1 if direction_lower and resolve_cuisine(meta, default="").lower() in direction_lower else 0
        return (times, cuisine_bonus)

    # Shuffle before the stable sort — idea candidates are all ties (times_cooked
    # 0), so without this the slice below is just metadata file order and whole
    # protein/cuisine groups can be missing from the list Haiku picks from
    random.shuffle(active_candidates)
    random.shuffle(idea_candidates)
    active_candidates.sort(key=_score)
    idea_candidates.sort(key=_score)

    # Lead with ideas when user signals wanting something new; otherwise lead
    # with actives. Slice both groups so untried recipes are always represented
    # (a pure [:60] cut left them off the list entirely once actives grew)
    if want_idea:
        candidates = idea_candidates[:50] + active_candidates[:50]
    else:
        candidates = active_candidates[:50] + idea_candidates[:50]

    candidate_names = [name for name, _ in candidates]

    protein_counts: dict = {}
    for m in _planned(selected):
        p = _get_protein(m, recipes)
        protein_counts[p] = protein_counts.get(p, 0) + 1
    protein_summary = ", ".join(f"{p}: {n}" for p, n in sorted(protein_counts.items()))

    try:
        client = _anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=300,
            messages=[{
                "role": "user",
                "content": (
                    "A user is reviewing a weekly dinner plan and giving natural language feedback.\n\n"
                    f"Current plan:\n{meal_list}\n\n"
                    f"User feedback: \"{text}\"\n\n"
                    f"Available replacements (in preference order): {json.dumps(candidate_names)}\n\n"
                    "Identify which meals to replace (by day abbreviation Mon/Tue/Wed/Thu/Fri/Sat/Sun) "
                    "and choose the best replacement from the available list.\n"
                    "Rules:\n"
                    "- The replacement must be the kind of food the user asked for: if they ask "
                    "for fish or a specific protein, only pick a dish of that protein — a dish "
                    "that merely shares a cooking method (e.g. 'grilled') is wrong.\n"
                    f"- Proteins already in the plan: {protein_summary or 'none'}. Keep variety — "
                    "avoid pushing chicken above 2 meals or any other protein above 1, unless "
                    "the user asked for that protein.\n"
                    '- If nothing in the list fits the request, use "NO_MATCH" as the "to" value '
                    "for that day.\n\n"
                    "Return JSON array only, no explanation:\n"
                    '[{"day": "Mon", "to": "Replacement Meal Name"}, ...]\n\n'
                    "If the feedback doesn't clearly request any changes, return []."
                ),
            }],
        )
        raw = resp.content[0].text.strip()
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        swaps = json.loads(raw)
        if not isinstance(swaps, list) or not swaps:
            return None
        new_selected = dict(selected)
        candidate_set = {n.lower() for n in candidate_names}
        changed = False
        for swap in swaps:
            day = (swap.get("day") or "").strip()
            to_meal = (swap.get("to") or "").strip()
            if day and to_meal and day in new_selected:
                if to_meal.upper() == "NO_MATCH":
                    # Nothing in the collection fits the request — surface it
                    # instead of silently substituting something unrelated
                    return None
                to_lower = to_meal.lower()
                is_placeholder = any(kw in to_lower for kw in _SKIP_FEEDBACK_KEYWORDS)
                if not is_placeholder and to_lower not in candidate_set:
                    return None
                new_selected[day] = "Going Out to Eat" if is_placeholder else to_meal
                changed = True
        return new_selected if changed else None
    except Exception:
        return None


def _match_named_dishes(
    query_text: str,
    candidate_names: list,
    max_tokens: int = 4000,
    best_per_dish: bool = False,
) -> Optional[list]:
    """
    Use Claude Sonnet to find which of `candidate_names` are the actual
    dish(es) named in `query_text` -- e.g. query_text="force pork belly for
    Sunday" should match "Chairman Mao's Red Braised Pork Belly", not
    "Herb-Marinated Lamb Rib Chops" or a generic "Pork Tenderloin".

    Same house pattern as _claude_swap(): closed candidate set spelled out
    in the prompt, explicit "must actually match the food, not just its
    family/method" instruction, NO_MATCH sentinel, every returned name
    validated against candidate_names before being trusted, bare
    try/except degrading to None. This function is purely additive -- None
    means "no signal," and callers must fall back to whatever they would
    have done without it, never treat None as an error.

    Returns a list of matching names from candidate_names, ranked
    best-match-first (may include matches for more than one distinct food
    if query_text names several), or None if nothing was named, nothing
    in candidate_names matched, or the call/parse failed.
    """
    import anthropic as _anthropic

    if not query_text or not candidate_names:
        return None

    if best_per_dish:
        count_rules = (
            "- For each dish/protein the user named, return only the single "
            "recipe that best matches it -- one result per named dish, in the "
            "order they named them.\n"
        )
    else:
        count_rules = (
            "- Order the results best-match-first.\n"
            "- Return at most 15 matches total, even if more would technically "
            "qualify — pick the best representatives, not an exhaustive list.\n"
        )

    prompt = (
        "A user described a specific dish, ingredient, or protein they "
        f"want for dinner: \"{query_text}\"\n\n"
        f"Available recipes: {json.dumps(candidate_names)}\n\n"
        "Identify which of the available recipes actually match what the "
        "user described.\n"
        "Rules:\n"
        "- Match the specific food, not just its protein family or cooking "
        "method. If the user said \"pork belly\", only pork belly dishes "
        "qualify — a pork tenderloin, pork chop, or pulled pork recipe is "
        "NOT a match even though it's also pork.\n"
        "- If the user named more than one dish/protein (e.g. \"pork "
        "belly, country ribs, and chicken\"), return matches for every one "
        "they named, not just the first.\n"
        + count_rules +
        "- If nothing in the list matches any food the user named, or the "
        "text doesn't actually name a specific dish/ingredient/protein at "
        "all (e.g. a general complaint like \"too much chicken\" or a "
        "vague preference like \"something easy\"), return exactly "
        "[\"NO_MATCH\"].\n\n"
        "Return the matching recipe names as `matches`."
    )

    # Structured output, not "return a JSON array": Sonnet writes a prose
    # explanation before the array and runs out of max_tokens before reaching it.
    # (Forced tool_choice is a 400 on Sonnet 5.5.) Low effort keeps SMS latency down.
    try:
        client = _anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        resp = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=max_tokens,
            output_config={
                "effort": "low",
                "format": {
                    "type": "json_schema",
                    "schema": {
                        "type": "object",
                        "properties": {"matches": {"type": "array", "items": {"type": "string"}}},
                        "required": ["matches"],
                        "additionalProperties": False,
                    },
                },
            },
            messages=[{"role": "user", "content": prompt}],
        )
        raw = next(b.text for b in resp.content if b.type == "text")
        matches = json.loads(raw).get("matches")
        if not isinstance(matches, list) or not matches:
            return None
        if any(str(m).strip().upper() == "NO_MATCH" for m in matches):
            return None
        candidate_lookup = {n.lower(): n for n in candidate_names}
        validated = []
        for m in matches:
            real_name = candidate_lookup.get(str(m).strip().lower())
            if real_name and real_name not in validated:
                validated.append(real_name)
        return validated or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Recipe URL helpers
# ---------------------------------------------------------------------------

def _recipe_url(recipe_name: str, metadata_entry: dict) -> str:
    """Return the best URL for a recipe — GitHub Pages if .md exists, else Dropbox."""
    filename = metadata_entry.get("filename", "")
    if filename and filename.endswith(".md"):
        stem = Path(filename).stem
        if GITHUB_BASE_URL:
            return f"{GITHUB_BASE_URL}/{stem}"
    if DROPBOX_BASE_URL and filename:
        return f"{DROPBOX_BASE_URL}&preview={filename}"
    return ""


def _confirm_recipe(typed: str, recipes: dict, **extra) -> Optional[dict]:
    """needs_confirmation response for a recipe name a person typed: the recipe(s)
    it could mean, each with its link, for them to confirm before anything
    changes. Even an exact name is shown back -- David, Oct 27 2026: "if they
    send a recipe name the first step would be to validate you are associating
    the right recipe with the name." None when nothing plausible exists."""
    options = name_candidates(typed, recipes)
    if not options:
        best = _find_recipe_best_match(typed, recipes)
        options = [best[0]] if best else []
    if not options:
        return None
    opts = [{"recipe": k, "url": _url_for_name(k, recipes)} for k in options]
    if len(opts) == 1:
        msg = f"Is this the right recipe? {opts[0]['recipe']} - {opts[0]['url']}"
    else:
        msg = "Which one did you mean? " + " ".join(
            f"{i}) {o['recipe']} - {o['url']}" for i, o in enumerate(opts, 1))
    return {
        "status": "needs_confirmation",
        "typed": typed,
        "options": opts,
        "suggested": options[0],
        "message": msg,
        "next_step": "Ask the user. After they confirm, call again with the exact recipe "
                     "name they chose and confirmed=true.",
        **extra,
    }


def _url_for_name(recipe_name: str, recipes: dict) -> str:
    """Recipe URL by name, or "" for unknown names / "Going Out to Eat"."""
    key = _find_recipe_key(recipe_name, recipes)
    return _recipe_url(key, recipes[key]) if key else ""


def _selected_meal_urls(selected: dict, recipes: dict) -> dict:
    """{day: [url, ...]} parallel to selected_meals — one URL per recipe on a
    multi-recipe day, "" where a recipe has no URL. Pre-finalize texts put each
    recipe's link right after its name (finalized texts send the site link)."""
    return {
        day: [_url_for_name(name, recipes) for name in _day_meals(val)]
        for day, val in selected.items()
    }


# ---------------------------------------------------------------------------
# Idea recipe: fetch + activate
# ---------------------------------------------------------------------------

def _is_atk_url(url: str) -> bool:
    return (urlparse(url).hostname or "").endswith("americastestkitchen.com")


def _fetch_atk_recipe(url: str) -> Optional[dict]:
    """Authenticated ATK fetch via atk_agent (re-logs in when its cookies are
    stale). None on any failure -- callers fall back to the public page."""
    try:
        import atk_agent
        cfg, cookies = atk_agent._ensure_auth(atk_agent._load_config())
        r = atk_agent._fetch_recipe(atk_agent._make_client(cookies), url)
    except Exception as e:
        print(f"[atk] fetch failed for {url}: {e}", file=sys.stderr)
        return None
    if not r or not r.get("ingredients") or not r.get("instructions"):
        return None
    return r


def _publish(recipes: list = (), condiments: list = ()) -> None:
    """Queue new/changed .md files for GitHub Pages. The github_sync LaunchAgent
    does the git work as davidallison -- this process may be Keanu running as
    allisonbot, which can't write the repo or push. No-op in test mode."""
    if _TEST_DIR:
        return
    try:
        request_publish(recipes, condiments)
    except Exception as e:
        print(f"[publish] couldn't queue {recipes} {condiments}: {e}", file=sys.stderr)


def _write_recipe_md(title: str, recipe_data: dict, source_url: str, source_name: str,
                     source_credit: str = "", condiments: Optional[dict] = None,
                     swaps: Optional[list] = None) -> Path:
    """Write a recipe .md file to RECIPES_DIR. Returns the path.

    source_url/source_name/source_credit are not written into the file —
    callers persist source_url to recipe_metadata.json separately, and the
    GitHub Pages template renders attribution from there. Kept as params
    since callers already have them at the call site. See recipe_md.py for
    the canonical builder every intake path shares.
    """
    from recipe_md import build_recipe_md, recipe_filename
    filename = recipe_filename(title)
    path = RECIPES_DIR / filename
    content = build_recipe_md(
        title=title,
        ingredients=recipe_data.get("ingredients", []),
        instructions=recipe_data.get("instructions", []),
        condiments=condiments,
        swaps=swaps,
    )
    path.write_text(content, encoding="utf-8")
    return path


def _activate_idea_in_metadata(name: str, filename: str, recipe_data: dict,
                                source_url: str) -> bool:
    """Set recipe status to 'active' in metadata. Returns True on success."""
    recipes = _load_metadata()
    key = _find_recipe_key(name, recipes)
    if not key:
        return False
    recipes[key].update({
        "status": "active",
        "filename": filename,
        "time": recipe_data.get("time", recipes[key].get("time", "")),
        "cuisine": resolve_cuisine(recipe_data, default="") or resolve_cuisine(recipes[key], default=""),
    })
    _save_metadata(recipes)
    return True


def _try_auto_activate(name: str, recipes: dict) -> bool:
    """
    Attempt to fetch and activate an idea recipe from its source_url.
    Returns True if successful, False if fetch failed or no URL.
    """
    key = _find_recipe_key(name, recipes)
    if not key:
        return False
    entry = recipes[key]
    source_url = entry.get("source_url", "")
    if not source_url:
        return False

    recipe_data = _fetch_recipe_data(source_url)
    if not recipe_data:
        return False

    title = recipe_data.get("title") or name
    source_name = entry.get("source", source_url)
    md_path = _write_recipe_md(title, recipe_data, source_url, source_name,
                               swaps=entry.get("healthy_swaps"))
    activated = _activate_idea_in_metadata(name, md_path.name, recipe_data, source_url)
    if activated:
        _publish([md_path.name])
    return activated


# ---------------------------------------------------------------------------
# Plan JSON generation
# ---------------------------------------------------------------------------

_add_day_before_reminders = add_day_before_reminders


def _build_plan_json(selected: dict, week_start: date, schedule_notes: list) -> dict:
    """Build mealplan dict. week_start is Monday; Sunday is week_start - 1."""
    import anthropic as _anthropic

    recipes = _load_metadata()
    day_to_date = _day_date_map(week_start)
    week_sunday = week_start - timedelta(days=1)
    week_saturday = week_start + timedelta(days=5)

    meals_info = []
    for day in DAYS_ORDER:
        if day not in selected:
            continue
        names = [re.sub(r'\s*\[[^\]]+\]', '', n).strip() for n in _day_meals(selected[day])]
        dt = day_to_date.get(day)
        date_iso = dt.isoformat() if dt else ""

        # Eating-out / placeholder, or a night the user decided that isn't a
        # collection recipe ("rotisserie lamb") -- no health, time or link
        if len(names) == 1 and (
            any(kw in names[0].lower() for kw in _SKIP_FEEDBACK_KEYWORDS)
            or not _find_recipe_key(names[0], recipes)
        ):
            lower = names[0].lower()
            is_out = "leftover" not in lower and any(kw in lower for kw in _SKIP_FEEDBACK_KEYWORDS)
            meals_info.append({
                "day": day, "date": date_iso, "title": names[0],
                "health": "", "time": "", "url": "", "urls": [],
                "reminder": "Going out to eat — no dinner to cook" if is_out else "",
            })
            continue

        per_recipe = []
        for name in names:
            key = _find_recipe_key(name, recipes)
            meta = recipes.get(key, {}) if key else {}
            canonical = key if key else name  # use metadata title so plan lookups always match
            per_recipe.append({
                "title": canonical,
                "health": meta.get("health", "Moderate"),
                "time": meta.get("time", "?"),
                "url": _recipe_url(canonical, meta),
                "side_salad": bool(meta.get("needs_veg_side")),
            })

        combined_title = " + ".join(r["title"] for r in per_recipe)
        combined_health = _combined_health([r["health"] for r in per_recipe])
        combined_time = " + ".join(r["time"] for r in per_recipe) if len(per_recipe) > 1 else per_recipe[0]["time"]
        urls = [r["url"] for r in per_recipe if r["url"]]
        meals_info.append({
            "day": day, "date": date_iso, "title": combined_title,
            "health": combined_health, "time": combined_time,
            "url": urls[0] if urls else "", "urls": urls, "reminder": "",
            **({"side_salad": True} if any(r["side_salad"] for r in per_recipe) else {}),
            **({"paired_recipes": per_recipe} if len(per_recipe) > 1 else {}),
        })

    health_counts: dict = {}
    for m in meals_info:
        h = m["health"]
        if h:  # skip eating-out/placeholder days
            health_counts[h] = health_counts.get(h, 0) + 1

    week_start_display = week_sunday.strftime("%B %d")
    week_end_display = week_saturday.strftime("%B %d, %Y")
    schedule_context = "\n".join(schedule_notes) if schedule_notes else "No special schedule notes."
    meal_lines = "\n".join(
        f"{m['day']} {m['date']}: {m['title']} ({m['health']}, {m['time']})"
        + (" -- serve with a side salad" if m.get("side_salad") else "")
        for m in meals_info
        if m["health"]  # skip eating-out/placeholder days
    )

    reminder_prompt = (
        f"Generate the REMINDERS section for this weekly meal plan.\n\n"
        f"Week: {week_start_display} - {week_end_display}\n"
        f"Schedule notes: {schedule_context}\n\n"
        f"Meals:\n{meal_lines}\n\n"
        "Format: One line per day that has a meal, like:\n"
        "- MON: one-line timing/prep note\n\n"
        "Rules:\n"
        "- Only include days that have meals\n"
        "- Include suggested start times for weeknight meals over 30 min\n"
        "- Note schedule constraints from the schedule notes\n"
        "- Note special prep (marinating, chilling, slow cooker setup)\n"
        "- If a meal says to serve with a side salad, say so in that day's line\n"
        "- One line per day — these populate calendar events\n\n"
        "Return ONLY the reminder lines, no header."
    )

    try:
        client = _anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=500,
            messages=[{"role": "user", "content": reminder_prompt}],
        )
        reminders_text = response.content[0].text.strip()
    except Exception:
        reminders_text = "\n".join(f"- {m['day'].upper()}: {m['title']}" for m in meals_info)

    day_reminders: dict = {}
    for line in reminders_text.splitlines():
        rm = re.match(r"^-\s+(Sun|Mon|Tue|Wed|Thu|Fri|Sat)[^:]*:\s*(.+)", line, re.IGNORECASE)
        if rm:
            day_reminders[rm.group(1)[:3].title()] = rm.group(2).strip()
    for m in meals_info:
        if not m["reminder"]:  # eating-out days already have reminder set
            m["reminder"] = day_reminders.get(m["day"], "")
    _add_day_before_reminders(meals_info, recipes)

    return {
        "week_start": week_sunday.isoformat(),
        "week_end": week_saturday.isoformat(),
        "generated_date": date.today().isoformat(),
        "balance": health_counts,
        "meals": meals_info,
    }


def _plan_ready_text() -> str:
    """Finalized-plan SMS: "Plan ready!" plus the Review UI site link."""
    site = _CONFIG.get("review_ui_base_url", "").rstrip("/")
    return f"Plan ready! {site}" if site else "Plan ready!"


def _plan_summary_text(data: dict) -> str:
    """Plain-text plan summary for SMS notification."""
    sun = date.fromisoformat(data["week_start"])
    sat = date.fromisoformat(data["week_end"])
    lines = [f"WEEKLY MEAL PLAN: {sun.strftime('%B %d')} - {sat.strftime('%B %d, %Y')}", ""]
    for m in data.get("meals", []):
        d = date.fromisoformat(m["date"])
        lines.append(f"{m['day']} {d.month}/{d.day}  {m['title']} [{m['health']}] | {m['time']}")
    balance = data.get("balance", {})
    lines.append("")
    lines.append("BALANCE: " + ", ".join(f"{v} {k}" for k, v in sorted(balance.items())))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Shopping CSV generation
# ---------------------------------------------------------------------------


_canonical_ing = canonical_ing


_display_ing = display_ing


def _condiment_ingredients(name: str) -> list[dict]:
    """Return the structured ingredients list for a named condiment, or [] if not found."""
    try:
        data = json.loads(CONDIMENTS_PATH.read_text())
        return data.get(name, {}).get("ingredients", [])
    except Exception:
        return []


def _build_shopping_csv(selected: dict, week_start: date) -> str:
    """Shopping CSV for a week's selections -- see plan_utils.build_shopping_csv,
    shared with meal_swap.py so post-finalize swaps rebuild it the same way."""
    return build_shopping_csv(selected, week_start, _load_metadata(),
                              condiment_ingredients=_condiment_ingredients,
                              lunch_state_file=LUNCH_STATE_FILE,
                              garden_herbs=_GARDEN_HERBS)


# ---------------------------------------------------------------------------
# Keanu outbox
# ---------------------------------------------------------------------------

def _record_test_send(entry: dict) -> None:
    """Test mode: what would have been texted goes to <test dir>/outbox_log.jsonl,
    never to Keanu's outbox. Dec 14 2026: a test approve_menu texted the partner."""
    with open(_TEST_DIR / "outbox_log.jsonl", "a") as f:
        f.write(json.dumps({**entry, "at": datetime.now().isoformat()}) + "\n")


def _send_menu_partner(meals_json: list) -> subprocess.CompletedProcess:
    """Send the menu to the partner (send_menu_partner.py: Keanu's outbox + the
    pending-reply flag). Test mode records it and writes the sandbox flag only."""
    if _TEST_DIR:
        _record_test_send({"to": "partner", "menu": meals_json})
        PENDING_FILE.write_text(json.dumps({"sent_at": datetime.now().isoformat(), "test": True}))
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    cmd = [sys.executable, str(MENUBUILDER_DIR / "send_menu_partner.py"), "--meals", json.dumps(meals_json)]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=15)


def _send_outbox(handle: str, text: str) -> None:
    # One create-exclusive spool file per message — safe for concurrent writers
    # across processes and Mac accounts. Keep in sync with sms-assistant
    # tools.queue_outbox.
    if not handle:
        return
    if _TEST_DIR:
        _record_test_send({"to": handle, "text": text})
        return
    OUTBOX_DIR.mkdir(exist_ok=True)
    path = OUTBOX_DIR / f"{time.time_ns()}_{os.getpid()}.json"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"handle": handle, "text": text}))


# ---------------------------------------------------------------------------
# Core finalization logic  (shared by handle_partner_reply and finalize_plan)
# ---------------------------------------------------------------------------

def _do_finalize(activity: dict) -> dict:
    """
    Generate plan text, shopping CSV, launch apps, notify admin.
    Prep guide is no longer sent automatically — it is on-demand via get_prep_guide().
    Mutates and saves activity state to 'complete'.
    Returns the completed activity dict.

    Shopping list and WeeklyShoppingList.app are skipped when the target week
    starts more than 7 days from today (future-week planning). Call
    generate_shopping_list when ready to shop.
    """
    if _reconcile_eating_out(activity):
        _save_activity(activity)
    selected = activity.get("selected_meals", {})
    week_start = date.fromisoformat(activity["week_start"])
    schedule_notes = activity.get("schedule_notes", [])

    # Prune the menu queue now that this week's menu is built. Two different
    # rules depending on whether an entry was day-pinned:
    #   - Day-pinned ("Wed", etc.) entries are always cleared, whether or not
    #     the pin actually landed a recipe in the plan. The pin was a request
    #     for THIS week's Wednesday specifically -- once the week is built,
    #     that reference is stale (next week's Wednesday is a different day),
    #     so there's nothing meaningful left for it to mean.
    #   - Unassigned ("day": "") entries are the general backlog/wishlist, not
    #     tied to a particular week -- only removed once a recipe actually
    #     lands in a finalized plan ("once pulled into a weekly menu they
    #     should be removed from the queue"). One that was placed by
    #     queue-priority but then swapped away before finalize never reaches
    #     here, so it correctly stays queued for a future week.
    plan_titles = set(_planned(selected))
    queue = _load_menu_queue()
    remaining_queue = [
        q for q in queue
        if not q.get("day", "") and q.get("title", "") not in plan_titles
    ]
    if len(remaining_queue) != len(queue):
        _save_menu_queue(remaining_queue)

    # Defer shopping for plans built more than 7 days in advance
    days_until_week = (week_start - date.today()).days
    defer_shopping = days_until_week > 7

    # Generate plan JSON
    plan_data = _build_plan_json(selected, week_start, schedule_notes)

    # Write plan file — redirect to test_output when in test mode
    output_dir = (_TEST_DIR / "weeklyplan") if _TEST_DIR else WEEKLYPLAN_DIR
    plan_path = output_dir / f"mealplan_{week_start.isoformat()}.json"
    shopping_path = output_dir / f"shopping_{week_start.isoformat()}.csv"
    output_dir.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(plan_data, indent=2, ensure_ascii=False))
    if not _TEST_DIR:
        _chmod_shared(plan_path)

    if not defer_shopping:
        shopping_path.write_text(_build_shopping_csv(selected, week_start))
        if not _TEST_DIR:
            _chmod_shared(shopping_path)
            request_gui_launch(["WeeklyShoppingList.app"])

    # In test mode skip app launches; log summary to stderr instead
    if _TEST_DIR:
        summary = _plan_summary_text(plan_data)
        print(f"[TEST MODE] Plan written to {plan_path}\n{summary}", file=sys.stderr)
    else:
        # Always launch calendar app — future events are still useful to see
        request_gui_launch(["WeeklyMealCalendar.app"])

    # Finalized: one text to everyone with just the site link — the site
    # already lists the week's plan, so no per-recipe links or day list.
    # Test mode: _send_outbox records to the sandbox's outbox_log.jsonl.
    for handle in dict.fromkeys(h for h in (ADMIN_HANDLE, PARTNER_HANDLE) if h):
        _send_outbox(handle, _plan_ready_text())

    # Clear the pending approval file (the sandbox's own in test mode)
    if PENDING_FILE.exists():
        PENDING_FILE.unlink()

    activity["state"] = "complete"
    activity["plan_path"] = str(plan_path)
    activity["shopping_deferred"] = defer_shopping
    if not defer_shopping:
        activity["shopping_path"] = str(shopping_path)
    _save_activity(activity)
    return activity


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("menubuilder")

SIGNOFF_STATE = "awaiting_partner_signoff"


@mcp.tool()
def get_workflow_state() -> dict:
    """
    Return the current menu workflow activity state.

    Returns the full activity dict, or {"state": "idle"} if no active workflow.

    State values:
      idle                    — no active workflow
      awaiting_meal_logging   — last week meals loaded; record ratings or call done
      awaiting_suggestions    — feedback logged; call get_meal_suggestions
      awaiting_meal_approval  — meals proposed; review + swap or approve_menu
      awaiting_partner_signoff — sent to the partner; waiting for her reply
      awaiting_idea_activation — ideas on menu need content before finalizing
      complete                — plan written, apps launched, prep guide sent

    Also includes 'server_started_at' and, if the source file on disk has
    changed since this process started, 'stale_code_warning' — this process
    is a long-lived subprocess and won't pick up code edits until restarted
    (run restart_mcp.sh, or kill the menu_server.py process for this session).
    """
    result = _load_activity()
    result["server_started_at"] = _SERVER_STARTED_AT
    try:
        current_mtime = os.path.getmtime(__file__)
        if current_mtime != _SERVER_FILE_MTIME_AT_START:
            result["stale_code_warning"] = (
                "menu_server.py changed on disk since this process started — "
                "this session is running OLD code. Run restart_mcp.sh (or kill "
                "the menu_server.py process for this session) to pick up the fix."
            )
    except OSError:
        pass
    return result


@mcp.tool()
def cancel_workflow() -> dict:
    """
    Cancel the in-progress menu workflow and reset to idle.

    Use when the admin wants to abandon a build started by mistake, or when
    a plan was already put together through another channel (e.g. the
    MenuBuilder CLI directly) and the SMS-triggered workflow needs to stand
    down. Idempotent — safe to call even when already idle.

    Returns {"ok": True, "state": "idle"}.
    """
    _save_activity({"state": "idle"})
    return {"ok": True, "state": "idle"}


QUEUE_DAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")  # same as recipe_review_server


@mcp.tool()
def add_to_menu_queue(title: str, day: str = "") -> dict:
    """
    Add a recipe to the menu queue (menu_queue.json) -- the "prioritize for next
    week" list the Review UI manages. Same entry format as the Review UI:
    {"title", "added_date", "day"}.

    Args:
        title: recipe title; must match a collection recipe exactly (case and
               punctuation aside). No fuzzy matching -- on a miss, confirm one of
               the returned candidates with the person and call again with it.
        day:   "" (any day) or one of Sun Mon Tue Wed Thu Fri Sat.

    Returns:
        {"status": "added", "title", "day", "queue": [titles in order]}
        {"status": "already_queued", "title", "day", "queue"} -- day updated if a
            new one was given, otherwise the existing day is kept
        {"error": "not_found", "title", "candidates": [titles]}
        {"error": "not_active", "title", "recipe_status"}
        {"error": "invalid_day", "day", "allowed": [...]}
    """
    raw_day = (day or "").strip()
    day = ""
    if raw_day:
        full = {d: n for d, n in zip(QUEUE_DAYS, ("sunday", "monday", "tuesday", "wednesday",
                                                  "thursday", "friday", "saturday"))}
        day = next((d for d, n in full.items() if raw_day.lower() in (d.lower(), n)), "")
        if not day:
            return {"error": "invalid_day", "day": raw_day, "allowed": list(QUEUE_DAYS) + [""]}

    recipes = _load_metadata()
    key = _find_recipe_key(title or "", recipes)
    if not key:
        return {"error": "not_found", "title": title,
                "candidates": name_candidates(title or "", recipes)}
    status = recipes[key].get("status", "active")
    if status != "active":
        return {"error": "not_active", "title": key, "recipe_status": status}

    queue = _load_menu_queue()
    entry = next((q for q in queue if q.get("title") == key), None)
    if entry is not None:
        if day:
            entry["day"] = day
            _save_menu_queue(queue)
        return {"status": "already_queued", "title": key, "day": entry.get("day", ""),
                "queue": [q.get("title") for q in queue]}

    queue.append({"title": key, "added_date": date.today().isoformat(), "day": day})
    _save_menu_queue(queue)
    return {"status": "added", "title": key, "day": day,
            "queue": [q.get("title") for q in queue]}


@mcp.tool()
def start_menu_workflow(week_start: str = "", replan: bool = False) -> dict:
    """
    Initialize a new weekly menu build workflow.

    1. Drain the SMS feedback queue (process_feedback_queue.py)
    2. Parse the most recent mealplan_*.txt for last week's meals
    3. Merge any feedback from feedback_current.json onto those meals
    4. Write fresh activity state (menu_activity.json)

    Args:
        week_start: Optional ISO date (YYYY-MM-DD) of the Monday to plan for.
                    If omitted, defaults to the next upcoming Monday.
                    Use this to plan future weeks (e.g. "2026-07-13" for the week
                    starting July 13). If a non-Monday date is provided, it is
                    normalized to the Monday of that week.
        replan: Rebuild a week that already has a finalized plan file. Without
                it the call is refused -- an automated trigger restarting a
                finished week would read that week's own plan as "last week"
                and log its uncooked meals as cooked (Nov 15 2026).

    Refused (nothing written) when mealplan_<week>.json already exists and
    replan is False: {"error": ..., "already_planned": True, "week_start", "plan_path"}.

    Returns the new activity state including:
        week_start:  ISO date of the Monday (e.g. "2026-06-29")
        week_label:  Human-readable range for confirmation (e.g. "Jun 29 – Jul 5, 2026")
        last_week_meals: meals from the previous plan with any SMS feedback merged in

    State after call: awaiting_meal_logging
    """
    if week_start:
        try:
            ws = date.fromisoformat(week_start)
            # Normalize to Monday of the given week
            if ws.weekday() != 0:
                ws = ws - timedelta(days=ws.weekday())
        except ValueError:
            return {"error": f"Invalid week_start date: {week_start!r}. Use YYYY-MM-DD format."}
    else:
        ws = _get_week_start()

    plan_dir = (_TEST_DIR / "weeklyplan") if _TEST_DIR else WEEKLYPLAN_DIR
    existing_plan = plan_dir / f"mealplan_{ws.isoformat()}.json"
    if existing_plan.exists() and not replan:
        return {
            "error": f"The week of {ws.isoformat()} is already planned. Pass replan=True to rebuild it.",
            "already_planned": True,
            "week_start": ws.isoformat(),
            "plan_path": str(existing_plan),
        }

    cmd = [sys.executable, str(MENUBUILDER_DIR / "process_feedback_queue.py")]
    if not _TEST_DIR:  # it drains the real SMS feedback queue
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        except Exception:
            pass

    meals = _merge_feedback(_parse_last_plan())

    # Snapshot feedback_current.json as it stood at workflow start, so log_meal_feedback("done")
    # can clear only these entries later rather than blindly wiping the file -- anything appended
    # in between (hourly feedbacksync job, a live SMS message) survives into the next cycle.
    try:
        feedback_snapshot = (
            json.loads(FEEDBACK_CURRENT_FILE.read_text()).get("entries", [])
            if FEEDBACK_CURRENT_FILE.exists() else []
        )
    except Exception:
        feedback_snapshot = []

    # Cross-reference recipe_metadata: add times_cooked and skip feedback for recently logged meals
    try:
        if METADATA_PATH.exists():
            meta = json.loads(METADATA_PATH.read_text())
            recipes = meta.get("recipes", meta) if isinstance(meta, dict) else meta
            cutoff = (date.today() - timedelta(days=10)).isoformat()
            for meal in meals:
                rkey = _find_recipe_key(meal["name"], recipes)
                if rkey:
                    meal["times_cooked"] = recipes[rkey].get("times_cooked", 0)
                    # Recency check must fire regardless of whether feedback text also
                    # arrived (e.g. via SMS) -- otherwise a meal already logged directly
                    # (outside this workflow) gets double-counted the moment any feedback
                    # text is merged in for it.
                    if recipes[rkey].get("last_cooked_date", "") >= cutoff:
                        meal["already_logged"] = True
                        if not meal.get("sms_feedback"):
                            meal["sms_feedback"] = "already logged"
    except Exception:
        pass

    week_sunday = ws - timedelta(days=1)
    week_saturday = ws + timedelta(days=5)
    week_label = f"{week_sunday.strftime('%b %-d')} – {week_saturday.strftime('%b %-d, %Y')}"

    activity = {
        "state": "awaiting_meal_logging",
        "initiated_at": datetime.now().isoformat(),
        "week_start": ws.isoformat(),
        "week_label": week_label,
        "last_week_meals": meals,
        "feedback_snapshot": feedback_snapshot,
        "schedule_notes": [],
        "cuisine_direction": None,
        "selected_meals": {},
        "chosen_days": {},
        "ideas_on_menu": [],
        "quick_days": [],
    }
    _save_activity(activity)
    return activity


@mcp.tool()
def log_meal_feedback(feedback: str) -> dict:
    """
    Record feedback for last week's meals.

    Call with natural language feedback for each meal, then call with "done" to
    finalize. Feedback text is matched to the closest meal by keyword.

    When feedback == "done":
    - Processes each meal by rule:
        - sms_feedback starts with "not_cooked" / contains "not cooked" / "did(n't) make" / "did(n't) cook"
          → skipped; not logged
        - sms_feedback starts with "disliked"
          → logged as cooked (it was made), added to disliked_meals for tombstone discussion
        - times_cooked == 0 (first cook)
          → logged as cooked, added to first_cook_meals for keep-it discussion
        - all other meals → auto-logged silently
    - Clears feedback_current.json
    - Advances state to awaiting_suggestions
    - Returns first_cook_meals, disliked_meals, not_cooked_meals for caller to action

    Args:
        feedback: Natural language feedback (e.g. "Monday was great, Thursday needed
                  more seasoning") or "done" to finalize.

    Returns the updated activity state.
    """
    activity = _load_activity()
    if activity.get("state") == "idle":
        return {"error": "No active workflow. Call start_menu_workflow first."}

    meals = activity.get("last_week_meals", [])

    if feedback.strip().lower() == "done":
        recipes = _load_metadata()
        today_str = date.today().isoformat()

        first_cook_meals = []   # times_cooked == 0; caller should ask keep-it question
        disliked_meals = []     # sentiment was disliked; caller should discuss tombstone
        not_cooked_meals = []   # explicitly skipped; do not log
        logged_count = 0
        all_deductions = []     # inventory protein deductions

        for meal in meals:
            key = _find_recipe_key(meal["name"], recipes)
            if not key:
                continue

            fb = (meal.get("sms_feedback") or "").lower()
            is_not_cooked = _is_not_cooked(fb)
            # Recency-based flag set in start_menu_workflow -- fires independently of
            # whether feedback text also came in, so a meal already logged outside this
            # workflow (e.g. logged directly mid-week) never gets double-counted here.
            is_already_logged = fb == "already logged" or meal.get("already_logged")
            is_disliked = fb.startswith("disliked")

            if is_not_cooked or is_already_logged:
                if is_not_cooked:
                    not_cooked_meals.append(meal["name"])
                    # Cooldown so it doesn't just resurface next week with no
                    # signal that it was planned and skipped -- see
                    # DECLINE_COOLDOWN_WEEKS in candidate_scoring.py.
                    recipes[key]["last_declined_date"] = meal.get("date") or today_str
                continue  # don't log

            if is_disliked:
                disliked_meals.append(meal["name"])
                # still log as cooked — it was made, just didn't land

            was_first_cook = recipes[key].get("times_cooked", 0) == 0
            recipes[key]["times_cooked"] = recipes[key].get("times_cooked", 0) + 1
            recipes[key]["last_cooked_date"] = meal.get("date") or today_str
            logged_count += 1

            if was_first_cook:
                first_cook_meals.append(meal["name"])

            # Deduct what was actually cooked: swaps are always on (ground chicken, not pork)
            deductions = _deduct_inventory_protein(
                apply_swaps(recipes[key].get("ingredients", []), recipes[key].get("healthy_swaps")))
            all_deductions.extend(deductions)

        _save_metadata(recipes)

        if FEEDBACK_CURRENT_FILE.exists():
            try:
                current_entries = json.loads(FEEDBACK_CURRENT_FILE.read_text()).get("entries", [])
            except Exception:
                current_entries = []
            remaining = _subtract_entries(current_entries, activity.get("feedback_snapshot", []))
            FEEDBACK_CURRENT_FILE.write_text(json.dumps({"entries": remaining}, indent=2))
            try:
                FEEDBACK_CURRENT_FILE.chmod(0o666)
            except Exception:
                pass

        activity["state"] = "awaiting_suggestions"
        activity["first_cook_meals"] = first_cook_meals
        activity["disliked_meals"] = disliked_meals
        activity["not_cooked_meals"] = not_cooked_meals
        _save_activity(activity)
        return {
            **activity,
            "logged_count": logged_count,
            "first_cook_meals": first_cook_meals,
            "disliked_meals": disliked_meals,
            "not_cooked_meals": not_cooked_meals,
            "inventory_deductions": all_deductions,
        }

    lowered = feedback.lower()
    fb_clean = feedback.strip()
    # Route to the meal with the most name-word overlap — first-match routing
    # sent "Cherry Tomato Salad" feedback to "Grilled Chicken and Cherry
    # Tomatoes" because it appeared earlier in the week
    #
    # Words are extracted with regex (not .split()) so punctuation never
    # blocks a match -- "(Mushroom" and "Stir-Fry)" wouldn't match plain
    # "mushroom"/"stir"/"fry" otherwise -- and short-but-distinctive words
    # like "Moo"/"Gai"/"Pan" survive since only stopwords are excluded, not
    # anything <=3 chars. Candidates are narrowed to meals still missing
    # feedback first, since that's what the question was about; if nothing
    # overlaps at all, fall back to the earliest one of those rather than
    # blindly the last meal in the week (which silently misattributed
    # "Moo Goo Gai Pan: didn't make it" to Saturday's meal on 2026-08-23).
    _STOPWORDS = {"and", "the", "with", "for", "of", "in", "a"}

    def _sig_words(name: str) -> list:
        return [w for w in re.findall(r"[a-z']+", name.lower()) if len(w) > 2 and w not in _STOPWORDS]

    candidates = [m for m in meals if not m.get("sms_feedback")] or meals

    best_meal = None
    best_overlap = 0
    for meal in candidates:
        words = _sig_words(meal["name"])
        overlap = sum(1 for w in words if w in lowered)
        if overlap > best_overlap:
            best_meal, best_overlap = meal, overlap

    if best_meal is None and candidates:
        best_meal = candidates[0]

    if best_meal is not None:
        existing = best_meal.get("sms_feedback") or ""
        # The SMS agent replays tool calls across turns — drop exact repeats
        # instead of appending "Was great Was great Was great"
        if fb_clean and fb_clean not in existing:
            best_meal["sms_feedback"] = (existing + " " + fb_clean).strip()

    activity["last_week_meals"] = meals
    _save_activity(activity)
    return activity


def _one_day(day) -> Optional[str]:
    """"Tue", "tue", "Tuesday" -> "Tue"; anything else (or two days) -> None."""
    days = _days_in(str(day or ""))
    return days[0] if len(days) == 1 else None


def _resolve_requested_dishes(items: list, recipes: dict) -> tuple[list, dict, list]:
    """requested_dishes -> (unpinned recipe keys, {day: key}, not_found).
    Exact titles only (case/punctuation aside) -- never a guess."""
    unpinned, pinned, not_found, seen = [], {}, [], set()
    for item in items or []:
        if isinstance(item, str):
            item = {"recipe": item}
        title = str((item or {}).get("recipe", "")).strip()
        day_raw = str((item or {}).get("day", "") or "").strip()
        key = _find_recipe_key(title, recipes) if title else None
        meta = recipes.get(key, {}) if key else {}
        reason = None
        if not key:
            reason = "no recipe with this exact title"
        elif meta.get("status") in ("disliked", "ignored"):
            reason = f"recipe status is {meta.get('status')}"
        elif str(meta.get("meal_type", "")).strip().lower() == "lunch":
            reason = "lunch recipe, not a dinner"
        elif day_raw and not _one_day(day_raw):
            reason = f"unknown day {day_raw!r}"
        elif day_raw and _one_day(day_raw) in pinned:
            d = _one_day(day_raw)
            reason = f"{d} already has {pinned[d]} (use set_night for two on one night)"
        if reason:
            not_found.append({"recipe": title, "day": day_raw, "reason": reason})
            continue
        if key in seen:
            continue
        seen.add(key)
        if day_raw:
            pinned[_one_day(day_raw)] = key
        else:
            unpinned.append(key)
    return unpinned, pinned, not_found


@mcp.tool()
def get_meal_suggestions(cuisine_direction: str = "", constraints: str = "",
                         requested_dishes: Optional[list] = None) -> dict:
    """
    Run the candidate filter and auto-select a proposed weekly meal plan.

    Args:
        cuisine_direction: Cuisine preference (e.g. "Mediterranean", "Asian",
                           "Mexican", "Indian"). Empty = no preference. May also
                           name specific dishes (e.g. "red curry pasta one
                           night") -- the best match for each gets its own night,
                           reported in dish_placements. Use swap_meal() to move it.
        constraints: Schedule notes (e.g. "practice Monday and Wednesday, game Friday").
                     Days mentioned with activity keywords become quick-meal slots.
                     Nights the notes already decide ("Sunday: rotisserie lamb")
                     are kept as given -- see home_dish_notes.
        requested_dishes: Dishes the user asked for, as exact collection titles:
                     [{"recipe": "Korean Chicken Bulgogi", "day": "Tue"},
                      {"recipe": "Chimichurri Pork Chops", "day": ""}].
                     A day pins the dish to that night (over an eating-out
                     night or an earlier pick); no day gives it an open night.
                     Titles are matched exactly (case/punctuation aside), never
                     guessed. When given (even []), cuisine_direction is NOT
                     searched for dish names -- no model call. Requested dishes
                     are kept by later rebuilds, like swap_meal picks.

    Returns:
        {
          "candidates": top-20 eligible recipes (name/cuisine/health/minutes/meal_type),
          "selected_meals": {day: recipe_name} auto-proposed for the week,
          "quick_days": days flagged for quick meals,
          "week_start": "YYYY-MM-DD",
          "dish_placements": (if any) {day: recipe_name} for each dish the
                             direction named. Tell the user which night it's on.
          "home_dish_notes": (if any) one line per already-decided night -- the
                             recipe used with its link, or the user's own wording
                             plus collection recipes it might mean. Show these
                             to the user.
          "kept_days": (if any) {day: recipe_name} nights the user already chose
                       by name through swap_meal (carry-overs included). A
                       rebuild keeps them; named dishes go on other nights.
          "not_found": (requested_dishes only, if any) [{"recipe", "day",
                       "reason"}] entries that were not used -- no exact title,
                       disliked/ignored, lunch, unknown day, or a second dish
                       pinned to the same night. Ask the user; nothing was guessed.
          "not_placed": (if any) [recipe] requested dishes with no night left
                       that fits (e.g. a weekend-only dish and Sat/Sun are taken).
        }

    selected_meals is stored in the activity state. Use swap_meal() to adjust
    individual days, then call approve_menu() to send to the partner.

    State after call: awaiting_meal_approval
    """
    activity = _load_activity()
    if activity.get("state") == "idle":
        return {"error": "No active workflow. Call start_menu_workflow first."}

    raw_cuisine_direction = cuisine_direction  # capture before normalization mutates it

    cuisine_note = None
    if cuisine_direction:
        cuisine_direction, cuisine_note = _normalize_cuisine_direction(cuisine_direction)
        activity["cuisine_direction"] = cuisine_direction
    if constraints:
        notes = activity.get("schedule_notes", [])
        notes.append(constraints)
        activity["schedule_notes"] = notes

    quick_days = list(activity.get("quick_days", []))
    if constraints:
        quick_signals = ("game", "practice", "busy", "quick", "early", "tournament")
        for clause in _schedule_clauses(constraints):
            if any(s in clause.lower() for s in quick_signals):
                for abbrev in _days_in(clause):
                    if abbrev not in quick_days:
                        quick_days.append(abbrev)
    activity["quick_days"] = quick_days

    eating_out_days = _parse_eating_out_days(
        constraints, activity.get("schedule_notes", [])
    )
    activity["eating_out_days"] = eating_out_days

    home_dish_days = {
        d: dish for d, dish in _parse_home_dish_days(activity.get("schedule_notes", [])).items()
        if d not in eating_out_days
    }
    home_dishes, home_dish_notes = _resolve_home_dishes(home_dish_days, _load_metadata())
    activity["home_dishes"] = home_dishes
    # Nights the user already picked by name (swap_meal with a replacement, which
    # is how Keanu's carry-over lands). On Dec 6 2026 a rebuild for "chimichurri
    # pork chops plus random" put the pork chops on Mon over a carried-over meal;
    # moving Mon back then dropped the pork chops from the week.
    kept_days = {
        d: n for d, n in activity.get("chosen_days", {}).items()
        if d not in eating_out_days
    }

    candidates = _load_candidates()
    not_found, pinned = [], {}
    if requested_dishes is not None:
        named_dishes, pinned, not_found = _resolve_requested_dishes(requested_dishes, _load_metadata())
        # A pinned night beats an eating-out note for that night: it's the newer, explicit ask.
        eating_out_days = [d for d in eating_out_days if d not in pinned]
        activity["eating_out_days"] = eating_out_days
        kept_days = {d: n for d, n in kept_days.items() if d not in pinned}
    else:
        named_dishes = _resolve_named_dishes(raw_cuisine_direction, candidates)
    dish_note = None
    if requested_dishes is None and named_dishes is None and raw_cuisine_direction \
            and _text_names_specific_dish(raw_cuisine_direction):
        dish_note = (
            f"Couldn't confidently match a specific dish in '{raw_cuisine_direction}' "
            "— used cuisine/general preferences instead."
        )
    selected, queue_recipes_included = _select_meals(
        candidates,
        quick_days,
        cuisine_direction or activity.get("cuisine_direction"),
        eating_out_days=eating_out_days,
        named_dishes=named_dishes,
        home_dishes={**home_dishes, **kept_days, **pinned},
    )
    dish_placements = {d: n for d, n in selected.items()
                       if isinstance(n, str) and (n in (named_dishes or []) or pinned.get(d) == n)}
    not_placed = [n for n in (named_dishes or []) if n not in dish_placements.values()]
    if requested_dishes is not None:
        # Explicit asks survive later rebuilds, like swap_meal picks
        activity["chosen_days"] = {**activity.get("chosen_days", {}), **dish_placements}
    activity["selected_meals"] = selected
    activity["state"] = "awaiting_meal_approval"
    _save_activity(activity)

    all_recipes = _load_metadata()
    clean_candidates = [
        {
            "name": c["name"],
            "url": _url_for_name(c["name"], all_recipes),
            "cuisine": c["cuisine"],
            "health": c["health"],
            "minutes": c["minutes"],
            "time_str": c["time_str"],
            "meal_type": c["meal_type"],
            "is_quick": c["is_quick"],
            "last_cooked": c["last_cooked"],
            "weeknight_effort": c["weeknight_effort"],
        }
        for c in candidates[:20]
    ]

    result = {
        "candidates": clean_candidates,
        "selected_meals": selected,
        "selected_meal_urls": _selected_meal_urls(selected, all_recipes),
        "quick_days": quick_days,
        "week_start": activity["week_start"],
    }
    if cuisine_note:
        result["cuisine_direction_note"] = cuisine_note
    if dish_note:
        result["dish_direction_note"] = dish_note
    if dish_placements:
        result["dish_placements"] = dish_placements
    if home_dish_notes:
        result["home_dish_notes"] = home_dish_notes
    if kept_days:
        result["kept_days"] = kept_days
    if not_found:
        result["not_found"] = not_found
    if not_placed:
        result["not_placed"] = not_placed
    if queue_recipes_included:
        result["queue_recipes_included"] = queue_recipes_included
    return result


@mcp.tool()
def advance_to_meal_approval(
    selected_meals: dict,
    quick_days: list = [],
    schedule_notes: list = [],
    cuisine_direction: str = "",
) -> dict:
    """
    Advance the workflow to awaiting_meal_approval using meals selected locally
    by the SMS workflow (bypassing the bridge's get_meal_suggestions step).

    Called by the sms-assistant after _handle_cuisine() selects meals locally.
    Writes selected_meals and supporting fields into menu_activity.json so the
    bridge phase (approve_menu, swap_meal, etc.) can operate normally.

    Args:
        selected_meals:    Dict mapping day abbreviations to recipe names,
                           e.g. {"Sun": "Roast Chicken", "Mon": "Bulgogi", ...}
        quick_days:        Day abbreviations flagged as quick-cook nights.
        schedule_notes:    Schedule notes collected during the local phase.
        cuisine_direction: Cuisine preference the user expressed.

    Returns:
        {
          "state": "awaiting_meal_approval",
          "selected_meals": {"Sun": "...", ...},
          "week_start": "YYYY-MM-DD"
        }

    State after call: awaiting_meal_approval
    """
    activity = _load_activity()
    if activity.get("state") == "idle":
        return {"error": "No active workflow. Call start_menu_workflow first."}

    activity["selected_meals"] = selected_meals
    activity["quick_days"] = quick_days or []
    if schedule_notes:
        activity["schedule_notes"] = schedule_notes
    cuisine_note = None
    if cuisine_direction:
        cuisine_direction, cuisine_note = _normalize_cuisine_direction(cuisine_direction)
        activity["cuisine_direction"] = cuisine_direction
    activity["state"] = "awaiting_meal_approval"
    _save_activity(activity)

    result = {
        "state": "awaiting_meal_approval",
        "selected_meals": selected_meals,
        "selected_meal_urls": _selected_meal_urls(selected_meals, _load_metadata()),
        "week_start": activity.get("week_start", ""),
    }
    if cuisine_note:
        result["cuisine_direction_note"] = cuisine_note
    return result


@mcp.tool()
def swap_meal(day: str, reason: str, replacement: str = "", cuisine_direction: str = "",
              confirmed: bool = False) -> dict:
    """
    Replace the planned meal for a given day (pre-signoff).

    Args:
        day: Day abbreviation (Mon, Tue, Wed, Thu, Fri, Sat, Sun).
        reason: Natural language reason (e.g. "we've had too much chicken"). Also
                resolves specific named dishes/cuts (e.g. "pork belly"), not just
                protein family.
        replacement: Optional explicit recipe name. If empty, auto-picks from candidates.
        cuisine_direction: Optional cuisine preference to override activity state (e.g. "Asian", "Indian").
        confirmed: A recipe name the user typed (in replacement, or "swap to X" in
                reason) first returns status="needs_confirmation" with the matching
                recipe(s) and links. Ask the user, then call again with the exact
                recipe name and confirmed=True.

    Auto-pick logic: excludes already-selected recipes, prefers cuisine_direction
    match, prefers same meal_type (weekend/weeknight) as the displaced day.

    Returns:
        {
          "selected_meals": updated {day: recipe} dict,
          "swapped_day": "Thu",
          "new_recipe": "New Recipe Name",
          "outgoing_recipe": "Old Recipe Name"
        }

    State: stays awaiting_meal_approval
    """
    activity = _load_activity()
    if activity.get("state") == "idle":
        return {"error": "No active workflow. Call start_menu_workflow first."}
    # Only selected_meals changes here -- once the plan is finalized, the plan
    # file, shopping CSV and calendar are what people use, and this would report
    # success while leaving them stale (Oct 27 2026).
    if activity.get("state") == "complete":
        return {"error": "plan_finalized",
                "message": "This week's plan is already finalized. Use the post-finalize "
                           "swap (meal_swap.execute_swap, or reorder_days to switch two "
                           "planned days) so the plan, shopping list and calendar update."}

    selected = dict(activity.get("selected_meals", {}))
    outgoing = selected.get(day)
    outgoing_names = _day_meals(outgoing)  # a night can hold two recipes (set_night add)
    outgoing_label = " + ".join(outgoing_names) or None
    filter_notes = []

    # A "clear this day" request (no replacement wanted) previously fell through
    # to the auto-pick candidate logic below, which always hands back some filler
    # recipe — there was no way to actually blank a day. Detect that intent here
    # and write the existing "Going Out to Eat" placeholder instead, mirroring
    # the pattern already used for the partner's eating-out replies (see
    # _parse_eating_out_days / classify_partner_reply's "eating_out" intent).
    _CLEAR_DAY_SIGNALS = (
        "don't need a meal", "no meal needed", "skip this day", "skip it",
        "leave it blank", "leave blank", "nothing planned", "take out",
        "remove it", "don't worry about", "going out", "eating out",
        "out to eat", "out to dinner", "eat out", "ordering out",
        "order takeout", "getting takeout", "no dinner",
    )
    if not replacement and any(sig in reason.lower() for sig in _CLEAR_DAY_SIGNALS):
        selected[day] = "Going Out to Eat"
        activity["selected_meals"] = selected
        eating_out_days = set(activity.get("eating_out_days", []))
        eating_out_days.add(day)
        activity["eating_out_days"] = sorted(eating_out_days)
        activity["eating_out_overrides"] = [d for d in activity.get("eating_out_overrides", []) if d != day]
        activity.get("chosen_days", {}).pop(day, None)
        _save_activity(activity)
        return {
            "selected_meals": selected,
            "swapped_day": day,
            "new_recipe": "Going Out to Eat",
            "outgoing_recipe": outgoing,
        }

    all_recipes = _load_metadata()

    if replacement:
        key = _find_recipe_key(replacement, all_recipes)
        if not (confirmed and key):
            ask = _confirm_recipe(replacement, all_recipes, day=day, outgoing_recipe=outgoing_label)
            if ask:
                return ask
            return {"error": f"Recipe '{replacement}' not found. Please check the name and try again. "
                             "If you have the recipe's URL, call process_recipe_url(url, day) -- it adds "
                             "the recipe and swaps it in."}
        # Store the collection's own name, not whatever the caller typed.
        replacement = key
    user_picked = bool(replacement)  # named by the user, not an auto-pick

    if not replacement:
        # Reason names a specific recipe (e.g. "swap to Pasta e Ceci") -- confirm it too
        name_m = re.search(r'\bto\s+(.{4,})', reason.lower())
        if name_m:
            parsed_name = name_m.group(1).strip().rstrip(" .,")
            ask = _confirm_recipe(parsed_name, all_recipes, day=day, outgoing_recipe=outgoing_label)
            if ask:
                return ask

    if not replacement:
        # Exclude every recipe already in the plan (including outgoing — we want something different)
        currently_selected = set(_planned(selected))
        candidates = _load_candidates()
        eligible = [c for c in candidates if c["name"] not in currently_selected]

        reason_lower = reason.lower()

        # Inject idea recipes — prepend if reason signals "new" or "idea", else append
        want_idea = any(kw in reason_lower for kw in ("idea", "new", "something different", "haven't tried", "never had"))
        idea_candidates = [
            {"name": name,
             "cuisine": resolve_cuisine(r),
             "health": resolve_health(r),
             "protein": cs.recipe_protein(name, r),
             "minutes": _parse_minutes(r.get("time", "")),
             "time_str": r.get("time", ""),
             "meal_type": r.get("meal_type", "Weeknight"),
             "is_idea": True,
             "med_inspired": r.get("med_inspired") is True,
             "ingredients": r.get("ingredients", [])}
            for name, r in all_recipes.items()
            if r.get("status") not in ("disliked", "ignored")
            and r.get("times_cooked", 0) == 0
            and name not in currently_selected
            and not any(h in name.lower() for h in HIATUS_PROTEINS)
            and str(r.get("meal_type", "")).strip().lower() != "lunch"
        ]
        # Shuffle before use — idea candidates are all ties (times_cooked 0),
        # so without this "something new" always deterministically returns
        # whatever's first in metadata file order instead of a random pick.
        # Same fix as _claude_swap's identical idea_candidates construction.
        random.shuffle(idea_candidates)
        eligible = (idea_candidates + eligible) if want_idea else (eligible + idea_candidates)

        # Weekend-only dishes (multi-hour, high-effort) never belong on a weekday,
        # regardless of how the rest of the filtering pipeline narrows things down.
        if day not in ("Sat", "Sun"):
            weekday_safe = [c for c in eligible if str(c.get("meal_type", "")).strip().lower() != "weekend"]
            if weekday_safe:
                eligible = weekday_safe

        if not eligible:
            return {"error": f"No eligible replacement candidates found for {day}."}

        filter_notes = []  # collects messages about unmet filters for the caller

        # 0. "New recipe" keeps only untried recipes. Putting them first wasn't
        # enough: the final pick is random within the top inventory tier, so
        # "prefer ideas" handed back Burrito Bowls (cooked 3x) on Nov 22 2026.
        if want_idea:
            untried = [c for c in eligible if all_recipes.get(c["name"], {}).get("times_cooked", 0) == 0]
            if untried:
                eligible = untried
            else:
                filter_notes.append("No untried recipes fit this day — picked best alternative")

        # 1. Protein/method filter from reason (highest priority — "grilled fish Monday").
        # A negation cue ("too much shrimp", "sick of shrimp") flips this from a
        # request FOR that protein to a request to EXCLUDE it — without this check,
        # "too much shrimp" still contains "shrimp" and the old code filtered the
        # candidate pool down to shrimp-only, guaranteeing another shrimp dish back.
        reason_match = next(((kw, label) for kw, label in _REASON_PROTEIN_MAP if kw in reason_lower), None)
        reason_protein = reason_match[1] if reason_match else None
        is_negated = _reason_negates_protein(reason_lower, reason_match[0]) if reason_match else False
        if reason_protein and is_negated:
            protein_filtered = [c for c in eligible if not _in_reason_group(c, reason_protein, all_recipes)]
            if protein_filtered:
                eligible = protein_filtered
        elif reason_protein:
            protein_filtered = [c for c in eligible if _in_reason_group(c, reason_protein, all_recipes)]
            if protein_filtered:
                eligible = protein_filtered
            else:
                filter_notes.append(f"No {reason_protein.lower()} recipes available in the pool right now")

        # 1b. Specific dish/cut match via Sonnet — narrows further than the coarse
        # protein-bucket filter above can (e.g. "pork belly" vs. any pork dish),
        # and covers cuts/dishes the bucket map doesn't know at all (e.g. "ribs").
        # Runs before the protein-diversity heuristic below so a specifically
        # named dish always wins over the soft "don't repeat this protein"
        # preference — same precedence as an explicit protein request in step 1.
        # Only called when `reason` names something beyond a generic complaint,
        # to avoid a network call on every swap.
        dish_matched = False
        if _text_names_specific_dish(reason):
            dish_matches = _match_named_dishes(reason, [c["name"] for c in eligible][:120])
            if dish_matches:
                match_rank = {n.lower(): i for i, n in enumerate(dish_matches)}
                dish_filtered = [c for c in eligible if c["name"].lower() in match_rank]
                if dish_filtered:
                    dish_filtered.sort(key=lambda c: match_rank[c["name"].lower()])
                    eligible = dish_filtered
                    dish_matched = True
            else:
                filter_notes.append(
                    f"Couldn't find a specific match for \"{reason}\" — picked best alternative"
                )

        # 1b2. One cheat night a week (Dec 19 2026): if another night already
        # holds it, the replacement must be Mediterranean-inspired -- unless the
        # reason asks for the cheat ("cheat", "treat", "something fun") or names
        # a specific dish (step 1b), which wins like a queued dish does.
        wants_cheat = any(kw in reason_lower for kw in _CHEAT_REASON_WORDS)
        other_cheats = sum(
            1 for d, v in selected.items() if d != day
            for n in _day_meals(v)
            if (k := _find_recipe_key(n, all_recipes)) and all_recipes[k].get("med_inspired") is not True
        )
        if dish_matched:
            pass
        elif not wants_cheat and other_cheats >= _CHEAT_NIGHTS_PER_WEEK:
            healthy = [c for c in eligible if c.get("med_inspired")]
            if healthy:
                eligible = healthy
        elif wants_cheat:
            cheats = [c for c in eligible if not c.get("med_inspired")]
            if cheats:
                eligible = cheats

        # 1c. Protein diversity — deprioritise proteins already used elsewhere this
        # week by default (not just when the reason names them), so a plain "swap
        # Thu, want something simple" doesn't hand back a protein that's already on
        # 2+ other days. A reason-requested protein (step 1) or a specifically
        # named dish (step 1b above) always overrides this.
        if not reason_protein and not dish_matched:
            other_proteins = [
                _get_protein(name, all_recipes) for d, v in selected.items() if d != day
                for name in _day_meals(v)
            ]
            overused = {p for p in other_proteins if other_proteins.count(p) >= 2 and p != "Other"}
            if overused:
                diverse = [c for c in eligible if c["protein"] not in overused]
                if diverse:
                    eligible = diverse

        # 2. Cuisine filter from reason (tight), else fall back to cuisine_direction
        reason_cuisine = next((c for c in KNOWN_CUISINES | KNOWN_FAMILIES if c in reason_lower), None)
        if reason_cuisine:
            cuisine_filtered = [c for c in eligible if _direction_matches_cuisine(c.get("cuisine", ""), reason_cuisine)]
            if cuisine_filtered:
                eligible = cuisine_filtered
            else:
                filter_notes.append(f"No {reason_cuisine.title()} recipes available — picked best alternative")
        else:
            cuisine_dir = cuisine_direction or activity.get("cuisine_direction", "")
            if cuisine_dir and cuisine_dir.lower() not in ("what we've got", ""):
                c_lower = cuisine_dir.lower()
                cuisine_match = [c for c in eligible if _direction_matches_cuisine(c.get("cuisine", ""), c_lower)]
                if cuisine_match:
                    eligible = cuisine_match + [c for c in eligible if c not in cuisine_match]

        # 3. Effort filter from reason ("low effort", "easy", "simple")
        effort_signals = ("low effort", "easy", "simple", "not too hard", "quick and easy")
        if any(s in reason_lower for s in effort_signals):
            effort_filtered = [c for c in eligible if c.get("weeknight_effort") in ("low", "medium")]
            if effort_filtered:
                eligible = effort_filtered
            else:
                filter_notes.append("No low/medium effort recipes available — picked best alternative")

        # 4. Category diversity — deprioritise overrepresented categories (e.g. pasta ≥ 2)
        tallies = _plan_tallies({k: v for k, v in selected.items() if k != day}, all_recipes)
        cat_counts = tallies["category"]
        overloaded_cats = {cat for cat, cnt in cat_counts.items() if cnt >= 2}
        if overloaded_cats:
            non_overloaded = [
                c for c in eligible
                if not any(
                    any(kw in c["name"].lower() for kw in _CATEGORY_KEYWORDS[cat])
                    for cat in overloaded_cats
                )
            ]
            if non_overloaded:
                eligible = non_overloaded

        # 5. Cuisine slot balance — don't exceed direction-specified quota on a swap
        swap_cuisine_slots = _parse_cuisine_slots(activity.get("cuisine_direction", ""))
        if swap_cuisine_slots:
            current_fam_counts: dict = {}
            for d, name in selected.items():
                if d == day:
                    continue
                rkey = _find_recipe_key(name, all_recipes)
                if rkey:
                    rfam = _CUISINE_FAMILY_MAP.get(
                        resolve_cuisine(all_recipes[rkey], default=""), ""
                    )
                    if rfam:
                        current_fam_counts[rfam] = current_fam_counts.get(rfam, 0) + 1
            balanced = [
                c for c in eligible
                if current_fam_counts.get(
                    _CUISINE_FAMILY_MAP.get(c.get("cuisine", ""), c.get("cuisine", "")), 0
                ) < swap_cuisine_slots.get(
                    _CUISINE_FAMILY_MAP.get(c.get("cuisine", ""), c.get("cuisine", "")), 99
                )
            ]
            if balanced:
                eligible = balanced

        # 6. Cook-time filter — weeknight days default to quick meals; a weekend day
        # only gets this if the reason explicitly asks for it ("quick", "fast", "short
        # on time") -- otherwise Sat/Sun keep their normal longer-cook allowance.
        # Matters because "low effort"/"easy" (step 3) filters by the weeknight_effort
        # tag (hands-on labor), which is a different axis from total minutes -- a
        # 2-hour mostly-hands-off braise can be tagged "low effort" and still sail
        # through step 3 despite being the opposite of quick.
        weeknight_days = {"Mon", "Tue", "Wed", "Thu", "Fri"}
        quick_requested = any(s in reason_lower for s in ("quick", "fast", "short on time"))
        if day in weeknight_days or quick_requested:
            quick_eligible = [c for c in eligible if c.get("minutes", 999) <= QUICK_THRESHOLD
                              or c.get("method", "") == "slow_cooker"]
            if quick_eligible:
                eligible = quick_eligible

        # 7. Inventory boost — sort by inventory match, preserving existing order otherwise
        inventory = _load_inventory_keywords()
        def _swap_score(c):
            if not inventory:
                return 0
            ing = c.get("ingredients", [])
            if not ing:
                key = _find_recipe_key(c["name"], all_recipes)
                ing = all_recipes[key].get("ingredients", []) if key else []
            return _inventory_boost(c["name"], ing, inventory)
        if inventory:
            eligible.sort(key=_swap_score)

        # 8. meal_type match (weekend vs weeknight) — soft filter, only if pool survives
        if outgoing_names:
            key = _find_recipe_key(outgoing_names[0], all_recipes)
            if key:
                target_type = all_recipes[key].get("meal_type", "Weeknight")
                same_type = [c for c in eligible if c.get("meal_type") == target_type]
                if same_type:
                    eligible = same_type

        # Random pick among whatever ties for the best score (all tied at 0 when
        # there's no inventory boost, i.e. true random) — previously always took
        # eligible[0], so retrying a swap with the same reason deterministically
        # handed back the exact same recipe every time instead of a fresh option.
        best_score = _swap_score(eligible[0])
        top_tier = [c for c in eligible if _swap_score(c) == best_score]
        replacement = random.choice(top_tier)["name"]

    # Record the decline so the outgoing recipe gets a cooldown before it's
    # suggested again next week too -- see DECLINE_COOLDOWN_WEEKS in
    # candidate_scoring.py. Pre-signoff swaps only ever touched activity state,
    # never recipe_metadata.json, so a recipe swapped out here during planning
    # had no memory of the decline by the following week.
    outgoing_keys = [k for k in (_find_recipe_key(n, all_recipes) for n in outgoing_names
                                 if n != "Going Out to Eat") if k]
    for outgoing_key in outgoing_keys:
        all_recipes[outgoing_key]["last_declined_date"] = date.today().isoformat()
    if outgoing_keys:
        _save_metadata(all_recipes)

    selected[day] = replacement
    activity["selected_meals"] = selected
    # A rebuild (get_meal_suggestions) keeps nights the user picked by name.
    chosen = dict(activity.get("chosen_days", {}))
    if user_picked:
        chosen[day] = replacement
    else:
        chosen.pop(day, None)
    activity["chosen_days"] = chosen
    if day in activity.get("eating_out_days", []):
        activity["eating_out_overrides"] = sorted(set(activity.get("eating_out_overrides", [])) | {day})
    _save_activity(activity)

    new_effort = ""
    new_key = _find_recipe_key(replacement, all_recipes)
    if new_key:
        new_effort = all_recipes[new_key].get("weeknight_effort", "")

    result = {
        "selected_meals": selected,
        "selected_meal_urls": _selected_meal_urls(selected, all_recipes),
        "swapped_day": day,
        "new_recipe": replacement,
        "new_recipe_url": _url_for_name(replacement, all_recipes),
        "outgoing_recipe": outgoing,
    }
    if new_effort:
        result["new_recipe_effort"] = new_effort
    if filter_notes:
        result["note"] = " | ".join(filter_notes)
    return result


@mcp.tool()
def set_night(day: str, recipes: list, mode: str = "replace", allow_duplicate: bool = False) -> dict:
    """
    Set one night's dinner(s) to exact recipes, before the menu goes to the partner.

    Args:
        day:     Sun, Mon, ... Sat (full names fine).
        recipes: Exact collection titles (case/punctuation aside), never guessed.
                 With move_from, [] means "everything on that night".
        mode:    "replace"          -- the night becomes exactly these recipes.
                                       Recipes that leave the week get the
                                       decline cooldown, as with swap_meal.
                 "add"              -- add to what's there (two on one night).
                 "move_from:<day>"  -- take these recipes off <day> and put them
                                       here; whatever was here goes to <day>, so
                                       the two nights trade. No cooldown.
        allow_duplicate: allow a recipe that's already on another night.

    Returns:
        {"selected_meals": {day: name or [names]}, "selected_meal_urls": {...},
         "day": "Tue", "night": name or [names], "mode": "...",
         "displaced": [names that were on day and aren't now],
         "source_day": "Mon", "source_night": ... (move only; source_night is
                       null if that night is now empty)}
        On error nothing changes: {"error": code, "message": "...", ...}
          wrong_state        -- only in awaiting_meal_approval ("state" says the current one)
          bad_day / bad_mode -- unknown day or mode
          not_found          -- "not_found": [titles] with no exact match
          not_on_source_day  -- move_from: "missing": [titles] not on that night
          already_planned    -- "recipe" is already on "on_day" (pass allow_duplicate=True)
          no_recipes         -- nothing to set

    Every night it touches is recorded in chosen_days, so get_meal_suggestions
    (a rebuild) keeps it. A "Going Out to Eat" night that gets a recipe stops
    being an eating-out night, and one that receives "Going Out to Eat" (move)
    becomes one.
    """
    activity = _load_activity()
    state = activity.get("state")
    if state != "awaiting_meal_approval":
        return {"error": "wrong_state", "state": state,
                "message": "set_night is for building the menu (awaiting_meal_approval). Once it's "
                           "sent, the partner's replies go through handle_partner_reply; after "
                           "finalize, use the post-finalize swap."}
    d = _one_day(day)
    if not d:
        return {"error": "bad_day", "message": f"Unknown day {day!r}. Use Sun, Mon, ... Sat."}
    mode_l = (mode or "replace").strip()
    src = None
    if mode_l.lower().startswith("move_from:"):
        src = _one_day(mode_l.split(":", 1)[1])
        if not src or src == d:
            return {"error": "bad_mode", "message": f"move_from needs another day, got {mode!r}."}
        mode_l = f"move_from:{src}"
    elif mode_l not in ("replace", "add"):
        return {"error": "bad_mode", "message": f"Unknown mode {mode!r}: replace, add or move_from:<day>."}

    all_recipes = _load_metadata()
    if isinstance(recipes, str):
        recipes = [recipes]
    keys, missing = [], []
    for title in recipes or []:
        key = _find_recipe_key(str(title), all_recipes)
        if not key:
            missing.append(str(title))
        elif key not in keys:
            keys.append(key)
    if missing:
        return {"error": "not_found", "not_found": missing,
                "message": f"No recipe with exactly these titles: {', '.join(missing)}. Nothing changed."}

    selected = dict(activity.get("selected_meals", {}))
    if src:
        src_names = _day_meals(selected.get(src))
        keys = keys or [n for n in src_names if n != "Going Out to Eat"]
        absent = [k for k in keys if k not in src_names]
        if absent:
            return {"error": "not_on_source_day", "missing": absent,
                    "message": f"{', '.join(absent)} isn't on {src}. Nothing changed."}
    if not keys:
        return {"error": "no_recipes", "message": "No recipes given. Nothing changed."}
    if not allow_duplicate:
        for k in keys:
            for other, value in selected.items():
                if other not in (d, src) and k in _day_meals(value):
                    return {"error": "already_planned", "recipe": k, "on_day": other,
                            "message": f"{k} is already on {other}. Pass allow_duplicate=True "
                                       "to have it twice. Nothing changed."}

    def _value(names):
        return names[0] if len(names) == 1 else names

    before = _day_meals(selected.get(d))
    if mode_l == "add":
        new = [n for n in before if n != "Going Out to Eat"] + [k for k in keys if k not in before]
    else:
        new = list(keys)
    displaced = [n for n in before if n not in new]
    selected[d] = _value(new)

    chosen = dict(activity.get("chosen_days", {}))
    chosen[d] = selected[d]
    if src:
        src_new = [n for n in _day_meals(selected.get(src)) if n not in keys] + displaced
        if src_new:
            selected[src] = _value(src_new)
            chosen[src] = selected[src]
        else:
            selected.pop(src, None)
            chosen.pop(src, None)

    # Eating-out bookkeeping for each night touched
    eating_out = set(activity.get("eating_out_days", []))
    overrides = set(activity.get("eating_out_overrides", []))
    for night in [d] + ([src] if src else []):
        if "Going Out to Eat" in _day_meals(selected.get(night)):
            eating_out.add(night)
            overrides.discard(night)
            chosen.pop(night, None)
        elif night in eating_out:
            overrides.add(night)
    activity["eating_out_days"] = sorted(eating_out)
    activity["eating_out_overrides"] = sorted(overrides)

    # Replace takes recipes out of the week: same decline cooldown as swap_meal.
    # Move and add keep every recipe in the week, so nothing is declined.
    if mode_l == "replace":
        still_planned = {n for v in _planned(selected) for n in _day_meals(v)}
        gone = [n for n in displaced if n not in still_planned and n in all_recipes]
        for n in gone:
            all_recipes[n]["last_declined_date"] = date.today().isoformat()
        if gone:
            _save_metadata(all_recipes)

    activity["selected_meals"] = selected
    activity["chosen_days"] = chosen
    _save_activity(activity)

    result = {
        "selected_meals": selected,
        "selected_meal_urls": _selected_meal_urls(selected, all_recipes),
        "day": d,
        "night": selected[d],
        "mode": mode_l,
        "displaced": displaced,
    }
    if src:
        result["source_day"] = src
        result["source_night"] = selected.get(src)
    return result


@mcp.tool()
def approve_menu(expected_selected_meals: dict = None) -> dict:
    """
    Send the currently selected meals to the partner for approval via Keanu.

    Calls send_menu_partner.py with the selected_meals from the active workflow.
    Writes to Keanu's outbox spool (cooking-state/outbox/) and creates menu_feedback_pending.json.

    Args:
        expected_selected_meals: Optional {day: recipe} dict the caller believes
            is current (e.g. the SMS session's local mirror of the plan it just
            showed the user). If provided and it doesn't match the actual
            activity state, the send is refused — this catches a plan getting
            sent to the partner that the human never actually saw/confirmed, e.g. if
            a concurrent process (another debugging session, a duplicate MCP
            process) wrote to menu_activity.json without the caller's mirror
            being told to re-sync. Omit only for calls with no local mirror.

    Returns:
        {
          "state": "awaiting_partner_signoff",
          "message": "Menu sent to <partner> via Keanu.",
          "meals_sent": [{"day": "Mon 5/26", "recipe": "..."}]
        }

    State after call: awaiting_partner_signoff
    """
    activity = _load_activity()
    if activity.get("state") == "idle":
        return {"error": "No active workflow. Call start_menu_workflow first."}

    selected = activity.get("selected_meals", {})
    if not selected:
        return {"error": "No meals selected. Call get_meal_suggestions first."}

    if expected_selected_meals is not None and expected_selected_meals != selected:
        return {
            "error": "selected_meals_mismatch",
            "message": (
                f"The plan changed since you last saw it — not sending to {PARTNER_NAME}. "
                "Something else wrote to the workflow state in the meantime. "
                "Re-fetch with get_workflow_state(), show the user the current "
                "plan, and confirm before calling approve_menu again."
            ),
            "expected": expected_selected_meals,
            "actual": selected,
        }

    week_start = date.fromisoformat(activity["week_start"])
    day_to_date = _day_date_map(week_start)

    meal_urls = _selected_meal_urls(selected, _load_metadata())
    meals_json = []
    for day in DAYS_ORDER:
        if day in selected:
            dt = day_to_date.get(day)
            date_str = dt.strftime("%-m/%-d") if dt else ""
            meals_json.append({"day": f"{day} {date_str}", "recipe": selected[day], "urls": meal_urls[day]})

    try:
        result = _send_menu_partner(meals_json)
        if result.returncode == 2:
            # send_menu_partner.py no-op'd (e.g. a stale menu_feedback_pending.json
            # from an earlier/abandoned send) -- exit code 0 either way used to make
            # this look identical to a real send.
            pending_info = {}
            if PENDING_FILE.exists():
                try:
                    pending_info = json.loads(PENDING_FILE.read_text())
                except Exception:
                    pass
            return {
                "error": "menu_already_pending",
                "message": (
                    "Nothing was actually sent -- a menu approval is already pending "
                    f"(stale menu_feedback_pending.json). Check whether {PARTNER_NAME} already "
                    "replied to the earlier send; if that pending file is stale/abandoned, "
                    "delete it, then call approve_menu again."
                ),
                "pending_since": pending_info.get("sent_at"),
            }
        if result.returncode != 0:
            return {"error": f"send_menu_partner.py failed: {result.stderr.strip()}"}
    except Exception as e:
        return {"error": f"Could not run send_menu_partner.py: {e}"}

    activity["state"] = SIGNOFF_STATE
    _save_activity(activity)

    return {
        "state": SIGNOFF_STATE,
        "message": f"Menu sent to {PARTNER_NAME} via Keanu. Waiting for her reply.",
        "meals_sent": meals_json,
    }


@mcp.tool()
def process_recipe_url(url: str, day: str = "", force_add: bool = False) -> dict:
    """
    Process a recipe URL for use in meal planning.

    First checks if a similar recipe already exists in the collection (by URL or
    fuzzy title match). If a match is found, surfaces it rather than auto-adding —
    the caller should ask the user whether to use the existing recipe or add the new one.

    Args:
        url:       Recipe URL to process.
        day:       Optional day abbreviation (Mon/Tue/Wed/Thu/Fri/Sat/Sun).
                   If provided and the recipe is new or force_add=True, the recipe
                   is swapped into that day in the current activity.
        force_add: If True, skip similarity check and add as a new recipe even if
                   a similar one already exists. Use this after the user confirms
                   they want the new variety.

    Returns when similar exists (status="similar_exists"):
        {
          status: "similar_exists",
          recipe: existing recipe name,
          match_score: 0.0–1.0 (1.0 = exact URL match),
          url: the input URL,
          message: human-readable prompt to surface to the user,
        }

    Returns when added (status="added"):
        {
          status: "added",
          recipe: new recipe name,
          health: Heart-Healthy | Moderate | Indulgent,
          time: cook time string,
          swapped_day: day (if day was provided),
          outgoing_recipe: recipe replaced (if day was provided),
          message: summary string,
        }
    """
    return _process_recipe_url_core(url, day=day, force_add=force_add)


def _process_recipe_url_core(url: str, day: str = "", force_add: bool = False) -> dict:
    """Shared logic behind process_recipe_url — also called directly by
    handle_partner_reply so a URL reply can be resolved and swapped in without
    a caller round-trip."""
    recipes = _load_metadata()

    # 1. Lightweight fetch for title (used in similarity check). ATK hides
    # instructions behind its paywall, so use the ATK agent's logged-in fetch.
    fetched_data = (_fetch_atk_recipe(url) if _is_atk_url(url) else None) or _fetch_recipe_data(url)
    title_guess = fetched_data.get("title", "") if fetched_data else ""

    # 2. Similarity check (unless force_add)
    if not force_add:
        match = _find_similar_recipe(title_guess, url, recipes)
        if match and match[1] == 1.0:
            # Exact source link -- no guessing involved, so no confirmation (David,
            # Oct 27 2026: a typed name gets validated "unless human sends an exact link").
            existing_name = match[0]
            result = {"status": "exists", "recipe": existing_name, "url": url,
                      "recipe_url": _url_for_name(existing_name, recipes),
                      "message": f"'{existing_name}' is already in the collection."}
            if day and _load_activity().get("state") == "complete":
                result["note"] = (f"Plan is finalized -- not swapped in. Use the post-finalize "
                                  f"swap (meal_swap.execute_swap) for {day}.")
            elif day:
                activity = _load_activity()
                selected = dict(activity.get("selected_meals", {}))
                result.update(swapped_day=day, outgoing_recipe=selected.get(day))
                selected[day] = existing_name
                activity["selected_meals"] = selected
                _save_activity(activity)
                result["message"] += f" Swapped into {day}."
            return result
        if match:
            existing_name, score = match
            msg = (
                f"Similar recipe already in collection: \"{existing_name}\" "
                f"({score:.0%} match). "
                "Ask the user: use the existing recipe, or add this new variety? "
                "If new variety: call process_recipe_url again with force_add=true."
            )
            result: dict = {
                "status": "similar_exists",
                "recipe": existing_name,
                "match_score": score,
                "url": url,
                "message": msg,
            }
            if day:
                result["note"] = (
                    f"Day '{day}' requested. Confirm recipe choice first, "
                    f"then call swap_meal(day='{day}', replacement='<chosen recipe>')."
                )
            return result

    # 3. No match (or force_add) — full parse and add
    add_result = _full_recipe_add(url, fetched_data)
    if "error" in add_result:
        return add_result

    title = add_result["title"]

    # 4. Swap into plan if day provided -- planning only. Once finalized, the
    # plan file/CSV/calendar need the post-finalize swap, not selected_meals.
    swap_result: dict = {}
    if day and _load_activity().get("state") == "complete":
        swap_result = {"note": (f"Plan is finalized -- '{title}' was added but not swapped in. "
                                f"Use the post-finalize swap (meal_swap.execute_swap) for {day}.")}
        day = ""
    if day:
        activity = _load_activity()
        selected = dict(activity.get("selected_meals", {}))
        outgoing = selected.get(day)
        selected[day] = title
        activity["selected_meals"] = selected
        _save_activity(activity)
        swap_result = {"swapped_day": day, "outgoing_recipe": outgoing}

    return {
        "status": "added",
        "recipe": title,
        "health": add_result.get("health", ""),
        "time": add_result.get("time", ""),
        "message": f"Added '{title}' to recipe collection.{' Swapped into ' + day + '.' if day else ''}",
        **swap_result,
    }


@mcp.tool()
def classify_partner_reply(reply: str) -> str:
    """
    Classify the partner's reply to the proposed menu WITHOUT acting on it.

    Use this to decide whether an incoming message is actually her menu answer
    before consuming the pending-approval state; then call handle_partner_reply
    only for menu-related labels. Mirrors handle_partner_reply's own routing:
      - URL + a named day  -> swap_request (she's suggesting that recipe for that day)
      - URL, no day        -> unclear (likely an unrelated recipe idea, not a reply)
      - APPROVAL_PHRASES exact match -> approve
      - otherwise Haiku: approve / swap_request / eating_out / swap_plus_approve / unclear

    Returns one of: approve, swap_request, eating_out, swap_plus_approve, unclear.
    """
    if re.search(r'https?://\S+', reply):
        return "swap_request" if _extract_day_from_text(reply) else "unclear"
    if reply.lower().strip() in APPROVAL_PHRASES:
        return "approve"
    return _classify_partner_reply(reply)


def _classify_partner_reply(reply: str) -> str:
    """Classify the partner's reply intent via Haiku. Same pattern as _claude_swap
    (same model, constrained-output prompt, graceful fallback on any error).

    Returns one of: approve, swap_request, eating_out, swap_plus_approve, unclear.
    """
    import anthropic as _anthropic

    valid = {"approve", "swap_request", "eating_out", "swap_plus_approve", "unclear"}
    try:
        client = _anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=20,
            messages=[{
                "role": "user",
                "content": (
                    "Classify the intent of this reply to a proposed weekly dinner menu.\n\n"
                    f"Reply: \"{reply}\"\n\n"
                    "Categories:\n"
                    "- approve: approves the menu as-is, no changes requested "
                    "(e.g. \"Sounds good!\", \"looks great\", \"yep\", a thumbs-up emoji)\n"
                    "- swap_request: asks to change one or more meals, without approving "
                    "the rest of the menu\n"
                    "- eating_out: says they're eating out, ordering takeout, or otherwise "
                    "not cooking on a specific day\n"
                    "- swap_plus_approve: requests a change to one meal AND approves "
                    "everything else in the same message (e.g. \"all good except swap "
                    "Tuesday for tacos\")\n"
                    "- unclear: a question, or anything that doesn't clearly fit the above\n\n"
                    "Reply with exactly one word: approve, swap_request, eating_out, "
                    "swap_plus_approve, or unclear."
                ),
            }],
        )
        label = resp.content[0].text.strip().lower()
    except Exception:
        return "unclear"
    return label if label in valid else "unclear"


def _resend_menu_to_partner(new_selected: dict, week_start: date) -> list:
    """Build meals_json for the updated selection and re-send it to the partner."""
    day_to_date = _day_date_map(week_start)
    meal_urls = _selected_meal_urls(new_selected, _load_metadata())
    meals_json = [
        {"day": f"{day} {day_to_date[day].strftime('%-m/%-d')}", "recipe": new_selected[day],
         "urls": meal_urls[day]}
        for day in DAYS_ORDER if day in new_selected
    ]
    try:
        _send_menu_partner(meals_json)
    except Exception:
        pass
    return meals_json


def _finalize_or_request_idea_activation(activity: dict) -> dict:
    """Called on approve: check activity's current
    selected_meals for idea-status recipes, try auto-activation, and finalize
    if clear. _do_finalize persists activity itself; no _save_activity needed
    before calling this for a plain finalize."""
    selected = activity.get("selected_meals", {})
    recipes = _load_metadata()
    ideas_on_menu = [
        name for name in _planned(selected)
        if (key := _find_recipe_key(name, recipes)) and recipes[key].get("status") == "idea"
    ]

    failed_ideas = []
    for name in ideas_on_menu:
        if not _try_auto_activate(name, recipes):
            key = _find_recipe_key(name, recipes)
            source_url = recipes[key].get("source_url", "") if key else ""
            failed_ideas.append({"name": name, "source_url": source_url})

    activity["ideas_on_menu"] = ideas_on_menu

    if failed_ideas:
        activity["state"] = "awaiting_idea_activation"
        activity["pending_ideas"] = failed_ideas
        _save_activity(activity)
        return {
            **activity,
            "message": (
                f"{PARTNER_NAME} approved! But {len(failed_ideas)} idea recipe(s) couldn't be "
                f"auto-fetched. Activate them manually then call finalize_plan()."
            ),
            "pending_ideas": failed_ideas,
        }

    return _do_finalize(activity)


def _decline_removed(before: dict, after: dict) -> list:
    """Give recipes the partner's swap took out of the week the decline cooldown
    (last_declined_date), as swap_meal does for David's. Without it, a dish she
    rejected came straight back the next week. Returns the declined names."""
    still = {n for v in after.values() for n in _day_meals(v)}
    gone = {n for v in before.values() for n in _day_meals(v)} - still - {"Going Out to Eat"}
    if not gone:
        return []
    recipes = _load_metadata()
    keys = [k for k in (_find_recipe_key(n, recipes) for n in gone) if k]
    for k in keys:
        recipes[k]["last_declined_date"] = date.today().isoformat()
    if keys:
        _save_metadata(recipes)
    return keys


@mcp.tool()
def handle_partner_reply(reply: str) -> dict:
    """
    Process the partner's reply to the proposed menu.

    Args:
        reply: the partner's text message (e.g. "looks good", "swap Tuesday to salmon",
               "can we do something lighter on Wednesday?")

    Routing:
      - A URL in the reply is detected by regex first and routed to
        process_recipe_url — never sent to the classifier.
      - An exact match against APPROVAL_PHRASES is an optional fast path that
        skips the classification call; otherwise Haiku classifies intent into
        approve / swap_request / eating_out / swap_plus_approve / unclear.
        The classifier is the authority — this replaces the old keyword-first
        flow, which mis-routed replies like "Sounds good!" into the
        unparseable branch because of the trailing punctuation (2026-07-12).

    approve:
      - All recipes are now status="active" at intake; no activation step needed.
        The awaiting_idea_activation path is kept for backward compatibility but
        will not be triggered under normal operation.
      - Generates plan files, launches apps → state: complete

    swap_request / swap_plus_approve:
      - Parses structured commands ("swap 3 to X", "change Tuesday to tacos")
      - Falls back to Claude Haiku for natural language ("we've had too much chicken")
      - swap_request re-sends the updated menu and stays in awaiting_partner_signoff
      - swap_plus_approve applies the swap and re-sends the menu with links for her to confirm (no longer finalizes immediately -- named recipes get confirmed)

    eating_out:
      - Marks the extracted day "Going Out to Eat" and re-sends the menu

    unclear (includes swap/eating_out intents where extraction failed):
      - Returns {parsed: false, reply: ...} for manual handling

    Returns the updated activity state plus any action-specific fields.
    """
    activity = _load_activity()
    if activity.get("state") != SIGNOFF_STATE:
        return {"error": f"Not in awaiting_partner_signoff state (current: {activity.get('state')})"}

    lowered = reply.lower().strip()
    selected = activity.get("selected_meals", {})
    week_start = date.fromisoformat(activity["week_start"])

    # ── URL in reply — resolved directly here so a recipe recommendation
    # doesn't strand the workflow in awaiting_partner_signoff. Checked before
    # classification; URLs shouldn't go to the model. ──
    url_match = re.search(r'https?://\S+', reply)
    if url_match:
        url = url_match.group(0).rstrip(".,)")
        extracted_day = _extract_day_from_text(reply)

        if not extracted_day:
            # Can't safely guess which day she means — ask, don't silently add.
            return {
                "parsed": False,
                "has_url": True,
                "url": url,
                "message": (
                    f"{PARTNER_NAME} sent a recipe URL but didn't say which day it's for: {url}. "
                    "Ask her which day, then call process_recipe_url(url=..., day=...)."
                ),
            }

        url_result = _process_recipe_url_core(url, day=extracted_day)

        if url_result.get("status") == "similar_exists":
            return {
                "parsed": False,
                "has_url": True,
                "url": url,
                "extracted_day": extracted_day,
                "message": (
                    f"{PARTNER_NAME}'s link for {extracted_day} looks similar to "
                    f"\"{url_result['recipe']}\" ({url_result['match_score']:.0%} match) "
                    "already in the collection. Ask which one to use, then call "
                    f"swap_meal(day='{extracted_day}', replacement=...) or "
                    "process_recipe_url(..., force_add=True)."
                ),
            }

        if "error" in url_result:
            return {
                "parsed": False,
                "has_url": True,
                "url": url,
                "message": f"Couldn't fetch {PARTNER_NAME}'s recipe link for {extracted_day}: {url_result['error']}",
            }

        # status == "added" — recipe fetched, added, and swapped into the day
        # by _process_recipe_url_core. Re-send the updated menu and keep
        # waiting on her final signoff, same as any other swap.
        activity = _load_activity()
        new_selected = activity.get("selected_meals", {})
        meals_json = _resend_menu_to_partner(new_selected, week_start)
        return {
            **activity,
            "message": (
                f"Added {PARTNER_NAME}'s recipe '{url_result['recipe']}' for {extracted_day}. "
                "Updated menu re-sent to her."
            ),
            "meals_sent": meals_json,
        }

    # ── Intent classification — exact-match fast path, else Haiku is authority ──
    if lowered in APPROVAL_PHRASES:
        intent = "approve"
    else:
        intent = _classify_partner_reply(reply)

    # ── Eating out / going out ──
    if intent == "eating_out":
        eating_out_day = _extract_day_from_text(reply)
        if eating_out_day and eating_out_day in selected:
            new_selected = dict(selected)
            new_selected[eating_out_day] = "Going Out to Eat"
            activity["selected_meals"] = new_selected
            meals_json = _resend_menu_to_partner(new_selected, week_start)
            _save_activity(activity)
            return {
                **activity,
                "message": f"{PARTNER_NAME} says going out {eating_out_day}. Updated menu re-sent.",
                "meals_sent": meals_json,
            }
        intent = "unclear"  # couldn't extract which day — fall through below

    # ── Approval ──
    if intent == "approve":
        return _finalize_or_request_idea_activation(activity)

    # ── Swap / swap_plus_approve ──
    if intent in ("swap_request", "swap_plus_approve"):
        new_selected = _parse_swap(reply, selected, week_start)
        if not new_selected:
            new_selected = _claude_swap(reply, selected, activity.get("cuisine_direction"))

        if new_selected:
            activity["selected_meals"] = new_selected
            _decline_removed(selected, new_selected)
            # "Looks good but do X Tuesday" used to finalize on the spot with
            # whatever recipe her words resolved to. A recipe a person names gets
            # confirmed first, so it goes back to her with links like any swap.
            meals_json = _resend_menu_to_partner(new_selected, week_start)
            _save_activity(activity)
            return {
                **activity,
                "message": f"{PARTNER_NAME}'s swap applied. Updated menu re-sent to her.",
                "meals_sent": meals_json,
            }
        intent = "unclear"  # classifier saw a swap but nothing extractable

    # ── Unclear / unparseable / no suitable replacement in collection ──
    return {
        **activity,
        "parsed": False,
        "message": (
            f"Could not automatically apply {PARTNER_NAME}'s reply: {reply!r}. "
            "Either it was unparseable or no recipe in the collection fits the "
            "request. Tell David what she asked for so he can pick a replacement "
            "or add a new recipe."
        ),
    }


@mcp.tool()
def activate_idea_recipe(name: str, content: str = "", source_url: str = "") -> dict:
    """
    Activate a pending idea recipe from provided markdown content or URL.

    Called when handle_partner_reply returns pending_ideas that couldn't be auto-fetched.
    After activating all pending ideas, call finalize_plan().

    Args:
        name: Recipe name (fuzzy-matched against metadata).
        content: Full markdown content for the recipe file (title, ingredients,
                 instructions). Provide the complete recipe text. If empty and
                 source_url is provided, auto-fetch is attempted first.
        source_url: Source URL. If content is empty, fetch is attempted from this URL.
                    If fetch fails, returns needs_content: True so caller can ask for paste.

    Returns:
        {
          "success": bool,
          "canonical_name": str,
          "filename": str,
          "remaining_pending": int  — how many pending ideas are still unactivated
        }
        Or on auto-fetch success:
        {
          "success": True,
          "auto_activated": True,
          "canonical_name": str
        }
        Or on auto-fetch failure:
        {
          "success": False,
          "needs_content": True,
          "canonical_name": str
        }
    """
    activity = _load_activity()
    recipes = _load_metadata()
    key = _find_recipe_key(name, recipes)

    if not key:
        return {"success": False, "error": f"Recipe not found in metadata: {name!r}"}

    # If no content but a URL is provided, try auto-fetch first
    if not content and source_url:
        recipes[key]["source_url"] = source_url
        _save_metadata(recipes)
        if _try_auto_activate(name, recipes):
            return {"success": True, "auto_activated": True, "canonical_name": key}
        return {"success": False, "needs_content": True, "canonical_name": key}

    # Write .md file. No embedded attribution — source_url in metadata
    # (persisted below) renders via the GitHub Pages template's .meta bar.
    # NOT routed through recipe_md.py's build_recipe_md() — content here is
    # caller-supplied prose (auto-fetched or user-pasted), not structured
    # ingredient/instruction lists, so there's nothing to feed the builder.
    # Don't reintroduce a Time/Servings/Adapted-from header if editing this.
    filename = re.sub(r"[^\w\s-]", "", key).strip().replace(" ", "_") + ".md"
    md_path = RECIPES_DIR / filename
    RECIPES_DIR.mkdir(exist_ok=True)
    if not content.startswith("#"):
        content = f"# {key}\n\n" + content

    md_path.write_text(content, encoding="utf-8")

    # Update metadata
    recipes[key]["status"] = "active"
    recipes[key]["filename"] = filename
    if source_url:
        recipes[key]["source_url"] = source_url

    # Populate prep data if not already present from the idea intake stage
    if not recipes[key].get("prep_components"):
        try:
            from prep_utils import classify_prep_single, parse_md_instructions
            ingr = recipes[key].get("ingredients", [])
            ingr_list = ([i.get("name", "") for i in ingr] if ingr
                         else recipes[key].get("ingredients_raw", []))
            instructions = parse_md_instructions(content)
            prep = classify_prep_single(key, ingr_list, instructions)
            if prep:  # {} = the call failed; leave the keys out so backfill_prep.py retries
                recipes[key]["prep_components"] = prep.get("prep_components", [])
                recipes[key]["prep_notes"]      = prep.get("prep_notes", "")
        except Exception as _e:
            pass  # prep classification is best-effort; don't block activation

    _save_metadata(recipes)
    _publish([filename])

    # Update pending_ideas list in activity
    pending = [p for p in activity.get("pending_ideas", []) if p.get("name") != key]
    activity["pending_ideas"] = pending
    if activity.get("state") == "awaiting_idea_activation" and not pending:
        # All pending ideas resolved; signal that finalize_plan can proceed
        activity["state"] = "awaiting_finalization"
    _save_activity(activity)

    return {
        "success": True,
        "canonical_name": key,
        "filename": filename,
        "remaining_pending": len(pending),
    }


@mcp.tool()
def finalize_plan() -> dict:
    """
    Generate plan files, launch apps, and send prep guide.

    Can be called:
    - After handle_partner_reply returns state=awaiting_finalization (all ideas activated)
    - Directly if all selected recipes are already active (no ideas to resolve)

    Steps:
    1. Verify all selected_meals ideas are activated (fails if any still have status="idea")
    2. Generate mealplan_YYYY-MM-DD.json (DINNERS block + REMINDERS via Claude Sonnet)
    3. Generate shopping_YYYY-MM-DD.csv and launch WeeklyShoppingList.app
       — SKIPPED if the target week starts more than 7 days from today (future-week
         planning). Call generate_shopping_list when ready to shop.
    4. Launch WeeklyMealCalendar.app (always — future calendar events are useful)
    5. Send plan summary to admin (David) via Keanu outbox

    Requires ANTHROPIC_API_KEY in environment for REMINDERS generation (falls back
    to simple day-name reminders if not available).

    Returns:
        {
          "state": "complete",
          "plan_path": "/Users/Shared/cooking-state/weeklyplan/mealplan_YYYY-MM-DD.json",
          "shopping_path": "/Users/Shared/cooking-state/weeklyplan/shopping_YYYY-MM-DD.csv",
                           (omitted when shopping_deferred is true)
          "shopping_deferred": true | false
        }
    """
    activity = _load_activity()
    if activity.get("state") == "idle":
        return {"error": "No active workflow. Call start_menu_workflow first."}

    selected = activity.get("selected_meals", {})
    if not selected:
        return {"error": "No meals selected. Call get_meal_suggestions first."}

    # Verify no ideas remain un-activated
    recipes = _load_metadata()
    still_ideas = [
        name for val in _planned(selected) for name in _day_meals(val)
        if (key := _find_recipe_key(name, recipes)) and recipes[key].get("status") == "idea"
    ]
    if still_ideas:
        return {
            "error": "Some selected recipes are still ideas and need activation first.",
            "pending_ideas": still_ideas,
        }

    return _do_finalize(activity)


@mcp.tool()
def generate_shopping_list(meals: dict, week_start: str) -> dict:
    """
    Generate shopping_YYYY-MM-DD.csv from a finalized meal plan.

    This is the single authoritative source for shopping CSV generation.
    sms-assistant should call this instead of generating its own CSV.

    Args:
        meals:      Dict mapping day abbreviations to a recipe name, or a list
                    of names for a night with two dishes,
                    e.g. {"Sun": "Roast Chicken", "Mon": ["Bulgogi", "Kimchi Rice"]}
        week_start: ISO date string for the Monday of the plan week ("YYYY-MM-DD").
                    Used to derive per-day cook dates and the output filename.

    Ingredient fallback order:
      1. structured `ingredients` array  → Item=name, Notes=qty unit
      2. `ingredients_raw` strings       → Item=full raw string, Notes=''
      3. recipe not in metadata          → skipped

    Returns:
        {
          "shopping_path": "/abs/path/to/shopping_YYYY-MM-DD.csv",
          "row_count":     int,
          "skipped_recipes": ["name", ...]   recipes with no ingredient data
        }
    """
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        return {"error": f"Invalid week_start date: {week_start!r}"}

    recipes = _load_metadata()
    # A night can hold a list (set_night add / multi-recipe day) -- check every name.
    skipped = [name for name in _planned(meals) if not _find_recipe_key(name, recipes)]

    csv_content = _build_shopping_csv(meals, ws)

    output_dir = (_TEST_DIR / "weeklyplan") if _TEST_DIR else WEEKLYPLAN_DIR
    shopping_path = output_dir / f"shopping_{week_start}.csv"
    output_dir.mkdir(parents=True, exist_ok=True)
    shopping_path.write_text(csv_content)

    row_count = max(0, csv_content.count("\n") - 1)  # subtract header

    return {
        "shopping_path": str(shopping_path),
        "row_count": row_count,
        "skipped_recipes": skipped,
    }


def _plan_not_finalized() -> dict:
    """get_current_plan's answer when no plan covers this week or next."""
    activity = _load_activity()
    if activity.get("state") in (None, "idle", "complete") or not activity.get("week_start"):
        return {"found": False}
    week_sunday = date.fromisoformat(activity["week_start"]) - timedelta(days=1)
    return {
        "found": False,
        "status": "not_finalized",
        "week_start": week_sunday.isoformat(),
        "selected_meals": activity.get("selected_meals", {}),
        "message": (f"The plan for the week of {week_sunday.strftime('%b %-d')} isn't finalized yet. "
                    "selected_meals is the current draft and can still change."),
    }


@mcp.tool()
def get_current_plan() -> dict:
    """
    Return the current week's meal plan.

    Uses plan_utils.current_plan_file: the plan whose Sun-Sat week covers
    today, else the next upcoming one (a plan finalized Saturday shows right
    away). A week that has ended is never returned.

    Returns:
        {
          "found": bool,
          "week_start": "YYYY-MM-DD",   # Sunday
          "week_end":   "YYYY-MM-DD",   # Saturday
          "balance": {"Heart-Healthy": N, ...},
          "meals": [
            {"day": "Sun", "date": "YYYY-MM-DD", "title": "...",
             "health": "...", "time": "...", "url": "...", "reminder": "..."},
            ...
          ],
          "formatted_text": "WEEKLY MEAL PLAN: ...\n\nDINNERS\n..."
        }

    formatted_text is suitable for injection into agent context (same layout
    the old .txt files used, URLs included). Callers that want a clean version
    can strip URLs themselves.

    No current or upcoming plan:
      - planning in progress -> {"found": false, "status": "not_finalized",
        "week_start": "YYYY-MM-DD" (Sunday), "selected_meals": {day: recipe},
        "message": "..."} -- a draft, not a plan. Say so; never present it
        (or last week) as this week's plan.
      - otherwise -> {"found": false}
    """
    plan_file = current_plan_file(WEEKLYPLAN_DIR) if WEEKLYPLAN_DIR.exists() else None
    if not plan_file:
        return _plan_not_finalized()

    try:
        data = json.loads(plan_file.read_text())
    except Exception:
        return {"found": False}

    formatted = _plan_summary_text(data)
    reminders = [
        f"- {m['day'].upper()}: {m['reminder']}"
        for m in data.get("meals", [])
        if m.get("reminder")
    ]
    if reminders:
        formatted += "\n\nREMINDERS\n" + "\n".join(reminders)

    return {
        "found": True,
        "week_start": data.get("week_start", ""),
        "week_end":   data.get("week_end", ""),
        "balance":    data.get("balance", {}),
        "meals":      data.get("meals", []),
        "formatted_text": formatted,
    }


@mcp.tool()
def update_plan_meal(day: str, title: str, confirmed: bool = False) -> dict:
    """
    Update the recipe title for a single day in the current week's plan.

    Lightweight admin override — only changes the title field in the JSON.
    Does NOT update the shopping list or calendar. Use swap_meal (via the
    execute_swap pipeline) when a full mid-week swap with shopping changes
    is needed.

    Args:
        day:   Day abbreviation: Sun, Mon, Tue, Wed, Thu, Fri, Sat.
        title: New recipe title to put on that day.
        confirmed: A title that matches a recipe first returns
               status="needs_confirmation" with the recipe(s) and links; ask the
               user, then call again with the exact name and confirmed=True.

    Returns:
        {"success": bool, "day": day, "title": title, "error": "..."}
    """
    if not WEEKLYPLAN_DIR.exists():
        return {"success": False, "day": day, "title": title, "error": "No weeklyplan directory found."}

    plan_file = current_plan_file(WEEKLYPLAN_DIR)
    if not plan_file:
        return {"success": False, "day": day, "title": title, "error": "No current meal plan found."}

    try:
        data = json.loads(plan_file.read_text())
    except Exception as e:
        return {"success": False, "day": day, "title": title, "error": str(e)}

    recipes = _load_metadata()
    is_skip = any(kw in title.lower() for kw in _SKIP_FEEDBACK_KEYWORDS)
    if is_skip:
        new_url = ""
        new_time = ""
        new_health = ""
        new_reminder = "Going out to eat — no dinner to cook"
    else:
        key = _find_recipe_key(title, recipes)
        if not (confirmed and key):
            ask = _confirm_recipe(title, recipes, day=day, title=title)
            if ask:
                return ask
        meta = recipes.get(key, {}) if key else {}
        new_url = _recipe_url(title, meta)
        new_time = meta.get("time", "")
        new_health = meta.get("health", "")
        new_reminder = ""

    # Strip suggest_meals display annotations ([LOW], [IN STOCK], [GARDEN: x], etc.)
    title = re.sub(r'\s*\[[^\]]+\]', '', title).strip()

    updated = False
    for meal in data.get("meals", []):
        if meal.get("day") == day:
            meal["title"] = title
            meal["url"] = new_url
            meal["time"] = new_time
            meal["health"] = new_health
            meal["reminder"] = new_reminder
            updated = True
            break

    if not updated:
        return {"success": False, "day": day, "title": title, "error": f"Day '{day}' not found in plan."}

    try:
        plan_file.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        _chmod_shared(plan_file)
    except Exception as e:
        return {"success": False, "day": day, "title": title, "error": str(e)}

    return {"success": True, "day": day, "title": title}


@mcp.tool()
def get_recipe_url(name: str) -> dict:
    """
    Look up the GitHub Pages URL for a recipe by name.

    Uses the same fuzzy key lookup and URL construction as the rest of the
    planning tools. Prefers GitHub Pages URL; falls back to source_url.

    Args:
        name: Recipe name (exact or fuzzy match).

    Returns:
        {"name": resolved_name, "url": url_string}
        url is "" if the recipe is not found or has no URL.
    """
    recipes = _load_metadata()
    key = _find_recipe_key(name, recipes)
    if not key:
        ask = _confirm_recipe(name, recipes, name=name)
        if ask:
            return ask
        return {"name": name, "url": ""}
    meta = recipes[key]
    url = _recipe_url(key, meta)
    return {"name": key, "url": url}


@mcp.tool()
def get_recipe_notes(name: str) -> dict:
    """
    Look up standing family notes/feedback for a recipe by name.

    recipe_metadata.json is the durable home for per-recipe feedback given
    in a MenuBuilder session (cooking tips, "kids liked it", adjustments) --
    this tool is the read side for any consumer (e.g. Keanu/SMS) that needs
    that field without parsing the metadata file directly.

    Uses the same fuzzy key lookup as get_recipe_url.

    Args:
        name: Recipe name (exact or fuzzy match).

    Returns:
        {"name": resolved_name, "notes": "...", "times_cooked": N,
         "last_cooked_date": "YYYY-MM-DD" or None, "healthy_swaps": [...],
         "med_inspired": bool}
        notes is "" if the recipe has none recorded. healthy_swaps lists the
        always-on healthier changes (and "Serve with a side salad" for
        protein-only dinners) -- answer "what's the healthier version" from it.
    """
    recipes = _load_metadata()
    key = _find_recipe_key(name, recipes)
    if not key:
        ask = _confirm_recipe(name, recipes, name=name)
        if ask:
            return ask
        return {"name": name, "notes": "", "times_cooked": 0, "last_cooked_date": None,
                "healthy_swaps": [], "med_inspired": False}
    meta = recipes[key]
    return {
        "name": key,
        "notes": meta.get("notes", ""),
        "times_cooked": meta.get("times_cooked", 0),
        "last_cooked_date": meta.get("last_cooked_date"),
        "healthy_swaps": swap_lines(meta),
        "med_inspired": meta.get("med_inspired") is True,
    }


def _prep_steps(recipe: dict) -> list:
    """prep_components with healthy swaps noted ("Cook white rice (use brown rice)")."""
    return annotate_prep(recipe.get("prep_components", []), recipe.get("healthy_swaps"))


def _swaps_text(recipe: dict) -> str:
    lines = swap_lines(recipe)
    return ("\nHealthier swaps:\n" + "\n".join(f"- {x}" for x in lines)) if lines else ""


def _tomorrow_head_start(selected: dict, today_abbrev: str, recipes: dict) -> list:
    """Lines for tomorrow's meal if it has to be started tonight (24h marinade)."""
    idx = DAYS_ORDER.index(today_abbrev)
    if idx + 1 >= len(DAYS_ORDER) or DAYS_ORDER[idx + 1] not in selected:
        return []
    out = []
    for title in _day_meals(selected[DAYS_ORDER[idx + 1]]):
        key = _find_recipe_key(title, recipes)
        note = day_before_note(title, recipes[key]) if key else ""
        if note:
            out.append(f"\nFor tomorrow: {note}.")
            out += [f"- {p}" for p in _prep_steps(recipes[key])]
    return out


def _plan_day_names(plan_data: dict) -> dict:
    """{day: [recipe titles]} from a saved plan. A two-dish night is saved with a
    combined "A + B" title that matches no recipe; its paired_recipes list holds
    the real titles (Dec 15 2026: the prep guide dropped those nights)."""
    out = {}
    for m in plan_data.get("meals", []):
        paired = [p["title"] for p in (m.get("paired_recipes") or []) if p.get("title")]
        names = paired or ([m["title"]] if m.get("title") else [])
        if m.get("day") and names:
            out[m["day"]] = names
    return out


def _prep_status(name: str, recipes: dict) -> tuple:
    """(status, key) for one dish on the plan:
    "placeholder" -- eating out / leftovers, nothing to prep
    "missing"     -- not in the collection, or never run through the prep
                     classifier; say so rather than claim there's no prep
    "none"        -- classified, nothing can be done ahead
    "prep"        -- has prep_components"""
    if any(kw in name.lower() for kw in _SKIP_FEEDBACK_KEYWORDS):
        return "placeholder", None
    key = _find_recipe_key(name, recipes)
    if not key or "prep_components" not in recipes[key]:
        return "missing", key
    return ("prep" if recipes[key]["prep_components"] else "none"), key


def _missing_prep_line(name: str, recipes: dict) -> str:
    url = _url_for_name(name, recipes)
    return f"No prep list for {name} yet" + (f" -- check the recipe: {url}" if url else ".")


def _build_prep_guide(plan_data: dict, today: date, recipes: dict, mode: str) -> dict:
    """The guide for a loaded plan as of `today` -- get_prep_guide finds the plan."""
    today_abbrev = _WD_TO_ABBREV[today.weekday()]  # "Sun", "Mon", …
    today_dow    = _ABBREV_TO_DOW[today_abbrev]    # Sun=0 … Sat=6
    if mode == "auto":
        mode = "weekly" if today_abbrev == "Sun" else "tonight"
    selected = _plan_day_names(plan_data)
    if not selected:
        return {"error": "Could not parse meals from plan.", "prep_guide": "", "mode": mode}

    with_prep, without_prep, missing = [], [], []

    # ── Tonight mode ──────────────────────────────────────────────────────────
    if mode == "tonight":
        # Tomorrow's 24h marinade has to start tonight, whatever tonight's dinner is.
        head_start = _tomorrow_head_start(selected, today_abbrev, recipes)
        tonight = selected.get(today_abbrev, [])
        blocks = []
        for name in tonight:
            status, key = _prep_status(name, recipes)
            if status == "placeholder":
                blocks.append(f"Nothing to prep tonight -- {name}.")
            elif status == "missing":
                missing.append(name)
                blocks.append(_missing_prep_line(name, recipes))
            elif status == "none":
                without_prep.append(name)
                blocks.append(f"No advance prep needed for {name} — cook as-is." + _swaps_text(recipes[key]))
            else:
                with_prep.append(name)
                lines = [f"Prep for tonight — {name}:"] + [f"- {p}" for p in _prep_steps(recipes[key])]
                if recipes[key].get("prep_notes"):
                    lines.append(f"Note: {recipes[key]['prep_notes']}")
                blocks.append("\n".join(lines) + _swaps_text(recipes[key]))
        if not blocks:
            blocks.append(f"No meal in the plan for today ({today_abbrev}).")
        guide = "\n\n".join(blocks) + ("\n" + "\n".join(head_start) if head_start else "")
        return {
            "prep_guide": guide,
            "mode": "tonight",
            "meal": " + ".join(tonight),
            "recipes_with_prep": with_prep,
            "recipes_without_prep": without_prep,
            "recipes_missing_prep": missing,
        }

    # ── Weekly mode ───────────────────────────────────────────────────────────
    # Only meals from today onward (past days are already cooked).
    prep_now, prep_dayof = [], []
    for day in DAYS_ORDER:
        days_until = _ABBREV_TO_DOW[day] - today_dow
        if day not in selected or days_until < 0:
            continue
        for name in selected[day]:
            status, key = _prep_status(name, recipes)
            if status == "missing":
                missing.append(name)
            elif status == "none":
                without_prep.append(name)
            if status != "prep":
                continue
            prep, notes = recipes[key]["prep_components"], recipes[key].get("prep_notes", "")
            entry = {"meal": name, "day": day, "prep": _prep_steps(recipes[key]), "notes": notes,
                     "swaps": swap_lines(recipes[key])}
            if day_before_note(name, recipes[key]) and days_until >= 1:
                entry["day"] = f"{day} — start {DAYS_ORDER[DAYS_ORDER.index(day) - 1]}"
            (prep_dayof if _recipe_is_dayof(prep, notes, recipes[key]) else prep_now).append(entry)

    header = "Sunday prep:" if today_abbrev == "Sun" else "What you can prep now:"
    sections: list[str] = []
    for title, entries in ((header, prep_now), ("\nDay-of only (timing-sensitive):", prep_dayof)):
        if not entries:
            continue
        sections.append(title)
        for e in entries:
            sections.append(f"\n{e['meal']} ({e['day']}):")
            sections += [f"  - {p}" for p in e["prep"]]
            if e["notes"]:
                sections.append(f"  Note: {e['notes']}")
            if e["swaps"]:
                sections.append(f"  Healthier swaps: {'; '.join(e['swaps'])}")
    if missing:
        sections.append("\nNo prep list yet (check the recipe):")
        sections += [f"  - {n}" + (f" {u}" if (u := _url_for_name(n, recipes)) else "") for n in missing]

    return {
        "prep_guide":           "\n".join(sections).lstrip("\n") if sections
                                else "No advance prep needed for the remaining meals this week.",
        "mode":                 "weekly",
        "recipes_with_prep":    [e["meal"] for e in prep_now + prep_dayof],
        "recipes_without_prep": without_prep,
        "recipes_missing_prep": missing,
    }


@mcp.tool()
def get_prep_guide(mode: str = "auto") -> dict:
    """
    On-demand prep guide for the current week's meal plan.

    mode:
      "auto"    — Sunday → "weekly"; any other day → "tonight"
      "weekly"  — what can be prepped right now for all remaining meals this week,
                  split into safe-to-prep-now vs. day-of-only (timing-sensitive)
      "tonight" — prep tasks for tonight's dinner only (every dish on a two-dish
                  night), plus tomorrow's long marinade if it must start tonight

    Food-safety classification (applied automatically):
    - day-of only if prep_notes sets a short limit ("day-of only", "max X hours",
      X ≤ 4), or a same-day / few-hours limit with nothing that keeps ahead
    - day-of only if recipe has citrus (lime/lemon) in ingredients AND a marination step
      (acid breaks down proteins if left too long)
    - day-of only if a prep component involves batter, dredge, or avocado/guacamole
    - everything else: safe to prep ahead

    A recipe never run through the prep classifier is listed as "no prep list
    yet" with its link -- never as "no prep needed".

    Works at any time without an active workflow. Reflects the actual current plan
    including any mid-week swaps.

    Returns:
        {
          "prep_guide":           str,   # formatted text ready to send
          "week_start":           str,   # "YYYY-MM-DD"
          "mode":                 str,   # resolved mode ("weekly" | "tonight")
          "recipes_with_prep":    list,  # names with prep_components
          "recipes_without_prep": list,  # classified: nothing to prep ahead
          "recipes_missing_prep": list,  # no prep data yet
        }
    """
    today = date.today()
    if not WEEKLYPLAN_DIR.exists():
        return {"error": "No meal plans found.", "prep_guide": "", "mode": mode}

    dated = []
    for f in WEEKLYPLAN_DIR.glob("mealplan_*.json"):
        try:
            dated.append((date.fromisoformat(f.stem.replace("mealplan_", "")), f))
        except ValueError:
            continue
    dated.sort(key=lambda x: x[0], reverse=True)
    # Plan filename is the Monday date; week starts Sunday (d-1). Allow d up to tomorrow
    # so Sunday is covered by the current week's plan rather than falling back to last week.
    plan_file = next((f for d, f in dated if d <= today + timedelta(days=1)), None)
    if not plan_file:
        return {"error": "No current meal plan found.", "prep_guide": "", "mode": mode}

    week_start_str = plan_file.stem.replace("mealplan_", "")
    try:
        plan_data = json.loads(plan_file.read_text())
    except Exception:
        return {"error": "Could not read meal plan.", "prep_guide": "", "week_start": week_start_str, "mode": mode}

    return {**_build_prep_guide(plan_data, today, _load_metadata(), mode), "week_start": week_start_str}


@mcp.tool()
def sync_atk_recipes(target: int = 5, dry_run: bool = False, collection: str = "") -> dict:
    """
    Sync ATK favorite collections into recipe_metadata.json.

    Pulls from your saved ATK collections in order:
      - "Try Out", "Sunday Dinner", "Dinners" (configured in config.json)
    Falls back to your top-rated ATK recipes if collections don't yield enough new entries.
    Skips any recipe already in recipe_metadata.json (dedup by URL and title).

    Imported recipes are written to the Dropbox agent_results queue
    (atk_agent_results.json). Open the Recipe Review UI /New tab to approve
    and add them to the collection. Classification (health, cuisine, ingredients)
    happens at add-time via the Review UI, not during this sync.

    After approving in the Review UI, run generate_github_pages_data.py and push.

    Args:
        target:     Max number of new recipes to import (default 5).
        dry_run:    If True, preview what would be imported without writing anything.
        collection: Restrict to one collection name (e.g. "Try Out"). Empty = all collections.

    Returns:
        {
          "added":   [str],   # recipe titles successfully added
          "count":   int,     # number added
          "dry_run": bool,
        }
    """
    import atk_agent
    added = atk_agent.sync_atk(
        target=target,
        dry_run=dry_run,
        collection_filter=collection or None,
    )
    return {
        "added":   added,
        "count":   len(added),
        "dry_run": dry_run,
    }


@mcp.tool()
def get_lunch_pick() -> dict:
    """
    Return the partner's current weekly lunch pick (name and URL).

    Returns:
        {"name": recipe_name, "url": github_pages_url, "status": "selected" | "none"}
        status is "none" if no pick has been made this week.
    """
    if not LUNCH_STATE_FILE.exists():
        return {"name": "", "url": "", "status": "none"}
    try:
        state = json.loads(LUNCH_STATE_FILE.read_text())
    except Exception:
        return {"name": "", "url": "", "status": "none"}

    if state.get("status") != "selected" or not state.get("current_pick"):
        return {"name": "", "url": "", "status": "none"}

    name = state["current_pick"]
    url = state.get("url", "")

    # Fallback: look up URL from metadata if not stored in state
    if not url:
        recipes = _load_metadata()
        key = _find_recipe_key(name, recipes)
        if key:
            url = _recipe_url(key, recipes[key])

    return {"name": name, "url": url, "status": "selected"}


@mcp.tool()
def get_lunch_suggestions(exclude: str = "") -> dict:
    """
    Return 3 lunch suggestions for the partner.

    Filters recipes tagged lunch_suitable or meal_type=="lunch", avoids anything
    eaten in the last 4 weeks. URLs are GitHub Pages clickable links.

    Args:
        exclude: Recipe name to skip (e.g. last week's pick).

    Returns:
        {"suggestions": [{"name": str, "url": str, "health": str}]}
    """
    import subprocess as _sp
    script = Path(__file__).parent.parent / "suggest_lunch.py"
    cmd = [sys.executable, str(script), "--json"]
    if exclude:
        cmd += ["--exclude", exclude]
    result = _sp.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return {"error": result.stderr.strip(), "suggestions": []}
    suggestions = json.loads(result.stdout)
    return {"suggestions": suggestions}


@mcp.tool()
def set_lunch_pick(recipe_name: str) -> dict:
    """
    Record the partner's lunch pick for the week.

    Writes to /Users/Shared/cooking-state/lunch_state.json. The shopping list
    generator reads this file and appends lunch ingredients dated Saturday
    (prep day before the Sunday cook).

    Args:
        recipe_name: Exact recipe name (or close match) from recipe_metadata.json.

    Returns:
        {"ok": bool, "recipe": str, "message": str}
    """
    data = json.loads(METADATA_PATH.read_text())
    recipes = data["recipes"]
    key = _find_recipe_key(recipe_name, recipes)
    if not key:
        return {"ok": False, "recipe": recipe_name, "message": f"Recipe not found: {recipe_name}"}

    base_url = _CONFIG.get("github_pages_base_url", "https://davidmallison.github.io/menubuilder-recipes")
    filename = recipes[key].get("filename", "")
    url = f"{base_url.rstrip('/')}/{filename.replace('.md', '')}" if filename else ""

    state: dict = {}
    if LUNCH_STATE_FILE.exists():
        try:
            state = json.loads(LUNCH_STATE_FILE.read_text())
        except Exception:
            state = {}

    first_week = not state.get("last_pick")
    state.update({
        "current_pick": key,
        "status":       "selected",
        "first_week":   first_week,
        "set_date":     date.today().isoformat(),
        "url":          url,
    })
    LUNCH_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    LUNCH_STATE_FILE.write_text(json.dumps(state, indent=2))

    return {"ok": True, "recipe": key, "message": f"Lunch pick set: {key}. Ingredients will be added to Saturday's shopping list."}


@mcp.tool()
def log_lunch_feedback(recipe: str, sentiment: str, note: str = "") -> dict:
    """
    Log the partner's feedback on last week's lunch and update tracking fields.

    Updates times_eaten_lunch and last_lunch_date in recipe_metadata.json.
    Clears current_pick from lunch_state.json after logging.

    Args:
        recipe:    Recipe name (from lunch_state or direct).
        sentiment: "liked" | "disliked" | "ok"
        note:      Optional freeform note.

    Returns:
        {"ok": bool, "recipe": str, "times_eaten_lunch": int}
    """
    data = json.loads(_metadata_file().read_text())
    recipes = data["recipes"]
    key = _find_recipe_key(recipe, recipes)
    if not key:
        return {"ok": False, "recipe": recipe, "times_eaten_lunch": 0}

    r = recipes[key]
    r["times_eaten_lunch"] = r.get("times_eaten_lunch", 0) + 1
    r["last_lunch_date"]   = date.today().isoformat()
    if note:
        r.setdefault("notes", "")
        r["notes"] = (r["notes"] + " " + note).strip()

    if sentiment == "disliked":
        r["lunch_suitable"] = False

    _metadata_file().write_text(json.dumps(data, indent=2))

    # Clear pick from state
    if LUNCH_STATE_FILE.exists():
        try:
            state = json.loads(LUNCH_STATE_FILE.read_text())
            state["status"]       = "logged"
            state["last_pick"]    = key
            state["current_pick"] = None
            LUNCH_STATE_FILE.write_text(json.dumps(state, indent=2))
        except Exception:
            pass

    return {"ok": True, "recipe": key, "times_eaten_lunch": r["times_eaten_lunch"]}


@mcp.tool()
def add_lunch_recipe_url(url: str, force_add: bool = False) -> dict:
    """
    Add a recipe URL the partner texted as a lunch recipe.

    Same intake as process_recipe_url (ATK logged-in fetch, ld+json, Haiku
    extraction fallback, naked-stub guard, health classification, intake
    checks, .md + publish), with the entry tagged meal_type "lunch" /
    lunch_suitable. A page without full ingredients + instructions is refused
    -- nothing is written.

    If the exact URL is already in the collection, that recipe is marked
    lunch_suitable instead of adding a duplicate. A similar-but-different
    recipe returns status "similar_exists"; call again with force_add=true
    once the user confirms it's a new recipe.

    Args:
        url: Full URL to the recipe page.
        force_add: Skip the similarity check.

    Returns:
        {"ok": bool, "recipe": str, "url": str, "message": str}
        (+ "status": "similar_exists" and "match_score" when a lookalike exists)
    """
    recipes = _load_metadata()
    fetched_data = (_fetch_atk_recipe(url) if _is_atk_url(url) else None) or _fetch_recipe_data(url)

    if not force_add:
        match = _find_similar_recipe((fetched_data or {}).get("title", ""), url, recipes)
        if match and match[1] == 1.0:
            name = match[0]
            if not recipes[name].get("lunch_suitable") and recipes[name].get("meal_type") != "lunch":
                recipes[name]["lunch_suitable"] = True
                _save_metadata(recipes)
            return {"ok": True, "recipe": name, "url": _url_for_name(name, recipes),
                    "message": f"'{name}' is already in the collection -- marked it for lunches."}
        if match:
            name, score = match
            return {"ok": False, "status": "similar_exists", "recipe": name, "match_score": score,
                    "url": _url_for_name(name, recipes),
                    "message": (f"Similar recipe already in collection: \"{name}\" ({score:.0%} match). "
                                "Ask the user: use the existing recipe, or add this as a new one? "
                                "If new: call add_lunch_recipe_url again with force_add=true.")}

    result = _full_recipe_add(url, fetched_data, lunch=True)
    if "error" in result:
        return {"ok": False, "recipe": "", "url": url, "message": result["error"]}

    title = result["title"]
    return {
        "ok":      True,
        "recipe":  title,
        "url":     _url_for_name(title, _load_metadata()),
        "message": f"Added '{title}' as a lunch recipe. It will be on the recipe site within a minute or two.",
    }


@mcp.tool()
def process_recipe_image(image_b64: str, mime_type: str = "image/jpeg",
                         source_note: str = "", force_add: bool = False) -> dict:
    """
    Extract a recipe from a photo (e.g. a cookbook page) and add it to the collection.

    Uses Claude vision to extract title, ingredients, and instructions from the image,
    then runs the same intake pipeline as process_recipe_url: similarity check,
    health classification, metadata write, and .md file creation.

    Args:
        image_b64:   Base64-encoded image bytes.
        mime_type:   MIME type (default: image/jpeg).
        source_note: Caption or context from the user, e.g. "Julia Child book, chicken fricassee".
                     Used for source attribution in the recipe .md file.
        force_add:   If True, skip similarity check and add even if a similar recipe exists.
                     Use this after the user confirms they want the new variety added.
                     Re-pass the same image_b64 from the original call.

    Returns when similar exists (status="similar_exists"):
        { status, recipe, match_score, message }

    Returns when added (status="added"):
        { status, recipe, health, time, needs_review, message }

    Returns on failure (status="error"):
        { status, error }
    """
    import anthropic as _anthropic

    client = _anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

    # 1. Vision extraction — Sonnet for complex OCR (cookbook layouts, small text)
    try:
        extraction = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=3000,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime_type,
                            "data": image_b64,
                        },
                    },
                    {
                        "type": "text",
                        "text": (
                            "Extract the complete recipe from this image. "
                            "Return valid JSON only with these keys:\n"
                            "  title: recipe name (string)\n"
                            "  ingredients: list of ingredient strings exactly as written "
                            "(e.g. '3 lbs chicken thighs', '1/2 cup dry white wine')\n"
                            "  instructions: list of instruction step strings\n"
                            "  time: total cook/prep time if shown (string, e.g. '1 hour 30 minutes')\n"
                            "  servings: serving size if shown (string)\n"
                            "  cuisine: cuisine type (string)\n"
                            "Return only the JSON object, no commentary."
                        ),
                    },
                ],
            }],
        )
        raw = extraction.content[0].text.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw.strip())
        fetched_data = json.loads(raw)
    except json.JSONDecodeError:
        return {"status": "error", "error": f"Vision extraction returned non-JSON: {raw[:300]!r}"}
    except Exception as e:
        return {"status": "error", "error": f"Vision extraction API error: {e}"}

    title = (fetched_data.get("title") or "").strip()
    if not title:
        return {"status": "error", "error": "Could not determine recipe title from image"}

    # Guard against a low-quality/partial vision extraction (blurry photo, cut-off
    # page, etc.) writing a naked stub. Filter blank entries before counting -- a
    # list can be non-empty while every element is "". See bug_recipe_intake_naked_stub_aug22.
    ingredients_clean  = [i.strip() for i in (fetched_data.get("ingredients") or []) if (i or "").strip()]
    instructions_clean = [i.strip() for i in (fetched_data.get("instructions") or []) if (i or "").strip()]
    if len(ingredients_clean) < 2 or len(instructions_clean) < 2:
        return {"status": "error", "error": (
            "Could not extract full ingredients/instructions from the image "
            "(photo may be blurry, cropped, or the recipe incomplete). Not adding a partial entry."
        )}
    fetched_data["ingredients"] = ingredients_clean
    fetched_data["instructions"] = instructions_clean

    # 2. Similarity check (title only — no URL for book recipes)
    recipes = _load_metadata()
    if not force_add:
        match = _find_similar_recipe(title, "", recipes)
        if match:
            existing_name, score = match
            return {
                "status": "similar_exists",
                "recipe": existing_name,
                "match_score": score,
                "message": (
                    f"Similar recipe already in collection: \"{existing_name}\" "
                    f"({score:.0%} match). Use the existing one, or confirm to add this new variety? "
                    "If adding new: call process_recipe_image again with force_add=true and the same image_b64."
                ),
            }

    # 3. Extract source credit from caption — look for "from <X>" pattern
    _source_credit = ""
    if source_note:
        _m = re.search(r'\bfrom\s+(.+?)(?:\s*[,:]|$)', source_note.strip(), re.IGNORECASE)
        if _m:
            _source_credit = _m.group(1).strip()

    # 4. Classify, write .md, and save metadata
    result = _classify_and_write(
        title, fetched_data,
        source_url="", source_name="",
        source_credit=_source_credit,
        needs_review=True,
        recipes=recipes,
    )
    return {
        "status": "added",
        "recipe": result["title"],
        "health": result["health"],
        "time": result["time"],
        "needs_review": True,
        "message": (
            f"Added '{result['title']}' to the collection ({result['health']}). "
            "Run generate_github_pages_data.py + push to publish to GitHub Pages."
        ),
    }


@mcp.tool()
def set_recipe_image(recipe_name: str, image_b64: str, mime_type: str = "image/jpeg") -> dict:
    """
    Store a user-submitted photo as the image for an existing recipe.

    Used when a user texts a photo of a cooked meal to Keanu with a caption like
    "photo of [meal name]". Fuzzy-matches recipe_name against the collection,
    saves the image to disk, and updates the 'image' field in recipe_metadata.json.

    The saved path is understood by the recipe review server's /api/img endpoint.

    Returns:
        status="updated":   { status, recipe, image_path, message }
        status="ambiguous": { status, candidates, message }
        status="not_found": { status, message }
        status="error":     { status, error }
    """
    import base64 as _b64

    recipes = _load_metadata()

    # 1. Fuzzy-match recipe name
    key = _find_recipe_key(recipe_name, recipes)
    if not key:
        candidates_lower = difflib.get_close_matches(
            recipe_name.lower(),
            [k.lower() for k in recipes],
            n=3, cutoff=0.5,
        )
        if candidates_lower:
            lower_to_key = {k.lower(): k for k in recipes}
            matched = [lower_to_key[c] for c in candidates_lower if c in lower_to_key]
            return {
                "status": "ambiguous",
                "candidates": matched,
                "message": (
                    f"No exact match for '{recipe_name}'. Did you mean: "
                    + ", ".join(f'"{m}"' for m in matched) + "?"
                ),
            }
        return {
            "status": "not_found",
            "message": f"No recipe found matching '{recipe_name}'.",
        }

    # 2. Decode and save image
    RECIPE_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", key)
    ext = "jpg" if any(x in mime_type for x in ("jpeg", "jpg")) else mime_type.split("/")[-1]
    image_path = RECIPE_IMAGES_DIR / f"{slug}.{ext}"

    try:
        image_bytes = _b64.standard_b64decode(image_b64)
        image_path.write_bytes(image_bytes)
    except Exception as e:
        return {"status": "error", "error": f"Failed to save image: {e}"}

    # 3. Update metadata
    recipes[key]["image"] = str(image_path)
    _save_metadata(recipes)

    return {
        "status": "updated",
        "recipe": key,
        "image_path": str(image_path),
        "message": f"Photo saved as image for '{key}'.",
    }


_SANDBOXED_PATHS = ("WEEKLYPLAN_DIR", "FEEDBACK_CURRENT_FILE", "ACTIVITY_FILE", "OUTBOX_DIR",
                    "PENDING_FILE", "LUNCH_STATE_FILE", "MENU_QUEUE_FILE", "RECIPES_DIR",
                    "RECIPE_IMAGES_DIR", "CONDIMENTS_PATH")
_PROD_PATHS: dict = {}


def _point_paths_at(test_dir: Optional[Path]) -> None:
    """Test mode moves every production path this module writes under test_dir
    (None restores them). Code that checks _TEST_DIR itself was never the whole
    story: on Dec 14 2026 a test run texted the partner and rewrote
    feedback_current.json. intake_checks' condiment paths move too."""
    import intake_checks
    g = globals()
    if not _PROD_PATHS:
        _PROD_PATHS.update({n: g[n] for n in _SANDBOXED_PATHS})
        _PROD_PATHS["ic.CONDIMENTS_PATH"] = intake_checks.CONDIMENTS_PATH
        _PROD_PATHS["ic.CONDIMENTS_DIR"] = intake_checks.CONDIMENTS_DIR
    if test_dir is None:
        for n in _SANDBOXED_PATHS:
            g[n] = _PROD_PATHS[n]
        intake_checks.CONDIMENTS_PATH = _PROD_PATHS["ic.CONDIMENTS_PATH"]
        intake_checks.CONDIMENTS_DIR = _PROD_PATHS["ic.CONDIMENTS_DIR"]
        return
    state = test_dir / "state"
    state.mkdir(parents=True, exist_ok=True)
    (test_dir / "weeklyplan").mkdir(exist_ok=True)
    (test_dir / "recipes").mkdir(exist_ok=True)
    g.update({
        "WEEKLYPLAN_DIR": test_dir / "weeklyplan",
        "FEEDBACK_CURRENT_FILE": test_dir / "weeklyplan" / "feedback_current.json",
        "ACTIVITY_FILE": test_dir / "menu_activity.json",
        "OUTBOX_DIR": test_dir / "outbox",
        "PENDING_FILE": test_dir / "menu_feedback_pending.json",
        "LUNCH_STATE_FILE": state / "lunch_state.json",
        "MENU_QUEUE_FILE": test_dir / "menu_queue.json",
        "RECIPES_DIR": test_dir / "recipes",
        "RECIPE_IMAGES_DIR": test_dir / "recipe_images",
        "CONDIMENTS_PATH": test_dir / "condiments.json",
    })
    if not CONDIMENTS_PATH.exists() and _PROD_PATHS["CONDIMENTS_PATH"].exists():
        CONDIMENTS_PATH.write_text(_PROD_PATHS["CONDIMENTS_PATH"].read_text())
    intake_checks.CONDIMENTS_PATH = CONDIMENTS_PATH
    intake_checks.CONDIMENTS_DIR = test_dir / "condiments"


@mcp.tool()
def set_test_mode(enabled: bool) -> dict:
    """
    Enable or disable sandboxed test mode for the planning workflow.

    When enabled:
    - All file writes go to test_output/ in the project directory
    - recipe_metadata.json is copied to test_output/recipe_metadata_test.json
      (re-copied fresh each time test mode goes from off to on; enabling while
      already on keeps the copy so an in-progress test isn't wiped)
    - App launches (WeeklyShoppingList.app, WeeklyMealCalendar.app) are suppressed
    - SMS/outbox messages are suppressed (plan summary logged to stderr instead)
    - PENDING_FILE is not cleared

    When disabled:
    - All I/O reverts to production paths
    - test_output/ data is left in place (call cleanup_test_data() to wipe it)

    Args:
        enabled: True to enable test mode, False to disable.

    Returns:
        {"ok": True, "mode": "test"|"production", "test_dir": str (when enabled)}
    """
    global _TEST_DIR
    if enabled:
        test_dir = _env_test_dir() or MENUBUILDER_DIR / "test_output"
        test_dir.mkdir(parents=True, exist_ok=True)
        # MENUBUILDER_TEST_DIR keeps the copies across processes: each bridge
        # call is a fresh process, and re-copying would drop recipes an earlier
        # call added.
        fresh = _TEST_DIR is None and not _env_test_dir()
        test_copy = test_dir / "recipe_metadata_test.json"
        if fresh or not test_copy.exists():
            test_copy.write_text(METADATA_PATH.read_text())
        inv_path_str = _CONFIG.get("inventory_path", "")
        if inv_path_str:
            inv_test_copy = test_dir / "inventory_test.json"
            if fresh or not inv_test_copy.exists():
                inv_source = Path(inv_path_str)
                if inv_source.exists():
                    inv_test_copy.write_text(inv_source.read_text())
        _TEST_DIR = test_dir
        _point_paths_at(test_dir)
        return {"ok": True, "mode": "test", "test_dir": str(test_dir)}
    else:
        _TEST_DIR = None
        _point_paths_at(None)
        return {"ok": True, "mode": "production"}


@mcp.tool()
def cleanup_test_data() -> dict:
    """
    Wipe test_output/ data and reset test mode to disabled.

    Removes test_output/weeklyplan/, test_output/menu_activity.json, and
    test_output/menu_queue.json.
    Leaves test_output/recipe_metadata_test.json in place (re-copied fresh
    the next time set_test_mode(True) is called).

    Returns:
        {"ok": True, "cleaned": [list of paths removed]}

    With MENUBUILDER_TEST_DIR set, that directory is cleaned instead, its
    recipe/inventory copies are re-made from production, and test mode stays
    on -- turning it off there would point the rest of the call at real files.
    """
    import shutil
    global _TEST_DIR
    _TEST_DIR = None
    _point_paths_at(None)

    test_dir = _env_test_dir() or MENUBUILDER_DIR / "test_output"
    removed = []
    if _env_test_dir():
        for name in ("recipe_metadata_test.json", "inventory_test.json"):
            if (test_dir / name).exists():
                (test_dir / name).unlink()
                removed.append(str(test_dir / name))

    weeklyplan = test_dir / "weeklyplan"
    if weeklyplan.exists():
        shutil.rmtree(weeklyplan)
        removed.append(str(weeklyplan))

    activity = test_dir / "menu_activity.json"
    if activity.exists():
        activity.unlink()
        removed.append(str(activity))

    queue = test_dir / "menu_queue.json"
    if queue.exists():
        queue.unlink()
        removed.append(str(queue))

    if _env_test_dir():
        set_test_mode(True)  # fresh copies, still sandboxed
    return {"ok": True, "cleaned": removed}


@mcp.tool()
def send_partner_recipe_batch() -> dict:
    """
    Pick 5 fresh recipe candidates from the idea queue (favoring quick cook
    times, since the partner is time-focused) and build a text + review link for
    Keanu to send her. Excludes anything already in the collection or sent
    in a prior batch.

    Callable by both David and the partner (idea_submitters) via the SMS bridge —
    the caller is responsible for actually sending the returned "message"
    text (this tool does not send iMessages itself, that only works from
    inside the sms-assistant process).

    Returns:
        {"batch_id": "...", "picks": [...], "review_url": "...", "message": "..."}
        or {"error": "queue_empty"} if there's nothing fresh to send.
    """
    import pick_partner_batch
    batch = pick_partner_batch.generate_batch()
    if batch is None:
        return {"error": "queue_empty"}

    base_url = _CONFIG.get("review_ui_base_url", "").rstrip("/")
    review_url = f"{base_url}/?batch={batch['batch_id']}"

    lines = [
        f"{i+1}. {p['title']}" + (f" ({p['time']})" if p["time"] else "")
        for i, p in enumerate(batch["picks"])
    ]
    message = (
        f"{len(batch['picks'])} new recipe idea{'s' if len(batch['picks']) != 1 else ''} "
        "to look through when you get a sec:\n"
        + "\n".join(lines)
        + f"\n{review_url}"
    )

    return {
        "batch_id": batch["batch_id"],
        "picks": batch["picks"],
        "review_url": review_url,
        "message": message,
    }


@mcp.tool()
def refresh_partner_recipe_queue(notify_handle: str) -> dict:
    """
    Kick off a fresh idea-queue refresh (all 6 recipe agents) in the
    background, then text notify_handle a new partner batch once it finishes.

    Returns almost instantly rather than waiting for the refresh -- the SMS
    bridge that calls this has a 60s timeout, but fill_menu_ideas.py takes
    much longer than that. The actual work happens in a detached worker
    process (refresh_partner_queue_worker.py) that this function spawns and
    does not wait for; that worker writes the resulting batch straight into
    Keanu's outbox spool when it's done, with no callback into this process
    or Keanu's needed.

    Args:
        notify_handle: iMessage handle to text once the refresh finishes and
                       produces a batch. Passed in by Keanu at call time --
                       The partner's number lives in its config, not here.

    Returns:
        {"status": "started"} once the background worker is launched, or
        {"status": "already_running"} if a refresh is already in flight.
    """
    if _TEST_DIR:
        return {"status": "skipped_test_mode"}  # background agent run + texts the partner
    lock_path = Path("/Users/Shared/cooking-state/partner_refresh.lock")

    if lock_path.exists():
        try:
            pid = int(lock_path.read_text().strip())
            os.kill(pid, 0)  # raises if not alive (or not ours to signal)
            return {"status": "already_running"}
        except ProcessLookupError:
            pass  # stale lock, dead pid -- fall through and clean it up
        except PermissionError:
            # process exists, just owned by a different account -- still
            # running, don't clobber someone else's in-flight refresh
            return {"status": "already_running"}
        except (ValueError, OSError):
            pass  # unreadable/garbage lock file -- treat as stale
        lock_path.unlink(missing_ok=True)

    worker = MENUBUILDER_DIR / "refresh_partner_queue_worker.py"
    log_path = MENUBUILDER_DIR / "refresh_partner_queue.log"
    with open(log_path, "a") as log_f:
        proc = subprocess.Popen(
            [sys.executable, str(worker), notify_handle],
            cwd=str(MENUBUILDER_DIR),
            start_new_session=True,
            stdout=log_f,
            stderr=subprocess.STDOUT,
        )

    lock_path.write_text(str(proc.pid))
    try:
        lock_path.chmod(0o666)
    except Exception:
        pass

    return {"status": "started"}


def _env_test_dir() -> Optional[Path]:
    """MENUBUILDER_TEST_DIR=<dir>: every process starts in test mode on that
    directory, keeping its copies between calls. For callers (Keanu's bridge)
    that start a fresh process per tool call."""
    d = os.environ.get("MENUBUILDER_TEST_DIR", "").strip()
    return Path(d) if d else None


class _StubAnthropic:
    """MENUBUILDER_LLM_STUB=<file.json>: model calls return canned text instead
    of calling the API. The file maps the calling function's name to its answer
    (a string, or JSON that is sent as text), e.g. {"_claude_swap":
    [{"day": "Mon", "to": "Pasta e Fagioli"}], "_classify_partner_reply":
    "swap_request"}. Re-read on every call. A function with no entry gets an
    exception, which every caller already treats as "model unavailable"."""

    def __init__(self, *args, **kwargs):
        self.messages = self

    def create(self, **kwargs):
        import types
        caller = sys._getframe(1).f_code.co_name
        answers = json.loads(Path(os.environ["MENUBUILDER_LLM_STUB"]).read_text())
        if caller not in answers:
            raise RuntimeError(f"MENUBUILDER_LLM_STUB has no answer for {caller}")
        ans = answers[caller]
        text = ans if isinstance(ans, str) else json.dumps(ans)
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text=text)],
            stop_reason="end_turn",
            usage=types.SimpleNamespace(input_tokens=0, output_tokens=0))


if _env_test_dir():
    set_test_mode(True)
if os.environ.get("MENUBUILDER_LLM_STUB"):
    import anthropic as _anthropic_mod
    _anthropic_mod.Anthropic = _StubAnthropic


if __name__ == "__main__":
    mcp.run()
