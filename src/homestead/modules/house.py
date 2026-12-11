"""House upkeep: recurring tasks (filters, yearly services, chores, lawn), a done log, and
an approval-gated service request to a contractor.

Each task repeats every N days or every N months, optionally only in some months (mowing
April to October). The log is append-only; `set_task_date` corrects a date by adding a
line that sets aside later ones, as the care log did. `request_service` is APPROVAL tier:
an approved request goes to the outbox in the state directory. Nothing here calls anyone.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from homestead.config import HouseholdConfig, HouseTask
from homestead.dates import add_months, past_day
from homestead.store import JsonlStore

ORDER = {"overdue": 0, "due soon": 1, "never done": 2, "ok": 3, "off season": 4}
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def season_text(months: tuple[int, ...]) -> str:
    """(4, 5, ..., 10) -> 'Apr–Oct'; non-contiguous months are listed."""
    if not months:
        return "All year"
    runs: list[list[int]] = []
    for m in months:
        if runs and m == runs[-1][-1] + 1:
            runs[-1].append(m)
        else:
            runs.append([m])
    if len(runs) > 1 and runs[0][0] == 1 and runs[-1][-1] == 12:  # wraps past New Year
        runs[0] = runs.pop() + runs[0]
    return ", ".join(
        MONTHS[r[0] - 1] if len(r) == 1 else f"{MONTHS[r[0] - 1]}–{MONTHS[r[-1] - 1]}" for r in runs
    )


def next_in_season(d: date, months: tuple[int, ...]) -> date:
    """The first day on or after d that falls in one of the months."""
    if not months or d.month in months:
        return d
    for i in range(1, 13):
        first = add_months(date(d.year, d.month, 1), i)
        if first.month in months:
            return first
    return d  # unreachable with validated months


def due_date(task: HouseTask, last: date) -> date:
    if task.every_months:
        due = add_months(last, task.every_months)
    else:
        due = last + timedelta(days=task.every_days or 0)
    return next_in_season(due, task.months)


def status_of(task: HouseTask, last: date | None, today: date, soon_days: int) -> dict[str, Any]:
    in_season = not task.months or today.month in task.months
    if last is None:
        if not in_season:
            nxt = next_in_season(today, task.months)
            return {"status": "off season", "next_due": nxt.isoformat(), "days": (nxt - today).days}
        return {"status": "never done", "next_due": None, "days": None}
    due = due_date(task, last)
    if not in_season and due <= today:
        # Mowing last done in October isn't overdue in December: it waits for the season.
        due = next_in_season(today, task.months)
        return {"status": "off season", "next_due": due.isoformat(), "days": (due - today).days}
    days = (due - today).days
    if days < 0:
        status = "overdue"
    elif days <= soon_days:
        status = "due soon"
    elif not in_season:
        status = "off season"
    else:
        status = "ok"
    return {"status": status, "next_due": due.isoformat(), "days": days}


class HouseTools:
    def __init__(self, cfg: HouseholdConfig, state_dir: Path, now) -> None:
        self.cfg = cfg
        self.now = now
        self.log = JsonlStore(state_dir / "house_log.jsonl")
        self.outbox = JsonlStore(state_dir / "outbox.jsonl")

    # ------------------------------------------------------------------ helpers

    @property
    def tasks(self) -> dict[str, HouseTask]:
        return self.cfg.house.tasks if self.cfg.house else {}

    def _today(self) -> date:
        return self.now().astimezone(self.cfg.tz).date()

    def _task(self, task: str) -> HouseTask:
        key = task.strip().lower()
        for t in self.tasks.values():
            if key in {t.key.lower(), t.label.lower()}:
                return t
        if not self.tasks:
            raise ValueError("No house tasks are set up. Add a house section to the config.")
        raise ValueError(f"Unknown task {task!r}. Options: {sorted(self.tasks)}")

    def _history(self) -> dict[str, list[dict[str, Any]]]:
        """Counted log entries per task, oldest first. A correction sets aside later lines."""
        out: dict[str, list[dict[str, Any]]] = {}
        for e in self.log.entries():
            at = datetime.fromisoformat(e["at"])
            if e.get("correction"):
                out[e["task"]] = [
                    x for x in out.get(e["task"], []) if datetime.fromisoformat(x["at"]) <= at
                ]
            out.setdefault(e["task"], []).append(e)
        for entries in out.values():
            entries.sort(key=lambda x: x["at"])
        return out

    def _row(self, t: HouseTask, entries: list[dict[str, Any]], today: date) -> dict[str, Any]:
        tz = self.cfg.tz
        last = datetime.fromisoformat(entries[-1]["at"]).astimezone(tz).date() if entries else None
        soon = self.cfg.house.due_soon_days if self.cfg.house else 7
        # A weekly chore shouldn't read "due soon" the moment it's done: cap the window
        # at a quarter of the interval.
        approx_days = (t.every_months or 0) * 30 or (t.every_days or 0)
        soon = min(soon, max(1, approx_days // 4))
        return {
            "task": t.key,
            "label": t.label,
            "area": t.area,
            "interval": t.interval,
            "season": season_text(t.months),
            "pro": t.pro,
            "contact": t.contact,
            "notes": t.notes,
            "last_done": last.isoformat() if last else None,
            **status_of(t, last, today, soon),
        }

    def rows(self) -> list[dict[str, Any]]:
        today, history = self._today(), self._history()
        rows = [self._row(t, history.get(t.key, []), today) for t in self.tasks.values()]
        return sorted(
            rows,
            key=lambda r: (ORDER[r["status"]], r["days"] if r["days"] is not None else 0),
        )

    # ------------------------------------------------------------------ tools

    def house_tasks(self, area: str = "") -> dict[str, Any]:
        """List recurring house tasks with when each was last done and when it's next due.

        Statuses: overdue, due soon, never done, ok, off season (seasonal tasks outside
        their months). Overdue tasks come first.

        Args:
            area: only this area, e.g. "HVAC", "Lawn", "Cleaning"; empty for all.
        """
        rows = self.rows()
        if area:
            rows = [r for r in rows if r["area"].lower() == area.strip().lower()]
            if not rows:
                areas = sorted({t.area for t in self.tasks.values()})
                raise ValueError(f"No tasks in area {area!r}. Areas: {areas}")
        counts = {s: sum(r["status"] == s for r in rows) for s in ORDER}
        return {"as_of": self._today().isoformat(), "counts": counts, "tasks": rows}

    def complete_task(self, task: str, note: str = "") -> dict[str, Any]:
        """Record that a house task was done today (e.g. changed the air filter, mowed).

        Args:
            task: task key or name from house_tasks.
            note: optional short note, e.g. "MERV 11, 20x25x1" or "$189, Acme Heating".
        """
        t = self._task(task)
        entry = {"task": t.key, "at": self.now().isoformat(), "note": note.strip()[:280]}
        self.log.append(entry)
        row = self._row(t, self._history().get(t.key, []), self._today())
        return {"done": t.label, "next_due": row["next_due"], "status": row["status"]}

    def set_task_date(self, task: str, done_on: str, note: str = "") -> dict[str, Any]:
        """Set when a house task was last done, to fix a date or record one you forgot.

        Anything logged for this task after that date is set aside (kept in the log, but
        no longer counted), so the next due date is figured from the date you give.

        Args:
            task: task key or name from house_tasks.
            done_on: the day it was actually done: "today", "yesterday", or YYYY-MM-DD.
            note: optional short note.
        """
        t = self._task(task)
        tz = self.cfg.tz
        day = past_day(done_on, self._today())
        at = datetime(day.year, day.month, day.day, 12, tzinfo=tz)  # midday: the date counts
        set_aside = [
            e["at"]
            for e in self.log.entries()
            if e["task"] == t.key and datetime.fromisoformat(e["at"]) > at
        ]
        self.log.append(
            {
                "task": t.key,
                "at": at.isoformat(),
                "note": note.strip()[:280],
                "correction": True,
                "recorded_at": self.now().isoformat(),
            }
        )
        row = self._row(t, self._history().get(t.key, []), self._today())
        return {
            "task": t.label,
            "last_done": day.isoformat(),
            "next_due": row["next_due"],
            "set_aside": set_aside,
        }

    def task_history(self, task: str, limit: int = 10) -> dict[str, Any]:
        """When a house task was done, newest first, with any notes (costs, products).

        Args:
            task: task key or name from house_tasks.
            limit: number of entries, 1-50.
        """
        t = self._task(task)
        entries = self._history().get(t.key, [])
        tz = self.cfg.tz
        return {
            "task": t.label,
            "interval": t.interval,
            "done": [
                {
                    "on": datetime.fromisoformat(e["at"]).astimezone(tz).date().isoformat(),
                    "note": e.get("note", ""),
                }
                for e in reversed(entries[-max(1, min(limit, 50)) :])
            ],
        }

    def reminders(self, days_ahead: int = 14) -> dict[str, Any]:
        """What needs doing around the house soon: overdue, never done, and due within days_ahead.

        Args:
            days_ahead: how far ahead to look, 0-60 days.
        """
        days_ahead = max(0, min(days_ahead, 60))
        items = [
            r
            for r in self.rows()
            if r["status"] in {"overdue", "never done"}
            or (
                r["status"] in {"due soon", "ok"}
                and r["days"] is not None
                and r["days"] <= days_ahead
            )
        ]
        return {"as_of": self._today().isoformat(), "days_ahead": days_ahead, "items": items}

    def request_service(self, task: str, message: str) -> dict[str, Any]:
        """Ask the contractor for a house task to schedule service. Needs human approval.

        On approval the request goes to the outbox with the task's contact.

        Args:
            task: task key or name from house_tasks, e.g. "boiler_service".
            message: what to ask, e.g. "Can you do the yearly boiler service next week?"
                (max 1000 characters).
        """
        t = self._task(task)
        if not message.strip():
            raise ValueError("Message is empty")
        entry = {
            "kind": "service_request",
            "task": t.key,
            "to": t.contact or "(no contact on file)",
            "text": message.strip()[:1000],
            "sent_at": self.now().isoformat(),
        }
        self.outbox.append(entry)
        return {"delivered_via": "outbox", "to": entry["to"], "path": str(self.outbox.path)}
