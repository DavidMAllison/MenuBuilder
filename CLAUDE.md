# MenuBuilder Project - Family Cooking Preferences

## Cooking Time Preferences by Day

### Weekdays (Monday-Friday)
- Target meal prep/cook time: ~1 hour or less
- Quick, efficient meals that fit busy weeknight schedules

### Weekends (Saturday & Sunday)
- Can accommodate longer cooking times
- Good days for more elaborate meals, slow-cooked dishes, or recipes with longer prep
- Can try new complex recipes

## Recipe Collection Location
- All recipes stored as Markdown files (`.md`) in: `~/Dropbox/LLMContext/cooking/recipes/` (local source of truth)
- Recipes also published to GitHub Pages: `https://davidmallison.github.io/menubuilder-recipes/` (web access, mobile-friendly)
- Recipes follow standardized format: Title, Time, Ingredients, Instructions, Notes
- **New recipes**: Always create as `.md` files in Dropbox AND push to the `menubuilder-recipes` GitHub repo. Do NOT create PDFs.
- **Attribution**: Always include "Adapted from [Source]" with a link to the original. Recipes are reworded/reformatted — not verbatim copies.

### Recipe Metadata System
- **Metadata file**: `~/Dropbox/LLMContext/cooking/recipe_metadata.json`
- **Tracked for each recipe**:
  - **Source**: Where recipe is from (e.g., "America's Test Kitchen", "Kenji Lopez-Alt")
  - **Cuisine Type**: Mexican, Chinese, Japanese, Italian, American, Indian, Thai, etc.
  - **Meal Timing**: Weeknight (<60 min) or Weekend (>60 min)
  - **Health Classification**:
    - Heart-Healthy: Low sat fat, low sodium, good for health goals
    - Moderate: Enjoy occasionally, can be modified
    - Indulgent: Special occasions, fun meals (max 1/week)
  - **Times Cooked**: Counter increments when meal is cooked
  - **Last Cooked Date**: `last_cooked_date` field (YYYY-MM-DD) — updated every time a meal is logged as cooked. Used by candidate filter to avoid repeating recent meals.
  - **Cooking Method**: `stovetop`, `oven`, `grill`, `slow_cooker`, `air_fryer`, `multi` -- all recipes populated as of Mar 2026. `air_fryer` added Oct 18 2026 (kept distinct from `oven` -- the simplicity is the point); `_infer_cooking_method()` checks for it before the oven keywords
  - **Nutritional Info** (when available): Calories, fat, saturated fat, sodium, protein, fiber per serving
  - **Cost** (added Aug 4 2026): `avg_cost_per_serving` (float, `null` until priceable), `cost_coverage_pct`, `cost_ingredients_matched`/`_total`, `cost_last_calculated`. Computed from `/Users/Shared/grocery/price_history.json` by `compute_meal_costs.py` -- rerun manually after new receipts land, not part of the Sunday workflow. `avg_cost_per_serving` only populates once `cost_coverage_pct` >= 50%; as of Aug 4 2026 receipt coverage is thin enough that no recipe clears that bar yet, so all values are currently `null` and this is expected, not a bug.
  - **Soup/Stew** (added Aug 22 2026): `is_soup` (bool). One tag covers both soups and stews. Auto-set at intake by `_infer_is_soup()` in `fill_menu_ideas.py` -- title keyword match on soup/stew/chowder/bisque/gumbo/posole/pozole/minestrone/jjigae. `chili` is deliberately excluded from the keyword list (too often a spice modifier -- "chili-rubbed", "chili oil" -- rather than the dish); tag actual chili recipes manually. Backfilled across the existing collection Aug 22 2026; the heuristic is title-only so it can miss soups that don't say "soup" in the name (e.g. Pappa al Pomodoro) -- correct manually in `recipe_metadata.json` if you spot a miss.
  - **Advance Prep** (added Oct 27 2026): `advance_prep_hours` (float) -- minimum *required* wait before serving (marinating, brining, soaking, chilling, rising). Set at intake by `intake_checks.run_intake_checks()`, which reads the instructions (sites' ld+json `totalTime` usually omits these -- Miso Chicken came in as "25 minutes" with a 24h marinade). The wait is also appended to `time` ("25 minutes plus 24 hours marinating") unless `time` already covers it. Effects: any value blocks `is_quick`; >= 4h dates the recipe's shopping items the day before and puts "Start X tonight (needs ...)" on the previous day's plan reminder and in the prep guide. Every `parse_minutes` reads active time only (stops at "plus", "+", "("). Backfilled on 40 recipes Oct 27 2026.
  - **Sub-recipes** (added Oct 27 2026): `condiment_deps` (list of `condiments.json` names). Intake follows the source page's ingredient links; a linked page that is itself a recipe, on an ingredient line that requires making it ("Homemade X", no store-bought/or/preferably), is filed in `condiments.json` + `condiments/*.md` and listed here. The shopping list expands its ingredients; `build_recipe_md(condiments=...)` adds a "Make first" link. Sauces/rubs/marinades go in `condiments.json`, never as `recipe_metadata.json` dinners. Unlinked "homemade X" lines are noted in `intake_warnings`.
  - **Chicken cut** (added Oct 28 2026): when breasts vs thighs doesn't matter, intake (`intake_checks.apply_cut_swap`) rewrites the line to "breasts or thighs" and the steps to give each cut's doneness (breasts 160F, thighs 175F), cook time and -- for acidic/enzymatic marinades -- marinating time (minimum never raised). Left alone: cut named in the title, bone-in/skin-on/ground/cutlets, pounded/stuffed/breaded technique, long braises and slow cookers. `cut_locked: true` opts a recipe out (Miso Chicken). Shopping list shows one "boneless skinless chicken breasts or thighs" item. Existing recipes: `backfill_chicken_cut.py`.
  - **Mediterranean-inspired + healthy swaps** (added Dec 19 2026): doctor recommended Mediterranean and both adults want to lose weight. `med_inspired` (bool) -- eats like a Mediterranean meal in any cuisine: vegetable/legume/whole-grain forward, lean protein (fish, poultry, beans, eggs, pork tenderloin/loin), olive oil and herbs; white rice/pasta/tortillas and cheese only in moderation. Not tagged: fried or breaded (including baked/air-fried breading -- David's call), cream/cheese/butter-based dishes, red meat or fatty pork as the main protein, pasta-centric or burger/pizza plates. `healthy_swaps` -- only on recipes that qualify after small changes (less butter/cheese, Greek yogurt, light coconut milk, brown rice, whole-wheat pasta, lean cut); the dish must stay recognizable. Swaps are always on: the shopping list buys the swapped ingredients, the prep guide lists them, and the recipe .md has a "Healthier Swaps" section. `is_salad` -- main-dish salads only. Rules and code in `healthy_swaps.py`; intake sets all three in the same model call as `health`. First pass done in-session Dec 19 2026: 244 of 350 active tagged (65 with swaps), 13 salads; written via `backfill_healthy_swaps.py --from`. `health` was left as-is. About 25 tagged recipes are a protein with no vegetable (e.g. Bi-Level Salmon, Seattle Teriyaki) -- they need a vegetable side when planned. **Healthy by default** (Dec 19 2026): the menu site's Diet filter starts on Healthy; the weekly email and the partner's SMS batch offer only `med_inspired` agent candidates (fewer picks rather than unhealthy padding). Agent candidates are tagged on disk by `tag_agent_results()` at the end of `fill_menu_ideas.py` (batched Haiku, untagged entries only); Review UI add reuses that stored tag. **Weekly picks** (Dec 19 2026): at most one cheat (non-`med_inspired`) night, one main-dish salad night; swaps stay healthy once the cheat is used unless the reason asks for a treat. `needs_veg_side` (55 protein-only dinners) adds salad greens to the shopping list and a side-salad line to the prep guide/reminder. `side_dish` (intake classification) keeps sides out of the dinner pool, email and partner batch
- **Usage**: JSON is the single source of truth for all metadata and ingredients. Recipe files contain only recipe content (title, ingredients, instructions, notes) -- no metadata footer.
- **Ingredients**: Each recipe entry has an `ingredients` array: `[{"name", "quantity", "unit", "category"}]`. Categories: Proteins, Produce, Dairy, Pantry/Asian, Dry Goods, Spices/Herbs. Populate when a recipe is first used in a meal plan.
- **Status**: `"active"` (in collection, .md file exists) | `"idea"` (in `recipe_metadata.json`, sourced but not yet tried) | `"disliked"` (tried, didn't like — .md file deleted, entry kept as tombstone) | `"ignored"` (decided to skip without trying)
- **Updates**: Times cooked increments automatically when user reports cooking a meal

## Weekly Meal Plans
- Weekly meal plans saved to: `~/Dropbox/LLMContext/cooking/weeklyplan/`
- Format: Plain text files named `mealplan_YYYY-MM-DD.txt`
- Cloud-based for access on phone
- **Plan format -- minimal, only what the apps need**:
  ```
  WEEKLY MEAL PLAN: Month DD - Month DD, YYYY

  ========================================
  DINNERS
  ========================================

  Mon M/DD  Recipe Name [Health] | Cook Time
            https://davidmallison.github.io/menubuilder-recipes/Recipe_Name

  ...

  BALANCE: N Heart-Healthy, N Moderate

  ========================================
  REMINDERS
  ========================================
  - MON: one-line timing note
  - TUE: one-line timing note
  ...
  ```
  - No LAST WEEK section, no LUNCHES, no SNACKS, no inline shopping list
  - Shopping list goes to `shopping_YYYY-MM-DD.csv` only
  - REMINDERS populate calendar event descriptions -- keep them to one line per day
- **Weekly balance**: 5-6 heart-healthy meals, 1 fun/indulgent meal okay
- **IMPORTANT - Meal logging before new menu**:
  - **ALWAYS ask the user to log last week's meals BEFORE generating a new menu**
  - Prompt: "Which meals did you cook last week? Any you didn't make or didn't enjoy?"
  - Do NOT skip this step -- it drives `times_cooked` and `last_cooked_date` updates
  - Gather feedback on new recipes
- **Historical tracking**: Use `last_cooked_date` in JSON -- do not re-read old plan files to check recency
  - Avoid meals cooked within the last 3 weeks
  - Monitor fried food frequency (max once every 2 weeks)

## Food Inventory
- Current inventory tracked in: `/Users/Shared/cooking-state/inventory.json` (path also in `config.json` as `inventory_path`)
- **Update process**: the partner texts receipt photos to Keanu → GroceryAgent parses and appends/updates items in `inventory.json`
- **Meal planning approach**:
  - Ideally recommend meals using existing inventory
  - Okay to suggest new things that require shopping, especially on weekends
  - Balance using what's on hand with trying new recipes
- **Tracking**: Remove items as they're used in meals

## Dietary Preferences & Restrictions

### Standing "Avoid/Prefer X" Facts
- **File**: `~/Dropbox/LLMContext/cooking/family_preferences.json` — flat `{date, person, preference}` list
- **Live-written by Keanu**: sms-assistant's `save_preference()` appends here automatically when a text matches its preference-signal keywords; `_load_preferences()` feeds the last 20 entries into Keanu's own SMS conversation context
- **Also the durable home for anything told directly in a MenuBuilder desktop session** ("stop suggesting X", "we've had too much Y") — append an entry here yourself rather than only noting it in Claude auto-memory, which can silently fall out of the memory index over time
- **Wired into candidate selection** (Aug 4 2026): `candidate_scoring.py`'s `load_family_preferences()`/`preference_flags_recipe()` matches a preference's text against recipe titles (plain substring match — the preference note must name the recipe by its exact title) and applies a +25 score penalty in `candidate_score()`, used by both `suggest_meals.py` and `mcp/menu_server.py`. It's a soft penalty, not a hard exclude, so a stale preference doesn't silently make a recipe permanently unpickable. For a harder, permanent-until-lifted exclude, set `recommend_hold: true` directly on the recipe's `recipe_metadata.json` entry instead (pre-existing mechanism, e.g. used for Pescado Agridulce).

### Health Requirements (PRIORITY)
- **Adult 1**: Managing cholesterol
  - Focus on: Lean proteins, fiber-rich foods, healthy fats (olive oil, avocado)
  - Limit: Saturated fats, red meat frequency, full-fat dairy, fried foods
  - Prioritize: Fish, chicken breast, whole grains, vegetables, fruits

- **Adult 2**: Managing blood pressure
  - Focus on: Low-sodium meals, potassium-rich foods (bananas, sweet potatoes, spinach)
  - Limit: Salt/sodium, processed foods, canned items with high sodium
  - Prioritize: Fresh ingredients, herbs for flavor instead of salt, DASH diet principles

### Spice Level
- Kids do not like spicy food
- Keep meals mild or offer spice on the side for adults

### Kids' Food Preferences
- **Takeout preferences**: Popeyes (preferred) > Chick-fil-A (acceptable)
- **Frozen meals**: Trader Joe's Orange Chicken (both parents and kids like)
- **Plain foods**: Kids prefer plain versions
  - Plain chicken (no sauce)
  - Plain pasta (no sauce)

### Recipe Structure Preference
- **Layered cooking**: When possible, design recipes so kids' portions can be pulled out before adding sauces/seasonings
- Examples:
  - Cook chicken fully, pull out kids' portions, then add sauce for adults
  - Cook pasta, pull out plain portions for kids, then toss remaining with sauce
- Not required for every recipe, but preferred when feasible

### Meal Variety Guidelines
- **Heart-healthy meals**: Prioritize 5-6 times per week
  - Fish (especially salmon, rich in omega-3s)
  - Chicken breast (lean protein)
  - Vegetarian options with beans/legumes
  - Whole grains
- **Fun/Indulgent meals**: ONE per week is okay
  - Fried foods, rich pasta dishes, red meat, etc.
  - Special occasions or weekend treats
  - Balance with rest of week's healthy eating
- **Red meat**: Limit to once per week or less
- **Fried food**: Maximum once every 2 weeks
- Balance comfort foods with lighter, healthier options while meeting health goals

## Recipe Development & Feedback

- **New meal suggestions**: Can recommend new meals not yet in the recipe collection during weekly planning
- **Feedback loop**: After the family tries a new meal:
  - If they liked it: Create standardized `.md` file, add to `~/Dropbox/LLMContext/cooking/recipes/`, add metadata entry
  - If they didn't like it: Document what specifically they didn't like to avoid in future recommendations

## Recipe Processing System

### Recipe Ideas Folder
- **Location**: `~/Dropbox/LLMContext/cooking/recipeideas/`
- **Purpose**: Inbox for human-sourced items only — user texts a URL or image from phone, SMS assistant writes it here. Nothing else touches this folder.
- **NEVER recommend items from this folder** — contents have not been reviewed and have no metadata. They are not candidates for weekly meal planning.
- **Processing**: On-demand only — user asks "any recipe ideas?" and we process them together. Not part of the weekly menu workflow.
- **Workflow**: User/SMS writes file → user asks to review → show each file (title, source URL), check for duplicates against `recipe_metadata.json` → user confirms → **fetch URL and extract ingredients + instructions** → add complete entry to `recipe_metadata.json` as `status: "active"` with a `.md` file → delete the file
- **If fetch fails**: do NOT add a partial entry. Leave the file in the inbox and ask the user to paste the recipe content.

### Two paths into recipe_metadata.json
- **Agent pipeline** (`fill_menu_ideas.py`): automated. Runs cuisine agents → fetches full recipe data → writes results to `/tmp/*_agent_results_{uid}.json` only. Does NOT write to `recipe_metadata.json` or create `.md` files. The Recipe Review UI (`/New` view) is the gate — user reviews cards and clicks **Add to Collection**, which triggers Haiku classification and writes the entry.
- **Human inbox** (`recipeideas/` folder): always manual. User reviews → confirms → fetch URL → write complete entry to JSON + create `.md` → delete inbox file.

### Recipe Source Patterns
When adding a new chef or recipe site, consult **`recipe_source_patterns.md`** in the project root. It defines five patterns (website, website+video, YouTube-description, YouTube-transcript, paywalled) with a decision tree, extraction technique for each, and routing rules for multi-source agents. All new sources must map to one of these patterns and use the shared `yt_utils.py` helpers for YouTube content.

### JSON invariant — no naked entries
**Every entry in `recipe_metadata.json` must have `ingredients_raw` and `instructions` populated.** No title-only or URL-only stubs. If an entry can't be written with full data, it doesn't get written at all — it stays in the inbox or is skipped by the agent. This rule applies at write time for all new entries going forward.
- **`needs_review: true`** keeps a recipe out of meal planning (step counts can't tell a short recipe from a truncated one). Clear it by hand only after reading the full recipe -- nothing clears it automatically.

## Tools
- **WeeklyShoppingList.app** -- populates "Grocery" Reminders list from the meal plan. Run: `open /Applications/WeeklyShoppingList.app`
- **WeeklyMealCalendar.app** -- adds dinner events to iCloud "Calendar" from meal plan. Run: `open /Applications/WeeklyMealCalendar.app`
- **github_sync.py** -- publishes recipe/condiment `.md` files to the GitHub Pages repo. Keanu runs as allisonbot and can't write the repo or push, so intake paths call `request_publish()` (spool: `/Users/Shared/cooking-state/publish_requests/`) and the `com.menubuilder.githubsync` LaunchAgent publishes as davidallison (log: `github_sync.log`). The Review UI calls `publish()` directly. No fetch/rebase -- a rejected push is logged and retried every 10 min. Any new write path that creates a recipe `.md` must call `request_publish()`.
- **No family names in tracked files** -- the partner's and kids' names, phones and emails never go in code, comments, docs, file names or commit messages (history was rewritten Oct 28 2026 to remove them). Say "partner"/"kid"; anything that must show the real name at runtime (calendar titles, texts) reads `partner_name` from gitignored `config.json`.
- See `release-notes.md` for details on implemented features
- See `backlog.md` for planned features

## SMS Assistant
- **Location**: `/Users/Shared/sms-assistant/` (canonical — `~/projects/personal/sms-assistant/` is a stale stub, do not use)
- **Purpose**: Allows texting the assistant (Keanu) from a phone to query meal plans, recipes, and inventory
- **How it works**: Python polling script against `chat.db`; sends replies via AppleScript. No Twilio, ngrok, or FastAPI involved.
- **To start**: `cd /Users/Shared/sms-assistant && ./start.sh`
- **Guardrails**: Phone number whitelist in `config/settings.yaml`. System prompt in `system_prompts/menu.txt`. Neither can be changed via SMS.
- **Feedback queue**: Keanu writes recipe feedback to `/Users/Shared/cooking-state/feedback_queue.json`. Drained into `feedback_current.json` by `process_feedback_queue.py`, run at the start of each menu workflow (step 0) AND hourly via the `com.menubuilder.feedbacksync` LaunchAgent -- keeps SMS feedback in sync with any feedback given directly in a session, rather than sitting in the queue until Sunday. The hourly sync only drains the queue; it does not apply feedback to `recipe_metadata.json` -- that still happens at the Sunday review step per the rules below.
- **Menu approval**: After sending the weekly menu via `send_menu_partner.py`, Keanu captures the partner's reply and writes it to `/Users/Shared/sms-assistant/menu_feedback_response.json`. MenuBuilder reads this file after approval.

## Meal Plan Generation Rules

### Shopping List
- **Use JSON ingredients first**: If a recipe has an `ingredients` array in `recipe_metadata.json`, use that -- do NOT read the recipe file.
- **Fall back to `ingredients_raw`** if `ingredients` is absent or empty: idea recipes added via fill_menu_ideas.py have an `ingredients_raw` field (list of raw strings, e.g. `"¾ cup toor dal"`). Use these directly — format each as the full raw string in the Item column, with quantity already included. No need to parse.
- **Fall back to .md file** only if neither `ingredients` nor `ingredients_raw` is present. After reading the file, add the ingredients to the JSON for next time.
- **Write to CSV only** (`shopping_YYYY-MM-DD.csv`) -- do NOT append to the meal plan txt
- Aggregate shared ingredients across recipes (e.g., total lemons, total chicken broth)
- Flag when inventory items may not cover recipe quantities (e.g., short ribs recipe needs 5 lbs but only 2 ribs in stock)

### Recipe Links
- **ALWAYS include GitHub Pages URLs** in meal plans for each recipe
- Format: `{github_pages_base_url}/{Filename_without_extension}` — get the base URL from `config.json` (`github_pages_base_url`)
- Example: `https://davidmallison.github.io/menubuilder-recipes/Korean_Chicken_Bulgogi`
- For recipes not yet on GitHub Pages (PDF-only, unconverted): fall back to `{dropbox_recipe_base_url}&preview=Filename.pdf`

### Recipe Processing
- When converting recipes from recipeideas to recipes folder, **delete the source file from recipeideas** after the standardized `.md` file is created
- Verify recipe times against actual recipe file content -- metadata times are sometimes wrong

### Time Accuracy
- Always verify cook times from the actual recipe file, not from the metadata (some entries are inaccurate)
- Note marinating time separately (e.g., "1 hour plus 1 hour marinating") -- and set `advance_prep_hours`; the text alone doesn't stop a quick-night pick
- Recipes over 60 minutes of *active* time should be classified as Weekend meal_type (a 24h marinade with a 25-minute cook is still a weeknight meal, started the night before)

## Menu Generation Workflow

**Before starting: check for active SMS session** -- call `get_workflow_state` (MCP tool). If state is not `idle` or `complete`, a Sunday SMS workflow is already in progress. Resume from the current state rather than starting fresh:
- `awaiting_meal_logging` → pick up at step 1
- `awaiting_suggestions` → pick up at step 2 (meals logged; check schedule, then candidates)
- `awaiting_meal_approval` → pick up at step 4
- `awaiting_partner_signoff` → pick up at step 6
- `awaiting_idea_activation` → step 6 (idea recipes on the menu need content before finalizing)
- `awaiting_finalization` → pick up at step 7

0. **Drain SMS feedback queue** -- `python3 ~/projects/personal/MenuBuilder/process_feedback_queue.py`. This reads `/Users/Shared/cooking-state/feedback_queue.json` and appends entries to `feedback_current.json`, then empties the queue. Run this before step 1 so queue feedback is available during meal logging. If the queue is empty, move on. (An hourly LaunchAgent already keeps this drained day-to-day -- this step is a final guarantee of freshness right before meal logging.)
   - Entries with `sentiment: "disliked"` should be flagged during step 1.
   - Entries with `sentiment: "mixed"` should be surfaced for review before including the recipe this week.
1. **Log last week's meals** -- read `feedback_current.json` and the previous week's `mealplan_YYYY-MM-DD.txt`. Process each meal using these rules:
   - **`not_cooked` in feedback_current.json** → skip; do not increment times_cooked or last_cooked_date
   - **`disliked` in feedback_current.json** → flag for tombstone discussion (do not auto-delete); confirm with user, then delete `.md` file and set `status: "disliked"` in JSON
   - **First-cook recipe (`times_cooked == 0`) with no feedback entry** → ask: "You tried [recipe] for the first time — what did you think? Keep it in rotation?" Yes → log as cooked. No → tombstone after confirmation.
   - **All other meals** (established recipes, no feedback entry) → auto-log as cooked: increment `times_cooked`, set `last_cooked_date`. No prompting.
   Finalize by calling `log_meal_feedback("done")` -- it clears only the `feedback_current.json` entries that existed when `start_menu_workflow` ran (snapshotted then, diffed at clear time), so anything appended mid-conversation (hourly `com.menubuilder.feedbacksync` job, a live SMS) survives into the next cycle instead of being silently wiped. Don't hand-edit `feedback_current.json` to "clear" it -- always go through this tool.
   - **Do not ask for feedback on established recipes** — if they have something to share they'll bring it up.
2. **Check schedule** -- read `~/projects/personal/FamilySchedule/schedule.json` and review `weekly_overrides` for the upcoming week. Identify any evening events that run into dinner time — those nights need quick-cook meals (slow cooker, ≤35 min, or leftovers). Ask the user about any one-off changes not yet in the file.
3. **Run candidate filter** -- `python3 ~/projects/personal/MenuBuilder/suggest_meals.py`. Based on the schedule review in step 2, pass `--quick` for any evenings with late-running events (e.g. `--quick tue,thu`). The script filters by `last_cooked_date`, health balance, protein variety, cuisine variety, and seasonal method. Use its output as the candidate pool -- do not re-scan the JSON manually.
   - **Budget context**: `suggest_meals.py` already prints this (`BUDGET: ...`) — no separate file read needed. If `suggested_weekly_spend` is low (tight week), prioritize inventory-heavy meals and avoid recipes that require many fresh or specialty ingredients. Mention the budget posture to the user before proposing candidates. (Real file: `/Users/Shared/grocery/grocery_budget_status.json` — the old `~/Dropbox/LLMContext/Personal/` copy is dead, frozen since the GroceryAgent pipeline moved; fixed Aug 4 2026.)
   - **Thin pool check**: If fewer than 5 candidates or the list is weak on variety, mention it and ask: "The idea pool is light on [cuisine] — want me to run an agent to add some options before we pick?" Do NOT run agents silently or by default. Agents are outside the workflow; they add latency and return unclassified recipes that need metadata before they can be scored.
4. **Propose recipe names only** -- before presenting, verify the 7-meal list against the Variety Rules above (protein limits, max 2 per cuisine family, at least 1 newer recipe). Adjust candidates if needed, then present. Let user approve/swap before generating.
5. **Send to the partner** -- `python3 ~/projects/personal/MenuBuilder/send_menu_partner.py` (day + meal name, each followed by its recipe link).
   - **SMS link rule**: before the plan is finalized, every recipe name in a text is followed by its recipe URL. Once finalized, the text is only `Plan ready! <review_ui_base_url>` to David and the partner -- the site already lists the week's plan, so no day list or per-recipe links. Note: the site (`.local`) only works on home wifi; Cloudflare Tunnel fix on hold.
6. **The partner approves** -- wait for her reply in `/Users/Shared/sms-assistant/menu_feedback_response.json`. Apply any changes.
7. **Generate meal plan** -- save `mealplan_YYYY-MM-DD.txt` (minimal format) + `shopping_YYYY-MM-DD.csv`
8. **Run apps** -- `open /Applications/WeeklyShoppingList.app` then `open /Applications/WeeklyMealCalendar.app`
9. **Send prep guide** -- via Keanu

## Learned Preferences

### Variety Rules (enforce at step 4 before proposing)
- **Protein variety** -- intentionally NOT capped (removed Jul 26 2026, see [[bug_candidate_selection_variety_jul26]]/David's explicit call). A hard "max 2 chicken/max 1 other protein" cap was enforced in code, but caused more friction than value (blocked swaps, forced picks toward whatever wasn't capped yet). Protein distribution is left to natural randomness in candidate selection now -- do not re-add a protein cap without checking with David first. **Soft balance added Dec 15 2026 (David approved):** protein groups are read from ingredients (`cs.recipe_protein`), each repeat of a protein in the week adds a +12 score penalty (`REPEAT_PROTEIN_PENALTY`), and one weeknight is reserved for a vegetarian dish. Still no hard cap -- swaps are never blocked.
- **Cuisine variety** -- max 2 meals from the same cuisine family (Asian, Mexican, Italian, etc.) per week. "Asian" counts as one family — Japanese + Korean + Chinese = 3 Asian meals is too many.
- **New recipe pressure** -- at least 1 meal per week should be a recipe not cooked in the last 6 weeks, ideally from the `idea` list. Agents (mexican_agent, asian_agent, indian_agent, chef_agent) feed the idea pool between cycles — they don't run during planning. Don't default to the same rotation every week.
- **Cross-check before proposing** -- before presenting the 7-meal list, verify: no cuisine family appears more than twice, at least 1 is relatively new to the rotation. (No protein check -- see above.)

### Other Preferences
- **No duplicate proteins in a week** -- e.g., don't put salmon on two nights
- **Hoisin-Glazed Pork Tenderloin** -- fine to include now that the recipe pool is large enough to rotate naturally; don't over-represent pork tenderloin but no longer needs a blanket avoid
- **Incorporate new recipes regularly** -- pull from `times_cooked: 0` entries in recipe_metadata.json (all recipes are now `status: "active"` at intake) for variety
- **Cuisine variety matters** -- aim for zero cuisine repeats across the week when possible
- **Prefer direct, concise meal plans** -- no verbose notes in the plan file
- **Coconut Chicken Curry** -- family hit, kids ate the chicken. Good rotation candidate.
- **Asian Chicken Lettuce Wraps** -- kids liked them. Serve mushrooms on the side, not mixed into the meat. Works well as part of a spread (with wontons, soup dumplings, edamame) rather than standalone.
- **Lettuce wraps as a component** -- lighter recipes work better when paired with sides as a multi-dish meal
- **Herb-Marinated Lamb Rib Chops** -- new recipe Feb 2026. Buy double-cut frenched rib chops from Whole Foods. Cooked with herb rub (rosemary/thyme/oregano) + mint-dill sauce + white wine pan jus. First cook.
- **Pork Chops with White Wine and Herb Pan Sauce** -- new recipe Feb 2026. Good use of fresh herbs and white wine. Simple French technique, weeknight-friendly.
- **Vietnamese Lemongrass Chicken Bowl (Bun Ga Nuong)** -- family loved it. ~45 min active. Marinate 30 min to 2 hrs max -- lime in marinade breaks down chicken if left longer. Kids get plain chicken and noodles, skip Nuoc Cham.
