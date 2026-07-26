"""Multi-user SQLite store — activities, users, sync audit log."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── Schema ───────────────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS users (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT    NOT NULL UNIQUE,
    garmin_username  TEXT    NOT NULL,
    mastodon_handle  TEXT,
    caldav_enabled   INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS activities (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id                 INTEGER NOT NULL REFERENCES users(id),
    garmin_activity_id      TEXT    NOT NULL,

    -- identity
    activity_name           TEXT,
    activity_type           TEXT,
    sport_type              TEXT,

    -- time
    start_time_utc          TEXT,
    start_time_local        TEXT,
    timezone                TEXT,
    duration_s              REAL,
    elapsed_time_s          REAL,
    moving_time_s           REAL,

    -- distance & elevation
    distance_m              REAL,
    elevation_gain_m        REAL,
    elevation_loss_m        REAL,
    min_elevation_m         REAL,
    max_elevation_m         REAL,

    -- speed
    avg_speed_ms            REAL,
    max_speed_ms            REAL,

    -- heart rate
    avg_hr                  INTEGER,
    max_hr                  INTEGER,
    resting_hr              INTEGER,

    -- power
    avg_power_w             REAL,
    max_power_w             REAL,
    normalized_power_w      REAL,

    -- cadence / stride
    avg_cadence             INTEGER,
    max_cadence             INTEGER,
    avg_stride_length_m     REAL,
    avg_vertical_osc_cm     REAL,
    avg_ground_contact_ms   REAL,

    -- training load
    aerobic_training_effect REAL,
    training_stress_score   REAL,
    vo2max_estimate         REAL,
    intensity_factor        REAL,

    -- misc
    calories                INTEGER,
    steps                   INTEGER,
    avg_temperature_c       REAL,
    max_temperature_c       REAL,
    start_lat               REAL,
    start_lon               REAL,

    -- full raw payload for future-proofing
    raw_json                TEXT,

    -- sync state
    gpx_path                TEXT,
    fit_path                TEXT,
    source                  TEXT,
    caldav_pushed           INTEGER NOT NULL DEFAULT 0,
    mastodon_posted         INTEGER NOT NULL DEFAULT 0,
    mastodon_status_id      TEXT,
    synced_at               TEXT    NOT NULL,
    date_inserted           TEXT,

    UNIQUE(user_id, garmin_activity_id)
);

-- Precomputed GPS-track "signature" for route/overlap comparison (e.g. by
-- nostra-mcp's find_similar_activities tool). One row per activity that has
-- usable track data; deliberately its own table rather than columns on
-- activities -- it is a derived, versioned artifact (tied to cell_size_m),
-- not a scalar metric, and most callers reading an activity have no use for
-- it. INSERT OR REPLACE on recompute (see save_track_signature) so changing
-- cell_size_m and re-running the backfill overwrites stale rows cleanly.
CREATE TABLE IF NOT EXISTS activity_track_signatures (
    activity_id   INTEGER PRIMARY KEY REFERENCES activities(id),
    cell_size_m   REAL    NOT NULL,
    cells         TEXT    NOT NULL,   -- sorted comma-joined "x:y" grid cell ids
    point_count   INTEGER NOT NULL,   -- raw trackpoints parsed; flags suspiciously-short tracks
    source_format TEXT    NOT NULL,   -- 'gpx' | 'fit' -- which file it was actually derived from
    computed_at   TEXT    NOT NULL
);

-- Precomputed per-kilometre pace/HR/cadence splits (e.g. for nostra-mcp's
-- get_activity_insights tool). One row per activity with at least one full
-- km. Whole-activity aggregates (avg_hr, avg_cadence, avg_power_w, ...)
-- already exist as columns on activities -- this table holds only the
-- per-split breakdown and the two derived cross-split flags, not a copy of
-- what's already there. INSERT OR REPLACE on recompute, same as
-- activity_track_signatures.
CREATE TABLE IF NOT EXISTS activity_insights (
    activity_id    INTEGER PRIMARY KEY REFERENCES activities(id),
    schema_version INTEGER NOT NULL,   -- bump to force reprocessing on shape changes
    source_format  TEXT    NOT NULL,   -- 'gpx' | 'fit'
    splits_json    TEXT    NOT NULL,
    hr_drift_pct   REAL,               -- null if no HR data
    negative_split INTEGER,            -- 0/1/null (tri-state -- null if too little data)
    has_hr         INTEGER NOT NULL,
    has_cadence    INTEGER NOT NULL,
    has_power      INTEGER NOT NULL,
    computed_at    TEXT    NOT NULL
);

-- Best-effort single-sample weather at each activity's start (e.g. for
-- nostra-mcp's get_activity_insights tool). One row per activity, written
-- only when a weather lookup succeeded at sync time -- there is no backfill,
-- so historical activities simply have no row. INSERT OR REPLACE on recompute,
-- same as the tables above. Wind is km/h; headwind_kmh is signed (+ into the
-- wind, - with it) and null when the activity had no usable track to project
-- the wind onto.
CREATE TABLE IF NOT EXISTS activity_weather (
    activity_id        INTEGER PRIMARY KEY REFERENCES activities(id),
    schema_version     INTEGER NOT NULL,
    temperature_c      REAL,
    precipitation_mm   REAL,
    rain_mm            REAL,
    snowfall_cm        REAL,
    weather_code       INTEGER,          -- WMO weather-interpretation code
    wind_speed_kmh     REAL,
    wind_direction_deg REAL,             -- meteorological: direction wind blows FROM
    headwind_kmh       REAL,             -- signed net component; null if no track
    headwind_fraction  REAL,             -- share of distance into a headwind; null if no track
    wind_relation      TEXT,             -- headwind|tailwind|crosswind|mixed|calm; null if no track
    computed_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS kudos_sent (
    status_id   TEXT NOT NULL,
    account_id  TEXT NOT NULL,
    sent_at     TEXT NOT NULL,
    PRIMARY KEY (status_id, account_id)
);

CREATE INDEX IF NOT EXISTS idx_act_user      ON activities(user_id);
CREATE INDEX IF NOT EXISTS idx_act_type      ON activities(activity_type);
CREATE INDEX IF NOT EXISTS idx_act_start     ON activities(start_time_utc);
CREATE INDEX IF NOT EXISTS idx_act_user_type ON activities(user_id, activity_type);

CREATE TABLE IF NOT EXISTS wahoo_skipped (
    user_id    INTEGER NOT NULL REFERENCES users(id),
    wahoo_id   TEXT    NOT NULL,
    reason     TEXT,
    skipped_at TEXT    NOT NULL,
    PRIMARY KEY (user_id, wahoo_id)
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id              INTEGER NOT NULL REFERENCES users(id),
    started_at           TEXT    NOT NULL,
    completed_at         TEXT,
    activities_found     INTEGER NOT NULL DEFAULT 0,
    activities_processed INTEGER NOT NULL DEFAULT 0,
    status               TEXT,
    error_message        TEXT
);
"""


def _activity_type_key(raw: Any) -> str:
    if isinstance(raw, dict):
        return raw.get("typeKey", "workout")
    return str(raw or "workout")


def _sport_type_key(raw: Any) -> str | None:
    if isinstance(raw, dict):
        return raw.get("typeKey")
    return str(raw) if raw else None


def _cadence(act: dict) -> int | None:
    return (
        act.get("averageRunningCadenceInStepsPerMinute")
        or act.get("averageBikingCadenceInRevPerMinute")
        or act.get("averageRunCadence")
        or act.get("averageBikeCadence")
        or act.get("averageCadence")
    )


def _max_cadence(act: dict) -> int | None:
    return (
        act.get("maxRunningCadenceInStepsPerMinute")
        or act.get("maxBikingCadenceInRevPerMinute")
        or act.get("maxRunCadence")
        or act.get("maxBikeCadence")
    )


def _map_activity(user_id: int, act: dict) -> dict:
    """Map a raw Garmin API activity dict to our storage schema."""
    return {
        "user_id":                 user_id,
        "garmin_activity_id":      str(act["activityId"]),
        "activity_name":           act.get("activityName"),
        "activity_type":           _activity_type_key(act.get("activityType")),
        "sport_type":              _sport_type_key(act.get("sportType")),
        "start_time_utc":          act.get("startTimeGMT"),
        "start_time_local":        act.get("startTimeLocal"),
        "timezone":                act.get("timeZoneId"),
        "duration_s":              act.get("duration"),
        "elapsed_time_s":          act.get("elapsedDuration"),
        "moving_time_s":           act.get("movingDuration"),
        "distance_m":              act.get("distance"),
        "elevation_gain_m":        act.get("elevationGain"),
        "elevation_loss_m":        act.get("elevationLoss"),
        "min_elevation_m":         act.get("minElevation"),
        "max_elevation_m":         act.get("maxElevation"),
        "avg_speed_ms":            act.get("averageSpeed"),
        "max_speed_ms":            act.get("maxSpeed"),
        "avg_hr":                  act.get("averageHR"),
        "max_hr":                  act.get("maxHR"),
        "resting_hr":              act.get("restingHeartRate"),
        "avg_power_w":             act.get("averagePower") or act.get("avgPower"),
        "max_power_w":             act.get("maxPower"),
        "normalized_power_w":      act.get("normPower") or act.get("normalizedPower"),
        "avg_cadence":             _cadence(act),
        "max_cadence":             _max_cadence(act),
        "avg_stride_length_m":     act.get("avgStrideLength"),
        "avg_vertical_osc_cm":     act.get("avgVerticalOscillation"),
        "avg_ground_contact_ms":   act.get("avgGroundContactTime"),
        "aerobic_training_effect": act.get("aerobicTrainingEffect"),
        "training_stress_score":   act.get("trainingStressScore"),
        "vo2max_estimate":         act.get("vo2MaxValue"),
        "intensity_factor":        act.get("intensityFactor"),
        "calories":                act.get("calories"),
        "steps":                   act.get("steps"),
        "avg_temperature_c":       act.get("averageTemperature"),
        "max_temperature_c":       act.get("maxTemperature"),
        "start_lat":               act.get("startLatitude"),
        "start_lon":               act.get("startLongitude"),
        "raw_json":                json.dumps(act, ensure_ascii=False),
        "gpx_path":                None,
        "fit_path":                None,
        "source":                  "GarminNoStra",
        "caldav_pushed":           0,
        "mastodon_posted":         0,
        "synced_at":               datetime.now(timezone.utc).isoformat(),
    }


class ActivityStore:
    def __init__(self, db_path: str, gpx_dir: str, map_dir: str, token_dir: str, fit_dir: str = "/data/fit") -> None:
        self.gpx_dir   = Path(gpx_dir).expanduser()
        self.fit_dir   = Path(fit_dir).expanduser()
        self.map_dir   = Path(map_dir).expanduser()
        self.token_dir = Path(token_dir).expanduser()
        for d in (self.gpx_dir, self.fit_dir, self.map_dir, self.token_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL mode allows concurrent readers (e.g. manual sqlite3 queries)
        # while the sync process is writing.  Silently skip if the DB is
        # not yet writable (e.g. first-run before ownership is fixed).
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.OperationalError as exc:
            logger.warning("Could not enable WAL/foreign_keys: %s", exc)
        self._conn.executescript(_DDL)
        self._migrate()
        self._conn.commit()
        logger.info("Storage ready. DB: %s", db_path)

    def _migrate(self) -> None:
        """Apply incremental schema changes to existing databases."""
        for col, definition in [
            ("fit_path", "TEXT"),
            ("source", "TEXT"),
            ("mastodon_status_id", "TEXT"),
            ("wahoo_activity_id", "TEXT"),
            ("wahoo_synced_to_garmin", "INTEGER DEFAULT 0"),
            ("suppressed", "TEXT"),
            ("date_inserted", "TEXT"),
        ]:
            try:
                self._conn.execute(f"ALTER TABLE activities ADD COLUMN {col} {definition}")
                self._conn.commit()
                logger.info("Migration: added %s column to activities.", col)
            except sqlite3.OperationalError:
                pass  # Column already exists

        # One-time data backfills below are full-table scans. Gate them behind
        # PRAGMA user_version so they run once on an upgraded DB, not on every
        # process start (a correlated EXISTS over activities per row, ×N starts,
        # is pure waste — they are idempotent but not free).
        try:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.OperationalError as exc:
            logger.warning("Could not read user_version, skipping data backfills: %s", exc)
            return
        if version >= 1:
            return
        try:
            self._run_data_backfills()
        except sqlite3.OperationalError as exc:
            # Don't let a data-backfill hiccup take down every sync via __init__.
            # Leave user_version unbumped so it retries on a later start.
            logger.warning("Data-backfill migration skipped (will retry next start): %s", exc)
            return
        self._conn.execute("PRAGMA user_version = 1")
        self._conn.commit()

    def _run_data_backfills(self) -> None:
        """One-time idempotent data backfills for pre-existing databases.

        Run once, gated by PRAGMA user_version (see _migrate). Every raw_json
        read is guarded by json_valid() so a single malformed payload skips
        that row instead of aborting the whole UPDATE (and, before this guard,
        crashing ActivityStore construction).
        """
        # Backfill source for activities imported before the column existed
        self._conn.execute(
            "UPDATE activities SET source = 'GarminNoStra' WHERE source IS NULL"
        )
        # Retroactively suppress Garmin activities that overlap a Wahoo activity
        # for the same user. Idempotent: only touches rows where suppressed IS NULL.
        self._conn.execute("""
            UPDATE activities
            SET suppressed = 'wahoo_garmin_duplicate'
            WHERE suppressed IS NULL
              AND source = 'GarminNoStra'
              AND EXISTS (
                SELECT 1 FROM activities w
                WHERE w.user_id = activities.user_id
                  AND w.source = 'WahooNoStra'
                  AND CAST(strftime('%s', w.start_time_utc) AS INTEGER)
                      < CAST(strftime('%s', activities.start_time_utc) AS INTEGER)
                        + COALESCE(activities.duration_s, 0)
                  AND CAST(strftime('%s', w.start_time_utc) AS INTEGER)
                        + COALESCE(w.duration_s, 0)
                      > CAST(strftime('%s', activities.start_time_utc) AS INTEGER)
              )
        """)
        # Backfill avg_power_w from raw_json for Garmin activities where the
        # column is NULL but the JSON contains 'avgPower' (the field name the
        # Garmin activity-list API actually uses — previous code only looked
        # for 'averagePower' which was never present).  Idempotent.
        self._conn.execute("""
            UPDATE activities
            SET avg_power_w = CAST(json_extract(raw_json, '$.avgPower') AS REAL)
            WHERE avg_power_w IS NULL
              AND source = 'GarminNoStra'
              AND json_valid(raw_json)
              AND json_extract(raw_json, '$.avgPower') IS NOT NULL
        """)
        # Same for cadence: Garmin returns averageRunningCadenceInStepsPerMinute
        # and averageBikingCadenceInRevPerMinute, not averageRunCadence.
        self._conn.execute("""
            UPDATE activities
            SET avg_cadence = COALESCE(
                CAST(json_extract(raw_json, '$.averageRunningCadenceInStepsPerMinute') AS INTEGER),
                CAST(json_extract(raw_json, '$.averageBikingCadenceInRevPerMinute') AS INTEGER)
            )
            WHERE avg_cadence IS NULL
              AND source = 'GarminNoStra'
              AND json_valid(raw_json)
              AND (json_extract(raw_json, '$.averageRunningCadenceInStepsPerMinute') IS NOT NULL
                OR json_extract(raw_json, '$.averageBikingCadenceInRevPerMinute') IS NOT NULL)
        """)
        self._conn.execute("""
            UPDATE activities
            SET max_cadence = COALESCE(
                CAST(json_extract(raw_json, '$.maxRunningCadenceInStepsPerMinute') AS INTEGER),
                CAST(json_extract(raw_json, '$.maxBikingCadenceInRevPerMinute') AS INTEGER)
            )
            WHERE max_cadence IS NULL
              AND source = 'GarminNoStra'
              AND json_valid(raw_json)
              AND (json_extract(raw_json, '$.maxRunningCadenceInStepsPerMinute') IS NOT NULL
                OR json_extract(raw_json, '$.maxBikingCadenceInRevPerMinute') IS NOT NULL)
        """)
        self._conn.commit()

    # ── Users ────────────────────────────────────────────────────────────────

    def upsert_user(self, cfg: dict) -> int:
        """Insert or update user from config block. Returns user_id.

        garmin_username is optional for Wahoo-only users (stored as empty string).
        """
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT INTO users (name, garmin_username, mastodon_handle, caldav_enabled, created_at)
            VALUES (:name, :garmin_username, :mastodon_handle, :caldav_enabled, :created_at)
            ON CONFLICT(name) DO UPDATE SET
                garmin_username = excluded.garmin_username,
                mastodon_handle = excluded.mastodon_handle,
                caldav_enabled  = excluded.caldav_enabled
            """,
            {
                "name":            cfg["name"],
                "garmin_username": cfg.get("garmin_username", ""),
                "mastodon_handle": cfg.get("mastodon_handle"),
                "caldav_enabled":  1 if cfg.get("caldav_enabled") else 0,
                "created_at":      now,
            },
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id FROM users WHERE name = ?", (cfg["name"],)
        ).fetchone()
        return row["id"]

    # ── Activity tracking ────────────────────────────────────────────────────

    def _get_overlapping_wahoo(
        self, user_id: int, start_time_utc: str, duration_s: float
    ) -> dict | None:
        """Return a WahooNoStra activity whose time window overlaps [start, start+duration_s]."""
        row = self._conn.execute(
            """
            SELECT * FROM activities
            WHERE user_id = ?
              AND source = 'WahooNoStra'
              AND CAST(strftime('%s', start_time_utc) AS INTEGER)
                  < CAST(strftime('%s', ?) AS INTEGER) + ?
              AND CAST(strftime('%s', start_time_utc) AS INTEGER) + COALESCE(duration_s, 0)
                  > CAST(strftime('%s', ?) AS INTEGER)
            LIMIT 1
            """,
            (user_id, start_time_utc, int(duration_s), start_time_utc),
        ).fetchone()
        return dict(row) if row else None

    def _suppress_overlapping_garmin(
        self, user_id: int, start_time_utc: str, duration_s: float, wahoo_id: str
    ) -> None:
        """Mark GarminNoStra activities overlapping [start, start+duration_s] as suppressed."""
        self._conn.execute(
            """
            UPDATE activities
            SET suppressed = 'wahoo_garmin_duplicate'
            WHERE user_id = ?
              AND source = 'GarminNoStra'
              AND suppressed IS NULL
              AND CAST(strftime('%s', start_time_utc) AS INTEGER)
                  < CAST(strftime('%s', ?) AS INTEGER) + ?
              AND CAST(strftime('%s', start_time_utc) AS INTEGER) + COALESCE(duration_s, 0)
                  > CAST(strftime('%s', ?) AS INTEGER)
            """,
            (user_id, start_time_utc, int(duration_s), start_time_utc),
        )
        count = self._conn.execute("SELECT changes()").fetchone()[0]
        if count:
            logger.info(
                "Suppressed %d Garmin activity/activities overlapping Wahoo workout %s.",
                count, wahoo_id,
            )
        self._conn.commit()

    def get_activity(self, user_id: int, garmin_activity_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM activities WHERE user_id = ? AND garmin_activity_id = ?",
            (user_id, garmin_activity_id),
        ).fetchone()
        return dict(row) if row else None

    def get_activity_near_time(
        self, user_id: int, start_time_utc: str, window_s: int = 120, source: str | None = None
    ) -> dict | None:
        """Return any activity for user_id whose start_time_utc is within window_s seconds.

        Used for cross-source dedup: detects when the same physical workout
        exists in both Garmin and Wahoo (e.g. Wahoo auto-synced to Garmin).
        Pass source='WahooNoStra' to restrict to Wahoo-origin activities.
        """
        query = (
            "SELECT * FROM activities "
            "WHERE user_id = ? "
            "AND ABS(CAST(strftime('%s', start_time_utc) AS INTEGER) "
            "      - CAST(strftime('%s', ?) AS INTEGER)) <= ?"
        )
        params: list = [user_id, start_time_utc, window_s]
        if source:
            query += " AND source = ?"
            params.append(source)
        query += " LIMIT 1"
        row = self._conn.execute(query, params).fetchone()
        return dict(row) if row else None

    def save_activity(
        self,
        user_id: int,
        raw_activity: dict,
        gpx_path: Path | None = None,
        fit_path: Path | None = None,
        name_prefix: str | None = None,
        name_override: str | None = None,
    ) -> dict:
        """
        Insert activity into DB (ignore if already exists).
        Returns the mapped row dict (usable for message formatting).
        *name_prefix* (e.g. "[Garmin] ") is prepended to activity_name when set.
        *name_override* replaces the activity name outright (conditional sync
        strips its keyword out of it); raw_json keeps the untouched original.
        """
        row = _map_activity(user_id, raw_activity)
        if name_override is not None:
            row["activity_name"] = name_override
        if name_prefix:
            row["activity_name"] = name_prefix + (row.get("activity_name") or "Activity")
        if gpx_path:
            row["gpx_path"] = str(gpx_path)
        if fit_path:
            row["fit_path"] = str(fit_path)

        # Suppress if a Wahoo activity already covers this time window
        if row.get("source") == "GarminNoStra" and row.get("start_time_utc"):
            wahoo_overlap = self._get_overlapping_wahoo(
                user_id, row["start_time_utc"], row.get("duration_s") or 0
            )
            if wahoo_overlap:
                row["suppressed"] = "wahoo_garmin_duplicate"
                logger.info(
                    "Activity %s suppressed (overlaps Wahoo activity %s).",
                    row["garmin_activity_id"], wahoo_overlap["garmin_activity_id"],
                )

        row["date_inserted"] = datetime.now(timezone.utc).date().isoformat()
        cols   = ", ".join(row.keys())
        placeholders = ", ".join(f":{k}" for k in row.keys())
        self._conn.execute(
            f"INSERT OR IGNORE INTO activities ({cols}) VALUES ({placeholders})", row
        )
        self._conn.commit()
        logger.debug("Activity %s saved.", row["garmin_activity_id"])
        return row

    def backfill_activity_metrics(self, user_id: int, garmin_id: str, act: dict) -> None:
        """Fill in NULL metric columns from a fresh Garmin API response.

        Only touches rows where the column is currently NULL — never
        overwrites an existing value.  Safe to call repeatedly.
        """
        self._conn.execute(
            """UPDATE activities SET
                avg_power_w        = COALESCE(avg_power_w,        :avg_power_w),
                max_power_w        = COALESCE(max_power_w,        :max_power_w),
                normalized_power_w = COALESCE(normalized_power_w, :normalized_power_w),
                avg_hr             = COALESCE(avg_hr,             :avg_hr),
                max_hr             = COALESCE(max_hr,             :max_hr),
                avg_cadence        = COALESCE(avg_cadence,        :avg_cadence),
                max_cadence        = COALESCE(max_cadence,        :max_cadence)
            WHERE user_id = :user_id AND garmin_activity_id = :garmin_id""",
            {
                "avg_power_w":        act.get("averagePower") or act.get("avgPower"),
                "max_power_w":        act.get("maxPower"),
                "normalized_power_w": act.get("normPower") or act.get("normalizedPower"),
                "avg_hr":             act.get("averageHR"),
                "max_hr":             act.get("maxHR"),
                "avg_cadence":        _cadence(act),
                "max_cadence":        _max_cadence(act),
                "user_id":            user_id,
                "garmin_id":          garmin_id,
            },
        )
        self._conn.commit()

    def update_activity_name(
        self, user_id: int, garmin_activity_id: str, activity_name: str
    ) -> None:
        """Overwrite the stored name of an activity.

        Used by conditional sync, where the user renames activities upstream to
        control what gets synced: a rename between two cycles has to reach a
        post that hasn't gone out yet. raw_json is deliberately left alone — it
        stays the payload as it was first fetched.
        """
        self._conn.execute(
            "UPDATE activities SET activity_name = ? WHERE user_id = ? AND garmin_activity_id = ?",
            (activity_name, user_id, garmin_activity_id),
        )
        self._conn.commit()

    def mark_caldav_pushed(self, user_id: int, garmin_activity_id: str) -> None:
        self._conn.execute(
            "UPDATE activities SET caldav_pushed = 1 WHERE user_id = ? AND garmin_activity_id = ?",
            (user_id, garmin_activity_id),
        )
        self._conn.commit()

    def mark_mastodon_posted(
        self, user_id: int, garmin_activity_id: str, status_id: str | None = None
    ) -> None:
        self._conn.execute(
            """
            UPDATE activities
               SET mastodon_posted = 1, mastodon_status_id = COALESCE(?, mastodon_status_id)
             WHERE user_id = ? AND garmin_activity_id = ?
            """,
            (status_id, user_id, garmin_activity_id),
        )
        self._conn.commit()

    # ── Wahoo activity helpers ───────────────────────────────────────────

    def get_wahoo_activity(self, user_id: int, wahoo_id: str) -> dict | None:
        """Look up an activity by its Wahoo workout ID.

        Wahoo IDs are stored in garmin_activity_id (the source-neutral ID
        column) with source='WahooNoStra'.
        """
        row = self._conn.execute(
            "SELECT * FROM activities WHERE user_id = ? AND garmin_activity_id = ? AND source = 'WahooNoStra'",
            (user_id, wahoo_id),
        ).fetchone()
        return dict(row) if row else None

    def save_wahoo_activity(
        self, user_id: int, mapped_row: dict, gpx_path: Path | None = None,
        fit_path: Path | None = None, name_prefix: str | None = None,
    ) -> dict:
        """Insert a Wahoo activity into DB (ignore if already exists).

        *mapped_row* must be the output of wahoo.map_wahoo_activity().
        *name_prefix* (e.g. "[Wahoo] ") is prepended to activity_name when set,
        mirroring save_activity()'s handling of the Garmin "[Garmin] " tag.
        """
        if name_prefix:
            mapped_row["activity_name"] = name_prefix + (mapped_row.get("activity_name") or "Workout")
        if gpx_path:
            mapped_row["gpx_path"] = str(gpx_path)
        if fit_path:
            mapped_row["fit_path"] = str(fit_path)
        mapped_row["wahoo_activity_id"] = mapped_row["garmin_activity_id"]
        mapped_row["date_inserted"] = datetime.now(timezone.utc).date().isoformat()

        cols = ", ".join(mapped_row.keys())
        placeholders = ", ".join(f":{k}" for k in mapped_row.keys())
        self._conn.execute(
            f"INSERT OR IGNORE INTO activities ({cols}) VALUES ({placeholders})", mapped_row
        )
        self._conn.commit()
        logger.debug("Wahoo activity %s saved.", mapped_row["garmin_activity_id"])

        # Suppress any Garmin activities that overlap this Wahoo workout
        if mapped_row.get("start_time_utc"):
            self._suppress_overlapping_garmin(
                user_id, mapped_row["start_time_utc"],
                mapped_row.get("duration_s") or 0,
                mapped_row["garmin_activity_id"],
            )

        return mapped_row

    # ── Track signatures (route/overlap comparison) ──────────────────────────

    def save_track_signature(
        self,
        activity_id: int,
        cell_size_m: float,
        cells: str,
        point_count: int,
        source_format: str,
    ) -> None:
        """Store (or replace) a precomputed track signature for one activity.

        OR REPLACE, not IGNORE: re-running the backfill after a
        cell_size_m change must overwrite a stale row, not skip it.
        """
        self._conn.execute(
            "INSERT OR REPLACE INTO activity_track_signatures "
            "(activity_id, cell_size_m, cells, point_count, source_format, computed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                activity_id, cell_size_m, cells, point_count, source_format,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self._conn.commit()

    def has_track_signature(self, activity_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM activity_track_signatures WHERE activity_id = ?",
            (activity_id,),
        ).fetchone()
        return row is not None

    # ── Insights (pace / HR / cadence splits) ────────────────────────────────

    def save_insights(
        self,
        activity_id: int,
        schema_version: int,
        source_format: str,
        splits_json: dict,
        hr_drift_pct: float | None,
        negative_split: bool | None,
        has_hr: bool,
        has_cadence: bool,
        has_power: bool,
    ) -> None:
        """Store (or replace) precomputed per-km splits for one activity.

        OR REPLACE, not IGNORE: bumping schema_version and re-running the
        backfill must overwrite a stale row, not skip it.
        """
        self._conn.execute(
            "INSERT OR REPLACE INTO activity_insights "
            "(activity_id, schema_version, source_format, splits_json, hr_drift_pct, "
            " negative_split, has_hr, has_cadence, has_power, computed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                activity_id, schema_version, source_format, json.dumps(splits_json),
                hr_drift_pct,
                None if negative_split is None else int(negative_split),
                int(has_hr), int(has_cadence), int(has_power),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self._conn.commit()

    def has_insights(self, activity_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM activity_insights WHERE activity_id = ?",
            (activity_id,),
        ).fetchone()
        return row is not None

    # ── Weather (single-sample conditions + head/tailwind) ───────────────────

    def save_weather(self, activity_id: int, weather: dict) -> None:
        """Store (or replace) single-sample weather for one activity.

        ``weather`` is the dict returned by ``weather.compute_weather``. OR
        REPLACE so a re-sync of the same activity overwrites cleanly.
        """
        self._conn.execute(
            "INSERT OR REPLACE INTO activity_weather "
            "(activity_id, schema_version, temperature_c, precipitation_mm, rain_mm, "
            " snowfall_cm, weather_code, wind_speed_kmh, wind_direction_deg, "
            " headwind_kmh, headwind_fraction, wind_relation, computed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                activity_id,
                weather["schema_version"],
                weather["temperature_c"],
                weather["precipitation_mm"],
                weather["rain_mm"],
                weather["snowfall_cm"],
                weather["weather_code"],
                weather["wind_speed_kmh"],
                weather["wind_direction_deg"],
                weather["headwind_kmh"],
                weather["headwind_fraction"],
                weather["wind_relation"],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self._conn.commit()

    def has_weather(self, activity_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM activity_weather WHERE activity_id = ?",
            (activity_id,),
        ).fetchone()
        return row is not None

    def mark_wahoo_synced_to_garmin(self, user_id: int, wahoo_id: str) -> None:
        """Mark a Wahoo-sourced activity as successfully uploaded to Garmin."""
        self._conn.execute(
            "UPDATE activities SET wahoo_synced_to_garmin = 1 WHERE user_id = ? AND garmin_activity_id = ? AND source = 'WahooNoStra'",
            (user_id, wahoo_id),
        )
        self._conn.commit()

    # ── Wahoo skipped workouts ────────────────────────────────────────────────

    def is_wahoo_skipped(self, user_id: int, wahoo_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM wahoo_skipped WHERE user_id = ? AND wahoo_id = ?",
            (user_id, wahoo_id),
        ).fetchone()
        return row is not None

    def mark_wahoo_skipped(self, user_id: int, wahoo_id: str, reason: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            "INSERT OR IGNORE INTO wahoo_skipped (user_id, wahoo_id, reason, skipped_at) VALUES (?, ?, ?, ?)",
            (user_id, wahoo_id, reason, now),
        )
        self._conn.commit()

    # ── Kudos tracking ───────────────────────────────────────────────────────

    def get_activities_for_kudos(
        self, user_id: int, max_age_days: int | None = None
    ) -> list[dict]:
        """Return posted activities that have a mastodon_status_id, optionally age-limited."""
        query = (
            "SELECT garmin_activity_id, mastodon_status_id, start_time_utc, activity_name"
            " FROM activities"
            " WHERE user_id = ? AND mastodon_posted = 1 AND mastodon_status_id IS NOT NULL"
        )
        params: list = [user_id]
        if max_age_days is not None:
            from datetime import timedelta
            # start_time_utc is stored space-separated ("2026-07-21 10:00:00"),
            # so the cutoff must use the same format — an isoformat() cutoff
            # ("...T...+00:00") would compare wrong under SQLite's lexicographic
            # string comparison (' ' < 'T'), excluding the whole boundary day.
            cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            query += " AND start_time_utc >= ?"
            params.append(cutoff)
        rows = self._conn.execute(query, params).fetchall()
        if not rows:
            # Help diagnose why: how many are posted but lack a status_id?
            total_posted = self._conn.execute(
                "SELECT COUNT(*) FROM activities WHERE user_id = ? AND mastodon_posted = 1",
                (user_id,),
            ).fetchone()[0]
            missing_id = self._conn.execute(
                "SELECT COUNT(*) FROM activities WHERE user_id = ? AND mastodon_posted = 1 AND mastodon_status_id IS NULL",
                (user_id,),
            ).fetchone()[0]
            logger.debug(
                "get_activities_for_kudos: 0 eligible for user_id=%d "
                "(total mastodon_posted=%d, missing status_id=%d).",
                user_id, total_posted, missing_id,
            )
        return [dict(r) for r in rows]

    def is_kudos_sent(self, status_id: str, account_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM kudos_sent WHERE status_id = ? AND account_id = ?",
            (status_id, account_id),
        ).fetchone()
        return row is not None

    def mark_kudos_sent(self, status_id: str, account_id: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO kudos_sent (status_id, account_id, sent_at) VALUES (?, ?, ?)",
            (status_id, account_id, datetime.now(timezone.utc).isoformat()),
        )
        self._conn.commit()

    def get_last_sync_time(self, user_id: int, source: str | None = None) -> datetime:
        """Return start_time_utc of the most recent activity for *user_id*, or epoch.

        Pass *source* ('GarminNoStra' / 'WahooNoStra') to scope the lookup to
        one source. This matters under source='both', where Garmin and Wahoo
        share a user_id: without the filter, a fresh Garmin activity would drag
        the Wahoo sync window forward and Wahoo workouts behind it would be
        dropped by get_workouts_since's start-time filter (and vice versa).
        """
        query = (
            "SELECT start_time_utc FROM activities WHERE user_id = ? "
        )
        params: list = [user_id]
        if source:
            query += "AND source = ? "
            params.append(source)
        query += "ORDER BY start_time_utc DESC LIMIT 1"
        row = self._conn.execute(query, params).fetchone()
        if row and row[0]:
            try:
                return datetime.fromisoformat(
                    row[0].replace(" ", "T")
                ).replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        return datetime(1970, 1, 1, tzinfo=timezone.utc)

    # ── GPX / map storage ────────────────────────────────────────────────────

    def save_gpx(self, user_name: str, activity_id: str, gpx_data: bytes) -> Path:
        path = self.gpx_dir / user_name / f"{activity_id}.gpx"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gpx_data)
        logger.info("GPX saved: %s", path)
        return path

    def save_fit(self, user_name: str, activity_id: str, fit_data: bytes) -> Path:
        path = self.fit_dir / user_name / f"{activity_id}.fit"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(fit_data)
        logger.info("FIT saved: %s", path)
        return path

    def map_path(self, user_name: str, activity_id: str) -> Path:
        return self.map_dir / user_name / f"{activity_id}.png"

    def elevation_profile_path(self, user_name: str, activity_id: str) -> Path:
        return self.map_dir / user_name / f"{activity_id}_elevation.png"

    # ── Sync audit log ───────────────────────────────────────────────────────

    def start_sync_run(self, user_id: int) -> int:
        cur = self._conn.execute(
            "INSERT INTO sync_runs (user_id, started_at) VALUES (?, ?)",
            (user_id, datetime.now(timezone.utc).isoformat()),
        )
        self._conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def finish_sync_run(
        self,
        run_id: int,
        found: int,
        processed: int,
        status: str,
        error: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE sync_runs SET
                completed_at         = ?,
                activities_found     = ?,
                activities_processed = ?,
                status               = ?,
                error_message        = ?
            WHERE id = ?
            """,
            (
                datetime.now(timezone.utc).isoformat(),
                found, processed, status, error, run_id,
            ),
        )
        self._conn.commit()

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def close(self) -> None:
        self._conn.close()
