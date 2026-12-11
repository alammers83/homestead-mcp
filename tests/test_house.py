"""House upkeep: due dates, seasons, corrections, reminders and service requests."""

import dataclasses
import json
import unittest
from datetime import date

import yaml

from helpers import EXAMPLE_CONFIG, Clock, call, make_app
from homestead.config import ConfigError, HouseTask, load_config, parse_config
from homestead.modules.house import due_date, season_text, status_of

# The frozen clock is Saturday 2026-10-17, 08:00 New York.


def task(**kw):
    base = {"key": "t", "label": "T", "area": "A", "every_days": 7}
    base.update(kw)
    return HouseTask(**base)


class Schedule(unittest.TestCase):
    def test_every_days_and_every_months(self):
        self.assertEqual(due_date(task(every_days=90), date(2026, 7, 1)), date(2026, 9, 29))
        yearly = task(every_days=None, every_months=12)
        self.assertEqual(due_date(yearly, date(2025, 10, 31)), date(2026, 10, 31))
        monthly = task(every_days=None, every_months=1)
        self.assertEqual(due_date(monthly, date(2026, 1, 31)), date(2026, 2, 28))

    def test_seasonal_due_date_waits_for_the_season(self):
        mow = task(months=(4, 5, 6, 7, 8, 9, 10))
        self.assertEqual(due_date(mow, date(2026, 10, 28)), date(2027, 4, 1))

    def test_mowing_is_off_season_in_winter_not_overdue(self):
        mow = task(months=(4, 5, 6, 7, 8, 9, 10))
        out = status_of(mow, date(2026, 10, 20), date(2026, 12, 10), 7)
        self.assertEqual(out["status"], "off season")
        self.assertEqual(out["next_due"], "2027-04-01")

    def test_statuses(self):
        t = task(every_days=30)
        today = date(2026, 10, 17)
        self.assertEqual(status_of(t, None, today, 7)["status"], "never done")
        self.assertEqual(status_of(t, date(2026, 9, 1), today, 7)["status"], "overdue")
        self.assertEqual(status_of(t, date(2026, 9, 20), today, 7)["status"], "due soon")
        self.assertEqual(status_of(t, date(2026, 10, 10), today, 7)["status"], "ok")

    def test_season_text(self):
        self.assertEqual(season_text(()), "All year")
        self.assertEqual(season_text((4, 5, 6, 7, 8, 9, 10)), "Apr–Oct")
        self.assertEqual(season_text((1, 2, 11, 12)), "Nov–Feb")
        self.assertEqual(season_text((3, 9)), "Mar, Sep")


class Tools(unittest.TestCase):
    def test_house_tasks_lists_everything_never_done_first_run(self):
        app, *_ = make_app()
        out = call(app, "house_tasks")
        self.assertEqual(len(out["tasks"]), 10)
        statuses = {t["task"]: t["status"] for t in out["tasks"]}
        self.assertEqual(statuses["vacuum"], "never done")
        self.assertEqual(statuses["hvac_service"], "off season")  # Mar-May only
        self.assertEqual(
            out["counts"]["never done"], sum(s == "never done" for s in statuses.values())
        )

    def test_filter_by_area(self):
        app, *_ = make_app()
        out = call(app, "house_tasks", {"area": "hvac"})
        self.assertEqual({t["task"] for t in out["tasks"]}, {"hvac_filter", "hvac_service"})
        with self.assertRaises(Exception) as ctx:
            call(app, "house_tasks", {"area": "attic"})
        self.assertIn("Areas:", str(ctx.exception))

    def test_complete_by_key_or_name(self):
        app, *_ = make_app()
        out = call(app, "complete_task", {"task": "Change HVAC air filter", "note": "MERV 11"})
        self.assertEqual((out["done"], out["next_due"]), ("Change HVAC air filter", "2027-01-15"))
        hist = call(app, "task_history", {"task": "hvac_filter"})
        self.assertEqual(hist["done"], [{"on": "2026-10-17", "note": "MERV 11"}])

    def test_weekly_chore_is_not_due_soon_right_after(self):
        app, *_ = make_app()
        self.assertEqual(call(app, "complete_task", {"task": "vacuum"})["status"], "ok")

    def test_correction_sets_aside_later_entries(self):
        clock = Clock()
        app, state, *_ = make_app(clock=clock)
        call(app, "complete_task", {"task": "gutters"})
        out = call(app, "set_task_date", {"task": "gutters", "done_on": "2026-03-15"})
        self.assertEqual((out["last_done"], out["next_due"]), ("2026-03-15", "2026-09-15"))
        self.assertEqual(len(out["set_aside"]), 1)
        lines = (state / "house_log.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2, "the log is append-only")
        row = next(t for t in call(app, "house_tasks")["tasks"] if t["task"] == "gutters")
        self.assertEqual(row["status"], "overdue")

    def test_future_dates_are_refused(self):
        app, *_ = make_app()
        with self.assertRaises(Exception) as ctx:
            call(app, "set_task_date", {"task": "vacuum", "done_on": "2026-12-01"})
        self.assertIn("future", str(ctx.exception))

    def test_reminders_window(self):
        app, *_ = make_app()
        for key in ("vacuum", "bathrooms", "hvac_filter", "gutters", "smoke_alarms", "mow"):
            call(app, "complete_task", {"task": key})
        call(app, "set_task_date", {"task": "smoke_alarms", "done_on": "2026-09-20"})
        items = {i["task"]: i["status"] for i in call(app, "reminders", {"days_ahead": 7})["items"]}
        self.assertEqual(items["smoke_alarms"], "due soon")  # due Oct 20
        self.assertIn("vacuum", items)  # due Oct 24, within 7 days
        self.assertNotIn("hvac_filter", items)  # January
        self.assertNotIn("hvac_service", items)  # off season

    def test_service_request_needs_approval_and_goes_to_the_contact(self):
        app, state, *_ = make_app()
        out = call(app, "request_service", {"task": "chimney", "message": "Sweep in November?"})
        self.assertEqual(out["status"], "pending_approval")
        self.assertFalse((state / "outbox.jsonl").exists())
        app.decide(out["request_id"], approve=True, actor="human-cli")
        sent = json.loads((state / "outbox.jsonl").read_text())
        self.assertEqual(sent["to"], "Example Chimney Co., 555-0150")
        self.assertEqual(sent["kind"], "service_request")

    def test_no_house_section(self):
        cfg = dataclasses.replace(load_config(EXAMPLE_CONFIG), house=None)
        app, *_ = make_app(cfg=cfg)
        self.assertEqual(call(app, "house_tasks")["tasks"], [])
        with self.assertRaises(Exception) as ctx:
            call(app, "complete_task", {"task": "vacuum"})
        self.assertIn("No house tasks", str(ctx.exception))


class Config(unittest.TestCase):
    def parse_with(self, tasks):
        raw = yaml.safe_load(EXAMPLE_CONFIG.read_text())
        raw["house"] = {"tasks": tasks}
        return parse_config(raw)

    def test_needs_exactly_one_interval(self):
        for bad in ({"label": "X"}, {"label": "X", "every_days": 7, "every_months": 1}):
            with self.assertRaises(ConfigError):
                self.parse_with({"x": bad})

    def test_months_must_be_real(self):
        with self.assertRaises(ConfigError):
            self.parse_with({"x": {"label": "X", "every_days": 7, "months": [13]}})

    def test_old_pet_sections_are_ignored(self):
        raw = yaml.safe_load(EXAMPLE_CONFIG.read_text())
        raw["pets"] = {"ripley": {"name": "Ripley", "species": "dog"}}
        self.assertFalse(hasattr(parse_config(raw), "pets"))


if __name__ == "__main__":
    unittest.main()
