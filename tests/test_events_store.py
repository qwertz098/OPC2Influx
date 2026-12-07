"""events.db: incidents per period for the dashboard chart, and stored log warnings."""
import logging
import time
import pytest

from app import events_store as ES


def test_points_and_subjects_count_incidents_only():
    now = time.time()
    ES.add_event("warning", "alarm", "High temp", "a", ts=now - 2)
    ES.add_event("warning", "alarm", "High temp", "b", ts=now - 1)
    ES.add_event("error", "influx:t1", "Main DB", "c", ts=now)
    ES.add_event("info", "alarm", "High temp", "quiet setup", ts=now)          # no incident
    ES.add_event("info", "alarm", "High temp", "within cooldown", incident=True, ts=now - 0.5)
    ES.add_event("warning", "alarm", "Old", "d", ts=now - 7200)
    ES.flush()
    assert [s for _, s, _ in ES.points(now - 60)] == ["Main DB", "High temp", "High temp", "High temp"]
    assert [s for _, s, _ in ES.points(now - 60, ["Main DB"])] == ["Main DB"]
    assert len(ES.points(0, ["High temp", "Old"])) == 4
    assert ES.subjects() == [("High temp", "alarm", 3), ("Main DB", "influx", 1), ("Old", "alarm", 1)]


def test_log_warnings_are_stored_info_is_not():
    from app.log_buffer import LogBuffer
    buf = LogBuffer()
    log = logging.getLogger("test.events.log")
    log.addHandler(buf)
    try:
        log.info("just info")
        log.warning("careful")
        log.error("broken")
    finally:
        log.removeHandler(buf)
    ES.flush()
    # the app's own buffer on the root logger may store them a second time, formatted
    warn = [t for _, _, t in ES.logs(logging.WARNING)]
    assert warn[0].endswith("broken") and any(t.endswith("careful") for t in warn)
    assert not any("just info" in t for t in warn)
    assert all(t.endswith("broken") for _, _, t in ES.logs(logging.ERROR))


def test_add_alarm_stores_the_event_with_a_readable_subject(minimal_state):
    from app.config import InfluxTargetConfig
    minimal_state.config.influxdb.targets = [InfluxTargetConfig(id="t1", display_name="Main DB")]
    minimal_state.add_alarm("error", "influx:t1", "write failed")
    minimal_state.add_alarm("warning", "alarm", "Hot: 99 > 50", subject="Hot")
    minimal_state.add_alarm("info", "report", "sent")
    ES.flush()
    assert sorted(ES.subjects()) == [("Hot", "alarm", 1), ("Main DB", "influx", 1)]


@pytest.mark.asyncio
async def test_incidents_endpoint(async_client):
    import app.main as main_mod
    state = main_mod.app.state.runtime
    since = time.time() - 1
    for _ in range(3):
        state.add_alarm("warning", "alarm", "x", subject="Rule A")
    state.add_alarm("warning", "stale", "y", subject="Sensor B")
    data = (await async_client.get(f"/dashboard/incidents?since={since}")).json()
    assert len(data["ts"]) == 4 and not data["truncated"]
    assert [data["subjects"][i] for i in data["s"]] == ["Rule A"] * 3 + ["Sensor B"]   # oldest first
    data = (await async_client.get(f"/dashboard/incidents?since={since}&subject=Sensor+B")).json()
    assert data["subjects"] == ["Sensor B"] and len(data["ts"]) == 1
    picker = (await async_client.get("/dashboard/incident-subjects")).json()
    assert picker == [{"name": "Rule A", "kind": "Alarm rule", "n": 3},
                      {"name": "Sensor B", "kind": "Stale value", "n": 1}]


@pytest.mark.asyncio
async def test_log_card_warnings_come_from_the_database(async_client):
    ES.add_log(time.time(), logging.WARNING, "from before the restart")
    resp = await async_client.get("/dashboard/log?level=warning")
    assert "from before the restart" in resp.text
    resp = await async_client.get("/dashboard/log")
    assert "from before the restart" not in resp.text         # All: memory since the start


def test_incidents_kept_for_good_other_events_pruned(monkeypatch):
    old = time.time() - (ES.KEEP_EVENT_DAYS + 10) * 86400
    ES.add_event("warning", "alarm", "Ancient", "incident", ts=old)
    ES.add_event("info", "alarm", "Ancient", "no incident", ts=old)
    ES.add_event("info", "alarm", "Recent", "no incident", ts=time.time())
    monkeypatch.setattr(ES, "_last_prune", 0.0)
    ES.flush()
    import sqlite3
    db = sqlite3.connect(ES.db_path())
    rows = db.execute("SELECT subject, incident FROM events ORDER BY subject").fetchall()
    db.close()
    assert rows == [("Ancient", 1), ("Recent", 0)]
