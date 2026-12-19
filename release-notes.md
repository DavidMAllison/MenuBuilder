# MenuBuilder - Release Notes

## Dec 2026

### End-to-end scan fixes (Dec 19 2026)
- Post-finalize swap of a new or idea recipe (`meal_swap.py`) now runs the same diet classification as other intake (it came in untagged, so every later week counted it as the cheat night); the page gets its Healthier Swaps section. Already-tagged ideas reuse their tag
- Partner's free-text swaps (`_claude_swap`): the planner's dinner gates (no needs_review, recommend_hold, lunch-only or side dishes) and the one-cheat rule -- healthy replacements only once the cheat is used, unless she asks for a treat
- Weekly email tokens carry `health`/`med_inspired`/`healthy_swaps`/`side_dish`, so Add from the email reuses the tag instead of classifying again
- Partner batch text gives the real count instead of always "5"
- `suggest_meals.py` shows [MED] / [CHEAT] / [SALAD] / [+SIDE SALAD] and the diet rule line
- Partner's lunch shopping rows apply swaps
- `is_soup` moved to `healthy_swaps.infer_is_soup()` and set by `diet_fields()`, so SMS intake sets it too (it never did)

### Mediterranean week: one cheat night, salad night, side salads (Dec 19 2026)
- Planner (`_select_meals`): every night `med_inspired` except at most one cheat night (`_CHEAT_NIGHTS_PER_WEEK`); queued and named dishes still go in and use it up; the last-resort fill relaxes the cuisine cap before the cheat limit. One main-dish salad night a week (`is_salad`), placed like the vegetarian night. 300 simulated weeks: never 2+ cheat nights, a salad night every week
- Swaps: with a cheat already on another night, an auto-picked replacement is Mediterranean-inspired; "cheat"/"treat"/"something fun" asks for one; a named dish wins either way
- Side salad for 55 protein-only dinners (`needs_veg_side`, set in-session): "salad greens" on the shopping list, "Serve with a side salad" in the prep guide, Keanu's notes and the day's reminder
- Swaps carried through: inventory deduction removes the swapped protein, meal costing prices the swapped ingredients, protein labels read the swapped lines (Sopa de Albondigas is Turkey), `get_recipe_notes` returns `healthy_swaps`
- `side_dish` from the same classification call (no extra spend): sides never enter the dinner pool, email or partner batch; 25 waiting sides flagged in-session (healthy email/batch pool 109 -> 84)
- Removed `_ensure_url_in_library` (no callers; it added unclassified recipes)
- Known: healthy pool thin on fish/turkey/beef; planner variety test relaxed to 2/5 of weeks until the collection is built up (backlog)

### Healthy by default: menu site, weekly email, partner batch (Dec 19 2026)
- Menu site: new "Diet" filter (Healthy / All), on by default and reset to Healthy when switching views; hides dinners not tagged `med_inspired`. Not applied to a batch view or semantic search results
- Weekly email and the partner's SMS batch draw only from `med_inspired` agent candidates (`gather_candidates(healthy_only=True)`); a thin week sends fewer picks rather than padding with unhealthy ones
- Agent candidates are tagged once, on disk: `fill_menu_ideas.py` calls `tag_agent_results()` after its sweeps -- batched Haiku calls, 10 recipes per call, only for entries without a tag (**new API spend, Saturday run only**). The 196 waiting candidates were tagged in-session (no API): 110 tagged, 28 with swaps
- The New view and Add to Collection reuse the stored tag: the New view's per-load health call and the add path's classify call are skipped when the candidate already has one (net fewer API calls)
- `/api/collection` returns `med_inspired`
- Tests: pipeline tagging, stored-tag reuse, healthy-only candidate pool

### Mediterranean-inspired tag and healthy swaps (Dec 19 2026)
- New fields on recipe_metadata.json: `med_inspired`, `healthy_swaps`, `is_salad` (rules in `healthy_swaps.py`, schema in CLAUDE.md)
- First pass reviewed in-session, no API: 244 of 350 active recipes tagged (179 as written, 65 with swaps), 106 not, 13 main-dish salads. Breaded-but-baked recipes stay untagged (cheat pool). Written by `backfill_healthy_swaps.py --from`; 65 recipe pages got a "Healthier Swaps" section (Pages 7f11a9b)
- Shopping list: `build_shopping_csv` applies swaps to structured and raw ingredients (also covers post-finalize meal swaps)
- Prep guide: weekly guide adds a "Healthier swaps:" line per recipe; tonight mode lists them even when there's nothing to prep; prep steps naming a swapped ingredient get "(use X)"
- Intake (Review UI + SMS): `classify_diet()` replaced the health-only call, so one call returns health + tag + swaps (no extra spend). Swaps whose phrase doesn't hit exactly one ingredient line are dropped. A failed call leaves `med_inspired` out (untagged, not "no")
- `build_recipe_md(swaps=...)`; idea activation keeps an existing recipe's swaps
- Not yet: weekly pick rules (6 tagged nights + 1 cheat, salad target) -- next step
- Tests: `check_healthy_swaps()`

### Swap requests for pasta, salmon and seafood (Dec 15 2026)
- "pasta"/"noodle" in a swap reason mapped to a "Pasta" label no recipe ever had: 0 matches, so a pasta request fell back to a random pick and "no more pasta" excluded nothing. `cs.is_pasta()` now checks the title and required ingredient lines (raw lines first, so "orzo, for serving" doesn't count): 45 pool recipes
- "salmon" mapped to Fish, which excluded all 9 Salmon-labeled recipes. Now "salmon" -> Salmon, "fish" -> Fish + Salmon, "seafood" -> Fish + Salmon + Shrimp (`_in_reason_group()`)
- Test: `check_swap_reason_groups()` fails if any swap keyword matches no recipe
- Data: Spicy Beef Bulgogi restored from the Maangchi page (beef, green onion, mushroom and 3 steps were missing; page republished). Ignored: Chicken Fricassee, Kashmiri Rajma Curry and Sheet Pan Meatballs (truncated ingredients or steps, never cooked)

### Protein balance: ingredient-based labels, repeat-protein penalty, vegetarian night (Dec 15 2026)
- Protein groups came from the title alone: Dal Tadka, Saag Paneer and the rajmas were "Other", baby back ribs/short ribs/chuck roast/pozole were "Other", Pasta with Sausage Ragu and Amatriciana were "Pasta/Veg". `cs.recipe_protein(name, meta)` now reads `ingredients_raw` + `ingredients`: no meat or fish = Vegetarian; broth/stock/bouillon, fish/oyster sauce and anchovy don't count. Main proteins outrank pork accents (bacon, pancetta...), a protein named in the title wins a tie, and the title can add meat but never make a dish vegetarian (catches truncated ingredient lists). "Pasta/Veg" is gone; "Other" now only means no ingredient data
- Pool after relabel: 138 chicken, 79 pork, 44 vegetarian, 16 beef, 13 shrimp, 11 lamb, 9 salmon, 4 fish, 3 turkey
- `_select_meals`: each night already holding a protein adds `cs.REPEAT_PROTEIN_PENALTY` (12) to that protein's candidates. Soft, not a cap (the Jul 2026 no-cap rule stands). Plus one reserved weeknight for a Vegetarian dish when the week has none (standing family rule)
- 400-week simulation: chicken 4.5 -> 2.4 nights/week, weeks with 3+ chicken 96% -> 38%, vegetarian 0.8 -> 1.4 with zero weeks missing one; pork 0.5 -> 1.2, beef 0.0 -> 0.6, seafood 0.3 -> 1.2
- Swap filters use the new labels (candidate `protein` field), so "something vegetarian" / "not chicken again" match the corrected groups. `suggest_meals.py` lists every group (Salmon, Shrimp and Turkey were never printed)
- Spicy Beef Bulgogi and Chicken Fricassee set `needs_review`: their ingredient lists are missing the meat line (shopping lists were wrong too)
- Tests: `check_protein_labels()`, `check_protein_balance()` (150 seeded real-data weeks)

### Pre-push planner check on real data (Dec 14 2026)
- `check_planner_real_data()` in `test_workflow.py`: 60 seeded weeks per direction ("", "don't care", "something new", a named dish + "random variety") on the real collection. Fails on any pick on cooldown / cooked within 3 weeks, any week over 2 per cuisine family, any recipe in over a third of weeks, or a direction with under 75% of the no-direction variety
- Verified against the Dec 13 code + data: fails naming Quick Green Chicken Chili, Shrimp Piccata (60/60 weeks) and Kare Raisu; the no-direction run passes there too, which is why the Nov fix looked fine
- Offline, no model calls; adds ~10s to the suite

### Cuisine cleanup + May PDF-migration repair (Dec 14 2026)
- 31 active recipes got a single cuisine (26 had none, 5 had joined ATK strings like "Chinese, Asia"); every active recipe now maps to a family
- `cuisine_family_map` (config.json, gitignored): regional Indian cuisines (Kerala, Tamilnadu, Chettinad, South Indian, Goan, Kashmiri, Punjabi, Awadhi, North Indian) -> Indian; Filipino/Indonesian/Uyghur/"Asian" -> Asian; Cajun -> American; Argentinian/Cuban/Peruvian/Caribbean -> new "Latin American" family. Before, each was its own family, so the max-2-per-family rule never applied to them
- `cuisine_name(value, known=...)` splits joined strings and keeps the first known cuisine, so ATK intake stops creating one-off families
- PDF migration audit: 12 of the 14 live recipes were intact (condensed, not cut). Homemade Pizza and Homemade Pizza Rolls rewritten (cut-off steps, tips merged into the last step, cook time in the title); both now `Claude (original)` -- the pizza's Serious Eats pan-pizza attribution didn't match its content -- and got `ingredients_raw`. Short ribs: doubled "1. 1." removed, time corrected to 8-9 hours slow cooking. Pages a1596fb

### Sunday flow tools for Keanu + a sealed test mode (Dec 14 2026)
- `get_meal_suggestions(requested_dishes=[{"recipe", "day"}])`: exact titles only; a day pins the night (over eating-out or an earlier pick); misses come back in `not_found` with a reason, unplaceable ones in `not_placed`. With requested_dishes the direction isn't parsed for dishes (no model call). Requested nights are kept by rebuilds
- `set_night(day, recipes, mode="replace|add|move_from:<day>", allow_duplicate=False)` before signoff: exact titles; add = two on one night; move trades two nights with no cooldown; replace gives outgoing recipes the cooldown. Errors change nothing
- Partner swaps now give the dishes she removes the decline cooldown (`_decline_removed`)
- Two-recipe nights no longer crash swap_meal / candidate selection / finalize (`_planned()` everywhere `selected_meals` values were assumed to be strings)
- Test mode leaked: on Dec 14 a sandbox approve_menu texted the partner a fake menu (send_menu_partner.py ran for real) and rewrote feedback_current.json. Test mode now moves every production path under the sandbox, records texts in `outbox_log.jsonl`, skips the feedback drain and partner refresh, and meal_swap.py refuses. `MENUBUILDER_TEST_DIR` / `MENUBUILDER_LLM_STUB` for per-process callers
- `check_sandbox_sealed()` runs a full fake week in a child process and fails if any file under cooking-state, the Dropbox cooking folder, or Keanu's pending/response files changes (directory mtimes included, so a consumed outbox file still counts)
- `test_workflow.py` makes no real API calls unless `--live-llm`

### Any menu direction quietly favored untagged recipes and skipped the cooldown (Dec 13 2026)
- `_direction_matches_cuisine("", ...)` was True for every direction ("" is a substring of any string), so the 26 recipes with no cuisine took the top tier whenever a direction was given ("something new", "don't care", "chimichurri pork chops plus random")
- `_select_meals` also injected never-tried recipes matching the direction; untried recipes were already in the pool, so this only added ones the filters rejected (decline cooldown, cooked within 3 weeks). Quick Green Chicken Chili, swapped out Nov 29, came back Dec 6 and Dec 13; Shrimp Piccata was in 100% of simulated weeks
- Fix: an empty cuisine (or empty direction) matches nothing; injection removed. 200-week simulation: directions now spread like no direction (239-253 distinct vs 253), zero cooldown skips. "Don't care"-style directions pick randomly across all cuisines
- Regression: `check_direction_keeps_filters()` in `test_workflow.py` (fails on the old code)

### Menu build fixes from the Dec 6 2026 session
- **Rebuild keeps nights picked by name**: `swap_meal` with a replacement (Keanu's carry-over included) records the night in activity `chosen_days`; `get_meal_suggestions` keeps those nights and puts named dishes on other nights. Returns `kept_days`. An auto-pick swap or a clear-day swap un-records the night. On Dec 6 "chimichurri pork chops plus random" put the pork chops over Monday's carry-over, and moving Monday back dropped them
- Partner "change all" still replaces every night, David's picks included (by design)
- **No stale "current plan"**: `current_plan_file` no longer falls back to the latest past plan. `get_current_plan` returns `{"found": false, "status": "not_finalized", "week_start", "selected_meals", "message"}` while a menu is being planned. The menu site's "this week" is empty on planning Sunday until finalize
- **Swaps into an ended week refused**: `execute_swap` / `reorder_days` return `{"success": false, "error": "week_ended"}`. `_parse_day_to_date` picks the year nearest today ("Sun 1/3" in late December is next January)

### Meal logging: "not made" counts as not cooked
- `log_meal_feedback("done")` matched skip wording against a short list that lacked "not made"; on 2026-11-29 four skipped meals were logged as cooked and their protein deducted from inventory
- Skip wording now lives in `NOT_COOKED_PHRASES` / `_is_not_cooked()`: adds "not made", "never made", "wasn't made", "skipped", "didn't get to", "never got to"
- "didn't eat" no longer counts as skipped -- "kids didn't eat it" means it was cooked
- The four 2026-11-29 entries and the two protein deductions were reversed by hand (backups: `*.bak_20261204_pre_notmade_repair`)

### `add_to_menu_queue(title, day="")` MCP tool
- Lets Keanu queue a recipe for next week; same `{title, added_date, day}` entry as the Review UI
- Exact title match only (case/punctuation aside); a miss returns `candidates` to confirm; active recipes only
- Re-adding an already queued title updates its day when one is given

## May 2026

### MCP Server (`mcp/menu_server.py`) — complete workflow
- MenuBuilder exposes the entire weekly menu workflow as 9 MCP tools over stdio
- Activity state owned by MenuBuilder at `menu_activity.json` (gitignored)
- Pre-signoff tools: `get_workflow_state`, `start_menu_workflow`, `log_meal_feedback`,
  `get_meal_suggestions`, `swap_meal`, `approve_menu`
- Post-signoff tools: `handle_partner_reply` (approval + swap parsing, auto-idea activation),
  `activate_idea_recipe` (manual fallback for ideas that can't be auto-fetched),
  `finalize_plan` (plan text + shopping CSV + app launch + prep guide via Keanu)
- `finalize_plan` generates REMINDERS via Claude Sonnet; falls back to plain day list
- Shopping CSV: Item / Notes(qty) / Date(cook date) — matches WeeklyShoppingList.app format
- Wired into Claude Code via `~/.claude.json` mcpServers config
- Requires Python 3.12 venv at `.venv/` — see `mcp/README.md`
- `admin_handle` added to `config.example.json` for prep guide delivery to David

## Mar 2026

### WeeklyShoppingList.app - Notes, Dates, and Categorization Fix
- Reminder name is now just the ingredient (e.g. "Ground pork") -- no qty or meal name in title
- Qty and meal name moved to the reminder **Notes** field (e.g. "1.5 lbs | Ground Pork with Ginger and Miso")
- Each reminder now has a **due date** set to the day the ingredient is needed
- Fixed a categorization bug where items were placed in the wrong Reminders group when the meal name contained "chicken" -- resolved by keeping meal names out of the reminder title
- CSV `For` column replaced with `Notes` (qty + meal name) and `Date` (YYYY-MM-DD) columns
- Script rewritten to write Python parser to a temp file to avoid shell quoting/escape issues
- Date set via integer year/month/day properties rather than string coercion (locale-safe)

### WeeklyMealCalendar.app - Timeout Fix
- Fixed AppleEvent timeout (-1712) errors when Calendar wasn't open before the app ran
- Script now explicitly activates Calendar and waits 2 seconds before adding events
- Switched from one bulk AppleScript call to one call per event for better reliability

## Feb 2026

### WeeklyMealCalendar.app
- `/Applications/WeeklyMealCalendar.app` reads the most recent meal plan and adds dinner events to the iCloud "Calendar" (the default empty calendar)
- Events start at 6 PM, end time based on actual cook time parsed from the meal plan
- Event notes include: health tag, cook time, reminder notes, Dropbox recipe URL
- Only adds events from today forward (skips past days)
- Run via: `open /Applications/WeeklyMealCalendar.app`
- Permission required: System Preferences > Security & Privacy > Privacy > Automation > Calendar

### WeeklyShoppingList.app
- `/Applications/WeeklyShoppingList.app` reads the most recent shopping CSV and populates the "Grocery" Reminders list
- Each reminder shows item name + which day it's needed (e.g. "Roma tomatoes - 2 lbs  [Wed]")
- Clears unchecked items before repopulating
- Partner's phone is shared on the "Grocery" list — updates sync automatically
- Auto-run at end of every meal plan generation: `open /Applications/WeeklyShoppingList.app`
- **Feb 2026**: Switched from "Weekly Shopping" list to built-in "Grocery" list

### Recipe PDF Standard
- All recipes stored as PDFs using Python `fpdf` library
- Standardized format: Title, Time, Ingredients, Instructions, Notes, Metadata section
- Metadata section includes: Source, Cuisine, Meal Type, Health, Times Cooked
