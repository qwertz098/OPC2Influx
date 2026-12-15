"""
Configuration models and persistence for OpcUA_2_InfluxDB.

All config is stored in YAML files inside CONFIG_DIR (default: /config).
Writes are atomic: temp file + os.replace().
${ENV_VAR} references in string values are resolved from os.environ at load time.
"""
from __future__ import annotations

import os
import re
from datetime import datetime
import uuid
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field, field_validator

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ENV_RE = re.compile(r"\$\{([^}]+)\}")


def resolve_env(value: Any) -> Any:
    """Recursively replace ${VAR} placeholders with environment values.

    Unresolved placeholders (VAR not set) are left as literal "${VAR}" text —
    use resolve_env_strict() where a missing env var must be surfaced as an error
    (e.g. resolving credentials right before an outgoing connection).
    """
    if isinstance(value, str):
        def _sub(m: re.Match) -> str:
            return os.environ.get(m.group(1), m.group(0))
        return _ENV_RE.sub(_sub, value)
    if isinstance(value, dict):
        return {k: resolve_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env(v) for v in value]
    return value


class UnresolvedEnvVarError(ValueError):
    """Raised when a ${VAR} placeholder could not be resolved from the environment."""


def resolve_env_strict(value: str) -> str:
    """Like resolve_env(), but raises UnresolvedEnvVarError if any ${VAR} placeholder
    in `value` names an environment variable that isn't actually set.

    Use this immediately before using a secret (e.g. an API token) to connect to an
    external service, so a missing env var fails loudly instead of silently sending
    the literal "${VAR}" text as the credential.
    """
    missing = sorted({m.group(1) for m in _ENV_RE.finditer(value) if m.group(1) not in os.environ})
    if missing:
        names = ", ".join(missing)
        raise UnresolvedEnvVarError(
            f"Environment variable(s) not set: {names}. Set them in the process "
            f"environment (Docker -e / .env, or export before starting the app), "
            f"or switch this field back to a direct value."
        )
    return resolve_env(value)


def apply_name_strips(name: str, strips: list[str]) -> str:
    """Remove each strip string from the start of name if it matches, then clean up separators."""
    for s in strips:
        if s and name.startswith(s):
            name = name[len(s):].lstrip("./")
    return name


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# libyaml writes a large subscriptions.yaml about ten times faster than the pure
# Python emitter; saving runs on the event loop, where seconds stall all polling
_YAML_DUMPER = getattr(yaml, "CDumper", yaml.Dumper)


def _save_yaml(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    text = yaml.dump(data, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())        # on disk before the rename: a power cut leaves the old or the new file
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# OPC UA Server config
# ---------------------------------------------------------------------------

class ServerAuth(BaseModel):
    type: Literal["anonymous", "username", "certificate"] = "anonymous"
    username: str = ""
    password: str = ""
    certificate_path: str = ""
    private_key_path: str = ""


class ServerPollingDefaults(BaseModel):
    interval_ms: int = 1000
    write_mode: Literal["always", "on_change", "on_change_absolute", "on_change_relative"] = "on_change"
    threshold: float = 0.0
    heartbeat_interval_seconds: int = 60   # 0 = disabled


class ServerStaticTag(BaseModel):
    key: str
    value: str


class ModbusViewSegment(BaseModel):
    """A block of registers shown on the server's Register view (commissioning):
    read while the page is open, never recorded."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = ""
    area: Literal["coil", "discrete", "input", "holding"] = "holding"
    start: int = 0                   # protocol address, 0-based
    count: int = 10
    format: Literal["dec", "int", "hex", "bin", "float"] = "dec"   # default of the block
    formats: dict[str, str] = {}     # address → format, where a register differs
    unit_id: Optional[int] = None    # None = server default
    every_ms: Optional[int] = None   # own read rate of the block; None = the page's


class ModbusServerSettings(BaseModel):
    """Modbus TCP connection (ServerConfig.protocol == "modbus"; endpoint_url = modbus-tcp://host:port)."""
    unit_id: int = 1                 # default unit / slave id of the registers
    timeout_ms: int = 2000
    order: Literal["ABCD", "CDAB", "BADC", "DCBA"] = "ABCD"   # default byte / word order
    max_registers: int = 125         # per read request (some devices accept fewer)
    max_gap: int = 10                # unused registers read along to save requests
    # Function used when the app writes to the device (Outputs): "auto" = 0x06 / 0x05
    # for one value and 0x10 / 0x0F for several, "multiple" = always 0x10 / 0x0F,
    # "single" = always 0x06 / 0x05 (one request per register / coil)
    write_function: Literal["auto", "single", "multiple"] = "auto"
    view_segments: list[ModbusViewSegment] = []   # Register view, see ModbusViewSegment
    # How the pages count addresses: 0 = protocol addresses, 1 = first register is 1
    # (as many manuals do). Display and input only: stored addresses stay 0-based.
    address_base: Literal[0, 1] = 0


class ServerConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    display_name: str
    protocol: Literal["opcua", "modbus"] = "opcua"
    endpoint_url: str
    security_mode: Literal["None", "Sign", "SignAndEncrypt"] = "None"
    security_policy: str = "Basic256Sha256"
    auth: ServerAuth = Field(default_factory=ServerAuth)
    reconnect_interval_seconds: int = 10
    session_timeout_ms: int = 30000
    enabled: bool = True
    polling_defaults: ServerPollingDefaults = Field(default_factory=ServerPollingDefaults)
    static_tags: list[ServerStaticTag] = []
    bool_as_int: bool = False
    name_strip_prefixes: list[str] = []
    # OPC UA request size: nodes per Read / Browse request; 0 = what the server
    # reports (OperationLimits), else 100 (see app/opcua/limits.py)
    max_nodes_per_read: int = 0
    max_nodes_per_browse: int = 0
    modbus: ModbusServerSettings = Field(default_factory=ModbusServerSettings)


class ServersConfig(BaseModel):
    servers: list[ServerConfig] = []


# ---------------------------------------------------------------------------
# Subscription config
# ---------------------------------------------------------------------------

class InfluxTagConfig(BaseModel):
    key: str
    value_type: Literal["static", "node_attr"] = "static"
    value: str = ""          # used when value_type == "static"
    attr: str = ""           # used when value_type == "node_attr": NodeId|BrowseName|DisplayName|Description


class SubscriptionInfluxConfig(BaseModel):
    measurement: str = "opcua_value"
    field_name: str = "value"
    tags: list[InfluxTagConfig] = []


class PollingConfig(BaseModel):
    interval_ms: int = 1000
    write_mode: Literal["always", "on_change", "on_change_absolute", "on_change_relative"] = "on_change"
    threshold: float = 0.0
    heartbeat_interval_seconds: int = 60   # 0 = disabled; force write even if no change


class SubTagActivation(BaseModel):
    tag_id: str
    active: bool = True


class ModbusPointConfig(BaseModel):
    """Where a subscription of a Modbus server reads its value."""
    area: Literal["coil", "discrete", "input", "holding"] = "holding"
    address: int = 0                 # protocol address, 0-based
    data_type: Literal["bool", "int16", "uint16", "int32", "uint32", "float32",
                       "int64", "uint64", "float64"] = "uint16"
    order: Literal["", "ABCD", "CDAB", "BADC", "DCBA"] = ""    # "" = server default
    bit: Optional[int] = None        # 0..15: one bit of a register (bool)
    scale: float = 1.0
    offset: float = 0.0
    unit_id: Optional[int] = None    # None = server default

    def node_id(self) -> str:
        """Unique, readable key of the point (SubscriptionConfig.node_id)."""
        from app.modbus.codec import AREA_SHORT, AREAS
        key = f"{AREA_SHORT[self.area]}{self.address}"
        if not AREAS[self.area][1]:
            key += f".{self.bit}" if self.bit is not None else f":{self.data_type}"
            if self.order and self.bit is None:
                key += f":{self.order}"
        if self.scale != 1 or self.offset != 0:
            key += f"*{self.scale:g}" + (f"{self.offset:+g}" if self.offset else "")
        if self.unit_id is not None:
            key += f"@{self.unit_id}"
        return key


class SubscriptionConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    server_id: str
    node_id: str
    browse_path: str = ""
    display_name: str = ""
    influxdb: SubscriptionInfluxConfig = Field(default_factory=SubscriptionInfluxConfig)
    polling: PollingConfig = Field(default_factory=PollingConfig)
    enabled: bool = True
    active_tags: list[SubTagActivation] = []
    source_folder_id: str = ""   # non-empty = managed by a DynamicFolderConfig
    # Switched off by hand: the folder scanner leaves it off (it re-enables only
    # what it disabled itself because the node had vanished)
    manually_disabled: bool = False
    modbus: Optional[ModbusPointConfig] = None   # set for subscriptions of a Modbus server


class SubscriptionsConfig(BaseModel):
    subscriptions: list[SubscriptionConfig] = []


# ---------------------------------------------------------------------------
# InfluxDB targets config
# ---------------------------------------------------------------------------

class BatchConfig(BaseModel):
    size: int = 500
    flush_interval_ms: int = 1000
    max_retries: int = 3             # unused (kept so old configs load): a failed batch is retried until
                                     # the target counts as down, then with back-off; failover takes over


class HistoryBucketConfig(BaseModel):
    """A bucket with downsampled copies of the main bucket's values (same
    measurements and fields, written by an InfluxDB task). History reads long
    ranges from it instead of the main bucket."""
    bucket: str
    resolution_seconds: int = 60     # one value per … seconds
    retention_days: float = 0        # how far back it reaches; 0 = forever
    since: str = ""                  # YYYY-MM-DD: holds values from this day on ("" = always had them)


_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "y": 365 * 86400}


def _duration_seconds(text: str) -> int:
    """"90s", "15m", "1h", "30d", "1y" → seconds; a bare number is seconds."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdwy]?)\s*", text.lower())
    if not m:
        raise ValueError(f"'{text.strip()}' is not a duration (e.g. 1m, 15m, 365d)")
    return int(float(m.group(1)) * _DURATION_UNITS[m.group(2) or "s"])


def parse_history_buckets(text: str) -> list[HistoryBucketConfig]:
    """One bucket per line: name, resolution[, retention][, since YYYY-MM-DD] —
    e.g. "medium, 1m, 365d" or "archive, 15m, since 2026-12-03" (no retention =
    forever; since = the bucket has values from that day on only)."""
    out = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if not parts[0]:
            continue
        since = ""
        if parts[-1].lower().startswith("since"):
            since = parts.pop()[5:].strip()
            try:
                datetime.strptime(since, "%Y-%m-%d")
            except ValueError:
                raise ValueError(f"'{line.strip()}': since needs a date like 2026-12-03") from None
        if len(parts) < 2 or len(parts) > 3:
            raise ValueError(f"'{line.strip()}': expected name, resolution[, retention]")
        resolution = _duration_seconds(parts[1])
        if resolution < 1:
            raise ValueError(f"'{line.strip()}': the resolution must be at least 1 s")
        keep = _duration_seconds(parts[2]) / 86400 if len(parts) == 3 and parts[2] else 0
        out.append(HistoryBucketConfig(bucket=parts[0], resolution_seconds=resolution, retention_days=keep,
                                       since=since))
    return out


def _duration_text(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds)}s"


def history_buckets_text(buckets: list[HistoryBucketConfig]) -> str:
    """The form text parse_history_buckets() reads."""
    return "\n".join(
        f"{b.bucket}, {_duration_text(b.resolution_seconds)}"
        + (f", {_duration_text(b.retention_days * 86400)}" if b.retention_days else "")
        + (f", since {b.since}" if b.since else "")
        for b in buckets)


INFLUX_TYPES = ("boolean", "integer", "unsigned", "float", "string")


class FieldTypeFix(BaseModel):
    """How to write a field whose type in InfluxDB differs from what arrives
    (field type conflict): "convert" turns each value into the stored type,
    "separate" writes values of another type to their own field (value_int, ...)."""
    measurement: str
    field: str
    action: Literal["convert", "separate"] = "convert"
    stored_type: Literal["boolean", "integer", "unsigned", "float", "string"] = "float"


class InfluxTargetConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    display_name: str = "InfluxDB"
    url: str = "http://localhost:8086"
    token: str = ""
    org: str = "myorg"
    bucket: str = "opcua"
    mode: Literal["always", "failover"] = "always"
    priority: int = 1
    enabled: bool = True
    type_suffix: bool = False   # Append _bool/_float/_integer/_string to field name to avoid schema conflicts
    field_fixes: list[FieldTypeFix] = []   # per field, see FieldTypeFix
    auto_convert_conflicts: bool = True    # a new field type conflict adds a "convert" fix by itself
    batch: BatchConfig = Field(default_factory=BatchConfig)
    # History: how far back the bucket above reaches (0 = no limit) and buckets
    # with downsampled copies for ranges that are longer or older
    history_raw_days: float = 0
    history_buckets: list[HistoryBucketConfig] = []


AUTO_CONVERT_ENV = "INFLUX_AUTO_CONVERT"


def auto_convert_env() -> bool | None:
    """INFLUX_AUTO_CONVERT for all targets: True / False, None when not set (or not readable)."""
    raw = os.environ.get(AUTO_CONVERT_ENV, "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return None


def auto_convert_enabled(target: "InfluxTargetConfig") -> bool:
    """Whether a new field type conflict of this target is converted by itself: the
    environment variable wins over the setting of the target."""
    env = auto_convert_env()
    return target.auto_convert_conflicts if env is None else env


def set_field_fix(target: InfluxTargetConfig, measurement: str, field: str, action: str,
                  stored_type: str) -> None:
    """Add the fix for one field of a target, replacing an earlier one for it."""
    target.field_fixes = [f for f in target.field_fixes
                          if (f.measurement, f.field) != (measurement, field)]
    target.field_fixes.append(FieldTypeFix(measurement=measurement, field=field, action=action,
                                           stored_type=stored_type))


class InfluxDBConfig(BaseModel):
    targets: list[InfluxTargetConfig] = []


# ---------------------------------------------------------------------------
# Alerts / watchdog config
# ---------------------------------------------------------------------------

class WatchdogConfig(BaseModel):
    check_interval_seconds: int = 30
    connection_loss_alert_delay_seconds: int = 60
    recovery_alert: bool = True


class SmtpConfig(BaseModel):
    enabled: bool = True   # master switch — False suppresses all outgoing email
    host: str = ""
    port: int = 587
    tls: bool = True
    username: str = ""
    password: str = ""
    from_address: str = ""
    to_addresses: list[str] = []


SMTP_ENV_KEYS = {
    "host":         "SMTP_HOST",
    "port":         "SMTP_PORT",
    "tls":          "SMTP_TLS",
    "username":     "SMTP_USERNAME",
    "password":     "SMTP_PASSWORD",
    "from_address": "SMTP_FROM",
    "to_addresses": "SMTP_TO",
}


def smtp_env_overrides() -> dict:
    """Return a dict of SmtpConfig field → raw env value for every set SMTP env var."""
    result = {}
    for field, var in SMTP_ENV_KEYS.items():
        val = os.environ.get(var, "").strip()
        if val:
            result[field] = val
    return result


def effective_smtp(smtp: SmtpConfig) -> SmtpConfig:
    """Copy of `smtp` with env overrides and ${VAR} placeholders applied — never persist it."""
    eff = SmtpConfig(**resolve_env(smtp.model_dump()))
    overrides = smtp_env_overrides()
    if "host" in overrides:
        eff.host = overrides["host"]
    if "port" in overrides:
        eff.port = int(overrides["port"])
    if "tls" in overrides:
        eff.tls = overrides["tls"].lower() in ("true", "1", "yes")
    if "username" in overrides:
        eff.username = overrides["username"]
    if "password" in overrides:
        eff.password = overrides["password"]
    if "from_address" in overrides:
        eff.from_address = overrides["from_address"]
    if "to_addresses" in overrides:
        eff.to_addresses = [a.strip() for a in overrides["to_addresses"].split(",") if a.strip()]
    return eff


class AlertsConfig(BaseModel):
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)


# ---------------------------------------------------------------------------
# Central tags config
# ---------------------------------------------------------------------------

class CentralTagConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str
    short_name: str
    key: str                        # InfluxDB / SQL tag key
    is_dynamic: bool = False
    static_value: str = ""          # used when not dynamic
    relative_path: str = ""         # used when dynamic, e.g. "./tagName" or "../../Sub/tag"
    default_active: bool = False


class TagsConfig(BaseModel):
    tags: list[CentralTagConfig] = []


# ---------------------------------------------------------------------------
# SQLite targets config
# ---------------------------------------------------------------------------

def resolve_data_path(file_path: str) -> str:
    """Resolve a configured SQLite path against APP_DATA_DIR (default ``data``).

    Absolute paths are kept. Relative ones are placed in the data directory so
    that in Docker they land on the ``/data`` volume instead of the container's
    own filesystem; a leading ``data/`` (the historic default) is not repeated.
    """
    p = Path(file_path)
    if p.is_absolute():
        return str(p)
    if p.parts and p.parts[0] == "data":
        p = Path(*p.parts[1:])
    return str(Path(os.environ.get("APP_DATA_DIR", "data")) / p)


class SQLiteTargetConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    display_name: str = "SQLite Log"
    file_path: str = "data/opcua_log.db"
    write_interval_seconds: int = 60
    keep_days: int = 0               # rows older than this are deleted hourly (0 = kept forever)
    enabled: bool = True

    @property
    def path(self) -> str:
        """Filesystem location of ``file_path`` (see resolve_data_path)."""
        return resolve_data_path(self.file_path)


class SQLiteConfig(BaseModel):
    targets: list[SQLiteTargetConfig] = []


# ---------------------------------------------------------------------------
# Alarm rules config
# ---------------------------------------------------------------------------

class AlarmHistorySignalConfig(BaseModel):
    subscription_id: str
    unit: str = ""


class AlarmHistoryConfig(BaseModel):
    """Values around the alarm, sent with its e-mail as a table and CSV file.
    The alarm signal is always included; ``signals`` are the extra ones."""
    enabled: bool = False
    signals: list[AlarmHistorySignalConfig] = []
    pre_seconds: int = 60
    post_seconds: int = 30
    step_seconds: int = 1


class AlarmRuleConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = ""
    subscription_id: str = ""
    condition: Literal["<", "=", ">", "<>"] = ">"
    threshold: str = "0"        # "1.5" or "true"/"false" for booleans
    enabled: bool = True
    cooldown_seconds: int = 300
    alert_delay_seconds: int = 0  # condition must hold for this many seconds before firing
    latch: bool = False           # True = fire once on rising edge, re-arm only after condition clears
    send_email: bool = True       # False = log alarm only, skip email
    # Quiet setup: if the condition is already met when the rule is saved,
    # edited or enabled, that counts as already reported (no alert, no mail)
    quiet_setup: bool = True
    history: AlarmHistoryConfig = Field(default_factory=AlarmHistoryConfig)


class AlarmRulesConfig(BaseModel):
    rules: list[AlarmRuleConfig] = []


# ---------------------------------------------------------------------------
# Stale-value watchdog rules — alert when a subscribed signal's value does
# not change within a configurable time window. Rule-per-signal, same shape
# as alarm rules, rather than one global on/off switch.
# ---------------------------------------------------------------------------

class StaleWatchdogRuleConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = ""
    subscription_id: str = ""
    window_ms: int = 1000   # same choices as PollingConfig.interval_ms
    enabled: bool = True
    suppress_on_disconnect: bool = True  # skip while the server is down — the
                                          # connectivity Watchdog already alerts for that
    send_email: bool = True


class StaleWatchdogConfig(BaseModel):
    rules: list[StaleWatchdogRuleConfig] = []


# ---------------------------------------------------------------------------
# Dynamic folder subscriptions
# ---------------------------------------------------------------------------

class DynamicFolderConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    server_id: str
    folder_node_id: str
    folder_browse_path: str
    display_name: str = ""
    rescan_interval_seconds: int = 300
    enabled: bool = True
    tag_ids: list[str] = []         # central tags active on all subscriptions of this folder


class DynamicFoldersConfig(BaseModel):
    folders: list[DynamicFolderConfig] = []


# ---------------------------------------------------------------------------
# Saved chart views
# ---------------------------------------------------------------------------

class SavedChartConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str
    signals: list[dict] = []        # [{server_id, node_id, path, name, color, label}]
    interval_ms: int = 1000
    max_time_seconds: int = 3600
    log_time_mode: bool = False
    auto_scale_mode: bool = False   # left Y axis: scale to the data instead of from zero
    auto_scale_right: bool = False  # the same for the right Y axis
    y_min: Optional[float] = None   # fixed Y axis limits; None = automatic
    y_max: Optional[float] = None
    y2_min: Optional[float] = None  # right Y axis (signals with "axis": "R")
    y2_max: Optional[float] = None
    shaded: bool = False            # fill the area under each line
    multipliers: dict[str, float] = {}
    history_range_seconds: int = 0  # History tab: relative range ("last N s"), 0 = none
    created_at: str = ""


class SavedChartsConfig(BaseModel):
    configs: list[SavedChartConfig] = []


# Scalar OPC UA data types the app can actually write to InfluxDB/SQLite
# (matches app/opcua/browser.py's _DATATYPE_NAMES). Structs, arrays, and other
# non-scalar types are never subscribable via dynamic folders regardless of
# this setting, since their type name won't appear in this list.
DYNAMIC_FOLDER_TYPE_CHOICES = [
    "Boolean", "SByte", "Byte", "Int16", "UInt16", "Int32", "UInt32",
    "Int64", "UInt64", "Float", "Double", "String", "DateTime",
]


class AppSettingsConfig(BaseModel):
    site_name: str = ""
    # Which scalar data types dynamic folder watchers auto-subscribe to.
    # Default excludes DateTime — the poller can't write datetime values today,
    # so subscribing to them would just create permanently-silent subscriptions.
    # Default also excludes String — numeric/boolean I/O is the common case for
    # auto-discovery; string signals are usually intentional and best added explicitly.
    dynamic_folder_allowed_types: list[str] = Field(default_factory=lambda: [
        "Boolean", "SByte", "Byte", "Int16", "UInt16", "Int32", "UInt32",
        "Int64", "UInt64", "Float", "Double",
    ])


# ---------------------------------------------------------------------------
# Periodic e-mail reports
# ---------------------------------------------------------------------------

class ReportSignalConfig(BaseModel):
    subscription_id: str
    # gauge = trend value: time-weighted mean, min, max (optionally the integral
    #         value × hours, stored as "energy" e.g. power → energy)
    # counter = counter reading at the period end and the change since the last report
    # event   = on/off signal (e.g. an error bit): rising edges and time active
    kind: Literal["gauge", "counter", "event"] = "gauge"
    edge: Literal["rising", "falling"] = "rising"   # event: which edges are counted
    unit: str = ""                  # shown after the values, e.g. kW
    energy: bool = False            # gauge only: also report the integral value × hours
    energy_factor: float = 1.0      # value·h × factor, e.g. 0.001 for W → kWh
    energy_unit: str = ""           # unit of the integral, e.g. kWh, m³


class ReportConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = "Report"
    enabled: bool = True
    daily: bool = True
    weekly: bool = False
    monthly: bool = False
    recipients: list[str] = []
    signals: list[ReportSignalConfig] = []


class ReportsConfig(BaseModel):
    send_time: str = "00:15"                     # HH:MM after the end of a period
    timezone: Literal["local", "utc"] = "local"  # period boundaries: machine time or UTC
    reports: list[ReportConfig] = []


# ---------------------------------------------------------------------------
# Reference tables: characteristic values captured on demand
# ---------------------------------------------------------------------------

class ReferenceSignalConfig(BaseModel):
    subscription_id: str
    unit: str = ""


class ReferenceTriggerConfig(BaseModel):
    """Automatic capture when a condition becomes true (like an alarm rule)."""
    enabled: bool = False
    subscription_id: str = ""
    condition: Literal["<", "=", ">", "<>"] = ">"
    threshold: str = "0"            # number, or true / false
    delay_seconds: int = 0          # condition must hold this long before it triggers
    pre_seconds: int = 0            # rows before the trigger (from a buffer in memory)
    post_seconds: int = 0           # rows after the trigger
    keep_events: int = 0            # automatic captures kept per table, oldest deleted first (0 = all)
    step_seconds: int = 1           # spacing of pre / post rows


class ReferenceTableConfig(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = "Reference"
    signals: list[ReferenceSignalConfig] = []   # = the columns of the table
    trigger: ReferenceTriggerConfig = Field(default_factory=ReferenceTriggerConfig)


class ReferenceTablesConfig(BaseModel):
    tables: list[ReferenceTableConfig] = []


# ---------------------------------------------------------------------------
# Aggregate app config
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Outputs: values published by the app (outputs.yaml)
# ---------------------------------------------------------------------------

_MB_TYPES = Literal["bool", "int16", "uint16", "int32", "uint32", "float32", "int64", "uint64", "float64"]


class OutputPointConfig(BaseModel):
    """One entry of the app's Modbus register map.

    kind value:    a subscription's latest value, read-only for clients
    kind alarm:    1 while an alarm rule's condition holds (coil / discrete input)
    kind received: a register clients write into; optionally recorded
    """
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    kind: Literal["value", "alarm", "received"] = "value"
    source_id: str = ""              # subscription id (value) or alarm rule id (alarm)
    name: str = ""                   # received: name / measurement; else optional label
    enabled: bool = True
    area: Literal["holding", "input", "coil", "discrete"] = "holding"
    address: int = 0                 # 0-based
    data_type: _MB_TYPES = "float32"
    order: Literal["", "ABCD", "CDAB", "BADC", "DCBA"] = ""    # "" = server order
    scale: float = 1.0               # register = value × scale (received: value = register / scale)
    status_address: Optional[int] = None   # discrete input that is 1 while the value is valid
    record: bool = False             # received: write the values to InfluxDB


class ModbusServerOutputConfig(BaseModel):
    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = Field(default=5020, ge=0, le=65535)   # 0: any free port
    order: Literal["ABCD", "CDAB", "BADC", "DCBA"] = "ABCD"
    writable: bool = True            # clients may write the "received" registers
    update_ms: int = 1000


class ModbusWriteConfig(BaseModel):
    """A value written to an external Modbus device (a Modbus server on the Servers page)."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    kind: Literal["value", "alarm"] = "value"
    source_id: str = ""              # subscription id (value) or alarm rule id (alarm)
    server_id: str = ""              # Modbus server (Servers page) whose connection is used
    enabled: bool = True
    area: Literal["holding", "coil"] = "holding"
    address: int = 0                 # 0-based
    data_type: _MB_TYPES = "float32"
    order: Literal["", "ABCD", "CDAB", "BADC", "DCBA"] = ""    # "" = the server's order
    scale: float = 1.0               # register = value × scale
    unit_id: Optional[int] = None    # None = the server's unit id
    status_address: Optional[int] = None   # coil on the device: 1 while the value is valid


class ModbusWritesConfig(BaseModel):
    enabled: bool = False            # master switch: nothing is written while off
    resend_seconds: int = 60         # also write unchanged values this often (0 = only on change)
    targets: list[ModbusWriteConfig] = []


OUTPUT_TILES = ("modbus_server", "modbus_write", "mqtt_write")


class OutputsConfig(BaseModel):
    # Tiles shown on the Outputs page, in order; None = from what is configured
    tiles: Optional[list[str]] = None
    modbus_server: ModbusServerOutputConfig = Field(default_factory=ModbusServerOutputConfig)
    points: list[OutputPointConfig] = []
    modbus_writes: ModbusWritesConfig = Field(default_factory=ModbusWritesConfig)

    def shown_tiles(self) -> list[str]:
        if self.tiles is not None:
            return [t for t in self.tiles if t in OUTPUT_TILES]
        out = []
        if self.modbus_server.enabled or self.points:
            out.append("modbus_server")
        if self.modbus_writes.enabled or self.modbus_writes.targets:
            out.append("modbus_write")
        return out


class AppConfig(BaseModel):
    servers: ServersConfig = Field(default_factory=ServersConfig)
    subscriptions: SubscriptionsConfig = Field(default_factory=SubscriptionsConfig)
    influxdb: InfluxDBConfig = Field(default_factory=InfluxDBConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    tags: TagsConfig = Field(default_factory=TagsConfig)
    sqlite: SQLiteConfig = Field(default_factory=SQLiteConfig)
    alarm_rules: AlarmRulesConfig = Field(default_factory=AlarmRulesConfig)
    stale_watchdog: StaleWatchdogConfig = Field(default_factory=StaleWatchdogConfig)
    saved_charts: SavedChartsConfig = Field(default_factory=SavedChartsConfig)
    dynamic_folders: DynamicFoldersConfig = Field(default_factory=DynamicFoldersConfig)
    app_settings: AppSettingsConfig = Field(default_factory=AppSettingsConfig)
    reports: ReportsConfig = Field(default_factory=ReportsConfig)
    references: ReferenceTablesConfig = Field(default_factory=ReferenceTablesConfig)
    outputs: OutputsConfig = Field(default_factory=OutputsConfig)


# ---------------------------------------------------------------------------
# Load / save functions
# ---------------------------------------------------------------------------

def _load_model(cls, path: Path):
    return cls(**_load_yaml(path)) if path.exists() else cls()


def load_config(config_dir: Path) -> AppConfig:
    config_dir.mkdir(parents=True, exist_ok=True)
    d = config_dir
    return AppConfig(
        servers=_load_model(ServersConfig, d / "servers.yaml"),
        subscriptions=_load_model(SubscriptionsConfig, d / "subscriptions.yaml"),
        influxdb=_load_model(InfluxDBConfig, d / "influxdb.yaml"),
        alerts=_load_model(AlertsConfig, d / "alerts.yaml"),
        tags=_load_model(TagsConfig, d / "tags.yaml"),
        sqlite=_load_model(SQLiteConfig, d / "sqlite_targets.yaml"),
        alarm_rules=_load_model(AlarmRulesConfig, d / "alarm_rules.yaml"),
        stale_watchdog=_load_model(StaleWatchdogConfig, d / "stale_watchdog.yaml"),
        saved_charts=_load_model(SavedChartsConfig, d / "saved_charts.yaml"),
        dynamic_folders=_load_model(DynamicFoldersConfig, d / "dynamic_folders.yaml"),
        app_settings=_load_model(AppSettingsConfig, d / "app_settings.yaml"),
        reports=_load_model(ReportsConfig, d / "reports.yaml"),
        references=_load_model(ReferenceTablesConfig, d / "reference_tables.yaml"),
        outputs=_load_model(OutputsConfig, d / "outputs.yaml"),
    )


def save_outputs(config: OutputsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "outputs.yaml", config.model_dump())


def save_references(config: ReferenceTablesConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "reference_tables.yaml", config.model_dump())


def save_reports(config: ReportsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "reports.yaml", config.model_dump())


def save_app_settings(config: AppSettingsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "app_settings.yaml", config.model_dump())


def save_servers(config: ServersConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "servers.yaml", config.model_dump())


def save_subscriptions(config: SubscriptionsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "subscriptions.yaml", config.model_dump())




def save_influxdb(config: InfluxDBConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "influxdb.yaml", config.model_dump())


def save_alerts(config: AlertsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "alerts.yaml", config.model_dump())


def save_tags(config: TagsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "tags.yaml", config.model_dump())


def save_sqlite(config: SQLiteConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "sqlite_targets.yaml", config.model_dump())


def save_alarm_rules(config: AlarmRulesConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "alarm_rules.yaml", config.model_dump())


def save_stale_watchdog(config: StaleWatchdogConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "stale_watchdog.yaml", config.model_dump())


def save_saved_charts(config: SavedChartsConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "saved_charts.yaml", config.model_dump())


def save_dynamic_folders(config: DynamicFoldersConfig, config_dir: Path) -> None:
    _save_yaml(config_dir / "dynamic_folders.yaml", config.model_dump())
