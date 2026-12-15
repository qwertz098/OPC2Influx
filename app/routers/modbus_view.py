"""
Register view of a Modbus TCP server, for commissioning: blocks of registers
(area = function code, start, length, default format) are read while the page
is open and shown raw. Nothing is recorded; a block is not a subscription.
"""
from __future__ import annotations

import logging
import math

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import ModbusViewSegment, ServerConfig, save_servers
from app.dependencies import get_state
from app.modbus.codec import AREAS, MAX_BITS, MAX_REGISTERS, decode, encode
from app.state import RuntimeState

router = APIRouter(prefix="/config/servers/{server_id}/view")
templates = Jinja2Templates(directory="templates")
logger = logging.getLogger(__name__)

FORMATS = {"dec": "Dec", "int": "Dec ±", "hex": "Hex", "bin": "Bin", "float": "Float"}
MAX_COUNT = 2000            # registers of one block
MAX_SEGMENTS = 20


def _server(state: RuntimeState, server_id: str) -> ServerConfig | None:
    return next((s for s in state.config.servers.servers if s.id == server_id and s.protocol == "modbus"), None)


def _number(value, name: str, lo: int, hi: int) -> int:
    text = str(value if value is not None else "").strip().lower()
    try:
        n = int(text, 16) if text.startswith("0x") else int(text)
    except ValueError:
        raise ValueError(f"{name}: not a number ({value})") from None
    if not lo <= n <= hi:
        raise ValueError(f"{name}: {lo} … {hi}")
    return n


def _fill(seg: ModbusViewSegment, data: dict) -> None:
    """Fields of a block from the form (only those sent); raises ValueError."""
    if "area" in data:
        if data["area"] not in AREAS:
            raise ValueError("area: unknown")
        seg.area = data["area"]
    if "start" in data:
        seg.start = _number(data["start"], "start", 0, 65535)
    if "count" in data:
        seg.count = _number(data["count"], "length", 1, MAX_COUNT)
    if seg.start + seg.count > 65536:
        raise ValueError("start + length: at most 65536")
    if "format" in data:
        if data["format"] not in FORMATS:
            raise ValueError("format: unknown")
        seg.format = data["format"]
    if "name" in data:
        seg.name = str(data["name"] or "").strip()[:80]
    if "unit_id" in data:
        text = str(data["unit_id"] if data["unit_id"] is not None else "").strip()
        seg.unit_id = _number(text, "unit id", 0, 255) if text else None
    if "every_ms" in data:
        text = str(data["every_ms"] if data["every_ms"] is not None else "").strip()
        seg.every_ms = _number(text, "read rate (ms)", 200, 600_000) if text else None
    # formats of single registers that left the block go with them
    inside = range(seg.start, seg.start + seg.count)
    seg.formats = {a: f for a, f in seg.formats.items() if a.isdigit() and int(a) in inside and f in FORMATS}


def _dump(seg: ModbusViewSegment) -> dict:
    return {**seg.model_dump(), "function": AREAS[seg.area][0], "bits": AREAS[seg.area][1]}


def _float(words: list, order: str):
    """float32 of two registers, as a number or a text (NaN / infinity are not JSON)."""
    if len(words) < 2 or words[0] is None or words[1] is None:
        return None
    v = decode(words, "float32", order)
    return v if math.isfinite(v) else str(v)


async def read_segment(mgr, srv: ServerConfig, seg: ModbusViewSegment) -> dict:
    """Current content of a block: one value per address (None where the read
    failed), float32 of each address with its next one, and the errors of the
    requests that failed. A block is read in several requests if it is long;
    one refused request does not hide the rest."""
    fc, bits, _label = AREAS[seg.area]
    unit = srv.modbus.unit_id if seg.unit_id is None else seg.unit_id
    step = MAX_BITS if bits else max(1, min(srv.modbus.max_registers, MAX_REGISTERS))
    # float needs the register after the last one of the block: one more request,
    # so only if the last register is shown as float
    last_float = seg.formats.get(str(seg.start + seg.count - 1), seg.format) == "float"
    want = seg.count + 1 if last_float and not bits and seg.start + seg.count < 65536 else seg.count
    values: list = [None] * want
    errors = []
    for off in range(0, seg.count, step):
        n = min(step, seg.count - off)
        try:
            data = await mgr.read_raw(srv, unit, fc, seg.start + off, n)
            values[off:off + n] = [int(v) for v in data[:n]]
        except Exception as exc:
            errors.append({"start": seg.start + off, "count": n, "error": str(exc) or type(exc).__name__})
            if not hasattr(exc, "code"):          # no connection: the other requests would fail alike
                break
    if want > seg.count and not errors:
        try:
            values[seg.count] = int((await mgr.read_raw(srv, unit, fc, seg.start + seg.count, 1))[0])
        except Exception:
            pass                                   # the block ends where the device's registers end
    out = {"values": values[:seg.count], "errors": errors}
    if not bits:
        out["floats"] = [_float(values[i:i + 2], srv.modbus.order) for i in range(seg.count)]
    return out


def _manager(state: RuntimeState):
    from app.modbus.manager import ModbusManager
    return state.opcua_manager.modbus if state.opcua_manager else ModbusManager(state)


@router.get("", response_class=HTMLResponse)
async def page(server_id: str, request: Request, state: RuntimeState = Depends(get_state)):
    srv = _server(state, server_id)
    if srv is None:
        return RedirectResponse("/config/servers", status_code=303)
    return templates.TemplateResponse(request, "config/modbus_view.html", {
        "request": request, "srv": srv, "status": state.server_status.get(srv.id),
        "segments": [_dump(s) for s in srv.modbus.view_segments],
        "areas": AREAS, "formats": FORMATS, "max_count": MAX_COUNT,
    })


@router.post("/base")
async def set_base(server_id: str, request: Request, state: RuntimeState = Depends(get_state)):
    """Count addresses from 0 or 1 (server setting, also in the server form)."""
    srv = _server(state, server_id)
    if srv is None:
        return JSONResponse({"error": "Server not found"}, status_code=404)
    srv.modbus.address_base = 1 if str((await request.json()).get("base")) == "1" else 0
    save_servers(state.config.servers, state.config_dir)
    return {"base": srv.modbus.address_base}


@router.get("/values")
async def values(server_id: str, ids: str = "", state: RuntimeState = Depends(get_state)):
    """Current values of all blocks, or of those named in ids (comma separated):
    blocks can have their own read rate."""
    srv = _server(state, server_id)
    if srv is None:
        return JSONResponse({"error": "Server not found"}, status_code=404)
    mgr = _manager(state)
    status = state.server_status.get(srv.id)
    only = {i for i in ids.split(",") if i}
    return {"connected": bool(status and status.connected),
            "segments": {seg.id: await read_segment(mgr, srv, seg) for seg in srv.modbus.view_segments
                         if not only or seg.id in only}}


@router.post("")
async def save(server_id: str, request: Request, state: RuntimeState = Depends(get_state)):
    """Add a block, or change the one named by "id". Answers with the block
    and its values read right away."""
    srv = _server(state, server_id)
    if srv is None:
        return JSONResponse({"error": "Server not found"}, status_code=404)
    data = await request.json()
    segs = srv.modbus.view_segments
    old = next((s for s in segs if s.id == data.get("id")), None)
    if old is None and len(segs) >= MAX_SEGMENTS:
        return JSONResponse({"error": f"At most {MAX_SEGMENTS} blocks"}, status_code=400)
    seg = old.model_copy(deep=True) if old else ModbusViewSegment()
    try:
        _fill(seg, data)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if old:
        segs[segs.index(old)] = seg
    else:
        segs.append(seg)
    save_servers(state.config.servers, state.config_dir)
    return {"segment": _dump(seg), "data": await read_segment(_manager(state), srv, seg)}


@router.post("/{seg_id}/format")
async def set_format(server_id: str, seg_id: str, request: Request, state: RuntimeState = Depends(get_state)):
    """Format of one register of a block; "" = the block's default again."""
    srv = _server(state, server_id)
    seg = next((s for s in srv.modbus.view_segments if s.id == seg_id), None) if srv else None
    if seg is None:
        return JSONResponse({"error": "Block not found"}, status_code=404)
    data = await request.json()
    try:
        address = _number(data.get("address"), "address", seg.start, seg.start + seg.count - 1)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    fmt = str(data.get("format") or "")
    if fmt and fmt not in FORMATS:
        return JSONResponse({"error": "format: unknown"}, status_code=400)
    if fmt and fmt != seg.format:
        seg.formats[str(address)] = fmt
    else:
        seg.formats.pop(str(address), None)
    save_servers(state.config.servers, state.config_dir)
    return {"formats": seg.formats}


WRITABLE = ("holding", "coil")


def parse_write(text, area: str, fmt: str, order: str) -> list:
    """What the user typed for one register → the words (or the coil) to write.
    The format of the register says how to read the text; 0x… and 0b… always work."""
    t = str(text if text is not None else "").strip().lower().replace(" ", "").replace("_", "")
    if t == "":
        raise ValueError("value: empty")
    if area == "coil":
        if t in ("1", "true", "on"):
            return [True]
        if t in ("0", "false", "off"):
            return [False]
        raise ValueError("value: 0 or 1")
    try:
        if fmt == "float" and not t.startswith(("0x", "0b")):
            v = float(t.replace(",", "."))
            if not math.isfinite(v):
                raise ValueError
            return encode(v, "float32", order)
        if t.startswith("0x"):
            n = int(t, 16)
        elif t.startswith("0b"):
            n = int(t[2:], 2)
        elif fmt == "hex":
            n = int(t.removesuffix("h"), 16)
        elif fmt == "bin":
            n = int(t, 2)
        else:
            n = int(t)
    except (ValueError, OverflowError):
        raise ValueError(f"value: not a number in this format ({text})") from None
    if not -32768 <= n <= 65535:
        raise ValueError("value: -32768 … 65535")
    return [n & 0xFFFF]


@router.post("/{seg_id}/write")
async def write(server_id: str, seg_id: str, request: Request, state: RuntimeState = Depends(get_state)):
    """Write one register (float: two) or one coil of a block to the device.
    Answers with the words written and the block read again."""
    srv = _server(state, server_id)
    seg = next((s for s in srv.modbus.view_segments if s.id == seg_id), None) if srv else None
    if seg is None:
        return JSONResponse({"error": "Block not found"}, status_code=404)
    if not srv.enabled:
        return JSONResponse({"error": "The server is disabled: enable it to write"}, status_code=409)
    if seg.area not in WRITABLE:
        return JSONResponse({"error": "Only holding registers (0x03) and coils (0x01) can be written"}, status_code=400)
    # Only the page's own script sends JSON: a form on a foreign website cannot
    # (the browser would have to ask first, and the app does not allow it)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"error": "Not JSON"}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "Not JSON"}, status_code=400)
    try:
        address = _number(data.get("address"), "address", seg.start, seg.start + seg.count - 1)
        fmt = seg.formats.get(str(address), seg.format)
        words = parse_write(data.get("value"), seg.area, fmt, srv.modbus.order)
        if address + len(words) > 65536:
            raise ValueError("address: the value needs the next register too")
        if address + len(words) > seg.start + seg.count:
            raise ValueError(f"address: the value needs {len(words)} registers, the block ends at "
                             f"{seg.start + seg.count - 1}. Make the block longer to write it")
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    mgr = _manager(state)
    unit = srv.modbus.unit_id if seg.unit_id is None else seg.unit_id
    try:
        await mgr.write_raw(srv, unit, seg.area, address, words)
        logger.warning("Register view: wrote %s to %s %d (unit %d) of '%s' from %s", [int(w) for w in words],
                       seg.area, address, unit, srv.display_name, request.client.host if request.client else "?")
    except Exception as exc:
        logger.warning("Register view: write to %s %d of '%s' failed: %s", seg.area, address, srv.display_name, exc)
        return JSONResponse({"error": f"Write failed: {str(exc) or type(exc).__name__}"}, status_code=502)
    return {"written": [int(w) for w in words], "address": address, "data": await read_segment(mgr, srv, seg)}


@router.post("/{seg_id}/delete")
async def delete(server_id: str, seg_id: str, state: RuntimeState = Depends(get_state)):
    srv = _server(state, server_id)
    if srv is None:
        return JSONResponse({"error": "Server not found"}, status_code=404)
    srv.modbus.view_segments = [s for s in srv.modbus.view_segments if s.id != seg_id]
    save_servers(state.config.servers, state.config_dir)
    return {"ok": True}
