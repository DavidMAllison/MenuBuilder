#!/usr/bin/env python3
"""Write med_inspired / healthy_swaps / is_salad onto recipes from a file.

No API calls: the tagging is done in a Claude Code session (Dec 19 2026 first
run tagged all 350 active recipes by hand-review) and saved as

    {"Recipe Title": {"med_inspired": true, "is_salad": false,
                      "healthy_swaps": [{"swap", "replace", "with"}]}, ...}

For each listed recipe this sets the three fields in recipe_metadata.json
(healthy_swaps removed when empty), rewrites only the "Healthier Swaps"
section of its .md (the rest of the file is left as it was), then publishes
the changed pages to GitHub Pages.

    python3 backfill_healthy_swaps.py --from tags.json [--dry-run] [--no-publish]
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from healthy_swaps import upsert_swaps_section  # noqa: E402

COOKING = Path.home() / "Dropbox/LLMContext/cooking"
METADATA = COOKING / "recipe_metadata.json"
RECIPES_DIR = COOKING / "recipes"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="src", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-publish", action="store_true")
    args = ap.parse_args()

    tags = json.loads(Path(args.src).read_text())
    raw = json.loads(METADATA.read_text())
    recipes = raw["recipes"]

    missing = [t for t in tags if t not in recipes]
    if missing:
        print(f"Not in recipe_metadata.json, skipped: {missing}")

    changed_md = []
    for title, t in tags.items():
        if title not in recipes:
            continue
        r = recipes[title]
        r["med_inspired"] = bool(t["med_inspired"])
        r["is_salad"] = bool(t.get("is_salad"))
        swaps = t.get("healthy_swaps") or []
        if swaps:
            r["healthy_swaps"] = swaps
        else:
            r.pop("healthy_swaps", None)

        md = RECIPES_DIR / (r.get("filename") or "")
        if not r.get("filename") or not md.exists():
            if swaps:
                print(f"  no .md for {title} -- swaps saved to JSON only")
            continue
        old = md.read_text(encoding="utf-8")
        new = upsert_swaps_section(old, swaps)
        if new != old:
            changed_md.append(md.name)
            if not args.dry_run:
                md.write_text(new, encoding="utf-8")

    n = len([t for t in tags if t in recipes])
    print(f"{n} recipes tagged, {len(changed_md)} .md files updated")
    if args.dry_run:
        print("dry run -- nothing written")
        return 0

    raw["last_updated"] = date.today().isoformat()
    METADATA.write_text(json.dumps(raw, indent=2, ensure_ascii=False))

    if changed_md and not args.no_publish:
        import github_sync
        ok = github_sync.publish(changed_md, message=f"Healthier swaps on {len(changed_md)} recipes")
        print("published" if ok else "publish failed -- see github_sync.log")
    return 0


if __name__ == "__main__":
    sys.exit(main())
