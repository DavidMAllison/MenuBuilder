#!/usr/bin/env python3
"""
asian_agent.py -- Find Asian recipes (Japanese, Korean, Thai, Vietnamese, Chinese) using Claude.

Finds healthy dinners (healthy_swaps.MED_RUBRIC is the bar; agent_common.py
holds the shared prompt, keep gate and loop).

Sources:
  - justonecookbook.com  (Namiko Hirasawa Chen -- Japanese)
  - koreanbapsang.com    (Hyosun Ro -- Korean; WP REST search, ld+json)
  - hot-thai-kitchen.com (Pailin Chongchitnant -- Thai)
  - vietworldkitchen.com (Andrea Nguyen -- Vietnamese)
  - thewoksoflife.com    (The Leung Family -- Chinese/Pan-Asian)
  (maangchi.com dropped Dec 2026 -- 403 to every client on search, API and recipe pages.)

Usage:
  recipe "Japanese miso soup"
  recipe "Korean BBQ at home"
  recipe "quick Thai noodle dish"
  recipe "Vietnamese pho"
  recipe "Chinese stir-fry"
  recipe "Asian weeknight dinner"
"""

import difflib
import json
import os
import re
import sys
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
import anthropic

from agent_common import KEEP_RULE, KeepGate, healthy_brief, run_tool_loop

if not os.environ.get("ANTHROPIC_API_KEY"):
    env_path = Path.home() / "projects/personal/sms-assistant/.env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("ANTHROPIC_API_KEY="):
                os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip()
                break

RESULTS_PATH = Path.home() / "Dropbox/LLMContext/cooking/agent_results/asian_agent_results.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
# Sites that 403 the browser string above but serve httpx's own User-Agent
# (Dec 2026 test). Just One Cookbook is the opposite -- it 403s the honest UA.
_HONEST_UA_DOMAINS = ("hot-thai-kitchen.com", "koreanbapsang.com")


def _headers_for(url: str) -> dict:
    return {} if any(d in url for d in _HONEST_UA_DOMAINS) else HEADERS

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
# Just One Cookbook -- Japanese (justonecookbook.com)
# WP REST API search; ld+json on recipe pages
# ---------------------------------------------------------------------------

def search_justonecookbook(query: str, max_results: int = 12) -> list[dict]:
    """Search justonecookbook.com via WordPress REST API."""
    url = f"https://www.justonecookbook.com/wp-json/wp/v2/posts?search={query.replace(' ', '+')}&per_page={max_results}"
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(url, headers=HEADERS)
            resp.raise_for_status()
    except Exception as e:
        return [{"error": str(e)}]

    results = []
    for post in resp.json():
        title = BeautifulSoup(post.get("title", {}).get("rendered", ""), "html.parser").get_text()
        link = post.get("link", "")
        if link and title:
            results.append({"title": title, "url": link})
    return results


# ---------------------------------------------------------------------------
# Korean Bapsang -- Korean (koreanbapsang.com)
# WP REST API search; ld+json on recipe pages. Replaced Maangchi (Dec 2026),
# which now 403s every request.
# ---------------------------------------------------------------------------

def search_koreanbapsang(query: str, max_results: int = 12) -> list[dict]:
    """Search koreanbapsang.com via the WordPress REST API."""
    url = "https://www.koreanbapsang.com/wp-json/wp/v2/posts"
    params = {"search": query, "per_page": max_results, "_fields": "title,link"}
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(url, params=params, headers=_headers_for(url))
            posts = resp.json()
    except Exception as e:
        return [{"error": str(e)}]
    if not isinstance(posts, list):
        return [{"error": f"unexpected response ({resp.status_code})"}]
    results = []
    for post in posts:
        title = BeautifulSoup(post.get("title", {}).get("rendered", ""), "html.parser").get_text()
        link = post.get("link", "")
        if title and link:
            results.append({"title": title, "url": link})
    return results


# ---------------------------------------------------------------------------
# Hot Thai Kitchen -- Thai (hot-thai-kitchen.com)
# WordPress ?s= search; ld+json on recipe pages
# ---------------------------------------------------------------------------

# Non-recipe URL patterns to skip (checked against full href)
_HTK_SKIP = (
    "/category/", "/all-recipes-by-categories/", "shop-", "contact",
    "newsletter", "htk-cookbook", "locate-", "/about", "tutorial",
    "/tag/", "/page/", "/author/",
)


def search_hotthaikikitchen(query: str, max_results: int = 15) -> list[dict]:
    """Search hot-thai-kitchen.com for Thai recipes."""
    url = f"https://hot-thai-kitchen.com/?s={query.replace(' ', '+')}"
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(url, headers=_headers_for(url))
            resp.raise_for_status()
    except Exception as e:
        return [{"error": str(e)}]

    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    seen = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "hot-thai-kitchen.com" not in href:
            continue
        if href in seen:
            continue
        # Skip the homepage and known non-recipe pages
        path = href.replace("https://hot-thai-kitchen.com", "").strip("/")
        if not path:
            continue
        if any(skip in href for skip in _HTK_SKIP):
            continue
        # Skip listicle pages ("12 Noodle Dishes...", "27 Authentic...")
        txt = a.get_text(strip=True)
        if re.match(r"^\d+\s", txt):
            continue
        seen.add(href)
        results.append({"title": txt or path.replace("-", " ").title(), "url": href})
        if len(results) >= max_results:
            break

    return results


# ---------------------------------------------------------------------------
# Viet World Kitchen -- Vietnamese (vietworldkitchen.com)
# WordPress ?s= search; recipe links follow /blog/YYYY/MM/slug.html pattern
# ld+json on recipe pages
# ---------------------------------------------------------------------------

def search_vietworldkitchen(query: str, max_results: int = 15) -> list[dict]:
    """Search vietworldkitchen.com for Vietnamese recipes."""
    url = f"https://www.vietworldkitchen.com/?s={query.replace(' ', '+')}"
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(url, headers=HEADERS)
            resp.raise_for_status()
    except Exception as e:
        return [{"error": str(e)}]

    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    seen = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        # VWK recipe pages are always under /blog/ with a year segment
        if "vietworldkitchen.com/blog/" not in href:
            continue
        if href in seen:
            continue
        txt = a.get_text(strip=True)
        if not txt or len(txt) < 5:
            continue
        seen.add(href)
        results.append({"title": txt, "url": href})
        if len(results) >= max_results:
            break

    return results


# ---------------------------------------------------------------------------
# Woks of Life -- Chinese/Pan-Asian (thewoksoflife.com)
# Cloudflare blocks httpx on direct URL fetches, but:
#   Search: WP REST API (/wp-json/wp/v2/wprm_recipe?search=) returns title + link
#   Fetch:  the linked page URL is accessible via httpx and has ld+json
# ---------------------------------------------------------------------------

def search_woksoflife(query: str, max_results: int = 12) -> list[dict]:
    """Search thewoksoflife.com via the WordPress wprm_recipe API."""
    url = (
        f"https://thewoksoflife.com/wp-json/wp/v2/wprm_recipe"
        f"?search={query.replace(' ', '+')}&per_page={max_results}&_fields=id,title,link"
    )
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(url, headers=HEADERS)
            resp.raise_for_status()
    except Exception as e:
        return [{"error": str(e)}]

    results = []
    for post in resp.json():
        title = BeautifulSoup(post.get("title", {}).get("rendered", ""), "html.parser").get_text()
        link = post.get("link", "")
        if title and link:
            results.append({"title": title, "url": link})
    return results


# ---------------------------------------------------------------------------
# Shared fetch -- ld+json extraction (all 5 sites confirmed)
# ---------------------------------------------------------------------------

def fetch_recipe(url: str) -> dict:
    """Fetch a recipe page and extract structured data from ld+json."""
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as http:
            resp = http.get(url, headers=_headers_for(url))
            resp.raise_for_status()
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
                if isinstance(step, dict):
                    step_type = step.get("@type", "")
                    if step_type == "HowToSection":
                        # Flatten section → iterate its itemListElement sub-steps
                        for sub in step.get("itemListElement", []):
                            if isinstance(sub, dict):
                                text = sub.get("text", "").strip()
                                if text:
                                    instructions.append(text)
                            elif isinstance(sub, str) and sub.strip():
                                instructions.append(sub.strip())
                    else:
                        text = step.get("text", "").strip()
                        if text:
                            instructions.append(text)
                elif isinstance(step, str) and step.strip():
                    instructions.append(step.strip())

            cuisine = item.get("recipeCuisine", "")
            if isinstance(cuisine, list):
                cuisine = ", ".join(cuisine)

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
        "error": "No ld+json recipe schema found on this page",
        "image": _og_image(soup),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_yield(raw) -> str:
    """Normalize recipeYield to a clean string — handles str, int, and list."""
    if isinstance(raw, list):
        # Take the last element — it's usually the most descriptive ("52 Pieces" vs "52")
        raw = raw[-1] if raw else ""
    return str(raw).strip()


def _iso_to_minutes(iso: str) -> int:
    """Parse ISO 8601 duration (PT1H30M or P0DT1H30M0S) to minutes."""
    if not iso:
        return 0
    # Match optional days, hours, minutes in both PT... and P#DT... formats
    m = re.search(r"(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?", iso)
    if not m:
        return 0
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    return days * 1440 + hours * 60 + mins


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


def _source_label(url: str) -> str:
    if "justonecookbook.com" in url:
        return "Just One Cookbook"
    if "koreanbapsang.com" in url:
        return "Korean Bapsang"
    if "maangchi.com" in url:
        return "Maangchi"
    if "hot-thai-kitchen.com" in url:
        return "Hot Thai Kitchen"
    if "vietworldkitchen.com" in url:
        return "Viet World Kitchen"
    if "thewoksoflife.com" in url:
        return "The Woks of Life"
    return url


def _cuisine_from_url(url: str) -> str:
    if "justonecookbook.com" in url:
        return "Japanese"
    if "maangchi.com" in url or "koreanbapsang.com" in url:
        return "Korean"
    if "hot-thai-kitchen.com" in url:
        return "Thai"
    if "vietworldkitchen.com" in url:
        return "Vietnamese"
    if "thewoksoflife.com" in url:
        return "Chinese"
    return ""


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "search_justonecookbook",
        "description": (
            "Search justonecookbook.com for Japanese recipes. "
            "Use for any Japanese dish: ramen, miso soup, teriyaki, tonkatsu, gyoza, "
            "onigiri, sushi, udon, soba, tempura, sukiyaki, shabu-shabu, karaage, etc. "
            "Also search here for Japanese-style rice dishes, pickles, or soups."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term (dish name or ingredient)"},
                "max_results": {"type": "integer", "description": "Max results (default 12)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_koreanbapsang",
        "description": (
            "Search koreanbapsang.com (Hyosun Ro) for Korean recipes. "
            "Use for any Korean dish: bibimbap, sundubu jjigae, doenjang jjigae, japchae, "
            "dakgalbi, saengseon jorim (braised fish), godeungeo gui, dubu jorim, naengmyeon. "
            "Apply culinary knowledge — a dish you know to be Korean should go here."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term (dish name or ingredient)"},
                "max_results": {"type": "integer", "description": "Max results (default 12)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_hotthaikikitchen",
        "description": (
            "Search hot-thai-kitchen.com for Thai recipes by Pailin Chongchitnant. "
            "Use for any Thai dish: pad thai, pad see ew, green curry, red curry, "
            "massaman curry, tom kha, tom yum, larb, som tum, khao pad, khao man gai, "
            "basil stir-fry (pad kra pao), mango sticky rice, etc."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term (dish name or ingredient)"},
                "max_results": {"type": "integer", "description": "Max results (default 15)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_vietworldkitchen",
        "description": (
            "Search vietworldkitchen.com for Vietnamese recipes by Andrea Nguyen. "
            "Use for any Vietnamese dish: pho, banh mi, bun bo hue, bun cha, "
            "com tam, goi cuon (fresh spring rolls), cha gio (fried spring rolls), "
            "bo kho, ca kho to, thit kho, canh chua, bun rieu, etc."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term (dish name or ingredient)"},
                "max_results": {"type": "integer", "description": "Max results (default 15)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_woksoflife",
        "description": (
            "Search thewoksoflife.com for Chinese and pan-Asian recipes by the Leung family. "
            "Use for any Chinese dish: stir-fries, braises, dim sum, noodles, fried rice, dumplings, "
            "Cantonese, Sichuan, Hunan, Shanghainese, and Chinese-American restaurant classics. "
            "Also covers broader Asian dishes like Vietnamese, Thai, and Korean that appear on the site. "
            "Examples: kung pao chicken, mapo tofu, char siu, beef and broccoli, dan dan noodles, "
            "hot and sour soup, General Tso's, dumplings, lo mein, congee, red braised pork belly."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term (dish name or ingredient)"},
                "max_results": {"type": "integer", "description": "Max results (default 12)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_recipe",
        "description": (
            "Fetch a recipe from a URL on any of the supported Asian recipe sites. "
            "Extracts title, ingredients, instructions, and timing via ld+json schema. "
            "Only fetch URLs returned by search tools — do not guess URLs."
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

_LIGHTER = """  - Japanese → broiled salmon or cod (shioyaki, miso, teriyaki with less sugar), oyakodon, tofu or chicken donburi, soba noodle salad, nabe hot pot, ginger pork with lean loin
  - Korean → bibimbap with lean protein, sundubu or doenjang jjigae (keep it mild), saengseon jorim (braised fish), dubu jorim (braised tofu), japchae heavy on vegetables
  - Thai → larb with chicken or turkey, pla neung manao (steamed fish with lime), tom kha with light coconut milk, yum main-dish salads, vegetable-heavy stir-fries, mild curries with light coconut milk
  - Vietnamese → bun bowls with grilled fish, shrimp or chicken, ca kho to (caramelized fish), canh chua (sour fish soup), goi ga (chicken cabbage salad), fresh rolls as a meal
  - Chinese → steamed fish with ginger and scallion, shrimp or tofu stir-fries with lots of vegetables, mild mapo tofu with less oil, egg drop soup with tofu and greens. Skip battered/fried dishes (General Tso's, orange or sweet-and-sour chicken)."""

SYSTEM = f"""{healthy_brief(
    wanted="fish (salmon, cod, tilapia), shrimp and tofu; noodle or rice bowls loaded with vegetables; main-dish noodle salads.",
    lighter=_LIGHTER,
)}

You search and fetch Asian recipes (Japanese, Korean, Thai, Vietnamese, Chinese); you do NOT save anything.

Available sources:
- justonecookbook.com (Japanese) — use search_justonecookbook
- koreanbapsang.com (Korean) — use search_koreanbapsang
- hot-thai-kitchen.com (Thai) — use search_hotthaikikitchen
- vietworldkitchen.com (Vietnamese) — use search_vietworldkitchen
- thewoksoflife.com (Chinese/Pan-Asian) — use search_woksoflife

Routing rules:
- Apply culinary knowledge to route — do not rely on keywords alone.
- Japanese → search_justonecookbook; Korean → search_koreanbapsang; Thai → search_hotthaikikitchen; Vietnamese → search_vietworldkitchen; Chinese (any region) → search_woksoflife
- "Asian" or ambiguous query (e.g. "stir-fry", "noodles", "weeknight", "salmon") → search 2-3 sources most likely to yield relevant results

Rules:
- Only fetch URLs returned by search tools. Never guess or construct URLs.
- Aim for 3-5 valid recipes with full ingredients and instructions per request; try another source or query if a search comes back thin.
- Skip pages that return errors or have no ld+json schema.
- Search with specific dish names or ingredients — not vague terms like "Asian recipe."
{KEEP_RULE}
- At the end, write a brief plain-text summary of what you found."""

_SEARCHES = {
    "search_justonecookbook": ("Just One Cookbook", search_justonecookbook, 12),
    "search_koreanbapsang": ("Korean Bapsang", search_koreanbapsang, 12),
    "search_hotthaikikitchen": ("Hot Thai Kitchen", search_hotthaikikitchen, 15),
    "search_vietworldkitchen": ("Viet World Kitchen", search_vietworldkitchen, 15),
    "search_woksoflife": ("Woks of Life", search_woksoflife, 12),
}


def run_agent(user_request: str) -> list[dict]:
    gate = KeepGate()

    def handle(name: str, inp: dict):
        if name in _SEARCHES:
            label, fn, default_max = _SEARCHES[name]
            print(f"  [{label}] Searching: {inp['query']!r}")
            return fn(inp["query"], inp.get("max_results", default_max))
        if name == "fetch_recipe":
            print(f"  Fetching: {inp['url']}")
            result = fetch_recipe(inp["url"])
            if "error" in result:
                print(f"  Error: {result['error']}")
                return result
            time_str = _iso_to_human(result.get("total_time") or result.get("cook_time", ""))
            result["time"] = time_str
            print(f"  Got: {result.get('title', 'unknown')}" + (f" ({time_str})" if time_str else ""))
            if result.get("ingredients") and result.get("instructions"):
                result["source"] = _source_label(result["url"])
                if not result.get("cuisine"):
                    result["cuisine"] = _cuisine_from_url(result["url"])
                gate.stage(result)
            return result
        return None

    found_recipes = run_tool_loop(client, SYSTEM, TOOLS, user_request, handle, gate)

    existing = []
    if RESULTS_PATH.exists():
        try:
            existing = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    seen_urls = {(r.get("url") or "").rstrip("/") for r in existing}
    seen_titles = [r.get("title", "").lower().strip() for r in existing]
    deduped: list[dict] = []
    for r in found_recipes:
        url = (r.get("url") or "").rstrip("/")
        if url and url in seen_urls:
            continue
        t = r.get("title", "").lower().strip()
        if any(difflib.SequenceMatcher(None, t, s).ratio() >= 0.85 for s in seen_titles):
            continue
        deduped.append(r)
        if url:
            seen_urls.add(url)
        seen_titles.append(t)
    merged = existing + deduped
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
            source = r.get("source", "").split(" - ")[0]
            time_str = r.get("time", "")
            cuisine = r.get("cuisine", "")
            if isinstance(cuisine, list):
                cuisine = ", ".join(cuisine)
            detail = " | ".join(filter(None, [source, cuisine, time_str]))
            print(f"  {i}. {r.get('title', '?')} ({detail})")
        print(f"\nResults saved to {RESULTS_PATH}")
    else:
        print("\nNo recipes found.")
