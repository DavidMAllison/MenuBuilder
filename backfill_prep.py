#!/usr/bin/env python3
"""
backfill_prep.py — Populate prep_components and prep_notes for all active
recipes that are currently missing them.

Reads .md files for instructions where available; falls back to ingredients
alone for recipes without a .md file.

Usage:
  python3 backfill_prep.py            # fill all missing
  python3 backfill_prep.py --dry-run  # show what would be filled, no write
  python3 backfill_prep.py --limit 20 # process at most N recipes
  python3 backfill_prep.py --dry-run --save prep.json   # preview, keep the results
  python3 backfill_prep.py --from prep.json             # write exactly what was previewed

Only recipes with no prep_components key are picked: an empty list means the
classifier already found nothing to prep ahead (--include-empty retries those).
A recipe the model call fails on is left without the key, so a rerun retries it.
"""

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

MENUBUILDER = Path(__file__).parent
METADATA_PATH = Path.home() / "Dropbox/LLMContext/cooking/recipe_metadata.json"
RECIPES_DIR   = Path.home() / "Dropbox/LLMContext/cooking/recipes"

sys.path.insert(0, str(MENUBUILDER))
from prep_utils import classify_prep, parse_md_instructions  # noqa: E402

# Load ANTHROPIC_API_KEY if not set
if not os.environ.get("ANTHROPIC_API_KEY"):
    env_path = Path.home() / "projects/personal/sms-assistant/.env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("ANTHROPIC_API_KEY="):
                os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip()
                break

BATCH_SIZE = 8  # whole recipes go in; keep each answer well inside max_tokens


def _build_recipe_dict(name: str, entry: dict) -> dict:
    """Build the dict classify_prep expects from a metadata entry."""
    ingr = entry.get("ingredients", [])
    if ingr and isinstance(ingr[0], dict):
        ingr_list = [i.get("name", "") for i in ingr]
    else:
        ingr_list = entry.get("ingredients_raw", [])

    instructions = entry.get("instructions", [])
    if not instructions:
        filename = entry.get("filename", "")
        if filename:
            md_path = RECIPES_DIR / filename
            if md_path.is_file():
                instructions = parse_md_instructions(md_path.read_text(encoding="utf-8", errors="ignore"))

    return {"title": name, "ingredients": ingr_list, "instructions": instructions}


def main():
    parser = argparse.ArgumentParser(description="Backfill prep_components for active recipes.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change, don't write.")
    parser.add_argument("--limit", type=int, default=0, help="Max recipes to process (0 = all).")
    parser.add_argument("--include-empty", action="store_true",
                        help="Also retry recipes already classified with no prep.")
    parser.add_argument("--save", help="With --dry-run: write the results to this JSON file.")
    parser.add_argument("--from", dest="from_file",
                        help="Write results saved by --save instead of calling the model.")
    args = parser.parse_args()

    metadata = json.loads(METADATA_PATH.read_text())
    recipes  = metadata.get("recipes", metadata)

    # Before the candidate scan: a saved preview is written as-is, even for
    # recipes that already have a (possibly empty) prep list.
    if args.from_file:
        saved = json.loads(Path(args.from_file).read_text())
        applied = 0
        for name, data in saved.items():
            if name in recipes:
                recipes[name]["prep_components"] = data.get("prep_components", [])
                recipes[name]["prep_notes"]      = data.get("prep_notes", "")
                applied += 1
        metadata["last_updated"] = date.today().isoformat()
        METADATA_PATH.write_text(json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote saved prep for {applied}/{len(saved)} recipes from {args.from_file}.")
        return

    # Find all active recipes missing prep data
    candidates = [
        (name, entry)
        for name, entry in recipes.items()
        if entry.get("status") == "active"
        and ("prep_components" not in entry
             or (args.include_empty and not entry.get("prep_components")))
    ]

    print(f"Active recipes missing prep data: {len(candidates)}")

    if args.limit:
        candidates = candidates[:args.limit]
        print(f"Limiting to {args.limit} recipes.")

    if not candidates:
        print("Nothing to do.")
        return

    # Process in batches
    results   = {}
    failed    = []
    total     = len(candidates)
    updated   = 0
    no_md     = 0
    n_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE

    for batch_num in range(n_batches):
        batch = candidates[batch_num * BATCH_SIZE : (batch_num + 1) * BATCH_SIZE]
        print(f"\nBatch {batch_num + 1}/{n_batches} ({len(batch)} recipes)...")

        to_classify = []
        for name, entry in batch:
            rd = _build_recipe_dict(name, entry)
            if not rd["instructions"]:
                no_md += 1
            to_classify.append(rd)

        prep_map = classify_prep(to_classify)

        for name, entry in batch:
            if name not in prep_map:
                failed.append(name)  # left without the key -- the next run retries it
                print(f"  ! {name} — no answer from the model, skipped")
                continue
            data = prep_map[name]
            results[name] = data
            components = data.get("prep_components", [])
            notes      = data.get("prep_notes", "")

            if args.dry_run:
                print(f"  [dry-run] {name}:")
                if components:
                    for c in components:
                        print(f"    - {c}")
                else:
                    print("    (no advance prep)")
                if notes:
                    print(f"    Note: {notes}")
            else:
                recipes[name]["prep_components"] = components
                recipes[name]["prep_notes"]      = notes
                updated += 1
                status = f"{len(components)} component(s)" if components else "no advance prep"
                print(f"  + {name} — {status}")

    if not args.dry_run:
        metadata["last_updated"] = date.today().isoformat()
        METADATA_PATH.write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"\nDone. Updated {updated}/{total} recipes.")
        if no_md:
            print(f"  {no_md} recipes had no .md file — classified from ingredients only.")
    else:
        print(f"\n[dry-run] Would update {len(results)} recipes.")
        if args.save:
            Path(args.save).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"Saved results to {args.save} -- apply with --from {args.save}")
    if failed:
        print(f"{len(failed)} recipe(s) got no answer and were skipped: {', '.join(failed)}")


if __name__ == "__main__":
    main()
