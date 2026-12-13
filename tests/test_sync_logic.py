"""Tests for sync orchestration logic — process_user and process_user_wahoo.

All external I/O (Garmin API, Wahoo API, Mastodon, CalDAV) is mocked so
these tests run offline and never touch real services.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

from sync import _apply_sync_keyword, _mastodon_visibility, process_user, process_user_wahoo


# ── Helpers ───────────────────────────────────────────────────────────────────

def _old_enough(fixture: dict) -> dict:
    """Return activity with startTimeGMT set to 1 hour ago (passes the 10-min gate)."""
    act = dict(fixture)
    act["startTimeGMT"] = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    ).strftime("%Y-%m-%d %H:%M:%S")
    act["startTimeLocal"] = act["startTimeGMT"]
    return act


def _too_recent(fixture: dict) -> dict:
    """Return activity with startTimeGMT set to 2 minutes ago (fails the 10-min gate)."""
    act = dict(fixture)
    act["startTimeGMT"] = (
        datetime.now(timezone.utc) - timedelta(minutes=2)
    ).strftime("%Y-%m-%d %H:%M:%S")
    act["startTimeLocal"] = act["startTimeGMT"]
    return act


def _make_garmin_client(activities: list):
    """Return a mock GarminClient whose get_activities_since returns *activities*."""
    client = MagicMock()
    client.get_activities_since.return_value = activities
    client.get_gpx.return_value = b""
    client.get_fit.return_value = b""
    return client


def _make_wahoo_client(workouts: list, summary: dict | None = None, fit_data: bytes = b"FIT"):
    client = MagicMock()
    client.get_workouts_since.return_value = workouts
    client.get_workout_summary.return_value = summary or {}
    client.get_fit.return_value = fit_data
    return client


def _make_bot():
    bot = MagicMock()
    bot.post_activity.return_value = "MOCK_STATUS_ID"
    return bot


def _base_user_cfg(overrides: dict | None = None) -> dict:
    cfg = {
        "name": "testuser",
        "garmin_username": "test@example.invalid",
        "garmin_password": "secret",
        "mastodon_handle": "@testuser@social.example.invalid",
        "caldav_enabled": False,
        "mastodon_public": False,
    }
    if overrides:
        cfg.update(overrides)
    return cfg


# ── Garmin sync — basic flow ──────────────────────────────────────────────────

@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_new_activity_is_stored(MockGarmin, mock_render, store, user_cfg, garmin_running):
    act = _old_enough(garmin_running)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()

    process_user(user_cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(user_cfg)
    fetched = store.get_activity(uid, str(garmin_running["activityId"]))
    assert fetched is not None
    assert fetched["activity_type"] == "running"


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_mastodon_posted_for_running(MockGarmin, mock_render, store, user_cfg, garmin_running):
    act = _old_enough(garmin_running)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()

    process_user(user_cfg, store, bot, None, lookback_days=7)

    bot.post_activity.assert_called_once()
    uid = store.upsert_user(user_cfg)
    fetched = store.get_activity(uid, str(garmin_running["activityId"]))
    assert fetched["mastodon_posted"] == 1
    assert fetched["mastodon_status_id"] == "MOCK_STATUS_ID"


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_too_recent_activity_is_skipped(MockGarmin, mock_render, store, user_cfg, garmin_running):
    act = _too_recent(garmin_running)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()

    process_user(user_cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(user_cfg)
    assert store.get_activity(uid, str(garmin_running["activityId"])) is None
    bot.post_activity.assert_not_called()


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_indoor_cycling_deferred_no_mastodon(MockGarmin, mock_render, store, user_cfg, garmin_indoor_cycling):
    """Indoor cycling activities are saved but integrations are deferred to the next cycle."""
    act = _old_enough(garmin_indoor_cycling)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()

    process_user(user_cfg, store, bot, None, lookback_days=7)

    bot.post_activity.assert_not_called()
    uid = store.upsert_user(user_cfg)
    fetched = store.get_activity(uid, str(garmin_indoor_cycling["activityId"]))
    # Activity is in DB but not yet posted
    assert fetched is not None
    assert fetched["mastodon_posted"] == 0


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_indoor_cycling_posted_on_second_run(MockGarmin, mock_render, store, user_cfg, garmin_indoor_cycling):
    """On a second sync the indoor cycling activity has mastodon_posted=0 (was deferred),
    so it should now be posted."""
    act = _old_enough(garmin_indoor_cycling)
    client = _make_garmin_client([act])
    MockGarmin.return_value = client
    bot = _make_bot()

    # First run — deferred
    process_user(user_cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 0

    # Second run — same activity returned again by Garmin (re-fetched via 2h lookback)
    process_user(user_cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 1


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_already_posted_is_not_posted_again(MockGarmin, mock_render, store, user_cfg, garmin_running):
    """An activity already marked mastodon_posted=1 must not trigger another post."""
    act = _old_enough(garmin_running)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()

    process_user(user_cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 1

    # Second run — activity is known and already posted
    process_user(user_cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 1  # not called again


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_mastodon_suppressed_by_type(MockGarmin, mock_render, store, user_cfg, garmin_running):
    act = _old_enough(garmin_running)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()
    cfg = _base_user_cfg({"mastodon_suppress_types": ["running"]})

    process_user(cfg, store, bot, None, lookback_days=7)
    bot.post_activity.assert_not_called()


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_caldav_pushed_when_enabled(MockGarmin, mock_render, store, user_cfg, garmin_running):
    act = _old_enough(garmin_running)
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()
    caldav = MagicMock()
    cfg = _base_user_cfg({"caldav_enabled": True})

    process_user(cfg, store, bot, caldav, lookback_days=7)
    caldav.push.assert_called_once()
    uid = store.upsert_user(cfg)
    fetched = store.get_activity(uid, str(garmin_running["activityId"]))
    assert fetched["caldav_pushed"] == 1


# ── Garmin sync — duplicate / dedup ──────────────────────────────────────────

@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_dedup_with_wahoo_suppresses_matching_activity(MockGarmin, mock_render, store, user_cfg, garmin_cycling):
    """When a Wahoo activity overlapping the same time window already exists, the
    Garmin activity is persisted as `suppressed` (an audit trail) and not posted.

    Cross-source dedup is handled uniformly by ActivityStore.save_activity's
    interval-overlap suppression — there is no separate start-time pre-check that
    drops the row without a trace."""
    from wahoo import map_wahoo_activity
    from conftest import load_fixture

    # Store the matching Wahoo activity first
    uid = store.upsert_user(user_cfg)
    w_workout = load_fixture("wahoo_workout_cycling.json")
    w_summary = load_fixture("wahoo_summary_cycling.json")
    # Use same start time as our Garmin fixture
    garmin_start = "2023-06-25 08:52:35"
    w_workout = dict(w_workout)
    w_workout["starts"] = "2023-06-25T08:52:35.000Z"
    w_summary = dict(w_summary)
    w_summary["started_at"] = "2023-06-25T08:52:35.000Z"
    wahoo_row = map_wahoo_activity(uid, w_workout, w_summary)
    store.save_wahoo_activity(uid, wahoo_row)

    act = _old_enough(garmin_cycling)
    act["startTimeGMT"] = garmin_start
    act["startTimeLocal"] = "2023-06-25 10:52:35"
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()

    process_user(user_cfg, store, bot, None, lookback_days=7)

    # Garmin activity is stored but suppressed, and not posted to Mastodon
    fetched = store.get_activity(uid, str(garmin_cycling["activityId"]))
    assert fetched is not None
    assert fetched["suppressed"] == "wahoo_garmin_duplicate"
    bot.post_activity.assert_not_called()


# ── Wahoo sync — basic flow ───────────────────────────────────────────────────

@patch("sync.WahooClient")
def test_wahoo_new_activity_is_stored(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    client = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    MockWahoo.return_value = client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "test_cid",
        "wahoo_client_secret": "test_csecret",
        "wahoo_refresh_token": "test_rtoken",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"]))
    assert fetched is not None
    assert fetched["source"] == "WahooNoStra"
    assert fetched["mastodon_status_id"] == "MOCK_STATUS_ID"


@patch("sync.WahooClient")
def test_wahoo_indoor_cycling_power_stored(MockWahoo, store, wahoo_workout_indoor, wahoo_summary_indoor):
    workout = dict(wahoo_workout_indoor)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    client = _make_wahoo_client([workout], summary=wahoo_summary_indoor)
    MockWahoo.return_value = client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_indoor["id"]))
    assert fetched["avg_power_w"] == pytest.approx(139.0)
    assert fetched["normalized_power_w"] == pytest.approx(146.0)


@patch("sync.WahooClient")
def test_wahoo_too_recent_activity_is_skipped(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(minutes=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    MockWahoo.return_value = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    assert store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"])) is None
    bot.post_activity.assert_not_called()


@patch("sync.WahooClient")
def test_wahoo_already_posted_is_not_posted_again(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    MockWahoo.return_value = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 1

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 1  # not called again


@patch("sync.render_map", return_value=None)
@patch("sync.WahooClient")
def test_wahoo_retry_reattaches_map_image(MockWahoo, mock_render, store,
                                          wahoo_workout_cycling, wahoo_summary_cycling):
    """If the first Mastodon post fails, the retry on the next cycle must
    re-attach the map rendered on the first run (from disk) rather than posting
    text-only — the known-activity branch reconstructs map_path/elevation_path."""
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    MockWahoo.return_value = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    bot = MagicMock()
    # First post fails, second (retry) succeeds
    bot.post_activity.side_effect = [Exception("mastodon down"), "STATUS_RETRY"]
    cfg = _base_user_cfg({
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
    })

    # First cycle: workout saved, post attempted and fails -> mastodon_posted stays 0
    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    uid = store.upsert_user(cfg)
    assert store.get_wahoo_activity(uid, str(workout["id"]))["mastodon_posted"] == 0

    # Simulate the map that the first run would have rendered onto disk
    map_file = store.map_path(cfg["name"], str(workout["id"]))
    map_file.parent.mkdir(parents=True, exist_ok=True)
    map_file.write_bytes(b"PNGDATA")

    # Second cycle: retry re-posts, and must pass the on-disk map (arg index 2)
    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    assert bot.post_activity.call_count == 2
    retry_args = bot.post_activity.call_args
    assert retry_args[0][2] == map_file  # map_image_path, not None


@patch("sync.WahooClient")
def test_wahoo_skipped_workout_is_not_processed(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    MockWahoo.return_value = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
    })

    uid = store.upsert_user(cfg)
    store.mark_wahoo_skipped(uid, str(wahoo_workout_cycling["id"]), "401 Unauthorized")

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    assert store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"])) is None
    bot.post_activity.assert_not_called()


# ── Wahoo → Garmin bridge (wahoo_sync_to_garmin) ─────────────────────────────

@patch("sync.GarminClient")
@patch("sync.WahooClient")
def test_wahoo_to_garmin_bridge_uploads_fit(MockWahoo, MockGarmin, store, wahoo_workout_indoor, wahoo_summary_indoor):
    """When wahoo_sync_to_garmin=True, the FIT file is uploaded to Garmin."""
    workout = dict(wahoo_workout_indoor)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    fit_bytes = b"FITDATA"
    wahoo_client = _make_wahoo_client([workout], summary=wahoo_summary_indoor, fit_data=fit_bytes)
    MockWahoo.return_value = wahoo_client

    garmin_client = MagicMock()
    MockGarmin.return_value = garmin_client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_sync_to_garmin": True,
        "wahoo_client_id": "cid",
        "wahoo_client_secret": "cs",
        "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    garmin_client.upload_fit.assert_called_once()
    upload_args = garmin_client.upload_fit.call_args
    assert upload_args[0][0] == fit_bytes

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_indoor["id"]))
    assert fetched["wahoo_synced_to_garmin"] == 1


@patch("sync.GarminClient")
@patch("sync.WahooClient")
def test_wahoo_to_garmin_bridge_skips_if_no_fit(MockWahoo, MockGarmin, store, wahoo_workout_indoor, wahoo_summary_indoor):
    """If WahooClient.get_fit returns None, no upload attempt is made."""
    workout = dict(wahoo_workout_indoor)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    wahoo_client = _make_wahoo_client([workout], summary=wahoo_summary_indoor, fit_data=None)
    MockWahoo.return_value = wahoo_client

    garmin_client = MagicMock()
    MockGarmin.return_value = garmin_client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_sync_to_garmin": True,
        "wahoo_client_id": "cid",
        "wahoo_client_secret": "cs",
        "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    garmin_client.upload_fit.assert_not_called()


@patch("sync.GarminClient")
@patch("sync.WahooClient")
def test_wahoo_to_garmin_bridge_handles_duplicate_gracefully(MockWahoo, MockGarmin, store, wahoo_workout_indoor, wahoo_summary_indoor):
    """If Garmin rejects the upload as a duplicate, the activity is still marked synced."""
    workout = dict(wahoo_workout_indoor)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    wahoo_client = _make_wahoo_client([workout], summary=wahoo_summary_indoor, fit_data=b"FIT")
    MockWahoo.return_value = wahoo_client

    garmin_client = MagicMock()
    garmin_client.upload_fit.side_effect = Exception("duplicate activity")
    MockGarmin.return_value = garmin_client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_sync_to_garmin": True,
        "wahoo_client_id": "cid",
        "wahoo_client_secret": "cs",
        "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_indoor["id"]))
    # "duplicate" in error message → marked as synced, not an error
    assert fetched["wahoo_synced_to_garmin"] == 1


@patch("sync.GarminClient")
@patch("sync.WahooClient")
def test_wahoo_to_garmin_bridge_does_not_retry_after_success(MockWahoo, MockGarmin, store, wahoo_workout_indoor, wahoo_summary_indoor):
    """Second sync run must not call upload_fit again for an already-synced activity."""
    workout = dict(wahoo_workout_indoor)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    wahoo_client = _make_wahoo_client([workout], summary=wahoo_summary_indoor, fit_data=b"FIT")
    MockWahoo.return_value = wahoo_client
    garmin_client = MagicMock()
    MockGarmin.return_value = garmin_client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "wahoo_sync_to_garmin": True,
        "wahoo_client_id": "cid",
        "wahoo_client_secret": "cs",
        "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    assert garmin_client.upload_fit.call_count == 1

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    assert garmin_client.upload_fit.call_count == 1  # not called again


# ── "both" mode — Wahoo + Garmin with cross-source dedup ──────────────────────

@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
@patch("sync.WahooClient")
def test_both_mode_garmin_duplicate_suppressed(MockWahoo, MockGarmin, mock_render,
                                                store, wahoo_workout_cycling, wahoo_summary_cycling,
                                                garmin_cycling):
    """In 'both' mode: Wahoo activity is stored first, then the same Garmin activity
    (same start time) is suppressed and not posted to Mastodon."""
    start_iso = "2023-06-25T08:52:35.000Z"
    start_gmt = "2023-06-25 08:52:35"

    # Wahoo returns this workout
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = start_iso
    wahoo_summary = dict(wahoo_summary_cycling)
    wahoo_summary["started_at"] = start_iso
    wahoo_client = _make_wahoo_client([workout], summary=wahoo_summary)
    MockWahoo.return_value = wahoo_client

    # Garmin returns same time window as the Wahoo workout
    garmin_act = dict(garmin_cycling)
    garmin_act["startTimeGMT"] = start_gmt
    garmin_act["startTimeLocal"] = "2023-06-25 10:52:35"
    garmin_act["duration"] = float(wahoo_summary["duration_total_accum"])
    garmin_client = _make_garmin_client([garmin_act])
    MockGarmin.return_value = garmin_client

    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "both",
        "wahoo_client_id": "cid",
        "wahoo_client_secret": "cs",
        "wahoo_refresh_token": "rt",
    })

    # Run Wahoo side (as sync._run_inner would for source='both')
    process_user_wahoo(cfg, store, bot, None, lookback_days=7, tag_source=True)
    # Run Garmin side — cross-source suppression happens in save_activity
    process_user(cfg, store, bot, None, lookback_days=7,
                 tag_source=True, skip_kudos=True)

    uid = store.upsert_user(cfg)
    garmin_fetched = store.get_activity(uid, str(garmin_cycling["activityId"]))
    wahoo_fetched = store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"]))

    # Wahoo activity is fully processed
    assert wahoo_fetched is not None
    assert wahoo_fetched["mastodon_posted"] == 1

    # Garmin duplicate is either absent (skipped by near-time check) or suppressed
    if garmin_fetched is not None:
        assert garmin_fetched["suppressed"] is not None
        assert garmin_fetched["mastodon_posted"] == 0


# ── Conditional sync — keyword gate ───────────────────────────────────────────

@pytest.mark.parametrize("name, expected", [
    ("Morning Ride sync", (True, "Morning Ride")),
    ("SYNC ride",         (True, "ride")),
    ("resync test",       (True, "test")),
    ("sync",              (True, None)),          # nothing left but the marker
    ("Morning Ride",      (False, "Morning Ride")),
    ("",                  (False, "")),
    (None,                (False, None)),
])
def test_apply_sync_keyword(name, expected):
    assert _apply_sync_keyword(name, "sync") == expected


def test_apply_sync_keyword_disabled_passes_everything_through():
    assert _apply_sync_keyword("Morning Ride", None) == (True, "Morning Ride")
    assert _apply_sync_keyword("Morning Ride", "") == (True, "Morning Ride")


def test_apply_sync_keyword_spanning_words():
    """A multi-word keyword matches no single word — the substring is cut instead."""
    assert _apply_sync_keyword("Ride please sync now", "please sync") == (True, "Ride now")


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_unmarked_activity_leaves_no_row(MockGarmin, mock_render, store, garmin_running):
    act = _old_enough(garmin_running)          # "Morning Run" — no keyword
    client = _make_garmin_client([act])
    MockGarmin.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({"conditional_sync_garmin_key": "sync"})

    process_user(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    assert store.get_activity(uid, str(garmin_running["activityId"])) is None
    bot.post_activity.assert_not_called()
    client.get_gpx.assert_not_called()
    client.get_fit.assert_not_called()


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_marked_activity_syncs_with_keyword_stripped(MockGarmin, mock_render, store, garmin_running):
    act = _old_enough(garmin_running)
    act["activityName"] = "Morning Run sync"
    MockGarmin.return_value = _make_garmin_client([act])
    bot = _make_bot()
    cfg = _base_user_cfg({"conditional_sync_garmin_key": "sync"})

    process_user(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_activity(uid, str(garmin_running["activityId"]))
    assert fetched["activity_name"] == "Morning Run"
    assert fetched["mastodon_posted"] == 1
    # raw_json keeps the untouched upstream name
    assert json.loads(fetched["raw_json"])["activityName"] == "Morning Run sync"


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_rename_into_keyword_is_picked_up_on_next_cycle(MockGarmin, mock_render, store, garmin_running):
    """An activity skipped for lacking the keyword syncs once the user adds it."""
    act = _old_enough(garmin_running)
    client = _make_garmin_client([act])
    MockGarmin.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({"conditional_sync_garmin_key": "sync"})

    process_user(cfg, store, bot, None, lookback_days=7)
    uid = store.upsert_user(cfg)
    assert store.get_activity(uid, str(garmin_running["activityId"])) is None

    # User renames the activity in Garmin Connect, then the next cycle runs
    act["activityName"] = "Morning Run sync"
    client.get_activities_since.return_value = [act]

    process_user(cfg, store, bot, None, lookback_days=7)

    fetched = store.get_activity(uid, str(garmin_running["activityId"]))
    assert fetched is not None
    assert fetched["activity_name"] == "Morning Run"
    bot.post_activity.assert_called_once()


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_rename_refreshes_name_of_pending_post(MockGarmin, mock_render, store, garmin_indoor_cycling):
    """Indoor cycling defers its post one cycle — a rename in between must reach it."""
    act = _old_enough(garmin_indoor_cycling)
    act["activityName"] = "Trainer sync"
    client = _make_garmin_client([act])
    MockGarmin.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({"conditional_sync_garmin_key": "sync"})

    process_user(cfg, store, bot, None, lookback_days=7)
    uid = store.upsert_user(cfg)
    assert store.get_activity(uid, str(garmin_indoor_cycling["activityId"]))["activity_name"] == "Trainer"
    bot.post_activity.assert_not_called()

    act["activityName"] = "Sweet Spot 2x20 sync"
    client.get_activities_since.return_value = [act]

    process_user(cfg, store, bot, None, lookback_days=7)

    fetched = store.get_activity(uid, str(garmin_indoor_cycling["activityId"]))
    assert fetched["activity_name"] == "Sweet Spot 2x20"
    assert fetched["mastodon_posted"] == 1
    # The post carries the refreshed name, not the one stored on the first pass
    assert bot.post_activity.call_args[0][1]["activity_name"] == "Sweet Spot 2x20"


@patch("sync.render_map", return_value=None)
@patch("sync.GarminClient")
def test_garmin_removing_keyword_halts_a_pending_post(MockGarmin, mock_render, store, garmin_indoor_cycling):
    act = _old_enough(garmin_indoor_cycling)
    act["activityName"] = "Trainer sync"
    client = _make_garmin_client([act])
    MockGarmin.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({"conditional_sync_garmin_key": "sync"})

    process_user(cfg, store, bot, None, lookback_days=7)   # stored, post deferred
    bot.post_activity.assert_not_called()

    act["activityName"] = "Trainer"                        # user removes the marker
    client.get_activities_since.return_value = [act]

    process_user(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    bot.post_activity.assert_not_called()
    assert store.get_activity(uid, str(garmin_indoor_cycling["activityId"]))["mastodon_posted"] == 0


@patch("sync.WahooClient")
def test_wahoo_unmarked_workout_costs_no_api_call(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    workout = dict(wahoo_workout_cycling)      # "Outdoor Ride" — no keyword
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    client = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    MockWahoo.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
        "conditional_sync_wahoo_key": "sync",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    assert store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"])) is None
    client.get_workout_summary.assert_not_called()
    client.get_fit.assert_not_called()
    bot.post_activity.assert_not_called()


@patch("sync.WahooClient")
def test_wahoo_rename_into_keyword_is_picked_up_on_next_cycle(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    workout = dict(wahoo_workout_cycling)
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    client = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    MockWahoo.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
        "conditional_sync_wahoo_key": "sync",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)
    uid = store.upsert_user(cfg)
    assert store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"])) is None

    workout["name"] = "Outdoor Ride sync"
    client.get_workouts_since.return_value = [workout]

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"]))
    assert fetched is not None
    assert fetched["activity_name"] == "Outdoor Ride"
    bot.post_activity.assert_called_once()


# ── Wahoo's two name fields ───────────────────────────────────────────────────
# workout["name"] is the head unit's title and never changes; a rename in the
# Wahoo app writes workout_summary["name"]. Reading only the former made
# conditional sync impossible to trigger, since the top-level name is the one
# field a user cannot edit.

def _renamed(workout: dict, new_name: str) -> dict:
    """Return *workout* renamed the way the Wahoo app does it.

    The rename goes on the summary and the device title is left alone —
    deliberately without touching 'edited', which upstream does not set for a
    rename (see wahoo_display_name).
    """
    out = dict(workout)
    out["workout_summary"] = {**(workout.get("workout_summary") or {}), "name": new_name}
    return out


@patch("sync.WahooClient")
def test_wahoo_keyword_in_app_rename_is_honoured(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    """A marker typed into the Wahoo app syncs, though the device title lacks it."""
    workout = _renamed(wahoo_workout_cycling, "Bad Krozingen sync")
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert workout["name"] == "Outdoor Ride"  # device title untouched, as upstream

    summary = {**wahoo_summary_cycling, "name": "Bad Krozingen sync"}
    client = _make_wahoo_client([workout], summary=summary)
    MockWahoo.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
        "conditional_sync_wahoo_key": "sync",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"]))
    assert fetched is not None
    # Stored under the rename, marker stripped — not the device's "Outdoor Ride".
    assert fetched["activity_name"] == "Bad Krozingen"


@patch("sync.WahooClient")
def test_wahoo_keyword_on_device_title_still_honoured(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    """Marking the workout on the ELEMNT itself counts too, rename or not."""
    workout = _renamed(wahoo_workout_cycling, "Bad Krozingen")   # rename, no marker
    workout["name"] = "Outdoor Ride sync"                        # marker on the device
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    summary = {**wahoo_summary_cycling, "name": "Bad Krozingen"}
    client = _make_wahoo_client([workout], summary=summary)
    MockWahoo.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
        "conditional_sync_wahoo_key": "sync",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"]))
    assert fetched is not None
    # The marker was never in the name we store, so there is nothing to strip.
    assert fetched["activity_name"] == "Bad Krozingen"


@patch("sync.WahooClient")
def test_wahoo_unmarked_rename_still_costs_no_api_call(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    """Renaming without the marker does not sneak a workout past the gate."""
    workout = _renamed(wahoo_workout_cycling, "Bad Krozingen")
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    client = _make_wahoo_client([workout], summary=wahoo_summary_cycling)
    MockWahoo.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
        "conditional_sync_wahoo_key": "sync",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    assert store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"])) is None
    client.get_workout_summary.assert_not_called()


@patch("sync.WahooClient")
def test_wahoo_rename_reaches_mastodon_without_conditional_sync(MockWahoo, store, wahoo_workout_cycling, wahoo_summary_cycling):
    """With no keyword configured at all, a rename is still what gets posted."""
    workout = _renamed(wahoo_workout_cycling, "Bad Krozingen")
    workout["starts"] = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    summary = {**wahoo_summary_cycling, "name": "Bad Krozingen"}
    client = _make_wahoo_client([workout], summary=summary)
    MockWahoo.return_value = client
    bot = _make_bot()
    cfg = _base_user_cfg({
        "source": "wahoo",
        "wahoo_client_id": "cid", "wahoo_client_secret": "cs", "wahoo_refresh_token": "rt",
    })

    process_user_wahoo(cfg, store, bot, None, lookback_days=7)

    uid = store.upsert_user(cfg)
    fetched = store.get_wahoo_activity(uid, str(wahoo_workout_cycling["id"]))
    assert fetched is not None
    assert fetched["activity_name"] == "Bad Krozingen"


@pytest.mark.parametrize("value,expected", [
    (True, "public"),
    ("listed", "unlisted"),
    ("followers", "private"),
    (False, "direct"),
    (None, "direct"),
])
def test_mastodon_visibility_mapping(value, expected):
    assert _mastodon_visibility(value) == expected
