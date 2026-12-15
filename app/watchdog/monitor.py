"""
WatchdogService — monitors OPC UA and InfluxDB connections, triggers alerts.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from app.state import RuntimeState

logger = logging.getLogger(__name__)


class WatchdogService:
    RETRY_SECONDS = 300           # a failed mail is sent again after this

    def __init__(self, state: RuntimeState) -> None:
        self._state = state
        self._disconnect_since: dict[str, datetime] = {}
        # Mails that failed (SMTP error): key → (subject, body, time of the next try)
        self._unsent: dict[str, tuple[str, str, datetime]] = {}

    async def _mail(self, key: str, subject: str, body: str, now: datetime) -> None:
        """Send a watchdog mail; the watchdog keeps its own state, so no mail cooldown.
        A mail that fails is tried again every RETRY_SECONDS until it is sent."""
        alert_mgr = self._state.alert_manager
        if alert_mgr is None:
            return
        if await alert_mgr.send_alert(key=key, subject=subject, body=body, cooldown=0):
            self._unsent.pop(key, None)
        else:
            self._unsent[key] = (subject, body, now + timedelta(seconds=self.RETRY_SECONDS))

    async def _retry_unsent(self, now: datetime) -> None:
        for key, (subject, body, due) in list(self._unsent.items()):
            if now >= due:
                await self._mail(key, subject, body, now)

    async def run(self) -> None:
        while True:
            try:
                interval = max(5, self._state.config.alerts.watchdog.check_interval_seconds)
                await asyncio.sleep(interval)
                await self._check()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.error("Watchdog error: %s", exc)

    async def _check(self) -> None:
        alert_mgr = self._state.alert_manager
        cfg = self._state.config.alerts.watchdog
        delay = timedelta(seconds=cfg.connection_loss_alert_delay_seconds)
        now = datetime.now(timezone.utc)
        await self._retry_unsent(now)

        # Check the servers (OPC UA and Modbus)
        for srv in self._state.config.servers.servers:
            if not srv.enabled:
                self._disconnect_since.pop(f"opcua:{srv.id}", None)    # re-enabled: the delay starts anew
                continue
            status = self._state.server_status.get(srv.id)
            if status is None:
                continue

            key = f"opcua:{srv.id}"       # kept for both protocols: existing alarm keys stay valid
            kind = "Modbus" if srv.protocol == "modbus" else "OPC UA"
            if not status.connected:
                if key not in self._disconnect_since:
                    self._disconnect_since[key] = now
                elif now - self._disconnect_since[key] >= delay:
                    if alert_mgr and not status.alerted:
                        status.alerted = True
                        await self._mail(
                            key,
                            f"Connection lost: {srv.display_name}",
                            f"{kind} server '{srv.display_name}' ({srv.endpoint_url}) "
                            f"has been unreachable since {self._disconnect_since[key].isoformat()}.\n"
                            f"Last error: {status.last_error}\n"
                            f"Reconnect attempts: {status.reconnect_attempts}",
                            now,
                        )
                        self._state.add_alarm("error", key, f"{kind} connection lost: {srv.display_name}")
            else:
                if key in self._disconnect_since:
                    del self._disconnect_since[key]
                if status.alerted:
                    self._unsent.pop(key, None)           # the loss mail is out of date now
                if status.alerted and cfg.recovery_alert:
                    await self._mail(f"{key}:recovery", f"Connection restored: {srv.display_name}",
                                     f"{kind} server '{srv.display_name}' is back online at {now.isoformat()}.",
                                     now)
                    status.alerted = False
                    self._state.add_alarm("info", key, f"{kind} connection restored: {srv.display_name}")

        # Check InfluxDB targets
        for target in self._state.config.influxdb.targets:
            if not target.enabled:
                continue
            status = self._state.influx_status.get(target.id)
            if status is None:
                continue

            key = f"influx:{target.id}"
            if not status.connected and status.consecutive_failures >= 5:
                if alert_mgr and not status.alerted:
                    status.alerted = True
                    await self._mail(
                        key,
                        f"InfluxDB write failures: {target.display_name}",
                        f"InfluxDB target '{target.display_name}' ({target.url}) "
                        f"has {status.consecutive_failures} consecutive write failures.\n"
                        f"Last error: {status.last_error}",
                        now,
                    )
                    self._state.add_alarm("error", key, f"InfluxDB unavailable: {target.display_name}")
            elif status.connected and status.alerted:
                self._unsent.pop(key, None)
                if cfg.recovery_alert:
                    await self._mail(f"{key}:recovery", f"InfluxDB recovered: {target.display_name}",
                                     f"InfluxDB target '{target.display_name}' is writing successfully again.",
                                     now)
                status.alerted = False
                self._state.add_alarm("info", key, f"InfluxDB recovered: {target.display_name}")
