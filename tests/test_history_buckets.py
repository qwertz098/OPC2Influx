"""History buckets: downsampled copies of the main bucket that History reads long ranges from."""
from __future__ import annotations

import pytest

from app.config import (
    HistoryBucketConfig, InfluxTargetConfig, history_buckets_text, parse_history_buckets,
)
from app.influxdb.bucket_admin import detect_history_buckets
from app.routers.chart import pick_history_bucket

DAY = 86_400_000
NOW = 400 * DAY


def _target(raw_days=30.0):
    return InfluxTargetConfig(bucket="raw", history_raw_days=raw_days, history_buckets=[
        HistoryBucketConfig(bucket="medium", resolution_seconds=60, retention_days=365),
        HistoryBucketConfig(bucket="archive", resolution_seconds=900, retention_days=0),
    ])


def test_bucket_is_the_coarsest_that_is_fine_enough_and_reaches_back():
    t = _target()
    assert pick_history_bucket(t, NOW - DAY // 4, 20, NOW) == ("raw", 0)           # 6 h, 20 s windows
    assert pick_history_bucket(t, NOW - DAY, 86, NOW) == ("medium", 60)            # 24 h
    assert pick_history_bucket(t, NOW - 30 * DAY, 2592, NOW) == ("archive", 900)   # 30 d
    # zoomed into an hour 100 days ago: raw no longer has it, medium is the finest that does
    assert pick_history_bucket(t, NOW - 100 * DAY, 4, NOW) == ("medium", 60)
    assert pick_history_bucket(t, NOW - 399 * DAY, 4, NOW) == ("archive", 900)     # older than medium keeps


def test_without_history_buckets_everything_comes_from_the_main_bucket():
    plain = InfluxTargetConfig(bucket="opcua")
    assert pick_history_bucket(plain, NOW - 365 * DAY, 31536, NOW) == ("opcua", 0)
    limited = InfluxTargetConfig(bucket="opcua", history_raw_days=30)
    assert pick_history_bucket(limited, NOW - 365 * DAY, 31536, NOW) == ("opcua", 0)


def test_form_text_round_trip_and_errors():
    buckets = parse_history_buckets("medium, 1m, 365d\n\n archive ,15m\n")
    assert [(b.bucket, b.resolution_seconds, b.retention_days) for b in buckets] == [
        ("medium", 60, 365), ("archive", 900, 0)]
    assert history_buckets_text(buckets) == "medium, 1m, 365d\narchive, 15m"
    for bad in ("medium", "medium, soon", "medium, 0s", "a, 1m, 2d, x"):
        with pytest.raises(ValueError):
            parse_history_buckets(bad)


def test_detect_reads_buckets_and_resolution_from_the_tasks():
    task = ('option task = {{name: "t", every: 1h, offset: 5m}}\n\nfrom(bucket: "{src}")\n'
            '    |> range(start: -task.every)\n'
            '    |> aggregateWindow(every: {every}, fn: last, createEmpty: false)\n    |> to(bucket: "{dst}")\n')
    fluxes = [task.format(src="medium", every="15m", dst="archive"),     # chain, listed first
              task.format(src="raw", every="1m", dst="medium"),
              task.format(src="elsewhere", every="1h", dst="other"),     # not from this bucket
              'from(bucket: "raw") |> range(start: -1h) |> mean()']      # no downsampling into a bucket
    raw_days, buckets = detect_history_buckets(
        "raw", {"raw": 30 * 86400, "medium": 365 * 86400, "archive": 0}, fluxes)
    assert raw_days == 30
    assert history_buckets_text(buckets) == "medium, 1m, 365d\narchive, 15m"


@pytest.mark.asyncio
async def test_target_form_saves_history_buckets_and_rejects_bad_lines(async_client, monkeypatch):
    import app.main as main_mod
    import app.routers.influxdb_config as router_mod

    state = main_mod.app.state.runtime
    target = InfluxTargetConfig(id="hb1", url="http://x", token="t", bucket="raw")
    state.config.influxdb.targets.append(target)
    form = {"display_name": "Main", "url": "http://x", "org": "o", "bucket": "raw", "priority": "1",
            "history_buckets": "medium, 1m, 365d\narchive, 15m", "history_raw_days": "30"}
    resp = await async_client.post("/config/influxdb/hb1/update", data=form)
    assert resp.status_code == 303
    assert [b.bucket for b in target.history_buckets] == ["medium", "archive"] and target.history_raw_days == 30
    page = await async_client.get("/config/influxdb/hb1/edit")
    assert "medium, 1m, 365d" in page.text and "detectHistoryBuckets" in page.text

    bad = await async_client.post("/config/influxdb/hb1/update",
                                  data={**form, "display_name": "Changed", "history_buckets": "medium"})
    assert bad.status_code == 400 and target.display_name == "Main"      # nothing changed

    async def fake_detect(cfg):
        return 30.0, [HistoryBucketConfig(bucket="medium", resolution_seconds=60, retention_days=365)], \
            {"bucket": "raw", "tasks": 2, "task_sources": ["raw"]}
    monkeypatch.setattr(router_mod, "detect_history_buckets_of", fake_detect)
    found = await async_client.get("/config/influxdb/hb1/history-buckets/detect")
    assert found.json() == {"raw_days": 30.0, "text": "medium, 1m, 365d", "count": 1,
                            "seen": {"bucket": "raw", "tasks": 2, "task_sources": ["raw"]}}

    async def no_access(cfg):
        raise ValueError("InfluxDB rejected the request (401 Unauthorized): unauthorized access")
    monkeypatch.setattr(router_mod, "detect_history_buckets_of", no_access)
    denied = await async_client.get("/config/influxdb/hb1/history-buckets/detect")
    assert denied.status_code == 502 and "401" in denied.json()["error"]


@pytest.mark.asyncio
async def test_history_reads_a_long_range_from_the_downsampled_bucket(async_client, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import app.main as main_mod
    import app.routers.chart as chart
    from app.config import SubscriptionConfig

    state = main_mod.app.state.runtime
    t = _target()
    t.id, t.url, t.token = "hb2", "http://x", "t"
    state.config.influxdb.targets.append(t)
    state.config.subscriptions.subscriptions.append(SubscriptionConfig(server_id="hs", node_id="hn"))
    seen = []
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class FakeQuery:
        async def query(self, flux, org=None):
            seen.append(flux)
            recs = [SimpleNamespace(values={"agg": a}, get_time=lambda: when, get_value=lambda v=v: v)
                    for a, v in (("sum", 6.0), ("count", 2.0), ("min", 1.0), ("max", 5.0))]
            return [SimpleNamespace(records=recs)]

    class FakeClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def query_api(self): return FakeQuery()

    monkeypatch.setattr(chart, "InfluxDBClientAsync", FakeClient)
    monkeypatch.setattr(chart, "_slow_signals", {})
    monkeypatch.setattr(chart, "_bucket_access", {})
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    body = {"signals": [{"server_id": "hs", "node_id": "hn"}], "target_id": "hb2", "points": 1000}
    year = (await async_client.post("/chart/history/data", json={**body, "from": now - 365 * DAY, "to": now})).json()
    assert year["bucket"] == "archive" and year["bucket_resolution"] == 900
    assert 'from(bucket: "archive")' in seen[-1]
    hour = (await async_client.post("/chart/history/data", json={**body, "from": now - DAY // 24, "to": now})).json()
    assert hour["bucket"] == "raw" and 'from(bucket: "raw")' in seen[-1]
    # zoomed into ten minutes two months ago: medium, and no window finer than its one value per minute
    old = (await async_client.post("/chart/history/data", json={
        **body, "from": now - 60 * DAY, "to": now - 60 * DAY + 600_000})).json()
    assert old["bucket"] == "medium" and old["bucket_seconds"] == 60 and "every: 60s" in seen[-1]


def test_new_bucket_counts_only_for_ranges_after_it_was_set_up():
    from datetime import datetime, timezone
    now = int(datetime(2026, 12, 13, tzinfo=timezone.utc).timestamp() * 1000)
    t = InfluxTargetConfig(bucket="raw", history_buckets=parse_history_buckets(
        "medium, 1m, 365d, since 2026-12-03\narchive, 15m, since 2026-12-03"))
    assert history_buckets_text(t.history_buckets).splitlines()[1] == "archive, 15m, since 2026-12-03"
    assert pick_history_bucket(t, now - 5 * DAY, 432, now) == ("medium", 60)       # after the set-up
    assert pick_history_bucket(t, now - 365 * DAY, 31536, now) == ("raw", 0)       # before: only raw has it
    with pytest.raises(ValueError):
        parse_history_buckets("medium, 1m, since yesterday")


def test_init_creates_only_what_is_missing(monkeypatch):
    import app.influxdb.bucket_admin as admin
    created = {"buckets": [], "tasks": []}

    class Buckets:
        def find_bucket_by_name(self, name):
            return object() if name in ("raw", "medium") else None
        def create_bucket(self, bucket_name=None, retention_rules=None, org=None, description=None):
            created["buckets"].append((bucket_name, retention_rules.every_seconds if retention_rules else 0))

    class Tasks:
        def find_tasks(self, **kw):
            return [type("T", (), {"flux": 'from(bucket: "raw") |> aggregateWindow(every: 1m, fn: last) |> to(bucket: "medium")'})()]
        def create_task(self, task_create_request=None):
            created["tasks"].append(task_create_request.flux)

    class Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def buckets_api(self): return Buckets()
        def tasks_api(self): return Tasks()

    monkeypatch.setattr(admin, "InfluxDBClient", Client)
    buckets = parse_history_buckets("medium, 1m, 365d\narchive, 15m\nyear, 1h, 730d")
    report = admin._sync_init_history_buckets(InfluxTargetConfig(bucket="raw", token="t"), buckets)
    assert created["buckets"] == [("archive", 0), ("year", 730 * 86400)]
    assert len(created["tasks"]) == 2 and 'to(bucket: "archive")' in created["tasks"][0]
    assert "aggregateWindow(every: 15m, fn: last, createEmpty: false)" in created["tasks"][0]
    assert 'every: 1h, offset: 5m' in created["tasks"][0] and 'from(bucket: "raw")' in created["tasks"][0]
    # medium's existing task keeps the last value only: archive is fed from raw.
    # year is fed from archive, whose new task keeps mean / min / max
    assert 'name: "archive-to-year"' in created["tasks"][1] and 'from(bucket: "archive")' in created["tasks"][1]
    assert "/_min$/" in created["tasks"][1] and "fn: min" in created["tasks"][1]
    assert report[0] == "medium: bucket exists, a task already writes to it"
    assert report[1] == "archive: bucket created, task raw-to-archive created"
    assert report[2] == "year: bucket created, task archive-to-year created"
    assert buckets[0].since == "" and buckets[1].since and buckets[2].since      # new ones: empty before today


@pytest.mark.asyncio
async def test_init_route_saves_the_fields_and_reports_errors(async_client, monkeypatch):
    import app.main as main_mod
    import app.routers.influxdb_config as router_mod

    target = InfluxTargetConfig(id="hb3", url="http://x", token="t", bucket="raw")
    main_mod.app.state.runtime.config.influxdb.targets.append(target)

    async def fake_init(cfg, buckets):
        buckets[0].since = "2026-12-03"
        return ["medium: bucket created, task raw-to-medium created"]
    monkeypatch.setattr(router_mod, "init_history_buckets", fake_init)
    ok = await async_client.post("/config/influxdb/hb3/history-buckets/init",
                                 json={"history_buckets": "medium, 1m, 365d", "history_raw_days": "30"})
    assert ok.json() == {"ok": True, "report": ["medium: bucket created, task raw-to-medium created"],
                         "text": "medium, 1m, 365d, since 2026-12-03"}
    assert target.history_raw_days == 30 and target.history_buckets[0].since == "2026-12-03"

    empty = await async_client.post("/config/influxdb/hb3/history-buckets/init", json={"history_buckets": ""})
    assert empty.status_code == 400

    async def denied(cfg, buckets):
        raise ValueError("InfluxDB rejected the request (403 Forbidden): insufficient permissions")
    monkeypatch.setattr(router_mod, "init_history_buckets", denied)
    target.history_buckets = []
    bad = await async_client.post("/config/influxdb/hb3/history-buckets/init", json={"history_buckets": "a, 1m"})
    assert bad.status_code == 502 and "403" in bad.json()["error"] and target.history_buckets == []
    page = await async_client.get("/config/influxdb/hb3/edit")
    assert "Initialize buckets for archiving" in page.text and "info-icon" in page.text


@pytest.mark.asyncio
async def test_history_falls_back_to_the_main_bucket_when_the_token_may_not_read(async_client, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import app.main as main_mod
    import app.routers.chart as chart
    from app.config import SubscriptionConfig
    from influxdb_client.rest import ApiException

    state = main_mod.app.state.runtime
    t = _target()
    t.id, t.url, t.token = "hb4", "http://x", "t"
    state.config.influxdb.targets.append(t)
    state.config.subscriptions.subscriptions.append(SubscriptionConfig(server_id="fs", node_id="fn"))
    seen = []
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class FakeQuery:
        async def query(self, flux, org=None):
            seen.append(flux)
            if 'from(bucket: "raw")' not in flux:
                raise ApiException(status=404, reason="Not Found")
            recs = [SimpleNamespace(values={"agg": a}, get_time=lambda: when, get_value=lambda v=v: v)
                    for a, v in (("sum", 6.0), ("count", 2.0), ("min", 1.0), ("max", 5.0))]
            return [SimpleNamespace(records=recs)]

    class FakeClient:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def query_api(self): return FakeQuery()

    monkeypatch.setattr(chart, "InfluxDBClientAsync", FakeClient)
    monkeypatch.setattr(chart, "_slow_signals", {})
    monkeypatch.setattr(chart, "_bucket_access", {})
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    body = {"signals": [{"server_id": "fs", "node_id": "fn"}], "target_id": "hb4", "points": 1000,
            "from": now - 365 * DAY, "to": now}
    data = (await async_client.post("/chart/history/data", json=body)).json()
    assert data["bucket"] == "raw" and data["bucket_resolution"] == 0
    assert data["fallback"]["bucket"] == "archive" and "404" in data["fallback"]["reason"]
    assert data["error"] is None and data["signals"][0]["points"] == [[int(when.timestamp() * 1000), 3.0, 1.0, 5.0]]
    probes = sum('from(bucket: "archive")' in f for f in seen)
    await async_client.post("/chart/history/data", json=body)
    assert sum('from(bucket: "archive")' in f for f in seen) == probes == 1     # remembered, not asked again


def test_archive_task_keeps_last_and_for_numbers_mean_min_max():
    from app.influxdb.bucket_admin import archive_task
    name, flux = archive_task("raw", HistoryBucketConfig(bucket="medium", resolution_seconds=60))
    assert name == "raw-to-medium" and flux.startswith('import "types"\n\noption task = {name: "raw-to-medium", every: 5m, offset: 1m}')
    assert flux.count('|> to(bucket: "medium")') == 4
    assert "src()\n    |> aggregateWindow(every: 1m, fn: last, createEmpty: false)" in flux       # every type
    for fn in ("mean", "min", "max"):
        assert (f"numbers\n    |> aggregateWindow(every: 1m, fn: {fn}, createEmpty: false)\n"
                f'    |> map(fn: (r) => ({{r with _field: r._field + "_{fn}"}}))') in flux
        assert f'yield(name: "{fn}")' in flux                    # several results need names
    assert "numbers = src()" in flux and "numbers()" not in flux          # one read for the three
    chained = archive_task("raw", HistoryBucketConfig(bucket="archive", resolution_seconds=900), source="medium")[1]
    assert 'name: "medium-to-archive", every: 1h, offset: 5m' in chained and "types" not in chained
    assert 'filter(fn: (r) => r._field !~ /_(mean|min|max)$/)\n    |> aggregateWindow(every: 15m, fn: last' in chained
    assert 'filter(fn: (r) => r._field =~ /_mean$/)\n    |> aggregateWindow(every: 15m, fn: mean' in chained
    assert history_buckets_text(detect_history_buckets("raw", {}, [chained, flux])[1]) == "medium, 1m\narchive, 15m"
    # the app recognises its own task again
    assert history_buckets_text(detect_history_buckets("raw", {"raw": 0, "medium": 0}, [flux])[1]) == "medium, 1m"


def test_kept_mean_min_max_win_where_they_exist_and_old_windows_still_show():
    from datetime import datetime, timezone
    from app.routers.chart import history_flux_fast, merge_windows
    start, stop = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    plain = history_flux_fast("raw", "m", "value", False, start, stop, 60)
    assert "value_min" not in plain                              # the main bucket has no such fields
    rich = history_flux_fast("medium", "m", "value", True, start, stop, 900, rich=True)
    for field, fn, label in (("value_float_min", "min", "rmin"), ("value_integer_max", "max", "rmax"),
                             ("value_float_mean", "sum", "rsum"), ("value_mean", "count", "rcount")):
        assert f'r._field == "{field}"' in rich and f'fn: {fn}) |> toFloat() |> set(key: "agg", value: "{label}")' in rich
    assert "value_bool_min" not in rich
    last = history_flux_fast("medium", "m", "value", False, start, stop, 900, "last", rich=True)
    assert '"rmin"' in last and '"rmax"' in last and '"rsum"' not in last

    rows = [
        # window 0: from before the tasks kept more than the last value
        (0, "sum", 20.0), (0, "count", 2.0), (0, "min", 9.0), (0, "max", 11.0),
        # window 900: the task kept mean / min / max — the real peak of 50 shows
        (900, "sum", 20.0), (900, "count", 2.0), (900, "min", 9.0), (900, "max", 11.0),
        (900, "rsum", 24.0), (900, "rcount", 2.0), (900, "rmin", 2.0), (900, "rmax", 50.0),
    ]
    assert merge_windows(rows) == [[0, 10.0, 9.0, 11.0], [900, 12.0, 2.0, 50.0]]
    assert merge_windows([(0, "last", 7.0), (0, "min", 7.0), (0, "max", 7.0), (0, "rmin", 1.0), (0, "rmax", 9.0)]) \
        == [[0, 7.0, 1.0, 9.0]]


@pytest.mark.asyncio
async def test_target_forms_explain_the_token_rights_and_carry_the_levels_table(async_client):
    import app.main as main_mod
    target = InfluxTargetConfig(id="hb5", url="http://x", token="t", bucket="raw",
                                history_buckets=parse_history_buckets("medium, 1m, 365d"))
    main_mod.app.state.runtime.config.influxdb.targets.append(target)
    edit = (await async_client.get("/config/influxdb/hb5/edit")).text
    assert 'data-history-levels data-target-id="hb5"' in edit
    assert '<textarea name="history_buckets" hidden>medium, 1m, 365d</textarea>' in edit
    for page in (edit, (await async_client.get("/config/influxdb")).text):
        assert "What the token must be allowed to do" in page and "Smallest token for normal operation" in page
    help_page = (await async_client.get("/help")).text
    assert "What the token must be allowed to do" in help_page and "read buckets, read tasks" in help_page
