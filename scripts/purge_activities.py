#!/usr/bin/env python3
"""Undo a sync: remove activities from Garmin Connect, CalDAV, the DB and disk.

Usage (inside the garmin-nostra container):
    python3 /app/scripts/purge_activities.py /app/config.toml \
        --user vinz --ids 470645737,472630494 [--targets garmin,caldav,db] [--apply]

Written for the 2026-07-26 incident -- a stale container image ran without the
conditional_sync_wahoo_key gate and synced nine unmarked Wahoo workouts -- but
kept general: it takes any list of Wahoo workout ids and walks back everything
that sync did with them.

DRY RUN BY DEFAULT. Nothing is deleted, anywhere, without --apply. Deletions on
Garmin Connect and CalDAV are irreversible, so read the dry-run table first.

What each target removes, given a Wahoo workout W:

  garmin  The activity Garmin created from the FIT we uploaded. Identified by a
          start time matching W's *to the second*, which is the whole safety
          argument: a ride recorded by a Garmin head unit at the same time as
          the Wahoo unit starts a few seconds apart (0:29 vs 0:58 in the
          incident data), so it never matches. As a second guard, a candidate
          that exists in our DB as a non-suppressed activity -- i.e. one the
          pipeline treats as a primary, not a Wahoo re-import -- is refused
          unless --force.
  caldav  The VEVENT pushed for W: exact dtstart match *and* a summary equal to
          the one _build_vevent() would produce for the stored row.
  db      W's row, its children in activity_insights / activity_weather /
          activity_track_signatures, and any GarminNoStra row that is a
          re-import of W (same exact-start rule). Then any Garmin row still
          flagged 'wahoo_garmin_duplicate' with no surviving Wahoo workout
          overlapping it is un-flagged -- syncing W retroactively suppressed
          pre-existing genuine activities, and dropping W has to undo that.
  files   The GPX/FIT/map/elevation-profile files of every row 'db' deletes.
          Implied by 'db'; listed separately so it can be skipped.

There is no Mastodon target: a post that is already out stays out. Retracting
one is a separate, visible act -- do it by hand if you want it gone.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from caldav_push import _build_vevent  # noqa: E402
from garmin import GarminClient  # noqa: E402
from storage import ActivityStore  # noqa: E402
from sync import load_config  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("purge")

ALL_TARGETS = ("garmin", "caldav", "db", "files")

# Child tables keyed 1:1 on activities.id. No ON DELETE CASCADE in the schema,
# so they are cleared explicitly before the parent row goes.
CHILD_TABLES = ("activity_insights", "activity_weather", "activity_track_signatures")


def _norm_start(value: str | None) -> str | None:
    """Normalise a start timestamp to 'YYYY-MM-DD HH:MM:SS' for exact comparison.

    Garmin returns 'startTimeGMT' as '2026-07-25 07:13:55', the DB stores
    '2026-07-25 07:13:55' — but either may arrive ISO-separated or with a
    fractional part, so both sides go through here before being compared.
    """
    if not value:
        return None
    text = str(value).strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    text = text.split("+")[0].split(".")[0]
    return text or None


def _parse_utc(value: str | None) -> datetime | None:
    norm = _norm_start(value)
    if not norm:
        return None
    try:
        return datetime.fromisoformat(norm).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ── target selection ─────────────────────────────────────────────────────────

def _load_targets(store: ActivityStore, user_id: int, ids: list[str]) -> list[dict]:
    """Load the Wahoo-sourced rows named by *ids*, warning about any that miss."""
    placeholders = ",".join("?" for _ in ids)
    rows = store._conn.execute(
        f"""
        SELECT * FROM activities
        WHERE user_id = ? AND source = 'WahooNoStra'
          AND garmin_activity_id IN ({placeholders})
        ORDER BY start_time_utc
        """,
        [user_id, *ids],
    ).fetchall()
    found = {r["garmin_activity_id"] for r in rows}
    for missing in [i for i in ids if i not in found]:
        logger.warning("No Wahoo row for id %s (already purged?) — skipping.", missing)
    return [dict(r) for r in rows]


# ── Garmin Connect ───────────────────────────────────────────────────────────

def purge_garmin(
    store: ActivityStore, user_cfg: dict, targets: list[dict],
    apply: bool, force: bool, timeout: int,
) -> None:
    starts = {_norm_start(t["start_time_utc"]): t for t in targets}
    starts.pop(None, None)
    if not starts:
        logger.info("[garmin] No target start times — nothing to match.")
        return

    earliest = min(_parse_utc(s) for s in starts)  # type: ignore[type-var]
    client = GarminClient(
        username=user_cfg["garmin_username"],
        password=user_cfg["garmin_password"],
        tokenstore=store.token_dir / user_cfg["name"],
        timeout=timeout,
    )
    # One list call covering the whole span; `since` is exclusive, so step back.
    activities = client.get_activities_since(earliest - timedelta(seconds=1), timeout=timeout * 4)
    logger.info("[garmin] Fetched %d activities to match against.", len(activities))

    # How the DB sees each candidate: a row that is present and *not* suppressed
    # is a primary activity, never a Wahoo re-import — see module docstring.
    known = {
        r["garmin_activity_id"]: r["suppressed"]
        for r in store._conn.execute(
            "SELECT garmin_activity_id, suppressed FROM activities "
            "WHERE user_id = ? AND source = 'GarminNoStra'",
            (user_cfg["_user_id"],),
        ).fetchall()
    }

    for act in activities:
        start = _norm_start(act.get("startTimeGMT"))
        target = starts.get(start)
        if target is None:
            continue
        act_id = str(act.get("activityId"))
        name = act.get("activityName") or "?"
        suppressed = known.get(act_id, "<not in DB>")
        if act_id in known and known[act_id] is None and not force:
            logger.warning(
                "[garmin] REFUSING %s (%s, %s) — matches Wahoo %s but the DB has it "
                "as a primary activity. Use --force to override.",
                act_id, name, start, target["garmin_activity_id"],
            )
            continue
        if not apply:
            logger.info(
                "[garmin] would delete %s (%s, %s) [db: %s] — re-import of Wahoo %s",
                act_id, name, start, suppressed, target["garmin_activity_id"],
            )
            continue
        try:
            client.delete_activity(act_id, timeout=timeout)
            logger.info("[garmin] deleted %s (%s, %s)", act_id, name, start)
        except Exception as exc:
            logger.error("[garmin] delete failed for %s: %s", act_id, exc)


# ── CalDAV ───────────────────────────────────────────────────────────────────

def _expected_summary(row: dict) -> str | None:
    """The SUMMARY the pusher would have written for *row*.

    Round-tripped through _build_vevent() rather than reassembled here, so this
    stays correct if the event format ever changes.
    """
    from icalendar import Calendar

    try:
        cal = Calendar.from_ical(_build_vevent(row).decode())
    except Exception:
        return None
    for comp in cal.walk("VEVENT"):
        return str(comp.get("summary"))
    return None


def purge_caldav(cfg: dict, targets: list[dict], apply: bool, timeout: int) -> None:
    import caldav

    caldav_cfg = cfg.get("caldav", {})
    if not caldav_cfg.get("url"):
        logger.info("[caldav] No CalDAV configured — skipping.")
        return

    calendar_name = caldav_cfg.get("calendar_name", "Fitness")
    client = caldav.DAVClient(
        url=caldav_cfg["url"], username=caldav_cfg["username"],
        password=caldav_cfg["password"], timeout=timeout,
    )
    calendar = None
    for cal in client.principal().calendars():
        if cal.name == calendar_name:
            calendar = cal
            break
    if calendar is None:
        logger.error("[caldav] Calendar %r not found — skipping.", calendar_name)
        return
    logger.info("[caldav] Calendar found: %s", calendar_name)

    for row in targets:
        dtstart = _parse_utc(row["start_time_utc"])
        if dtstart is None:
            logger.warning("[caldav] %s has no usable start time — skipping.", row["garmin_activity_id"])
            continue
        want_summary = _expected_summary(row)
        # Search a window, not a point: the server matches on overlap, and an
        # event is only a hit if its dtstart lands on the exact second below.
        found = calendar.search(
            start=dtstart - timedelta(minutes=5),
            end=dtstart + timedelta(seconds=float(row.get("duration_s") or 0) + 300),
            event=True, expand=False,
        )
        hits = []
        for ev in found:
            comp = getattr(ev, "icalendar_component", None)
            if comp is None:
                continue
            ev_start = comp.get("dtstart")
            ev_start = getattr(ev_start, "dt", None)
            if not isinstance(ev_start, datetime):
                continue
            if ev_start.tzinfo is None:
                ev_start = ev_start.replace(tzinfo=timezone.utc)
            if ev_start.astimezone(timezone.utc) != dtstart:
                continue
            summary = str(comp.get("summary") or "")
            if want_summary and summary != want_summary:
                logger.info(
                    "[caldav] skipping event at %s — summary %r != expected %r",
                    ev_start.isoformat(), summary, want_summary,
                )
                continue
            hits.append((ev, summary))

        if not hits:
            logger.warning(
                "[caldav] No event found for %s (%s) — already gone?",
                row["garmin_activity_id"], dtstart.isoformat(),
            )
            continue
        for ev, summary in hits:
            if not apply:
                logger.info(
                    "[caldav] would delete %r at %s (activity %s)",
                    summary, dtstart.isoformat(), row["garmin_activity_id"],
                )
                continue
            try:
                ev.delete()
                logger.info(
                    "[caldav] deleted %r at %s (activity %s)",
                    summary, dtstart.isoformat(), row["garmin_activity_id"],
                )
            except Exception as exc:
                logger.error("[caldav] delete failed for %s: %s", row["garmin_activity_id"], exc)


# ── database & files ─────────────────────────────────────────────────────────

def _reimported_garmin_rows(store: ActivityStore, user_id: int, targets: list[dict]) -> list[dict]:
    """GarminNoStra rows that are our own uploads coming back in (exact start match)."""
    starts = [s for s in (_norm_start(t["start_time_utc"]) for t in targets) if s]
    if not starts:
        return []
    placeholders = ",".join("?" for _ in starts)
    rows = store._conn.execute(
        f"""
        SELECT * FROM activities
        WHERE user_id = ? AND source = 'GarminNoStra'
          AND replace(substr(start_time_utc, 1, 19), 'T', ' ') IN ({placeholders})
        """,
        [user_id, *starts],
    ).fetchall()
    return [dict(r) for r in rows]


def _delete_files(store: ActivityStore, user_name: str, row: dict, apply: bool) -> None:
    act_id = row["garmin_activity_id"]
    candidates = [
        Path(row["gpx_path"]) if row.get("gpx_path") else None,
        Path(row["fit_path"]) if row.get("fit_path") else None,
        store.map_path(user_name, act_id),
        store.elevation_profile_path(user_name, act_id),
    ]
    for path in candidates:
        if path is None:
            continue
        # Some legacy rows store a host path the container can't see; fall back
        # to <dir>/<user>/<file>, the layout every writer actually uses.
        if not path.is_file():
            for base in (store.gpx_dir, store.fit_dir, store.map_dir):
                alt = base / path.parent.name / path.name
                if alt.is_file():
                    path = alt
                    break
        if not path.is_file():
            continue
        if not apply:
            logger.info("[files] would delete %s", path)
            continue
        path.unlink()
        logger.info("[files] deleted %s", path)


def purge_db(
    store: ActivityStore, user_id: int, user_name: str,
    targets: list[dict], apply: bool, with_files: bool,
) -> None:
    conn = store._conn
    doomed = list(targets) + _reimported_garmin_rows(store, user_id, targets)

    for row in doomed:
        label = f"{row['source']} {row['garmin_activity_id']} ({row['start_time_utc']}, {row.get('activity_name')!r})"
        if with_files:
            _delete_files(store, user_name, row, apply)
        if not apply:
            logger.info("[db] would delete row %s", label)
            continue
        for table in CHILD_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE activity_id = ?", (row["id"],))
        conn.execute("DELETE FROM activities WHERE id = ?", (row["id"],))
        logger.info("[db] deleted row %s", label)

    if apply:
        conn.commit()

    # Un-suppress genuine Garmin activities whose only "duplicate" was a Wahoo
    # workout we just removed. Under --dry-run the Wahoo rows are still there,
    # so the overlap check is evaluated as if the deletions had happened.
    doomed_ids = [r["id"] for r in doomed]
    exclusion = ",".join("?" for _ in doomed_ids) or "NULL"
    orphans = conn.execute(
        f"""
        SELECT id, garmin_activity_id, start_time_utc, activity_name FROM activities g
        WHERE g.user_id = ? AND g.source = 'GarminNoStra'
          AND g.suppressed = 'wahoo_garmin_duplicate'
          AND g.id NOT IN ({exclusion})
          AND NOT EXISTS (
            SELECT 1 FROM activities w
            WHERE w.user_id = g.user_id AND w.source = 'WahooNoStra'
              AND w.id NOT IN ({exclusion})
              AND CAST(strftime('%s', w.start_time_utc) AS INTEGER)
                  < CAST(strftime('%s', g.start_time_utc) AS INTEGER) + COALESCE(g.duration_s, 0)
              AND CAST(strftime('%s', w.start_time_utc) AS INTEGER) + COALESCE(w.duration_s, 0)
                  > CAST(strftime('%s', g.start_time_utc) AS INTEGER)
          )
        """,
        [user_id, *doomed_ids, *doomed_ids],
    ).fetchall()

    for row in orphans:
        if not apply:
            logger.info(
                "[db] would clear suppressed flag on %s (%s, %r)",
                row["garmin_activity_id"], row["start_time_utc"], row["activity_name"],
            )
            continue
        conn.execute("UPDATE activities SET suppressed = NULL WHERE id = ?", (row["id"],))
        logger.info(
            "[db] cleared suppressed flag on %s (%s, %r)",
            row["garmin_activity_id"], row["start_time_utc"], row["activity_name"],
        )
    if apply:
        conn.commit()


# ── entry point ──────────────────────────────────────────────────────────────

def run(config_path: str, user_name: str, ids: list[str], targets_arg: list[str],
        apply: bool, force: bool) -> int:
    cfg = load_config(config_path)
    storage_cfg = cfg.get("storage", {})
    timeout = int(cfg.get("sync", {}).get("request_timeout_s", 30))

    user_cfg = next((u for u in cfg.get("users", []) if u.get("name") == user_name), None)
    if user_cfg is None:
        logger.error("No [[users]] block named %r in %s.", user_name, config_path)
        return 2

    store = ActivityStore(
        db_path=storage_cfg.get("db_path", "/data/garmin_nostra.db"),
        gpx_dir=storage_cfg.get("gpx_dir", "/data/gpx"),
        fit_dir=storage_cfg.get("fit_dir", "/data/fit"),
        map_dir=storage_cfg.get("map_dir", "/data/maps"),
        token_dir=storage_cfg.get("token_dir", "/tokens"),
    )
    try:
        row = store._conn.execute(
            "SELECT id FROM users WHERE name = ?", (user_name,)
        ).fetchone()
        if row is None:
            logger.error("User %r is in the config but not in the DB.", user_name)
            return 2
        user_id = row["id"]
        user_cfg = {**user_cfg, "_user_id": user_id}

        rows = _load_targets(store, user_id, ids)
        if not rows:
            logger.error("None of the given ids matched a Wahoo activity — nothing to do.")
            return 1

        logger.info(
            "%s %d activit%s for user %s (targets: %s)",
            "PURGING" if apply else "DRY RUN —", len(rows),
            "y" if len(rows) == 1 else "ies", user_name, ",".join(targets_arg),
        )
        for r in rows:
            logger.info(
                "  %s  %s  %s  posted=%s caldav=%s",
                r["garmin_activity_id"], r["start_time_utc"],
                r.get("activity_name"), r.get("mastodon_posted"), r.get("caldav_pushed"),
            )
        posted = [r["garmin_activity_id"] for r in rows if r.get("mastodon_posted")]
        if posted:
            logger.warning(
                "%d of these have a Mastodon post out (%s). This tool does not "
                "retract posts — delete them by hand if you want them gone.",
                len(posted), ", ".join(posted),
            )

        # Upstream first: the DB rows carry the start times everything else is
        # matched on, so they are the last thing to go.
        if "garmin" in targets_arg:
            purge_garmin(store, user_cfg, rows, apply, force, timeout)
        if "caldav" in targets_arg:
            purge_caldav(cfg, rows, apply, timeout)
        if "db" in targets_arg:
            purge_db(store, user_id, user_name, rows, apply, "files" in targets_arg)
        elif "files" in targets_arg:
            for r in rows:
                _delete_files(store, user_name, r, apply)

        if not apply:
            logger.info("Dry run complete — nothing was deleted. Re-run with --apply.")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", help="Path to config.toml")
    parser.add_argument("--user", required=True, help="[[users]] name, e.g. vinz")
    parser.add_argument("--ids", required=True, help="Comma-separated Wahoo workout ids")
    parser.add_argument(
        "--targets", default=",".join(ALL_TARGETS),
        help=f"Comma-separated subset of {','.join(ALL_TARGETS)} (default: all)",
    )
    parser.add_argument("--apply", action="store_true", help="Actually delete (default: dry run)")
    parser.add_argument(
        "--force", action="store_true",
        help="Allow deleting a Garmin activity the DB holds as a primary (dangerous)",
    )
    args = parser.parse_args()

    ids = [i.strip() for i in args.ids.split(",") if i.strip()]
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    unknown = [t for t in targets if t not in ALL_TARGETS]
    if unknown:
        parser.error(f"Unknown target(s): {', '.join(unknown)}. Valid: {', '.join(ALL_TARGETS)}")

    sys.exit(run(args.config, args.user, ids, targets, args.apply, args.force))
