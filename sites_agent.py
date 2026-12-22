#!/usr/bin/env python3
"""
sites_agent.py -- Find recipes from cross-cuisine recipe sites.

Current sites:
  - Serious Eats (seriouseats.com) — sitemap-based search; no Cloudflare issues

Search strategy: Serious Eats' search page is Cloudflare-protected, but the
sitemap (sitemap_1.xml) and individual recipe pages are accessible via plain
httpx. This agent downloads the sitemap once per day, caches recipe URLs to
/tmp, and does keyword matching on URL slugs. Recipe pages are fetched via
httpx for ld+json extraction.

Adding a new site: add one entry to SITES. Use search_strategy="sitemap" if
the site's search page is blocked but the sitemap is accessible. Otherwise
use access="httpx" for a direct search-page approach, or access="playwright"
for sites that require a real browser.

Usage:
  sites "find a braised short rib recipe"
  sites "find a weeknight pasta from Serious Eats"
  sites "find an Indian dish"

Results written to /tmp/sites_agent_results_{uid}.json.
"""

import json
import os
import re
import sys
import time as time_mod
from pathlib import Path
from typing import List, Optional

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

RESULTS_PATH = Path.home() / "Dropbox/LLMContext/cooking/agent_results/sites_agent_results.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
SITEMAP_TTL = 86400  # 24 hours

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
# Site registry — add a new site here, no other code changes needed for
# standard ld+json sites.
#
# Fields:
#   name            display name shown in results and used to match user requests
#   domain          used to route fetch calls to the right method
#   access          "httpx" or "playwright" (playwright only for sites that block httpx)
#   search_strategy "sitemap" to search via cached sitemap; "httpx" for direct search page
#   sitemap_url     required when search_strategy == "sitemap"
#   result_filter   URL substring that identifies recipe pages vs articles/guides
# ---------------------------------------------------------------------------
SITES = [
    {
        "name": "Serious Eats",
        "domain": "seriouseats.com",
        "access": "httpx",
        "search_strategy": "sitemap",
        "sitemap_url": "https://www.seriouseats.com/sitemap_1.xml",
        "result_filter": r"-recipe-\d+$",
        # Search page (seriouseats.com/search?q=) is Cloudflare-protected but
        # the sitemap and individual recipe pages are accessible via plain httpx.
    },
]

# Shared Playwright page — set at the start of run_agent, used by all tool calls
_pw_page = None


# ---------------------------------------------------------------------------
# Sitemap-based search
# ---------------------------------------------------------------------------

def _sitemap_cache_path(domain: str) -> Path:
    return Path(f"/tmp/{domain.replace('.', '_')}_recipe_urls_{os.getuid()}.json")


def _load_sitemap_recipes(site: dict) -> List[str]:
    cache = _sitemap_cache_path(site["domain"])
    if cache.exists():
        age = time_mod.time() - cache.stat().st_mtime
        if age < SITEMAP_TTL:
            return json.loads(cache.read_text(encoding="utf-8"))

    print(f"  Downloading sitemap for {site['name']}...")
    with httpx.Client(timeout=30, follow_redirects=True) as http:
        r = http.get(site["sitemap_url"], headers=HEADERS)
        r.raise_for_status()

    pattern = site.get("result_filter", r"-recipe")
    urls = re.findall(r"<loc>(https://[^<]+)</loc>", r.text)
    recipe_urls = [u for u in urls if re.search(pattern, u)]
    cache.write_text(json.dumps(recipe_urls), encoding="utf-8")
    print(f"  Cached {len(recipe_urls)} recipe URLs")
    return recipe_urls


def _search_sitemap(site: dict, query: str, max_results: int) -> List[dict]:
    """Slugs must contain every ingredient word of the query; cooking-method
    and dish-format words ("skillet", "roasted", "soup", "tacos") only rank
    matches higher. Requiring every word (the old rule) returned nothing for
    most dinner queries ("shrimp skillet", "roasted cod") against a
    ~1,400-URL sitemap."""
    recipe_urls = _load_sitemap_recipes(site)
    terms = {_stem(t) for t in re.findall(r"[a-z]+", query.lower()) if len(t) > 2 and t not in _QUERY_STOPWORDS}
    if not terms:
        return []
    core = {t for t in terms if t not in _FORMAT_WORDS}
    scored = []
    for i, url in enumerate(recipe_urls):
        slug = url.rstrip("/").split("/")[-1]
        # Strip trailing numeric ID and "-recipe" suffix for clean title
        name_part = re.sub(r"-\d+$", "", slug)
        name_part = re.sub(r"-recipe$", "", name_part)
        stems = {_stem(w) for w in name_part.split("-")}
        if core and not core <= stems:
            continue
        score = len(terms & stems)
        if score:
            scored.append((-score, i, name_part.replace("-", " "), url))
    scored.sort()
    return [{"title": text.title(), "url": url} for _, _, text, url in scored[:max_results]]


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


_QUERY_STOPWORDS = {"and", "the", "with", "for", "dish", "main", "recipe", "recipes", "easy", "quick", "dinner", "healthy", "weeknight"}
# Stemmed. Words that say how a dish is cooked or served, not what's in it.
_FORMAT_WORDS = {
    "skillet", "sheet", "pan", "one", "pot", "roasted", "roast", "broiled", "grilled", "baked", "poached",
    "seared", "braised", "steamed", "stir", "fry", "fried", "soup", "stew", "chili", "curry", "bowl", "salad",
    "taco", "tacos", "skewer", "packet", "casserole", "minute",
}


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def _search_playwright(site: dict, query: str, max_results: int) -> List[dict]:
    global _pw_page
    search_url = site["search_url"].replace("{query}", query.replace(" ", "+"))
    try:
        _pw_page.goto(search_url)
        time_mod.sleep(site.get("search_wait", 2))
        result_filter = site.get("result_filter", "")
        links = _pw_page.evaluate(f'''() => {{
            const main = document.querySelector('main') || document.body;
            return Array.from(main.querySelectorAll('a[href]'))
                .map(a => ({{ text: a.innerText.trim().slice(0, 120), href: a.href }}))
                .filter(l => l.href.includes('{result_filter}') && l.text)
                .filter((l, i, arr) => arr.findIndex(x => x.href === l.href) === i)
                .slice(0, {max_results * 2});
        }}''')
        results = []
        seen = set()
        for link in links:
            if link["href"] not in seen and link["text"]:
                seen.add(link["href"])
                results.append({"title": link["text"], "url": link["href"]})
                if len(results) >= max_results:
                    break
        return results
    except Exception as e:
        return [{"error": str(e)}]


def _search_httpx(site: dict, query: str, max_results: int) -> List[dict]:
    search_url = site["search_url"].replace("{query}", query.replace(" ", "+"))
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as http:
            resp = http.get(search_url, headers=HEADERS)
            resp.raise_for_status()
    except Exception as e:
        return [{"error": str(e)}]

    soup = BeautifulSoup(resp.text, "html.parser")
    result_filter = site.get("result_filter", "")
    results = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if result_filter and result_filter not in href:
            continue
        if href in seen:
            continue
        title = a.get_text(strip=True)
        if title and site["domain"] in href:
            seen.add(href)
            results.append({"title": title, "url": href})
            if len(results) >= max_results:
                break
    return results


def search_sites(query: str, site_name: Optional[str] = None, max_results: int = 8) -> List[dict]:
    """Search one site by name or all sites. Returns list of {title, url, site}."""
    targets = SITES
    if site_name:
        targets = [s for s in SITES if site_name.lower() in s["name"].lower()]
        if not targets:
            return [{"error": f"Unknown site: {site_name}. Available: {[s['name'] for s in SITES]}"}]

    all_results = []
    for site in targets:
        strategy = site.get("search_strategy", site["access"])
        if strategy == "sitemap":
            results = _search_sitemap(site, query, max_results)
        elif site["access"] == "playwright":
            results = _search_playwright(site, query, max_results)
        else:
            results = _search_httpx(site, query, max_results)
        for r in results:
            r["site"] = site["name"]
        all_results.extend(results)
    return all_results


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

_LD_JSON_JS = '''() => {
    const scripts = document.querySelectorAll('script');
    for (const s of scripts) {
        if (s.type !== 'application/ld+json') continue;
        try {
            const d = JSON.parse(s.textContent);
            const candidates = Array.isArray(d) ? d : (d['@graph'] || [d]);
            for (const item of candidates) {
                const t = item['@type'];
                const types = Array.isArray(t) ? t : [t];
                if (types.includes('Recipe')) {
                    const imgF = item.image;
                    const ldImg = typeof imgF === 'string' ? imgF : (Array.isArray(imgF) && imgF.length ? (typeof imgF[0] === 'string' ? imgF[0] : (imgF[0].url || '')) : (imgF && imgF.url ? imgF.url : ''));
                    const ogEl = document.querySelector('meta[property="og:image"]');
                    const vidF = item.video;
                    let videoUrl = '';
                    if (vidF) {
                        const v = Array.isArray(vidF) ? vidF[0] : vidF;
                        if (typeof v === 'string') videoUrl = v;
                        else if (v) videoUrl = v.contentUrl || v.embedUrl || v.url || '';
                        const ytM = videoUrl.match(/youtube\.com\/embed\/([A-Za-z0-9_-]+)/);
                        if (ytM) videoUrl = 'https://www.youtube.com/watch?v=' + ytM[1];
                    }
                    return {
                        title: item.name || '',
                        description: item.description || '',
                        prepTime: item.prepTime || '',
                        cookTime: item.cookTime || '',
                        totalTime: item.totalTime || '',
                        recipeYield: String(item.recipeYield || ''),
                        ingredients: item.recipeIngredient || [],
                        instructions: (item.recipeInstructions || []).map(s =>
                            typeof s === 'string' ? s : (s.text || '')
                        ),
                        cuisine: item.recipeCuisine || '',
                        category: item.recipeCategory || '',
                        image: ldImg || (ogEl ? ogEl.content : ''),
                        video_url: videoUrl,
                    };
                }
            }
        } catch(e) {}
    }
    return null;
}'''


def _fetch_playwright(url: str) -> dict:
    global _pw_page
    try:
        _pw_page.goto(url)
        _pw_page.wait_for_load_state("domcontentloaded")
        result = _pw_page.evaluate(_LD_JSON_JS)
        if result:
            result["url"] = url
            return result
        return {"error": "No ld+json Recipe schema found", "url": url}
    except Exception as e:
        return {"error": str(e), "url": url}


def _fetch_httpx(url: str) -> dict:
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as http:
            resp = http.get(url, headers=HEADERS)
            resp.raise_for_status()
    except Exception as e:
        return {"error": str(e), "url": url}

    soup = BeautifulSoup(resp.text, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, AttributeError):
            continue
        candidates = data if isinstance(data, list) else data.get("@graph", [data])
        for item in candidates:
            if not isinstance(item, dict):
                continue
            t = item.get("@type", "")
            if "Recipe" not in (t if isinstance(t, list) else [t]):
                continue
            instructions = []
            for step in item.get("recipeInstructions", []):
                if isinstance(step, dict):
                    instructions.append(step.get("text", "").strip())
                elif isinstance(step, str):
                    instructions.append(step.strip())
            total_time = item.get("totalTime") or item.get("cookTime", "")
            return {
                "url": url,
                "title": item.get("name", "").strip(),
                "description": item.get("description", "").strip(),
                "prepTime": item.get("prepTime", ""),
                "cookTime": item.get("cookTime", ""),
                "totalTime": total_time,
                "recipeYield": str(item.get("recipeYield", "")),
                "ingredients": item.get("recipeIngredient", []),
                "instructions": instructions,
                "cuisine": item.get("recipeCuisine", ""),
                "category": item.get("recipeCategory", ""),
                "image": _ld_image(item) or _og_image(soup),
                "video_url": _extract_video_url(item),
            }
    return {"error": "No ld+json Recipe schema found", "url": url}


def fetch_recipe(url: str) -> dict:
    """Fetch a recipe from a URL, routing to Playwright or httpx by domain."""
    site = next((s for s in SITES if s["domain"] in url), None)
    if site and site["access"] == "playwright":
        return _fetch_playwright(url)
    return _fetch_httpx(url)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso_to_human(iso: str) -> str:
    if not iso:
        return ""
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso)
    if not m:
        return ""
    h, mins = int(m.group(1) or 0), int(m.group(2) or 0)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h > 1 else ''}")
    if mins:
        parts.append(f"{mins} minute{'s' if mins > 1 else ''}")
    return " ".join(parts)


def _source_label(url: str, site_name: str = "") -> str:
    name = site_name or next((s["name"] for s in SITES if s["domain"] in url), "")
    return f"{name} - {url}" if name else url


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

_site_list = "\n".join(f"- {s['name']} ({s['domain']})" for s in SITES)

TOOLS = [
    {
        "name": "search_sites",
        "description": (
            "Search one or all recipe sites for recipes matching a query. "
            f"Available sites:\n{_site_list}\n"
            "Pass site_name to restrict to one source; omit to search all. "
            "Returns recipe titles and URLs."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Dish name, ingredient, or technique to search for"},
                "site_name": {"type": "string", "description": "Restrict to this site name (optional)"},
                "max_results": {"type": "integer", "description": "Max results per site (default 8)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_recipe",
        "description": (
            "Fetch and parse a recipe from a URL returned by search_sites. "
            "Extracts title, ingredients, instructions, and timing. "
            "Only use URLs returned by search_sites — never construct or guess URLs."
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

_LIGHTER = """  - Serious Eats → roasted, broiled or poached fish with vegetables, shrimp stir-fries and skillets, sheet-pan dinners, bean and lentil stews, turkey meatballs, grain bowls, main-dish salads; skip fried, butter- or cream-heavy, cheese-heavy and red-meat-centered dishes"""

SYSTEM = f"""{healthy_brief(
    wanted="fish and shrimp, turkey, beans and lentils, sheet-pan and one-pan dinners heavy on vegetables, main-dish salads.",
    lighter=_LIGHTER,
)}

You search and fetch recipes from high-quality cross-cuisine recipe sites; you do NOT save anything.

Available sites:
{_site_list}

Rules:
- Only fetch URLs returned by search_sites. Never guess or construct URLs.
- If the user names a specific site, pass it as site_name to restrict the search. Otherwise search all sites.
- If the user asks for a specific cuisine, use your knowledge to search for dish names from that cuisine rather than the cuisine name itself. Example: for "Italian" search for "cod livornese", "white bean and escarole soup", not "Italian".
- Aim for 3-5 valid recipes with full ingredients and instructions per request. A page the site refused (403) won't load on retry -- pick another recipe. Skip results with errors or missing content.
{KEEP_RULE}
- In your final summary, note the site source and likely cuisine for each recipe kept."""


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------

def run_agent(user_request: str) -> List[dict]:
    global _pw_page
    gate = KeepGate()

    def handle(name: str, inp: dict):
        if name == "search_sites":
            site_name = inp.get("site_name")
            label = f"[{site_name}]" if site_name else "[all sites]"
            print(f"  {label} Searching: {inp['query']!r}")
            return search_sites(inp["query"], site_name, inp.get("max_results", 8))
        if name == "fetch_recipe":
            # run_tool_loop already spaces this through polite_fetch()
            print(f"  Fetching: {inp['url']}")
            result = fetch_recipe(inp["url"])
            if "error" in result:
                print(f"  Error: {result['error']}")
                return result
            time_str = _iso_to_human(result.get("totalTime", ""))
            result["time"] = time_str
            print(f"  Got: {result.get('title', 'unknown')}" + (f" ({time_str})" if time_str else ""))
            if result.get("ingredients") and result.get("instructions"):
                result["source"] = _source_label(result["url"], result.get("site", ""))
                gate.stage(result)
            return result
        return None

    if any(s["access"] == "playwright" for s in SITES):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            _pw_page = browser.new_page()
            try:
                found_recipes = run_tool_loop(client, SYSTEM, TOOLS, user_request, handle, gate)
            finally:
                browser.close()
                _pw_page = None
    else:
        found_recipes = run_tool_loop(client, SYSTEM, TOOLS, user_request, handle, gate)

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
