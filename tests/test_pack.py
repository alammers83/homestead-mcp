import unittest

from helpers import call, make_app


def status_of(out, pet, task):
    return next(i for i in out["items"] if i["pet"] == pet and i["task"] == task)


class PackCare(unittest.TestCase):
    def test_everything_starts_never_logged(self):
        app, *_ = make_app()
        out = call(app, "care_status")
        self.assertTrue(out["items"])
        self.assertEqual({i["status"] for i in out["items"]}, {"never logged"})

    def test_logging_then_becoming_overdue(self):
        app, _, _, clock = make_app()
        call(app, "log_care", {"pet": "ripley", "task": "nails", "note": "squirmy"})
        self.assertEqual(
            status_of(call(app, "care_status", {"pet": "Ripley"}), "Ripley", "nails")["status"],
            "ok",
        )
        clock.advance(days=24)
        item = status_of(call(app, "care_status"), "Ripley", "nails")
        self.assertEqual((item["status"], item["days_overdue"]), ("overdue", 3))
        self.assertEqual(call(app, "care_status")["items"][0]["status"], "overdue")

    def test_pet_lookup_by_name_is_case_insensitive(self):
        app, *_ = make_app()
        call(app, "log_care", {"pet": "MOTHRA", "task": "brush"})
        self.assertEqual(status_of(call(app, "care_status"), "Mothra", "brush")["status"], "ok")

    def test_unknown_task_rejected(self):
        from mcp.server.mcpserver.exceptions import ToolError

        app, *_ = make_app()
        with self.assertRaises(ToolError):
            call(app, "log_care", {"pet": "Vincent", "task": "heartworm"})


class SetCareDate(unittest.TestCase):
    """Fixing when a task was last done, without rewriting the append-only log."""

    def test_moves_a_mistaken_entry_back(self):
        app, state, _, clock = make_app()  # today is 2026-10-17
        call(app, "log_care", {"pet": "Ripley", "task": "heartworm"})
        out = call(
            app, "set_care_date", {"pet": "ripley", "task": "heartworm", "done_on": "2026-09-23"}
        )
        self.assertEqual(out["last_done"], "2026-09-23")
        self.assertEqual(len(out["set_aside"]), 1)
        item = status_of(call(app, "care_status"), "Ripley", "heartworm")
        self.assertEqual(item["next_due"], "2026-10-23")
        self.assertEqual(len((state / "care_log.jsonl").read_text().splitlines()), 2)  # kept

    def test_backfills_when_nothing_later_exists(self):
        app, *_ = make_app()
        out = call(app, "set_care_date", {"pet": "Vincent", "task": "flea", "done_on": "yesterday"})
        self.assertEqual((out["last_done"], out["set_aside"]), ("2026-10-16", []))
        self.assertEqual(status_of(call(app, "care_status"), "Vincent", "flea")["status"], "ok")

    def test_logging_again_after_a_correction_counts(self):
        app, _, _, clock = make_app()
        call(app, "set_care_date", {"pet": "Ripley", "task": "nails", "done_on": "2026-10-01"})
        clock.advance(days=2)
        call(app, "log_care", {"pet": "Ripley", "task": "nails"})
        item = status_of(call(app, "care_status"), "Ripley", "nails")
        self.assertTrue(item["last_done"].startswith("2026-10-19"))

    def test_only_that_task_is_affected(self):
        app, *_ = make_app()
        call(app, "log_care", {"pet": "Ripley", "task": "flea_tick"})
        call(app, "set_care_date", {"pet": "Ripley", "task": "heartworm", "done_on": "2026-09-01"})
        self.assertEqual(
            status_of(call(app, "care_status"), "Ripley", "flea_tick")["next_due"], "2026-11-16"
        )

    def test_future_dates_and_unknown_tasks_rejected(self):
        from mcp.server.mcpserver.exceptions import ToolError

        app, *_ = make_app()
        for args in (
            {"pet": "Ripley", "task": "nails", "done_on": "2026-12-01"},
            {"pet": "Ripley", "task": "litter_change", "done_on": "today"},
        ):
            with self.assertRaises(ToolError):
                call(app, "set_care_date", args)


if __name__ == "__main__":
    unittest.main()
