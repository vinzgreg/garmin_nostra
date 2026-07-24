"""Tests for weather.py -- the head/tailwind projection (the novel logic).

Network fetching is not exercised here; these cover the pure geometry so the
head/tailwind sign convention and loop-cancellation are pinned down.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from weather import _bearing, _headwind, compute_weather  # noqa: E402

# A straight northbound leg (latitude increasing, longitude fixed).
_NORTH = [(48.00 + i * 0.001, 11.60) for i in range(20)]
# An out-and-back: north then straight back south over the same line.
_LOOP = _NORTH + _NORTH[::-1]


def test_bearing_cardinals():
    assert abs(_bearing(48.0, 11.6, 48.1, 11.6) - 0.0) < 1.0     # due north
    assert abs(_bearing(48.0, 11.6, 48.0, 11.7) - 90.0) < 1.0    # due east


def test_headwind_when_wind_from_ahead():
    # Riding north into a wind coming FROM the north (0 deg) -> headwind.
    net, frac, label = _headwind(_NORTH, wind_from_deg=0.0, wind_speed_kmh=20.0)
    assert net > 15                # most of the 20 km/h opposes travel
    assert frac > 0.9             # nearly all distance into the wind
    assert label == "headwind"


def test_tailwind_when_wind_from_behind():
    # Riding north with wind coming FROM the south (180 deg) -> tailwind.
    net, frac, label = _headwind(_NORTH, wind_from_deg=180.0, wind_speed_kmh=20.0)
    assert net < -15
    assert label == "tailwind"


def test_crosswind_is_not_head_or_tail():
    # Wind from the east (90 deg) across a northbound leg -> crosswind, ~0 net.
    net, frac, label = _headwind(_NORTH, wind_from_deg=90.0, wind_speed_kmh=20.0)
    assert abs(net) < 2
    assert label == "crosswind"


def test_loop_cancels_to_mixed():
    # Out-and-back in a strong wind: the two legs cancel to ~0 net, but a large
    # share of distance was still spent into the wind -> "mixed", not a lie.
    net, frac, label = _headwind(_LOOP, wind_from_deg=0.0, wind_speed_kmh=20.0)
    assert abs(net) < 2
    assert label == "mixed"


def test_calm_wind_labelled_calm():
    net, frac, label = _headwind(_NORTH, wind_from_deg=0.0, wind_speed_kmh=2.0)
    assert label == "calm"


def test_compute_weather_skips_without_coordinates():
    # No location -> no API call, no row.
    assert compute_weather(None, None, "2026-07-24T06:50:49") is None


def test_compute_weather_skips_on_bad_time():
    assert compute_weather(48.0, 11.6, "not-a-timestamp") is None
