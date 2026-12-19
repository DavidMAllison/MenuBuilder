#!/usr/bin/env python3
"""
mediterranean_agent.py -- Find Mediterranean recipes from authoritative sites.

Finds healthy Mediterranean-diet dinners (healthy_swaps.MED_RUBRIC is the bar).

Sources (all WordPress + ld+json, Pattern 1 in recipe_source_patterns.md):
  - mediterraneanliving.com    — Bill Bradley, RD; /?s= search
  - olivetomato.com            — Elena Paravantes, MS, RD; /?s= search
  - dishingouthealth.com       — Jamie Vespa, MS, RD; sitemap slug match (search isn't server-rendered)
  - themediterraneandish.com   — Suzy Karadsheh; /?s= search
  - feastingathome.com         — Sylvia Fountaine; /?s= search
  (mygreekdish.com dropped Dec 2026 -- cuisine-only, no health angle, 163 recipes.)

Usage:
  python3 mediterranean_agent.py "Greek lemon chicken"
  python3 mediterranean_agent.py "Moroccan lamb tagine"
  python3 mediterranean_agent.py "Lebanese vegetarian"

Results written to Dropbox/LLMContext/cooking/agent_results/mediterranean_agent_results.json.
"""

import json
import os
import re
import sys
import time as time_mod
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
import anthropic

from healthy_swaps import MED_RUBRIC

if not os.environ.get("ANTHROPIC_API_KEY"):
    env_path = Path.home() / "projects/personal/sms-assistant/.env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("ANTHROPIC_API_KEY="):
                os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip()
                break

RESULTS_PATH = Path.home() / "Dropbox/LLMContext/cooking/agent_results/mediterranean_agent_results.json"
# httpx's own User-Agent. A spoofed browser string ("Mozilla/5.0 ...") is what
# The Mediterranean Dish and Feasting at Home block with 403 (Dec 2026) -- an
# honest client UA is served normally, and their robots.txt allows crawling.
HEADERS: dict = {}

client = anthropic.Anthropic()


def _og_image(soup: BeautifulSoup) -> str:
    tag = soup.find("meta", property="og:image")
    return (tag.get("content", "") if tag else "") or ""


def _ld_image(item: dict) -> str:
    img = item.get("image", "")
    if isinstance(img, str):
        return img
    if isinstance(img, dict):
        return img.get("url", "") or img.get("contentUrl", "")
    if isinstance(img, list) and img:
        first = img[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            return first.get("url", "") or first.get("contentUrl", "")
    return ""


def _extract_video_url(item: dict) -> str:
    video = item.get("video")
    if not video:
        return ""
    if isinstance(video, list):
        video = video[0] if video else None
    if not video:
        return ""
    if isinstance(video, str):
        url = video
    elif isinstance(video, dict):
        url = video.get("contentUrl") or video.get("embedUrl") or video.get("url") or ""
    else:
        return ""
    if not url:
        return ""
    m = re.match(r"https?://(?:www\.)?youtube\.com/embed/([A-Za-z0-9_-]+)", url)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    return url


# ---------------------------------------------------------------------------
# Search -- five sources, all WordPress. Four take /?s= search; Dishing Out
# Health's search page doesn't render results server-side, so it's matched
# against its sitemap instead.
# ---------------------------------------------------------------------------

# Titles that are articles or round-ups, not one recipe -- fetching them finds
# no Recipe schema and wastes a turn ("15 Easy Baked Salmon Recipes", "The
# Best Fish to Eat: What You Need to Know", "35+ Healthy Lentil Recipes").
_NOT_A_RECIPE = re.compile(
    r"^\s*\d+\+?\s|\brecipes\b|\bideas\b|what you need|\bguide\b|shopping list|"
    r"\bbenefits\b|\bdiet (?:and|for|vs)\b|\bmeal plan\b|\bvs\.?\s",
    re.IGNORECASE,
)
_SKIP_PATH = re.compile(r"/(?:category|tag|author|page|recipe-index|about|contact)/")


def is_recipe_title(title: str) -> bool:
    return bool(title) and not _NOT_A_RECIPE.search(title)


def _wp_search(domain: str, query: str, max_results: int = 10) -> list[dict]:
    """WordPress /?s= search -> [{title, url}], round-ups and articles dropped."""
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(f"https://{domain}/", params={"s": query}, headers=HEADERS)
    except Exception as e:
        return [{"error": str(e)}]
    if not resp.text:
        return [{"error": f"empty response ({resp.status_code})"}]
    soup = BeautifulSoup(resp.text, "html.parser")
    site = domain.removeprefix("www.")
    results, seen = [], set()
    for a in soup.select("article a[href], h2 a[href], h3 a[href]"):
        href = a["href"].split("#")[0]
        title = a.get_text(" ", strip=True)
        if site not in href or href in seen or _SKIP_PATH.search(href) or len(title) < 8:
            continue
        seen.add(href)
        if is_recipe_title(title):
            results.append({"title": title, "url": href})
            if len(results) >= max_results:
                break
    return results


def search_mediterranean_dish(query: str, max_results: int = 10) -> list[dict]:
    return _wp_search("www.themediterraneandish.com", query, max_results)


def search_feastingathome(query: str, max_results: int = 10) -> list[dict]:
    return _wp_search("www.feastingathome.com", query, max_results)


def search_mediterranean_living(query: str, max_results: int = 10) -> list[dict]:
    return _wp_search("www.mediterraneanliving.com", query, max_results)


def search_olivetomato(query: str, max_results: int = 10) -> list[dict]:
    return _wp_search("olivetomato.com", query, max_results)


_DOH_CACHE = Path(f"/tmp/dishingouthealth_urls_{os.getuid()}.json")
_DOH_TTL = 86400  # 24 hours


def _load_doh_urls() -> list[str]:
    """Dishing Out Health post URLs from its post sitemaps (cached a day)."""
    if _DOH_CACHE.exists() and time_mod.time() - _DOH_CACHE.stat().st_mtime < _DOH_TTL:
        return json.loads(_DOH_CACHE.read_text(encoding="utf-8"))
    urls = []
    try:
        with httpx.Client(timeout=30, follow_redirects=True) as http:
            index = http.get("https://www.dishingouthealth.com/sitemap_index.xml", headers=HEADERS).text
            for sub in re.findall(r"<loc>([^<]*post-sitemap[^<]*)</loc>", index):
                urls += re.findall(r"<loc>([^<]+)</loc>", http.get(sub, headers=HEADERS).text)
    except Exception:
        return []
    urls = [u for u in urls if not u.endswith(".xml") and not _SKIP_PATH.search(u)]
    if urls:
        _DOH_CACHE.write_text(json.dumps(urls), encoding="utf-8")
    return urls


def search_dishingouthealth(query: str, max_results: int = 10) -> list[dict]:
    """Match every query word against Dishing Out Health's URL slugs."""
    terms = query.lower().split()
    results = []
    for url in _load_doh_urls():
        slug = url.rstrip("/").split("/")[-1].replace("-", " ")
        title = slug.title()
        if all(t in slug for t in terms) and is_recipe_title(title):
            results.append({"title": title, "url": url})
            if len(results) >= max_results:
                break
    return results

# ---------------------------------------------------------------------------
# Generic ld+json recipe fetcher
# ---------------------------------------------------------------------------

def fetch_recipe(url: str) -> dict:
    """Fetch a recipe page and extract structured data via ld+json."""
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as http:
            resp = http.get(url, headers=HEADERS)
        if not resp.text:
            return {"error": "empty response", "url": url}
    except Exception as e:
        return {"error": str(e), "url": url}

    soup = BeautifulSoup(resp.text, "html.parser")

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, AttributeError):
            continue

        candidates = []
        if isinstance(data, list):
            candidates = data
        elif isinstance(data, dict) and "@graph" in data:
            candidates = data["@graph"]
        else:
            candidates = [data]

        for item in candidates:
            if not isinstance(item, dict):
                continue
            t = item.get("@type", "")
            types = t if isinstance(t, list) else [t]
            if "Recipe" not in types:
                continue

            instructions = []
            for step in item.get("recipeInstructions", []):
                if isinstance(step, str):
                    instructions.append(step.strip())
                elif isinstance(step, dict):
                    if step.get("@type") == "HowToSection":
                        for substep in step.get("itemListElement", []):
                            if isinstance(substep, dict):
                                text = substep.get("text", "").strip()
                                if text:
                                    instructions.append(text)
                    else:
                        text = step.get("text", "").strip()
                        if text:
                            instructions.append(text)

            cuisine = item.get("recipeCuisine", "Mediterranean")
            if isinstance(cuisine, list):
                cuisine = cuisine[0] if cuisine else "Mediterranean"
            if not cuisine:
                cuisine = "Mediterranean"

            return {
                "url": url,
                "title": item.get("name", "").strip(),
                "description": item.get("description", "").strip(),
                "prep_time": item.get("prepTime", ""),
                "cook_time": item.get("cookTime", ""),
                "total_time": item.get("totalTime", ""),
                "yield": _parse_yield(item.get("recipeYield", "")),
                "ingredients": item.get("recipeIngredient", []),
                "instructions": instructions,
                "cuisine": cuisine,
                "category": item.get("recipeCategory", ""),
                "image": _ld_image(item) or _og_image(soup),
                "video_url": _extract_video_url(item),
            }

    title_el = soup.find("h1")
    return {
        "url": url,
        "title": title_el.get_text(strip=True) if title_el else "Unknown",
        "error": "No ld+json recipe schema found",
        "image": _og_image(soup),
    }


def _parse_yield(raw) -> str:
    if isinstance(raw, list):
        raw = raw[-1] if raw else ""
    return str(raw).strip()


def _iso_to_minutes(iso: str) -> int:
    if not iso:
        return 0
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso)
    if not m:
        return 0
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    return h * 60 + mins


def _iso_to_human(iso: str) -> str:
    mins = _iso_to_minutes(iso)
    if not mins:
        return ""
    h, m = divmod(mins, 60)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h > 1 else ''}")
    if m:
        parts.append(f"{m} minute{'s' if m > 1 else ''}")
    return " ".join(parts)


# name -> (search function, label, what the source is good for)
SOURCES = {
    "search_mediterranean_living": (search_mediterranean_living, "Mediterranean Living",
        "mediterraneanliving.com -- Bill Bradley, RD; the whole site is the Mediterranean diet. "
        "Strong on fish (cod, salmon), chickpeas and bowls. Start here."),
    "search_olivetomato": (search_olivetomato, "Olive Tomato",
        "olivetomato.com -- Elena Paravantes, MS, RD; Mediterranean-diet recipes, Greek-leaning. "
        "Many search hits are diet articles -- fetch only recipe titles."),
    "search_dishingouthealth": (search_dishingouthealth, "Dishing Out Health",
        "dishingouthealth.com -- Jamie Vespa, MS, RD; healthy weeknight dinners, bowls and grain salads. "
        "Matches words in the page address, so use 1-2 plain words (e.g. 'salmon', 'shrimp couscous')."),
    "search_mediterranean_dish": (search_mediterranean_dish, "The Mediterranean Dish",
        "themediterraneandish.com -- Suzy Karadsheh; the largest Mediterranean site (Greek, Levantine, "
        "Turkish, Moroccan, Spanish, Italian). Has rich dishes too -- choose the lighter ones."),
    "search_feastingathome": (search_feastingathome, "Feasting at Home",
        "feastingathome.com -- Sylvia Fountaine; vegetable-forward Mediterranean and Middle Eastern, "
        "good for legume and grain dinners."),
}
_DOMAIN_LABELS = {
    "mediterraneanliving.com": "Mediterranean Living", "olivetomato.com": "Olive Tomato",
    "dishingouthealth.com": "Dishing Out Health", "themediterraneandish.com": "The Mediterranean Dish",
    "feastingathome.com": "Feasting at Home", "mygreekdish.com": "My Greek Dish",
}


def _source_label(url: str) -> str:
    return next((label for d, label in _DOMAIN_LABELS.items() if d in url), url)


# ---------------------------------------------------------------------------
# Tool definitions for Claude
# ---------------------------------------------------------------------------

_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Dish name or main ingredient"},
        "max_results": {"type": "integer", "description": "Max results (default 10)"},
    },
    "required": ["query"],
}
TOOLS = [
    *({"name": name, "description": desc, "input_schema": _SEARCH_SCHEMA}
      for name, (_fn, _label, desc) in SOURCES.items()),
    {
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
    },
    {
        "name": "fetch_recipe",
        "description": (
            "Fetch a recipe page and extract title, ingredients, instructions, and timing. "
            "Only fetch URLs returned by search tools — do not guess or construct URLs."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full URL of the recipe page"},
            },
            "required": ["url"],
        },
    },
]

SYSTEM = f"""You find healthy Mediterranean-diet DINNERS for a family of four (two adults managing cholesterol and blood pressure, two kids who don't like spicy food). Search and fetch; you do NOT save anything.

Sources (all run by dietitians or Mediterranean specialists):
{chr(10).join(f"- {name}: {desc}" for name, (_fn, _label, desc) in SOURCES.items())}

Every recipe you fetch must clear this bar:
{MED_RUBRIC}

What to fetch:
- Main dishes only. Skip sides, dips, spreads, breads, breakfasts, desserts, drinks, sauces, and any article or round-up page ("15 Easy...", "What You Need to Know", "...Recipes").
- The collection already has plenty of chicken. Fetch chicken only when the request names it. Most wanted: main-dish salads and bowls built on fish, shrimp, beans or turkey; white fish; turkey; shrimp; legume dinners.
- Everyday supermarket ingredients. Fish: cod, tilapia, haddock, pollock, flounder, salmon, trout, canned tuna, shrimp. Skip Chilean sea bass, halibut, swordfish, whole fish, octopus and live shellfish, and dishes that need a specialty store.
- Mild, or heat that's easy to leave out. Weeknight dishes (about an hour or less of active time) preferred.
- Translate a cuisine into lighter dishes before searching:
  - Greek → baked fish (psari plaki), shrimp saganaki, gigantes, horiatiki with chickpeas or tuna, chicken souvlaki
  - Levantine → fattoush with chickpeas or chicken, mujaddara, samke harra (spiced baked fish), lentil soup
  - Turkish → turkey kofta, mercimek corbasi, imam bayildi
  - Moroccan → fish tagine, chicken tagine, chermoula fish, harira
  - Spanish → bacalao a la riojana (cod with peppers), garbanzos with spinach
  - Italian → acqua pazza, pasta e ceci, white beans and greens

Rules:
- Only fetch URLs returned by search tools. Never guess or construct URLs.
- Aim for 3-5 valid recipes with full ingredients and instructions per request; try another source or query if a search comes back thin.
- Skip pages that return errors or have no ingredients/instructions.
- After fetching, call keep_recipe for each recipe that qualifies (as written or with small swaps). Don't keep the rest -- fetched recipes you don't keep are discarded.
- At the end, write a brief plain-text summary of what you found."""

_CACHED_SYSTEM = [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
_CACHED_TOOLS = [*TOOLS[:-1], {**TOOLS[-1], "cache_control": {"type": "ephemeral"}}]


def run_agent(user_request: str) -> list[dict]:
    messages = [{"role": "user", "content": user_request}]
    print(f"\nSearching: {user_request}\n")

    found_recipes = []
    # Fetched pages wait here; only the ones the model keeps (keep_recipe) are
    # queued. Before Dec 2026 every successful fetch was queued, so recipes the
    # model itself rejected (a prosciutto-and-salami panzanella) reached the
    # menu site's New view.
    fetched: dict[str, dict] = {}

    while True:
        response = client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=4096,
            thinking={"type": "adaptive"},
            system=_CACHED_SYSTEM,
            tools=_CACHED_TOOLS,
            messages=messages,
        )

        if response.stop_reason == "end_turn":
            for block in response.content:
                if hasattr(block, "text") and block.text:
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

            if name in SOURCES:
                fn, label, _desc = SOURCES[name]
                print(f"  [{label}] Searching: {inp['query']!r}")
                result = fn(inp["query"], inp.get("max_results", 10))
                print(f"  Found {len(result)} result(s)")

            elif name == "fetch_recipe":
                print(f"  Fetching: {inp['url']}")
                result = fetch_recipe(inp["url"])
                if "error" in result:
                    print(f"  Error: {result['error']}")
                else:
                    time_str = _iso_to_human(result.get("total_time") or result.get("cook_time", ""))
                    result["time"] = time_str
                    title = result.get("title", "unknown")
                    print(f"  Got: {title}" + (f" ({time_str})" if time_str else ""))
                    if result.get("ingredients") and result.get("instructions"):
                        result["source"] = _source_label(result["url"])
                        fetched[result["url"].rstrip("/")] = result

            elif name == "keep_recipe":
                key = inp["url"].rstrip("/")
                recipe = fetched.get(key)
                if recipe is None:
                    result = {"error": "Not a fetched recipe -- fetch_recipe it first (full ingredients and steps)."}
                elif any(r is recipe for r in found_recipes):
                    result = {"ok": True, "note": "already kept"}
                else:
                    found_recipes.append(recipe)
                    print(f"  Kept: {recipe.get('title', key)}")
                    result = {"ok": True, "kept": recipe.get("title", key)}

            else:
                result = {"error": f"Unknown tool: {name}"}

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": json.dumps(result),
            })

        messages.append({"role": "user", "content": tool_results})

    existing = []
    if RESULTS_PATH.exists():
        try:
            existing = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    seen_urls = {(r.get("url") or "").rstrip("/") for r in existing}
    merged = existing + [r for r in found_recipes if (r.get("url") or "").rstrip("/") not in seen_urls]
    RESULTS_PATH.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return found_recipes


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    results = run_agent(" ".join(sys.argv[1:]))
    if results:
        print(f"\nFound {len(results)} recipe(s):")
        for i, r in enumerate(results, 1):
            source = r.get("source", "")
            time_str = r.get("time", "")
            detail = " | ".join(filter(None, [source, time_str]))
            print(f"  {i}. {r.get('title', '?')} ({detail})")
        print(f"\nResults saved to {RESULTS_PATH}")
    else:
        print("\nNo recipes found.")
