"""
InfluxWriterPool — fan-out / failover write routing to multiple InfluxDB targets.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Parses InfluxDB 422 body: extracts (measurement, field, got_type, stored_type) tuples
_CONFLICT_RE = re.compile(
    r'field type conflict: input field "([^"]+)" on measurement "([^"]+)" is type (\w+), already exists as type (\w+)'
)

from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from influxdb_client.rest import ApiException

from app.config import (InfluxTargetConfig, auto_convert_enabled, resolve_env, resolve_env_strict,
                        set_field_fix, UnresolvedEnvVarError)
from app.state import RuntimeState, InfluxTargetStatus

logger = logging.getLogger(__name__)


@dataclass
class WritePoint:
    measurement: str
    tags: dict[str, str]
    field: str
    value: Any
    timestamp: datetime


# Line-protocol escaping, identical to influxdb_client.Point
_ESCAPE_MEASUREMENT = str.maketrans({",": r"\,", " ": r"\ ", "\n": r"\n", "\t": r"\t", "\r": r"\r"})
_ESCAPE_KEY = str.maketrans({",": r"\,", "=": r"\=", " ": r"\ ", "\n": r"\n", "\t": r"\t", "\r": r"\r"})
_ESCAPE_STRING = str.maketrans({'"': r'\"', "\\": r"\\"})
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_PREFIX_CACHE_MAX = 50_000


def _field_suffix(value: Any) -> str:
    if isinstance(value, bool):
        return "_bool"
    if isinstance(value, int):
        return "_integer"
    if isinstance(value, float):
        return "_float"
    return "_string"


def influx_type(value: Any) -> str:
    """InfluxDB field type a Python value is written as."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "float"
    return "string"


# Field of a value whose type differs from the stored one ("separate" fix)
SEPARATE_SUFFIX = {"boolean": "_bool", "integer": "_int", "float": "_float", "string": "_str"}
_TRUE, _FALSE = {"true", "1", "on", "yes"}, {"false", "0", "off", "no"}


def convert_value(value: Any, to: str) -> str | None:
    """Value as line protocol of InfluxDB type `to` (None = cannot be converted)."""
    try:
        if to == "string":
            return _format_value(("true" if value else "false") if isinstance(value, bool) else str(value))
        if isinstance(value, str):
            text = value.strip().lower()
            if to == "boolean":
                return "true" if text in _TRUE else "false" if text in _FALSE else None
            value = float(text)
        if to == "boolean":
            return "true" if value != 0 else "false"
        if to == "float":
            number = float(value)
            return _format_value(number) if math.isfinite(number) else None
        number = round(float(value))            # integer / unsigned: 2.7 → 3
        if to == "unsigned":
            return f"{number}u" if number >= 0 else None
        return f"{number}i"
    except (ValueError, OverflowError):
        return None


def _escape_tag_value(value: str) -> str:
    ret = str(value).translate(_ESCAPE_KEY)
    return ret + " " if ret.endswith("\\") else ret


def _line_prefix(measurement: str, tags: tuple[tuple[str, str], ...], field: str) -> str:
    """'measurement,tag=v field=' — the part that is constant per series."""
    parts = [measurement.translate(_ESCAPE_MEASUREMENT)]
    for key, value in tags:
        k, v = str(key).translate(_ESCAPE_KEY), _escape_tag_value(value)
        if k and v:
            parts.append(f"{k}={v}")
    return ",".join(parts) + " " + str(field).translate(_ESCAPE_KEY) + "="


def _format_value(value: Any) -> str | None:
    """Field value as line protocol (None = not representable, point is dropped)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if -2**63 <= value < 2**63:
            return f"{value}i"
        value = float(value)                    # beyond int64 (e.g. a large UInt64): as float
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        s = str(value)
        return s[:-2] if s.endswith(".0") else s
    if isinstance(value, str):
        return '"' + value.translate(_ESCAPE_STRING) + '"'
    return None


def _timestamp_ns(ts: datetime) -> int:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    delta = ts - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


class InfluxTargetWriter:
    """Manages writes to a single InfluxDB target."""

    FAILURE_THRESHOLD = 5  # consecutive failures before marking as unavailable

    def __init__(self, cfg: InfluxTargetConfig, status: InfluxTargetStatus,
                 on_alarm=None, on_fix=None) -> None:
        self.cfg = cfg
        self.status = status
        self._on_alarm = on_alarm
        self._on_fix = on_fix             # called after a fix was added by itself (to save it)
        self._fixes = {(f.measurement, f.field): f for f in cfg.field_fixes}
        self._queue: asyncio.Queue[WritePoint] = asyncio.Queue(maxsize=5000)
        self._task: asyncio.Task | None = None
        self._client: InfluxDBClientAsync | None = None
        # Snapshot of all settings at creation — used to detect config changes
        self._snapshot = (cfg.model_dump(), resolve_env(cfg.token))
        # Rate-limit repeated schema-conflict log messages (log at most once per 60 s)
        self._last_schema_warn: float = 0.0
        # (measurement, tags, field) → escaped line prefix; series repeat every poll
        self._prefix_cache: dict[tuple, str] = {}
        # Batch taken from the queue and not yet written: retried after a failure,
        # and written once more when the writer is stopped
        self._pending: list[WritePoint] = []
        self._dropped = 0                 # points dropped since the last "queue full" log line
        self._last_drop_warn: float = 0.0

    def config_changed(self, cfg: InfluxTargetConfig) -> bool:
        return self._snapshot != (cfg.model_dump(), resolve_env(cfg.token))

    def _resolve_token(self) -> str:
        try:
            return resolve_env_strict(self.cfg.token)
        except UnresolvedEnvVarError as exc:
            msg = f"InfluxDB target '{self.cfg.display_name}': {exc}"
            logger.error(msg)
            self.status.last_error = str(exc)
            # Fall back to the unresolved literal so behavior degrades to the previous
            # (auth-failure) path rather than crashing writer startup outright.
            return resolve_env(self.cfg.token)

    async def start(self) -> None:
        self._client = InfluxDBClientAsync(
            url=self.cfg.url,
            token=self._resolve_token(),
            org=self.cfg.org,
        )
        self.status.connected = True  # Optimistic: assume reachable until writes fail
        self._task = asyncio.create_task(self._flush_loop(), name=f"influx-{self.cfg.id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            # The task writes what is still queued when it is cancelled:
            # the client must stay open until it is done
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._client:
            await self._client.close()

    async def enqueue(self, point: WritePoint) -> None:
        try:
            self._queue.put_nowait(point)
        except asyncio.QueueFull:
            # One line per minute, not one per point: a target that is down
            # would otherwise flood the log
            self._dropped += 1
            now = time.monotonic()
            if now - self._last_drop_warn >= 60.0:
                logger.warning("InfluxDB queue full for target %s — %d point(s) dropped",
                               self.cfg.id, self._dropped)
                self._last_drop_warn = now
                self._dropped = 0

    @staticmethod
    def _retryable(exc: Exception) -> bool:
        """False for a request InfluxDB will never accept (bad line, too large):
        retrying it would block everything behind it."""
        return not (isinstance(exc, ApiException) and exc.status in (400, 413))

    async def _salvage(self, batch: list[WritePoint]) -> list[WritePoint]:
        """InfluxDB refused a batch (400 / 413): write it in halves, so only the
        points it refuses on their own are dropped. Returns the points still to
        write when the connection failed meanwhile (retried as usual)."""
        if len(batch) == 1:
            logger.error("InfluxDB target %s refused a point, dropped: %s %s=%r",
                         self.cfg.id, batch[0].measurement, batch[0].field, batch[0].value)
            self.status.points_refused += 1
            return []
        mid = len(batch) // 2
        left: list[WritePoint] = []
        for part in (batch[:mid], batch[mid:]):
            if left:                      # connection lost: keep the rest for the retry
                left.extend(part)
                continue
            try:
                await self._write_batch(part)
            except Exception as exc:
                left = list(part) if self._retryable(exc) else await self._salvage(part)
        return left

    async def _flush_loop(self) -> None:
        # Guard against 0 / negative settings: an empty batch that never waits
        # would spin without ever yielding to the event loop
        flush_interval = max(0.05, self.cfg.batch.flush_interval_ms / 1000.0)
        batch_size = max(1, self.cfg.batch.size)
        retry_delay = 1.0

        while True:
            try:
                if self._pending:
                    # The last write failed: the same batch again, the queue
                    # (bounded) buffers what arrives meanwhile
                    await asyncio.sleep(retry_delay)
                    try:
                        await self._write_batch(self._pending)
                    except Exception as exc:
                        if self._retryable(exc):
                            # Quick retries until the target counts as down (failover
                            # takes over after FAILURE_THRESHOLD failures), then back off
                            if not self.status.connected:
                                retry_delay = min(retry_delay * 2, 30.0)
                            continue
                        self._pending = await self._salvage(self._pending)
                        if self._pending:
                            continue
                    self._pending = []
                    retry_delay = 1.0
                    continue

                batch: list[WritePoint] = []
                deadline = asyncio.get_event_loop().time() + flush_interval

                # Collect up to batch_size items or until flush_interval expires.
                # Drain what is already queued without wait_for(), which would
                # create a timer task per point.
                while len(batch) < batch_size:
                    if not self._queue.empty():
                        batch.append(self._queue.get_nowait())
                        continue
                    remaining = deadline - asyncio.get_event_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        item = await asyncio.wait_for(self._queue.get(), timeout=remaining)
                        batch.append(item)
                    except asyncio.TimeoutError:
                        break

                if batch:
                    self._pending = batch
                    try:
                        await self._write_batch(batch)
                    except Exception as exc:
                        if self._retryable(exc):
                            continue          # kept in _pending, retried above
                        self._pending = await self._salvage(batch)
                        if self._pending:
                            continue
                    self._pending = []

            except asyncio.CancelledError:
                # Flush on shutdown: the batch in flight or waiting for its retry,
                # then what is still queued. Points are idempotent (same series and
                # time), so a batch that did arrive is harmless to send again.
                remaining_batch: list[WritePoint] = list(self._pending)
                self._pending = []
                while not self._queue.empty():
                    try:
                        remaining_batch.append(self._queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                if remaining_batch:
                    try:
                        await asyncio.wait_for(self._write_batch(remaining_batch), timeout=10)
                    except (Exception, asyncio.CancelledError) as exc:
                        logger.warning("InfluxDB target %s: %d point(s) not written at stop: %s",
                                       self.cfg.id, len(remaining_batch), exc or type(exc).__name__)
                return
            except Exception as exc:
                logger.error("InfluxDB flush loop error for %s: %s", self.cfg.id, exc)
                await asyncio.sleep(1)

    def _to_line(self, wp: WritePoint) -> str | None:
        """Serialize one point to line protocol, as influxdb_client.Point would.

        Native types are passed through unchanged:
          OPC UA Float/Double → Python float → InfluxDB float
          OPC UA Int*         → Python int   → InfluxDB integer
          OPC UA Boolean      → Python bool  → InfluxDB boolean
                                (or int 0/1 if bool_as_int is set on the server)
        With type_suffix the Python type is appended to the field name
        (e.g. value → value_float) to prevent InfluxDB schema conflicts.
        """
        fix = None if self.cfg.type_suffix else self._fixes.get((wp.measurement, wp.field))
        field = wp.field
        if fix is not None and influx_type(wp.value) != fix.stored_type:
            if fix.action == "convert":
                value = convert_value(wp.value, fix.stored_type)
                if value is None:
                    self.status.convert_dropped += 1
                    return None
            else:
                value = _format_value(wp.value)
                field = wp.field + SEPARATE_SUFFIX[influx_type(wp.value)]
        else:
            value = _format_value(wp.value)
            if self.cfg.type_suffix:
                field = wp.field + _field_suffix(wp.value)
        if value is None or not wp.measurement or not field:
            return None                         # InfluxDB refuses an empty name: drop the point alone
        key = (wp.measurement, tuple(sorted(wp.tags.items())), field)
        prefix = self._prefix_cache.get(key)
        if prefix is None:
            if len(self._prefix_cache) >= _PREFIX_CACHE_MAX:
                self._prefix_cache.clear()
            prefix = self._prefix_cache[key] = _line_prefix(*key)
        return f"{prefix}{value} {_timestamp_ns(wp.timestamp)}"

    def _add_fix(self, measurement: str, field_name: str, got: str, stored: str) -> None:
        """Automatic "convert" fix for a new conflict: active at once, saved by on_fix."""
        if (measurement, field_name) in self._fixes:
            return
        set_field_fix(self.cfg, measurement, field_name, "convert", stored)
        self._fixes = {(f.measurement, f.field): f for f in self.cfg.field_fixes}
        self._snapshot = (self.cfg.model_dump(), resolve_env(self.cfg.token))   # no restart for this
        if self._on_fix:
            self._on_fix()
        if self._on_alarm:
            self._on_alarm("info", f"influx:{self.cfg.id}",
                           f"Field type conflict on {measurement}.{field_name} ({got} arrives, {stored} "
                           f"stored): values are now converted to {stored}")

    async def _write_batch(self, batch: list[WritePoint]) -> None:
        if self._client is None:
            return
        self.status.writes_attempted += len(batch)
        try:
            write_api = self._client.write_api()
            points = [line for line in map(self._to_line, batch) if line is not None]
            if points:
                await write_api.write(bucket=self.cfg.bucket, org=self.cfg.org, record=points)
            self.status.connected = True
            self.status.consecutive_failures = 0
            if self.status.started_at is None:
                self.status.started_at = datetime.now(timezone.utc)
            self.status.writes_total += len(batch)
            self.status.bytes_estimated += len(batch) * 150
            self.status.last_write = datetime.now(timezone.utc)
            self.status.last_error = None
        except ApiException as exc:
            if exc.status == 422:
                # Schema conflict — partial write: InfluxDB wrote all non-conflicting points
                # and dropped only the field(s) with a type mismatch.
                self.status.writes_partial += len(batch)
                self.status.last_write = datetime.now(timezone.utc)
                # Parse which measurement+field caused the conflict
                body_str = exc.body or ""
                if isinstance(body_str, bytes):
                    body_str = body_str.decode("utf-8", errors="replace")
                try:
                    msg = json.loads(body_str).get("message", body_str)
                except Exception:
                    msg = body_str
                fixed: set[tuple[str, str]] = set()      # converted by itself from now on
                listed = False                            # left to the user (dashboard)
                for m in _CONFLICT_RE.finditer(msg):
                    field_name, measurement, got, stored = m.group(1), m.group(2), m.group(3), m.group(4)
                    if auto_convert_enabled(self.cfg) and not self.cfg.type_suffix:
                        self._add_fix(measurement, field_name, got, stored)
                        fixed.add((measurement, field_name))
                        continue
                    listed = True
                    entry = f"{measurement}.{field_name} (input: {got}, stored: {stored})"
                    self.status.schema_conflict_details[entry] = (measurement, field_name, got, stored)
                    if entry not in self.status.schema_conflicts:
                        self.status.schema_conflicts.append(entry)
                if fixed:
                    # The refused points of the converted fields once more, now converted
                    again = [line for line in map(self._to_line,
                                                  (wp for wp in batch if (wp.measurement, wp.field) in fixed))
                             if line is not None]
                    try:
                        if again:
                            await write_api.write(bucket=self.cfg.bucket, org=self.cfg.org, record=again)
                    except Exception as exc2:
                        logger.warning("InfluxDB target %s: converted points not written: %s", self.cfg.id, exc2)
                    if not listed:
                        return                            # handled: no error state, no "delete the field"
                first_occurrence = self.status.last_error is None
                self.status.last_error = (
                    f"Schema conflict (422): field type mismatch — affected points dropped. "
                    f"Fix: in InfluxDB delete the conflicting field or re-create the bucket, "
                    f"then the app will write cleanly."
                )
                if first_occurrence and self._on_alarm:
                    self._on_alarm(
                        "error",
                        f"influx:{self.cfg.id}",
                        f"InfluxDB schema conflict in bucket '{self.cfg.bucket}': field type "
                        f"mismatch — affected points dropped. Delete the conflicting field in "
                        f"InfluxDB (Data Explorer → Delete) to resume clean writes."
                    )
                now = time.monotonic()
                if now - self._last_schema_warn >= 60.0:
                    self._last_schema_warn = now
                    logger.warning(
                        "InfluxDB schema conflict target=%s (partial write dropped): %s",
                        self.cfg.id, exc.body
                    )
            else:
                first_occurrence = self.status.last_error is None
                self.status.last_error = str(exc)
                if self._retryable(exc):              # a refused point (400) is no connection problem
                    self.status.consecutive_failures += 1
                    if self.status.consecutive_failures >= self.FAILURE_THRESHOLD:
                        self.status.connected = False
                if first_occurrence and self._on_alarm:
                    self._on_alarm("error", f"influx:{self.cfg.id}",
                                   f"InfluxDB write error ({self.cfg.display_name}): {str(exc)[:120]}")
                logger.warning("InfluxDB write error target=%s: %s", self.cfg.id, exc)
                raise
        except Exception as exc:
            first_occurrence = self.status.last_error is None
            self.status.consecutive_failures += 1
            self.status.last_error = str(exc)
            if self.status.consecutive_failures >= self.FAILURE_THRESHOLD:
                self.status.connected = False
            if first_occurrence and self._on_alarm:
                self._on_alarm("error", f"influx:{self.cfg.id}",
                               f"InfluxDB write error ({self.cfg.display_name}): {str(exc)[:120]}")
            logger.warning("InfluxDB write error target=%s: %s", self.cfg.id, exc)
            raise


class InfluxWriterPool:
    """Routes write points to always-targets (fan-out) and failover-targets."""

    def __init__(self, state: RuntimeState) -> None:
        self._state = state
        self._writers: dict[str, InfluxTargetWriter] = {}

    async def start(self) -> None:
        for target in self._state.config.influxdb.targets:
            if target.enabled:
                status = InfluxTargetStatus()
                self._state.influx_status[target.id] = status
                writer = InfluxTargetWriter(target, status, on_alarm=self._state.add_alarm, on_fix=self._save)
                await writer.start()
                self._writers[target.id] = writer

    def _save(self) -> None:
        from app.config import save_influxdb
        try:
            save_influxdb(self._state.config.influxdb, self._state.config_dir)
        except Exception as exc:
            logger.warning("Saving the InfluxDB config after a field type fix failed: %s", exc)

    async def stop(self) -> None:
        for writer in self._writers.values():
            await writer.stop()
        self._writers.clear()

    async def reconcile(self) -> None:
        """Called when InfluxDB config changes."""
        all_ids = {t.id for t in self._state.config.influxdb.targets}
        configured = {t.id: t for t in self._state.config.influxdb.targets if t.enabled}
        current = set(self._writers.keys())

        # Stop disabled/removed writers
        for tid in current - set(configured):
            await self._writers[tid].stop()
            del self._writers[tid]
            # Keep status in influx_status — only clear for fully deleted targets

        # Remove status only for fully deleted targets
        for tid in list(self._state.influx_status):
            if tid not in all_ids:
                self._state.influx_status.pop(tid, None)

        for tid, cfg in configured.items():
            if tid in self._writers and self._writers[tid].cfg is not cfg \
                    and not self._writers[tid].config_changed(cfg):
                self._writers[tid].cfg = cfg      # same settings, new object (restore): no restart
            if tid in self._writers and self._writers[tid].config_changed(cfg):
                # Settings changed (edit or backup restore) — restart writer
                await self._writers[tid].stop()
                del self._writers[tid]
            if tid not in self._writers:
                status = self._state.influx_status.get(tid) or InfluxTargetStatus()
                self._state.influx_status[tid] = status
                writer = InfluxTargetWriter(cfg, status, on_alarm=self._state.add_alarm, on_fix=self._save)
                await writer.start()
                self._writers[tid] = writer

    async def enqueue(
        self,
        measurement: str,
        tags: dict[str, str],
        field: str,
        value: Any,
        timestamp: datetime,
    ) -> None:
        point = WritePoint(measurement=measurement, tags=tags, field=field,
                           value=value, timestamp=timestamp)

        always_writers: list[InfluxTargetWriter] = []
        failover_writers: list[InfluxTargetWriter] = []
        for w in self._writers.values():
            (always_writers if w.cfg.mode == "always" else failover_writers).append(w)
        if len(failover_writers) > 1:
            failover_writers.sort(key=lambda w: w.cfg.priority)

        if always_writers:
            # Fan-out to all always targets. Writer.enqueue only does a
            # put_nowait, so awaiting each in turn avoids gather()'s per-point
            # task creation.
            for w in always_writers:
                try:
                    await w.enqueue(point)
                except Exception as exc:
                    logger.debug("enqueue to %s failed: %s", w.cfg.id, exc)
            # Check if all always targets are down → activate failover
            all_always_down = all(not w.status.connected for w in always_writers)
            if all_always_down and failover_writers:
                await self._first_available(failover_writers).enqueue(point)
        elif failover_writers:
            await self._first_available(failover_writers).enqueue(point)

    @staticmethod
    def _first_available(writers: list[InfluxTargetWriter]) -> InfluxTargetWriter:
        return next((w for w in writers if w.status.connected), writers[0])
