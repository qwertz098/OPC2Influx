"""History tab: Flux query building and endpoint guards."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.routers.chart import history_flux

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
STOP = datetime(2026, 1, 2, tzinfo=timezone.utc)


def test_flux_escapes_strings_and_filters_exact_field():
    flux = history_flux('opc"ua', 'Line 1."x"', "value", False, START, STOP, 60)
    assert 'from(bucket: "opc\\"ua")' in flux
    assert 'r._measurement == "Line 1.\\"x\\""' in flux
    assert 'r._field == "value"' in flux
    assert "range(start: 2026-01-01T00:00:00Z, stop: 2026-01-02T00:00:00Z)" in flux
    for fn in ("mean", "min", "max"):
        assert f"aggregateWindow(every: 60s, createEmpty: false, timeSrc: \"_start\", fn: {fn})" in flux


def test_flux_accepts_type_suffixes():
    flux = history_flux("b", "m", "va/l", True, START, STOP, 5)
    assert r"r._field =~ /^va\/l(_float|_integer|_bool)?$/" in flux


@pytest.mark.asyncio
async def test_history_page_and_data_without_influx_target(async_client):
    page = await async_client.get("/chart/history")
    assert page.status_code == 200 and "no InfluxDB target is enabled" in page.text
    resp = await async_client.post("/chart/history/data", json={"signals": [], "from": 1, "to": 2})
    assert resp.status_code == 400
    bad = await async_client.post("/chart/history/data", json={"signals": [], "from": 5, "to": 2})
    assert bad.status_code == 400


def test_parse_embed_spec_defaults_order_and_unknown_tokens():
    from app.routers.chart import parse_embed_spec

    assert parse_embed_spec("") == {"scheme": "dark", "look": "studio", "shaded": False}
    assert parse_embed_spec("SHADED+contrast+light") == {"scheme": "light", "look": "contrast", "shaded": True}
    assert parse_embed_spec("dark_shaded+bogus") == {"scheme": "dark", "look": "studio", "shaded": False}


@pytest.mark.asyncio
async def test_embed_page_applies_spec(async_client):
    import app.main as main_mod
    from app.config import SavedChartConfig

    cfg = SavedChartConfig(name="View", signals=[], shaded=True)
    main_mod.app.state.runtime.config.saved_charts.configs.append(cfg)
    plain = await async_client.get(f"/chart/embed/{cfg.id}")
    assert 'data-theme="dark"' in plain.text and 'data-look="studio"' in plain.text
    assert "const SHADED = false" in plain.text  # the view's own setting does not apply
    styled = await async_client.get(f"/chart/embed/{cfg.id}/solarized-light+mono+shaded")
    assert 'data-theme="solarized-light"' in styled.text and 'data-look="mono"' in styled.text
    assert "const SHADED = true" in styled.text
    missing = await async_client.get("/chart/embed/nope/light")
    assert missing.status_code == 404


def test_fast_query_aggregates_on_the_stored_series():
    from app.routers.chart import history_flux_fast
    flux = history_flux_fast('opc"ua', "Line.Speed", "value", False, START, STOP, 60)
    head = flux.split("union(")[0]
    # nothing between the filter and the window aggregate: only then InfluxDB can
    # answer from its storage engine instead of loading every raw point
    assert "toFloat" not in head and "group()" not in head and "sort(" not in head
    assert 'from(bucket: "opc\\"ua")' in head
    for fn in ("sum", "count", "min", "max"):
        assert f'fn: {fn}) |> toFloat() |> set(key: "agg", value: "{fn}")' in flux
    assert flux.count("every: 60s, createEmpty: false") == 4
    # one read per aggregate (a shared read is not aggregated in the storage engine)
    assert "src = () => from(" in flux and flux.count("src() |> aggregateWindow") == 4
    # type suffixes as plain comparisons, no regular expression
    suffixed = history_flux_fast("b", "m", "value", True, START, STOP, 60)
    assert "=~" not in suffixed and 'r._field == "value_float"' in suffixed


def test_merge_windows_weights_the_mean_by_point_count():
    from app.routers.chart import merge_windows
    rows = [
        (0, "sum", 10.0), (0, "count", 4.0), (0, "min", 1.0), (0, "max", 4.0),     # series A
        (0, "sum", 30.0), (0, "count", 1.0), (0, "min", 30.0), (0, "max", 30.0),   # series B, same window
        (60, "sum", 6.0), (60, "count", 2.0), (60, "min", 2.0), (60, "max", 4.0),
        (120, "count", 0.0), (180, "sum", None),                                   # no data: left out
    ]
    assert merge_windows(rows) == [[0, 8.0, 1.0, 30.0], [60, 3.0, 2.0, 4.0]]


async def test_history_falls_back_for_signals_the_fast_query_cannot_do(async_client, monkeypatch):
    """A boolean signal makes the fast query fail: the converting query answers,
    and the next request goes to it directly."""
    from types import SimpleNamespace
    import app.routers.chart as chart
    from app.config import InfluxTargetConfig, SubscriptionConfig
    from app.main import app

    state = app.state.runtime
    state.config.influxdb.targets.append(InfluxTargetConfig(id="t1", url="http://x", token="t", bucket="b"))
    state.config.subscriptions.subscriptions.append(SubscriptionConfig(server_id="s", node_id="n"))
    queries = []
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class FakeQuery:
        async def query(self, flux, org=None):
            fast = "fn: sum" in flux
            queries.append("fast" if fast else "slow")
            if fast:
                raise RuntimeError("unsupported aggregate column type bool")
            rec = SimpleNamespace(values={"mean": 0.5, "min": 0.0, "max": 1.0}, get_time=lambda: when)
            return [SimpleNamespace(records=[rec])]

    class FakeClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def query_api(self): return FakeQuery()

    monkeypatch.setattr(chart, "InfluxDBClientAsync", FakeClient)
    monkeypatch.setattr(chart, "_slow_signals", {})
    body = {"signals": [{"server_id": "s", "node_id": "n"}], "from": 0, "to": 3_600_000}
    first = (await async_client.post("/chart/history/data", json=body)).json()
    assert first["error"] is None and first["signals"][0]["points"] == [[int(when.timestamp() * 1000), 0.5, 0.0, 1.0]]
    assert first["slow"] == {"count": 1, "reason": "unsupported aggregate column type bool"}
    await async_client.post("/chart/history/data", json=body)
    assert queries == ["fast", "slow", "slow"]


@pytest.mark.asyncio
async def test_live_values_lists_current_values_without_nan(async_client):
    import app.main as main_mod

    class _Engine:
        def live_values(self):
            return {"a": 1.5, "b": True, "c": float("nan"), "d": "run"}

    runtime = main_mod.app.state.runtime
    old, runtime.polling_engine = runtime.polling_engine, _Engine()
    try:
        resp = await async_client.get("/chart/live-values")
    finally:
        runtime.polling_engine = old
    assert resp.status_code == 200
    assert resp.json() == {"values": {"a": 1.5, "b": True, "d": "run"}}
    page = await async_client.get("/chart/history")
    assert 'data-s="31536000"' in page.text and "data-side-split" in page.text


def test_line_can_be_median_or_last():
    from app.routers.chart import history_flux_fast, merge_windows
    window = 'aggregateWindow(every: 60s, createEmpty: false, timeSrc: "_start", fn: '
    slow = history_flux("b", "m", "value", False, START, STOP, 60, "median")
    assert window + "median)" in slow and window + "mean)" not in slow
    assert window + "min)" in slow and window + "max)" in slow            # the band stays
    fast = history_flux_fast("b", "m", "value", False, START, STOP, 60, "last")
    assert "fn: last)" in fast and "fn: sum)" not in fast and "fn: count)" not in fast
    assert fast.count("every: 60s") == 3
    rows = [(0, "last", 7.0), (0, "min", 1.0), (0, "max", 9.0), (60, "min", 2.0)]
    assert merge_windows(rows) == [[0, 7.0, 1.0, 9.0]]


@pytest.mark.asyncio
async def test_history_rejects_unknown_aggregation(async_client):
    resp = await async_client.post("/chart/history/data", json={"signals": [], "from": 1, "to": 2, "agg": "sum"})
    assert resp.status_code == 400 and "agg" in resp.json()["error"]
    page = await async_client.get("/chart/history")
    assert 'id="aggSel"' in page.text and "true counts as 1" in page.text


def test_history_csv_has_one_row_per_window_and_a_column_per_signal():
    from zoneinfo import ZoneInfo
    from app.routers.chart import history_csv
    t0 = int(datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    signals = [{"label": "Speed", "points": [[t0, 1.5, 1.0, 2.0], [t0 + 60000, 2.25, 2.0, 3.0]]},
               {"label": "Run", "points": [[t0 + 60000, 1.0, 1.0, 1.0]]}]
    text = history_csv(signals, "last", "standard", timezone.utc, "UTC")
    assert text.splitlines() == ["Time (UTC),Time (UTC),Speed (last),Run (last)",
                                 "2026-01-01 12:00:00,2026-01-01 12:00:00,1.5,",
                                 "2026-01-01 12:01:00,2026-01-01 12:01:00,2.25,1.0"]
    de = history_csv(signals, "mean", "excel_de", ZoneInfo("Europe/Berlin"), "Europe/Berlin")
    assert de.startswith("﻿Time (Europe/Berlin);Time (UTC);Speed (mean);Run (mean)")
    assert "2026-01-01 13:01:00;2026-01-01 12:01:00;2,25;1,0" in de
    assert "2,25" not in history_csv(signals, "mean", "excel_dot", timezone.utc, "UTC")


@pytest.mark.asyncio
async def test_history_export_reads_influx_and_checks_the_row_count(async_client, monkeypatch):
    from types import SimpleNamespace
    import app.routers.chart as chart
    from app.config import InfluxTargetConfig, SubscriptionConfig
    from app.main import app

    state = app.state.runtime
    state.config.influxdb.targets.append(InfluxTargetConfig(id="tx", url="http://x", token="t", bucket="b"))
    state.config.subscriptions.subscriptions.append(
        SubscriptionConfig(server_id="sx", node_id="nx", display_name="Speed"))
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)
    seen = []

    class FakeQuery:
        async def query(self, flux, org=None):
            seen.append(flux)
            recs = [SimpleNamespace(values={"agg": a}, get_time=lambda: when, get_value=lambda v=v: v)
                    for a, v in (("last", 7.0), ("min", 1.0), ("max", 9.0))]
            return [SimpleNamespace(records=recs)]

    class FakeClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def query_api(self): return FakeQuery()

    monkeypatch.setattr(chart, "InfluxDBClientAsync", FakeClient)
    monkeypatch.setattr(chart, "_slow_signals", {})
    body = {"signals": [{"server_id": "sx", "node_id": "nx"}], "from": 0, "to": 3_600_000,
            "target_id": "tx", "agg": "last", "every": 300, "format": "excel_dot"}
    resp = await async_client.post("/chart/history/export.csv", json=body)
    assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
    assert "every: 300s" in seen[0]
    assert resp.text.splitlines() == ["﻿Time (UTC);Time (UTC);Speed (last)",
                                      "2026-01-01 00:00:00;2026-01-01 00:00:00;7.0"]
    too_many = await async_client.post("/chart/history/export.csv",
                                       json={**body, "to": 400 * 86_400_000, "every": 1})
    assert too_many.status_code == 400 and "rows" in too_many.json()["error"]
    page = await async_client.get("/chart/history")
    assert "openHistoryExport()" in page.text


@pytest.mark.asyncio
async def test_chart_browse_tree_leaves_modbus_servers_out(async_client):
    """A Modbus server has nothing to browse: its registers are in the subscription list."""
    import app.main as main_mod
    from app.config import ServerConfig

    servers = main_mod.app.state.runtime.config.servers
    old = servers.servers
    try:
        servers.servers = [
            ServerConfig(id="ua", display_name="UaPlc", endpoint_url="opc.tcp://127.0.0.1:4840"),
            ServerConfig(id="mb", display_name="MbPlc", protocol="modbus", endpoint_url="modbus-tcp://127.0.0.1:502"),
        ]
        both = (await async_client.get("/chart")).text
        servers.servers = servers.servers[1:]
        only_modbus = (await async_client.get("/chart")).text
    finally:
        servers.servers = old
    assert 'id="chart-srv-ua"' in both and 'id="chart-srv-mb"' not in both
    assert "Modbus registers are in the list above." in both
    assert "Browse Servers" not in only_modbus


@pytest.mark.asyncio
async def test_removing_a_server_removes_its_subscriptions_and_lists_skip_leftovers(async_client):
    import app.main as main_mod
    from app.config import ServerConfig, SubscriptionConfig

    cfg = main_mod.app.state.runtime.config
    old_servers, old_subs = cfg.servers.servers, cfg.subscriptions.subscriptions
    try:
        cfg.servers.servers = [ServerConfig(id="gone1", display_name="OldPlc", protocol="modbus",
                                            endpoint_url="modbus-tcp://127.0.0.1:1", enabled=False)]
        cfg.subscriptions.subscriptions = [
            SubscriptionConfig(server_id="gone1", node_id="hr1", display_name="KeptUntilRemoved"),
            SubscriptionConfig(server_id="nosuch", node_id="hr2", display_name="LeftoverSignal"),
        ]
        page = (await async_client.get("/chart")).text
        assert "KeptUntilRemoved" in page and "LeftoverSignal" not in page     # leftover of an older removal
        resp = await async_client.post("/config/servers/gone1/delete")
        assert resp.status_code == 303
        assert [s.display_name for s in cfg.subscriptions.subscriptions] == ["LeftoverSignal"]
    finally:
        cfg.servers.servers, cfg.subscriptions.subscriptions = old_servers, old_subs
