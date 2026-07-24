#!/usr/bin/env python3
"""Time-bounded weather backfill for recent outdoor cycling activities.

Usage (inside the garmin-nostra container):
    python3 /app/scripts/backfill_weather.py /app/config.toml \
        [--minutes 20] [--days 90] [--dry-run] [--limit N]

Walks outdoor cycling activities from the last N days (default 90) newest
first -- this week, then the week before, and so on -- and fills
activity_weather for any that don't have a row yet. Stops cleanly once a
wall-clock budget (default 20 min) is spent, so it never runs away; just
re-run to pick up where it left off (rows already present are skipped).

Scope is deliberately narrow and matches the sync-time feature's data source:

* Only the last N days, because that is the window Open-Meteo's free forecast
  endpoint (the one src/weather.py uses) still serves hourly history for.
  Older activities would need the ERA5 archive endpoint and are out of scope.
* Only *outdoor* cycling -- a cycling-family type AND a recorded GPS track.
  Indoor/virtual rides have no wind to speak of and no track to project it on.

This is an operator tool, separate from the pipeline: src/weather.py stays
best-effort and no-backfill by design. Every activity is handled in its own
try/except, and any weather failure (API hiccup, unparseable track) is logged
and skipped, never aborting the run.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from storage import ActivityStore  # noqa: E402
from sync import load_config  # noqa: E402
import weather  # noqa: E402
from _backfill_common import maybe_gunzip, resolve_path  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_weather")

# Cycling-family types that are actually ridden outdoors. Indoor/virtual
# variants (indoor_cycling, virtual_ride, "Virtual Ride") are intentionally
# omitted; a track is also required below, which excludes anything indoor that
# these names miss. COALESCE(normalized, raw) is matched, so both normalized
# ("cycling", "gravel_cycling") and un-normalized raw labels ("Ride") land.
_OUTDOOR_CYCLING = (
    "cycling", "road_biking", "mountain_biking", "gravel_cycling",
    "e_bike_fitness", "Ride",
)

# Politeness gap between API calls so a long run doesn't hammer Open-Meteo.
_API_GAP_S = 0.25


def _pending_rows(store: ActivityStore, days: int) -> list[dict]:
    """Outdoor cycling activities in the last `days` with no weather row yet.

    Newest first, so the run starts with the current week and works backwards.
    Requires a GPS track (gpx or fit) -- both the outdoor proxy and what the
    head/tailwind projection needs.
    """
    placeholders = ",".join("?" * len(_OUTDOOR_CYCLING))
    rows = store._conn.execute(
        f"""
        SELECT a.id, a.garmin_activity_id, a.source, a.gpx_path, a.fit_path,
               a.start_lat, a.start_lon, a.start_time_utc, a.start_time_local
        FROM activities a
        LEFT JOIN activity_type_normalization n
               ON a.activity_type = n.activity_type_original
        LEFT JOIN activity_weather w ON w.activity_id = a.id
        WHERE w.activity_id IS NULL
          AND a.suppressed IS NULL
          AND (a.gpx_path IS NOT NULL OR a.fit_path IS NOT NULL)
          AND COALESCE(n.activity_type_normalized, a.activity_type) IN ({placeholders})
          AND date(a.start_time_local) >= date('now', ?)
        ORDER BY a.start_time_local DESC
        """,
        (*_OUTDOOR_CYCLING, f"-{days} days"),
    ).fetchall()
    return [dict(r) for r in rows]


def _read_track_bytes(row: dict, gpx_dir: Path, fit_dir: Path):
    """Return (gpx_bytes, fit_bytes) for one activity, each None if unavailable."""
    gpx_bytes = fit_bytes = None
    if row["gpx_path"]:
        path = resolve_path(row["gpx_path"], gpx_dir)
        if path is not None:
            try:
                gpx_bytes = path.read_bytes()
            except OSError as exc:
                logger.warning("id=%s: could not read gpx %s: %s", row["id"], path, exc)
    if row["fit_path"]:
        path = resolve_path(row["fit_path"], fit_dir)
        if path is not None:
            try:
                fit_bytes = maybe_gunzip(path.read_bytes())
            except OSError as exc:
                logger.warning("id=%s: could not read fit %s: %s", row["id"], path, exc)
    return gpx_bytes, fit_bytes


def _iso_week(start_time_local: str | None) -> str:
    """ISO 'YYYY-Www' label for grouping the log by week; '????' if unknown."""
    if not start_time_local:
        return "????-W??"
    try:
        dt = datetime.fromisoformat(start_time_local[:19])
    except ValueError:
        return "????-W??"
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def run(config_path: str, minutes: float, days: int, dry_run: bool, limit: int | None) -> None:
    cfg = load_config(config_path)
    storage_cfg = cfg.get("storage", {})
    gpx_dir = Path(storage_cfg.get("gpx_dir", "/data/gpx"))
    fit_dir = Path(storage_cfg.get("fit_dir", "/data/fit"))
    store = ActivityStore(
        db_path=storage_cfg.get("db_path", "/data/garmin_nostra.db"),
        gpx_dir=str(gpx_dir),
        fit_dir=str(fit_dir),
        map_dir=storage_cfg.get("map_dir", "/data/maps"),
        token_dir=storage_cfg.get("token_dir", "/data/tokens"),
    )
    budget_s = minutes * 60
    deadline = time.monotonic() + budget_s
    try:
        rows = _pending_rows(store, days)
        if limit is not None:
            rows = rows[:limit]
        logger.info(
            "%d outdoor-cycling activities in the last %d days need weather%s. "
            "Budget: %.0f min, newest first.",
            len(rows), days,
            " (dry run -- nothing will be written)" if dry_run else "",
            minutes,
        )

        computed = skipped = failed = 0
        current_week = None
        week_count = 0
        stopped_early = False

        for i, row in enumerate(rows):
            if time.monotonic() >= deadline:
                logger.info(
                    "Time budget reached after %d/%d activities -- stopping. "
                    "Re-run to continue further back.", i, len(rows),
                )
                stopped_early = True
                break

            week = _iso_week(row["start_time_local"])
            if week != current_week:
                if current_week is not None:
                    logger.info("  week %s: %d activities done", current_week, week_count)
                current_week = week
                week_count = 0
                logger.info("Week %s ...", week)

            try:
                gpx_bytes, fit_bytes = _read_track_bytes(row, gpx_dir, fit_dir)
                if gpx_bytes is None and fit_bytes is None:
                    logger.warning("id=%s: no readable track file, skipping", row["id"])
                    skipped += 1
                    continue

                result = weather.compute_weather(
                    row["start_lat"], row["start_lon"], row["start_time_utc"],
                    gpx_bytes=gpx_bytes, fit_bytes=fit_bytes,
                )
                if result is None:
                    skipped += 1  # no coords/track or API returned nothing
                    continue
                if not dry_run:
                    store.save_weather(row["id"], result)
                computed += 1
                week_count += 1
                if computed <= 8:
                    logger.info(
                        "  id=%s %s: %s°C wind=%s km/h from %s° -> %s (head=%s km/h)",
                        row["id"], (row["start_time_local"] or "")[:10],
                        result["temperature_c"], result["wind_speed_kmh"],
                        result["wind_direction_deg"], result["wind_relation"],
                        result["headwind_kmh"],
                    )
            except Exception as exc:
                failed += 1
                logger.error("id=%s (%s): unexpected error, skipping: %s", row["id"], row["source"], exc)
            finally:
                time.sleep(_API_GAP_S)

        if current_week is not None:
            logger.info("  week %s: %d activities done", current_week, week_count)
        logger.info(
            "Done%s. computed=%d skipped=%d failed=%d%s",
            " (stopped at time budget)" if stopped_early else "",
            computed, skipped, failed, " (dry run)" if dry_run else "",
        )
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", help="Path to config.toml")
    parser.add_argument("--minutes", type=float, default=20.0, help="Wall-clock budget (default 20)")
    parser.add_argument("--days", type=int, default=90, help="How far back to reach (default 90)")
    parser.add_argument("--dry-run", action="store_true", help="Report what would run, write nothing")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N activities (testing)")
    args = parser.parse_args()
    run(args.config, args.minutes, args.days, args.dry_run, args.limit)
