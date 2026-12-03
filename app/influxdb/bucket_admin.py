"""Bucket retention / shard-group-duration management.

The write path uses InfluxDBClientAsync, which has no bucket-management API.
Bucket CRUD only exists on the synchronous InfluxDBClient, so these rare admin
calls are wrapped in asyncio.to_thread() to avoid blocking the event loop.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

from influxdb_client import InfluxDBClient, TaskCreateRequest
from influxdb_client.domain.bucket_retention_rules import BucketRetentionRules
from influxdb_client.rest import ApiException

from app.config import HistoryBucketConfig, InfluxTargetConfig, _duration_text, resolve_env_strict


def _clean_api_error(exc: ApiException) -> str:
    """Extract the JSON body's message from an InfluxDB ApiException, falling back
    to the raw body/reason if it isn't JSON. str(exc) alone only prints the HTTP
    headers, not the actual rejection reason InfluxDB sent in the response body."""
    body = exc.body or ""
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    message = body
    try:
        parsed = json.loads(body)
        message = parsed.get("message") or parsed.get("error") or body
    except Exception:
        pass
    return f"InfluxDB rejected the request ({exc.status} {exc.reason}): {message}"


def _sync_get_retention(cfg: InfluxTargetConfig) -> dict:
    with InfluxDBClient(url=cfg.url, token=resolve_env_strict(cfg.token), org=cfg.org) as client:
        try:
            bucket = client.buckets_api().find_bucket_by_name(cfg.bucket)
        except ApiException as exc:
            raise ValueError(_clean_api_error(exc)) from exc
        if bucket is None:
            raise ValueError(f"Bucket '{cfg.bucket}' not found")
        rules = bucket.retention_rules[0] if bucket.retention_rules else None
        return {
            "every_seconds": rules.every_seconds if rules else 0,
            "shard_group_duration_seconds": (
                getattr(rules, "shard_group_duration_seconds", None) if rules else None
            ),
        }


async def get_bucket_retention(cfg: InfluxTargetConfig) -> dict:
    return await asyncio.to_thread(_sync_get_retention, cfg)


def _sync_set_retention(
    cfg: InfluxTargetConfig, every_seconds: int, shard_group_seconds: int | None
) -> None:
    with InfluxDBClient(url=cfg.url, token=resolve_env_strict(cfg.token), org=cfg.org) as client:
        api = client.buckets_api()
        try:
            bucket = api.find_bucket_by_name(cfg.bucket)
        except ApiException as exc:
            raise ValueError(_clean_api_error(exc)) from exc
        if bucket is None:
            raise ValueError(f"Bucket '{cfg.bucket}' not found")
        rule = BucketRetentionRules(
            type="expire",
            every_seconds=every_seconds,
            shard_group_duration_seconds=shard_group_seconds,  # None = let InfluxDB auto-calc
        )
        bucket.retention_rules = [rule]
        try:
            api.update_bucket(bucket=bucket)
        except ApiException as exc:
            raise ValueError(_clean_api_error(exc)) from exc


async def set_bucket_retention(
    cfg: InfluxTargetConfig, every_seconds: int, shard_group_seconds: int | None
) -> None:
    await asyncio.to_thread(_sync_set_retention, cfg, every_seconds, shard_group_seconds)


# ---------------------------------------------------------------------------
# History buckets: downsampled copies of the main bucket, found from the tasks
# ---------------------------------------------------------------------------

_FLUX_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600, "d": 86400,
               "w": 7 * 86400, "mo": 30 * 86400, "y": 365 * 86400}


def _flux_duration_seconds(text: str) -> float:
    """Flux duration literal ("15m", "1h30m") → seconds; 0 if it is none."""
    parts = re.findall(r"(\d+)(ns|us|ms|mo|s|m|h|d|w|y)", text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return 0
    return sum(int(n) * _FLUX_UNITS[u] for n, u in parts)


def detect_history_buckets(main: str, retention_s: dict[str, int],
                           task_fluxes: list[str]) -> tuple[float, list[HistoryBucketConfig]]:
    """(days the main bucket keeps, buckets with downsampled copies of it).

    retention_s: retention in seconds per bucket name (0 = forever).
    A task counts when it reads from the main bucket (or from a bucket already
    found), reduces with aggregateWindow(every: …) and writes to another bucket
    with to(bucket: …). The resolution is the window of aggregateWindow.
    """
    found: dict[str, int] = {}
    sources = {main}
    for _ in range(len(task_fluxes) + 1):          # chains: raw → medium → archive
        grew = False
        for flux in task_fluxes:
            src = re.search(r'from\(\s*bucket:\s*"([^"]+)"', flux)
            dst = re.search(r'\bto\(\s*bucket:\s*"([^"]+)"', flux)
            win = re.search(r'aggregateWindow\([^)]*?\bevery:\s*([0-9a-z]+)', flux)
            if not (src and dst and win) or src.group(1) not in sources:
                continue
            name, seconds = dst.group(1), int(_flux_duration_seconds(win.group(1)))
            if name == main or seconds < 1 or name in found:
                continue
            # read from a downsampled bucket: no finer than that one
            found[name] = max(seconds, found.get(src.group(1), 0))
            sources.add(name)
            grew = True
        if not grew:
            break
    buckets = [HistoryBucketConfig(bucket=name, resolution_seconds=seconds,
                                   retention_days=round(retention_s.get(name, 0) / 86400, 3))
               for name, seconds in sorted(found.items(), key=lambda kv: kv[1])]
    return round(retention_s.get(main, 0) / 86400, 3), buckets


def _sync_detect_history_buckets(cfg: InfluxTargetConfig) -> tuple[float, list[HistoryBucketConfig]]:
    with InfluxDBClient(url=cfg.url, token=resolve_env_strict(cfg.token), org=cfg.org) as client:
        try:
            found = client.buckets_api().find_buckets(limit=100).buckets or []
            tasks = client.tasks_api().find_tasks(limit=100) or []
        except ApiException as exc:
            raise ValueError(_clean_api_error(exc)) from exc
    retention = {b.name: (b.retention_rules[0].every_seconds or 0) if b.retention_rules else 0 for b in found}
    if cfg.bucket not in retention:
        raise ValueError(f"Bucket '{cfg.bucket}' not found (or the token may not read it)")
    return detect_history_buckets(cfg.bucket, retention, [t.flux or "" for t in tasks])


async def detect_history_buckets_of(cfg: InfluxTargetConfig) -> tuple[float, list[HistoryBucketConfig]]:
    return await asyncio.to_thread(_sync_detect_history_buckets, cfg)


def archive_task(main: str, bucket: HistoryBucketConfig, source: str = "",
                 type_suffix: bool = False) -> tuple[str, str]:
    """(name, Flux) of the task that fills a history bucket. Every run writes,
    per window (the bucket's resolution):
    - the last value of every field, under the field's own name;
    - for number fields also the window's mean, minimum and maximum as the
      fields <field>_mean, <field>_min and <field>_max (History reads its line
      and band from them; true / false and text have no such values).

    Without source it reads the main bucket: the number fields are read once
    and shared by the three aggregates (picking them by type means InfluxDB has
    to load the values, and each further read would load them again).
    With type_suffix (the target's "Type-safe field names": number fields end
    in _float or _integer) they are picked by name instead. InfluxDB can do that
    from its index and aggregate in the storage engine, so each aggregate reads
    on its own and no raw values are loaded.
    With source (a finer history bucket whose task keeps the same fields) it
    reads that one instead, which holds far fewer values: the mean of the kept
    means, the minimum of the minima, the maximum of the maxima.

    It runs every 4 windows, at least every 5 minutes, a little after the full
    time so that late values (and the finer bucket's own task) are in."""
    every = max(300, 4 * bucket.resolution_seconds)
    offset = max(60, min(300, every // 5))
    name = f"{source or main}-to-{bucket.bucket}"
    window = f"aggregateWindow(every: {_duration_text(bucket.resolution_seconds)}, fn: {{fn}}, createEmpty: false)"
    to = f"to(bucket: {json.dumps(bucket.bucket)})"
    option = f'option task = {{name: {json.dumps(name)}, every: {_duration_text(every)}, offset: {_duration_text(offset)}}}\n\n'
    if source:
        flux = (
            option
            + f'src = () => from(bucket: {json.dumps(source)})\n'
            f'    |> range(start: -task.every)\n\n'
            f'src()\n'
            f'    |> filter(fn: (r) => r._field !~ /_(mean|min|max)$/)\n'
            f'    |> {window.format(fn="last")}\n'
            f'    |> {to}\n'
            f'    |> yield(name: "last")\n'
        )
        for fn in ("mean", "min", "max"):
            flux += (
                f'\nsrc()\n'
                f'    |> filter(fn: (r) => r._field =~ /_{fn}$/)\n'
                f'    |> {window.format(fn=fn)}\n'
                f'    |> {to}\n'
                f'    |> yield(name: "{fn}")\n'
            )
        return name, flux
    if type_suffix:
        flux = (
            option
            + f'src = () => from(bucket: {json.dumps(main)})\n'
            f'    |> range(start: -task.every)\n\n'
            f'numbers = () => src()\n'
            f'    |> filter(fn: (r) => r._field =~ /_(float|integer)$/)\n\n'
            f'src()\n'
            f'    |> {window.format(fn="last")}\n'
            f'    |> {to}\n'
            f'    |> yield(name: "last")\n'
        )
        for fn in ("mean", "min", "max"):
            flux += (
                f'\nnumbers()\n'
                f'    |> {window.format(fn=fn)}\n'
                f'    |> map(fn: (r) => ({{r with _field: r._field + "_{fn}"}}))\n'
                f'    |> {to}\n'
                f'    |> yield(name: "{fn}")\n'
            )
        return name, flux
    flux = (
        f'import "types"\n\n'
        + option
        + f'src = () => from(bucket: {json.dumps(main)})\n'
        f'    |> range(start: -task.every)\n\n'
        f'numbers = src()\n'
        f'    |> filter(fn: (r) => types.isType(v: r._value, type: "float") or types.isType(v: r._value, type: "int")'
        f' or types.isType(v: r._value, type: "uint"))\n\n'
        f'src()\n'
        f'    |> {window.format(fn="last")}\n'
        f'    |> {to}\n'
        f'    |> yield(name: "last")\n'
    )
    for fn in ("mean", "min", "max"):
        flux += (
            f'\nnumbers\n'
            f'    |> {window.format(fn=fn)}\n'
            f'    |> map(fn: (r) => ({{r with _field: r._field + "_{fn}"}}))\n'
            f'    |> {to}\n'
            f'    |> yield(name: "{fn}")\n'
        )
    return name, flux


def _sync_init_history_buckets(cfg: InfluxTargetConfig, buckets: list[HistoryBucketConfig]) -> list[str]:
    """Creates what is missing in InfluxDB: each bucket (with its retention) and
    a task that fills it. Existing buckets and tasks are left as they are, the
    main bucket is never changed. Returns one line per bucket on what was done."""
    report = []
    with InfluxDBClient(url=cfg.url, token=resolve_env_strict(cfg.token), org=cfg.org) as client:
        try:
            api, tasks_api = client.buckets_api(), client.tasks_api()
            if api.find_bucket_by_name(cfg.bucket) is None:
                raise ValueError(f"Bucket '{cfg.bucket}' not found (or the token may not read it)")
            fluxes = [t.flux or "" for t in tasks_api.find_tasks(limit=100) or []]
            finer = ""          # the next finer bucket whose task keeps mean / min / max: source of the next
            for b in sorted(buckets, key=lambda x: x.resolution_seconds):
                if b.bucket == cfg.bucket:
                    continue
                done = []
                if api.find_bucket_by_name(b.bucket) is None:
                    rules = (BucketRetentionRules(type="expire", every_seconds=int(b.retention_days * 86400))
                             if b.retention_days else None)
                    api.create_bucket(bucket_name=b.bucket, retention_rules=rules, org=cfg.org,
                                      description=f"Downsampled copy of {cfg.bucket} (OPC2Influx History)")
                    b.since = datetime.now(timezone.utc).strftime("%Y-%m-%d")    # empty before today
                    done.append("bucket created")
                else:
                    done.append("bucket exists")
                writers = [f for f in fluxes
                           if re.search(r'\bto\(\s*bucket:\s*"' + re.escape(b.bucket) + '"', f)]
                if writers:
                    done.append("a task already writes to it")
                    rich = any("_mean" in f for f in writers)
                else:
                    name, flux = archive_task(cfg.bucket, b, source=finer, type_suffix=cfg.type_suffix)
                    rich = True
                    tasks_api.create_task(task_create_request=TaskCreateRequest(
                        org=cfg.org, flux=flux, status="active",
                        description=f"Fills {b.bucket} for the OPC2Influx History page"))
                    done.append(f"task {name} created")
                finer = b.bucket if rich else ""
                report.append(f"{b.bucket}: " + ", ".join(done))
        except ApiException as exc:
            raise ValueError(_clean_api_error(exc)) from exc
    return report


async def init_history_buckets(cfg: InfluxTargetConfig, buckets: list[HistoryBucketConfig]) -> list[str]:
    return await asyncio.to_thread(_sync_init_history_buckets, cfg, buckets)
