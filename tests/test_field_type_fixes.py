"""InfluxDB field type conflicts: convert values to the stored type, or write them to a field of their own."""
import asyncio
import json
from datetime import datetime, timezone

import pytest
from influxdb_client.rest import ApiException

from app.config import FieldTypeFix, InfluxTargetConfig
from app.influxdb.writer import InfluxTargetWriter, WritePoint, convert_value
from app.state import InfluxTargetStatus

TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("value,to,out", [
    (5, "boolean", "true"), (0, "boolean", "false"), (0.0, "boolean", "false"), (-2, "boolean", "true"),
    (" On ", "boolean", "true"), ("no", "boolean", "false"), ("maybe", "boolean", None),
    (True, "integer", "1i"), (2.7, "integer", "3i"), (-2.5, "integer", "-2i"), ("12", "integer", "12i"),
    (3, "unsigned", "3u"), (-1, "unsigned", None), (True, "float", "1"), (5, "float", "5"),
    ("1.5", "float", "1.5"), ("N/A", "float", None), (float("nan"), "float", None), (float("inf"), "integer", None),
    (5, "string", '"5"'), (True, "string", '"true"'), (1.5, "string", '"1.5"'),
])
def test_convert_value(value, to, out):
    assert convert_value(value, to) == out


def _writer(fixes=(), **kw):
    cfg = InfluxTargetConfig(field_fixes=list(fixes), **kw)
    return InfluxTargetWriter(cfg, InfluxTargetStatus())


def _line(writer, value, field="value", measurement="M"):
    return writer._to_line(WritePoint(measurement, {}, field, value, TS))


def test_convert_fix_writes_the_stored_type():
    w = _writer([FieldTypeFix(measurement="M", field="value", action="convert", stored_type="boolean")])
    assert _line(w, 1).startswith("M value=true ")
    assert _line(w, 0).startswith("M value=false ")
    assert _line(w, True).startswith("M value=true ")                   # already the stored type
    assert _line(w, 1, field="other").startswith("M other=1i ")         # other fields untouched
    assert _line(w, 1, measurement="N").startswith("N value=1i ")


def test_convert_fix_drops_and_counts_what_cannot_be_converted():
    w = _writer([FieldTypeFix(measurement="M", field="value", action="convert", stored_type="float")])
    assert _line(w, 3).startswith("M value=3 ")
    assert _line(w, "Err") is None and w.status.convert_dropped == 1


def test_separate_fix_writes_other_types_to_their_own_field():
    w = _writer([FieldTypeFix(measurement="M", field="value", action="separate", stored_type="boolean")])
    assert _line(w, 7).startswith("M value_int=7i ")
    assert _line(w, 1.5).startswith("M value_float=1.5 ")
    assert _line(w, "x").startswith('M value_str="x" ')
    assert _line(w, False).startswith("M value=false ")


def test_type_suffix_wins_over_fixes():
    w = _writer([FieldTypeFix(measurement="M", field="value", stored_type="boolean")], type_suffix=True)
    assert _line(w, 1).startswith("M value_integer=1i ")


class _Api:
    def __init__(self, fail):
        self.fail = fail

    async def write(self, **kw):
        if self.fail:
            self.fail -= 1
            body = json.dumps({"message": 'partial write: field type conflict: input field "value" on '
                                          'measurement "PLANT.MBC.Locked" is type integer, already exists as type boolean'})
            raise _exc(body)


def _exc(body):
    e = ApiException(status=422, reason="Unprocessable Entity")
    e.body = body
    return e


class _Client:
    def __init__(self, fail=1):
        self.api = _Api(fail)

    def write_api(self):
        return self.api


def _conflicting_write(writer):
    writer._client = _Client()
    asyncio.run(writer._write_batch([WritePoint("PLANT.MBC.Locked", {}, "value", 1, TS)]))


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("INFLUX_AUTO_CONVERT", raising=False)


def test_auto_convert_is_on_by_default_and_the_env_wins(monkeypatch):
    from app.config import auto_convert_enabled
    on, off = InfluxTargetConfig(), InfluxTargetConfig(auto_convert_conflicts=False)
    assert on.auto_convert_conflicts and auto_convert_enabled(on) and not auto_convert_enabled(off)
    monkeypatch.setenv("INFLUX_AUTO_CONVERT", "false")
    assert not auto_convert_enabled(on)
    monkeypatch.setenv("INFLUX_AUTO_CONVERT", "1")
    assert auto_convert_enabled(off)
    monkeypatch.setenv("INFLUX_AUTO_CONVERT", "")                     # empty: the target decides
    assert not auto_convert_enabled(off)


def test_env_off_lists_the_conflict(monkeypatch):
    monkeypatch.setenv("INFLUX_AUTO_CONVERT", "false")
    w = _writer()
    _conflicting_write(w)
    assert len(w.status.schema_conflicts) == 1 and w.cfg.field_fixes == []


def test_conflict_is_listed_with_its_details():
    w = _writer(auto_convert_conflicts=False)
    _conflicting_write(w)
    entry = "PLANT.MBC.Locked.value (input: integer, stored: boolean)"
    assert w.status.schema_conflicts == [entry]
    assert w.status.schema_conflict_details[entry] == ("PLANT.MBC.Locked", "value", "integer", "boolean")
    assert w.cfg.field_fixes == []


def test_auto_convert_adds_a_fix_saves_it_and_reports_it():
    saved, alarms = [], []
    cfg = InfluxTargetConfig()                                         # on by default
    w = InfluxTargetWriter(cfg, InfluxTargetStatus(), on_alarm=lambda *a, **k: alarms.append(a),
                           on_fix=lambda: saved.append(1))
    _conflicting_write(w)
    assert [(f.measurement, f.field, f.action, f.stored_type) for f in cfg.field_fixes] == \
        [("PLANT.MBC.Locked", "value", "convert", "boolean")]
    assert saved == [1] and w.status.schema_conflicts == []
    assert any("now converted to boolean" in a[2] for a in alarms)
    assert not w.config_changed(cfg)                                    # no restart needed
    assert _line(w, 1, measurement="PLANT.MBC.Locked").startswith("PLANT.MBC.Locked value=true ")


@pytest.mark.asyncio
async def test_fix_buttons_and_removal(async_client):
    import app.main as main_mod
    state = main_mod.app.state.runtime
    c = async_client
    await c.post("/config/influxdb", data={"display_name": "DB", "url": "http://127.0.0.1:1",
                                           "token": "t", "org": "o", "bucket": "b"})
    t = state.config.influxdb.targets[0]
    status = state.influx_status.setdefault(t.id, InfluxTargetStatus())
    entries = []
    for i, name in enumerate(["A.value", "B.value", "C.value"]):
        e = f"{name} (input: integer, stored: boolean)"
        status.schema_conflicts.append(e)
        status.schema_conflict_details[e] = (name.split(".")[0], "value", "integer", "boolean")
        entries.append(e)
    page = (await c.get("/")).text
    assert "Convert to boolean" in page and "Write to value_int" in page and "Convert all" in page

    r = await c.post(f"/config/influxdb/{t.id}/fix-conflict", data={"conflict": entries[0], "action": "separate"})
    assert r.status_code == 303
    t = state.config.influxdb.targets[0]
    assert [(f.measurement, f.action) for f in t.field_fixes] == [("A", "separate")]
    await c.post("/config/influxdb/fix-all-conflicts")
    t = state.config.influxdb.targets[0]
    assert sorted((f.measurement, f.action) for f in t.field_fixes) == \
        [("A", "separate"), ("B", "convert"), ("C", "convert")]
    assert state.influx_status[t.id].schema_conflicts == []
    from app.config import load_config
    assert len(load_config(state.config_dir).influxdb.targets[0].field_fixes) == 3     # saved

    page = (await c.get("/config/influxdb")).text
    assert "Field type fixes" in page and "converted to boolean" in page
    await c.post(f"/config/influxdb/{t.id}/field-fix/delete", data={"measurement": "B", "field": "value"})
    assert [f.measurement for f in state.config.influxdb.targets[0].field_fixes] == ["A", "C"]


@pytest.mark.asyncio
async def test_edit_form_sets_auto_convert(async_client):
    import app.main as main_mod
    state = main_mod.app.state.runtime
    c = async_client
    await c.post("/config/influxdb", data={"display_name": "DB", "url": "http://127.0.0.1:1",
                                           "token": "t", "org": "o", "bucket": "b"})
    t = state.config.influxdb.targets[0]
    form = (await c.get(f"/config/influxdb/{t.id}/edit")).text
    assert 'name="auto_convert_conflicts"' in form
    await c.post(f"/config/influxdb/{t.id}/update", data={"display_name": "DB", "url": t.url, "org": "o", "bucket": "b",
                                                    "priority": "1", "auto_convert_conflicts": "1"})
    assert state.config.influxdb.targets[0].auto_convert_conflicts
    await c.post(f"/config/influxdb/{t.id}/update", data={"display_name": "DB", "url": t.url, "org": "o",
                                                           "bucket": "b", "priority": "1"})
    assert not state.config.influxdb.targets[0].auto_convert_conflicts


@pytest.mark.asyncio
async def test_edit_form_read_only_when_set_by_env(async_client, monkeypatch):
    import app.main as main_mod
    state = main_mod.app.state.runtime
    c = async_client
    await c.post("/config/influxdb", data={"display_name": "DB", "url": "http://127.0.0.1:1",
                                           "token": "t", "org": "o", "bucket": "b"})
    t = state.config.influxdb.targets[0]
    monkeypatch.setenv("INFLUX_AUTO_CONVERT", "false")
    form = (await c.get(f"/config/influxdb/{t.id}/edit")).text
    assert 'name="auto_convert_conflicts"' not in form and "INFLUX_AUTO_CONVERT" in form and "<b>off</b>" in form
    await c.post(f"/config/influxdb/{t.id}/update", data={"display_name": "DB", "url": t.url, "org": "o",
                                                           "bucket": "b", "priority": "1"})
    assert state.config.influxdb.targets[0].auto_convert_conflicts         # setting kept, env decides
