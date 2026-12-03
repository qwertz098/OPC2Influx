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
    monkeypatch.setattr(chart, "_slow_signals", set())
    body = {"signals": [{"server_id": "s", "node_id": "n"}], "from": 0, "to": 3_600_000}
    first = (await async_client.post("/chart/history/data", json=body)).json()
    assert first["error"] is None and first["signals"][0]["points"] == [[int(when.timestamp() * 1000), 0.5, 0.0, 1.0]]
    await async_client.post("/chart/history/data", json=body)
    assert queries == ["fast", "slow", "slow"]
