"""agent_common.py -- what every recipe-finding agent shares (Dec 2026).

The Mediterranean agent was reworked first (Dec 19 2026); these are the parts
of that fix every cuisine agent now uses:

  AGENT_MODEL        the model the search/fetch loop runs on.
  clean_results()    drops search hits that aren't one recipe: round-ups
                     ("15 Easy Salmon Recipes"), diet articles, and site
                     navigation ("Recipes", "About", "Feed").
  healthy_brief()    the system-prompt block that makes the agent hunt for
                     healthy dinners (healthy_swaps.MED_RUBRIC is the bar).
  KEEP_TOOL/KeepGate fetched recipes wait in memory and only the ones the
                     model keeps are returned and queued. Before this every
                     successful fetch reached the menu site's New view, even
                     ones the model itself had rejected.
  polite_fetch()     spaces requests to each site and never refetches a URL
                     that was refused this run (Dec 22 2026: Serious Eats and
                     Smitten Kitchen 403 bursts but serve one page every 30s).

Each agent keeps its own sources, extractors and per-cuisine "lighter dishes"
guidance -- only the shared rules live here.
"""

import json
import re
import threading
import time
from urllib.parse import urlparse

from healthy_swaps import MED_RUBRIC

AGENT_MODEL = "claude-sonnet-5-5"

# Seconds between requests to one site. Agents run in parallel threads, so
# the clock is shared across them. Nothing here is real time -- the Saturday
# batch can afford to wait.
FETCH_GAP_DEFAULT = 5
FETCH_GAP = {"seriouseats.com": 30, "smittenkitchen.com": 30}

_fetch_lock = threading.Lock()
_next_slot: dict[str, float] = {}   # domain -> earliest time of its next request
_refused: dict[str, dict] = {}      # url -> error, for 403/429 this run


def _domain(url: str) -> str:
    return (urlparse(url).hostname or "").removeprefix("www.")


def polite_fetch(url: str, fetch) -> dict:
    """fetch(url), after waiting out this site's gap. A URL the site refused
    (403/429) earlier in the run returns that error again without a request,
    so the model moves on instead of retrying."""
    if url in _refused:
        return _refused[url]
    domain = _domain(url)
    gap = FETCH_GAP.get(domain, FETCH_GAP_DEFAULT)
    with _fetch_lock:
        now = time.monotonic()
        slot = max(now, _next_slot.get(domain, 0.0))
        _next_slot[domain] = slot + gap
    if slot > now:
        time.sleep(slot - now)
    result = fetch(url)
    err = str(result.get("error", "")) if isinstance(result, dict) else ""
    if "403" in err or "429" in err:
        _refused[url] = {**result, "error": f"{err.splitlines()[0]} -- the site refused this page; don't retry it, pick another recipe"}
    return result

# Titles that are articles or round-ups, not one recipe -- fetching them finds
# no Recipe schema and wastes a turn ("15 Easy Baked Salmon Recipes", "The
# Best Fish to Eat: What You Need to Know", "35+ Healthy Lentil Recipes").
NOT_A_RECIPE = re.compile(
    r"^\s*\d+\+?\s|\brecipes\b|\bideas\b|what you need|\bguide\b|shopping list|"
    r"\bbenefits\b|\bdiet (?:and|for|vs)\b|\bmeal plan\b|\bvs\.?\s|cooking challenge",
    re.IGNORECASE,
)
# Site navigation and archive pages that WordPress search pages link to.
SKIP_PATH = re.compile(
    r"/(?:category|tag|author|page|recipe-index|recipes|index|about[^/]*|contact[^/]*|feed|glossary)/?(?:$|[?#])"
    r"|/(?:category|tag|author|page|collection)/",
    re.IGNORECASE,
)
_MIN_TITLE = 8  # "Recipes", "About", "Feed", "Contact" and similar


def is_recipe_title(title: str) -> bool:
    return bool(title) and len(title.strip()) >= _MIN_TITLE and not NOT_A_RECIPE.search(title)


def clean_results(results: list) -> list:
    """Search hits minus round-ups, articles and navigation. Error entries
    ({"error": ...}) pass through so the model still sees why a search failed."""
    out = []
    for r in results:
        if not isinstance(r, dict) or "error" in r:
            out.append(r)
            continue
        if is_recipe_title(r.get("title", "")) and not SKIP_PATH.search(r.get("url", "")):
            out.append(r)
    return out


def healthy_brief(wanted: str = "", lighter: str = "") -> str:
    """The shared "what to fetch" block. `wanted` names this cuisine's most
    useful proteins/dishes; `lighter` maps the cuisine to lighter dishes."""
    parts = [
        "You find healthy DINNERS for a family of four: two adults managing cholesterol and blood pressure "
        "(and trying to lose weight), and two kids who don't like spicy food.",
        "",
        "Every recipe you keep must clear this bar:",
        MED_RUBRIC,
        "",
        "What to fetch:",
        "- Main dishes only. Skip sides, condiments, dips, breads, breakfasts, snacks, desserts, drinks and sauces, "
        "and any article or round-up page (\"15 Easy...\", \"What You Need to Know\", \"...Recipes\").",
        "- The collection already has plenty of chicken. Fetch chicken only when the request names it. "
        "Most wanted: fish, shrimp, turkey, beans and lentils, tofu, and main-dish salads or bowls built on them.",
        "- Everyday supermarket ingredients. Fish: cod, tilapia, haddock, pollock, flounder, salmon, trout, "
        "canned tuna, shrimp. Skip Chilean sea bass, halibut, swordfish, whole fish, octopus and live shellfish, "
        "and dishes that need a specialty store for more than one ingredient.",
        "- Go easy on sodium (one adult manages blood pressure): skip dishes built on cured meats or a lot of "
        "soy sauce, fish sauce, miso or bouillon; low-sodium soy sauce and broth are fine swaps.",
        "- Mild, or heat that's easy to leave out or serve on the side. Weeknight dishes (about an hour or less "
        "of active time) preferred.",
        "- Skip deep-fried, breaded, cream- or cheese-based dishes, and red meat or fatty pork as the main protein, "
        "even when the request names a dish like that -- find its lighter cousin instead.",
    ]
    if wanted:
        parts.append(f"- For this cuisine especially: {wanted}")
    if lighter:
        parts += ["- Translate a request into lighter dishes before searching:", lighter]
    return "\n".join(parts)


KEEP_RULE = (
    "- After fetching, call keep_recipe for each recipe that qualifies (as written or with small swaps). "
    "Don't keep the rest -- fetched recipes you don't keep are discarded. Never keep a recipe whose fetched "
    "steps look cut off or incomplete, however good the dish."
)

KEEP_TOOL = {
    "name": "keep_recipe",
    "description": (
        "Keep a fetched recipe that clears the bar (as written, or with small swaps). "
        "Only kept recipes are saved; anything fetched but not kept is discarded."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL of a recipe you fetched with fetch_recipe"},
        },
        "required": ["url"],
    },
}


class KeepGate:
    """Fetched recipes wait here; keep() moves one into .kept."""

    def __init__(self):
        self.fetched: dict[str, dict] = {}
        self.kept: list[dict] = []

    def stage(self, recipe: dict) -> None:
        self.fetched[(recipe.get("url") or "").rstrip("/")] = recipe

    def keep(self, url: str) -> dict:
        key = (url or "").rstrip("/")
        recipe = self.fetched.get(key)
        if recipe is None:
            return {"error": "Not a fetched recipe -- fetch_recipe it first (full ingredients and steps)."}
        if any(r is recipe for r in self.kept):
            return {"ok": True, "note": "already kept"}
        self.kept.append(recipe)
        print(f"  Kept: {recipe.get('title', key)}")
        return {"ok": True, "kept": recipe.get("title", key)}


MAX_TURNS = 40  # a runaway search loop stops here instead of burning tokens


def run_tool_loop(client, system: str, tools: list, user_request: str, handle, gate: KeepGate,
                  max_tokens: int = 4096) -> list[dict]:
    """The search/fetch/keep conversation every agent runs.

    `handle(name, inp)` runs the agent's own tools (searches, fetches) and
    returns the tool result, or None for a name it doesn't know. A list result
    is a search result and goes through clean_results(). A fetch handler calls
    gate.stage(recipe) for pages with full ingredients and instructions;
    keep_recipe is answered here. Returns the kept recipes."""
    tools = [*tools, KEEP_TOOL] if not any(t["name"] == "keep_recipe" for t in tools) else list(tools)
    cached_system = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    cached_tools = [*tools[:-1], {**tools[-1], "cache_control": {"type": "ephemeral"}}]
    messages = [{"role": "user", "content": user_request}]
    print(f"\nSearching: {user_request}\n")

    for _turn in range(MAX_TURNS):
        response = client.messages.create(
            model=AGENT_MODEL,
            max_tokens=max_tokens,
            thinking={"type": "adaptive"},
            system=cached_system,
            tools=cached_tools,
            messages=messages,
        )
        if response.stop_reason == "end_turn":
            for block in response.content:
                if getattr(block, "text", None):
                    print(block.text)
            break
        if response.stop_reason != "tool_use":
            print(f"Unexpected stop reason: {response.stop_reason}")
            break

        messages.append({"role": "assistant", "content": response.content})
        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            name, inp = block.name, block.input
            if name == "keep_recipe":
                result = gate.keep(inp.get("url", ""))
            else:
                try:
                    if inp.get("url"):
                        result = polite_fetch(inp["url"], lambda _u: handle(name, inp))
                    else:
                        result = handle(name, inp)
                except Exception as e:  # one bad page shouldn't end the run
                    result = {"error": f"{type(e).__name__}: {e}"}
                if result is None:
                    result = {"error": f"Unknown tool: {name}"}
                elif isinstance(result, list):
                    before = len(result)
                    result = clean_results(result)
                    print(f"  Found {len(result)} result(s)" + (f" ({before - len(result)} round-ups/nav dropped)" if before != len(result) else ""))
            tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(result)})
        messages.append({"role": "user", "content": tool_results})
    else:
        print(f"Stopped after {MAX_TURNS} turns.")

    return gate.kept
