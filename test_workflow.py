#!/usr/bin/env python3
"""
test_workflow.py — Sandboxed end-to-end test of the planning workflow.

Calls workflow functions directly (no MCP transport) against test_output/
so no production data is touched: no metadata writes, no plan files, no
shopping CSV, no app launches, no SMS.

Usage:
    python3 test_workflow.py                  # full workflow run
    python3 test_workflow.py --keep           # leave test_output in place after run
    python3 test_workflow.py --week 2026-07-07  # plan for a specific week
"""

import argparse
import importlib.util as _ilu
import json
import sys
from datetime import date
from pathlib import Path

# Import the server module directly by file path (avoids mcp package conflict)
PROJECT = Path(__file__).parent
_spec = _ilu.spec_from_file_location("menu_server", PROJECT / "mcp" / "menu_server.py")
srv = _ilu.module_from_spec(_spec)
sys.modules["menu_server"] = srv
_spec.loader.exec_module(srv)

# No real API calls from tests unless --live-llm: they cost money on every
# run. Tests that need a model answer mock anthropic.Anthropic themselves.
if "--live-llm" not in sys.argv:
    import anthropic as _anthropic

    class _NoLiveAPI:
        """Constructing a client is fine (some modules do it at import); any
        call through it raises."""
        def __init__(self, *args, **kwargs):
            pass

        def __getattr__(self, name):
            return self

        def __call__(self, *args, **kwargs):
            raise RuntimeError("test_workflow: real API calls are off (pass --live-llm)")

        def create(self, *args, **kwargs):
            raise RuntimeError("test_workflow: real API calls are off (pass --live-llm)")
    _anthropic.Anthropic = _NoLiveAPI

# ── Helpers ───────────────────────────────────────────────────────────────────

_COLOR = sys.stdout.isatty()
def _c(code, s): return f"\033[{code}m{s}\033[0m" if _COLOR else s
def OK(s):   return _c("92", f"  OK  {s}")
def FAIL(s): return _c("91", f" FAIL {s}")
def INFO(s): return _c("2",  f"      {s}")


def _check(label, cond, detail=""):
    if cond:
        print(OK(label))
    else:
        print(FAIL(label))
        if detail:
            print(INFO(detail))
    return cond


passed = 0
failed = 0


def check(label, cond, detail=""):
    global passed, failed
    ok = _check(label, cond, detail)
    if ok:
        passed += 1
    else:
        failed += 1
    return ok


def check_dish_gate():
    """Pure-function checks for _text_names_specific_dish — no setup needed."""
    cases = [
        ("force pork belly for Sunday", True),
        ("swap to use country ribs", True),
        ("we've had too much chicken this week", False),
        ("prefer ideas", False),
        ("Cuisine open, let's use pork belly, country ribs, chicken", True),
    ]
    for text, expected in cases:
        got = srv._text_names_specific_dish(text)
        check(f"_text_names_specific_dish({text!r})", got == expected, f"got {got}, want {expected}")


def check_named_dish_placement():
    """
    A dish the direction names gets a night of its own, even against a full
    pool of other candidates, and get_meal_suggestions reports the day.
    Tested directly (bypassing _resolve_named_dishes/the model). Nov 22 2026:
    "red curry pasta one night" got Red Curry Shrimp because named dishes
    were only a pool-wide boost.
    """
    recipes = srv._load_metadata()
    target = next(
        (name for name, meta in recipes.items()
         if meta.get("times_cooked", 0) > 0
         and meta.get("status") not in ("disliked", "ignored")
         and not meta.get("recommend_hold")
         and not meta.get("needs_review")
         and str(meta.get("meal_type", "")).strip().lower() not in ("lunch", "weekend")),
        None,
    )
    if target is None:
        check("named dish gets a night", False, "no eligible cooked weeknight recipe to test with")
        return
    cand = [{"name": f"Zz Recipe {i}", "cuisine": f"C{i}", "health": "Heart-Healthy",
             "protein": "chicken", "minutes": 30, "time_str": "30 minutes", "is_quick": True,
             "meal_type": "Weeknight", "times_cooked": 1, "score": 0.0}
            for i in range(40)]
    selected, _ = srv._select_meals(cand, [], None, named_dishes=[target])
    days = [d for d, n in selected.items() if n == target]
    check("named dish gets exactly one night", len(days) == 1, f"target={target!r} selected={selected}")
    check("named dish lands on a weeknight", bool(days) and days[0] not in ("Sat", "Sun"),
          f"days={days}")

    words = srv._dish_words("mix it up, with red curry pasta one night", keep_proteins=True)
    check("filler dropped from dish words", words == ["red", "curry", "pasta"], f"got {words}")


def check_selection_variety():
    """Picks spread across the whole pool, proven meals included. The old
    52-week age bonus put every never-cooked recipe ~90 points ahead of any
    proven one and _pick() took the top 3 -- proven meals were never picked."""
    from unittest import mock
    cand = []
    for i in range(80):
        new = i % 2 == 0
        c = {"name": f"Zz Recipe {i}", "cuisine": f"C{i}", "health": "Heart-Healthy",
             "minutes": 30, "is_quick": True, "meal_type": "Weeknight", "protein": f"p{i}",
             "times_cooked": 0 if new else 3, "age_weeks": 999 if new else 10, "med_inspired": True}
        c["score"] = srv.cs.candidate_score(c)
        cand.append(c)
    picks = []
    with mock.patch.object(srv, "_load_menu_queue", return_value=[]):
        for _ in range(26):
            selected, _ = srv._select_meals(cand, [], None)
            picks += [n for n in selected.values() if n.startswith("Zz")]
    proven = sum(1 for n in picks if int(n.split()[-1]) % 2)
    check("selection: proven recipes get picked", proven >= len(picks) // 5, f"{proven}/{len(picks)}")
    check("selection: picks spread across the pool", len(set(picks)) >= 50, f"{len(set(picks))} distinct")
    check_direction_keeps_filters()
    check_cuisine_name_joined()
    check_planner_real_data()


def check_planner_real_data(weeks=60):
    """The planner on the REAL collection with the directions David actually
    sends. Dec 13 2026: any direction let untagged recipes skip the cooldown --
    the Nov randomness fix had only been measured with no direction. Offline,
    seeded, no model calls (requested dishes aren't passed, so nothing parses)."""
    import collections
    import random as _random
    from unittest import mock
    recipes = srv._load_metadata()
    eligible = {c["name"] for c in srv._load_candidates()}
    fam_of = {n: (lambda c: srv._CUISINE_FAMILY_MAP.get(c, c))(srv.resolve_cuisine(r, default=""))
              for n, r in recipes.items()}
    state = _random.getstate()
    _random.seed(20261213)
    results = {}
    try:
        with mock.patch.object(srv, "_load_menu_queue", return_value=[]):
            for d in ("", "don't care", "something new", "chimichurri pork chops plus random variety"):
                counts, cooled, crowded = collections.Counter(), set(), 0
                for _ in range(weeks):
                    sel, _q = srv._select_meals(srv._load_candidates(), [], d or None)
                    names = srv._planned(sel)
                    counts.update(names)
                    cooled |= {n for n in names if n not in eligible and n != "Going Out to Eat"}
                    fams = collections.Counter(fam_of.get(n, "") for n in names)
                    crowded += any(v > 2 for f, v in fams.items() if f)
                results[d] = (counts, cooled, crowded)
    finally:
        _random.setstate(state)
    base = len(results[""][0])
    for d, (counts, cooled, crowded) in results.items():
        label = d or "(none)"
        top, top_n = counts.most_common(1)[0]
        check(f"planner real data [{label}]: no recipe on cooldown/recently cooked",
              not cooled, ", ".join(sorted(cooled)[:5]))
        check(f"planner real data [{label}]: max 2 per cuisine family", crowded == 0, f"{crowded}/{weeks} weeks")
        # Dec 19 2026: relaxed from 1/3 to 2/5 while the healthy pool is thin on
        # fish/turkey/beef (the protein brake keeps reaching for those few; the
        # 3-week cooldown caps real repeats at ~1 in 4). Restore to weeks // 3
        # once the collection is built up -- backlog "Healthy pool: build up".
        check(f"planner real data [{label}]: no recipe in over two fifths of weeks",
              top_n <= weeks * 2 // 5, f"{top!r} in {top_n}/{weeks} weeks")
        check(f"planner real data [{label}]: variety close to no direction",
              len(counts) >= 0.75 * base, f"{len(counts)} distinct vs {base} with no direction")


def check_med_week(weeks=150):
    """Mediterranean-inspired week (Dec 19 2026): at most one cheat night, a
    salad night, protein labels read through the swaps."""
    import random as _random
    from unittest import mock
    # Synthetic: cheat dishes score best, yet only one gets in; when only cheat
    # dishes are left the week still fills (last-resort relax).
    def cand(i, med, salad=False):
        c = {"name": f"Zm {i}", "cuisine": f"C{i}", "health": "Heart-Healthy", "minutes": 30,
             "is_quick": True, "meal_type": "Weeknight", "protein": f"p{i}", "times_cooked": 1,
             "med_inspired": med, "is_salad": salad}
        c["score"] = -50.0 if not med else 0.0
        return c
    pool = [cand(i, i >= 20, salad=(i == 30)) for i in range(60)]
    meta = {c["name"]: {"med_inspired": c["med_inspired"], "is_salad": c["is_salad"]} for c in pool}
    worst, salads = 0, 0
    with mock.patch.object(srv, "_load_menu_queue", return_value=[]), \
         mock.patch.object(srv, "_load_metadata", return_value=meta):
        for _ in range(40):
            sel, _q = srv._select_meals(pool, [], None)
            names = srv._planned(sel)
            worst = max(worst, sum(1 for n in names if not meta[n]["med_inspired"]))
            salads += "Zm 30" in names
        only_cheat = [cand(i, False) for i in range(10)]
        sel, _q = srv._select_meals(only_cheat, [], None)
    check("med week: one cheat night at most, even when cheats score best", worst <= 1, f"max {worst}")
    check("med week: the salad night is filled when a salad is eligible", salads == 40, f"{salads}/40")
    check("med week: an all-cheat pool still fills the week", len(srv._planned(sel)) == 7, str(sel))

    # Real collection
    recipes = srv._load_metadata()
    state = _random.getstate()
    _random.seed(20261219)
    over, no_salad = 0, 0
    try:
        with mock.patch.object(srv, "_load_menu_queue", return_value=[]):
            for _ in range(weeks):
                names = srv._planned(srv._select_meals(srv._load_candidates(), ["wed", "thu"], None)[0])
                over += sum(1 for n in names if recipes[n].get("med_inspired") is not True) > 1
                no_salad += not any(recipes[n].get("is_salad") for n in names)
    finally:
        _random.setstate(state)
    check("med week (real data): never more than one cheat night", over == 0, f"{over}/{weeks} weeks")
    check("med week (real data): every week has a salad night", no_salad == 0, f"{no_salad}/{weeks} weeks")

    sopa = {"ingredients_raw": ["1 pound ground beef", "6 cups chicken broth"],
            "healthy_swaps": [{"swap": "Turkey", "replace": "ground beef",
                               "with": {"name": "lean ground turkey", "quantity": "1", "unit": "pound"}}]}
    check("protein label reads the swapped ingredients", srv.cs.recipe_protein("Zz Sopa", sopa) == "Turkey",
          srv.cs.recipe_protein("Zz Sopa", sopa))
    check("side dishes never enter the dinner pool",
          not srv.cs.load_candidates({"Zz Side": {"status": "active", "side_dish": True, "ingredients_raw": ["x"]}},
                                     adult_names=set(), garden_herbs=[], inventory_items=[])[0])


def check_protein_labels():
    """Protein groups come from ingredients, not titles (Dec 15 2026): titles
    called Dal Tadka "Other" and Pasta with Sausage Ragu "Pasta/Veg"."""
    rp = srv.cs.recipe_protein
    cases = [
        ("Dal Tadka", {"ingredients_raw": ["1 cup toor dal", "2 cups chicken or vegetable broth",
                                           "1 tsp fish sauce"]}, "Vegetarian"),
        ("Pasta with Sausage Ragu", {"ingredients_raw": ["1 lb rigatoni", "1 lb Italian sausage"]}, "Pork"),
        ("Linguine with Pancetta", {"ingredients_raw": ["1 lb linguine", "4 oz pancetta"]}, "Pork"),
        ("Braised Chicken Thighs with Bacon", {"ingredients_raw": ["4 bacon slices", "8 chicken thighs"]},
         "Chicken"),
        ("Spicy Beef Bulgogi", {"ingredients_raw": ["2 tbsp soy sauce", "1/4 cup gochugaru"]}, "Beef"),
        ("Palak Paneer Wraps", {"ingredients_raw": ["1 lb paneer, cut into fish finger-sized pieces"]},
         "Vegetarian"),
        ("Tan Tan Ramen", {"ingredients_raw": ["8 oz ground pork (or any other ground meat)"]}, "Pork"),
        ("Goat Cheese Tart", {"ingredients_raw": ["4 oz goat cheese", "1 sheet puff pastry"]}, "Vegetarian"),
        ("Celery Soup", {"ingredients_raw": ["4 celery ribs", "1 onion"]}, "Vegetarian"),
        ("Creamy White Bean Stroganoff", {"ingredients_raw": [
            "1 lb mixed mushrooms", "2 (15-oz) cans cannellini beans",
            "2 tsp mushroom, beef, or chicken stock base"]}, "Vegetarian"),
        ("Beef Stew", {"ingredients_raw": ["2 lbs beef chuck, cubed", "4 cups beef broth"]}, "Beef"),
        ("Pan-Seared Flounder", {"ingredients_raw": ["6 skinless flounder fillets", "10 oz cherry tomatoes"]},
         "Fish"),
        ("Mystery Dish", {}, "Other"),
    ]
    for name, meta, want in cases:
        got = rp(name, meta)
        check(f"protein label: {name} -> {want}", got == want, f"got {got}")


def check_swap_reason_groups():
    """Every keyword a swap reason can name matches real recipes. Before Dec 15
    2026 "pasta"/"noodle" mapped to a label no recipe had (0 matches) and
    "salmon" mapped to Fish, which left out every Salmon-labeled recipe."""
    recipes = srv._load_metadata()
    cands = srv._load_candidates()
    for kw, group in srv._REASON_PROTEIN_MAP:
        n = sum(srv._in_reason_group(c, group, recipes) for c in cands)
        check(f"swap reason '{kw}' matches recipes", n > 0, f"{group}: {n}")
    salmon = {"name": "Zz Salmon", "protein": "Salmon"}
    check("swap reason: salmon counts as fish", srv._in_reason_group(salmon, "Fish", {}))
    check("swap reason: salmon counts as seafood", srv._in_reason_group(salmon, "Seafood", {}))
    pasta = {"name": "Zz Dinner", "protein": "Pork"}
    meta = {"Zz Dinner": {"ingredients_raw": ["1 lb rigatoni", "1 lb sausage"]}}
    check("swap reason: rigatoni dish counts as pasta", srv._in_reason_group(pasta, "Pasta", meta))
    side = {"Zz Dinner": {"ingredients_raw": ["4 chicken thighs", "orzo, for serving"]}}
    check("swap reason: pasta only for serving isn't a pasta dish",
          not srv._in_reason_group(pasta, "Pasta", side))


def check_protein_balance(weeks=150):
    """On the real collection, chicken no longer fills most of the week and
    every week has a vegetarian night. Before Dec 15 2026: 4.5 chicken a week,
    3+ chicken in 96% of weeks, and nothing guaranteed a vegetarian dinner."""
    import collections
    import random as _random
    from unittest import mock
    recipes = srv._load_metadata()
    state = _random.getstate()
    _random.seed(20261215)
    chicken, heavy, no_veg = 0, 0, 0
    try:
        with mock.patch.object(srv, "_load_menu_queue", return_value=[]):
            for _ in range(weeks):
                sel, _q = srv._select_meals(srv._load_candidates(), [], None)
                p = collections.Counter(srv._get_protein(n, recipes) for n in srv._planned(sel))
                chicken += p["Chicken"]
                heavy += p["Chicken"] >= 4
                no_veg += p["Vegetarian"] == 0
    finally:
        _random.setstate(state)
    check("protein balance: chicken averages 3 or fewer nights", chicken / weeks <= 3.0,
          f"{chicken / weeks:.2f}/week")
    check("protein balance: 4+ chicken nights is rare", heavy <= weeks // 10, f"{heavy}/{weeks} weeks")
    check("protein balance: every week has a vegetarian night", no_veg == 0, f"{no_veg}/{weeks} weeks without")


def check_cuisine_name_joined():
    """ATK sends one joined string ("Chinese, Asia"); intake keeps one known cuisine."""
    from plan_utils import cuisine_name
    fam = {"Chinese": "Asian", "Mexican": "Mexican", "American": "American"}
    cases = [("Chinese, Asia", "Chinese"), ("Mexican, American, Latin America & Caribbean, US & Canada", "Mexican"),
             ("Southwest (Tex-Mex), American", "American"), (["Chinese", "Taiwanese"], "Chinese"),
             ("Fusion", "Fusion"), ("", ""), (None, "")]
    bad = [(v, cuisine_name(v, known=fam), want) for v, want in cases if cuisine_name(v, known=fam) != want]
    check("cuisine_name: joined strings reduced to one known cuisine", not bad, str(bad))


def check_direction_keeps_filters():
    """Any direction ("something new") used to (a) match every recipe with no
    cuisine, since "" is in every string, and (b) inject never-tried recipes the
    filters had rejected. Dec 13 2026: Quick Green Chicken Chili, swapped out
    Nov 29, came back on decline cooldown; Shrimp Piccata was in every week."""
    from unittest import mock
    check("direction: empty cuisine matches nothing",
          not srv._direction_matches_cuisine("", "something new")
          and not srv._direction_matches_cuisine("Mexican", ""), "")
    check("direction: a real cuisine still matches", srv._direction_matches_cuisine("Mexican", "something mexican"))
    cand = [{"name": f"Zz Recipe {i}", "cuisine": "" if i < 5 else f"C{i}", "health": "Heart-Healthy",
             "minutes": 30, "is_quick": True, "meal_type": "Weeknight", "protein": f"p{i}",
             "times_cooked": 1, "score": 0.0, "med_inspired": True} for i in range(60)]
    cooled = {"Zz Cooled Untried": {"status": "active", "times_cooked": 0, "meal_type": "Weeknight",
                                    "health": "Heart-Healthy", "time": "30 minutes",
                                    "last_declined_date": date.today().isoformat()}}
    picks = []
    with mock.patch.object(srv, "_load_menu_queue", return_value=[]), \
         mock.patch.object(srv, "_load_metadata", return_value=cooled):
        for _ in range(30):
            selected, _ = srv._select_meals(cand, [], "something new")
            picks += list(selected.values())
    check("direction: nothing outside the filtered pool is picked",
          all(n.startswith("Zz Recipe") for n in picks), f"{sorted(set(picks) - {c['name'] for c in cand})}")
    untagged = sum(1 for n in picks if int(n.split()[-1]) < 5)
    check("direction: untagged recipes get no head start", untagged <= len(picks) * 0.25,
          f"{untagged}/{len(picks)} picks from the 5 untagged of 60")


def check_current_plan_file():
    """A plan finalized Saturday shows as this week right away; a week with its
    own plan keeps it through Saturday; with no current or upcoming plan,
    nothing -- an ended week is never "this week" (Dec 6 2026)."""
    import tempfile
    from plan_utils import current_plan_file
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        check("current plan: no files -> None", current_plan_file(d, date(2026, 11, 14)) is None)
        for name in ("mealplan_2026-11-02.json", "mealplan_2026-11-16.json", "mealplan_2026-11-16_feedback.json"):
            (d / name).write_text("{}")
        cases = [
            (date(2026, 11, 14), "mealplan_2026-11-16.json"),  # Sat, gap week: upcoming, not 2 weeks stale
            (date(2026, 11, 15), "mealplan_2026-11-16.json"),  # Sun, first day of the week
            (date(2026, 11, 7), "mealplan_2026-11-02.json"),   # Sat with its own plan: keep it
            (date(2026, 11, 4), "mealplan_2026-11-02.json"),   # midweek
            (date(2026, 11, 30), None),  # planning Sunday, nothing current/upcoming: not last week
        ]
        for today, want in cases:
            got = current_plan_file(d, today)
            check(f"current plan on {today}", (got and got.name) == want, f"got {got and got.name}")

        # get_current_plan with no current plan shows the draft, labeled, not last week
        from unittest import mock
        with mock.patch.object(srv, "WEEKLYPLAN_DIR", d), \
             mock.patch.object(srv, "_load_activity", return_value={
                 "state": "awaiting_partner_signoff", "week_start": "2026-12-07",
                 "selected_meals": {"Mon": "Draft Dish"}}):
            res = srv.get_current_plan()  # d holds only Nov 2026 plans: all ended
        check("get_current_plan: planning Sunday returns the draft as not_finalized",
              res.get("found") is False and res.get("status") == "not_finalized"
              and res.get("week_start") == "2026-12-06" and res.get("selected_meals") == {"Mon": "Draft Dish"},
              str(res))


def check_needs_review_excluded():
    """A needs_review recipe (e.g. instructions cut off mid-recipe) must never
    reach the candidate pool. Pure filter call on an in-memory dict -- no I/O."""
    base = {"status": "active", "times_cooked": 0, "last_cooked_date": None,
            "health": "Heart-Healthy", "meal_type": "Weeknight", "time": "30 minutes",
            "cuisine": "Italian", "ingredients_raw": ["1 lb chicken"], "instructions": ["Cook it."]}
    recipes = {"Zz Clean Recipe": dict(base), "Zz Flagged Recipe": dict(base, needs_review=True)}
    candidates, _ = srv.cs.load_candidates(recipes, adult_names=set(), garden_herbs=[], inventory_items=[])
    names = {c["name"] for c in candidates}
    check("load_candidates keeps clean recipe", "Zz Clean Recipe" in names, f"{names}")
    check("load_candidates drops needs_review recipe", "Zz Flagged Recipe" not in names, f"{names}")


def check_eating_out_reconcile():
    """A "going out" note recorded after meals were picked must still win at finalize."""
    act = {"schedule_notes": ["Going out Sunday \u2014 no dinner needed", "Kid soccer Monday 5:00-6:30 PM"],
           "selected_meals": {"Sun": "Chicken Cacciatore", "Mon": "Some Recipe"}}
    changed = srv._reconcile_eating_out(act)
    check("reconcile: out-note overrides picked recipe", act["selected_meals"]["Sun"] == "Going Out to Eat" and changed == ["Sun"], f"{act}")
    check("reconcile: unrelated day untouched", act["selected_meals"]["Mon"] == "Some Recipe")
    act2 = {"schedule_notes": ["Going out Sunday"], "selected_meals": {"Sun": "Real Recipe"}, "eating_out_overrides": ["Sun"]}
    check("reconcile: later swap_meal override respected", srv._reconcile_eating_out(act2) == [] and act2["selected_meals"]["Sun"] == "Real Recipe")


def check_eating_out_day_lists():
    """A comma list of days in one out-note marks every day, not just the last."""
    out = srv._parse_eating_out_days("", ["Thursday, Friday, and Saturday are going out to eat — no dinner needed"])
    check("eating out: comma day list all marked", sorted(out) == ["Fri", "Sat", "Thu"], f"{out}")
    out = srv._parse_eating_out_days("", ["Going out Friday, kid soccer practice Monday 5:00-6:30 PM"])
    check("eating out: separate fact after a comma stays out", out == ["Fri"], f"{out}")
    out = srv._parse_eating_out_days("", ["Going out for lemon chicken somewhere"])
    check("eating out: day names match whole words only", out == [], f"{out}")


def check_home_dish_nights():
    """Nights the notes already decide are kept: exact recipe used, anything else
    kept in the user's words, lookalikes offered but never picked."""
    from unittest import mock
    recipes = {
        "Rotisserie Leg of Lamb": {"status": "active", "filename": "Rotisserie_Leg_of_Lamb.md",
                                   "health": "Moderate", "time": "2 hours"},
        "Air-Fryer Marinated Pork Gyros": {"status": "active", "filename": "Air-Fryer_Marinated_Pork_Gyros.md",
                                           "health": "Moderate", "time": "40 minutes"},
    }
    sel, notes = srv._resolve_home_dishes({"Sun": "rotisserie leg of lamb", "Mon": "gyros from the lamb leftovers"}, recipes)
    check("home dish: exact name uses the recipe", sel["Sun"] == "Rotisserie Leg of Lamb", f"{sel}")
    check("home dish: other wording kept as given", sel["Mon"] == "gyros from the lamb leftovers", f"{sel}")
    check("home dish: recipe shown back with its link", "Rotisserie_Leg_of_Lamb" in notes[0], f"{notes}")

    with mock.patch("anthropic.Anthropic", side_effect=AssertionError("no LLM call expected")):
        got = srv._parse_home_dish_days(["Going out Thursday", "busy week"])
    check("home dish: no day outside out-notes -> no LLM call", got == {}, f"{got}")

    fake = mock.MagicMock()
    fake.messages.create.return_value.content = [mock.MagicMock(text='{"Sun": "rotisserie lamb", "Xyz": "bad"}')]
    with mock.patch("anthropic.Anthropic", return_value=fake):
        got = srv._parse_home_dish_days(["Sunday: rotisserie lamb. Thursday going out"])
    check("home dish: model reading kept, bad days dropped", got == {"Sun": "rotisserie lamb"}, f"{got}")

    cand = [{"name": f"Zz Recipe {i}", "cuisine": f"C{i}", "health": "Heart-Healthy", "score": i,
             "minutes": 30, "is_quick": True, "meal_type": "Weeknight", "protein": f"p{i}"} for i in range(10)]
    with mock.patch.object(srv, "_load_menu_queue", return_value=[]):
        selected, _ = srv._select_meals(cand, [], None, eating_out_days=["Thu"],
                                        home_dishes={"Sun": "rotisserie lamb", "Thu": "ignored"})
    check("home dish: night kept in selection", selected.get("Sun") == "rotisserie lamb", f"{selected}")
    check("home dish: eating out still wins its night", selected.get("Thu") == "Going Out to Eat", f"{selected}")

    with mock.patch.object(srv, "_load_metadata", return_value=recipes), \
         mock.patch("anthropic.Anthropic", side_effect=Exception("offline")):
        plan = srv._build_plan_json({"Sun": "Rotisserie Leg of Lamb", "Mon": "gyros from the lamb leftovers",
                                     "Thu": "Going Out to Eat"}, date(2026, 11, 2), [])
    by_day = {m["day"]: m for m in plan["meals"]}
    check("plan: own-words night has no health/time/link",
          by_day["Mon"]["health"] == "" and by_day["Mon"]["time"] == "" and by_day["Mon"]["url"] == "", f"{by_day['Mon']}")
    check("plan: own-words night isn't called going out", "going out" not in by_day["Mon"]["reminder"].lower(), f"{by_day['Mon']}")
    check("plan: going-out night keeps its reminder", by_day["Thu"]["reminder"].startswith("Going out"), f"{by_day['Thu']}")
    check("plan: decided recipe night is a normal recipe", by_day["Sun"]["health"] == "Moderate", f"{by_day['Sun']}")


def check_recipe_title_decoding():
    """Fetched titles/ingredients are HTML-decoded and filenames drop punctuation."""
    from unittest import mock
    from recipe_md import recipe_filename
    page = ('<script type="application/ld+json">{"@type": "Recipe", "name": "Lamb With Lemon, Rosemary, &amp; Garlic",'
            ' "recipeIngredient": ["1 cup salt &amp; pepper"], "recipeInstructions": ["Mix &amp; cook."]}</script>')
    resp = mock.MagicMock(text=page)
    with mock.patch("recipe_fetch.httpx.get", return_value=resp):
        data = srv._fetch_recipe_data("https://example.com/lamb")
    check("fetch: title HTML-decoded", data["title"] == "Lamb With Lemon, Rosemary, & Garlic", f"{data}")
    check("fetch: ingredients + steps HTML-decoded",
          data["ingredients"] == ["1 cup salt & pepper"] and data["instructions"] == ["Mix & cook."], f"{data}")
    check("filename: punctuation dropped", recipe_filename(data["title"]) == "Lamb_With_Lemon_Rosemary_Garlic.md",
          recipe_filename(data["title"]))


def check_condiment_titles():
    """A dish served with/in a sauce is a dinner, not a condiment for condiments.json."""
    import fill_menu_ideas
    import suggest_meals
    for fn in (fill_menu_ideas._is_condiment, suggest_meals._is_condiment):
        mod = fn.__module__
        check(f"{mod}: sauce title is a condiment", fn("Red Enchilada Sauce") and fn("Nước Chấm Dipping Sauce"))
        check(f"{mod}: dish 'with ... Sauce' is a dinner", not fn("Cheese Ravioli with Pumpkin Cream Sauce"))
        check(f"{mod}: dish 'in Sauce' is a dinner", not fn("Neapolitan Braciole in Sauce"))


def check_sms_links(candidates, selected):
    """Pre-finalize texts carry a link after each recipe; finalized text is just the site link."""
    check("get_meal_suggestions candidates carry url",
          all(c.get("url") for c in candidates), f"{[c['name'] for c in candidates if not c.get('url')]}")
    urls = srv._selected_meal_urls(selected, srv._load_metadata())
    check("selected_meal_urls parallel to selected_meals",
          all(len(urls[d]) == len(srv._day_meals(v)) for d, v in selected.items()), f"{urls}")
    check("Going Out to Eat has no url", srv._selected_meal_urls({"Sun": "Going Out to Eat"}, {}) == {"Sun": [""]})

    import send_menu_partner as smp
    msg = smp.format_message([
        {"day": "Mon 10/19", "recipe": "A", "urls": ["https://x/A"]},
        {"day": "Tue 10/20", "recipe": ["B", "C"], "urls": ["https://x/B", "https://x/C"]},
        {"day": "Wed 10/21", "recipe": "Going Out to Eat", "urls": [""]},
    ])
    check("approval text: url line follows recipe",
          "Mon: A\nhttps://x/A\n" in msg, msg)
    check("approval text: multi-recipe day joined, one url line each",
          "Tue: B + C\nhttps://x/B\nhttps://x/C\n" in msg, msg)
    check("approval text: no blank url line", "Wed: Going Out to Eat\n\nAll good?" in msg, msg)

    site = srv._CONFIG.get("review_ui_base_url", "").rstrip("/")
    check("finalized text is Plan ready + site link only", srv._plan_ready_text() == f"Plan ready! {site}",
          srv._plan_ready_text())


def check_partner_classify_and_chmod():
    """classify_partner_reply gates reply capture with no side effects; chmod never aborts a write."""
    cases = [
        ("https://www.americastestkitchen.com/recipes/9801-slow-cooker-chicken-tortilla-soup", "unclear"),
        ("Can we do this on Tuesday https://example.com/recipe", "swap_request"),
        ("Looks good ", "approve"),
    ]
    for text, want in cases:
        got = srv.classify_partner_reply(text)
        check(f"classify_partner_reply({text[:40]!r})", got == want, f"got {got}, want {want}")

    import os as _os
    from unittest import mock
    with mock.patch.object(_os, "chmod", side_effect=PermissionError(1, "Operation not permitted")):
        try:
            srv._chmod_shared("/nonexistent")
            ok = True
        except PermissionError:
            ok = False
    check("_chmod_shared swallows non-owner PermissionError", ok)


def check_intake_checks():
    """Offline checks for intake_checks.py (no API calls) -- Miso Chicken, Oct 2026:
    a 24h marinade hidden from `time`, and a sub-recipe the .md never linked."""
    import intake_checks as ic
    from candidate_scoring import parse_minutes
    from recipe_md import build_recipe_md

    e = {"time": "25 minutes"}
    ic.apply_advance_prep(e, {"hours": 24.0, "label": "marinating", "evidence": ""})
    check("advance prep: wait appended to time", e["time"] == "25 minutes plus 24 hours marinating", e["time"])
    check("advance prep: parse_minutes reads active time only", parse_minutes(e["time"]) == 25)
    check("advance prep: blocks quick pick", ic.is_quick_blocked(e))
    check("advance prep: buy a day ahead", ic.buy_ahead_days(e) == 1)
    check("no advance prep: not blocked", not ic.is_quick_blocked({}) and ic.buy_ahead_days({}) == 0)
    check("advance prep: no keyword -> no LLM call, None",
          ic.detect_advance_prep("T", ["Sear the chicken.", "Serve."]) is None)

    missing = ic.unresolved_homemade(
        ["5 Tbsp Homemade All-Purpose Miso Sauce", "1 cup homemade or store-bought broth", "Homemade hummus"],
        ["All-Purpose Miso Sauce"])
    check("homemade: only unlinked, no-alternative lines flagged", missing == ["Homemade hummus"], missing)

    md = build_recipe_md("T", ["5 Tbsp Homemade All-Purpose Miso Sauce"], ["x"],
                         condiments={"All-Purpose Miso Sauce": "https://u/All-Purpose_Miso_Sauce"})
    check("md: sub-recipe linked in ingredient line",
          "- 5 Tbsp Homemade [All-Purpose Miso Sauce](https://u/All-Purpose_Miso_Sauce)" in md, md)
    check("md: Make first line", "**Make first:** [All-Purpose Miso Sauce]" in md, md)

    # Synthetic recipe -- test_output/recipe_metadata_test.json is a stale copy
    # that only refreshes when deleted, so don't depend on what's in it.
    from unittest import mock
    fake = {"Miso Chicken": {
        "ingredients": [{"name": "chicken thighs", "quantity": "5", "unit": "pieces", "category": "Proteins"}],
        "condiment_deps": ["All-Purpose Miso Sauce"],
        "advance_prep_hours": 24.0,
    }}
    sauce = [{"name": "red miso", "quantity": "1", "unit": "cup", "category": "Pantry/Asian"},
             {"name": "mirin", "quantity": "1", "unit": "cup", "category": "Pantry/Asian"}]
    with mock.patch.object(srv, "_load_metadata", return_value=fake), \
         mock.patch.object(srv, "_condiment_ingredients", return_value=sauce), \
         mock.patch.object(srv, "LUNCH_STATE_FILE", Path("/nonexistent")):
        csv = srv._build_shopping_csv({"Tue": "Miso Chicken"}, date(2026, 10, 26))
    check("shopping: sub-recipe ingredients expanded", "red miso" in csv and "mirin" in csv, csv)
    check("shopping: 24h marinade dated the day before", "2026-10-26" in csv and "2026-10-27" not in csv, csv)

    # A night with two dishes (set_night add) is a list -- generate_shopping_list
    # crashed on it (Dec 15 2026, found by Keanu's contract test).
    two = {"Bulgogi": {"ingredients": [{"name": "flank steak", "quantity": "1", "unit": "lb", "category": "Proteins"}]},
           "Kimchi Rice": {"ingredients": [{"name": "kimchi", "quantity": "1", "unit": "cup", "category": "Produce"}]}}
    with mock.patch.object(srv, "_load_metadata", return_value=two), \
         mock.patch.object(srv, "LUNCH_STATE_FILE", Path("/nonexistent")):
        res = srv.generate_shopping_list({"Mon": ["Bulgogi", "Kimchi Rice", "Not A Recipe"]}, "2030-01-07")
    out = Path(res.get("shopping_path", "/nonexistent"))
    body = out.read_text() if out.exists() else ""
    check("shopping: two-dish night lists both recipes",
          "flank steak" in body and "kimchi" in body and res.get("skipped_recipes") == ["Not A Recipe"], f"{res} {body}")
    check("shopping: test-mode CSV stays in the sandbox", srv._TEST_DIR is not None and srv._TEST_DIR in out.parents, str(out))
    out.unlink(missing_ok=True)

    long_wait = {"time": "25 minutes plus 24 hours marinating", "advance_prep_hours": 24.0,
                 "prep_components": ["Marinate chicken 24 hours"]}
    recipes = {"Miso Chicken": long_wait, "Lemon Chicken": {"time": "30 minutes"},
               "Bulgogi": {"time": "20 minutes", "advance_prep_hours": 2.0}}
    check("day-before note: 24h wait",
          ic.day_before_note("Miso Chicken", long_wait) == "Start Miso Chicken tonight (needs 24 hours marinating)")
    check("day-before note: short wait stays same-day", ic.day_before_note("Bulgogi", recipes["Bulgogi"]) == "")
    info = [{"day": "Mon", "title": "Lemon Chicken", "reminder": "Start at 5:30"},
            {"day": "Tue", "title": "Miso Chicken", "reminder": "Start at 5:35"},
            {"day": "Wed", "title": "Bulgogi", "reminder": ""}]
    srv._add_day_before_reminders(info, recipes)
    check("reminder: marinade start lands on the day before",
          info[0]["reminder"] == "Start Miso Chicken tonight (needs 24 hours marinating). Start at 5:30", info[0])
    check("reminder: cook day unchanged", info[1]["reminder"] == "Start at 5:35", info[1])
    first = [{"day": "Sun", "title": "Miso Chicken", "reminder": ""}]
    srv._add_day_before_reminders(first, recipes)
    check("reminder: first night flags the head start on its own day",
          first[0]["reminder"].startswith("Needs a head start: Miso Chicken"), first[0])
    head = srv._tomorrow_head_start({"Mon": "Lemon Chicken", "Tue": "Miso Chicken"}, "Mon", recipes)
    check("prep guide: tonight mode shows tomorrow's marinade",
          head[:2] == ["\nFor tomorrow: Start Miso Chicken tonight (needs 24 hours marinating).",
                       "- Marinate chicken 24 hours"], head)
    check("prep guide: nothing extra when tomorrow has no long wait",
          srv._tomorrow_head_start({"Tue": "Miso Chicken", "Wed": "Bulgogi"}, "Tue", recipes) == [])


def check_github_sync():
    """Publish spool: Keanu (allisonbot) queues, the davidallison LaunchAgent publishes."""
    import json as _json
    import stat
    import tempfile
    from unittest import mock

    import github_sync as gs

    with mock.patch.object(srv, "request_publish") as rp:
        srv._publish(["X.md"])
    check("publish: test mode never queues", not rp.called)

    with tempfile.TemporaryDirectory() as tmp:
        spool = Path(tmp) / "publish_requests"
        with mock.patch.object(gs, "publish_requests_dir", return_value=spool):
            gs.request_publish(["/a/b/Miso_Chicken.md"], [])
            gs.request_publish(["Miso_Chicken.md", "Other.md"], ["All-Purpose_Miso_Sauce.md"])
            gs.request_publish([], [])
            files = sorted(spool.glob("*.json"))
            check("publish: one request file per non-empty call", len(files) == 2, [f.name for f in files])
            check("publish: request file world-writable (cross-account)",
                  stat.S_IMODE(files[0].stat().st_mode) == 0o666, oct(files[0].stat().st_mode))
            check("publish: paths reduced to filenames",
                  _json.loads(files[0].read_text())["recipes"] == ["Miso_Chicken.md"])
            with mock.patch.object(gs, "publish", return_value=True) as pub:
                gs.main()
            args = pub.call_args.args if pub.called else ()
            check("publish: drain merges requests without duplicates",
                  args[:2] == (["Miso_Chicken.md", "Other.md"], ["All-Purpose_Miso_Sauce.md"]), args)
            check("publish: drained requests removed", not list(spool.glob("*.json")))


# ── Main test ─────────────────────────────────────────────────────────────────

def check_swap_activation():
    """meal_swap.execute_swap activating a recipe writes a complete entry and runs
    intake checks (Oct 2026: it wrote naked entries and skipped run_intake_checks).
    Fully mocked -- no plan files, metadata, or publish spool touched."""
    import meal_swap as ms
    from unittest import mock

    idea = {"status": "idea", "health": "Heart-Healthy", "source": "Test Kitchen",
            "source_url": "https://example.com/miso", "title_en": None, "notes": "keep me",
            "time": "25 minutes", "ingredients_raw": ["2 lb chicken thighs", "1/2 cup miso"],
            "instructions": ["Marinate the chicken 24 hours.", "Roast at 425F."]}
    store = {"recipes": {"Zzz Miso Chicken": dict(idea), "Old Dinner": {"status": "active"}}}
    saved, published = [], []

    def fake_checks(title, entry, url="", name=""):
        entry["time"] += " plus 24 hours marinating"
        entry["advance_prep_hours"] = 24.0
        return [Path("Miso_Sauce.md")]

    import tempfile
    plan_file = Path(tempfile.mkdtemp()) / "mealplan_2026-10-26.json"
    plan_file.write_text(json.dumps({"meals": [{"day": "Tue", "title": "Old Dinner"}]}))
    patches = [
        mock.patch.object(ms, "_parse_day_to_date", return_value=date(2026, 10, 27)),
        mock.patch.object(ms, "_week_ended", return_value=False),  # fixture week is in the past
        mock.patch.object(ms, "_find_week_files", return_value=(plan_file, Path("/x/s.csv"))),
        mock.patch.object(ms, "_load_metadata", side_effect=lambda: json.loads(json.dumps(store))),
        mock.patch.object(ms, "_save_metadata", side_effect=lambda d: saved.append(json.loads(json.dumps(d)))),
        mock.patch.object(ms, "_create_recipe_md", return_value=Path("/x/r.md")),
        mock.patch.object(ms, "run_intake_checks", side_effect=fake_checks),
        mock.patch.object(ms, "request_publish", side_effect=lambda r, c=(): published.append(([Path(x).name for x in r], [Path(x).name for x in c]))),
        mock.patch.object(ms, "request_gui_launch"),
    ] + [mock.patch.object(ms, f) for f in ("_rebuild_shopping_csv", "_update_meal_plan_json",
                                              "_recompute_balance", "_update_reminder_line",
                                              "_refresh_day_before_notes", "_log_swap_to_feedback")]
    for pt in patches:
        pt.start()
    try:
        bad = ms.execute_swap("Tue 10/27", "Old Dinner",
                              incoming_content={"title": "Zzz Stub", "ingredients": ["1 egg"], "instructions": []})
        check("swap: content without instructions refused", not bad["success"] and not saved, str(bad))

        ask = ms.execute_swap("Tue 10/27", "Old Dinner", incoming_name="Zzz Miso Chicken")
        check("swap: typed name asks first, changes nothing",
              ask["message"] == "needs_confirmation" and ask["options"][0]["recipe"] == "Zzz Miso Chicken"
              and not saved, str(ask))
        res = ms.execute_swap("Tue 10/27", "Old Dinner", incoming_name="Zzz Miso Chicken", confirmed=True)
        check("swap: idea activates from its stored content", res["success"], str(res))
        e = saved[0]["recipes"]["Zzz Miso Chicken"] if saved else {}
        check("swap: entry has ingredients_raw + instructions",
              e.get("ingredients_raw") == idea["ingredients_raw"] and e.get("instructions") == idea["instructions"], str(e))
        check("swap: intake checks applied", e.get("advance_prep_hours") == 24.0
              and e.get("time") == "25 minutes plus 24 hours marinating", str(e))
        check("swap: idea fields preserved", e.get("notes") == "keep me"
              and e.get("source_url") == "https://example.com/miso" and e.get("status") == "active", str(e))
        check("swap: meal_type from active time", e.get("meal_type") == "Weeknight", str(e))
        check("swap: condiment md published", published == [(["Zzz_Miso_Chicken.md"], ["Miso_Sauce.md"])], str(published))
    finally:
        for pt in patches:
            pt.stop()


def check_test_mode_refresh():
    """set_test_mode re-copies production metadata on off->on, keeps it on on->on."""
    copy = srv._TEST_DIR / "recipe_metadata_test.json"
    raw = json.loads(copy.read_text())
    raw["recipes"]["Zzz Stale Marker"] = {"status": "active"}
    copy.write_text(json.dumps(raw))
    srv.set_test_mode(True)
    check("test mode: re-enable while on keeps test copy",
          "Zzz Stale Marker" in json.loads(copy.read_text())["recipes"])
    srv.set_test_mode(False)
    srv.set_test_mode(True)
    fresh = json.loads(copy.read_text())["recipes"]
    prod = json.loads(srv.METADATA_PATH.read_text())["recipes"]
    check("test mode: off->on re-copies production metadata",
          "Zzz Stale Marker" not in fresh and len(fresh) == len(prod), f"{len(fresh)} vs {len(prod)}")


def check_not_cooked_phrases():
    """log_meal_feedback skip wording: 'not made' was missed 2026-11-29."""
    skipped = ["Quick Green Chicken Chili: not made", "never made it", "wasn\u2019t made",
               "skipped", "didn't get to it", "never got to it", "not_cooked", "didnt make it"]
    cooked = ["kids didn't eat it", "great", "disliked: too salty", "already logged"]
    check("not-cooked phrases detected",
          all(srv._is_not_cooked(f) for f in skipped),
          str([f for f in skipped if not srv._is_not_cooked(f)]))
    check("cooked-but-flopped feedback still logs as cooked",
          not any(srv._is_not_cooked(f) for f in cooked),
          str([f for f in cooked if srv._is_not_cooked(f)]))


def check_add_to_menu_queue():
    """add_to_menu_queue writes the test-dir queue in Review UI entry format."""
    qfile = srv._TEST_DIR / "menu_queue.json"
    prod_queue = srv._PROD_PATHS.get("MENU_QUEUE_FILE", srv.MENU_QUEUE_FILE)  # srv's name points into the sandbox
    prod_before = prod_queue.read_text() if prod_queue.exists() else None
    qfile.unlink(missing_ok=True)
    recipes = srv._load_metadata()
    title = next(k for k, v in recipes.items() if v.get("status") == "active")
    r = srv.add_to_menu_queue(title=title.upper(), day="wednesday")
    check("queue: added with canonical title + normalized day",
          r.get("status") == "added" and r.get("title") == title and r.get("day") == "Wed", str(r))
    entry = json.loads(qfile.read_text())["queue"][0]
    check("queue: entry format matches Review UI",
          set(entry) == {"title", "added_date", "day"} and entry["added_date"] == date.today().isoformat(),
          str(entry))
    r = srv.add_to_menu_queue(title=title)
    check("queue: re-add keeps day, reports already_queued",
          r.get("status") == "already_queued" and r.get("day") == "Wed" and len(r["queue"]) == 1, str(r))
    r = srv.add_to_menu_queue(title=title, day="Fri")
    check("queue: re-add with day updates it", r.get("day") == "Fri", str(r))
    check("queue: unknown title -> not_found",
          srv.add_to_menu_queue(title="Zzz No Such Recipe").get("error") == "not_found")
    check("queue: bad day -> invalid_day",
          srv.add_to_menu_queue(title=title, day="Sunny").get("error") == "invalid_day")
    prod_after = prod_queue.read_text() if prod_queue.exists() else None
    check("queue: production menu_queue.json untouched", prod_before == prod_after)
    qfile.unlink(missing_ok=True)


def check_lunch_test_mode():
    """add_lunch_recipe_url goes through the full intake: complete entry tagged for
    lunch, a thin page is refused, an exact URL already in the collection is reused.
    Writes the test copy in test mode, not production."""
    from unittest import mock
    full = {"title": "Zzz Test Lunch Bowl", "time": "20 minutes", "servings": "2", "cuisine": "",
            "ingredients": ["1 cup rice", "1 cucumber"], "instructions": ["Cook rice.", "Top with cucumber."]}
    thin = {"title": "Zzz Thin Lunch", "time": "", "servings": "", "cuisine": "",
            "ingredients": ["1 cup rice"], "instructions": [""]}
    common = [mock.patch.object(srv, "_fetch_atk_recipe", return_value=None),
              mock.patch.object(srv, "RECIPES_DIR", srv._TEST_DIR),
              mock.patch.object(srv, "run_intake_checks", return_value=[]),
              mock.patch("anthropic.Anthropic", side_effect=Exception("offline"))]
    for pt in common:
        pt.start()
    try:
        with mock.patch.object(srv, "_fetch_recipe_data", return_value=full):
            res = srv.add_lunch_recipe_url("https://example.com/zzz-lunch")
        check("lunch intake ok in test mode", res.get("ok"), str(res))
        e = srv._load_metadata().get("Zzz Test Lunch Bowl", {})
        check("lunch intake: complete entry", e.get("ingredients_raw") == full["ingredients"]
              and e.get("instructions") == full["instructions"], str(e))
        check("lunch intake: tagged for lunch", e.get("meal_type") == "lunch" and e.get("lunch_suitable")
              and e.get("times_eaten_lunch") == 0 and "needs_review" not in e, str(e))
        check("lunch intake: production metadata untouched",
              "Zzz Test Lunch Bowl" not in json.loads(srv.METADATA_PATH.read_text())["recipes"])

        with mock.patch.object(srv, "_fetch_recipe_data", return_value=thin), \
             mock.patch.object(srv.httpx, "get", side_effect=Exception("blocked")):
            res = srv.add_lunch_recipe_url("https://example.com/zzz-thin")
        check("lunch intake: thin page refused, nothing written",
              not res.get("ok") and "Zzz Thin Lunch" not in srv._load_metadata(), str(res))

        recipes = srv._load_metadata()
        name, entry = next((k, v) for k, v in recipes.items() if v.get("source_url") and v.get("status") == "active"
                           and not v.get("lunch_suitable") and v.get("meal_type") != "lunch")
        with mock.patch.object(srv, "_fetch_recipe_data", return_value=None):
            res = srv.add_lunch_recipe_url(entry["source_url"])
        check("lunch intake: exact URL reuses the existing recipe",
              res.get("ok") and res.get("recipe") == name and srv._load_metadata()[name].get("lunch_suitable")
              and len(srv._load_metadata()) == len(recipes), str(res))
    finally:
        for pt in common:
            pt.stop()
        (srv._TEST_DIR / "Zzz_Test_Lunch_Bowl.md").unlink(missing_ok=True)


def check_cut_swap():
    """Chicken cut rule (Oct 2026): when breasts vs thighs doesn't matter, the recipe
    lists both with each cut's doneness and marinating time. Offline -- the model
    verdict is faked."""
    from unittest import mock
    import intake_checks as ic
    from plan_utils import canonical_ing
    cand = ic._cut_swap_candidate
    check("cut: single boneless cut is a candidate",
          cand("Thai Salad", ["1 lb rice", "4 boneless, skinless chicken breasts", "2 limes"]) == 1)
    check("cut: title naming the cut isn't", cand("Crispy Chicken Thighs", ["2 lb chicken thighs"]) is None)
    check("cut: bone-in isn't", cand("Roast", ["4 bone-in, skin-on chicken thighs"]) is None)
    check("cut: already lists both isn't", cand("X", ["1 lb chicken breasts or thighs"]) is None)
    check("cut: cutlets aren't", cand("X", ["4 chicken breast cutlets"]) is None)
    check("cut: no LLM call for a non-candidate",
          ic.detect_cut_swap("Beef Stew", ["2 lb chuck"], ["Brown it."]) is None)

    verdict = {"swappable": True, "reason": "", "index": 0, "shop_quantity": "1.5", "shop_unit": "pounds",
               "new_ingredient": "1 1/2 pounds boneless, skinless chicken breasts or thighs",
               "step_changes": [{"index": 0, "text": "Marinate breasts 30 minutes to 2 hours, thighs up to 8 hours."},
                                {"index": 2, "text": "Grill to 160 degrees for breasts or 175 degrees for thighs."}]}
    base = {"ingredients_raw": ["1 1/2 pounds boneless, skinless chicken breasts", "2 limes"],
            "instructions": ["Marinate 30 minutes to 2 hours.", "Heat grill.", "Grill to 160 degrees."],
            "ingredients": [{"name": "boneless skinless chicken breasts", "quantity": "1.5", "unit": "pounds",
                             "category": "Proteins"}]}
    e = json.loads(json.dumps(base))
    check("cut: verdict applied", ic.apply_cut_swap(e, verdict))
    check("cut: ingredient line + changed steps only",
          e["ingredients_raw"][0] == verdict["new_ingredient"] and e["instructions"][1] == "Heat grill."
          and e["instructions"][0].startswith("Marinate breasts") and "175" in e["instructions"][2], str(e))
    check("cut: shopping name lists both", e["ingredients"][0]["name"] == ic.SWAPPED_CHICKEN_NAME
          and canonical_ing(e["ingredients"][0]["name"]) == "boneless skinless chicken breasts or thighs")
    e = json.loads(json.dumps(base))
    check("cut: bad step index changes nothing",
          not ic.apply_cut_swap(e, {**verdict, "step_changes": [{"index": 9, "text": "x"}]}) and e == base)
    check("cut: line without both cuts changes nothing",
          not ic.apply_cut_swap(e, {**verdict, "new_ingredient": "1 lb chicken thighs"}) and e == base)
    check("cut: cut_locked recipe left alone", not ic.apply_cut_swap({**e, "cut_locked": True}, verdict))
    check("cut: not swappable changes nothing", not ic.apply_cut_swap(e, {**verdict, "swappable": False}))

    # Intake writes the .md and entry from the rewritten fields.
    def fake_structured(prompt, schema, client=None, effort="low"):
        return {k: v for k, v in verdict.items() if k != "index"} if schema is ic._CUT_SCHEMA else None
    data = {"title": "Zzz Lime Chicken", "time": "30 minutes", "cuisine": "",
            "ingredients": base["ingredients_raw"], "instructions": base["instructions"]}
    with mock.patch.object(ic, "_structured", side_effect=fake_structured), \
         mock.patch.object(srv, "RECIPES_DIR", srv._TEST_DIR), \
         mock.patch("anthropic.Anthropic", side_effect=Exception("offline")):
        srv._classify_and_write("Zzz Lime Chicken", data, "", "")
    e = srv._load_metadata().get("Zzz Lime Chicken", {})
    md = (srv._TEST_DIR / "Zzz_Lime_Chicken.md").read_text()
    check("cut: intake entry rewritten", e.get("ingredients_raw", [""])[0] == verdict["new_ingredient"]
          and e.get("instructions", [""])[0].startswith("Marinate breasts"), str(e))
    check("cut: intake .md rewritten", "breasts or thighs" in md and "175 degrees" in md, md)
    (srv._TEST_DIR / "Zzz_Lime_Chicken.md").unlink(missing_ok=True)


def check_prep_guide():
    """Prep guide (Dec 15 2026): two-dish nights dropped, "cook as-is" for recipes
    never classified, same-day shrimp under prep-now, get_prep_guide not an MCP tool."""
    import asyncio
    from unittest import mock
    recipes = {
        "Zzz Bulgogi":  {"prep_components": ["Slice steak", "Make marinade"], "prep_notes": "marinade keeps 2 days"},
        "Zzz Rice":     {"ingredients_raw": ["2 cups rice"]},            # never classified
        "Zzz Salad":    {"prep_components": [], "prep_notes": ""},       # classified: nothing ahead
        "Zzz Shrimp":   {"prep_components": ["Peel shrimp"],
                         "prep_notes": "Prepared shrimp should be cooked the same day."},
    }
    plan = {"meals": [
        {"day": "Mon", "title": "Zzz Bulgogi + Zzz Rice",
         "paired_recipes": [{"title": "Zzz Bulgogi"}, {"title": "Zzz Rice"}]},
        {"day": "Tue", "title": "Zzz Salad"},
        {"day": "Wed", "title": "Going Out to Eat"},
        {"day": "Thu", "title": "Zzz Shrimp"},
    ]}
    monday = date(2030, 1, 7)
    with mock.patch.object(srv, "_url_for_name", return_value="https://x/Zzz_Rice"):
        t = srv._build_prep_guide(plan, monday, recipes, "auto")
        w = srv._build_prep_guide(plan, monday, recipes, "weekly")
        tue = srv._build_prep_guide(plan, date(2030, 1, 8), recipes, "tonight")
        wed = srv._build_prep_guide(plan, date(2030, 1, 9), recipes, "tonight")
    g = t["prep_guide"]
    check("prep: auto on a weekday is tonight", t["mode"] == "tonight", t)
    check("prep: two-dish night shows both dishes",
          "Prep for tonight — Zzz Bulgogi" in g and "Slice steak" in g and "Zzz Rice" in g, g)
    check("prep: unclassified recipe is 'no prep list yet' with link, not cook as-is",
          "No prep list for Zzz Rice yet -- check the recipe: https://x/Zzz_Rice" in g and "cook as-is" not in g, g)
    check("prep: tonight lists split by status",
          t["recipes_with_prep"] == ["Zzz Bulgogi"] and t["recipes_missing_prep"] == ["Zzz Rice"], t)
    check("prep: classified-empty recipe still says cook as-is",
          tue["prep_guide"] == "No advance prep needed for Zzz Salad — cook as-is.", tue)
    check("prep: eating-out night needs nothing", "Nothing to prep tonight" in wed["prep_guide"], wed)
    wg = w["prep_guide"]
    check("prep: weekly has the paired dish's prep", "Zzz Bulgogi (Mon):" in wg, wg)
    check("prep: weekly lists missing prep with link",
          "No prep list yet" in wg and "Zzz Rice https://x/Zzz_Rice" in wg, wg)
    check("prep: same-day shrimp is day-of, not prep-now",
          wg.index("Day-of only") < wg.index("Zzz Shrimp (Thu)"), wg)
    check("prep: mixed note with make-ahead stays prep-now",
          not srv._recipe_is_dayof(["Make glaze"], "glaze keeps 3 days; cook the pork same day", {}))
    check("prep: past days skipped",
          "Zzz Bulgogi" not in srv._build_prep_guide(plan, date(2030, 1, 8), recipes, "weekly")["prep_guide"])
    tools = {x.name for x in asyncio.run(srv.mcp.list_tools())}
    check("prep: get_prep_guide is an MCP tool, the helper is not",
          "get_prep_guide" in tools and "_tomorrow_head_start" not in tools, sorted(tools))

    # Intake: SMS-path recipes get a prep list; a failed call leaves the keys out.
    data = {"title": "Zzz Prep Chicken", "time": "30 minutes", "cuisine": "",
            "ingredients": ["1 lb chicken", "1 onion"], "instructions": ["Chop onion.", "Cook."]}
    with mock.patch.object(srv, "RECIPES_DIR", srv._TEST_DIR), \
         mock.patch.object(srv, "run_intake_checks", return_value=[]), \
         mock.patch("prep_utils.classify_prep",
                    return_value={"Zzz Prep Chicken": {"prep_components": ["Chop onion"], "prep_notes": ""}}), \
         mock.patch("anthropic.Anthropic", side_effect=Exception("offline")):
        srv._classify_and_write("Zzz Prep Chicken", data, "", "")
    e = srv._load_metadata().get("Zzz Prep Chicken", {})
    check("prep: intake writes prep_components", e.get("prep_components") == ["Chop onion"], str(e))
    with mock.patch.object(srv, "RECIPES_DIR", srv._TEST_DIR), \
         mock.patch.object(srv, "run_intake_checks", return_value=[]), \
         mock.patch("anthropic.Anthropic", side_effect=Exception("offline")):
        srv._classify_and_write("Zzz Prep Fail", {**data, "title": "Zzz Prep Fail"}, "", "")
    e = srv._load_metadata().get("Zzz Prep Fail", {})
    check("prep: failed prep call leaves keys out (retryable)", e and "prep_components" not in e, str(e))
    # The model echoes titles loosely: straight quotes for curly ones.
    import types

    import prep_utils
    reply = json.dumps([{"title": 'Zzz "Creamy" Thighs', "prep_components": ["Make salsa"], "prep_notes": ""}])
    fake = types.SimpleNamespace(messages=types.SimpleNamespace(create=lambda **kw: types.SimpleNamespace(
        content=[types.SimpleNamespace(text=reply)])))
    got = prep_utils.classify_prep_single("Zzz \u201cCreamy\u201d Thighs", ["x"], ["y"], client=fake)
    check("prep: answer matched back to a curly-quoted title", got.get("prep_components") == ["Make salsa"], got)
    reply = json.dumps([{"id": 1, "title": "Zzz Zozzona", "prep_components": ["Grate pecorino"], "prep_notes": ""}])
    got = prep_utils.classify_prep_single("Zzz Zozzona (Carbonara and amatriciana)", ["x"], ["y"], client=fake)
    check("prep: answer matched by number when the title comes back shortened",
          got.get("prep_components") == ["Grate pecorino"], got)
    import unicodedata

    from plan_utils import find_recipe_key
    nfd = {unicodedata.normalize("NFD", "Zzz Sautéed Chicken"): {}}
    check("lookup: accents folded (decomposed key, composed or plain name)",
          find_recipe_key("Zzz Sautéed Chicken", nfd) and find_recipe_key("zzz sauteed chicken", nfd))
    for f in ("Zzz_Prep_Chicken.md", "Zzz_Prep_Fail.md"):
        (srv._TEST_DIR / f).unlink(missing_ok=True)


def check_healthy_swaps():
    """Mediterranean-inspired tag (Dec 19 2026): swaps reach the shopping list,
    the recipe page and the prep guide; intake validates what the model sends."""
    from unittest import mock

    import healthy_swaps as hs
    from recipe_md import build_recipe_md
    swaps = [
        {"swap": "Brown rice instead of white rice (1.5 cups)", "replace": "white rice",
         "with": {"name": "brown rice", "quantity": "1.5", "unit": "cups", "category": "Dry Goods"}},
        {"swap": "Plain greek yogurt instead of sour cream (0.5 cup)", "replace": "sour cream",
         "with": {"name": "plain greek yogurt", "quantity": "0.5", "unit": "cup", "category": "Dairy"}},
        {"swap": "Skip the Fritos", "replace": "fritos", "with": None},
        {"swap": "Add 15 ounces chickpeas", "replace": None,
         "with": {"name": "chickpeas", "quantity": "15", "unit": "ounces", "category": "Pantry/Asian"}},
        {"swap": "Bake the tortilla strips instead of frying", "replace": None, "with": None},
    ]
    ings = [{"name": "white rice", "quantity": "1.5", "unit": "cups", "category": "Dry Goods"},
            {"name": "sour cream", "quantity": "1/2", "unit": "cup", "category": "Dairy"},
            {"name": "Fritos", "quantity": "1", "unit": "bowl", "category": "Pantry/Asian"}]
    names = [i["name"] for i in hs.apply_swaps(ings, swaps)]
    check("swaps: structured ingredients swapped, dropped, added",
          names == ["brown rice", "plain greek yogurt", "chickpeas"], names)
    raw = hs.apply_swaps(["1 1/2 cups white rice", "Sour cream", "1 bowl Fritos"], swaps, raw=True)
    check("swaps: raw lines swapped", raw == ["1.5 cups brown rice", "0.5 cup plain greek yogurt",
                                              "15 ounces chickpeas"], raw)
    check("swaps: no swaps leaves the list alone", hs.apply_swaps(ings, None) == ings)

    fake = {"Zzz Bowl": {"ingredients": ings, "healthy_swaps": swaps}}
    with mock.patch.object(srv, "_load_metadata", return_value=fake), \
         mock.patch.object(srv, "LUNCH_STATE_FILE", Path("/nonexistent")):
        csv = srv._build_shopping_csv({"Tue": "Zzz Bowl"}, date(2030, 1, 6)).lower()
    check("swaps: shopping list buys the swapped ingredients",
          "brown rice" in csv and "greek yogurt" in csv and "white rice" not in csv
          and "sour cream" not in csv and "fritos" not in csv, csv)

    md = build_recipe_md("T", ["1 cup white rice"], ["Cook rice."], swaps=swaps)
    check("swaps: recipe page gets a Healthier Swaps section at the end",
          md.rstrip().endswith("- Bake the tortilla strips instead of frying")
          and "## Healthier Swaps" in md and md.index("## Instructions") < md.index("## Healthier Swaps"), md)
    check("swaps: no section when there are no swaps", "Healthier" not in build_recipe_md("T", ["x"], ["y"]))
    page = "# T\n\n## Ingredients\n\n- x\n\n## Instructions\n\n1. y\n"
    once = hs.upsert_swaps_section(page, swaps[:1])
    twice = hs.upsert_swaps_section(once, swaps[1:2])
    check("swaps: rewriting the section replaces it, rest of file untouched",
          twice.startswith(page) and twice.count("## Healthier Swaps") == 1
          and "greek yogurt" in twice and "Brown rice" not in twice, twice)
    check("swaps: removing swaps removes the section", hs.upsert_swaps_section(twice, []) == page)

    check("salad: main-dish salad", hs.infer_is_salad("Thai Chicken Salad")
          and hs.infer_is_salad("Hearty Green Salad with Spicy Peanut Chicken"))
    check("salad: side salad and wraps are not",
          not hs.infer_is_salad("Mediterranean Grilled Chicken with Tomato-Feta Salad")
          and not hs.infer_is_salad("Chicken Caesar Salad Wraps"))

    check("prep: swapped ingredient noted on the prep step",
          hs.annotate_prep(["Cook white rice", "Chop onion"], swaps) == ["Cook white rice (use brown rice)", "Chop onion"])
    recipes = {"Zzz Bowl": {"prep_components": ["Cook white rice"], "prep_notes": "", "healthy_swaps": swaps},
               "Zzz Plain": {"prep_components": [], "prep_notes": "", "healthy_swaps": swaps[:1]}}
    plan = {"meals": [{"day": "Mon", "title": "Zzz Bowl"}, {"day": "Tue", "title": "Zzz Plain"}]}
    w = srv._build_prep_guide(plan, date(2030, 1, 6), recipes, "weekly")["prep_guide"]
    check("prep: weekly guide lists the swaps", "Cook white rice (use brown rice)" in w
          and "Healthier swaps: Brown rice instead of white rice" in w, w)
    t = srv._build_prep_guide(plan, date(2030, 1, 8), recipes, "tonight")["prep_guide"]
    check("prep: tonight shows swaps even with nothing to prep",
          "cook as-is." in t and "Healthier swaps:\n- Brown rice instead of white rice (1.5 cups)" in t, t)

    good = hs.validate_swaps([
        {"swap": "a", "replace": "butter", "with": {"name": "olive oil"}},   # 1 match: kept
        {"swap": "b", "replace": "salt", "with": None},                      # 2 matches: dropped
        {"swap": "c", "replace": "saffron", "with": None},                   # 0 matches: dropped
        {"swap": "d", "replace": None, "with": None},                        # technique: kept
        {"swap": "e", "replace": "rice", "with": "brown rice"},              # bad with: dropped
    ], ["4 tbsp unsalted butter", "1 tsp salt", "kosher salt", "1 cup rice"])
    check("intake: only swaps that hit exactly one line survive", [g["swap"] for g in good] == ["a", "d"], good)
    import types
    reply = json.dumps({"health": "Moderate", "med_inspired": True, "healthy_swaps": [
        {"swap": "Less butter (2 tbsp)", "replace": "butter",
         "with": {"name": "unsalted butter", "quantity": "2", "unit": "tbsp"}}]})
    client = types.SimpleNamespace(messages=types.SimpleNamespace(create=lambda **kw: types.SimpleNamespace(
        content=[types.SimpleNamespace(text=reply)])))
    diet = hs.classify_diet("Zzz Salad", ["4 tbsp unsalted butter", "1 head lettuce"], ["Mix."], client=client)
    f = hs.diet_fields("Zzz Salad", diet)
    check("intake: one call gives health, tag and swaps",
          diet["health"] == "Moderate" and f["med_inspired"] is True and f["is_salad"] is True
          and len(f["healthy_swaps"]) == 1, f)
    check("intake: failed call leaves the tag out (untagged, not 'no')",
          "med_inspired" not in hs.diet_fields("Zzz", None))

    # Saturday pipeline: agent results tagged once, on disk; untagged never
    # reach the email or the partner's SMS batch.
    import tempfile
    import pick_partner_batch
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "zzz_agent_results.json"
        f.write_text(json.dumps([
            {"title": "Zzz Fish", "url": "https://x/fish", "ingredients": ["1 lb cod", "4 tbsp butter"]},
            {"title": "Zzz Ribs", "url": "https://x/ribs", "ingredients": ["2 racks ribs"]},
            {"title": "Zzz Done", "url": "https://x/done", "ingredients": ["x"], "health": "Moderate",
             "med_inspired": False},
            {"title": "Zzz Side Salad", "url": "https://x/side", "ingredients": ["x"], "health": "Heart-Healthy",
             "med_inspired": True, "side_dish": True},
        ]))
        seen = []
        def fake_batch(recipes):
            seen.extend(r["title"] for r in recipes)
            return {0: {"health": "Heart-Healthy", "med_inspired": True, "healthy_swaps": [
                        {"swap": "Less butter", "replace": "butter", "with": {"name": "butter", "quantity": "1"}}]},
                    1: {"health": "Indulgent", "med_inspired": False, "healthy_swaps": []}}
        n = hs.tag_agent_results(d, classify=fake_batch)
        rows = json.loads(f.read_text())
        check("pipeline: only untagged results are classified", seen == ["Zzz Fish", "Zzz Ribs"] and n == 2, seen)
        check("pipeline: tags and swaps written back to the file",
              rows[0]["med_inspired"] is True and rows[0]["healthy_swaps"] and rows[1]["med_inspired"] is False
              and "healthy_swaps" not in rows[1], rows)
        check("pipeline: nothing left to tag makes no call", hs.tag_agent_results(d, classify=fake_batch) == 0)
        check("add: stored tag reused, no second classification",
              hs.stored_diet(rows[0])["healthy_swaps"] and hs.stored_diet({"title": "x"}) is None)
        def empty():
            return set(), set()
        with mock.patch.object(pick_partner_batch, "AGENT_RESULTS_DIR", Path(d)), \
             mock.patch.object(pick_partner_batch, "_existing_sets", empty), \
             mock.patch.object(pick_partner_batch, "_sent_sets", empty), \
             mock.patch.object(pick_partner_batch, "_dismissed_sets", empty):
            healthy = [r["title"] for r in pick_partner_batch.gather_candidates()]
            everything = [r["title"] for r in pick_partner_batch.gather_candidates(healthy_only=False)]
        check("batch/email: only healthy candidates offered", healthy == ["Zzz Fish"], healthy)
        check("batch/email: healthy_only=False still sees all", len(everything) == 4, everything)
        check("add: stored side_dish carried to the entry",
              hs.diet_fields("Zzz Side Salad", hs.stored_diet(rows[3])).get("side_dish") is True)

    # Protein-only dinners get a side salad: prep guide, Keanu, shopping list
    side = {"needs_veg_side": True, "ingredients": [{"name": "salmon fillet", "quantity": "1", "unit": "lb",
                                                     "category": "Proteins"}]}
    check("veg side: listed with the swaps (prep guide, Keanu)", hs.VEG_SIDE_LINE in hs.swap_lines(side))
    from plan_utils import build_shopping_csv
    csv_text = build_shopping_csv({"Mon": "Zz Salmon"}, date(2026, 12, 20), {"Zz Salmon": side})
    check("veg side: salad greens on the shopping list", "salad greens" in csv_text.lower(), csv_text)
    meta = srv._load_metadata()
    swapped = next(n for n, r in meta.items() if r.get("healthy_swaps") and r.get("status") == "active")
    notes = srv.get_recipe_notes(swapped)
    check("Keanu: get_recipe_notes returns the swaps", notes.get("healthy_swaps") == hs.swap_lines(meta[swapped]),
          str(notes))
    import meal_costing
    lean = {"ingredients": [{"name": "ground beef", "quantity": "1", "unit": "lb"}],
            "healthy_swaps": [{"swap": "t", "replace": "ground beef",
                               "with": {"name": "ground turkey", "quantity": "1", "unit": "lb"}}]}
    with mock.patch.object(meal_costing, "_match_override", side_effect=lambda n: 1.0 if "turkey" in n else None):
        cost = meal_costing.estimate_recipe_cost(lean, {})
    check("costing: prices the swapped ingredient", cost["cost_ingredients_matched"] == 1, str(cost))
    check("intake: is_soup set on every path via diet_fields",
          hs.diet_fields("Chicken Tortilla Soup", None)["is_soup"] is True
          and hs.diet_fields("Grilled Chicken", None)["is_soup"] is False)

    # Partner's free-text swap: once the week has its cheat, only healthy
    # dinners are offered to the model; sides/unreviewed never are
    prompts = []
    class _Msgs:
        def create(self, **kw):
            prompts.append(kw["messages"][0]["content"])
            raise RuntimeError("stop after capturing the prompt")
    class _Client:
        def __init__(self, *a, **k):
            self.messages = _Msgs()
    fake_meta = {
        "Zz Cheat Ribs": {"status": "active", "times_cooked": 2, "med_inspired": False},
        "Zz Cheat Pizza": {"status": "active", "times_cooked": 2, "med_inspired": False},
        "Zz Fish": {"status": "active", "times_cooked": 2, "med_inspired": True},
        "Zz Side": {"status": "active", "times_cooked": 2, "med_inspired": True, "side_dish": True},
        "Zz Unreviewed": {"status": "active", "times_cooked": 0, "med_inspired": True, "needs_review": True},
    }
    import os
    import anthropic as _anth
    with mock.patch.object(srv, "_load_metadata", return_value=fake_meta), \
         mock.patch.object(_anth, "Anthropic", _Client), \
         mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}):
        srv._claude_swap("something lighter Tuesday", {"Mon": "Zz Cheat Ribs", "Tue": "Zz Fish"}, None)
        srv._claude_swap("we want a treat Tuesday", {"Mon": "Zz Cheat Ribs", "Tue": "Zz Fish"}, None)
    check("partner swap: no second cheat offered once the cheat is used",
          prompts and "Zz Cheat Pizza" not in prompts[0], prompts[0][-300:] if prompts else "no prompt")
    check("partner swap: a treat request can get the cheat", len(prompts) > 1 and "Zz Cheat Pizza" in prompts[1])
    check("partner swap: side dishes and unreviewed never offered",
          prompts and "Zz Side" not in prompts[0] and "Zz Unreviewed" not in prompts[0])


def check_cuisine_list():
    """ld+json recipeCuisine can be a list; the entry stores one string (Oct 2026:
    ["Chinese", "Taiwanese"] crashed Keanu's similarity check)."""
    from unittest import mock
    from plan_utils import cuisine_name
    check("cuisine: list -> first", cuisine_name(["Chinese", "Taiwanese"]) == "Chinese")
    check("cuisine: string / empty / None", cuisine_name(" Thai ") == "Thai"
          and cuisine_name([]) == "" and cuisine_name(None) == "")
    data = {"title": "Zzz San Bei Ji", "time": "25 minutes", "cuisine": ["Chinese", "Taiwanese"],
            "ingredients": ["1 lb tofu", "3 tbsp soy sauce"], "instructions": ["Fry.", "Braise."]}
    with mock.patch.object(srv, "RECIPES_DIR", srv._TEST_DIR), \
         mock.patch.object(srv, "run_intake_checks", return_value=[]), \
         mock.patch("anthropic.Anthropic", side_effect=Exception("offline")):
        srv._classify_and_write("Zzz San Bei Ji", data, "", "")
    got = srv._load_metadata().get("Zzz San Bei Ji", {}).get("cuisine")
    check("cuisine: intake stores a string", got == "Chinese", repr(got))
    (srv._TEST_DIR / "Zzz_San_Bei_Ji.md").unlink(missing_ok=True)


def check_recipe_lookup():
    """plan_utils.find_recipe_key: a name not in the collection must not resolve to a
    lookalike (Oct 2026: Radicchio Salad became Cumin-Cardamom Chicken ... Salad)."""
    from plan_utils import find_recipe_key as f
    cumin = "Cumin-Cardamom Spiced Chicken with Parsley and Onion Salad"
    rad = "Chicken and Radicchio Salad with Caramelized Honey-Tahini Vinaigrette"
    typed = "Chicken and Radicchio Salad with Caramelized Honey Tahini Vinaigrette"
    check("lookup: unknown recipe -> None, not a lookalike", f(typed, {cumin: {}}) is None)
    check("lookup: punctuation-insensitive exact", f(typed, {cumin: {}, rad: {}}) == rad)
    check("lookup: shared generic words don't match",
          f("Lemon Garlic Pork Chops", {"Baked Chicken Drumsticks with Lemon and Garlic": {}}) is None)
    check("lookup: plan annotations ignored",
          f("Asian Chicken Lettuce Wraps [Heart-Healthy] *NEW*", {"Asian Chicken Lettuce Wraps": {}}) == "Asian Chicken Lettuce Wraps")
    check("lookup: shortened name never auto-resolves",
          f("Lemon Chicken", {"Easy Skillet Lemon Chicken": {}}) is None)
    from plan_utils import name_candidates
    two = {"Easy Skillet Lemon Chicken": {}, "Slow-Cooker Lemon Chicken": {}, "Lemon Garlic Pasta": {},
           "Old Lemon Chicken": {"status": "disliked"}}
    got = name_candidates("lemon chicken", two)
    check("candidates: every recipe it could mean, none disliked",
          sorted(got) == ["Easy Skillet Lemon Chicken", "Slow-Cooker Lemon Chicken"], str(got))
    check("candidates: exact name is the only option", name_candidates("easy skillet lemon chicken", two)
          == ["Easy Skillet Lemon Chicken"])

    from unittest import mock
    with mock.patch.object(srv, "_url_for_name", side_effect=lambda n, r: f"https://u/{n}"):
        ask = srv._confirm_recipe("lemon chicken", two)
        one = srv._confirm_recipe("Easy Skillet Lemon Chicken", two)
    check("confirm: several matches listed with links",
          ask["status"] == "needs_confirmation" and len(ask["options"]) == 2
          and ask["message"].startswith("Which one did you mean? 1) ") and "https://u/" in ask["message"], str(ask))
    check("confirm: exact name still shown back with its link",
          one["message"] == "Is this the right recipe? Easy Skillet Lemon Chicken - https://u/Easy Skillet Lemon Chicken", str(one))


def check_post_finalize_swaps():
    """reorder_days / execute_swap against real files in a temp week (Oct 27 2026:
    a Tue/Wed reorder via two execute_swaps lost shopping rows, set decline
    cooldowns, and said "start by 12:00 AM")."""
    import csv as _csv
    import io as _io
    import tempfile
    import meal_swap as ms
    from unittest import mock

    def ing(name, cat="Produce"):
        return {"name": name, "quantity": "1", "unit": "", "category": cat}
    recipes = {
        "Soy Salmon": {"status": "active", "time": "30 minutes", "health": "Heart-Healthy",
                       "ingredients": [ing("salmon"), ing("garlic")]},
        "Miso Chicken": {"status": "active", "time": "25 minutes plus 24 hours marinating",
                         "advance_prep_hours": 24.0, "health": "Moderate",
                         "ingredients": [ing("chicken thighs"), ing("garlic")]},
        "Thai Chicken Salad": {"status": "active", "time": "30 minutes", "health": "Heart-Healthy",
                               "ingredients": [ing("bibb lettuce")]},
        "Lemon Chicken": {"status": "active", "time": "30 minutes", "health": "Heart-Healthy",
                          "ingredients": [ing("lemon"), ing("garlic")]},
    }
    tmp = Path(tempfile.mkdtemp())
    plan_path, csv_path = tmp / "mealplan_2026-10-26.json", tmp / "shopping_2026-10-26.csv"
    meals = [("Mon", "2026-10-26", "Soy Salmon"), ("Tue", "2026-10-27", "Miso Chicken"),
             ("Wed", "2026-10-28", "Thai Chicken Salad")]
    plan_path.write_text(json.dumps({"meals": [
        {"day": d, "date": dt, "title": t, "health": recipes[t]["health"], "time": recipes[t]["time"],
         "url": f"https://x/{t}", "urls": [f"https://x/{t}"], "reminder": "Practice day."}
        for d, dt, t in meals]}))
    csv_path.write_text("Item,Notes,Date\n")
    saved, launched = [], []
    store = {"recipes": recipes}
    patches = [
        mock.patch.object(ms, "_weeklyplan_dir", return_value=tmp),
        mock.patch.object(ms, "_metadata_path", return_value=tmp / "recipe_metadata.json"),
        mock.patch.object(ms, "_load_metadata", side_effect=lambda: json.loads(json.dumps(store))),
        mock.patch.object(ms, "_save_metadata", side_effect=lambda d: saved.append(d)),
        mock.patch.object(ms, "request_gui_launch", side_effect=lambda apps: launched.append(apps)),
        mock.patch.object(ms, "_log_swap_to_feedback"),
        mock.patch.object(ms, "_week_ended", return_value=False),  # fixture week is in the past
    ]
    for pt in patches:
        pt.start()
    try:
        def rows():
            return {r["Item"]: r for r in _csv.DictReader(_io.StringIO(csv_path.read_text()))}
        res = ms.reorder_days("Tue 10/27", "Wed 10/28")
        plan = {m["day"]: m for m in json.loads(plan_path.read_text())["meals"]}
        check("reorder: days switched", res["success"] and plan["Tue"]["title"] == "Thai Chicken Salad"
              and plan["Wed"]["title"] == "Miso Chicken", str(res))
        check("reorder: url/urls move with the meal", plan["Wed"]["urls"] == ["https://x/Miso Chicken"], str(plan["Wed"]))
        check("reorder: no cooldown / metadata write", saved == [], str(saved))
        check("reorder: marinade note on the night before",
              "Start Miso Chicken tonight (needs 24 hours marinating)" in plan["Tue"]["reminder"], plan["Tue"]["reminder"])
        check("reorder: start time from active minutes", "12:00 AM" not in plan["Wed"]["reminder"]
              and "6:05 PM" in plan["Wed"]["reminder"], plan["Wed"]["reminder"])
        r = rows()
        check("reorder: marinade ingredients dated the day before", r["chicken thighs"]["Date"] == "2026-10-27", str(r.get("chicken thighs")))
        check("reorder: shared row keeps both recipes",
              "Soy Salmon" in r["garlic"]["Notes"] and "Miso Chicken" in r["garlic"]["Notes"], str(r.get("garlic")))
        check("reorder: calendar only, not the Grocery list", launched == [["WeeklyMealCalendar.app"]], str(launched))

        dup = ms.execute_swap("Mon 10/26", "Soy Salmon", incoming_name="Thai Chicken Salad", confirmed=True)
        check("swap: recipe already on another night refused", not dup["success"]
              and dup["message"] == "already_planned", str(dup))

        res = ms.execute_swap("Mon 10/26", "Soy Salmon", incoming_name="Lemon Chicken", confirmed=True)
        plan = {m["day"]: m for m in json.loads(plan_path.read_text())["meals"]}
        r = rows()
        check("swap: plan + urls updated", res["success"] and plan["Mon"]["title"] == "Lemon Chicken"
              and plan["Mon"]["urls"] == [plan["Mon"]["url"]], str(plan["Mon"]))
        check("swap: shared row survives swapping out one of its recipes",
              "Miso Chicken" in r["garlic"]["Notes"] and "Lemon Chicken" in r["garlic"]["Notes"]
              and "Soy Salmon" not in r["garlic"]["Notes"], str(r.get("garlic")))
        check("swap: outgoing-only rows removed", "salmon" not in r, str(list(r)))

        # A brand-new recipe swapped in gets the same diet classification as
        # any intake (Dec 19 2026: it came in untagged -> a permanent cheat)
        diet = {"health": "Heart-Healthy", "med_inspired": True, "side_dish": False, "healthy_swaps": [
            {"swap": "Less butter", "replace": "butter", "with": {"name": "butter", "quantity": "1", "unit": "tbsp"}}]}
        new = {"title": "Zz Lentil Stew", "time": "40 minutes", "ingredients": ["1 cup lentils", "4 tbsp butter"],
               "instructions": ["Simmer the lentils.", "Stir in the butter."]}
        with mock.patch.object(ms, "classify_diet", return_value=diet) as cd, \
             mock.patch.object(ms, "run_intake_checks", return_value=[]), \
             mock.patch.object(ms, "request_publish"), \
             mock.patch.object(ms, "_recipes_dir", return_value=tmp):
            res = ms.execute_swap("Mon 10/26", "Lemon Chicken", incoming_content=new)
        entry = saved[-1]["recipes"].get("Zz Lentil Stew", {}) if saved else {}
        md = (tmp / "Zz_Lentil_Stew.md").read_text() if (tmp / "Zz_Lentil_Stew.md").exists() else ""
        check("swap-in new recipe: classified once and tagged",
              res.get("success") and cd.call_count == 1 and entry.get("med_inspired") is True
              and entry.get("healthy_swaps") and entry.get("is_soup") is True, str(res) + str(entry)[:300])
        check("swap-in new recipe: page has the swaps section", "Healthier Swaps" in md, md[-200:])
    finally:
        for pt in patches:
            pt.stop()


def check_swap_meal_confirm(selected):
    """swap_meal with a typed name asks first; the change lands only with confirmed=True."""
    day = next((d for d in ("Mon", "Tue", "Wed", "Thu") if d in selected), None)
    recipes = srv._load_metadata()
    target = next((k for k, v in recipes.items() if v.get("status") == "active"
                   and k not in selected.values() and str(v.get("meal_type", "")).lower() == "weeknight"), None)
    if not day or not target:
        check("swap_meal confirm round-trip", False, "no day/recipe to test with")
        return
    before = srv._load_activity()["selected_meals"][day]
    ask = srv.swap_meal(day=day, reason="swap it", replacement=target.lower())
    check("swap_meal: typed name returns needs_confirmation with link",
          ask.get("status") == "needs_confirmation" and ask["options"][0]["recipe"] == target
          and ask["options"][0]["url"], str(ask))
    check("swap_meal: nothing changed before confirming",
          srv._load_activity()["selected_meals"][day] == before)
    done = srv.swap_meal(day=day, reason="swap it", replacement=target, confirmed=True)
    check("swap_meal: confirmed swap stores the collection's name", done.get("new_recipe") == target, str(done))
    check_rebuild_keeps_chosen_day(day, target)


def check_rebuild_keeps_chosen_day(day, chosen):
    """A rebuild keeps a night the user picked by name, and a named dish goes on
    another night. Dec 6 2026: "chimichurri pork chops plus random" put the pork
    chops on Mon over a carried-over meal."""
    from unittest import mock
    recipes = srv._load_metadata()
    named = next((k for k, v in recipes.items() if v.get("status") == "active" and k != chosen
                  and v.get("times_cooked", 0) > 0 and not v.get("needs_review")
                  and not v.get("recommend_hold")
                  and str(v.get("meal_type", "")).lower() == "weeknight"), None)
    with mock.patch.object(srv, "_resolve_named_dishes", return_value=[named]):
        res = srv.get_meal_suggestions(cuisine_direction=f"{named} plus random variety")
    sel = res.get("selected_meals", {})
    check("rebuild keeps the night picked by name", sel.get(day) == chosen, f"{day}={sel.get(day)!r}")
    check("rebuild reports kept_days", res.get("kept_days", {}).get(day) == chosen, str(res.get("kept_days")))
    check("named dish still placed, on another night",
          named in sel.values() and sel.get(day) != named, f"named={named!r} sel={sel}")


def check_swap_ended_week():
    """execute_swap/reorder_days refuse a day in a week that has ended (Dec 6
    2026: a stale plan view produced "Thu 12/3" on the following Sunday)."""
    from datetime import timedelta
    import meal_swap as ms
    past = date.today() - timedelta(days=8)  # always in a week that has ended
    label = f"{past.strftime('%a')} {past.month}/{past.day}"
    res = ms.execute_swap(label, "Anything", incoming_name="Anything Else", confirmed=True)
    check("execute_swap refuses an ended week", res.get("error") == "week_ended", str(res))
    res = ms.reorder_days(label, label)
    check("reorder_days refuses an ended week", res.get("error") == "week_ended", str(res))
    t = date(2026, 12, 6)
    check("Thu 12/3 on Sun 12/6 is an ended week", ms._week_ended(ms._parse_day_to_date("Thu 12/3", t), t))
    check("Sun 12/6 on Sun 12/6 is not", not ms._week_ended(ms._parse_day_to_date("Sun 12/6", t), t))
    check("Sun 1/3 said on Dec 28 means next January",
          ms._parse_day_to_date("Sun 1/3", date(2026, 12, 28)) == date(2027, 1, 3))


def _free_weeknight_recipes(n, exclude=()):
    recipes = srv._load_metadata()
    planned = {x for v in srv._load_activity().get("selected_meals", {}).values() for x in srv._day_meals(v)}
    out = [k for k, v in recipes.items()
           if v.get("status") == "active" and v.get("times_cooked", 0) > 0
           and not v.get("needs_review") and not v.get("recommend_hold")
           and str(v.get("meal_type", "")).lower() == "weeknight"
           and k not in planned and k not in exclude]
    return out[:n]


def check_requested_dishes():
    """requested_dishes: exact titles, a day pins the night, misses are reported
    (never guessed), no model call, and a later rebuild keeps them."""
    from unittest import mock
    a, b, c = _free_weeknight_recipes(3)
    req = [{"recipe": a.lower(), "day": "Wednesday"}, {"recipe": b, "day": ""},
           {"recipe": "Zz No Such Dish", "day": ""}, {"recipe": c, "day": "Wed"},
           {"recipe": c, "day": "Funday"}]
    with mock.patch("anthropic.Anthropic", side_effect=AssertionError("no model call expected")):
        res = srv.get_meal_suggestions(requested_dishes=req)
    sel = res.get("selected_meals", {})
    check("requested: day-pinned dish on its night", sel.get("Wed") == a, f"Wed={sel.get('Wed')!r}")
    check("requested: unpinned dish gets a night", b in sel.values(), str(sel))
    reasons = {(x["recipe"], x["reason"].split()[0]) for x in res.get("not_found", [])}
    check("requested: misses reported, not guessed",
          ("Zz No Such Dish", "no") in reasons and (c, "Wed") in reasons and (c, "unknown") in reasons
          and c not in sel.values(), str(res.get("not_found")))
    check("requested: dish_placements lists both",
          res.get("dish_placements", {}).get("Wed") == a and b in res.get("dish_placements", {}).values(),
          str(res.get("dish_placements")))
    with mock.patch("anthropic.Anthropic", side_effect=AssertionError("no model call expected")):
        again = srv.get_meal_suggestions(requested_dishes=[])
    check("requested: a rebuild keeps requested nights",
          again["selected_meals"].get("Wed") == a and b in again["selected_meals"].values(), str(again["selected_meals"]))


def check_set_night():
    """set_night: add / move / replace, exact titles, cooldown only on replace,
    errors change nothing."""
    from unittest import mock
    today = date.today().isoformat()
    sel = srv._load_activity()["selected_meals"]
    days = [d for d in ("Mon", "Tue", "Thu", "Fri") if isinstance(sel.get(d), str) and sel[d] != "Going Out to Eat"]
    if len(days) < 3:
        check("set_night: enough planned nights to test", False, str(sel))
        return
    d_add, d_move, d_rep = days[:3]
    new1, new2 = _free_weeknight_recipes(2)
    recipes = srv._load_metadata()
    decl_before = {k: recipes[k].get("last_declined_date") for k in (sel[d_move], sel["Wed"])}

    r = srv.set_night(d_add, [new1.upper()], mode="add")
    check("set_night add: two on one night", r.get("night") == [sel[d_add], new1], str(r))

    r = srv.set_night(d_move, [], mode="move_from:Wed")
    check("set_night move: nights trade",
          r.get("night") == sel["Wed"] and r.get("source_day") == "Wed" and r.get("source_night") == sel[d_move], str(r))
    recipes = srv._load_metadata()
    check("set_night move: no cooldown on moved dishes",
          all(recipes[k].get("last_declined_date") == v for k, v in decl_before.items()), "")

    out = sel[d_rep]
    r = srv.set_night(d_rep, [new2])
    check("set_night replace: night replaced", r.get("night") == new2 and r.get("displaced") == [out], str(r))
    check("set_night replace: outgoing gets cooldown", srv._load_metadata()[out].get("last_declined_date") == today)
    chosen = srv._load_activity().get("chosen_days", {})
    check("set_night: touched nights kept by rebuilds",
          all(d in chosen for d in (d_add, d_move, "Wed", d_rep)), str(chosen))

    snap = json.dumps(srv._load_activity()["selected_meals"], sort_keys=True)
    errs = [srv.set_night("Sat", ["Zz No Such Dish"]).get("error"),
            srv.set_night("Sat", [new2]).get("error"),
            srv.set_night("Someday", [new1]).get("error"),
            srv.set_night("Sat", [new1], mode="move_from:Sat").get("error"),
            srv.set_night("Sat", ["x"], mode="sideways").get("error")]
    with mock.patch.object(srv, "_load_activity", return_value={"state": "awaiting_partner_signoff"}):
        errs.append(srv.set_night("Sat", [new1]).get("error"))
    check("set_night: errors", errs == ["not_found", "already_planned", "bad_day", "bad_mode", "bad_mode", "wrong_state"], str(errs))
    check("set_night: errors change nothing",
          json.dumps(srv._load_activity()["selected_meals"], sort_keys=True) == snap)


def check_partner_decline():
    """Dishes the partner's swap removes get the decline cooldown."""
    from unittest import mock
    store = {"Zz Out": {"status": "active"}, "Zz Stay": {"status": "active"}, "Zz In": {"status": "active"}}
    with mock.patch.object(srv, "_load_metadata", side_effect=lambda: store), \
         mock.patch.object(srv, "_save_metadata"):
        got = srv._decline_removed({"Mon": "Zz Out", "Tue": ["Zz Stay"], "Wed": "Going Out to Eat"},
                                   {"Mon": "Zz In", "Tue": "Zz Stay"})
    check("partner swap: removed dish declined", got == ["Zz Out"]
          and store["Zz Out"].get("last_declined_date") == date.today().isoformat()
          and "last_declined_date" not in store["Zz Stay"], str(got))


def check_env_test_mode():
    """MENUBUILDER_TEST_DIR + MENUBUILDER_LLM_STUB, the way Keanu's bridge calls
    MenuBuilder: a fresh process per call stays sandboxed, keeps earlier calls'
    data, and model calls get canned answers."""
    import os
    import subprocess
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    stub = tmp / "stub.json"
    stub.write_text(json.dumps({"_classify_partner_reply": "swap_request"}))
    env = {**os.environ, "MENUBUILDER_TEST_DIR": str(tmp / "sandbox"), "MENUBUILDER_LLM_STUB": str(stub)}
    code = ("import importlib.util as u,sys,json;"
            "s=u.spec_from_file_location('menu_server','mcp/menu_server.py');m=u.module_from_spec(s);"
            "sys.modules['menu_server']=m;s.loader.exec_module(m);"
            "r=m._load_metadata();k=next(iter(r));")
    first = code + "r[k]['zz_marker']=1;m._save_metadata(r);print(m._TEST_DIR)"
    second = code + ("print(json.dumps([r[k].get('zz_marker'), m._classify_partner_reply('change monday'),"
                     " m._claude_swap('change all', {'Mon': 'X'}, None)]))")
    def run(c):
        return subprocess.run([sys.executable, "-c", c], cwd=PROJECT, env=env,
                              capture_output=True, text=True, timeout=120)
    p1, p2 = run(first), run(second)
    check("env test mode: sandbox dir used", p1.stdout.strip().endswith("sandbox"), p1.stdout + p1.stderr[-300:])
    out = json.loads(p2.stdout.strip().splitlines()[-1]) if p2.returncode == 0 else None
    check("env test mode: data kept across processes; stub answers; missing stub degrades",
          out == [1, "swap_request", None], f"{out} {p2.stderr[-300:]}")


def _snapshot(roots):
    """{path: (mtime_ns, size)} for every file AND directory under roots. A
    directory's mtime moves when a file is created or deleted in it, so a spool
    file written and consumed (Keanu's outbox) still shows up."""
    import os
    snap = {}
    for root in roots:
        root = Path(root)
        if root.is_file():
            st = root.stat()
            snap[str(root)] = (st.st_mtime_ns, st.st_size)
            continue
        if not root.exists():
            snap[str(root)] = None
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            for name in [""] + filenames:
                fp = os.path.join(dirpath, name) if name else dirpath
                try:
                    st = os.stat(fp)
                    snap[fp] = (st.st_mtime_ns, st.st_size)
                except FileNotFoundError:
                    pass
    return snap


def check_sandbox_sealed():
    """A full fake week under MENUBUILDER_TEST_DIR changes nothing outside the
    sandbox and texts no one. Dec 14 2026: a sandbox approve_menu texted the
    partner a fake menu and rewrote feedback_current.json. Model calls are
    stubbed (MENUBUILDER_LLM_STUB) -- no API spend."""
    import os
    import subprocess
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    stub = tmp / "stub.json"
    stub.write_text(json.dumps({"_classify_partner_reply": "swap_request"}))
    watched = [srv._PROD_PATHS.get("WEEKLYPLAN_DIR", srv.WEEKLYPLAN_DIR).parent,   # cooking-state
               srv.METADATA_PATH.parent,                                         # Dropbox cooking
               Path("/Users/Shared/sms-assistant/menu_feedback_pending.json"),
               Path("/Users/Shared/sms-assistant/menu_feedback_response.json")]
    before = _snapshot(watched)
    env = {**os.environ, "MENUBUILDER_TEST_DIR": str(tmp / "sandbox"), "MENUBUILDER_LLM_STUB": str(stub)}
    proc = subprocess.run([sys.executable, str(PROJECT / "sandbox_guard_week.py")], cwd=PROJECT, env=env,
                          capture_output=True, text=True, timeout=300)
    after = _snapshot(watched)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    check("sandbox week: ran to the end", proc.returncode == 0, proc.stderr[-800:])
    check("sandbox week: nothing outside the sandbox changed", not changed, "\n".join(changed[:20]))
    if proc.returncode != 0:
        return
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    steps = out["steps"]
    want = {"start": "awaiting_meal_logging", "log": "awaiting_suggestions", "approve": "awaiting_partner_signoff",
            "partner_swap": True, "partner_approve": "complete", "current_plan": True, "update_plan_meal": True,
            "partner_refresh": "skipped_test_mode", "meal_swap": "test_mode", "reorder_days": "test_mode"}
    bad = {k: (steps.get(k), v) for k, v in want.items() if steps.get(k) != v}
    check("sandbox week: every step behaved", not bad, str(bad))
    check("sandbox week: two-recipe night survives", isinstance(steps.get("set_night"), list), str(steps.get("set_night")))
    tos = [e.get("to") for e in out["outbox_log"]]
    check("sandbox week: texts recorded in the sandbox, not sent",
          tos.count("partner") >= 2 and any(t not in ("partner",) for t in tos), str(tos))


def check_exact_url_intake():
    """An exact source link needs no confirmation -- it IS the recipe."""
    from unittest import mock
    recipes = srv._load_metadata()
    name, entry = next((k, v) for k, v in recipes.items() if v.get("source_url") and v.get("status") == "active")
    with mock.patch.object(srv, "_fetch_recipe_data", return_value=None), \
         mock.patch.object(srv, "_fetch_atk_recipe", return_value=None):
        res = srv.process_recipe_url(entry["source_url"])
    check("url intake: exact source link resolves without asking",
          res.get("status") == "exists" and res.get("recipe") == name, str(res))


def run(week_start_str: str, keep: bool) -> int:
    print(f"\nWorkflow testbed — targeting week {week_start_str}\n")

    # 1. Enable test mode
    result = srv.set_test_mode(True)
    check("set_test_mode(True)", result.get("ok") and result.get("mode") == "test",
          str(result))
    test_dir = Path(result.get("test_dir", ""))
    check("test_output/ exists", test_dir.exists())
    check("recipe_metadata_test.json copied", (test_dir / "recipe_metadata_test.json").exists())

    # Verify _TEST_DIR is set
    check("_TEST_DIR module var set", srv._TEST_DIR is not None)

    # 2. start_menu_workflow
    result = srv.start_menu_workflow(week_start=week_start_str)
    check("start_menu_workflow returns state", result.get("state") == "awaiting_meal_logging",
          str(result.get("state")))
    check("activity saved to test dir",
          (test_dir / "menu_activity.json").exists())

    activity_data = json.loads((test_dir / "menu_activity.json").read_text())
    check("activity week_start matches", activity_data.get("week_start") == week_start_str)
    prod_activity = srv._PROD_PATHS["ACTIVITY_FILE"]  # srv.ACTIVITY_FILE points into the sandbox now
    check("production menu_activity.json untouched",
          srv.ACTIVITY_FILE != prod_activity and (not prod_activity.exists() or
          json.loads(prod_activity.read_text()).get("state") != "awaiting_meal_logging"))

    # 3. log_meal_feedback — skip to done immediately (no last-week meals in test)
    result = srv.log_meal_feedback("done")
    check("log_meal_feedback(done) advances state",
          result.get("state") == "awaiting_suggestions",
          str(result.get("state")))

    # 4. get_meal_suggestions
    result = srv.get_meal_suggestions()
    check("get_meal_suggestions returns candidates", len(result.get("candidates", [])) > 0)
    check("get_meal_suggestions returns selected_meals",
          bool(result.get("selected_meals")))
    selected = result.get("selected_meals", {})
    check("selected_meals has at least 5 days", len(selected) >= 5)
    check("state is awaiting_meal_approval",
          json.loads((test_dir / "menu_activity.json").read_text()).get("state") == "awaiting_meal_approval")

    # 4b. Dish/protein matching wiring (mocked Haiku call — deterministic, no network)
    check_dish_gate()
    check_named_dish_placement()
    check_selection_variety()
    check_protein_labels()
    check_swap_reason_groups()
    check_protein_balance()
    check_med_week()
    check_current_plan_file()
    check_needs_review_excluded()
    check_eating_out_reconcile()
    check_eating_out_day_lists()
    check_home_dish_nights()
    check_recipe_title_decoding()
    check_condiment_titles()
    check_sms_links(result.get("candidates", []), selected)
    check_partner_classify_and_chmod()
    check_intake_checks()
    check_github_sync()
    check_swap_activation()
    check_test_mode_refresh()
    check_lunch_test_mode()
    check_not_cooked_phrases()
    check_add_to_menu_queue()
    check_cut_swap()
    check_cuisine_list()
    check_prep_guide()
    check_healthy_swaps()
    check_recipe_lookup()
    check_post_finalize_swaps()
    check_swap_meal_confirm(selected)
    check_swap_ended_week()
    check_requested_dishes()
    check_set_night()
    check_partner_decline()
    check_env_test_mode()
    check_sandbox_sealed()
    check_exact_url_intake()

    # Weekday-safe only: swap_meal excludes "weekend" meal_type candidates
    # before step 1b ever runs when swap_day isn't Sat/Sun, so a target with
    # meal_type == "weekend" would get filtered out regardless of the Haiku
    # match, making this flaky if picked at random.
    selected = srv._load_activity()["selected_meals"]  # earlier checks change the plan
    eligible_names = [
        c["name"] for c in srv._load_candidates()
        if c["name"] not in srv._planned(selected)
        and str(c.get("meal_type", "")).strip().lower() != "weekend"
    ]
    swap_day = next((d for d in selected if d not in ("Sat", "Sun")), None)
    if swap_day and len(eligible_names) >= 1:
        target = eligible_names[-1]
        orig_match = srv._match_named_dishes
        try:
            srv._match_named_dishes = lambda *a, **k: [target]
            result = srv.swap_meal(day=swap_day, reason="give me the zzzznarwhal dish")
            check("swap_meal uses matched dish when Haiku matches",
                  result.get("new_recipe") == target, str(result))

            srv._match_named_dishes = lambda *a, **k: None
            result2 = srv.swap_meal(day=swap_day, reason="give me the zzzznarwhal dish again")
            check("swap_meal falls back cleanly when Haiku finds no match",
                  bool(result2.get("new_recipe")) and "note" in result2, str(result2))
        finally:
            srv._match_named_dishes = orig_match
    else:
        check("swap_meal dish-matching wiring", False, "no eligible day/candidate to test with")

    # "prefer ideas" must hand back an untried recipe -- Nov 22 2026 it only
    # put ideas first, then a random tie-break returned Burrito Bowls (cooked 3x)
    if swap_day:
        recipes = srv._load_metadata()
        cooked = []
        for _ in range(10):
            r = srv.swap_meal(day=swap_day, reason="prefer ideas")
            name = r.get("new_recipe", "")
            if not name or recipes.get(name, {}).get("times_cooked", 0) > 0:
                cooked.append(name or str(r))
        check("swap_meal('prefer ideas') only returns untried recipes", not cooked, str(cooked))

        # One cheat night: with a cheat on another night, a plain swap stays
        # healthy; "something fun" asks for the cheat (Dec 19 2026)
        act = srv._load_activity()
        saved = dict(act["selected_meals"])
        other = next(d for d in act["selected_meals"] if d != swap_day and d not in ("Sat", "Sun"))
        cheat = next(c["name"] for c in srv._load_candidates()
                     if not c["med_inspired"] and c["name"] not in srv._planned(saved))
        act["selected_meals"][other] = cheat
        srv._save_activity(act)
        try:
            got = [srv.swap_meal(day=swap_day, reason="swap it").get("new_recipe", "") for _ in range(6)]
            check("swap: a second cheat night isn't handed back",
                  all(recipes.get(n, {}).get("med_inspired") is True for n in got), str(got))
            fun = srv.swap_meal(day=swap_day, reason="something fun").get("new_recipe", "")
            check("swap: 'something fun' can pick the cheat", recipes.get(fun, {}).get("med_inspired") is not True, fun)
        finally:
            act = srv._load_activity()
            act["selected_meals"] = saved
            srv._save_activity(act)

    # 5. finalize_plan
    result = srv.finalize_plan()
    check("finalize_plan returns state=complete",
          result.get("state") == "complete", str(result))
    blocked = srv.swap_meal(day="Mon", reason="swap it")
    check("swap_meal refuses once the plan is finalized",
          blocked.get("error") == "plan_finalized", str(blocked))

    plan_path = Path(result.get("plan_path", ""))
    check("plan written to test_output/weeklyplan/",
          plan_path.exists() and "test_output" in str(plan_path))

    shopping_path_str = result.get("shopping_path", "")
    if shopping_path_str:
        shopping_path = Path(shopping_path_str)
        check("shopping CSV written to test_output/weeklyplan/",
              shopping_path.exists() and "test_output" in str(shopping_path))
        csv_lines = shopping_path.read_text().splitlines()
        check("shopping CSV has header + at least 5 rows", len(csv_lines) >= 6,
              f"got {len(csv_lines)} lines")

    # Verify production weeklyplan untouched
    prod_plan = srv._PROD_PATHS.get("WEEKLYPLAN_DIR", srv.WEEKLYPLAN_DIR) / f"mealplan_{week_start_str}.json"
    check("production plan file not created", not prod_plan.exists())

    # Verify plan JSON structure
    if plan_path.exists():
        plan_data = json.loads(plan_path.read_text())
        check("plan has meals array", isinstance(plan_data.get("meals"), list))
        check("plan has balance dict", isinstance(plan_data.get("balance"), dict))
        meals = plan_data.get("meals", [])
        check("plan meals have required fields",
              all("day" in m and "title" in m and "date" in m for m in meals))

    # 5b. A finished week can't be restarted by accident (Nov 15: Keanu's Sunday
    # trigger restarted one and its "last week" became that week's own plan)
    again = srv.start_menu_workflow(week_start=week_start_str)
    check("start refused for an already-planned week", again.get("already_planned") is True, str(again))
    check("refused start leaves state complete", srv._load_activity().get("state") == "complete",
          str(srv._load_activity().get("state")))
    again = srv.start_menu_workflow(week_start=week_start_str, replan=True)
    check("replan=True rebuilds a planned week", again.get("state") == "awaiting_meal_logging",
          str(again.get("state")))

    # 6. Disable test mode + verify cleanup
    srv.set_test_mode(False)
    check("_TEST_DIR cleared after disable", srv._TEST_DIR is None)

    # 7. cleanup_test_data
    if not keep:
        result = srv.cleanup_test_data()
        check("cleanup_test_data ok", result.get("ok"))
        check("test_output/weeklyplan/ removed",
              not (test_dir / "weeklyplan").exists())
        check("test_output/menu_activity.json removed",
              not (test_dir / "menu_activity.json").exists())

    print(f"\n  {passed} passed, {failed} failed\n")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sandboxed workflow testbed")
    parser.add_argument("--live-llm", action="store_true",
                        help="allow real Anthropic API calls (off by default: they cost money)")
    parser.add_argument("--keep", action="store_true",
                        help="Leave test_output/ in place after the run")
    parser.add_argument("--week", default="",
                        help="ISO Monday date to plan for (default: next Monday)")
    args = parser.parse_args()

    if not args.week:
        from datetime import timedelta
        today = date.today()
        days_ahead = (0 - today.weekday()) % 7 or 7
        target = today + timedelta(days=days_ahead)
        # The sandbox check asserts no *production* plan gets written for the
        # target week, so skip past any week whose real plan already exists
        # (e.g. pushing after Sunday planning has finalized next Monday's plan).
        while (srv._PROD_PATHS.get("WEEKLYPLAN_DIR", srv.WEEKLYPLAN_DIR) / f"mealplan_{target.isoformat()}.json").exists():
            target += timedelta(days=7)
        args.week = target.isoformat()

    sys.exit(run(args.week, args.keep))
