"""Pack care: recurring care tasks per pet, a care log, and an approval-gated sitter message."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from homestead.config import HouseholdConfig, Pet
from homestead.dates import past_day
from homestead.http import HttpClient
from homestead.store import JsonlStore

SITTER_WEBHOOK_ENV = "HOMESTEAD_SITTER_WEBHOOK"  # injected from Secret Manager in prod


def find_pet(cfg: HouseholdConfig, pet: str) -> Pet:
    """Look a pet up by key or name, case-insensitively."""
    key = pet.strip().lower()
    for p in cfg.pets.values():
        if key in {p.key.lower(), p.name.lower()}:
            return p
    raise ValueError(f"Unknown pet {pet!r}. Options: {[p.name for p in cfg.pets.values()]}")


class PackTools:
    def __init__(self, cfg: HouseholdConfig, state_dir: Path, http: HttpClient, now) -> None:
        self.cfg = cfg
        self.log = JsonlStore(state_dir / "care_log.jsonl")
        self.outbox = JsonlStore(state_dir / "outbox.jsonl")
        self.http = http
        self.now = now

    # ------------------------------------------------------------------ helpers

    def _last_done(self) -> dict[tuple[str, str], datetime]:
        """Latest time each (pet, task) was done.

        The log is append-only, so a correction (from set_care_date) is a new line that
        voids the earlier lines for that task dated after it; the voided lines stay in the
        file for the record.
        """
        history: dict[tuple[str, str], list[datetime]] = {}
        for e in self.log.entries():
            at = datetime.fromisoformat(e["at"])
            key = (e["pet"], e["task"])
            if e.get("correction"):
                history[key] = [d for d in history.get(key, []) if d <= at]
            history.setdefault(key, []).append(at)
        return {k: max(v) for k, v in history.items() if v}

    def _pet(self, pet: str) -> Pet:
        return find_pet(self.cfg, pet)

    def due_between(self, start: date, end: date) -> list[dict[str, Any]]:
        """Care tasks falling due from start to end inclusive (for the sitter packet)."""
        last = self._last_done()
        tz = self.cfg.tz
        out = []
        for p in self.cfg.pets.values():
            for c in p.care:
                done = last.get((p.key, c.key))
                if done is None:
                    out.append({"pet": p.name, "task": c.label, "due": "not logged yet; ask"})
                    continue
                due = done.astimezone(tz).date() + timedelta(days=c.every_days)
                due = max(due, start)  # already overdue: it's due on day one
                while due <= end:
                    out.append({"pet": p.name, "task": c.label, "due": due.isoformat()})
                    due += timedelta(days=c.every_days)
        return sorted(out, key=lambda i: (i["due"], i["pet"]))

    def deliver(self, text: str) -> dict[str, Any]:
        """Send text to the sitter. Only ever called from approval-tier tools."""
        payload = {"to": self.cfg.sitter.name, "text": text, "sent_at": self.now().isoformat()}
        if self.cfg.sitter.channel == "webhook":
            url = os.environ.get(SITTER_WEBHOOK_ENV)
            if not url:
                raise RuntimeError(f"{SITTER_WEBHOOK_ENV} is not set")
            status = self.http.post_json(url, payload)
            return {"delivered_via": "webhook", "http_status": status}
        self.outbox.append(payload)
        return {"delivered_via": "outbox", "path": str(self.outbox.path)}

    # ------------------------------------------------------------------ tools

    def list_pets(self) -> dict[str, Any]:
        """List the pets in the household and their recurring care tasks."""
        return {
            "pets": [
                {
                    "key": p.key,
                    "name": p.name,
                    "species": p.species,
                    "care": [
                        {"task": c.key, "label": c.label, "every_days": c.every_days}
                        for c in p.care
                    ],
                }
                for p in self.cfg.pets.values()
            ]
        }

    def care_status(self, pet: str = "") -> dict[str, Any]:
        """Show what's due or overdue. Leave pet empty for the whole household.

        Args:
            pet: pet name or key; empty for everyone.
        """
        pets = [self._pet(pet)] if pet else list(self.cfg.pets.values())
        now = self.now()
        last = self._last_done()
        items = []
        for p in pets:
            for c in p.care:
                done = last.get((p.key, c.key))
                due = (done + timedelta(days=c.every_days)) if done else None
                overdue_days = (now - due).days if due and now > due else 0
                items.append(
                    {
                        "pet": p.name,
                        "task": c.key,
                        "label": c.label,
                        "last_done": done.isoformat() if done else None,
                        "next_due": due.date().isoformat() if due else "never logged",
                        "status": "never logged"
                        if not done
                        else ("overdue" if now > due else "ok"),
                        "days_overdue": overdue_days,
                    }
                )
        items.sort(
            key=lambda i: (
                {"overdue": 0, "never logged": 1, "ok": 2}[i["status"]],
                -i["days_overdue"],
            )
        )
        return {"as_of": now.isoformat(), "items": items}

    def log_care(self, pet: str, task: str, note: str = "") -> dict[str, Any]:
        """Record that a care task was done just now (e.g. heartworm pill, litter, nail trim).

        Args:
            pet: pet name or key.
            task: task key from list_pets.
            note: optional short note.
        """
        p = self._pet(pet)
        if task not in {c.key for c in p.care}:
            raise ValueError(f"{p.name} has no task {task!r}. Options: {[c.key for c in p.care]}")
        entry = {"pet": p.key, "task": task, "at": self.now().isoformat(), "note": note[:280]}
        return {"logged": self.log.append(entry)}

    def set_care_date(self, pet: str, task: str, done_on: str, note: str = "") -> dict[str, Any]:
        """Set when a care task was last done, e.g. to fix a date or record one you forgot.

        Anything logged for this task after that date is set aside (kept in the log, but
        no longer counted), so the next due date is figured from the date you give.

        Args:
            pet: pet name or key.
            task: task key from list_pets.
            done_on: the day it was actually done: "today", "yesterday", or YYYY-MM-DD.
            note: optional short note.
        """
        p = self._pet(pet)
        if task not in {c.key for c in p.care}:
            raise ValueError(f"{p.name} has no task {task!r}. Options: {[c.key for c in p.care]}")
        tz = self.cfg.tz
        day = past_day(done_on, self.now().astimezone(tz).date())
        at = datetime(
            day.year, day.month, day.day, 12, tzinfo=tz
        )  # midday: the date is what counts
        voided = [
            e["at"]
            for e in self.log.entries()
            if (e["pet"], e["task"]) == (p.key, task) and datetime.fromisoformat(e["at"]) > at
        ]
        entry = {
            "pet": p.key,
            "task": task,
            "at": at.isoformat(),
            "note": note[:280],
            "correction": True,
            "recorded_at": self.now().isoformat(),
        }
        self.log.append(entry)
        return {"pet": p.name, "task": task, "last_done": day.isoformat(), "set_aside": voided}

    def notify_sitter(self, message: str) -> dict[str, Any]:
        """Send a message to the pet sitter. Requires human approval before it is delivered.

        Args:
            message: the message text (max 1000 characters).
        """
        if not message.strip():
            raise ValueError("Message is empty")
        return self.deliver(message.strip()[:1000])
