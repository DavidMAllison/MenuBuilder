# MenuBuilder - Backlog

## Planned Features

### Healthy pool: build up fish, turkey and beef dinners
**Status**: Open (Dec 19 2026) -- after the agent tweaks. Healthy weeknight pool: 106 chicken, 22 pork, 17 vegetarian, 9 shrimp, 6 salmon, 3 turkey, 2 other fish, 1 beef. The repeat-protein brake keeps reaching for the thin groups (Sopa de Albondigas in ~1 of 4-5 simulated weeks). ~12 healthy fish dinners are waiting in agent results. Only 13 main-dish salads (salad night repeats each roughly every 3 months). When built up, restore `check_planner_real_data`'s threshold to `weeks // 3`.
- **Dec 19 2026, step 1 done**: added 17 waiting candidates (curated for cost -- everyday Kroger fish, splurge/whole fish skipped). Healthy pool now: fish 7->12, salmon 9->12, shrimp 10->12, turkey 3->5 (laab + pad kra pao on ground-turkey swaps), beef 1->2, salads 13->15. Still thin: turkey, lean beef, and **non-chicken main-dish salads** -- only 9 salads are salad-night eligible and 7 are chicken, so the repeat-protein brake hands salad night to One-Pan Pork Tenderloin and Panzanella Salad in ~27/60 simulated weeks and `check_planner_real_data` fails (blocks push). Next: retune `QUERY_POOLS` toward these gaps, then targeted `--topic` pulls (dry-run; tag in-session).
- **Dec 19 2026, ATK Mediterranean pull**: searched ATK (Algolia, 9 Mediterranean queries, 367 new hits), fetched 42, added 27 (diet tags classified in-session against `MED_RUBRIC`; Greek Beef Kebabs and Baked Haddock (Ritz crust) tagged not med_inspired). Planner check passes at 2/5 again. **Not yet ready for `weeks // 3`**: salad night still concentrates on One-Pan Pork Tenderloin and Panzanella Salad + Shrimp and White Bean Salad (11-21/60 across seeds; limit would be 20) -- they're the only Heart-Healthy weeknight non-chicken salads; the new Moderate ones (pasta, steak, smoked trout) score ~15 worse and two new salads are weekend-only. Need more Heart-Healthy weeknight salads with fish/shrimp/beans/turkey.
- **Dec 19 2026, 7 Claude-original healthy weeknight recipes** (cod, turkey x2, tilapia, black bean, shrimp; two main salads: Tuna Niçoise, Turkey Taco Salad). Salad night now rotates panzanella / Shrimp and White Bean / Tuna Niçoise, but One-Pan Pork Tenderloin and Panzanella Salad still tops out at 14-21/60 across 5 seeds (limit at `weeks // 3` is 20) -- keep the 2/5 threshold until a few more Heart-Healthy weeknight salads land (Mediterranean agent's next pulls).
- **Mediterranean agent**: DONE Dec 19 2026 (6ba2bc7, a4f4ec2) -- honest UA, MED_RUBRIC prompt, round-up skip, healthy query pool, dietitian sources, keep_recipe gate.
- **Dec 19 2026, other agents cleaned up the same way** (uncommitted, for review): new `agent_common.py` (shared Sonnet 5.5 loop with a 40-turn cap, `healthy_brief()` on MED_RUBRIC + sodium line, round-up/nav filter, keep gate); Mexican, Chef, Asian, Indian, Italian moved onto it with per-cuisine "lighter dishes" guidance; Mediterranean refactored onto it (same behavior); healthy `QUERY_POOLS` for all five. One test run each kept 1-4 healthy recipes and rejected chorizo/lard/whole-fish/pork-bone dishes. Source fixes: Hot Thai Kitchen needs the honest UA (it 403s the browser string; JOC and Alton Brown are the opposite, so UA is per-site, not blanket); Maangchi 403s everything -> replaced with Korean Bapsang; Memorie di Angelina search moved to WP REST (its /?s= page returned 0); Indian agent's Chetna parser returned 0 ingredients -> reuses chef_agent's; Rick Bayless titles no longer glue the category ("FishAchiote..."); Smitten Kitchen extractor dropped every step after the first (malformed `<p><div>` markup).
  - **Open**: Serious Eats (sites agent) now serves a JS bot challenge to every fetch -- sites agent is dead without a browser workaround; decide whether to drop it from the default run or replace the source. Just One Cookbook's REST search returns unrelated posts for most queries (didn't probe further). Three collection recipes lost steps to the Smitten Kitchen bug: Korean Braised Short Ribs | Galbi Jjim (2 of 5 stored), Lemon Chicken with Potatoes and Chickpeas (2 of 6), Miso Chicken and Rice (2 of 3) -- fix by hand. ATK agent untouched (separate Algolia pipeline).
  - **Dec 22 2026 URL audit** (every agent's search + fetch probed live, no LLM): fixed Kenji + Rancho Gordo YouTube (`youtube-transcript-api` was missing from `.venv`, so `fetch_transcript()` silently returned None -- now pinned in requirements and warns when missing); chef_agent's Chetna fetch (older posts' layout -- `_fetch_chetnamakan` now falls back to indian_agent's parser, so both agents read both layouts); Mediterranean Living search (moved to WP REST, `/?s=` returned 0); Pati Jinich search (skips `/series/` and `/collection/` pages, which filled the top results). **Throttle (same day):** `agent_common.polite_fetch()` spaces fetches per site (30s Serious Eats/Smitten Kitchen, 5s others, shared across agent threads) and never refetches a URL that got 403/429 in the run; wired into `run_tool_loop` and sites_agent's own loop. Smitten Kitchen 5/5 at 30s. Sites agent test run: 5 of 8 Serious Eats fetches OK, 3 still 403 at 30s spacing (one had loaded earlier) -- its 403s look partly random, not just burst-triggered. **Sites agent on the healthy loop (same day):** `run_tool_loop` + `healthy_brief` + keep gate (was its own loop on claude-opus-4-7, no filter), healthy `QUERY_POOLS["sites"]` (was burgers/brisket/pork belly), sitemap search requires ingredient words only (all-words matching found nothing for most dinner queries). Test run: 7/7 fetches OK, kept 5 salmon dinners, rejected the spicy harissa bowl and mayo-glazed salmon. **Still open, site-side blocks:** Cucchiaio.it FIXED same day (David chose httpx): `fetch_cucchiaio` now uses httpx -- 6/6 test pages OK across both templates. Background: it served Akamai "Access Denied" to the agent's headless Playwright (plain httpx still gets 200; the page markup also changed -- ingredients now only in ld+json, which has no instructions; newer recipes use `.c-recipe-procedure__content`, older ones a prose PROCEDIMENTO block).

### Weekly picks: 6 Mediterranean-inspired nights + 1 cheat, salads
**Status**: COMPLETE Dec 19 2026 (see release notes).

### Healthy swaps follow-ups
**Status**: COMPLETE Dec 19 2026 -- deduction, costing, Keanu notes, side dishes done; `_ensure_url_in_library` removed (dead code).

### Perishable Herb/Produce Pairing
**Status**: COMPLETE Jun 15 2026.
- `garden_herbs: ["rosemary"]` in `config.json` (update each spring/fall as what's actually growing changes)
- Garden herb recipes get -4 score bonus in `suggest_meals.py` (free herb = slight preference) + `[GARDEN: X]` tag in output
- Shopping CSV (`_build_shopping_csv` in `menu_server.py`) skips garden herb ingredients — they never appear on the shopping list
- Purchased herb pairing note: if cilantro, mint, dill, parsley, tarragon, or chives appear in 3+ candidates, `suggest_meals.py` prints "FRESH HERB PAIRING" section at bottom — pick 2 recipes to use the bunch
- Garden herbs suppress the waste-pairing signal (excluded from bought_herbs check)

### Budget Display in suggest_meals.py
**Status**: COMPLETE Jun 15 2026. Prints `BUDGET: $X remaining / $X/week suggested` at top of output. Reads `grocery_budget_status.json`; silently skipped if file missing. No signal-boosting until inventory accuracy is validated.

### Weeknight Effort Classification
**Status**: COMPLETE Jun 15 2026.
- `weeknight_effort: low | medium | high` added to all 228 active recipes in `recipe_metadata.json`
- Classified by Haiku from `cooking_method`, `prep_components`, `time`, `instructions`
- `suggest_meals.py` shows `[LOW]` / `[MEDIUM]` / `[HIGH]` tags on every candidate
- `--quick` header now reads "Busy nights (prefer LOW/MED effort)" instead of a minute threshold
- `backfill_weeknight_effort.py` is re-runnable for new recipes
- **Feedback path**: COMPLETE Jun 24 2026 — SMS reports "that was harder than expected" → Keanu updates `weeknight_effort` for that recipe

### Cooking Notes Into Recipe Files
**Status**: COMPLETE Jun 15 2026. All 8 recipes with actionable notes have `## Notes` sections in their `.md` files. Add notes to new recipes as you cook them — no bulk process needed.

### Ingredient Name Normalization
**Status**: Won't do (Jun 15 2026). `_ING_ALIASES` in `mcp/menu_server.py` already handles the safe normalizations at query time. Remaining variants (fresh vs dried herbs, chopped vs diced tomatoes) are genuinely distinct products — bulk Haiku normalization would risk wrong merges. Fix ingredient names manually when noticed during cooking or shopping.



### Weekly Lunch Recommendation
**Status**: COMPLETE Jun 13 2026.
- Saturday 10 AM SMS → 3 suggestions → the partner picks → ingredients added to shopping list dated Saturday
- Saturday 6 PM nudge if no reply
- sms-assistant: `set_lunch_pick` + `log_lunch_feedback` wired in `tools.py` + system prompt updated

### Lunch Calendar Event
**Status**: COMPLETE Jun 17 2026.
- `WeeklyMealCalendar.app` creates "<partner_name>'s Lunch: [recipe]" events (name from config.json) at noon (12–1 PM) for Sun–Fri of the current plan week
- Reads `/Users/Shared/cooking/lunch_state.json`; skips if no pick is set
- Deletes any existing noon events with the "<partner_name>'s Lunch" prefix before recreating (safe to re-run)
- Saturday is excluded; only future dates are processed

### ATK / America's Test Kitchen
**Status**: COMPLETE Jun 9 2026. `atk_agent.py` + `sync_atk_recipes` MCP tool.
- 3 collections synced (Try Out, Sunday Dinner, Dinners) + top-rated fallback
- 36 new recipes available to import; run `python3 atk_agent.py --target N` or `sync_atk_recipes` MCP tool
- Playwright auth cached in `config.json`; cookies refresh automatically after 20h

### Sunday Morning Auto-Generation
**Status**: COMPLETE Jun 4 2026. First live test Jun 8 2026.
- launchd plist at `~/Library/LaunchAgents/com.menubuilder.sundaymenu.plist` — 9 AM Sunday
- Full SMS workflow: feedback logging → schedule check → candidate filter → menu proposal → partner approval → finalize

### Recipe Site MCP Servers
- ATK: DONE (Jun 9 2026 — `sync_atk_recipes` MCP tool)
- Serious Eats: DONE Jun 17 2026. Search page is Cloudflare-blocked; sitemap + httpx recipe pages are accessible. sites_agent.py uses sitemap keyword search → httpx fetch. No Playwright needed.
- Other sites: add to `sites_agent.py` registry as needed

### PDF-to-Markdown Migration
**Status**: Complete. All PDFs converted to .md (Jun 2026).

### Recipe Verbatim Scan
**Status**: COMPLETE Jun 20 2026. ATK done previously; 55 non-ATK recipes rewritten via Haiku batch. All instructions are now reworded adaptations, not verbatim copies.

### ATK Recipe Attribution
**Status**: COMPLETE Jun 17 2026. All ATK recipes have `source_url` in metadata and `*Adapted from [America's Test Kitchen](url)*` footer in `.md` files.

### Recipe Agents for All MenuBuilder Sources
- **Cuisine agents** (source-specific): Mexican (done), Asian/East+Southeast (done — Japanese, Korean, Thai, Vietnamese, Chinese), Indian (done — Jun 2026, its own agent separate from Asian), Italian (done), Mediterranean (done), etc.
- **Indian agent** (`indian_agent.py`) — BUILT Jun 2026. Sources: Indian Healthy Recipes, Hebbars Kitchen, Chetna Makan (two HTML patterns handled), Kannamma Cooks (South Indian), Ranveer Brar, Archana's Kitchen. Symlinked as `~/.local/bin/indian`. Results to `/tmp/indian_agent_results_{uid}.json`.
- **indianhealthyrecipes.com instructions** — FIXED Jun 8 2026. Root cause: IHR uses `HowToSection` grouping in ld+json (not flat `HowToStep`); code now handles nested `itemListElement`. WPRM HTML fallback added as safety net. `html.unescape()` added for entity cleaning.
- **ranveerbrar.com** — FIXED Jun 8 2026. Search via sitemap (~1576 URLs across two sitemap files). ld+json ingredients are category labels — replaced with HTML extraction from `ingredients_cont_wrap` div. Hindi translations stripped from ingredients and title.
- **archanaskitchen.com** — FIXED Jun 8 2026. URL pattern changed to `/recipe/slug` (old flat `/slug` pattern returns 404). Search via sitemap (~6779 recipe URLs); Hindi/Tamil duplicate variants filtered. ld+json works cleanly for both ingredients and instructions.
- **Chef agent** (`chef_agent.py`) — done: Alton Brown, Deb Perelman (Smitten Kitchen), Chetna Makan. Symlinked as `~/.local/bin/chef`. Results to `/tmp/chef_agent_results.json`.
- **Sites agent** (`sites_agent.py`) — BUILT. Serious Eats live via Playwright (bypasses 403). Symlinked as `~/.local/bin/sites`. Registry-based: add a new site = one dict entry in SITES.
- **Cooking con Claudia (YouTube)** — DONE Jun 22 2026. YouTube Data API v3 (not yt_dlp); `search_claudia` + `fetch_claudia` in `mexican_agent.py`. Parses both ingredients and instructions from video description (English + Spanish headers). API key in `config.json` as `youtube_api_key`.
- **ATK / America's Test Kitchen** — DONE Jun 9 2026. `atk_agent.py` + `sync_atk_recipes` MCP tool. Playwright auth, httpx fetches, 3 collections.
- **Chetna Makan YouTube** — COMPLETE Jun 24 2026. `_search_chetna_youtube(title)` in `chef_agent.py` queries her channel (`UC1VkNUPA6ieOuwXmk4SSJZw`) via YouTube Data API v3. Called automatically in `_fetch_chetnamakan()`; result stored as `video_url` in the recipe dict (already handled by `add_recipe`). Single-word match threshold accounts for Hindi spelling variants (gobhi/gobi, palak/saag).
- Goal: full recipe discovery pipeline — any source accessible via agent, no manual URL fetching

### Mediterranean Agent (`mediterranean_agent.py`)
**Status**: COMPLETE Jun 2026.
- Sources: olivetomato.com + themediterraneandish.com; wired into `fill_menu_ideas.py`


### Cuisine Agents — Idea Pool Replenishment (between cycles)
- **DONE Jun 8 2026**: renamed to `fill_menu_ideas.py`; skill `/fillmenuideas`; plist updated to `com.menubuilder.fillmenuideas`; README, CLAUDE.md, backlog updated.

**Decision**: agents run **outside** the weekly workflow — not inline. Reason: token cost, latency (2-4 min per agent), and raw results lack the metadata (health, cook time, ingredients) needed to score them against weekly criteria. `suggest_meals.py` operates on `recipe_metadata.json`; agents feed the JSON, they don't replace it.

**Pattern**: run `fill_menu_ideas.py` on-demand between cycles when the idea pool needs refreshing. It runs all agents in parallel, deduplicates against existing entries, classifies health via Claude Haiku, and writes new entries as `status: "active"` with a `.md` file at intake.

**`fill_menu_ideas.py`** — BUILT Jun 2026.
- `python3 fill_menu_ideas.py` — all agents, default topics
- `python3 fill_menu_ideas.py --agents indian,mexican` — specific agents
- `python3 fill_menu_ideas.py --topic "fish dinner"` — override query for all agents
- `python3 fill_menu_ideas.py --dry-run` — preview without writing
- Deduplicates by URL and title; classifies health in one Haiku batch call; infers meal_type and cooking_method from recipe data

**Weekly cron** — `com.menubuilder.fillmenuideas.plist` loaded Jun 2026. Fires Saturday 10 AM (ideas ready before Sunday planning). Log: `fill_menu_ideas.log` in project root. Review/unload after ~40 weeks (around Apr 2027) once idea pool is stable.

*(Thin-pool prompt removed Jun 2026 — 163 active recipes across 30+ cuisines; pool is never thin enough to warrant this. Saturday cron replenishes weekly.)*

### Local Recipe Browser + RAG Search
**Status**: COMPLETE Jun 16 2026.
- Local keyword filter (client-side, instant) in Recipe Review UI header search box — filters by title, cuisine, source, ingredients as you type
- Semantic RAG search on Enter: `sentence-transformers all-MiniLM-L6-v2` + ChromaDB in-memory index over 228 recipes; builds in ~20s at startup
- Negation filter: "not X", "isn't X", "without X" strips matching titles from results
- Index status polled via `GET /api/search_status`; hint text shows build progress
- Works across both New and Full Collection views

### WeeklyShoppingList.app - Completed-Item Skip Window Too Wide
**Status**: FIXED Jun 9 2026.
- **Was**: rolling 7-day cutoff caused recurring ingredients (parsley, mushrooms, etc.) to be silently dropped on consecutive weekly lists.
- **Fix**: cutoff anchor changed from `(current date) - 7 days` to the plan start date extracted from the CSV filename (`shopping_YYYY-MM-DD.csv`). Items completed before this plan was generated are treated as prior-week → re-added correctly. Items completed on or after plan start → already bought this week → skipped.
- **Fallback**: if CSV filename parse fails, falls back to 24-hour window (handles same-day re-runs).
- **File**: `/Applications/WeeklyShoppingList.app/Contents/Resources/Scripts/main.scpt`; source backup at `/tmp/WeeklyShoppingList_backup.applescript`

### WeeklyShoppingList.app - Grouped Reminders by Category
**Status**: COMPLETE Jun 20 2026. Works fine in practice.

### WeeklyMealCalendar.app Improvements
**Status**: COMPLETE Jun 22 2026.
- Fixed: `as_escape(None)` crash when `url`, `recipe`, or other fields are JSON `null` — coerced all string fields to `""` in `parse_meal_plan`. No cook time already had a 60-min fallback; multi-component titles work as-is.

### Meal Swap Handling
**Status**: COMPLETE Jun 20 2026. Swap via Keanu SMS; plan JSON updated; visible in Recipe Review UI.

### Consolidate Meal Plan to JSON Format
**Status**: COMPLETE Jun 16 2026.
- `mealplan_YYYY-MM-DD.json` replaces `.txt`. Schema: `{week_start, week_end, generated_date, balance, meals[{day, date, title, health, time, url, reminder}]}`
- All 25 historical plans migrated via `migrate_plan_to_json.py` (pre-Mar 2026 plans used a different format — 0 meals, not migrated; kept as-is for reference)
- `menu_server.py` writes JSON; `_parse_last_plan()` and `get_prep_guide()` read JSON
- `meal_swap.py` reads/writes JSON
- `WeeklyMealCalendar.app` reads JSON (parses dates from `date` field directly, no regex)
- Old `.txt` files left in place as archive

### Recipe Review UI — image backfill for existing collection
**Status**: COMPLETE Jun 16 2026. `backfill_images.py` ran; 140/149 recipes with source_url updated. 78 recipes (ATK + originals) have no source_url and remain without images. Re-run `backfill_images.py --force` after adding new sourced recipes.

### Recipe Review UI — Agent trigger on /New page
**Status**: COMPLETE Jun 24 2026.
- Lightning bolt icon button in view-bar (New view only); on mobile "This Week" collapses to calendar icon to preserve space
- Bottom sheet: agent chips (All / Mexican / Asian / Indian / Chef / Italian / Mediterranean / Sites, multi-select) + optional topic input + Run button
- `POST /api/fill_ideas` + `GET /api/fill_ideas_status` in `recipe_review_server.py`; threading.Lock prevents concurrent runs
- Run button greys out to "Running…" during execution; polls every 10s; auto-reloads New view cards on completion

### Recipe Review UI — More prominent loading indicator
**Status**: COMPLETE Jun 20 2026.

### Recipe Review UI — Cuisine/Source UX overhaul
**Status**: COMPLETE Jun 20 2026.
- Flat grid (alphabetical) replaces cuisine section grouping
- Filters button in view bar opens a bottom sheet with: Health, Time, Tried, Cuisine (multi-select), Source (multi-select)
- Active filter count badge on Filters button; sheet applies filters in real-time; Clear all resets everything
- Filters button hidden on This Week view; shown on New and Full Collection

### Recipe Review UI — dual links in Collection modal (Recipe + Source)
**Status**: COMPLETE Jun 21 2026.
- Collection modal toolbar now shows "Recipe" → GitHub Pages URL + "Source" → original site (when present)
- Original/ATK recipes with no `source_url` show only the "Recipe" link
- `/api/collection` returns `recipe_url` (from `filename`) and `source_url` as separate fields
- New view unaffected (single "Visit" link to source URL for unreviewed recipes)

### Recipe Review UI — remove button in Full Collection view
**Status**: COMPLETE Jun 17 2026.
- Remove button (red trash icon) in Full Collection modal toolbar
- Never-tried (`times_cooked == 0`): hard delete — entry removed from metadata, `.md` deleted
- Previously cooked (`times_cooked > 0`): soft delete — `status: "retired"`, `.md` deleted, entry kept for cook history
- `retired` and `disliked` entries hidden from all UI views (New, Full Collection)
- New view also filters out retired/disliked by `source_url` so agent results that match are silently hidden
- Confirmation prompt shows appropriate message based on cook count

### Recipe Review UI — metadata caching
**Status**: COMPLETE Jun 16 2026. `_load_metadata()` / `_save_metadata()` in `recipe_review_server.py`. mtime-keyed cache; only re-reads from disk when file changes. All five read sites + two write sites converted.

### Recipe Review UI — Autonomous Data-Quality Agent
**Status**: COMPLETE Jun 22 2026.
- `--fix-metadata` flag added to `cleanup_agent.py`: auto-fixes cuisine normalization (variant → canonical), source inference from domain, meal_type mismatches (time > 60 min + Weeknight → Weekend, skips slow_cooker). (Used to also auto-clear `needs_review` -- removed Oct 28 2026, see below.)
- All fixes are auto-applied with no user review required
- `fill_menu_ideas.py` runs `cleanup_agent.py --fix-metadata --fix-classify --apply` at completion as a post-run sweep
- On-demand: `python3 cleanup_agent.py --fix-metadata`

### SMS Recipe Image Submission
**Status**: COMPLETE Jun 22 2026. Pending live test tonight.
- Caption "photo of [meal name]" → Keanu routes to `_run_set_recipe_image` in `server.py` (Path -1, before recipe-idea path)
- New MCP tool `set_recipe_image(recipe_name, image_b64, mime_type)` in `menu_server.py`: fuzzy-match → save to `~/Dropbox/LLMContext/cooking/recipe_images/{slug}.jpg` → update `image` field in metadata
- Review server `/api/img` proxy extended to serve local file paths (absolute paths on disk)
- Ambiguous match returns top 3 candidates; user can retry with exact name

### Condiment Handling in Cleanup Agent and Shopping List
**Status**: COMPLETE Jun 24 2026.
- `condiment_deps: [...]` field written to 12 recipes in `recipe_metadata.json` (enchiladas, BBQ, taco recipes)
- `_build_shopping_csv` in `menu_server.py` pulls condiment ingredients via `_condiment_ingredients()` when present — notes field shows "Condiment Name (for Recipe)"
- `condiments.json` schema updated with `source_url` and `image` fields; home recipes carry empty URL
- `_save_agent_condiment()` in `fill_menu_ideas.py` writes agent-found condiments to `condiments.json` (with source_url) instead of discarding them
- `cleanup_agent.py --check-condiments` checks source_url liveness and missing images across all condiments
- Inventory tracking deferred — lower priority

### Workflow Testbed — Sandboxed Planning Runs
**Status**: COMPLETE Jun 29 2026. Parallel effort in sms-assistant project.

- `set_test_mode(enabled)` and `cleanup_test_data()` MCP tools in `menu_server.py`
- All file I/O redirects to `test_output/` when test mode is on; app launches, SMS, and PENDING_FILE clear are suppressed
- `test_workflow.py`: calls workflow functions directly (no MCP transport), 25 assertions, self-cleaning. Run: `python3 test_workflow.py [--keep] [--week YYYY-MM-DD]`
- `test_output/` in `.gitignore`

### MCP Write Permission — Dual-User Context
**Status**: RESOLVED (verified Oct 28 2026). State files moved to `/Users/Shared/cooking-state/`, whose directory carries an inheritable `group:staff allow read,write,delete,append` ACL. allisonbot-owned plan/shopping files are writable by davidallison (checked `mealplan_2026-10-26.json`, `shopping_2026-10-19.csv`). No workaround needed.

### Unverified Recipes Kept Out of Planning
**Status**: COMPLETE Oct 28 2026. Turkey Pesto Meatballs (instructions cut off after "heat oven to 450°F") reached a live plan Sep 28 because nothing downstream read `needs_review`, and `cleanup_agent.py --fix-metadata` auto-cleared the flag on a length check after every Saturday agent run.
- `candidate_scoring.load_candidates()` skips `needs_review: true` (covers `suggest_meals.py` and the SMS workflow); `_select_meals` cuisine/dish-boost additions skip it too
- `--fix-metadata` no longer clears the flag -- clear it by hand after reading the recipe
- Turkey Pesto Meatballs removed (never cooked)

### Meal Costing
**Status**: Built Aug 4 2026 — no longer on hold. `meal_costing.py` + `compute_meal_costs.py` write `avg_cost_per_serving` (+ coverage stats) onto every active recipe in `recipe_metadata.json`, sourced from `/Users/Shared/grocery/price_history.json` plus a manually-maintained `protein_portion_overrides` table in `config.json` for bulk/portioned proteins (chicken thighs/breast, pork cuts, ribs, shrimp, etc. — see [[project_meal_costing]] memory for the full list and the matching bugs that were found/fixed along the way). Rerun `compute_meal_costs.py` manually after new receipts or override entries land — not wired into the Sunday workflow.
- Coverage as of Aug 4 2026: no recipe yet clears the 50% threshold needed for a confident `avg_cost_per_serving` (best is ~33-49%) — Produce and Proteins are the best-covered categories, Spices/Herbs and Dry Goods are 0% by design (see below).

### Spice/Condiment Pricing via Web Search or API
**Status**: Planned (idea from David, Aug 4 2026).
- Today, `meal_costing.py` deliberately excludes Spices/Herbs and Pantry/Asian categories from cost matching — a receipt only records the price of a whole purchased container (e.g. a $2.69 salt box), and a recipe only uses a pinch/teaspoon/tablespoon of it, so there's no way to derive a real per-recipe-use cost from receipt data alone.
- Idea: instead of relying on receipts for these, look up typical unit prices (e.g. "$/oz for ground cumin," "$/fl oz for soy sauce") via a web search or grocery pricing API, and use that alongside the recipe's actual called-for quantity (which IS known and reasonably precise for spices — "1 tsp cumin" etc.) to compute a real per-use cost.
- Would need: a source (web search, a grocery API, or a small manually-curated reference table similar to `protein_portion_overrides`), and a place to cache looked-up prices so it isn't a live search on every cost computation.
- Not started — no research done yet on which API/search approach is most reliable or cheap to run at this scale (~680 Spices/Herbs + ~750 Pantry/Asian ingredient line items across the collection).

### Prep Guide Fixes
**Status**: COMPLETE Dec 15 2026 (27d1b8c, ea088a7).
- Two-dish nights read `paired_recipes`; both dishes get their prep.
- Recipes never classified say "No prep list for X yet" + link, not "cook as-is".
- Same-day / few-hours notes with nothing that keeps ahead go under day-of.
- `@mcp.tool()` back on `get_prep_guide` (was on `_tomorrow_head_start` since 5aeee72).
- SMS intake now classifies prep; failed calls leave the keys out so `backfill_prep.py` retries; titles matched loosely.
- Backfilled 61 recipes that had never been classified.
- The 78 "empty" lists were old failed calls saved as empty; reclassified Dec 15 2026 with the whole recipe in the prompt. 350/353 active recipes have prep; the 3 empty ones are simple salads/sautes.
- Classifier answers now matched by recipe number (the model shortens and re-quotes titles); `_norm_name` folds accents (a decomposed "Sautéed" key never matched).
- 48 one-item lists rewritten Dec 15 2026 by reading each full recipe in a Claude Code session (no API), written with `backfill_prep.py --from`. Three single-item lists are correct as-is (chuck roast, king salmon, Alfredo).
