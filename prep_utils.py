#!/usr/bin/env python3
"""
prep_utils.py — shared prep-component classification helpers.

Used by fill_menu_ideas.py (at intake) and menu_server.py (at activation
and on-demand via get_prep_guide).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import anthropic

# ---------------------------------------------------------------------------
# Anthropic client
# ---------------------------------------------------------------------------

def _make_client() -> anthropic.Anthropic:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        env_path = Path.home() / "projects/personal/sms-assistant/.env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                if line.startswith("ANTHROPIC_API_KEY="):
                    os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip()
                    break
    return anthropic.Anthropic()


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

_PREP_PROMPT = """For each recipe below, identify steps that can be done ahead of time to save effort on cook day.

Return ONLY a JSON array — no prose, no markdown.

Rules:
- prep_components: short action phrases for tasks that can be done in advance
  (e.g. "make the sauce", "marinate chicken", "chop onions and garlic").
  Omit things that must happen during cooking (sauteing, simmering, frying).
  If nothing can be done ahead, return an empty list.
- prep_notes: ONE sentence covering timing constraints — shelf life, marination
  windows, or food-safety limits (e.g. "sauce keeps 5 days refrigerated",
  "marinate 2-24 hours", "don't marinate more than 2 hours — lime breaks down
  chicken"). Leave as empty string if no constraints apply.

Recipes:
{recipes}

Reply format:
[{{"id": <the recipe's [number]>, "title": "...", "prep_components": ["...", "..."], "prep_notes": "..."}}, ...]"""


# ---------------------------------------------------------------------------
# Markdown instruction parser
# ---------------------------------------------------------------------------

def parse_md_instructions(md_text: str) -> list[str]:
    """Extract numbered instruction steps from a recipe .md file."""
    steps = []
    in_instructions = False
    for line in md_text.splitlines():
        if re.match(r"^#{1,3}\s*instructions", line, re.IGNORECASE):
            in_instructions = True
            continue
        if in_instructions and re.match(r"^#{1,3}\s", line):
            break  # hit next section header
        if in_instructions:
            m = re.match(r"^\d+\.\s+(.+)", line.strip())
            if m:
                steps.append(m.group(1))
    return steps


# ---------------------------------------------------------------------------
# Classify prep — main entry point
# ---------------------------------------------------------------------------

def classify_prep(recipes: list[dict], client: anthropic.Anthropic | None = None) -> dict[str, dict]:
    """
    Batch-classify prep components for a list of recipe dicts.

    Each dict should have:
        title       (str)
        ingredients (list[str])   — names or raw strings
        instructions (list[str])  — cooking steps

    Returns {title: {"prep_components": [...], "prep_notes": "..."}}.
    Falls back to empty prep if the API call fails.
    """
    if not recipes:
        return {}

    if client is None:
        client = _make_client()

    recipe_lines = []
    for n, r in enumerate(recipes, 1):
        # Whole recipe: the first 8 ingredients / 5 steps left long recipes with
        # one-line lists (Paprika Chicken: "season chicken", Dec 2026).
        ingr_preview  = ", ".join(str(i) for i in r.get("ingredients", []))
        steps_preview = " → ".join(str(st) for st in r.get("instructions", []))
        recipe_lines.append(
            f'- [{n}] {r["title"]}\n'
            f'  Ingredients: {ingr_preview}\n'
            f'  Steps: {steps_preview}'
        )

    prompt = _PREP_PROMPT.format(recipes="\n".join(recipe_lines))

    try:
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=8192,
            messages=[{"role": "user", "content": prompt}],
        )
        text = resp.content[0].text.strip()
        m = re.search(r"\[.*\]", text, re.DOTALL)
        if m:
            from plan_utils import _norm_name
            # Key by the recipe we sent, by number first: the model echoes titles
            # loosely -- straight quotes for curly, "Pasta alla zozzona (Carbonara,
            # ...)" cut to "Pasta alla zozzona" (Dec 2026). Title match is the fallback.
            by_id = {n: r["title"] for n, r in enumerate(recipes, 1)}
            sent = {_norm_name(r["title"]): r["title"] for r in recipes}
            out = {}
            for item in json.loads(m.group()):
                try:
                    title = by_id.get(int(item.get("id")))
                except (TypeError, ValueError):
                    title = None
                title = title or sent.get(_norm_name(str(item.get("title", ""))))
                if title:
                    out[title] = {
                        "prep_components": item.get("prep_components", []),
                        "prep_notes":      item.get("prep_notes", ""),
                    }
            return out
    except Exception as e:
        # stderr: stdout is the MCP stream / Keanu bridge JSON
        print(f"  [!] Prep classification error: {e}", file=sys.stderr)

    return {}


# ---------------------------------------------------------------------------
# Convenience: classify a single recipe
# ---------------------------------------------------------------------------

def classify_prep_single(title: str, ingredients: list[str], instructions: list[str],
                         client: anthropic.Anthropic | None = None) -> dict:
    """
    Classify prep for one recipe. Returns {"prep_components": [...], "prep_notes": "..."}.
    Returns {} on failure -- callers must not save that as "nothing to prep"
    (an empty prep_components means the classifier found nothing to do ahead).
    """
    result = classify_prep(
        [{"title": title, "ingredients": ingredients, "instructions": instructions}],
        client=client,
    )
    return result.get(title, {})
