"""
Runtime state — in-memory only, rebuilt from config on restart.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.config import AppConfig
    from app.opcua.client import OpcUaClientManager
    from app.opcua.poller import PollingEngine
    from app.influxdb.writer import InfluxWriterPool
    from app.alerting.smtp import AlertManager
    from app.watchdog.monitor import WatchdogService
    from app.sqlite.writer import SQLiteWriterPool, SQLiteTargetStatus


@dataclass
class ServerStatus:
    connected: bool = False
    last_connected: datetime | None = None
    last_error: str | None = None
    reconnect_attempts: int = 0
    alerted: bool = False          # True once a "lost" alert has been sent
    limits: dict = field(default_factory=dict)   # OPC UA request sizes in use (app/opcua/limits.py)


@dataclass
class InfluxTargetStatus:
    connected: bool = False
    consecutive_failures: int = 0
    writes_total: int = 0       # points successfully written
    writes_partial: int = 0     # points accepted with schema conflicts (partial write)
    writes_attempted: int = 0
    bytes_estimated: int = 0    # rough byte estimate (~150 bytes/point)
    started_at: datetime | None = None
    last_write: datetime | None = None
    last_error: str | None = None
    schema_conflicts: list = field(default_factory=list)  # list of "measurement.field (got X, stored as Y)"
    # entry of schema_conflicts → (measurement, field, input type, stored type)
    schema_conflict_details: dict = field(default_factory=dict)
    points_refused: int = 0     # points InfluxDB refused on their own (bad value or name), dropped
    convert_dropped: int = 0    # values a field type fix could not convert (e.g. text "N/A" to float)
    alerted: bool = False


@dataclass
class Alarm:
    timestamp: datetime
    level: str        # "error" | "warning" | "info"
    source: str       # e.g. "opcua:plc_1" or "influx:primary"
    message: str
    link: str = ""    # optional page with details, e.g. the values around an alarm


@dataclass
class RuntimeState:
    config_dir: object  # Path
    config: "AppConfig"

    # Services (set during lifespan startup)
    opcua_manager: "OpcUaClientManager | None" = None
    polling_engine: "PollingEngine | None" = None
    influx_pool: "InfluxWriterPool | None" = None
    alert_manager: "AlertManager | None" = None
    watchdog: "WatchdogService | None" = None
    sqlite_writer_pool: Any = None
    alarm_checker: Any = None          # AlarmRuleChecker (active alarms for outputs)
    modbus_output: Any = None          # ModbusOutputService
    modbus_writer: Any = None          # ModbusWriteService (values written to devices)

    # Background task handles
    watchdog_task: asyncio.Task | None = None
    folder_scanner_task: asyncio.Task | None = None

    # Live status (updated by background services)
    server_status: dict[str, ServerStatus] = field(default_factory=dict)
    influx_status: dict[str, InfluxTargetStatus] = field(default_factory=dict)
    sqlite_status: dict[str, Any] = field(default_factory=dict)
    active_alarms: list[Alarm] = field(default_factory=list)
    # Alarm rules just saved with quiet setup: rule id → when (see AlarmRuleChecker)
    alarm_quiet_setup: dict[str, datetime] = field(default_factory=dict)

    def add_alarm(self, level: str, source: str, message: str, link: str = "",
                  subject: str = "", incident: bool | None = None) -> None:
        """An Event on the dashboard, also stored for the incident statistics.
        subject: the rule or connection it is about (default: from source);
        incident: counts in the statistics (default: level warning or error)."""
        from app import events_store
        events_store.add_event(level, source, subject or self._subject(source), message, incident)
        self.active_alarms.append(Alarm(
            timestamp=datetime.now(timezone.utc),
            level=level,
            source=source,
            message=message,
            link=link,
        ))
        # Keep only the last 100 alarms
        if len(self.active_alarms) > 100:
            self.active_alarms = self.active_alarms[-100:]

    def _subject(self, source: str) -> str:
        """Display name for sources like "opcua:<server id>" or "influx:<target id>"."""
        kind, _, oid = source.partition(":")
        groups = {"opcua": self.config.servers.servers, "influx": self.config.influxdb.targets,
                  "sqlite": self.config.sqlite.targets}.get(kind)
        for item in groups or ():
            if item.id == oid:
                return item.display_name
        return source
