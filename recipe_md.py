"""Shared .md file builder for every recipe intake path.

Canonical structure (Jun 25 2026): Title -> Notes (optional) -> Ingredients ->
Instructions -> Healthier Swaps (optional, Dec 19 2026 -- see healthy_swaps.py). No metadata block -- time, servings, source, and video_url all
render from recipe_metadata.json via the GitHub Pages template's .meta bar
(see menubuilder-recipes/_layouts/default.html). Duplicating them here causes
double-rendering on the live page and, since nothing keeps two copies in
sync, silent staleness.

This is the single source of truth for the format. Every function that
writes a recipe .md file MUST call build_recipe_md() rather than hand-rolling
its own line-building logic -- that duplication is exactly how this format
drifted independently in seven different places (fixed Jul 12 2026; see
project_recipe_md_structure memory). If a new intake path needs to write a
recipe file, import this.
"""

import re
from typing import Optional

from healthy_swaps import swaps_md_section

_SECTION_HEADER_RE = re.compile(r"^\*\*(.+):\*\*$")


def recipe_filename(title: str) -> str:
    """The .md filename for a recipe title. Punctuation is dropped so the
    GitHub Pages URL stays clean ("Lemon, Rosemary, & Garlic" ->
    "Lemon_Rosemary_Garlic")."""
    return "_".join(re.sub(r"[^\w\s-]", "", title).split()) + ".md"


def build_recipe_md(
    title: str,
    ingredients: list,
    instructions: list,
    notes: str = "",
    needs_review: bool = False,
    condiments: Optional[dict] = None,
    swaps: Optional[list] = None,
) -> str:
    """Build canonical recipe markdown.

    Args:
        title: Recipe title (used for the # heading).
        ingredients: Flat list of ingredient strings. Items prefixed
            "(optional)" (case-insensitive) are split into a separate
            "Optional / For Serving" section automatically. An item that is
            itself a bold label ending in a colon (e.g. "**Marinade:**") is
            rendered as a section sub-header instead of a bulleted line --
            use this for recipes with multiple components (marinade vs.
            protein vs. sides) rather than hand-formatting the .md.
        instructions: Ordered list of instruction step strings.
        notes: Family feedback / pre-cook tips, if any. Omitted entirely
            when blank -- empty Notes sections are noise.
        needs_review: Adds a review banner after the title for
            auto-generated content that hasn't been human-verified.
        condiments: {name: page_url} for sub-recipes this recipe depends on
            (its `condiment_deps`). Adds a "Make first" line under
            Ingredients and links each ingredient line that names one, so a
            "5 Tbsp Homemade All-Purpose Miso Sauce" line leads to the
            actual sauce recipe instead of a dead end.
        swaps: the recipe's `healthy_swaps`. Adds a "Healthier Swaps"
            section at the end; omitted when empty.
    """
    lines = [f"# {title}", ""]

    if needs_review:
        lines += [
            "> **Needs Review** — auto-generated content; verify formatting and completeness before first cook.",
            "",
        ]

    if notes.strip():
        lines += ["## Notes", "", notes.strip(), ""]

    required = [i for i in ingredients if not i.lower().startswith("(optional)")]
    optional = [i for i in ingredients if i.lower().startswith("(optional)")]

    condiments = condiments or {}

    def _link(text: str) -> str:
        for name, url in condiments.items():
            m = re.search(re.escape(name), text, re.IGNORECASE)
            if m:
                return f"{text[:m.start()]}[{m.group(0)}]({url}){text[m.end():]}"
        return text

    lines += ["## Ingredients", ""]
    if condiments:
        links = ", ".join(f"[{name}]({url})" for name, url in condiments.items())
        lines += [f"**Make first:** {links}", ""]
    for i, ing in enumerate(required):
        header = _SECTION_HEADER_RE.match(ing.strip())
        if header:
            if i > 0:
                lines.append("")
            lines.append(ing.strip())
        else:
            lines.append(f"- {_link(ing)}")
    if optional:
        lines += ["", "**Optional / For Serving:**", ""]
        for ing in optional:
            display = re.sub(r"^\(optional\)\s*", "", ing, flags=re.IGNORECASE)
            lines.append(f"- {_link(display)}")

    lines += ["", "## Instructions", ""]
    for i, step in enumerate(instructions, 1):
        lines.append(f"{i}. {step}")
    lines.append("")

    section = swaps_md_section(swaps)
    if section:
        lines += [section]

    return "\n".join(lines)
