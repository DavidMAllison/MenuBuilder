# MenuBuilder

A personal meal planning system built around real family constraints — health goals, picky kids, busy weeknights, and a rotating recipe library. Designed to reduce the weekly "what's for dinner" decision fatigue while hitting dietary targets consistently.

## What It Does

- **Weekly meal planning**: Proposes 7 dinners tailored to the week's schedule, health balance, and what's already in the fridge
- **Recipe candidate scoring**: Filters recipes by recency, health classification, protein variety, cuisine variety, and seasonal cooking method. A recipe swapped out mid-week or logged as not cooked gets a 3-week decline cooldown so it doesn't just resurface the following week. Each day is a weighted random pick across every eligible recipe (`weighted_pick()`; Heart-Healthy ~6x the odds), recency counts at most 8 weeks so untried recipes don't crowd out proven ones, one slot a week is reserved for an untried recipe, and one weeknight for a vegetarian dish. Protein groups are read from ingredients (`recipe_protein()`: no meat or fish = Vegetarian; the title can add meat but never make a dish vegetarian), and each repeat of a protein within the week adds a soft +12 score penalty (`REPEAT_PROTEIN_PENALTY`) -- no hard cap
- **Shopping list generation**: Aggregates ingredients across the week's plan into a structured CSV, synced into iOS Reminders via EventKit
- **Calendar integration**: Adds dinner events to iCloud Calendar with cook times and recipe links, synced via EventKit
- **Feedback loop**: Tracks which meals the family liked, surfaces family-favorite signals in future candidate scoring
- **SMS assistant**: Companion WhatsApp bot for querying recipes, meal plans, and inventory from a phone (separate project)
- **Recipe discovery agents**: Automated agents that source new recipe ideas from regional cuisine sites and named chefs. All agents are accessed through a single orchestrator (`recipe_agent.py` / `recipe` CLI). Since Dec 2026 every cuisine agent (Mexican, Chef, Asian, Indian, Italian, Mediterranean) hunts healthy dinners: they share `agent_common.py` -- one Sonnet 5.5 search/fetch loop, a prompt built on `MED_RUBRIC` (main dishes, little chicken, everyday fish, low sodium, mild), round-up/nav search hits dropped, and only recipes the model keeps (`keep_recipe`) are returned and queued. Fetches are throttled per site (`polite_fetch()`: 30s between Serious Eats or Smitten Kitchen pages, 5s elsewhere) and a page refused with 403/429 isn't fetched again in the run -- those two sites refuse bursts, and nothing here is real time.
  - **Mexican** — Pati Jinich, Rick Bayless, Cooking Con Claudia, De Mi Rancho a Tu Cocina (Doña Ángela)
  - **Chef** — Alton Brown, Smitten Kitchen (Deb Perelman), Chetna Makan, J. Kenji López-Alt (YouTube)
  - **Asian** — Just One Cookbook (Japanese), Korean Bapsang (Korean; replaced Maangchi, which 403s everything), Hot Thai Kitchen (Thai), Viet World Kitchen (Vietnamese), Woks of Life (Chinese)
  - **Indian** — Indian Healthy Recipes, Hebbars Kitchen, Chetna Makan, Kannamma Cooks (South Indian/Tamil), Ranveer Brar, Archana's Kitchen
  - **Italian** — Giallo Zafferano, Cucchiaio d'Argento, Memorie di Angelina (Frank Fariello)
  - **Mediterranean** — Mediterranean Living (Bill Bradley, RD), Olive Tomato (Elena Paravantes, MS, RD), Dishing Out Health (Jamie Vespa, MS, RD), The Mediterranean Dish, Feasting at Home
  - **Sites** — Serious Eats (cached sitemap search: a slug must hold every ingredient word of the query; method/format words like "skillet" or "soup" only rank). On the shared healthy loop and keep gate since Dec 22 2026. Refuses bursts with 403; at the 30s throttle most fetches succeed.
  - **ATK** (`atk_agent.py`) — America's Test Kitchen via saved favorites collections. Playwright for paywall auth, httpx + cookies for fetches. Pulls "Try Out", "Sunday Dinner", "Dinners" collections; falls back to top-rated. Accessible as `sync_atk_recipes` MCP tool or `python3 atk_agent.py`.
- **Sunday auto-generation**: launchd cron fires at 9 AM every Sunday, kicks off a guided SMS workflow — collects last-week feedback, schedule changes, and cuisine preferences before proposing candidates
- **Variety enforcement**: `suggest_meals.py` scores candidates with a soft repeat-protein penalty (no hard cap), a weekly vegetarian night, cuisine family caps (max 2 per family), and new-recipe pressure (at least 1 recipe not cooked in 6+ weeks)
- **Agent eval harness**: Three-tier automated evaluation for each agent — source routing check, parse completeness check, and human review template. Prompt suites in `eval/`.
- **Recipe web hosting**: Recipe collection published to [GitHub Pages](https://davidmallison.github.io/menubuilder-recipes/) as styled HTML — clean mobile URLs, no login required, replaces Dropbox preview links

## Design Decisions

**JSON as single source of truth.** All recipe metadata lives in `recipe_metadata.json` — health classification, cuisine type, cook time, cooking method, times cooked, last cooked date, and a structured ingredients array. Recipe `.md` files contain only recipe content (title, ingredients, instructions, notes) — no metadata. This lets the planning system work entirely from the JSON without re-parsing recipe files on every run, reducing token usage and improving planning speed.

**Recipe `.md` files over PDFs.** Recipes are stored as plain Markdown files rather than PDFs. This means Claude can read recipe content directly without parsing, the SMS assistant can serve recipe text inline, and the files render cleanly on GitHub Pages for mobile access during cooking. All recipes are adapted and reformatted from their original sources — the original source link is included in each file for reference.

**Scoring over hard rules.** `suggest_meals.py` produces a ranked candidate list rather than making the final selection. A scoring function penalizes recently-cooked meals, overused recipes, and indulgent options while rewarding heart-healthy choices, family favorites, and in-season grill meals. The human makes the final call from the ranked list.

**Constraint-driven health balance.** The family has specific dietary goals (managing cholesterol and blood pressure). Rather than tracking macros, the system classifies each recipe as Heart-Healthy / Moderate / Indulgent and enforces a weekly ratio (5-6 heart-healthy, max 1 indulgent). Simple enough to maintain, effective enough to shift eating patterns.

**Kids-friendly layered cooking.** Recipes are structured where possible so kids' plain portions can be pulled before adding adult sauces — one meal, two outcomes, no separate cooking.

**Claude Code as the planning interface.** The AI assistant handles the conversational workflow — logging last week's meals, checking the schedule, running the candidate script, proposing options, generating the plan file, and triggering the Reminders/Calendar sync. The Python tooling handles deterministic filtering and file I/O.

## Repository Structure

```
suggest_meals.py              # Candidate meal filter — run before each weekly plan
candidate_scoring.py          # Shared candidate filtering/scoring/inventory-matching (carries med_inspired/is_salad/needs_veg_side; skips side_dish; protein labels read through healthy swaps) — imported by suggest_meals.py and mcp/menu_server.py so the two paths can't drift
workflow_smoketest.py         # Pre-flight check — GitHub publish, .md structure, state paths, app binaries, TCC, ATK session expiry (27 checks)
restart_mcp.sh                # Kill stale menu_server.py MCP subprocess(es) so the next tool call runs current code
ruff.toml                     # Lint config (pyflakes F + pycodestyle E4/E7/E9)
requirements.txt              # Pinned dependency versions
process_feedback_queue.py     # Drain SMS feedback queue into feedback_current.json
meal_swap.py                  # Post-finalize swaps (Keanu calls directly): execute_swap (a recipe it adds gets a complete entry + intake checks; rebuilds the shopping CSV from the plan) and reorder_days (switch two nights, no decline cooldown, calendar-only resync). Refuses under MENUBUILDER_TEST_DIR (no sandbox mode)
plan_utils.py                 # Shared by the MCP server, Review UI and meal_swap: current_plan_file (which week counts as "this week" -- covering today, else upcoming, else none -- an ended week is never "this week"), find_recipe_key (exact apart from case/punctuation — never guesses), name_candidates (what a typed name could mean, for confirming with a person), build_shopping_csv, day-before marinade reminders, is_condiment_title (sauce vs dinner, for the agent pipeline and suggest_meals)
recipe_fetch.py               # Shared recipe-page fetch for every intake path (MCP server, meal_swap, intake_checks): ld+json Recipe → title/time/servings/ingredients/steps, HTML-decoded
send_menu_partner.py          # Send weekly menu to partner for approval via Keanu
show_inventory.py             # Opens browser with full inventory grouped by category
recipe_agent.py               # Recipe search orchestrator — single entry point for all agents
agent_common.py               # Shared by the cuisine agents: AGENT_MODEL, run_tool_loop() (search/fetch/keep loop, 40-turn cap), healthy_brief() (MED_RUBRIC prompt block), clean_results() (drops round-ups/nav hits), KEEP_TOOL/KeepGate, polite_fetch() (per-site spacing, no refetch of refused URLs)
mexican_agent.py              # Mexican recipe sources (Pati Jinich, Rick Bayless, Mexico in My Kitchen, Cooking con Claudia, De Mi Rancho)
asian_agent.py                # Asian recipe sources (JOC, Korean Bapsang, Hot Thai Kitchen, Viet World Kitchen, Woks of Life)
indian_agent.py               # Indian recipe sources (Indian Healthy Recipes, Hebbars Kitchen, Chetna Makan, Kannamma Cooks, Ranveer Brar, Archana's Kitchen)
chef_agent.py                 # Chef recipe sources (Alton Brown, Smitten Kitchen, Chetna Makan, Kenji López-Alt)
italian_agent.py              # Italian recipe sources (Giallo Zafferano via Playwright, Cucchiaio via httpx -- it refuses headless browsers, Memorie di Angelina)
mediterranean_agent.py        # Healthy Mediterranean-diet agent: 5 dietitian/Med-specialist sources, honest httpx User-Agent
sites_agent.py                # Cross-cuisine sites (Serious Eats) -- shared run_tool_loop + keep gate
yt_utils.py                   # Shared YouTube helpers — fetch_transcript(), enrich_recipe_from_transcript(); used by chef_agent and mexican_agent; needs `youtube-transcript-api` (in requirements.txt)
recipe_source_patterns.md     # Decision tree for adding new recipe sources — five patterns (website, website+video, YT-description, YT-transcript, paywalled) with extraction technique and routing rules
atk_agent.py                  # America's Test Kitchen — syncs saved ATK collections into recipe_metadata.json (paywall auth via Playwright, httpx for fetches)
fill_menu_ideas.py            # Run all agents in parallel and add new results to recipe_metadata.json as status="active"; after each run, sweeps agent_results/*.json clean of dismissed and already-in-collection entries (durable list at /Users/Shared/cooking-state/dismissed_recipes.json). `--include-dismissed` skips the dismissed-recipe filter for a deliberate search; also exposed as a checkbox in the Review UI's Run Agents panel.
intake_checks.py              # Shared intake checks (Review UI + SMS + meal swap) — required waits from instructions → advance_prep_hours + "plus N hours marinating" in time; linked sub-recipes → condiments.json + condiment_deps; single-cut boneless chicken → "breasts or thighs" with per-cut doneness/marinating (skipped when `cut_locked`). Backfilled Oct 27 2026
healthy_swaps.py              # Mediterranean-inspired tag (Dec 19 2026): MED_RUBRIC, classify_diet() (health + med_inspired + healthy_swaps in the one intake call), apply_swaps() for the shopping list, annotate_prep()/swap_lines() for the prep guide, upsert_swaps_section() for the recipe .md, infer_is_salad()/infer_is_soup() (both set by diet_fields() on every intake path); classify_diet_batch()/tag_agent_results() tag agent candidates on disk at the end of fill_menu_ideas.py, stored_diet() lets the Review UI reuse that tag
backfill_healthy_swaps.py     # No-API writer for session-made tags: --from F sets med_inspired/is_salad/healthy_swaps, rewrites only the Healthier Swaps section of each .md, publishes (--dry-run, --no-publish)
backfill_chicken_cut.py       # Chicken cut rule for existing recipes: --preview saves verdicts for review, --apply writes exactly those (edits .md in place), --lock TITLE sets cut_locked
github_sync.py                # Publish recipe/condiment .md to GitHub Pages. request_publish() spools a request (any account, e.g. Keanu as allisonbot); the com.menubuilder.githubsync LaunchAgent (plist in repo root) drains it and pushes as davidallison. Review UI calls publish() directly. No fetch/rebase; failed pushes retry every 10 min
prep_utils.py                 # Shared prep classification — prompt, classify_prep(), parse_md_instructions(); used by fill_menu_ideas and menu_server
backfill_prep.py              # Re-runnable backfill of prep_components/prep_notes for recipes never classified (--include-empty also retries empty lists); --dry-run --save F, then --from F writes exactly what was previewed
backfill_ingredients.py       # Re-runnable: Haiku batch-parses ingredients_raw → structured ingredients array for all active recipes
suggest_lunch.py              # Scores lunch candidates for the partner — filters lunch_suitable recipes, avoids last 4 weeks
trigger_lunch_saturday.py     # launchd Saturday 10 AM: sends 3 lunch options to the partner via Keanu
trigger_lunch_nudge.py        # launchd Saturday 6 PM: nudges if the partner hasn't picked yet
save_to_recipeideas.py        # Save agent results to the recipeideas inbox
generate_github_pages_data.py # Generate _data/recipes.json for GitHub Pages — run after metadata changes
migrate_plan_to_json.py       # One-shot (re-runnable) migration of mealplan_*.txt → mealplan_*.json
meal_costing.py               # Estimates avg_cost_per_serving for a recipe from grocery price history; conservative unit-family matching + ingredient_portion_overrides for bulk/portioned items
compute_meal_costs.py         # Runs meal_costing across every active recipe, writes avg_cost_per_serving + coverage stats into recipe_metadata.json — rerun manually after new receipts land
pick_partner_batch.py          # Selects 5 fresh idea-queue candidates for the partner's SMS batch review, excluding anything already sent or in the collection; healthy_only (default) keeps only med_inspired candidates
refresh_partner_queue_worker.py # Background worker spawned by the refresh_partner_recipe_queue MCP tool — runs all 6 recipe agents, then texts a fresh batch when done
build_weekly_recipe_email.py  # Builds and sends the weekly 10-pick recipe-idea email via SMTP — no LLM call in the send path; healthy (med_inspired) picks only, via gather_candidates()
recipe_review_server.py       # Local recipe review web UI server (port 5051) — Flask, session auth, metadata cache, RAG search, Queue tab, partner batch review, email-action click-through
eventkit_helpers.py           # Shared EventKit store/authorization helpers used by shopping_list_sync.py and meal_calendar_sync.py
shopping_list_sync.py         # Writes shopping_YYYY-MM-DD.csv into the iOS Grocery Reminders list via EventKit (replaces WeeklyShoppingList.app)
meal_calendar_sync.py         # Writes the week's meal plan into iCloud Calendar via EventKit (replaces WeeklyMealCalendar.app)
run_shopping_list.sh          # Manual terminal fallback for shopping_list_sync.py
run_meal_calendar.sh          # Manual terminal fallback for meal_calendar_sync.py
test_eventkit_sync.py         # Validates EventKit sync scripts (idempotency, real writes) outside the full smoketest
test_workflow.py              # Pre-push regression suite. No real API calls unless --live-llm (model calls are blocked or mocked)
sandbox_guard_week.py         # One fake week through the sandbox (run by test_workflow's check_sandbox_sealed, which fails if any file outside the sandbox changes)
WeeklyShoppingList_backup.applescript # Retired AppleScript source for WeeklyShoppingList.app — kept as manual fallback only, EventKit sync is primary
WeeklyMealCalendar_backup.applescript # Retired AppleScript source for WeeklyMealCalendar.app — kept as manual fallback only, EventKit sync is primary
recipe_review/
  index.html                  # Recipe review UI — This Week grid, Full Collection, New Recipes, Queue views; semantic search; Type filter (Dinner/Lunch/Condiment)
  login.html                  # Login page for recipe review UI
eval_mexican_agent.py         # Eval harness for mexican_agent
eval_chef_agent.py            # Eval harness for chef_agent
eval/                         # Eval prompt suites (mexican_prompts.json, chef_prompts.json)
mcp/
  menu_server.py              # MCP server — exposes workflow tools over stdio; get_prep_guide is on-demand with mode=weekly|tonight|auto
  README.md                   # MCP setup and Claude Code wiring instructions
recipe_metadata.json          # (not committed) Single source of truth for all recipe data
config.json                   # (not committed) Local paths and settings — no secrets (moved to .env)
.env.example                  # Template for secrets (YouTube API key, ATK credentials, Flask secret, review password hash) — copy to .env, loaded via python-dotenv
CLAUDE.md                     # AI assistant context and workflow instructions
backlog.md                    # Planned features
release-notes.md              # Shipped features log
```

## MCP Server

`mcp/menu_server.py` exposes the weekly menu workflow as 30 tools callable from Claude Code
or any MCP-compatible client (e.g. Keanu via SMS). The table below covers the core workflow;
not every tool is listed.

| Tool | What it does |
|---|---|
| `get_workflow_state` | Returns current workflow step and state data; flags `stale_code_warning` if `menu_server.py` changed on disk since this process started (run `restart_mcp.sh`) |
| `cancel_workflow` | Resets an in-progress workflow to idle — abandon a build started by mistake, or stand down when a plan was already built through another channel. Idempotent |
| `start_menu_workflow` | Drains feedback queue, loads last week, initializes activity. Refuses a week that already has a plan file unless `replan=True` |
| `log_meal_feedback` | Records last-week ratings; `"done"` finalizes and advances state |
| `get_meal_suggestions` | Scores candidates, auto-selects 7 meals for the week; each candidate carries `url`, plus `selected_meal_urls` so SMS recommendations can put a link after each recipe name. Nights the schedule notes already decide ("Sunday: rotisserie lamb") are kept: an exact recipe name uses that recipe, anything else stays in the user's words with no link or shopping, and `home_dish_notes` lists recipes it might mean. A dish named in `cuisine_direction` ("red curry pasta one night") gets the best-matching recipe on a night of its own, reported in `dish_placements` |
| `advance_to_meal_approval` | Writes selected meals into menu_activity.json; bridges local SMS phase to MCP bridge phase |
| `swap_meal` | Pre-finalize only: replaces one day's meal (auto-picks, or a typed name — which first returns `needs_confirmation` with the matching recipe(s) + links; call again with `confirmed=true`); returns `new_recipe_url` + `selected_meal_urls`. Refuses with `plan_finalized` once the plan is finalized — use meal_swap |
| `approve_menu` | Sends selected meals to the partner via Keanu for signoff (each recipe name followed by its link); optional `expected_selected_meals` refuses to send if the caller's local mirror has drifted from the actual workflow state |
| `handle_partner_reply` | Processes the partner's approval or swap request; a recipe URL in her reply is fetched and swapped in directly instead of stranding the workflow; auto-activates idea recipes |
| `classify_partner_reply` | Side-effect-free intent label for a partner reply (approve / swap_request / eating_out / swap_plus_approve / unclear) — Keanu gates menu-reply capture on it so an unrelated text doesn't consume the pending approval. URL with no day → unclear |
| `activate_idea_recipe` | Activates a pending idea from pasted markdown content or URL auto-fetch; `content` is optional — if empty and `source_url` given, fetch is attempted first; returns `needs_content: True` if fetch fails |
| `finalize_plan` | Generates plan + shopping CSV, launches apps, texts David and the partner `Plan ready! <review_ui_base_url>` (site link only — the site lists the plan). First forces "Going Out to Eat" on any day the schedule notes mark as out (unless a later `swap_meal` gave that day a real recipe) |
| `get_prep_guide` | On-demand prep guide — `mode=weekly` (remaining meals this week) or `mode=tonight` (tonight's dinner, every dish on a two-dish night); applies food-safety classification automatically; recipes with no prep data say "no prep list yet" with a link, never "cook as-is" |
| `get_recipe_notes` | Looks up standing family notes/feedback for a recipe by name (fuzzy match); read side of the `notes` field for any consumer, e.g. Keanu via SMS |
| `add_to_menu_queue` | Adds a recipe to `menu_queue.json` (next week's priority list, same entry as the Review UI); exact title match, miss returns `candidates`; optional `day` Sun–Sat |
| `generate_shopping_list` | Writes shopping CSV from a finalized meal dict; a night may be a list of recipes (authoritative — sms-assistant calls this) |
| `get_lunch_suggestions` | Returns 3 scored lunch candidates for the partner based on recency + variety |
| `set_lunch_pick` | Saves the partner's lunch pick, adds ingredients to the week's shopping CSV |
| `log_lunch_feedback` | Records post-week lunch feedback (liked/disliked/not_made) |
| `add_lunch_recipe_url` | Adds a lunch recipe from a URL through the same intake as `process_recipe_url` (refuses incomplete pages; an exact URL already in the collection is marked lunch-suitable instead) |
| `process_recipe_url` | Check for a similar existing recipe by URL or fuzzy title, add if new, optionally swap into a plan day (planning only — not after finalize); `force_add=true` skips similarity check. ATK links use atk_agent's logged-in fetch (paywall). An exact source-link match returns `status: exists` and is used directly — no confirmation |
| `process_recipe_image` | Extract a recipe from a photo (cookbook page) via Claude vision and add to the collection; `force_add=true` re-runs with same image after user confirms |
| `send_partner_recipe_batch` | Picks 5 fresh idea-queue candidates (favoring quick cook times) and builds a text + review link for Keanu to send the partner |
| `refresh_partner_recipe_queue` | Kicks off all 6 recipe agents in a detached background worker, then texts a fresh batch to `notify_handle` once it finishes |

Runtime state written by both this project and the SMS assistant (`menu_activity.json`,
the weekly plan/shopping CSV, `lunch_state.json`, `feedback_queue.json`, the outbox spool)
lives in `/Users/Shared/cooking-state/` — a shared directory outside Dropbox with an
inheritable ACL, so ownership doesn't matter across the two Mac accounts that write to it.
Recipe data (`recipe_metadata.json`, recipes, images) stays in Dropbox. See `mcp/README.md`
for setup and Claude Code wiring instructions.

## Usage

```bash
# Basic candidate list
python3 suggest_meals.py

# Flag nights with early practices (needs quick meals)
python3 suggest_meals.py --quick mon,tue,thu

# Override week start date
python3 suggest_meals.py --week 2026-04-21
```

Copy `config.example.json` to `config.json` and update the values for your setup:

```bash
cp config.example.json config.json
```

```json
{
  "metadata_path": "~/path/to/recipe_metadata.json",
  "adult_names": ["Parent1", "Parent2"]
}
```

## Reminders / Calendar Sync

- **shopping_list_sync.py** — reads `shopping_YYYY-MM-DD.csv` and populates the iOS Grocery Reminders list via EventKit (syncs to family members)
- **meal_calendar_sync.py** — reads the week's meal plan and adds dinner events to iCloud Calendar with cook times and recipe links via EventKit

Both are called in-process by `gui_launch_watcher.py` (a LaunchAgent running inside
davidallison's own Aqua session, which holds the EventKit TCC grant) at the end of each
planning session. Replaces the original WeeklyShoppingList.app / WeeklyMealCalendar.app
AppleScript automation of Reminders.app/Calendar.app, which proved unreliable (intermittent
Apple Events timeouts). Those two apps and their AppleScript sources
(`*_backup.applescript`) are kept only as a manual terminal fallback via
`run_shopping_list.sh` / `run_meal_calendar.sh`.

## Recipe Metadata Schema

```json
{
  "Recipe Name": {
    "source": "America's Test Kitchen",
    "cuisine": "Italian",
    "meal_type": "Weeknight",
    "health": "Heart-Healthy",
    "med_inspired": true,
    "is_salad": false,
    "needs_veg_side": false,   // protein-only dinner: side salad on list/prep guide
    "side_dish": false,        // a side or dip: never a dinner candidate
    "healthy_swaps": [
      {"swap": "Brown rice instead of white rice (1.5 cups)", "replace": "white rice",
       "with": {"name": "brown rice", "quantity": "1.5", "unit": "cups", "category": "Dry Goods"}}
    ],
    "cooking_method": "stovetop",
    "time": "40 min",
    "times_cooked": 4,
    "last_cooked_date": "2026-03-15",
    "status": "active",
    "ingredients": [
      {"name": "chicken breast", "quantity": "1.5", "unit": "lbs", "category": "Proteins"}
    ],
    "feedback": [
      {"person": "adult", "sentiment": "liked", "note": ""}
    ]
  }
}
```

## Status Fields

| Status | Meaning |
|---|---|
| `active` | In rotation, `.md` file exists |
| `idea` | Staged for trial, not yet tried |
| `disliked` | Tried, didn't work — kept as tombstone |

## Test mode (sandbox)

- `set_test_mode(True)`, or `MENUBUILDER_TEST_DIR=<dir>` for callers that start a new process per call (Keanu's bridge): every state, plan, feedback, queue, recipe and condiment path moves under the sandbox; copies there persist between processes.
- Nothing is texted in test mode: menus and "plan ready" texts are recorded in `<sandbox>/outbox_log.jsonl`. The feedback-queue drain and partner recipe refresh are skipped; `meal_swap.py` refuses.
- `MENUBUILDER_LLM_STUB=<file.json>` answers model calls by calling-function name (e.g. `{"_classify_partner_reply": "swap_request"}`); a function with no entry fails as if the model were unavailable. No API spend.
- `cleanup_test_data()` wipes the sandbox; under `MENUBUILDER_TEST_DIR` it re-copies production data and stays in test mode.
