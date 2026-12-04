"""Register view of a Modbus server: blocks read live for commissioning, not recorded."""
from __future__ import annotations

import pytest
import yaml

from app.modbus.codec import encode
from app.modbus.server import ModbusTcpServer, RegisterBank


@pytest.mark.asyncio
async def test_view_blocks_are_read_live_and_not_recorded(async_client, tmp_config_dir):
    bank = RegisterBank()
    bank.set_words("holding", 0, [1, 0xFFFE, 3])
    bank.set_words("holding", 10, encode(21.5, "float32", "ABCD"))
    bank.coil[3] = True
    bank.valid = {("holding", a) for a in range(0, 20)} | {("coil", a) for a in range(0, 8)}
    server = ModbusTcpServer(bank, port=0)
    await server.start()
    c = async_client
    try:
        r = await c.post("/config/servers", data={"protocol": "modbus", "display_name": "Dev",
                                                   "mb_host": f"127.0.0.1:{server.port}", "mb_unit_id": "1"},
                         follow_redirects=False)
        base = r.headers["location"].replace("/registers", "/view")
        page = await c.get(base)
        assert page.status_code == 200 and "not recorded" in page.text

        # add a block: answered with its values right away
        r = await c.post(base, json={"area": "holding", "start": "0", "count": "3", "format": "hex"})
        seg = r.json()["segment"]
        assert (seg["function"], seg["bits"], seg["start"], seg["count"]) == (3, False, 0, 3)
        assert r.json()["data"]["values"] == [1, 0xFFFE, 3] and r.json()["data"]["errors"] == []

        # start, length and mode change in place
        r = await c.post(base, json={"id": seg["id"], "start": "0x0A", "count": 2})
        assert r.json()["segment"]["start"] == 10 and r.json()["data"]["floats"][0] == 21.5
        r = await c.post(base, json={"id": seg["id"], "area": "coil", "start": 0, "count": 8})
        assert r.json()["segment"]["function"] == 1 and r.json()["data"]["values"][3] == 1
        assert "floats" not in r.json()["data"]
        r = await c.post(base, json={"id": seg["id"], "area": "holding", "start": 0, "count": 3})

        # format of one register; the block's default removes the entry again
        r = await c.post(f"{base}/{seg['id']}/format", json={"address": 1, "format": "int"})
        assert r.json() == {"formats": {"1": "int"}}
        r = await c.post(f"{base}/{seg['id']}/format", json={"address": 1, "format": "hex"})
        assert r.json() == {"formats": {}}
        r = await c.post(f"{base}/{seg['id']}/format", json={"address": 2, "format": "bin"})
        r = await c.post(base, json={"id": seg["id"], "count": 2})          # register 2 left the block
        assert r.json()["segment"]["formats"] == {}
        assert (await c.post(f"{base}/{seg['id']}/format", json={"address": 9, "format": "bin"})).status_code == 400

        # a block the device refuses shows the error, the others still read
        bad = (await c.post(base, json={"area": "holding", "start": 100, "count": 4})).json()
        assert bad["data"]["values"] == [None] * 4 and "exception 2" in bad["data"]["errors"][0]["error"]
        vals = (await c.get(base + "/values")).json()["segments"]
        assert vals[seg["id"]]["values"] == [1, 0xFFFE] and vals[bad["segment"]["id"]]["errors"][0]["start"] == 100

        # own read rate of a block, and reading only some blocks
        r = await c.post(base, json={"id": seg["id"], "every_ms": "5000"})
        assert r.json()["segment"]["every_ms"] == 5000
        assert (await c.post(base, json={"id": seg["id"], "every_ms": ""})).json()["segment"]["every_ms"] is None
        assert (await c.post(base, json={"id": seg["id"], "every_ms": 5})).status_code == 400
        some = (await c.get(base + "/values", params={"ids": seg["id"]})).json()["segments"]
        assert list(some) == [seg["id"]]

        # wrong input
        assert (await c.post(base, json={"start": "abc"})).json()["error"] == "start: not a number (abc)"
        assert (await c.post(base, json={"start": 65535, "count": 5})).status_code == 400
        assert (await c.post(base, json={"count": 5000})).status_code == 400

        # stored with the server, and no subscription came of it
        saved = yaml.safe_load((tmp_config_dir / "servers.yaml").read_text())["servers"][0]["modbus"]
        assert [(s["area"], s["start"], s["count"]) for s in saved["view_segments"]] == [("holding", 0, 2), ("holding", 100, 4)]
        subs = tmp_config_dir / "subscriptions.yaml"
        assert not subs.exists() or not (yaml.safe_load(subs.read_text()) or {}).get("subscriptions")

        # count from 1: a server setting, kept by the server form
        assert (await c.post(base + "/base", json={"base": 1})).json() == {"base": 1}
        sid = base.split("/")[3]
        await c.post(f"/config/servers/{sid}/update", data={"display_name": "Dev", "mb_host": f"127.0.0.1:{server.port}",
                                                     "mb_address_base": "1", "reconnect_interval": "7"},
                     follow_redirects=False)
        saved = yaml.safe_load((tmp_config_dir / "servers.yaml").read_text())["servers"][0]
        assert saved["modbus"]["address_base"] == 1 and len(saved["modbus"]["view_segments"]) == 2
        assert saved["reconnect_interval_seconds"] == 7

        assert (await c.post(f"{base}/{bad['segment']['id']}/delete")).json() == {"ok": True}
        assert len((await c.get(base + "/values")).json()["segments"]) == 1
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_view_writes_a_value_in_the_format_of_the_register(async_client, tmp_config_dir):
    bank = RegisterBank()
    bank.valid = {("holding", a) for a in range(0, 10)} | {("coil", a) for a in range(0, 8)} | {("input", 0)}
    server = ModbusTcpServer(bank, port=0)
    await server.start()
    c = async_client
    try:
        r = await c.post("/config/servers", data={"protocol": "modbus", "display_name": "Dev",
                                                   "mb_host": f"127.0.0.1:{server.port}", "mb_unit_id": "1"},
                         follow_redirects=False)
        base = r.headers["location"].replace("/registers", "/view")
        seg = (await c.post(base, json={"area": "holding", "start": 0, "count": 6, "format": "dec"})).json()["segment"]
        w = f"{base}/{seg['id']}/write"

        r = await c.post(w, json={"address": 0, "value": "1234"})
        assert r.json()["written"] == [1234] and r.json()["data"]["values"][0] == 1234
        assert (await c.post(w, json={"address": 1, "value": "-2"})).json()["data"]["values"][1] == 0xFFFE
        assert (await c.post(w, json={"address": 1, "value": "0x00ff"})).json()["data"]["values"][1] == 255

        # the register's own format says how the text is read
        await c.post(f"{base}/{seg['id']}/format", json={"address": 2, "format": "hex"})
        assert (await c.post(w, json={"address": 2, "value": "1F"})).json()["data"]["values"][2] == 0x1F
        await c.post(f"{base}/{seg['id']}/format", json={"address": 3, "format": "bin"})
        assert (await c.post(w, json={"address": 3, "value": "0000 0000 0000 0101"})).json()["data"]["values"][3] == 5
        await c.post(f"{base}/{seg['id']}/format", json={"address": 4, "format": "float"})
        r = await c.post(w, json={"address": 4, "value": "21,5"})
        assert r.json()["written"] == encode(21.5, "float32", "ABCD") and r.json()["data"]["floats"][4] == 21.5

        # wrong input and what cannot be written
        assert (await c.post(w, json={"address": 0, "value": "70000"})).status_code == 400
        assert (await c.post(w, json={"address": 0, "value": "abc"})).status_code == 400
        assert (await c.post(w, json={"address": 9, "value": "1"})).status_code == 400      # outside the block

        coil = (await c.post(base, json={"area": "coil", "start": 0, "count": 8})).json()["segment"]
        r = await c.post(f"{base}/{coil['id']}/write", json={"address": 3, "value": "1"})
        assert r.json()["data"]["values"][3] == 1 and bank.coil[3]
        assert (await c.post(f"{base}/{coil['id']}/write", json={"address": 3, "value": "2"})).status_code == 400

        # a form of a foreign website cannot send JSON as such: refused
        r = await c.post(w, content='{"address": 0, "value": "7"}', headers={"Content-Type": "text/plain"})
        assert r.status_code == 415
        assert (await c.get(base + "/values")).json()["segments"][seg["id"]]["values"][0] == 1234

        # a disabled server is still read here, but not written to
        sid = base.split("/")[3]
        await c.post(f"/config/servers/{sid}/toggle")
        r = await c.post(w, json={"address": 0, "value": "9"})
        assert r.status_code == 409 and "disabled" in r.json()["error"]
        assert (await c.get(base + "/values")).json()["segments"][seg["id"]]["values"][0] == 1234
        await c.post(f"/config/servers/{sid}/toggle")

        ro = (await c.post(base, json={"area": "input", "start": 0, "count": 1})).json()["segment"]
        r = await c.post(f"{base}/{ro['id']}/write", json={"address": 0, "value": "1"})
        assert r.status_code == 400 and "Only holding" in r.json()["error"]
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_view_reads_the_register_after_the_block_only_for_a_float(minimal_state):
    """One request per block and poll; the extra one only when the last register is a float."""
    from app.config import ModbusServerSettings, ModbusViewSegment, ServerConfig
    from app.routers.modbus_view import read_segment

    class Mgr:
        def __init__(self): self.calls = []
        async def read_raw(self, srv, unit, fc, address, count):
            self.calls.append((address, count))
            return [0] * count

    srv = ServerConfig(id="s", display_name="s", endpoint_url="modbus-tcp://x:502", protocol="modbus",
                       modbus=ModbusServerSettings())
    mgr = Mgr()
    seg = ModbusViewSegment(area="holding", start=0, count=4, format="dec")
    out = await read_segment(mgr, srv, seg)
    assert mgr.calls == [(0, 4)] and out["floats"][3] is None

    mgr.calls.clear()
    seg.formats = {"3": "float"}
    out = await read_segment(mgr, srv, seg)
    assert mgr.calls == [(0, 4), (4, 1)] and out["floats"][3] == 0.0
