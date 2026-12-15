"""Fixes from the quality review: escaping, watchdog mails, alarm rules, NaN, booleans,
field type conflicts, retention, JSON-only device write settings."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import aiosqlite
import pytest

from app.alerting import rule_checker as RC
from app.config import AlarmRuleConfig, AppConfig, InfluxTargetConfig, ServerConfig, SubscriptionConfig


# ── Signal names are escaped before innerHTML ────────────────────────────────
@pytest.mark.asyncio
async def test_signal_search_lists_escape_names(async_client):
    page = (await async_client.get("/config/alerts")).text
    assert page.count("${esc(s.label)}") == 2 and "const esc =" in page
    import io
    viewer = io.open("templates/data_viewer.html", encoding="utf-8").read()
    assert "${esc(s.label)}" in viewer and 'data-key="${esc(key)}"' in viewer


# ── Watchdog: no mail cooldown, failed mails are sent again ──────────────────
def _watchdog(results):
    from app.watchdog.monitor import WatchdogService
    cfg = AppConfig()
    cfg.alerts.watchdog.connection_loss_alert_delay_seconds = 0
    cfg.servers.servers = [ServerConfig(id="s", display_name="PLC", endpoint_url="opc.tcp://x:4840")]
    mails, alarms = [], []

    async def send_alert(key, subject, body, cooldown=None):
        mails.append((subject, cooldown))
        return results.pop(0) if results else True

    st = NS(connected=False, alerted=False, last_error="x", reconnect_attempts=1)
    state = NS(config=cfg, alert_manager=NS(send_alert=send_alert), influx_status={},
               server_status={"s": st}, add_alarm=lambda *a, **k: alarms.append(a[2]))
    return WatchdogService(state), st, mails, alarms


def test_second_outage_is_mailed_and_without_cooldown():
    svc, st, mails, alarms = _watchdog([])
    for connected in (False, False, True, False, False):
        st.connected = connected
        asyncio.run(svc._check())
    subjects = [m[0] for m in mails]
    assert subjects == ["Connection lost: PLC", "Connection restored: PLC", "Connection lost: PLC"]
    assert all(m[1] == 0 for m in mails)
    assert alarms.count("OPC UA connection lost: PLC") == 2


def test_failed_mail_is_tried_again_later_and_listed_once(monkeypatch):
    svc, st, mails, alarms = _watchdog([False, True])
    asyncio.run(svc._check())
    asyncio.run(svc._check())                       # loss: mail fails
    asyncio.run(svc._check())                       # too early for the retry
    assert len(mails) == 1 and alarms == ["OPC UA connection lost: PLC"]
    svc._unsent = {k: (s, b, datetime.now(timezone.utc) - timedelta(seconds=1)) for k, (s, b, _) in svc._unsent.items()}
    asyncio.run(svc._check())                       # retry is due: sent
    assert len(mails) == 2 and svc._unsent == {} and len(alarms) == 1


def test_disabled_server_starts_the_delay_anew():
    svc, st, mails, alarms = _watchdog([])
    asyncio.run(svc._check())
    assert "opcua:s" in svc._disconnect_since
    svc._state.config.servers.servers[0].enabled = False
    asyncio.run(svc._check())
    assert "opcua:s" not in svc._disconnect_since


# ── Alarm rule: condition tracked while its value history is collected ───────
def test_busy_rule_tracks_the_condition(minimal_state):
    minimal_state.config.subscriptions.subscriptions = [
        SubscriptionConfig(id="t", server_id="srv", node_id="n1", display_name="Temp")]
    live = {"t": 99.0}
    minimal_state.polling_engine = NS(live_values=lambda: dict(live))
    rule = AlarmRuleConfig(id="r", subscription_id="t", condition=">", threshold="50", quiet_setup=False,
                           latch=True, send_email=False)
    minimal_state.config.alarm_rules.rules = [rule]
    checker = RC.AlarmRuleChecker()
    checker.busy.add("r")                           # as while rows after an alarm are collected
    t0 = datetime.now(timezone.utc)
    asyncio.run(checker.tick(minimal_state, now=t0))
    assert checker.is_active(rule, t0)              # alarm output follows the condition
    assert any("again while the value history" in a.message for a in minimal_state.active_alarms)
    live["t"] = 0.0
    asyncio.run(checker.tick(minimal_state, now=t0 + timedelta(seconds=1)))
    assert not checker.is_active(rule, t0 + timedelta(seconds=1))


# ── Threshold: decimal comma accepted, nonsense refused ──────────────────────
@pytest.mark.parametrize("text,out", [("80,5", "80.5"), (" 80.5 ", "80.5"), ("TRUE", "true"), ("-3", "-3")])
def test_parse_threshold(text, out):
    assert RC.parse_threshold(text) == out


@pytest.mark.parametrize("text", ["abc", "1.000,5", "nan", "inf", ""])
def test_parse_threshold_refuses(text):
    with pytest.raises(ValueError):
        RC.parse_threshold(text)


def test_evaluate_accepts_a_stored_decimal_comma():
    assert RC._evaluate(81.0, ">", "80,5") and not RC._evaluate(80.0, ">", "80,5")


@pytest.mark.asyncio
async def test_rule_form_checks_threshold_and_bounds(async_client):
    import app.main as main_mod
    state = main_mod.app.state.runtime
    c = async_client
    r = await c.post("/config/alarm-rules", data={"subscription_id": "x", "condition": ">", "threshold": "8O"})
    assert r.status_code == 400 and "Threshold" in r.text and state.config.alarm_rules.rules == []
    r = await c.post("/config/alarm-rules", data={"subscription_id": "x", "condition": "!", "threshold": "1"})
    assert r.status_code == 400
    await c.post("/config/alarm-rules", data={"subscription_id": "x", "condition": ">", "threshold": "80,5",
                                              "cooldown_seconds": "0", "alert_delay_seconds": "-5"})
    rule = state.config.alarm_rules.rules[0]
    assert rule.threshold == "80.5" and rule.cooldown_seconds == 1 and rule.alert_delay_seconds == 0
    r = await c.post(f"/config/alarm-rules/{rule.id}/update", data={"threshold": "x", "condition": ">"})
    assert r.status_code == 400 and state.config.alarm_rules.rules[0].threshold == "80.5"


# ── NaN does not break the live chart ────────────────────────────────────────
@pytest.mark.asyncio
async def test_chart_read_skips_nan(async_client, monkeypatch):
    import app.main as main_mod
    state = main_mod.app.state.runtime
    state.config.subscriptions.subscriptions += [
        SubscriptionConfig(id="a", server_id="s", node_id="n1"), SubscriptionConfig(id="b", server_id="s", node_id="n2")]
    monkeypatch.setattr(state.polling_engine, "live_values", lambda: {"a": float("nan"), "b": 2.5})
    r = await async_client.post("/chart/read", json=[{"server_id": "s", "node_id": "n1"},
                                                     {"server_id": "s", "node_id": "n2"}])
    assert r.status_code == 200
    assert [x["v"] for x in r.json()] == [None, 2.5]


def test_outputs_values_show_nan_as_none():
    from app.routers.outputs import _shown
    assert _shown(float("nan")) is None and _shown(1.23456789) == 1.23457 and _shown(True) is True


# ── Data Viewer: booleans as 1 / 0 ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_data_viewer_booleans(async_client, tmp_path):
    from app.config import SQLiteTargetConfig
    import app.main as main_mod
    db = tmp_path / "snap.db"
    async with aiosqlite.connect(db) as conn:
        await conn.execute("CREATE TABLE t (time TEXT, v TEXT)")
        await conn.executemany("INSERT INTO t VALUES (?, ?)", [("1", "True"), ("2", "False"), ("3", "1.5")])
        await conn.commit()
    main_mod.app.state.runtime.config.sqlite.targets.append(SQLiteTargetConfig(file_path=str(db)))
    r = await async_client.get("/data/query", params={"db": str(db), "table": "t", "col": "v"})
    assert [p["v"] for p in r.json()["series"]] == [1.0, 0.0, 1.5]


# ── Field type conflict converted by itself: no error, refused points again ──
def test_auto_fix_resends_and_leaves_no_error(monkeypatch):
    monkeypatch.delenv("INFLUX_AUTO_CONVERT", raising=False)
    from influxdb_client.rest import ApiException
    from app.influxdb.writer import InfluxTargetWriter, WritePoint
    from app.state import InfluxTargetStatus
    written, alarms = [], []

    class Api:
        calls = 0

        async def write(self, record, **kw):
            Api.calls += 1
            if Api.calls == 1:
                e = ApiException(status=422, reason="x")
                e.body = json.dumps({"message": 'field type conflict: input field "value" on measurement "M" '
                                                'is type integer, already exists as type boolean'})
                raise e
            written.extend(record)

    w = InfluxTargetWriter(InfluxTargetConfig(), InfluxTargetStatus(), on_alarm=lambda *a: alarms.append(a))
    w._client = NS(write_api=lambda: Api())
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    asyncio.run(w._write_batch([WritePoint("M", {}, "value", 1, ts), WritePoint("N", {}, "value", 2.0, ts)]))
    assert [line.split(" ")[1] for line in written] == ["value=true"]
    assert w.status.last_error is None and not any(a[0] == "error" for a in alarms)


def test_restored_config_object_reaches_the_writer():
    from app.influxdb.writer import InfluxWriterPool, InfluxTargetWriter
    from app.state import InfluxTargetStatus
    old = InfluxTargetConfig(id="t1")
    new = InfluxTargetConfig(**old.model_dump())
    state = NS(config=NS(influxdb=NS(targets=[new])), influx_status={}, add_alarm=None)
    pool = InfluxWriterPool(state)
    w = InfluxTargetWriter(old, InfluxTargetStatus())
    pool._writers["t1"] = w
    asyncio.run(pool.reconcile())
    assert pool._writers["t1"] is w and w.cfg is new


# ── Retention form ───────────────────────────────────────────────────────────
def test_retention_form_asks_before_shortening_and_is_empty_without_value():
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader("templates"))
    env.filters["slugify"] = lambda v: str(v)
    tpl = env.get_template("partials/influxdb_retention_form.html")
    ok = tpl.render(t=NS(id="t"), current=NS(every_seconds=30 * 86400, shard_group_duration_seconds=None), error=None)
    assert 'value="30.0"' in ok and 'step="any"' in ok and "retentionConfirm" in ok
    bad = tpl.render(t=NS(id="t"), current=NS(every_seconds=0, shard_group_duration_seconds=None), error="no access")
    assert 'value=""' in bad and "required" in bad


# ── Device write settings only as JSON ───────────────────────────────────────
@pytest.mark.asyncio
async def test_outputs_refuse_form_and_text_posts(async_client):
    c = async_client
    r = await c.post("/outputs/writes/settings", content='{"enabled": true}', headers={"Content-Type": "text/plain"})
    assert r.status_code == 415
    r = await c.post("/outputs/writes/settings", data={"enabled": "true"})
    assert r.status_code == 415
    r = await c.post("/outputs/writes/settings", json={"enabled": False})
    assert r.status_code == 200
