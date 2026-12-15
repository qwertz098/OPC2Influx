from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import (
    BatchConfig, InfluxTargetConfig, history_buckets_text, parse_history_buckets, resolve_env_strict,
    save_influxdb, set_field_fix, AUTO_CONVERT_ENV, auto_convert_env,
)
from app.dependencies import get_state
from app.influxdb.bucket_admin import (
    detect_history_buckets_of, get_bucket_retention, init_history_buckets, set_bucket_retention,
)
from app.state import RuntimeState

router = APIRouter(prefix="/config/influxdb")
templates = Jinja2Templates(directory="templates")


@router.get("", response_class=HTMLResponse)
async def list_targets(request: Request, state: RuntimeState = Depends(get_state)):
    return templates.TemplateResponse(request, "config/influxdb.html", {
        "request": request,
        "targets": state.config.influxdb.targets,
        "influx_status": state.influx_status,
    })


@router.post("")
async def add_target(request: Request, state: RuntimeState = Depends(get_state)):
    form = await request.form()
    token_source = form.get("token_source", "direct")
    if token_source == "env":
        env_var = form.get("token_env_var", "").strip()
        token = f"${{{env_var}}}" if env_var else ""
    else:
        token = form.get("token", "")
    target = InfluxTargetConfig(
        display_name=form.get("display_name", "InfluxDB"),
        url=form.get("url", "http://localhost:8086"),
        token=token,
        org=form.get("org", "myorg"),
        bucket=form.get("bucket", "opcua"),
        mode=form.get("mode", "always"),
        priority=int(form.get("priority", "1")),
        enabled=True,
        type_suffix=form.get("type_suffix") == "1",
        batch=BatchConfig(
            size=max(1, int(form.get("batch_size", "500"))),
            flush_interval_ms=max(50, int(form.get("flush_interval_ms", "1000"))),
            max_retries=max(0, int(form.get("max_retries", "3"))),
        ),
    )
    state.config.influxdb.targets.append(target)
    save_influxdb(state.config.influxdb, state.config_dir)
    if state.influx_pool:
        await state.influx_pool.reconcile()
    return RedirectResponse("/config/influxdb", status_code=303)


@router.post("/{target_id}/delete")
async def delete_target(target_id: str, state: RuntimeState = Depends(get_state)):
    state.config.influxdb.targets = [t for t in state.config.influxdb.targets if t.id != target_id]
    save_influxdb(state.config.influxdb, state.config_dir)
    if state.influx_pool:
        await state.influx_pool.reconcile()
    return RedirectResponse("/config/influxdb", status_code=303)


@router.get("/{target_id}/edit", response_class=HTMLResponse)
async def edit_target_form(
    request: Request, target_id: str, state: RuntimeState = Depends(get_state)
):
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return HTMLResponse('<span class="badge badge-error">Not found</span>')
    return templates.TemplateResponse(request, "partials/influxdb_edit_form.html", {
        "request": request, "t": target,
        "history_buckets_text": history_buckets_text(target.history_buckets),
        "auto_convert_env": auto_convert_env(), "auto_convert_env_name": AUTO_CONVERT_ENV,
    })


@router.get("/{target_id}/history-buckets/detect")
async def detect_history_buckets_route(target_id: str, state: RuntimeState = Depends(get_state)):
    """Proposal for the History fields of the edit form, read from InfluxDB's
    buckets and tasks. Nothing is saved."""
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return JSONResponse({"error": "Target not found"}, status_code=404)
    try:
        raw_days, buckets, seen = await detect_history_buckets_of(target)
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:300] or type(exc).__name__}, status_code=502)
    return JSONResponse({"raw_days": raw_days, "text": history_buckets_text(buckets), "count": len(buckets),
                         "seen": seen})


@router.post("/{target_id}/history-buckets/init")
async def init_history_buckets_route(target_id: str, request: Request, state: RuntimeState = Depends(get_state)):
    """Creates the buckets of the form's History field and their downsampling
    tasks in InfluxDB where they are missing, and saves the History fields.
    Body: {"history_buckets": text, "history_raw_days": number}."""
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return JSONResponse({"error": "Target not found"}, status_code=404)
    body = await request.json()
    try:
        buckets = parse_history_buckets(str(body.get("history_buckets") or ""))
        raw_days = max(0.0, float(body.get("history_raw_days") or 0))
    except (TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not buckets:
        return JSONResponse({"error": "Enter at least one bucket (name, resolution, retention)"}, status_code=400)
    try:
        report = await init_history_buckets(target, buckets)
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:300] or type(exc).__name__}, status_code=502)
    target.history_buckets, target.history_raw_days = buckets, raw_days
    save_influxdb(state.config.influxdb, state.config_dir)
    return JSONResponse({"ok": True, "report": report, "text": history_buckets_text(buckets)})


@router.post("/{target_id}/update")
async def update_target(
    request: Request, target_id: str, state: RuntimeState = Depends(get_state)
):
    form = await request.form()
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return RedirectResponse("/config/influxdb", status_code=303)
    try:                                    # checked first: nothing is changed on an error
        buckets = parse_history_buckets(str(form.get("history_buckets", "")))
        raw_days = float(form.get("history_raw_days") or 0)
    except ValueError as exc:
        return PlainTextResponse(f"History buckets: {exc}. Go back and correct the entry.", status_code=400)

    target.display_name = form.get("display_name", target.display_name)
    target.url = form.get("url", target.url)
    token_source = form.get("token_source", "direct")
    if token_source == "env":
        env_var = form.get("token_env_var", "").strip()
        if env_var:
            target.token = f"${{{env_var}}}"
    else:
        token = form.get("token", "")
        if token:  # only update token if a new one was entered
            target.token = token
    target.org = form.get("org", target.org)
    target.bucket = form.get("bucket", target.bucket)
    mode = form.get("mode", target.mode)
    if mode in ("always", "failover"):      # assignment is not validated by pydantic
        target.mode = mode
    target.priority = int(form.get("priority", target.priority))
    target.type_suffix = form.get("type_suffix") == "1"
    if auto_convert_env() is None:          # set by the environment: the form shows it read-only
        target.auto_convert_conflicts = form.get("auto_convert_conflicts") == "1"
    target.history_buckets, target.history_raw_days = buckets, max(0.0, raw_days)
    target.batch.size = max(1, int(form.get("batch_size", target.batch.size)))
    target.batch.flush_interval_ms = max(50, int(form.get("flush_interval_ms", target.batch.flush_interval_ms)))
    target.batch.max_retries = max(0, int(form.get("max_retries", target.batch.max_retries)))

    save_influxdb(state.config.influxdb, state.config_dir)
    if state.influx_pool:
        await state.influx_pool.reconcile()
    return RedirectResponse("/config/influxdb", status_code=303)


@router.post("/{target_id}/toggle")
async def toggle_target(target_id: str, state: RuntimeState = Depends(get_state)):
    for t in state.config.influxdb.targets:
        if t.id == target_id:
            t.enabled = not t.enabled
            break
    save_influxdb(state.config.influxdb, state.config_dir)
    if state.influx_pool:
        await state.influx_pool.reconcile()
    return RedirectResponse("/config/influxdb", status_code=303)


@router.get("/{target_id}/test", response_class=HTMLResponse)
async def test_target(
    request: Request,
    target_id: str,
    state: RuntimeState = Depends(get_state),
):
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return HTMLResponse('<span class="badge badge-error">Target not found</span>')

    import time
    from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
    t0 = time.monotonic()
    try:
        async with InfluxDBClientAsync(url=target.url, token=resolve_env_strict(target.token), org=target.org) as client:
            ready = await client.ping()
        latency_ms = int((time.monotonic() - t0) * 1000)
        result = "ok" if ready else "error"
        msg = f"Ping OK ({latency_ms} ms)" if ready else "Ping returned false"
    except Exception as exc:
        result = "error"
        msg = str(exc)

    return templates.TemplateResponse(request, "partials/test_result.html", {
        "request": request,
        "result": result,
        "message": msg,
    })


@router.get("/{target_id}/retention", response_class=HTMLResponse)
async def retention_form(
    request: Request, target_id: str, state: RuntimeState = Depends(get_state)
):
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return HTMLResponse('<span class="badge badge-error">Not found</span>')
    error = None
    current = {"every_seconds": 0, "shard_group_duration_seconds": None}
    try:
        current = await get_bucket_retention(target)
    except Exception as exc:
        error = str(exc)
    return templates.TemplateResponse(request, "partials/influxdb_retention_form.html", {
        "request": request, "t": target, "current": current, "error": error,
    })


@router.post("/{target_id}/retention", response_class=HTMLResponse)
async def retention_update(
    request: Request, target_id: str, state: RuntimeState = Depends(get_state)
):
    form = await request.form()
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is None:
        return HTMLResponse('<span class="badge badge-error">Not found</span>')

    retention_days = float(form.get("retention_days", "30"))
    every_seconds = 0 if retention_days <= 0 else int(retention_days * 86400)

    shard_mode = form.get("shard_mode", "auto")
    shard_group_seconds = None
    if shard_mode == "manual":
        shard_group_hours = float(form.get("shard_group_hours", "24"))
        shard_group_seconds = int(shard_group_hours * 3600)

    try:
        await set_bucket_retention(target, every_seconds, shard_group_seconds)
        result, msg = "ok", "Retention updated"
    except Exception as exc:
        result, msg = "error", str(exc)

    return templates.TemplateResponse(request, "partials/test_result.html", {
        "request": request, "result": result, "message": msg,
    })


@router.post("/{target_id}/clear-conflict")
async def clear_conflict(
    target_id: str,
    conflict: str = Form(...),
    state: RuntimeState = Depends(get_state),
):
    """Remove a single resolved schema conflict entry from in-memory status."""
    status = state.influx_status.get(target_id)
    if status and conflict in status.schema_conflicts:
        status.schema_conflicts.remove(conflict)
    return RedirectResponse("/", status_code=303)


def _fix_conflict(state: RuntimeState, target_id: str, conflict: str, action: str) -> bool:
    """Turn one listed conflict into a field type fix of its target (not saved yet)."""
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    status = state.influx_status.get(target_id)
    details = status.schema_conflict_details.get(conflict) if status else None
    if target is None or details is None or action not in ("convert", "separate"):
        return False
    measurement, field_name, _got, stored = details
    set_field_fix(target, measurement, field_name, action, stored)
    if conflict in status.schema_conflicts:
        status.schema_conflicts.remove(conflict)
    status.schema_conflict_details.pop(conflict, None)
    return True


@router.post("/{target_id}/fix-conflict")
async def fix_conflict(
    target_id: str,
    conflict: str = Form(...),
    action: str = Form(...),
    state: RuntimeState = Depends(get_state),
):
    """Convert the values of a conflicting field, or write them to a field of their own."""
    if _fix_conflict(state, target_id, conflict, action):
        save_influxdb(state.config.influxdb, state.config_dir)
        if state.influx_pool:
            await state.influx_pool.reconcile()
    return RedirectResponse("/", status_code=303)


@router.post("/fix-all-conflicts")
async def fix_all_conflicts(state: RuntimeState = Depends(get_state)):
    """"Convert all": a convert fix for every listed conflict of every target."""
    changed = False
    for target_id, status in list(state.influx_status.items()):
        for conflict in list(status.schema_conflicts):
            changed |= _fix_conflict(state, target_id, conflict, "convert")
    if changed:
        save_influxdb(state.config.influxdb, state.config_dir)
        if state.influx_pool:
            await state.influx_pool.reconcile()
    return RedirectResponse("/", status_code=303)


@router.post("/{target_id}/field-fix/delete")
async def delete_field_fix(
    target_id: str,
    measurement: str = Form(...),
    field: str = Form(...),
    state: RuntimeState = Depends(get_state),
):
    """Remove a field type fix: values are written with their own type again."""
    target = next((t for t in state.config.influxdb.targets if t.id == target_id), None)
    if target is not None:
        target.field_fixes = [f for f in target.field_fixes if (f.measurement, f.field) != (measurement, field)]
        save_influxdb(state.config.influxdb, state.config_dir)
        if state.influx_pool:
            await state.influx_pool.reconcile()
    return RedirectResponse("/config/influxdb", status_code=303)
