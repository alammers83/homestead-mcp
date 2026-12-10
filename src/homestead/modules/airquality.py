"""Air quality and pollen for the configured location.

Keys come from the environment (Secret Manager in prod). Without one the check is
skipped and the tools say so; it never blocks a verdict.
  * HOMESTEAD_GOOGLE_MAPS_API_KEY - a Google Maps Platform key with the Air Quality
    and Pollen APIs enabled. Covers both: air quality as the US EPA AQI (current
    conditions plus hourly forecast, up to 96 hours out) and the pollen forecast.
  * HOMESTEAD_AIRNOW_API_KEY - EPA AirNow, used for air quality only when there's no
    Maps key. https://docs.airnowapi.org/account/request/
  * HOMESTEAD_POLLEN_API_KEY - an older pollen-only Google key, if there's no Maps key.
Google keys are sent in the X-Goog-Api-Key header, so they never appear in a URL.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from homestead.config import AirQuality
from homestead.http import HttpClient

AIRNOW_BASE = "https://www.airnowapi.org/aq"
POLLEN_URL = "https://pollen.googleapis.com/v1/forecast:lookup"
GOOGLE_AQ_BASE = "https://airquality.googleapis.com/v1"
AIRNOW_KEY_ENV = "HOMESTEAD_AIRNOW_API_KEY"
POLLEN_KEY_ENV = "HOMESTEAD_POLLEN_API_KEY"
MAPS_KEY_ENV = "HOMESTEAD_GOOGLE_MAPS_API_KEY"
GOOGLE_AQ_HORIZON = timedelta(hours=96)  # forecast:lookup refuses periods past this
US_EPA = "usa_epa"

# Lower AQI bound for each EPA category number; AirNow sometimes reports only the category.
_CATEGORY_FLOOR = {1: 0, 2: 51, 3: 101, 4: 151, 5: 201, 6: 301}


@dataclass(frozen=True)
class AqiReading:
    pollutant: str
    aqi: int
    category: str
    kind: str  # "forecast" | "observed"


@dataclass(frozen=True)
class PollenReading:
    plant: str
    index: int  # Universal Pollen Index 0-5
    category: str


def parse_airnow(
    payload: list[dict[str, Any]], kind: str, day: date | None = None
) -> list[AqiReading]:
    readings = []
    for row in payload or []:
        if day is not None and str(row.get("DateForecast", "")).strip() != day.isoformat():
            continue
        cat = row.get("Category") or {}
        aqi = int(row.get("AQI", -1))
        if aqi < 0:
            aqi = _CATEGORY_FLOOR.get(int(cat.get("Number", 0)), -1)
        if aqi < 0:
            continue
        readings.append(
            AqiReading(str(row.get("ParameterName", "?")), aqi, str(cat.get("Name", "")), kind)
        )
    return readings


def parse_google_index(indexes: list[dict[str, Any]], kind: str) -> AqiReading | None:
    """The US EPA entry from a Google Air Quality `indexes` list (needs LOCAL_AQI)."""
    for idx in indexes or []:
        if idx.get("code") == US_EPA and isinstance(idx.get("aqi"), int):
            return AqiReading(
                str(idx.get("dominantPollutant", "?")),
                idx["aqi"],
                str(idx.get("category", "")),
                kind,
            )
    return None


def google_forecast_peak(payload: dict[str, Any], tz: tzinfo) -> AqiReading | None:
    """Worst hour of a forecast:lookup reply, labeled with its local time."""
    worst: AqiReading | None = None
    for hour in payload.get("hourlyForecasts") or []:
        r = parse_google_index(hour.get("indexes"), "forecast")
        if r and (worst is None or r.aqi > worst.aqi):
            when = datetime.fromisoformat(hour["dateTime"].replace("Z", "+00:00")).astimezone(tz)
            worst = AqiReading(
                r.pollutant, r.aqi, r.category, f"forecast peak, {when:%-I%p}".lower()
            )
    return worst


def parse_pollen(payload: dict[str, Any], day: date) -> list[PollenReading]:
    for info in payload.get("dailyInfo") or []:
        d = info.get("date") or {}
        if (d.get("year"), d.get("month"), d.get("day")) != (day.year, day.month, day.day):
            continue
        out = []
        for t in info.get("pollenTypeInfo") or []:
            idx = t.get("indexInfo")
            if idx:  # absent out of season
                out.append(
                    PollenReading(
                        str(t.get("displayName", t.get("code", "?"))),
                        int(idx.get("value", 0)),
                        str(idx.get("category", "")),
                    )
                )
        return out
    return []


def air_findings(
    aqi: list[AqiReading] | None, pollen: list[PollenReading] | None, limits: AirQuality
) -> list[tuple[str, str]]:
    """(status, reason) pairs. None means 'not checked'; [] means 'checked, nothing reported'."""
    out: list[tuple[str, str]] = []
    if aqi:
        worst = max(aqi, key=lambda r: r.aqi)
        label = f"air quality {worst.aqi} AQI ({worst.category}, {worst.pollutant}, {worst.kind})"
        if worst.aqi >= limits.no_go_aqi:
            out.append(("NO_GO", label))
        elif worst.aqi >= limits.caution_aqi:
            out.append(("CAUTION", f"{label}; hard on dogs and sensitive lungs"))
    if pollen:
        worst_p = max(pollen, key=lambda r: r.index)
        if worst_p.index >= limits.pollen_caution_index:
            out.append(
                (
                    "CAUTION",
                    f"{worst_p.plant} pollen {worst_p.category.lower()} ({worst_p.index}/5)",
                )
            )
    return out


class AirData:
    def __init__(self, http: HttpClient) -> None:
        self.http = http

    @staticmethod
    def aqi_source() -> str | None:
        if os.environ.get(MAPS_KEY_ENV):
            return "Google Air Quality"
        if os.environ.get(AIRNOW_KEY_ENV):
            return "EPA AirNow"
        return None

    @classmethod
    def has_aqi(cls) -> bool:
        return cls.aqi_source() is not None

    @staticmethod
    def _pollen_key() -> str | None:
        return os.environ.get(MAPS_KEY_ENV) or os.environ.get(POLLEN_KEY_ENV)

    @classmethod
    def has_pollen(cls) -> bool:
        return bool(cls._pollen_key())

    def aqi(
        self,
        lat: float,
        lon: float,
        day: date,
        today: date,
        tz: tzinfo | None = None,
        now: datetime | None = None,
    ) -> list[AqiReading]:
        if os.environ.get(MAPS_KEY_ENV):
            if tz is None or now is None:
                raise ValueError("Google air quality needs the local time zone and time")
            return self._google_aqi(lat, lon, day, today, tz, now)
        return self._airnow_aqi(lat, lon, day, today)

    def _google_aqi(
        self, lat: float, lon: float, day: date, today: date, tz: tzinfo, now: datetime
    ) -> list[AqiReading]:
        headers = {"X-Goog-Api-Key": os.environ[MAPS_KEY_ENV]}
        body: dict[str, Any] = {
            "location": {"latitude": lat, "longitude": lon},
            "extraComputations": ["LOCAL_AQI"],
            "universalAqi": False,
        }
        readings: list[AqiReading] = []
        if day == today:
            current = self.http.post_json_read(
                f"{GOOGLE_AQ_BASE}/currentConditions:lookup", body, headers
            )
            r = parse_google_index(current.get("indexes"), "now")
            if r:
                readings.append(r)
        # The rest of that local day, within what the forecast covers.
        day_start = datetime(day.year, day.month, day.day, tzinfo=tz)
        next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        start = max(day_start, next_hour)
        end = min(day_start + timedelta(hours=23), now + GOOGLE_AQ_HORIZON - timedelta(hours=1))
        if start <= end:
            fmt = "%Y-%m-%dT%H:00:00Z"
            period = {
                "startTime": start.astimezone(UTC).strftime(fmt),
                "endTime": end.astimezone(UTC).strftime(fmt),
            }
            forecast = self.http.post_json_read(
                f"{GOOGLE_AQ_BASE}/forecast:lookup",
                {**body, "period": period, "pageSize": 24},
                headers,
            )
            peak = google_forecast_peak(forecast, tz)
            if peak:
                readings.append(peak)
        return readings

    def _airnow_aqi(self, lat: float, lon: float, day: date, today: date) -> list[AqiReading]:
        key = os.environ[AIRNOW_KEY_ENV]
        common = {
            "format": "application/json",
            "latitude": lat,
            "longitude": lon,
            "distance": 25,
            "API_KEY": key,
        }
        readings = parse_airnow(
            self.http.get_json(
                f"{AIRNOW_BASE}/forecast/latLong/", {**common, "date": day.isoformat()}
            ),
            "forecast",
            day,
        )
        if day == today:
            readings += parse_airnow(
                self.http.get_json(f"{AIRNOW_BASE}/observation/latLong/current/", common),
                "observed",
            )
        return readings

    def pollen(self, lat: float, lon: float, day: date, today: date) -> list[PollenReading]:
        days_ahead = (day - today).days
        if not 0 <= days_ahead <= 4:
            return []
        payload = self.http.get_json(
            POLLEN_URL,
            {
                "location.latitude": lat,
                "location.longitude": lon,
                "days": days_ahead + 1,
                "plantsDescription": "false",
            },
            headers={"X-Goog-Api-Key": self._pollen_key() or ""},
        )
        return parse_pollen(payload, day)
