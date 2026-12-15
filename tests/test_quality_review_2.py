"""Second round of quality review fixes: refused InfluxDB points, poll failures,
alarm outputs, OPC UA test, resources, SQLite retention, Modbus, folder scan,
reports and confirmations."""
import asyncio
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from app.config import InfluxTargetConfig


# ── InfluxDB: one bad point no longer costs the whole batch ──────────────────
def _writer():
    from app.influxdb.writer import InfluxTargetWriter
    from app.state import InfluxTargetStatus
    return InfluxTargetWriter(InfluxTargetConfig(), InfluxTargetStatus())


def test_refused_batch_is_written_in_parts():
    from influxdb_client.rest import ApiException
    from app.influxdb.writer import WritePoint
    w, written = _writer(), []

    class Api:
        async def write(self, record, **kw):
            if any("bad" in line for line in record):
                raise ApiException(status=400, reason="unable to parse")
            written.extend(record)

    w._client = NS(write_api=lambda: Api())
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    batch = [WritePoint(m, {}, "value", 1.0, ts) for m in ("a", "b", "bad", "c", "d")]
    left = asyncio.run(w._salvage(batch))
    assert left == [] and len(written) == 4 and w.status.points_refused == 1
    assert w.status.consecutive_failures == 0 and w.status.connected is not False   # no connection problem


def test_values_influx_cannot_take_are_dropped_or_converted():
    from app.influxdb.writer import WritePoint, _format_value
    assert _format_value(2**64 - 1) == str(float(2**64 - 1))       # beyond int64: float
    assert _format_value(-5) == "-5i"
    w, ts = _writer(), datetime(2026, 1, 1, tzinfo=timezone.utc)
    w._fixes = {}
    assert w._to_line(WritePoint("", {}, "value", 1.0, ts)) is None
    assert w._to_line(WritePoint("m", {}, "", 1.0, ts)) is None


# ── Polling: failing reads become visible, old values stop counting as live ──
def test_failing_reads_are_reported_and_values_go_stale(monkeypatch):
    from app.opcua.poller import PollingEngine
    alarms, fail = [], {"on": True}

    async def read(server_id, ids):
        if fail["on"]:
            raise RuntimeError("BadNodeIdUnknown")
        return [1.0 for _ in ids]

    eng = PollingEngine.__new__(PollingEngine)
    eng._state = NS(opcua_manager=NS(is_connected=lambda s: True, read_node_values=read),
                    add_alarm=lambda level, src, text: alarms.append((level, text)),
                    config=NS(tags=NS(tags=[])))
    eng._server_by_id = {"s": NS(display_name="PLC")}
    eng._last_values = {"a": 5.0}

    async def process(sub, value, mgr, tags):
        eng._last_values[sub.id] = value
    monkeypatch.setattr(eng, "_process_value", process)

    async def go():
        task = asyncio.create_task(eng._poll_group_loop("s", 50, [NS(id="a", node_id="n")]))
        await asyncio.sleep(0.4)
        assert alarms[0][0] == "warning" and "fails: BadNodeIdUnknown" in alarms[0][1]
        assert len(alarms) == 1 and "a" not in eng._last_values
        fail["on"] = False
        await asyncio.sleep(0.2)
        task.cancel()
        assert alarms[-1] == ("info", "Reading 1 signal(s) of PLC works again") and eng._last_values["a"] == 1.0
    asyncio.run(go())


# ── Modbus writes: an alarm output never stays at 1 ──────────────────────────
def test_alarm_output_is_set_to_0_when_the_entry_stops(minimal_state):
    from app.config import AlarmRuleConfig, ModbusWriteConfig
    from app.outputs.modbus_write import ModbusWriteService
    writes = []

    async def write(server_id, unit, area, address, words):
        writes.append((area, address, list(words)))
    srv = NS(id="dev", enabled=True, modbus=NS(unit_id=1, order="ABCD"))
    mgr = NS(servers=lambda: [srv], is_connected=lambda s: True, write=write)
    minimal_state.opcua_manager = NS(modbus=mgr)
    rule = AlarmRuleConfig(id="a1", subscription_id="t", condition=">", threshold="1")
    minimal_state.config.alarm_rules.rules = [rule]
    minimal_state.alarm_checker = NS(is_active=lambda r, now: True)
    mw = minimal_state.config.outputs.modbus_writes
    mw.enabled, mw.resend_seconds = True, 0
    mw.targets = [ModbusWriteConfig(id="w", kind="alarm", source_id="a1", server_id="dev", area="coil", address=4)]
    svc = ModbusWriteService(minimal_state)
    asyncio.run(svc.tick())
    assert writes == [("coil", 4, [True])]
    mw.targets[0].enabled = False                       # entry switched off: 0 once
    asyncio.run(svc.tick())
    asyncio.run(svc.tick())
    assert writes[1:] == [("coil", 4, [False])]
    mw.targets[0].enabled = True
    asyncio.run(svc.tick())
    rule.enabled = False                                # rule off: no alarm, written as 0
    asyncio.run(svc.tick())
    assert writes[-2:] == [("coil", 4, [True]), ("coil", 4, [False])]
    asyncio.run(svc.tick())
    mw.enabled = False                                  # master switch off: nothing left at 1
    asyncio.run(svc.tick())
    assert writes[-1] == ("coil", 4, [False])


# ── Forms ────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_subscription_edit_refuses_empty_names_and_text_numbers(async_client):
    import app.main as main_mod
    from app.config import SubscriptionConfig
    state = main_mod.app.state.runtime
    sub = SubscriptionConfig(id="s1", server_id="x", node_id="n")
    state.config.subscriptions.subscriptions.append(sub)
    old = sub.influxdb.measurement
    r = await async_client.post("/subscriptions/s1/update", data={"measurement": " ", "field_name": "value"})
    assert r.status_code == 400 and "must not be empty" in r.text and sub.influxdb.measurement == old
    r = await async_client.post("/subscriptions/s1/update", data={"interval_ms": "fast"})
    assert r.status_code == 400 and "numbers" in r.text


def test_htmx_errors_are_shown():
    js = io.open("static/js/app.js", encoding="utf-8").read()
    assert "htmx:responseError" in js


@pytest.mark.asyncio
async def test_server_without_address_is_refused(async_client):
    r = await async_client.post("/config/servers", data={"protocol": "modbus", "display_name": "D", "mb_host": " "})
    assert r.status_code == 400
    r = await async_client.post("/config/servers", data={"display_name": "U", "endpoint_url": ""})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_opcua_test_uses_the_configured_security(async_client, monkeypatch):
    import app.main as main_mod
    from app.config import ServerConfig
    state = main_mod.app.state.runtime
    state.config.servers.servers.append(ServerConfig(id="sec", display_name="S", endpoint_url="opc.tcp://h:4840",
                                                     security_mode="SignAndEncrypt"))
    made = []

    async def make(srv):
        made.append(srv.id)
        raise ValueError("needs a client certificate and private key path")
    monkeypatch.setattr(state.opcua_manager, "_make_client", make)
    r = await async_client.get("/config/servers/sec/test")
    assert made == ["sec"] and "certificate" in r.text


@pytest.mark.asyncio
async def test_reports_refuse_bad_time_and_recipients(async_client):
    r = await async_client.post("/config/reports/settings", data={"send_time": "25:99"})
    assert r.status_code == 400
    sig = [{"subscription_id": "x"}]
    r = await async_client.post("/config/reports", json={"name": "R", "daily": True, "recipients": "a@b.de, bob",
                                                         "signals": sig})
    assert r.status_code == 400 and "bob" in r.json()["error"]
    r = await async_client.post("/config/reports", json={"name": "R", "daily": True, "recipients": "", "signals": sig})
    assert r.status_code == 400 and "recipient" in r.json()["error"]


def test_confirmations_say_what_is_lost():
    subs = io.open("templates/subscriptions.html", encoding="utf-8").read()
    assert "Modbus registers" in subs
    for p in ("templates/config/backup.html", "templates/config/settings.html"):
        assert "Download a backup" in io.open(p, encoding="utf-8").read()
    assert "data already in InfluxDB stays" in io.open("templates/config/influxdb.html", encoding="utf-8").read()
    assert "name=\"max_retries\"" not in io.open("templates/partials/influxdb_edit_form.html", encoding="utf-8").read()


# ── Resources ────────────────────────────────────────────────────────────────
def test_alarm_history_closes_its_database(tmp_path, monkeypatch):
    from app.alerting import history_store
    monkeypatch.setattr(history_store, "db_path", lambda: tmp_path / "h.db")
    history_store.create("r", datetime.now(timezone.utc), "t", [])
    (tmp_path / "h.db").unlink()                       # fails on Windows while a connection is open


def test_events_kept_when_the_database_cannot_be_written(tmp_path, monkeypatch):
    from app import events_store
    events_store._events.clear()
    events_store.add_event("info", "x:1", "s", "m")

    def broken():
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(events_store, "_connect", lambda: NS(executemany=lambda *a: broken(), close=lambda: None))
    with pytest.raises(sqlite3.OperationalError):
        events_store.flush()
    assert len(events_store._events) == 1
    events_store._events.clear()


def test_config_files_are_synced(tmp_path, monkeypatch):
    import os
    from app import config
    synced = []
    real = os.fsync
    monkeypatch.setattr(config.os, "fsync", lambda fd: (synced.append(fd), real(fd)))
    config._save_yaml(tmp_path / "x.yaml", {"a": 1})
    assert synced and (tmp_path / "x.yaml").read_text(encoding="utf-8").startswith("a: 1")


# ── SQLite retention ─────────────────────────────────────────────────────────
def test_sqlite_rows_older_than_keep_days_are_deleted(tmp_path):
    import aiosqlite
    from app.config import SQLiteTargetConfig
    from app.sqlite.writer import SQLiteWriter
    path = tmp_path / "s.db"
    old = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
    new = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE PLC (time TEXT, v TEXT)")
        db.executemany("INSERT INTO PLC VALUES (?, ?)", [(old, "1"), (new, "2")])
    db.close()

    async def go(keep):
        w = SQLiteWriter(SQLiteTargetConfig(file_path=str(path), keep_days=keep), NS())
        async with aiosqlite.connect(path) as db:
            await w._prune(db)
        with sqlite3.connect(path) as db:
            n = db.execute("SELECT COUNT(*) FROM PLC").fetchone()[0]
        db.close()
        return n
    assert asyncio.run(go(0)) == 2          # 0 = forever
    assert asyncio.run(go(30)) == 1


# ── Folder scan ──────────────────────────────────────────────────────────────
def test_scan_now_returns_while_the_scan_goes_on(monkeypatch):
    from app.opcua import folder_scanner as fs
    from app.config import DynamicFolderConfig
    w = DynamicFolderConfig(server_id="s", folder_node_id="n", folder_browse_path="/F")
    sc = fs.FolderScanner(NS(config=NS(dynamic_folders=NS(folders=[w]))))
    done = asyncio.Event()

    async def slow(watcher):
        await asyncio.sleep(0.3)
        done.set()
    monkeypatch.setattr(sc, "_scan_folder", slow)

    async def go():
        await sc.scan_now(w.id, wait=0.05)
        assert not done.is_set() and sc._started
        await asyncio.wait_for(done.wait(), 1)
    asyncio.run(go())


# ── OPC UA browser: the browse session is dropped with the main session ──────
def test_lost_session_also_drops_the_browse_session(monkeypatch):
    from app.opcua import client as client_mod
    from app.opcua.client import OpcUaClientManager
    from app.state import ServerStatus
    mgr = OpcUaClientManager.__new__(OpcUaClientManager)
    mgr._state = NS(server_status={"s": ServerStatus(connected=True)})
    mgr._clients, mgr._node_cache = {"s": object()}, {}
    dropped = []
    monkeypatch.setattr(mgr, "discard_browse_client", dropped.append, raising=False)

    async def no_wait(_):
        return None
    monkeypatch.setattr(client_mod.asyncio, "sleep", no_wait)

    async def gone(_):
        raise ConnectionError("client is disconnected")
    asyncio.run(mgr._wait_until_disconnected("s", NS(get_namespace_index=gone)))
    assert dropped == ["s"] and "s" not in mgr._clients
