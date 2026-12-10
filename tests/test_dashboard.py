"""The web dashboard: page, JSON API, human writes and approvals, and the browser guards."""

import json
import os
import unittest
from unittest import mock

from starlette.testclient import TestClient

from helpers import FakeHttp, call, make_app
from homestead.auth import OAuthConfig

LOCAL = "http://localhost:8080"
UI = {"X-Homestead": "1", "Content-Type": "application/json"}


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.http = FakeHttp()
        self.app, self.state, _, self.clock = make_app(self.http)
        asgi = self.app.server.streamable_http_app(stateless_http=True, host="0.0.0.0")  # noqa: S104
        self.client = TestClient(asgi, base_url=LOCAL, follow_redirects=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def post(self, path, body, headers=UI):
        return self.client.post(path, content=json.dumps(body), headers=headers)

    # ---------------------------------------------------------------- page

    def test_page_and_assets(self):
        self.assertEqual(self.client.get("/").headers["location"], "/app")
        page = self.client.get("/app")
        self.assertEqual(page.status_code, 200)
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        self.assertIn('src="/app/app.js"', page.text)
        self.assertTrue(
            self.client.get("/app/app.js").headers["content-type"].startswith("text/javascript")
        )
        self.assertIn("text/css", self.client.get("/app/app.css").headers["content-type"])
        self.assertEqual(self.client.get("/app/secrets.txt").status_code, 404)

    def test_mcp_still_works_alongside(self):
        r = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(r.status_code, 200)

    # ---------------------------------------------------------------- reads

    def test_summary(self):
        s = self.client.get("/api/summary").json()
        self.assertEqual(
            {p["name"] for p in s["config"]["pets"]}, {"Ripley", "Gamera", "Vincent", "Mothra"}
        )
        self.assertTrue(s["care"]["data"]["items"])
        self.assertEqual(s["supplies"]["data"]["items"][0]["status"], "never counted")
        self.assertEqual(s["homecoming"]["data"]["pet"], "Gamera")
        self.assertEqual(s["approvals"], [])
        self.assertFalse(s["config"]["has_movies"])

    def test_outdoor_checks_every_activity_with_one_forecast_fetch(self):
        out = self.client.get("/api/outdoor?day=today&start_hour=9&duration_hours=2").json()
        self.assertEqual(set(out["activities"]), {"kayak", "hike", "run", "dog_walk"})
        self.assertEqual(out["activities"]["kayak"]["data"]["verdict"], "GO")
        self.assertIn("sunrise", out["daylight"]["data"])
        self.assertIn("suggestions", out["trails"]["data"])
        forecasts = [u for u in self.http.gets if u.endswith("/forecast/hourly")]
        self.assertEqual(len(forecasts), 1)

    def test_outdoor_bad_numbers(self):
        self.assertEqual(self.client.get("/api/outdoor?start_hour=noon").status_code, 400)
        bad = self.client.get("/api/outdoor?day=someday").json()
        self.assertIn("error", bad["activities"]["kayak"])

    def test_garden(self):
        g = self.client.get("/api/garden").json()
        self.assertIn(g["water"]["data"]["verdict"], {"YES", "NO", "WAIT", "LIGHT"})
        self.assertIn("now", g["calendar"]["data"])

    def test_movies_without_a_token_explains(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HOMESTEAD_TMDB_TOKEN", None)
            out = self.client.get("/api/movies?search=Halloween").json()
        self.assertIn("HOMESTEAD_TMDB_TOKEN", out["error"])

    def test_movies_with_a_token(self):
        with mock.patch.dict(os.environ, {"HOMESTEAD_TMDB_TOKEN": "t"}):
            found = self.client.get("/api/movies?search=The Thing").json()
            self.assertEqual(found["data"]["results"][0]["tmdb_id"], 1091)
            self.post("/api/action", {"tool": "add_to_watchlist", "params": {"tmdb_id": 1091}})
            wl = self.client.get("/api/movies").json()
        self.assertEqual([m["title"] for m in wl["data"]["to_watch"]], ["The Thing"])

    def test_movies_include_your_tmdb_account_when_connected(self):
        acct = '{"account_id": "acct123", "access_token": "user-token"}'
        with mock.patch.dict(
            os.environ, {"HOMESTEAD_TMDB_TOKEN": "t", "HOMESTEAD_TMDB_ACCOUNT": acct}
        ):
            out = self.client.get("/api/movies").json()
            cfg = self.client.get("/api/summary").json()["config"]
        self.assertTrue(cfg["has_tmdb_account"])
        self.assertEqual(len(out["account"]["data"]["watchlist"]), 2)
        self.assertEqual(out["data"]["to_watch"], [])

    def test_outdoor_includes_air(self):
        out = self.client.get("/api/outdoor?day=today&start_hour=9&duration_hours=2").json()
        self.assertEqual(out["air"]["data"]["aqi"], "not configured")

    # ---------------------------------------------------------------- writes

    def test_logging_care_from_the_app_is_audited_as_you(self):
        r = self.post(
            "/api/action", {"tool": "log_care", "params": {"pet": "ripley", "task": "nails"}}
        )
        self.assertEqual(r.status_code, 200, r.text)
        last = self.app.audit.tail(1)[0]
        self.assertEqual(
            (last["tool"], last["actor"], last["outcome"]), ("log_care", "human-ui", "ok")
        )
        s = self.client.get("/api/summary").json()
        nails = [
            i for i in s["care"]["data"]["items"] if i["pet"] == "Ripley" and i["task"] == "nails"
        ]
        self.assertEqual(nails[0]["status"], "ok")

    def test_setting_a_care_date_from_the_app(self):
        self.post(
            "/api/action", {"tool": "log_care", "params": {"pet": "ripley", "task": "heartworm"}}
        )
        r = self.post(
            "/api/action",
            {
                "tool": "set_care_date",
                "params": {"pet": "ripley", "task": "heartworm", "done_on": "2026-09-23"},
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        s = self.client.get("/api/summary").json()
        hw = [
            i
            for i in s["care"]["data"]["items"]
            if i["pet"] == "Ripley" and i["task"] == "heartworm"
        ]
        self.assertEqual(hw[0]["next_due"], "2026-10-23")
        self.assertEqual(self.app.audit.tail(1)[0]["actor"], "human-ui")

    def test_bad_input_comes_back_as_a_message(self):
        r = self.post(
            "/api/action", {"tool": "log_care", "params": {"pet": "ghost", "task": "nails"}}
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Unknown pet", r.json()["error"])
        self.assertEqual(self.app.audit.tail(1)[0]["outcome"], "error")

    def test_only_listed_write_tools_run(self):
        for tool in (
            "notify_sitter",
            "send_sitter_packet",
            "request_reorder",
            "care_status",
            "nope",
        ):
            r = self.post("/api/action", {"tool": tool, "params": {}})
            self.assertEqual(r.status_code, 400, tool)
        self.assertFalse((self.state / "outbox.jsonl").exists())

    # ---------------------------------------------------------------- approvals

    def test_approve_from_the_app(self):
        rid = call(self.app, "notify_sitter", {"message": "Can you do Saturday?"})["request_id"]
        s = self.client.get("/api/summary").json()
        self.assertEqual([a["id"] for a in s["approvals"]], [rid])
        r = self.post(f"/api/approvals/{rid}", {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["request"]["status"], "executed")
        sent = json.loads((self.state / "outbox.jsonl").read_text())
        self.assertEqual(sent["text"], "Can you do Saturday?")
        self.assertEqual(self.app.audit.tail(1)[0]["actor"], "human-ui")
        again = self.post(f"/api/approvals/{rid}", {"decision": "approve"})
        self.assertEqual(again.status_code, 409)

    def test_deny_from_the_app(self):
        rid = call(self.app, "notify_sitter", {"message": "hi"})["request_id"]
        r = self.post(f"/api/approvals/{rid}", {"decision": "deny", "reason": "not needed"})
        self.assertEqual(r.json()["request"]["status"], "denied")
        self.assertFalse((self.state / "outbox.jsonl").exists())
        self.assertEqual(self.post(f"/api/approvals/{rid}", {"decision": "maybe"}).status_code, 400)

    def test_cli_and_app_share_one_approval_path(self):
        rid = call(self.app, "notify_sitter", {"message": "hi"})["request_id"]
        req = self.app.decide(rid, approve=True, actor="human-cli")
        self.assertEqual(req.status, "executed")
        self.assertEqual(self.app.audit.tail(1)[0]["actor"], "human-cli")

    # ---------------------------------------------------------------- browser guards

    def test_writes_need_the_header_and_json(self):
        body = {"tool": "log_care", "params": {"pet": "ripley", "task": "nails"}}
        no_header = self.post("/api/action", body, headers={"Content-Type": "application/json"})
        as_form = self.client.post(
            "/api/action", data={"tool": "log_care"}, headers={"X-Homestead": "1"}
        )
        self.assertEqual((no_header.status_code, as_form.status_code), (403, 415))
        self.assertFalse((self.state / "care_log.jsonl").exists())

    def test_other_sites_are_refused(self):
        body = {"tool": "log_care", "params": {"pet": "ripley", "task": "nails"}}
        for extra in (
            {"Origin": "https://evil.example"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "null"},
            {"Host": "evil.example:8080"},  # DNS rebinding
        ):
            r = self.post("/api/action", body, headers={**UI, **extra})
            self.assertEqual(r.status_code, 403, extra)
            g = self.client.get("/api/summary", headers=extra)
            self.assertEqual(g.status_code, 403, extra)
        self.assertFalse((self.state / "care_log.jsonl").exists())

    def test_same_origin_and_cloud_run_host_are_fine(self):
        ok = {"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"}
        self.assertEqual(self.client.get("/api/summary", headers=ok).status_code, 200)
        run = {"Host": "homestead-abc-uk.a.run.app"}
        self.assertEqual(self.client.get("/api/summary", headers=run).status_code, 200)


class NotWithOAuth(unittest.TestCase):
    def test_dashboard_is_off_when_the_service_is_public(self):
        cfg = OAuthConfig("https://hs.test", "id", "secret", frozenset({"me@example.com"}))
        app, *_ = make_app(FakeHttp(), oauth=cfg)
        asgi = app.server.streamable_http_app(stateless_http=True, host="0.0.0.0")  # noqa: S104
        with TestClient(asgi, base_url="https://hs.test") as client:
            self.assertEqual(client.get("/app").status_code, 404)
            self.assertEqual(client.get("/api/summary").status_code, 404)


if __name__ == "__main__":
    unittest.main()
