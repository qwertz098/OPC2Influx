"""Bucket retention / shard-group-duration management.

The write path uses InfluxDBClientAsync, which has no bucket-management API.
Bucket CRUD only exists on the synchronous InfluxDBClient, so these rare admin
calls are wrapped in asyncio.to_thread() to avoid blocking the event loop.
"""
from __future__ import annotations

import asyncio
import json
import re

from influxdb_client import InfluxDBClient
from influxdb_client.domain.bucket_retention_rules import BucketRetentionRules
from influxdb_client.rest import ApiException

from app.config import HistoryBucketConfig, InfluxTargetConfig, resolve_env_strict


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
