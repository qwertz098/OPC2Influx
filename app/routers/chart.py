"""
Live Chart — browse OPC UA nodes and chart their values in real-time.
History — the same chart over values recorded in InfluxDB.
"""
from __future__ import annotations

import logging
import asyncio
import csv
import io
import math
import re
import time
from datetime import datetime, timezone
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

from app.config import (
    SavedChartConfig, UnresolvedEnvVarError, apply_name_strips, resolve_env, resolve_env_strict,
    save_saved_charts,
)
from app.dependencies import get_state
from app.influxdb.flux import field_filter, flux_str
from app.opcua.browser import BrowseError, browse_error_row, get_children
from app.sqlite.export import EXCEL_FORMATS, FORMATS, _format_value
from app.state import RuntimeState

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/chart")
templates = Jinja2Templates(directory="templates")


def _chart_page(request: Request, state: RuntimeState, history: bool):
    template = "history.html" if history else "chart.html"
    strip_prefixes = {s.id: s.name_strip_prefixes for s in state.config.servers.servers}
    server_names = {s.id: s.display_name for s in state.config.servers.servers}
    subscriptions = sorted(
        # without the leftovers of a removed server (Subscriptions > Check for stale deletes them)
        (s for s in state.config.subscriptions.subscriptions if s.server_id in server_names),
        key=lambda s: (server_names.get(s.server_id, ""), s.display_name or s.node_id),
    )
    stripped_measurements = {
        s.id: apply_name_strips(s.influxdb.measurement, strip_prefixes.get(s.server_id, []))
        for s in subscriptions
    }
    return templates.TemplateResponse(request, template, {
        "request": request,
        "servers": state.config.servers.servers,
        "server_status": state.server_status,
        "strip_prefixes": strip_prefixes,
        "subscriptions": subscriptions,
        "server_names": server_names,
        "stripped_measurements": stripped_measurements,
        "history": history,
        "influx_targets": _influx_targets(state) if history else [],
    })


@router.get("", response_class=HTMLResponse)
async def chart_page(request: Request, state: RuntimeState = Depends(get_state)):
    return _chart_page(request, state, history=False)


@router.get("/history", response_class=HTMLResponse)
async def history_page(request: Request, state: RuntimeState = Depends(get_state)):
    return _chart_page(request, state, history=True)


# Upper bound on points per signal and request; the browser chart stays fluid
_HISTORY_MAX_POINTS = 5000


_flux_str = flux_str


# What the line of a History chart shows per window (the min/max band stays)
HISTORY_AGGS = ("mean", "median", "last")


def history_flux(bucket: str, measurement: str, field: str, type_suffix: bool,
                 start: datetime, stop: datetime, every_s: int, agg: str = "mean") -> str:
    """Flux query: one signal's mean (or median / last value, see agg), min and
    max per every_s window in [start, stop). The line's column is called "mean"
    whichever of the three it holds.

    With type_suffix the field was written as e.g. value_float / value_bool, so
    any of the suffixes is accepted. Booleans become 0/1 via toFloat(). All
    series of the measurement (different tag sets) are merged into one line.
    Result rows carry the columns _time, mean, min and max.
    """
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    window = f'every: {every_s}s, createEmpty: false, timeSrc: "_start"'
    return (
        f"data = from(bucket: {_flux_str(bucket)})\n"
        f"  |> range(start: {start.strftime(fmt)}, stop: {stop.strftime(fmt)})\n"
        f"  |> filter(fn: (r) => r._measurement == {_flux_str(measurement)} and {field_filter(field, type_suffix)})\n"
        f"  |> toFloat()\n"
        f"  |> group()\n"
        f'  |> sort(columns: ["_time"])\n'
        f"union(tables: [\n"
        f'  data |> aggregateWindow({window}, fn: {agg}) |> set(key: "agg", value: "mean"),\n'
        f'  data |> aggregateWindow({window}, fn: min) |> set(key: "agg", value: "min"),\n'
        f'  data |> aggregateWindow({window}, fn: max) |> set(key: "agg", value: "max"),\n'
        f"])\n"
        f'  |> keep(columns: ["_time", "_value", "agg"])\n'
        f"  |> group()\n"
        f'  |> pivot(rowKey: ["_time"], columnKey: ["agg"], valueColumn: "_value")\n'
        f'  |> sort(columns: ["_time"])\n'
    )


def history_flux_fast(bucket: str, measurement: str, field: str, type_suffix: bool,
                      start: datetime, stop: datetime, every_s: int, agg: str = "mean",
                      rich: bool = False) -> str:
    """Flux query for number signals: sum, count, min and max per window and series
    (agg "last": last, min and max). There is none for the median: it needs the
    raw points, use history_flux().

    The windows are aggregated directly on the stored series (from |> range |>
    filter |> aggregateWindow), which InfluxDB answers from its storage engine
    without loading the raw points into memory. history_flux() converts every
    raw point first (for booleans), which for weeks of data costs gigabytes and
    minutes. Rows carry _time, _value and agg; series with different tag sets
    come back separately and are merged by merge_windows().
    Fails on boolean fields (no sum / min / max for them): use history_flux() then.

    rich: the bucket is a downsampled copy whose task may also keep each window's
    mean, minimum and maximum as fields <field>_mean / _min / _max. They are
    read along as rsum / rcount (of the means), rmin and rmax; merge_windows()
    prefers them wherever they exist.
    """
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    window = f'every: {every_s}s, createEmpty: false, timeSrc: "_start"'
    # Plain comparisons instead of field_filter()'s regular expression: InfluxDB
    # can then pick the series from its index and aggregate in the storage engine
    names = [field] + ([f"{field}_float", f"{field}_integer", f"{field}_bool"] if type_suffix else [])
    fields = " or ".join(f"r._field == {_flux_str(n)}" for n in names)
    parts = ",\n".join(
        f'  src() |> aggregateWindow({window}, fn: {fn}) |> toFloat() |> set(key: "agg", value: "{fn}")'
        for fn in (("last", "min", "max") if agg == "last" else ("sum", "count", "min", "max")))
    if rich:
        numbers = [field] + ([f"{field}_float", f"{field}_integer"] if type_suffix else [])
        kept = [("_min", "min", "rmin"), ("_max", "max", "rmax")]
        if agg != "last":
            kept += [("_mean", "sum", "rsum"), ("_mean", "count", "rcount")]
        for suffix, fn, label in kept:
            which = " or ".join(f"r._field == {_flux_str(n + suffix)}" for n in numbers)
            parts += (
                f',\n  from(bucket: {_flux_str(bucket)})'
                f' |> range(start: {start.strftime(fmt)}, stop: {stop.strftime(fmt)})'
                f' |> filter(fn: (r) => r._measurement == {_flux_str(measurement)} and ({which}))'
                f' |> aggregateWindow({window}, fn: {fn}) |> toFloat() |> set(key: "agg", value: "{label}")')
    return (
        # A function, called once per aggregate: every aggregate then has its own
        # read. With one shared read the windows are not aggregated in the storage
        # engine (InfluxDB only does that for a read with a single consumer) and
        # all raw points are loaded after all
        f"src = () => from(bucket: {_flux_str(bucket)})\n"
        f"  |> range(start: {start.strftime(fmt)}, stop: {stop.strftime(fmt)})\n"
        f"  |> filter(fn: (r) => r._measurement == {_flux_str(measurement)} and ({fields}))\n"
        f"union(tables: [\n{parts},\n])\n"
        f'  |> keep(columns: ["_time", "_value", "agg"])\n'
    )


def merge_windows(rows) -> list[list]:
    """(time_ms, agg, value) rows of history_flux_fast → [[t_ms, mean, min, max]], by time.

    Several series of one signal (tag sets, type suffixes) are combined per
    window: sums and counts add up, so the mean is weighted by the number of
    points, as if all points were in one series. With "last" rows instead of
    sum and count, the line is the last value (of the last series returned).

    Rows rsum / rcount / rmin / rmax come from the fields a downsampling task
    kept (each window's mean, minimum, maximum). Where a window has them they
    win: the band is the real minimum and maximum, the mean the mean of the
    kept means. Windows without them (older data) use the plain values, so a
    range across the change has no gap.
    """
    acc: dict[int, list] = {}          # t → [sum, count, min, max, rsum, rcount, rmin, rmax]
    for t, agg, value in rows:
        if value is None:
            continue
        a = acc.setdefault(t, [0.0, 0.0, None, None, 0.0, 0.0, None, None])
        if agg == "sum":
            a[0] += value
        elif agg == "count":
            a[1] += value
        elif agg == "last":
            a[0], a[1] = value, 1.0
        elif agg == "min":
            a[2] = value if a[2] is None else min(a[2], value)
        elif agg == "max":
            a[3] = value if a[3] is None else max(a[3], value)
        elif agg == "rsum":
            a[4] += value
        elif agg == "rcount":
            a[5] += value
        elif agg == "rmin":
            a[6] = value if a[6] is None else min(a[6], value)
        elif agg == "rmax":
            a[7] = value if a[7] is None else max(a[7], value)
    out = []
    for t, a in sorted(acc.items()):
        if not (a[1] or a[5]):
            continue
        line = a[4] / a[5] if a[5] else a[0] / a[1]
        out.append([t, line, a[2] if a[6] is None else a[6], a[3] if a[7] is None else a[7]])
    return out


# (target id, measurement, field) of signals the fast query failed for (booleans):
# they go straight to the query that converts first
_slow_signals: dict[tuple[str, str, str], str] = {}      # → why (InfluxDB's message)
_LONG_RANGE_MS = 7 * 86_400_000          # above: more time for the query
_HISTORY_PARALLEL = 4          # signals queried at the same time


# (target id, bucket) → (checked at, why it may not be read or "" if it may)
_bucket_access: dict[tuple[str, str], tuple[float, str]] = {}
_BUCKET_RECHECK_SECONDS = 300


async def _bucket_denied(query_api, target, bucket: str) -> str:
    """Why a history bucket cannot be read with the target's token ("" if it can):
    InfluxDB's answer to a tiny query, remembered for a few minutes. Only a clear
    refusal counts (not authorized, forbidden, bucket not found); with anything
    else, like a timeout, the bucket is tried as usual."""
    key = (target.id, bucket)
    known = _bucket_access.get(key)
    if known and time.monotonic() - known[0] < _BUCKET_RECHECK_SECONDS:
        return known[1]
    reason = ""
    try:
        await query_api.query(f"from(bucket: {_flux_str(bucket)}) |> range(start: -1m) |> limit(n: 1)",
                              org=target.org)
    except Exception as exc:
        if getattr(exc, "status", None) not in (401, 403, 404):
            return ""
        reason = f"{exc.status} {getattr(exc, 'reason', '') or ''}".strip()
        message = getattr(exc, "message", None) or ""
        if message:
            reason += f": {str(message)[:120]}"
        logger.warning("History: bucket %s of %s is not readable (%s), reading from %s instead",
                       bucket, target.display_name, reason, target.bucket)
    _bucket_access[key] = (time.monotonic(), reason)
    return reason


def _influx_targets(state: RuntimeState) -> list:
    return sorted((t for t in state.config.influxdb.targets if t.enabled), key=lambda t: t.priority)


_EXPORT_MAX_ROWS = 200_000     # windows per CSV export


def pick_history_bucket(target, start_ms: int, every_s: int, now_ms: int) -> tuple[str, int]:
    """(bucket, its resolution in s; 0 = as written) History reads a range from.

    Candidates are the target's bucket and its history buckets (downsampled
    copies). Of those that reach back to the start of the range, the coarsest
    one that still has at least one value per chart window (every_s) is taken:
    nothing visible is lost, and InfluxDB reads far fewer values. If all are
    coarser than the window, the finest one; if none reaches back far enough,
    the one that reaches back furthest. A bucket with "since" (created later
    than the data began) only counts for ranges that start after that day.
    """
    def reach_days(b) -> float:
        """Days back the bucket has values for: its retention, or less if it is newer."""
        days = b.retention_days
        if b.since:
            try:
                first = datetime.strptime(b.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                age = max(0.001, (now_ms - first.timestamp() * 1000) / 86_400_000)
                days = min(days, age) if days else age
            except ValueError:
                pass
        return days

    cands = [(target.bucket, 0, target.history_raw_days)]
    cands += [(b.bucket, b.resolution_seconds, reach_days(b)) for b in target.history_buckets]
    age_days = (now_ms - start_ms) / 86_400_000
    reach = [c for c in cands if not c[2] or c[2] >= age_days]
    if not reach:
        reach = [max(cands, key=lambda c: c[2])]
    fine = [c for c in reach if c[1] <= every_s]
    name, resolution, _ = max(fine, key=lambda c: c[1]) if fine else min(reach, key=lambda c: c[1])
    return name, resolution


@router.post("/history/data")
async def history_data(request: Request, state: RuntimeState = Depends(get_state)):
    payload, status = await _history_query(state, await request.json())
    return JSONResponse(payload, status_code=status)


async def _history_query(state: RuntimeState, body: dict, export: bool = False) -> tuple[dict, int]:
    """Recorded values of the requested signals between ``from`` and ``to`` (epoch ms).

    Body: {"signals": [{server_id, node_id}], "from": ms, "to": ms, "points": n,
    "target_id": optional InfluxDB target, "agg": "mean" (default), "median" or
    "last": what the line shows per window}. Each signal is looked up as a
    subscription and read from InfluxDB under the measurement/field it is
    written with, reduced to at most ``points`` windows of
    ``[t_ms, mean, min, max]``. Signals without data come back with
    ``"points": []`` and ``"missing": true``.

    For the CSV export (export=True) the body may carry "every" (window length
    in seconds) instead of "points"; the result has each signal's "label" too.
    Returns (payload, HTTP status).
    """
    try:
        start_ms, end_ms = int(body["from"]), int(body["to"])
        max_points = max(10, min(int(body.get("points", 2000)), _HISTORY_MAX_POINTS))
        every = int(body.get("every") or 0) if export else 0
    except (KeyError, TypeError, ValueError):
        return {"error": "from/to required"}, 400
    if end_ms <= start_ms:
        return {"error": "empty range"}, 400
    agg = body.get("agg") or "mean"
    if agg not in HISTORY_AGGS:
        return {"error": "agg must be mean, median or last"}, 400

    targets = _influx_targets(state)
    target = next((t for t in targets if t.id == body.get("target_id")), targets[0] if targets else None)
    if target is None:
        return {"error": "No InfluxDB target configured"}, 400

    start = datetime.fromtimestamp(start_ms / 1000, timezone.utc)
    stop = datetime.fromtimestamp(end_ms / 1000, timezone.utc)
    every_s = max(1, math.ceil((end_ms - start_ms) / 1000 / max_points))
    if every > 0:
        every_s = every
        if (end_ms - start_ms) / 1000 / every_s > _EXPORT_MAX_ROWS:
            return {"error": f"More than {_EXPORT_MAX_ROWS} rows: choose a larger interval or a shorter range"}, 400
    bucket, bucket_res = pick_history_bucket(
        target, start_ms, every_s, int(datetime.now(timezone.utc).timestamp() * 1000))
    wanted_every_s = every_s
    every_s = max(every_s, bucket_res)       # no finer than what the bucket holds
    fallback = None                          # set when the history bucket may not be read
    strips = {s.id: s.name_strip_prefixes for s in state.config.servers.servers}
    subs = {(s.server_id, s.node_id): s for s in state.config.subscriptions.subscriptions}

    try:
        token = resolve_env_strict(target.token)
    except UnresolvedEnvVarError:
        token = resolve_env(target.token)

    errors: list[str] = []
    slow_why: list[str] = []          # signals that needed the query over the raw points
    limit = asyncio.Semaphore(_HISTORY_PARALLEL)

    async with InfluxDBClientAsync(url=target.url, token=token, org=target.org,
                                   timeout=120_000 if export or end_ms - start_ms > _LONG_RANGE_MS
                                   else 30_000) as client:
        query_api = client.query_api()

        if bucket != target.bucket:
            denied = await _bucket_denied(query_api, target, bucket)
            if denied:
                # The token may not read the downsampled bucket (or it is gone):
                # the main bucket has the values too, only slower for long ranges
                fallback = {"bucket": bucket, "reason": denied}
                bucket, bucket_res, every_s = target.bucket, 0, wanted_every_s

        async def fast(measurement: str, field: str) -> list[list]:
            flux = history_flux_fast(bucket, measurement, field, target.type_suffix, start, stop, every_s, agg,
                                     rich=bucket_res > 0)
            rows = []
            for table in await query_api.query(flux, org=target.org):
                for rec in table.records:
                    rows.append((int(rec.get_time().timestamp() * 1000), rec.values.get("agg"), rec.get_value()))
            return merge_windows(rows)

        async def slow(measurement: str, field: str) -> list[list]:
            flux = history_flux(bucket, measurement, field, target.type_suffix, start, stop, every_s, agg)
            points = []
            for table in await query_api.query(flux, org=target.org):
                for rec in table.records:
                    v = rec.values
                    if v.get("mean") is not None:
                        points.append([int(rec.get_time().timestamp() * 1000), v["mean"], v.get("min"), v.get("max")])
            return points

        async def one(item: dict) -> dict:
            server_id, node_id = item.get("server_id", ""), item.get("node_id", "")
            sub = subs.get((server_id, node_id))
            points: list[list] = []
            label = (sub.display_name or sub.influxdb.measurement) if sub is not None else node_id
            if sub is not None:
                measurement = apply_name_strips(sub.influxdb.measurement, strips.get(server_id, []))
                field = sub.influxdb.field_name
                key = (f"{target.id}/{bucket}", measurement, field)
                async with limit:
                    try:
                        # The median needs the raw points: no fast query for it
                        if agg == "median" or key in _slow_signals:
                            points = await slow(measurement, field)
                        else:
                            try:
                                points = await fast(measurement, field)
                            except (asyncio.TimeoutError, OSError):
                                raise                      # InfluxDB not reachable: no second try
                            except Exception as exc:
                                # Booleans have no sum / min / max: convert first, then aggregate
                                logger.info("History: fast query not usable for %s (%s), using the "
                                            "converting query", measurement, str(exc)[:120])
                                points = await slow(measurement, field)
                                _slow_signals[key] = str(exc)[:200] or type(exc).__name__
                    except Exception as exc:
                        errors.append(str(exc)[:200] or type(exc).__name__)
                        logger.warning("History query failed for %s: %s", measurement, exc)
            result = {"server_id": server_id, "node_id": node_id, "points": points, "missing": not points}
            if sub is not None and agg != "median" and key in _slow_signals:
                slow_why.append(_slow_signals[key])
            if export:
                result["label"] = label
            return result

        # Signals side by side (a few at a time) instead of one after the other
        results = await asyncio.gather(*(one(item) for item in body.get("signals", [])))
    return {"bucket_seconds": every_s, "target": target.display_name, "agg": agg,
            "bucket": bucket, "bucket_resolution": bucket_res, "fallback": fallback,
            "slow": {"count": len(slow_why), "reason": slow_why[0]} if slow_why else None,
            "error": errors[0] if errors else None, "signals": list(results)}, 200


def history_csv(signals: list[dict], agg: str, fmt: str, tz, tz_name: str) -> str:
    """CSV of the signals' lines: one row per time window (its start), one
    column per signal, empty where a signal has no value in the window.
    fmt as in the other exports: standard, excel_de or excel_dot."""
    excel = fmt in EXCEL_FORMATS
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";" if excel else ",")
    w.writerow([f"Time ({tz_name})", "Time (UTC)"] + [f"{s['label']} ({agg})" for s in signals])
    columns = [{p[0]: p[1] for p in s["points"]} for s in signals]
    for t in sorted(set().union(*columns)) if columns else []:
        ts = datetime.fromtimestamp(t / 1000, timezone.utc)
        w.writerow([ts.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S"), ts.strftime("%Y-%m-%d %H:%M:%S")]
                   + [_format_value(c.get(t), fmt == "excel_de") for c in columns])
    return "\ufeff" + buf.getvalue() if excel else buf.getvalue()


@router.post("/history/export.csv")
async def history_export(request: Request, state: RuntimeState = Depends(get_state)):
    """The History chart's data as CSV, read from InfluxDB. Body as for
    /history/data, plus "every" (seconds per row; without it as coarse as the
    chart), "format" (standard / excel_de / excel_dot) and "tz" (IANA name for
    the local time column). Errors come back as JSON {"error": …}."""
    body = await request.json()
    payload, status = await _history_query(state, body, export=True)
    if status != 200:
        return JSONResponse(payload, status_code=status)
    if payload["error"] and all(s["missing"] for s in payload["signals"]):
        return JSONResponse({"error": payload["error"]}, status_code=502)
    if not any(s["points"] for s in payload["signals"]):
        return JSONResponse({"error": "No data in this range"}, status_code=404)
    zone, zone_name = timezone.utc, "UTC"
    tz = str(body.get("tz") or "")
    if tz and tz != "UTC":
        try:
            from zoneinfo import ZoneInfo
            zone, zone_name = ZoneInfo(tz), tz
        except Exception:
            pass
    fmt = body.get("format") if body.get("format") in FORMATS else "standard"
    text = history_csv(payload["signals"], payload["agg"], fmt, zone, zone_name)
    return Response(text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="history.csv"'})


@router.get("/live-values")
async def live_values(state: RuntimeState = Depends(get_state)):
    """Latest polled value per subscription id, for the signal lists of Chart and
    History. Only subscriptions with a current value appear."""
    engine = state.polling_engine
    values = {}
    for sub_id, v in (engine.live_values() if engine else {}).items():
        if isinstance(v, float) and not math.isfinite(v):
            continue                              # NaN / infinity are not JSON
        values[sub_id] = v if isinstance(v, (bool, int, float, str)) else str(v)
    return JSONResponse({"values": values})


@router.get("/nodes/{server_id}", response_class=HTMLResponse)
@router.get("/nodes/{server_id}/{node_id:path}", response_class=HTMLResponse)
async def chart_browse_nodes(
    request: Request,
    server_id: str,
    node_id: str | None = None,
    parent_path: str = Query(default=""),
    state: RuntimeState = Depends(get_state),
):
    if node_id:
        node_id = unquote(node_id)
    mgr = state.opcua_manager
    if mgr is None:
        return HTMLResponse('<li class="text-muted p-2">OPC UA manager not initialized</li>')
    try:
        nodes = await get_children(mgr, server_id, node_id, parent_path=parent_path)
    except BrowseError as exc:
        return HTMLResponse(browse_error_row(exc))
    return templates.TemplateResponse(request, "partials/chart_node_row.html", {
        "request": request,
        "nodes": nodes,
        "server_id": server_id,
    })


@router.get("/configs")
async def list_chart_configs(state: RuntimeState = Depends(get_state)):
    configs = state.config.saved_charts.configs
    return JSONResponse([{"id": c.id, "name": c.name} for c in configs])


def _opt_float(v) -> float | None:
    """A finite number, or None for empty / invalid input (= automatic)."""
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


@router.post("/configs")
async def save_chart_config(request: Request, state: RuntimeState = Depends(get_state)):
    body = await request.json()
    now = datetime.now(timezone.utc).isoformat()
    cfg = SavedChartConfig(
        name=body.get("name", "Unnamed"),
        signals=body.get("signals", []),
        interval_ms=body.get("interval_ms", 1000),
        max_time_seconds=body.get("max_time_seconds", 3600),
        log_time_mode=bool(body.get("log_time_mode", False)),
        auto_scale_mode=bool(body.get("auto_scale_mode", False)),
        auto_scale_right=bool(body.get("auto_scale_right", False)),
        y_min=_opt_float(body.get("y_min")),
        y_max=_opt_float(body.get("y_max")),
        y2_min=_opt_float(body.get("y2_min")),
        y2_max=_opt_float(body.get("y2_max")),
        shaded=bool(body.get("shaded", False)),
        multipliers=body.get("multipliers", {}),
        history_range_seconds=int(body.get("history_range_seconds") or 0),
        created_at=now,
    )
    state.config.saved_charts.configs.append(cfg)
    save_saved_charts(state.config.saved_charts, state.config_dir)
    return JSONResponse({"id": cfg.id, "name": cfg.name})


@router.get("/configs/{config_id}")
async def get_chart_config(config_id: str, state: RuntimeState = Depends(get_state)):
    cfg = next((c for c in state.config.saved_charts.configs if c.id == config_id), None)
    if cfg is None:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return JSONResponse(cfg.model_dump())


@router.post("/configs/{config_id}/delete")
async def delete_chart_config(config_id: str, state: RuntimeState = Depends(get_state)):
    state.config.saved_charts.configs = [
        c for c in state.config.saved_charts.configs if c.id != config_id
    ]
    save_saved_charts(state.config.saved_charts, state.config_dir)
    return JSONResponse({"ok": True})


EMBED_SCHEMES = ("dark", "light", "medium", "solarized-light", "solarized-dark", "system")
EMBED_LOOKS = ("studio", "mono", "contrast")


def parse_embed_spec(spec: str) -> dict:
    """Appearance of an embedded view from its URL spec, e.g. "light+contrast+shaded".

    Parameters are joined by "+", in any order and case; unknown ones are
    ignored. Defaults: scheme "dark", look "studio", not shaded.
    """
    result = {"scheme": "dark", "look": "studio", "shaded": False}
    for token in (spec or "").lower().replace(" ", "+").split("+"):
        if token in EMBED_SCHEMES:
            result["scheme"] = token
        elif token in EMBED_LOOKS:
            result["look"] = token
        elif token == "shaded":
            result["shaded"] = True
    return result


@router.get("/embed/{config_id}", response_class=HTMLResponse)
@router.get("/embed/{config_id}/{spec}", response_class=HTMLResponse)
async def chart_embed(config_id: str, request: Request,
                      state: RuntimeState = Depends(get_state),
                      spec: str = ""):
    cfg = next((c for c in state.config.saved_charts.configs if c.id == config_id), None)
    if cfg is None:
        return HTMLResponse("Chart view not found", status_code=404)
    strip_prefixes = {s.id: s.name_strip_prefixes for s in state.config.servers.servers}
    return templates.TemplateResponse(request, "chart_embed.html", {
        "request": request,
        "cfg": cfg,
        "appearance": parse_embed_spec(spec),
        "strip_prefixes": strip_prefixes,
    })


@router.post("/read")
async def read_nodes(request: Request, state: RuntimeState = Depends(get_state)):
    """Read current OPC UA values for a list of {server_id, node_id} pairs.

    Uses the polling-engine's last-known-value cache first to avoid extra
    OPC UA round-trips. Falls back to a live read only when the cache has
    no entry (e.g. node added to chart but not yet polled).
    """
    body = await request.json()
    mgr = state.opcua_manager

    # Build (server_id, node_id) → last_value map from the polling-engine cache
    cached: dict[tuple[str, str], float] = {}
    wanted = {(item.get("server_id", ""), item.get("node_id", "")) for item in body}
    engine = state.polling_engine
    if engine is not None:
        lv = engine.live_values()  # {sub.id: raw_value}
        for sub in state.config.subscriptions.subscriptions:
            key = (sub.server_id, sub.node_id)
            if key in wanted and key not in cached and sub.id in lv:
                raw = lv[sub.id]
                try:
                    number = float(int(raw) if isinstance(raw, bool) else raw)
                    if math.isfinite(number):          # NaN (sensor fault) is not JSON: skip it
                        cached[key] = number
                except (TypeError, ValueError):
                    pass

    # Group cache misses per server and read each group in one OPC UA call.
    misses_by_server: dict[str, list[str]] = {}
    for item in body:
        key = (item.get("server_id", ""), item.get("node_id", ""))
        if key not in cached:
            misses_by_server.setdefault(key[0], []).append(key[1])

    live: dict[tuple[str, str], float] = {}
    for server_id, node_ids in misses_by_server.items():
        try:
            raws = await asyncio.wait_for(
                mgr.read_node_values(server_id, node_ids), timeout=2.0
            )
            for node_id, raw in zip(node_ids, raws):
                try:
                    number = float(int(raw) if isinstance(raw, bool) else raw)
                    if math.isfinite(number):
                        live[(server_id, node_id)] = number
                except (TypeError, ValueError):
                    pass
        except Exception as exc:
            logger.debug("chart batch read %s (%d nodes): %s", server_id, len(node_ids), exc)

    results = []
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for item in body:
        server_id = item.get("server_id", "")
        node_id   = item.get("node_id", "")
        key = (server_id, node_id)
        value = cached.get(key, live.get(key))
        results.append({"server_id": server_id, "node_id": node_id, "v": value, "t": now_ms})
    return JSONResponse(results)
