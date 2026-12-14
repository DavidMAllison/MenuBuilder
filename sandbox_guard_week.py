"""
One fake planning week through MenuBuilder's sandbox, the way Keanu's bridge
drives it: run under MENUBUILDER_TEST_DIR + MENUBUILDER_LLM_STUB. test_workflow's
check_sandbox_sealed() runs this in a child process and fails if anything outside
the sandbox changed -- Dec 14 2026 a "test" approve_menu texted the partner.

Prints one JSON line: {"steps": {...}, "outbox_log": [...]}.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

assert os.environ.get("MENUBUILDER_TEST_DIR"), "run only under MENUBUILDER_TEST_DIR"
assert os.environ.get("MENUBUILDER_LLM_STUB"), "run only with MENUBUILDER_LLM_STUB (no real API calls)"

PROJECT = Path(__file__).parent
sys.path.insert(0, str(PROJECT))
spec = importlib.util.spec_from_file_location("menu_server", PROJECT / "mcp" / "menu_server.py")
srv = importlib.util.module_from_spec(spec)
sys.modules["menu_server"] = srv
spec.loader.exec_module(srv)
import meal_swap  # noqa: E402

assert srv._TEST_DIR and str(srv._TEST_DIR) == os.environ["MENUBUILDER_TEST_DIR"], srv._TEST_DIR

recipes = srv._load_metadata()
weeknight = [k for k, v in recipes.items()
             if v.get("status") == "active" and v.get("times_cooked", 0) > 0
             and not v.get("needs_review") and not v.get("recommend_hold")
             and str(v.get("meal_type", "")).lower() == "weeknight"]
a, b, c = weeknight[:3]

steps = {}
steps["start"] = srv.start_menu_workflow(week_start="2030-01-07", replan=True).get("state")
steps["log"] = srv.log_meal_feedback("done").get("state")
r = srv.get_meal_suggestions(requested_dishes=[{"recipe": a, "day": "Tue"}])
steps["suggest_tue"] = r.get("selected_meals", {}).get("Tue")
steps["set_night"] = srv.set_night("Tue", [b], mode="add").get("night")
steps["approve"] = srv.approve_menu(expected_selected_meals=srv._load_activity()["selected_meals"]).get("state")
mon = srv._load_activity()["selected_meals"].get("Mon")
r = srv.handle_partner_reply(f"change Monday to {c}")
steps["partner_swap"] = (r.get("selected_meals") or {}).get("Mon") != mon
steps["partner_approve"] = srv.handle_partner_reply("looks good").get("state")
steps["current_plan"] = srv.get_current_plan().get("found")
steps["update_plan_meal"] = srv.update_plan_meal("Wed", c, confirmed=True).get("success")
steps["lunch_feedback"] = bool(srv.log_lunch_feedback("Zz Sandbox Lunch", "liked"))
steps["partner_refresh"] = srv.refresh_partner_recipe_queue("test-handle").get("status")
steps["meal_swap"] = meal_swap.execute_swap("Thu 1/10", "x", incoming_name="y", confirmed=True).get("error")
steps["reorder_days"] = meal_swap.reorder_days("Thu 1/10", "Fri 1/11").get("error")

log = srv._TEST_DIR / "outbox_log.jsonl"
outbox_log = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
print(json.dumps({"steps": steps, "outbox_log": outbox_log}, default=str))
