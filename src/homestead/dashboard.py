"""Web dashboard: a page at /app and a small JSON API under /api, served by the same
process as MCP.

Mounted only when the service is IAM-gated (no OAuth). These routes skip MCP's own auth,
so Cloud Run IAM, you through `gcloud run services proxy`, is their only gate. With
OAuth on the service is public, and the dashboard stays off.

Browser safety. The proxy attaches your identity to everything sent to localhost:8080, so
any page open in your browser could try to call it:
  * cross-site requests are refused (Sec-Fetch-Site, Origin);
  * changes need POST + JSON + an X-Homestead header, which another site can't send
    without a CORS preflight that this server never approves;
  * the Host must be localhost or the service's own host (DNS rebinding);
  * the page has a strict Content-Security-Policy and renders all data as text.

Reads aren't audited (the dashboard reads on every refresh). Writes run as WRITE tools
and approvals go through App.decide, both audited with actor "human-ui".
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from homestead.approvals import ApprovalError
from homestead.http import UpstreamError
from homestead.policy import PolicyError

if TYPE_CHECKING:
    from homestead.config import HouseholdConfig
    from homestead.server import App

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
ASSETS = {"app.css": "text/css", "app.js": "text/javascript"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
ACTOR = "human-ui"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

# Dashboard buttons may run these WRITE tools. Anything else is refused, and App.run_as_human
# refuses any tool not registered at WRITE, so policy can't widen this.
UI_WRITES = {
    "log_care",
    "set_care_date",
    "record_vaccine",
    "log_vet_visit",
    "log_weight",
    "record_stock",
    "check_off_homecoming",
    "log_watering",
    "add_to_watchlist",
    "mark_watched",
    "remove_from_watchlist",
}


def _json(obj: Any, status: int = 200) -> Response:
    return Response(
        json.dumps(obj, default=str),
        status_code=status,
        media_type="application/json",
        headers=SECURITY_HEADERS,
    )


def _host_of(value: str) -> str | None:
    """'localhost:8080' -> 'localhost'; 'http://x.run.app' -> 'x.run.app'."""
    if not value:
        return None
    parsed = urlparse(value if "://" in value else f"//{value}")
    return parsed.hostname


def blocked(request: Request, write: bool) -> Response | None:
    """None if the request looks like it came from the dashboard itself."""
    host = _host_of(request.headers.get("host", ""))
    if host and host not in LOCAL_HOSTS and not host.endswith(".run.app"):
        return _json({"error": "unexpected host"}, 403)
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        return _json({"error": "cross-site request refused"}, 403)
    origin = request.headers.get("origin")
    if origin and origin != "null":
        o = _host_of(origin)
        if o not in LOCAL_HOSTS and not (o or "").endswith(".run.app"):
            return _json({"error": "cross-origin request refused"}, 403)
    elif origin == "null":
        return _json({"error": "opaque origin refused"}, 403)
    if write:
        if request.headers.get("x-homestead") != "1":
            return _json({"error": "missing X-Homestead header"}, 403)
        if not request.headers.get("content-type", "").startswith("application/json"):
            return _json({"error": "send JSON"}, 415)
    return None


def _safe(fn: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
    """Run a read so one failing section doesn't sink the page."""
    try:
        return {"data": fn(**kwargs)}
    except (ValueError, UpstreamError) as exc:
        return {"error": str(exc)}
    except Exception:  # unexpected: keep details in the server log
        log.exception("dashboard read failed: %s", getattr(fn, "__name__", fn))
        return {"error": "Something went wrong reading this"}


def _config_view(cfg: HouseholdConfig) -> dict[str, Any]:
    return {
        "timezone": cfg.timezone,
        "location": cfg.home.name,
        "activities": [{"key": a.key, "label": a.label} for a in cfg.activities.values()],
        "pets": [{"key": p.key, "name": p.name, "species": p.species} for p in cfg.pets.values()],
        "supplies": [
            {"key": s.key, "label": s.label, "unit": s.unit} for s in cfg.supplies.values()
        ],
        "beds": list(cfg.garden.beds) if cfg.garden else [],
        "has_garden": cfg.garden is not None,
        "has_trails": bool(cfg.trails),
        "has_tides": cfg.tides is not None,
        "has_homecoming": cfg.homecoming is not None,
        "has_movies": bool(os.environ.get("HOMESTEAD_TMDB_TOKEN")),
        "has_tmdb_account": bool(os.environ.get("HOMESTEAD_TMDB_ACCOUNT")),
    }


def mount_dashboard(app: App, cfg: HouseholdConfig) -> None:
    server = app.server
    fns = {name: t.fn for name, t in app.registry.tools.items()}

    def route(path: str, methods: list[str], write: bool = False):
        def wrap(handler):
            async def guarded(request: Request) -> Response:
                denied = blocked(request, write)
                return denied or await handler(request)

            guarded.__name__ = handler.__name__
            server.custom_route(path, methods=methods, include_in_schema=False)(guarded)
            return handler

        return wrap

    # ------------------------------------------------------------------ page

    @route("/", ["GET"])
    async def root(request: Request) -> Response:
        return RedirectResponse("/app", status_code=302)

    @route("/app", ["GET"])
    async def page(request: Request) -> Response:
        html = (WEB_DIR / "index.html").read_text("utf-8")
        return Response(
            html,
            media_type="text/html",
            headers={**SECURITY_HEADERS, "Content-Security-Policy": CSP, "X-Frame-Options": "DENY"},
        )

    @route("/app/{asset}", ["GET"])
    async def asset(request: Request) -> Response:
        name = request.path_params["asset"]
        if name not in ASSETS:
            return _json({"error": "not found"}, 404)
        return Response(
            (WEB_DIR / name).read_bytes(), media_type=ASSETS[name], headers=SECURITY_HEADERS
        )

    # ------------------------------------------------------------------ reads

    def summary() -> dict[str, Any]:
        pets = list(cfg.pets.values())
        out: dict[str, Any] = {
            "config": _config_view(cfg),
            "reminders": _safe(fns["reminders"], days_ahead=14),
            "care": _safe(fns["care_status"]),
            "vet": _safe(fns["vet_status"]),
            "weights": {p.key: _safe(fns["weight_history"], pet=p.key) for p in pets},
            "approvals": [
                {
                    "id": r.id,
                    "tool": r.tool,
                    "params": r.params,
                    "created_at": r.created_at,
                    "expires_at": r.expires_at,
                }
                for r in app.approvals.list("pending")
            ],
            "activity": list(reversed(app.audit.tail(40))),
        }
        if cfg.supplies:
            out["supplies"] = _safe(fns["supplies_status"])
        if cfg.homecoming:
            out["homecoming"] = _safe(fns["homecoming_plan"])
        return out

    @route("/api/summary", ["GET"])
    async def api_summary(request: Request) -> Response:
        return _json(await anyio.to_thread.run_sync(summary))

    @route("/api/outdoor", ["GET"])
    async def api_outdoor(request: Request) -> Response:
        q = request.query_params
        try:
            day = q.get("day", "today")
            start = int(q.get("start_hour", "8"))
            hours = int(q.get("duration_hours", "2"))
        except ValueError:
            return _json({"error": "start_hour and duration_hours must be numbers"}, 400)

        def gather() -> dict[str, Any]:
            out: dict[str, Any] = {
                "activities": {
                    key: _safe(
                        fns["check_conditions"],
                        activity=key,
                        day=day,
                        start_hour=start,
                        duration_hours=hours,
                    )
                    for key in cfg.activities
                },
                "daylight": _safe(fns["daylight"], day=day),
                "air": _safe(fns["air_quality"], day=day),
            }
            if cfg.trails:
                out["trails"] = _safe(
                    fns["suggest_trails"], day=day, start_hour=start, duration_hours=hours
                )
            if cfg.tides:
                out["tides"] = _safe(fns["tides"], day=day)
            return out

        return _json(await anyio.to_thread.run_sync(gather))

    @route("/api/garden", ["GET"])
    async def api_garden(request: Request) -> Response:
        def gather() -> dict[str, Any]:
            return {
                "water": _safe(fns["water_today"]),
                "calendar": _safe(fns["planting_calendar"], weeks_ahead=6),
            }

        return _json(await anyio.to_thread.run_sync(gather))

    @route("/api/movies", ["GET"])
    async def api_movies(request: Request) -> Response:
        q = request.query_params
        if q.get("search"):
            result = await anyio.to_thread.run_sync(
                lambda: _safe(fns["search_movies"], query=q["search"][:100])
            )
        elif q.get("picks"):
            kwargs = {k: q[k][:40] for k in ("subgenre", "decade") if q.get(k)}
            result = await anyio.to_thread.run_sync(lambda: _safe(fns["horror_picks"], **kwargs))
        else:

            def both() -> dict[str, Any]:
                out = _safe(fns["watchlist"], include_watched=True)
                if os.environ.get("HOMESTEAD_TMDB_ACCOUNT"):
                    out["account"] = _safe(fns["tmdb_lists"])
                return out

            result = await anyio.to_thread.run_sync(both)
        return _json(result)

    # ------------------------------------------------------------------ writes

    @route("/api/action", ["POST"], write=True)
    async def api_action(request: Request) -> Response:
        try:
            body = await request.json()
            tool, params = body["tool"], body.get("params") or {}
            if tool not in UI_WRITES or not isinstance(params, dict):
                raise KeyError(tool)
        except (ValueError, KeyError, TypeError):
            return _json({"error": "unknown action"}, 400)
        try:
            result = await anyio.to_thread.run_sync(lambda: app.run_as_human(tool, params, ACTOR))
        except (ValueError, TypeError, UpstreamError, PolicyError) as exc:
            return _json({"error": str(exc)}, 400)
        return _json({"ok": True, "result": result})

    @route("/api/approvals/{request_id}", ["POST"], write=True)
    async def api_decide(request: Request) -> Response:
        request_id = request.path_params["request_id"]
        try:
            body = await request.json()
            decision = body["decision"]
            if decision not in {"approve", "deny"}:
                raise ValueError
            reason = str(body.get("reason", ""))[:280]
        except (ValueError, KeyError, TypeError):
            return _json({"error": "decision must be approve or deny"}, 400)
        try:
            req = await anyio.to_thread.run_sync(
                lambda: app.decide(request_id, decision == "approve", ACTOR, reason)
            )
        except ApprovalError as exc:
            return _json({"error": str(exc)}, 409)
        return _json({"ok": req.status in {"executed", "denied"}, "request": vars(req)})
