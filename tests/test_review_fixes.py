"""Regression tests for the defects fixed after the code review."""
from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from influxdb_client.rest import ApiException

import app.reports.scheduler as S
from app.alerting.smtp import AlertManager
from app.config import (
    AlertsConfig, AppConfig, BatchConfig, InfluxDBConfig, InfluxTargetConfig, OutputPointConfig,
    ReportConfig, ReportSignalConfig, ServerConfig, ServersConfig, SmtpConfig, SQLiteConfig,
    SQLiteTargetConfig, SubscriptionConfig, SubscriptionsConfig,
)
from app.influxdb.writer import InfluxTargetWriter, WritePoint
from app.opcua.poller import PollingEngine
from app.outputs.modbus_out import to_words
from app.sqlite.writer import SQLiteWriter, SQLiteWriterPool
from app.state import InfluxTargetStatus, RuntimeState


def _point(v: float = 1.0) -> WritePoint:
    return WritePoint("m", {}, "v", v, datetime.now(timezone.utc))


def _writer(size: int = 10) -> InfluxTargetWriter:
    cfg = InfluxTargetConfig(id="t", url="http://localhost:1", token="x", org="o", bucket="b",
                             batch=BatchConfig(size=size, flush_interval_ms=50))
    return InfluxTargetWriter(cfg, InfluxTargetStatus())


# --- InfluxDB writer -------------------------------------------------------

async def test_failed_batch_is_retried_not_dropped(monkeypatch):
    import app.influxdb.writer as W
    real_sleep = asyncio.sleep
    monkeypatch.setattr(W.asyncio, "sleep", lambda s: real_sleep(0.01))   # no real backoff in the test
    writer = _writer()
    calls: list[int] = []

    async def write(batch):
        calls.append(len(batch))
        if len(calls) < 3:
            raise ConnectionError("influx down")
    writer._write_batch = write
    await writer.enqueue(_point(1))
    await writer.enqueue(_point(2))
    task = asyncio.create_task(writer._flush_loop())
    for _ in range(200):
        if len(calls) >= 3 and not writer._pending:
            break
        await real_sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls[:3] == [2, 2, 2]            # the same two points, until the write succeeded
    assert writer._pending == []


async def test_rejected_batch_is_dropped_and_writer_goes_on():
    writer = _writer()
    calls: list[int] = []

    async def write(batch):
        calls.append(len(batch))
        if len(calls) == 1:
            raise ApiException(status=400, reason="unable to parse")
    writer._write_batch = write
    await writer.enqueue(_point())
    task = asyncio.create_task(writer._flush_loop())
    await asyncio.sleep(0.2)
    await writer.enqueue(_point())
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls == [1, 1] and writer._pending == []


async def test_stop_writes_the_queue_before_closing_the_client():
    writer = _writer()
    order: list[str] = []

    async def write(batch):
        order.append(f"write {len(batch)}")

    async def close():
        order.append("close")
    writer._write_batch = write
    writer._client = SimpleNamespace(close=close)
    writer._task = asyncio.create_task(writer._flush_loop())
    await asyncio.sleep(0)                    # the loop is running
    for i in range(3):
        writer._queue.put_nowait(_point(i))
    await writer.stop()
    assert order[-1] == "close" and sum(int(o.split()[1]) for o in order[:-1]) == 3


async def test_batch_size_zero_does_not_spin():
    writer = _writer(size=0)
    written: list[int] = []

    async def write(batch):
        written.append(len(batch))
    writer._write_batch = write
    await writer.enqueue(_point())
    task = asyncio.create_task(writer._flush_loop())
    await asyncio.wait_for(asyncio.sleep(0.2), timeout=2)   # would never return in a busy loop
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert written == [1]


# --- Poller ----------------------------------------------------------------

async def test_value_that_is_gone_is_no_longer_live(tmp_path):
    srv = ServerConfig(id="s", display_name="S", endpoint_url="opc.tcp://x")
    sub = SubscriptionConfig(server_id="s", node_id="ns=2;s=a")
    cfg = AppConfig(servers=ServersConfig(servers=[srv]),
                    subscriptions=SubscriptionsConfig(subscriptions=[sub]),
                    influxdb=InfluxDBConfig(), alerts=AlertsConfig())
    state = RuntimeState(config_dir=tmp_path, config=cfg)

    async def attrs(*a):
        return {}

    async def enqueue(**kw):
        pass
    mgr = SimpleNamespace(read_node_attributes=attrs, is_connected=lambda sid: True)
    state.opcua_manager = mgr
    state.influx_pool = SimpleNamespace(enqueue=enqueue)
    engine = PollingEngine(state)
    await engine._process_value(sub, 5.0, mgr)
    assert engine.live_values() == {sub.id: 5.0}
    await engine._process_value(sub, None, mgr)       # bad status / read error
    assert engine.live_values() == {}


# --- Outputs ---------------------------------------------------------------

def test_to_words_rejects_values_without_a_register_form():
    reg = OutputPointConfig(area="holding", address=0, data_type="int16")
    f32 = OutputPointConfig(area="holding", address=0, data_type="float32")
    assert to_words(reg, float("nan"), "ABCD") is None
    assert to_words(reg, float("inf"), "ABCD") is None
    assert to_words(f32, 1e39, "ABCD") is None          # does not fit a float32
    assert to_words(reg, 12, "ABCD") == [12]


# --- Reports ---------------------------------------------------------------

class _State:
    def __init__(self, reports):
        from app.config import ReportsConfig
        self.config = SimpleNamespace(reports=ReportsConfig(reports=reports))
        self.alarms = []

    def add_alarm(self, level, source, msg, **kw):
        self.alarms.append(msg)


@pytest.fixture
def sent_file(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "state_path", lambda: tmp_path / "reports_state.json")


def _report(**kw) -> ReportConfig:
    return ReportConfig(name="r", recipients=["a@x"], signals=[ReportSignalConfig(subscription_id="s")], **kw)


def test_older_period_is_not_sent_again(sent_file, monkeypatch):
    sent = []

    async def fake_send(state, report, period):
        sent.append(period.key)
    monkeypatch.setattr(S, "send_report", fake_send)
    rep = _report(daily=True)
    S.save_sent({rep.id: {"daily": "9999-12-31"}})    # a later period went out already
    asyncio.run(S.ReportScheduler().tick(_State([rep])))
    assert sent == []


def test_enabling_again_starts_with_the_next_period(sent_file, monkeypatch):
    sent = []

    async def fake_send(state, report, period):
        sent.append(period.key)
    monkeypatch.setattr(S, "send_report", fake_send)
    rep = _report(daily=True)
    state = _State([rep])
    S.save_sent({rep.id: {"daily": "2000-01-01"}})    # last sent long ago, then switched off
    S.mark_current_as_sent(state, rep)                # switched on again
    asyncio.run(S.ReportScheduler().tick(state))
    assert sent == []


def test_report_of_query_errors_only_is_not_mailed(monkeypatch):
    from app.reports.compute import ReportFigures, SignalFigures
    mails = []

    async def fake_compute(state, report, period):
        fig = ReportFigures(report=report, period=period)
        fig.signals.append(SignalFigures(label="a", kind="gauge", error="connection refused", query_failed=True))
        return fig

    async def send(*a):
        mails.append(a)
    monkeypatch.setattr(S, "compute", fake_compute)
    state = SimpleNamespace(alert_manager=SimpleNamespace(send_report=send),
                            config=SimpleNamespace(reports=SimpleNamespace(timezone="local")))
    with pytest.raises(RuntimeError, match="InfluxDB query failed"):
        asyncio.run(S.send_report(state, _report(daily=True), SimpleNamespace(key="k")))
    assert mails == []


# --- Alarm mails -----------------------------------------------------------

async def test_alarm_rule_mail_is_not_blocked_by_the_general_cooldown():
    mgr = AlertManager(SmtpConfig(enabled=True, host="h", to_addresses=["a@x"]))
    sent = []

    async def fake_send(subject, body, **kw):
        sent.append(subject)
    mgr._send = fake_send
    await mgr.send_alert("alarm:1", "first", "b", cooldown=0)
    await mgr.send_alert("alarm:1", "second", "b", cooldown=0)
    assert sent == ["first", "second"]


# --- SQLite ----------------------------------------------------------------

def _sqlite_state(tmp_path, subs, targets=()):
    srv = ServerConfig(id="s", display_name="Line", endpoint_url="opc.tcp://x")
    cfg = AppConfig(servers=ServersConfig(servers=[srv]),
                    subscriptions=SubscriptionsConfig(subscriptions=subs),
                    influxdb=InfluxDBConfig(), alerts=AlertsConfig(),
                    sqlite=SQLiteConfig(targets=list(targets)))
    state = RuntimeState(config_dir=tmp_path, config=cfg)
    state.polling_engine = SimpleNamespace(live_values=lambda: {s.id: 1.0 for s in subs})
    return state


async def test_columns_differing_only_in_case_do_not_break_the_snapshot(tmp_path):
    subs = []
    for name in ("Speed", "speed", "temp"):
        sub = SubscriptionConfig(server_id="s", node_id=f"ns=2;s={name}")
        sub.influxdb.measurement = name
        subs.append(sub)
    state = _sqlite_state(tmp_path, subs)
    writer = SQLiteWriter(SQLiteTargetConfig(file_path=str(tmp_path / "c.db")), state)
    try:
        await writer._snapshot()
        await writer._snapshot()
        assert writer.status.rows_written == 2 and writer.status.last_error is None
    finally:
        await writer.stop()


async def test_pool_restarts_writer_when_the_path_changes(tmp_path):
    target = SQLiteTargetConfig(file_path=str(tmp_path / "a.db"), write_interval_seconds=3600)
    state = _sqlite_state(tmp_path, [], [target])
    pool = SQLiteWriterPool(state)
    await pool.reconcile()
    try:
        first = pool._writers[target.id]
        await pool.reconcile()
        assert pool._writers[target.id] is first          # nothing changed: kept
        target.file_path = str(tmp_path / "sub" / "b.db")
        await pool.reconcile()
        assert pool._writers[target.id] is not first
        assert (tmp_path / "sub").is_dir()                # directory of the new path exists
    finally:
        await pool.stop()


# --- Restore ---------------------------------------------------------------

async def test_restore_of_a_broken_backup_changes_nothing(async_client, tmp_config_dir):
    before = {p.name: p.read_bytes() for p in tmp_config_dir.glob("*.yaml")}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("servers.yaml", "servers: [ {id: 1, security_mode: nonsense")   # not YAML
        zf.writestr("evil.yaml", "x: 1")
    r = await async_client.post("/config/restore", files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 400
    assert {p.name: p.read_bytes() for p in tmp_config_dir.glob("*.yaml")} == before


# --- Second round ----------------------------------------------------------

def test_out_of_range_value_is_not_clipped():
    assert to_words(OutputPointConfig(data_type="int16"), 40000, "ABCD") is None
    assert to_words(OutputPointConfig(data_type="int16"), 32767, "ABCD") == [32767]


async def test_slow_mail_does_not_hold_up_the_check_loop(monkeypatch):
    import app.alerting.smtp as smtp
    monkeypatch.setattr(smtp, "DETACH_AFTER", 0.05)
    done = []

    async def slow_mail():
        await asyncio.sleep(0.3)
        done.append(True)
    tasks: set = set()
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await smtp.send_detached(tasks, slow_mail())
    assert loop.time() - t0 < 0.25 and not done and len(tasks) == 1   # went on, mail still being sent
    await asyncio.gather(*tasks)
    assert done == [True] and not tasks


async def test_failed_attribute_lookup_is_tried_again(tmp_path, monkeypatch):
    import app.opcua.poller as poller
    monkeypatch.setattr(poller, "LOOKUP_RETRY_SECONDS", 0)
    srv = ServerConfig(id="s", display_name="S", endpoint_url="opc.tcp://x")
    sub = SubscriptionConfig(server_id="s", node_id="ns=2;s=a")
    cfg = AppConfig(servers=ServersConfig(servers=[srv]),
                    subscriptions=SubscriptionsConfig(subscriptions=[sub]),
                    influxdb=InfluxDBConfig(), alerts=AlertsConfig())
    state = RuntimeState(config_dir=tmp_path, config=cfg)
    calls = []

    async def attrs(*a):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("first poll")
        return {"unit": "bar"}

    async def enqueue(**kw):
        pass
    mgr = SimpleNamespace(read_node_attributes=attrs, is_connected=lambda sid: True)
    state.opcua_manager, state.influx_pool = mgr, SimpleNamespace(enqueue=enqueue)
    engine = PollingEngine(state)
    await engine._process_value(sub, 1.0, mgr)
    assert ("s", "ns=2;s=a") not in engine._node_attrs_cache          # the failure is not remembered
    await engine._process_value(sub, 2.0, mgr)
    assert engine._node_attrs_cache[("s", "ns=2;s=a")] == {"unit": "bar"} and len(calls) == 2


def test_prune_keeps_newest_events_and_manual_rows(tmp_path, monkeypatch):
    from app.references import store
    monkeypatch.setattr(store, "db_path", lambda: tmp_path / "ref.db")
    store.add_entry("t", [], comment="by hand")
    for event in (1, 2, 3):
        store.add_entries("t", [(datetime.now(timezone.utc), [], -1.0),
                                (datetime.now(timezone.utc), [], 0.0)], event=event)
    assert store.prune_events("t", 0) == 0                 # 0 keeps everything
    assert store.prune_events("t", 2) == 2                 # the two rows of event 1
    rows = store.list_entries("t")
    assert sorted({e.event for e in rows if e.event}) == [2, 3]
    assert any(e.event is None and e.comment == "by hand" for e in rows)
    assert len(store.list_entries("t", limit=3)) == 3


async def test_toggle_marks_manual_disable(async_client, tmp_config_dir):
    from app.main import app
    state = app.state.runtime
    sub = SubscriptionConfig(server_id="s", node_id="ns=2;s=m", source_folder_id="w")
    state.config.subscriptions.subscriptions.append(sub)
    await async_client.post(f"/subscriptions/{sub.id}/toggle")
    assert sub.enabled is False and sub.manually_disabled is True      # the scanner leaves it off
    await async_client.post(f"/subscriptions/{sub.id}/toggle")
    assert sub.enabled is True and sub.manually_disabled is False
