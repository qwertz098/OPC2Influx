from __future__ import annotations
import html
import io
import zipfile
from pathlib import Path
from fastapi import APIRouter, Depends, Request, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from app.dependencies import get_state
from app.state import RuntimeState

router = APIRouter(prefix="/config")
templates = Jinja2Templates(directory="templates")

CONFIG_FILES = [
    "servers.yaml", "subscriptions.yaml", "influxdb.yaml",
    "alerts.yaml", "sqlite_targets.yaml", "tags.yaml",
    "alarm_rules.yaml", "stale_watchdog.yaml", "saved_charts.yaml", "dynamic_folders.yaml",
    "app_settings.yaml", "reports.yaml", "reference_tables.yaml", "outputs.yaml",
]


@router.get("/backup")
async def download_backup(state: RuntimeState = Depends(get_state)):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname in CONFIG_FILES:
            fpath = Path(state.config_dir) / fname
            if fpath.exists():
                zf.write(fpath, fname)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=opcua2influxdb_config.zip"},
    )


@router.get("/backup/page", response_class=HTMLResponse)
async def backup_page(request: Request, state: RuntimeState = Depends(get_state)):
    return templates.TemplateResponse(request, "config/backup.html", {"request": request})


@router.post("/restore")
async def restore_backup(
    request: Request,
    state: RuntimeState = Depends(get_state),
    file: UploadFile = File(...),
):
    import os
    import shutil
    import tempfile
    from app.config import load_config

    content = await file.read()
    config_dir = Path(state.config_dir)
    # Check the backup in a scratch directory first (current files + the ones from
    # the zip). Only a set that loads cleanly replaces the live configuration: a
    # damaged backup must not leave files behind that stop the next start.
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        for fname in CONFIG_FILES:
            if (config_dir / fname).exists():
                shutil.copy2(config_dir / fname, tmp / fname)
        try:
            with zipfile.ZipFile(io.BytesIO(content), "r") as zf:
                restored = [n for n in zf.namelist() if n in CONFIG_FILES]
                for name in restored:
                    (tmp / name).write_bytes(zf.read(name))
            if not restored:
                raise ValueError("no configuration files in the archive")
            load_config(tmp)
        except Exception as exc:
            return HTMLResponse(f"Restore failed, nothing was changed: {html.escape(str(exc)[:500])}",
                                status_code=400)
        for name in restored:
            staged = config_dir / (name + ".restore")
            shutil.copy2(tmp / name, staged)
            os.replace(staged, config_dir / name)
    # Reload config
    state.config = load_config(config_dir)
    if state.alert_manager:
        state.alert_manager.update_config(state.config.alerts.smtp)
    from app.main import effective_site_name, update_site_name
    update_site_name(effective_site_name(state.config.app_settings.site_name))
    if state.opcua_manager:
        await state.opcua_manager.reconcile()
    if state.polling_engine:
        await state.polling_engine.reconcile()
    if state.influx_pool:
        await state.influx_pool.reconcile()
    if state.sqlite_writer_pool:
        await state.sqlite_writer_pool.reconcile()
    if getattr(state, "modbus_output", None):
        await state.modbus_output.sync()
    return RedirectResponse("/config/backup/page", status_code=303)
