"""Single-sample weather + head/tailwind for one activity, at sync time.

Best-effort and self-contained by design. One Open-Meteo call per outdoor
activity (no API key, no retry, no backfill), and *any* failure -- missing
coordinates, the API being down, a bad response, an unparseable track --
returns ``None`` so the caller simply skips it. Weather must never break or
slow a sync.

The head/tailwind assessment uses a single ride-representative wind vector
(one hourly sample at the ride's start) projected against the recorded track's
segment bearings. That is deliberately coarse: Open-Meteo's wind is a ~10 km
hourly grid at 10 m height, so this answers "was this ride into the wind
overall", not "how many watts the wind cost". On a loop the head and tail legs
cancel to roughly zero net -- reported honestly as ``mixed`` rather than a
fake headwind.
"""
from __future__ import annotations

import io
import logging
import math
from datetime import datetime, timezone

import requests

logger = logging.getLogger(__name__)

# Bump if the stored shape changes (parallels insights' SCHEMA_VERSION).
SCHEMA_VERSION = 1

_API_URL = "https://api.open-meteo.com/v1/forecast"
_TIMEOUT_S = 8
_HOURLY_FIELDS = (
    "temperature_2m,precipitation,rain,snowfall,weathercode,"
    "windspeed_10m,winddirection_10m"
)

# Below this wind speed (km/h) the ride is "calm" regardless of geometry --
# projecting a near-zero wind onto bearings is noise, not a headwind.
_CALM_KMH = 5.0
# Net head/tailwind component (km/h) below which we don't claim a direction.
_NET_KMH = 2.0
# FIT stores position as semicircles; this converts to degrees.
_SEMICIRCLE_TO_DEG = 180.0 / 2**31
_EARTH_RADIUS_M = 6_371_000.0


def compute_weather(
    lat: float | None,
    lon: float | None,
    start_time_utc,
    *,
    gpx_bytes: bytes | None = None,
    fit_bytes: bytes | None = None,
) -> dict | None:
    """Fetch weather for one activity and derive its head/tailwind, or None.

    Returns a dict ready for ``ActivityStore.save_weather`` on success, or
    ``None`` if the activity can't be located in space/time or anything at all
    goes wrong. Never raises -- a weather failure is not an activity failure.
    """
    try:
        when = _as_utc(start_time_utc)
        if when is None:
            return None

        # The track is parsed once and reused: for head/tailwind below, and as
        # a fallback location when the activity row has no start_lat/start_lon
        # (many outdoor activities have a track but an unset start coordinate).
        points = _track_latlons(gpx_bytes, fit_bytes)
        if (lat is None or lon is None) and points:
            lat, lon = points[0]
        if lat is None or lon is None:
            return None

        obs = _fetch_hourly(float(lat), float(lon), when)
        if obs is None:
            return None

        headwind_kmh = headwind_fraction = wind_relation = None
        wind_speed = obs["wind_speed_kmh"]
        if wind_speed is not None and points and len(points) >= 2:
            headwind_kmh, headwind_fraction, wind_relation = _headwind(
                points, obs["wind_direction_deg"], wind_speed
            )

        return {
            "schema_version": SCHEMA_VERSION,
            "temperature_c": obs["temperature_c"],
            "precipitation_mm": obs["precipitation_mm"],
            "rain_mm": obs["rain_mm"],
            "snowfall_cm": obs["snowfall_cm"],
            "weather_code": obs["weather_code"],
            "wind_speed_kmh": wind_speed,
            "wind_direction_deg": obs["wind_direction_deg"],
            "headwind_kmh": headwind_kmh,
            "headwind_fraction": headwind_fraction,
            "wind_relation": wind_relation,
        }
    except Exception as exc:  # never let weather break a sync
        logger.warning("Weather: skipped (%s)", exc)
        return None


def _as_utc(value) -> datetime | None:
    """Coerce a datetime or ISO string to a tz-aware UTC datetime, or None."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fetch_hourly(lat: float, lon: float, when: datetime) -> dict | None:
    """One Open-Meteo call; return the hour nearest ``when``, or None."""
    params = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "start_date": when.date().isoformat(),
        "end_date": when.date().isoformat(),
        "hourly": _HOURLY_FIELDS,
        "timezone": "UTC",
        "windspeed_unit": "kmh",  # matches the rest of the pipeline's km/h
    }
    resp = requests.get(_API_URL, params=params, timeout=_TIMEOUT_S)
    resp.raise_for_status()
    hourly = resp.json().get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        return None

    idx = _nearest_hour_index(times, when)
    if idx is None:
        return None

    def at(field):
        col = hourly.get(field)
        return col[idx] if col and idx < len(col) else None

    return {
        "temperature_c": at("temperature_2m"),
        "precipitation_mm": at("precipitation"),
        "rain_mm": at("rain"),
        "snowfall_cm": at("snowfall"),
        "weather_code": at("weathercode"),
        "wind_speed_kmh": at("windspeed_10m"),
        "wind_direction_deg": at("winddirection_10m"),
    }


def _nearest_hour_index(times: list[str], when: datetime) -> int | None:
    """Index of the hourly timestamp closest to ``when`` (exact hit preferred)."""
    exact = when.strftime("%Y-%m-%dT%H:00")
    if exact in times:
        return times.index(exact)
    best_idx = best_delta = None
    for i, t in enumerate(times):
        try:
            ts = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        delta = abs((ts - when).total_seconds())
        if best_delta is None or delta < best_delta:
            best_idx, best_delta = i, delta
    return best_idx


def _headwind(
    points: list[tuple[float, float]], wind_from_deg: float, wind_speed_kmh: float
) -> tuple[float | None, float | None, str | None]:
    """Distance-weighted head/tailwind (km/h), headwind fraction, and a label.

    ``wind_from_deg`` is the meteorological direction the wind blows *from*.
    The component along the direction of travel is
    ``wind_speed * cos(wind_from - travel_bearing)`` -- positive into the wind
    (headwind), negative with it (tailwind).
    """
    total_d = head_sum = head_d = tail_d = 0.0
    for (lat1, lon1), (lat2, lon2) in zip(points, points[1:]):
        d = _haversine(lat1, lon1, lat2, lon2)
        if d < 1.0:  # skip GPS jitter between near-identical fixes
            continue
        bearing = _bearing(lat1, lon1, lat2, lon2)
        comp = wind_speed_kmh * math.cos(math.radians(wind_from_deg - bearing))
        head_sum += comp * d
        total_d += d
        if comp > _CALM_KMH:
            head_d += d
        elif comp < -_CALM_KMH:
            tail_d += d

    if total_d <= 0:
        return None, None, None

    net = head_sum / total_d
    head_frac = head_d / total_d
    tail_frac = tail_d / total_d

    if wind_speed_kmh < _CALM_KMH:
        label = "calm"
    elif net > _NET_KMH:
        label = "headwind"
    elif net < -_NET_KMH:
        label = "tailwind"
    elif head_frac > 0.25 and tail_frac > 0.25:
        label = "mixed"  # loop/out-and-back: legs cancel
    else:
        label = "crosswind"

    return round(net, 1) + 0.0, round(head_frac, 3), label  # + 0.0 avoids -0.0


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _track_latlons(
    gpx_bytes: bytes | None, fit_bytes: bytes | None
) -> list[tuple[float, float]] | None:
    """Extract [(lat, lon), ...] from GPX (preferred) or FIT bytes, or None."""
    if gpx_bytes:
        pts = _latlons_from_gpx(gpx_bytes)
        if pts:
            return pts
    if fit_bytes:
        return _latlons_from_fit(fit_bytes)
    return None


def _latlons_from_gpx(gpx_bytes: bytes) -> list[tuple[float, float]] | None:
    try:
        import gpxpy

        gpx = gpxpy.parse(io.BytesIO(gpx_bytes))
    except Exception:
        return None
    pts = [
        (pt.latitude, pt.longitude)
        for track in gpx.tracks
        for seg in track.segments
        for pt in seg.points
        if pt.latitude is not None and pt.longitude is not None
    ]
    return pts or None


def _latlons_from_fit(fit_bytes: bytes) -> list[tuple[float, float]] | None:
    try:
        import fitparse

        fit = fitparse.FitFile(io.BytesIO(fit_bytes))
        records = fit.get_messages("record")
    except Exception:
        return None
    pts = []
    for record in records:
        data = {f.name: f.value for f in record}
        lat, lon = data.get("position_lat"), data.get("position_long")
        if lat is None or lon is None:
            continue
        pts.append((lat * _SEMICIRCLE_TO_DEG, lon * _SEMICIRCLE_TO_DEG))
    return pts or None
