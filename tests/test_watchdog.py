"""Unit tests for watchdog alert hysteresis."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.alerting.smtp import AlertManager, COOLDOWN_SECONDS
from app.config import SmtpConfig


def _mgr_with_mock() -> tuple:
    """Return (AlertManager, sent_list) with SMTP configured and _send mocked."""
    mgr = AlertManager(SmtpConfig(host="smtp.test.local", to_addresses=["test@test.com"]))
    sent = []

    async def mock_send(subject, body, **kw):
        sent.append(subject)

    mgr._send = mock_send
    return mgr, sent


@pytest.mark.asyncio
async def test_alert_suppressed_within_cooldown():
    mgr, sent = _mgr_with_mock()
    await mgr.send_alert("test_key", "First alert", "body")
    await mgr.send_alert("test_key", "Second alert - should be suppressed", "body")
    assert len(sent) == 1  # only first goes through


@pytest.mark.asyncio
async def test_alert_sent_after_cooldown():
    mgr, sent = _mgr_with_mock()
    # Fake that last sent was COOLDOWN_SECONDS + 1 ago
    from datetime import timezone
    past = datetime.now(timezone.utc) - timedelta(seconds=COOLDOWN_SECONDS + 1)
    mgr._last_sent["test_key2"] = past
    await mgr.send_alert("test_key2", "Should send", "body")
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_no_smtp_config_does_not_raise():
    # Empty host/to_addresses → should log a warning, not raise
    mgr = AlertManager(SmtpConfig(host="", to_addresses=[]))
    await mgr.send_alert("k", "subject", "body")


@pytest.mark.asyncio
async def test_different_keys_not_suppressed():
    mgr, sent = _mgr_with_mock()
    await mgr.send_alert("key_a", "Alert A", "body")
    await mgr.send_alert("key_b", "Alert B", "body")
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_connection_alert_names_the_protocol():
    """A Modbus server is not called "OPC UA server" in the alert mail and the alarm list."""
    from types import SimpleNamespace as NS

    from app.config import AppConfig, ServerConfig
    from app.watchdog.monitor import WatchdogService

    cfg = AppConfig()
    cfg.alerts.watchdog.connection_loss_alert_delay_seconds = 0
    cfg.servers.servers = [
        ServerConfig(id="mb", display_name="wago mb", protocol="modbus", endpoint_url="modbus-tcp://10.0.0.5:502"),
        ServerConfig(id="ua", display_name="wago", endpoint_url="opc.tcp://10.0.0.5:4840"),
    ]
    mails, alarms = [], []

    async def send_alert(key, subject, body, cooldown=None):
        mails.append(body)
        return True

    def status():
        return NS(connected=False, alerted=False, last_error="refused", reconnect_attempts=3)

    state = NS(config=cfg, alert_manager=NS(send_alert=send_alert), influx_status={},
               server_status={"mb": status(), "ua": status()},
               add_alarm=lambda level, key, text: alarms.append(text))
    svc = WatchdogService(state)
    await svc._check()            # notes the time of the loss
    await svc._check()            # delay 0: alerts
    assert mails[0].startswith("Modbus server 'wago mb' (modbus-tcp://10.0.0.5:502)")
    assert mails[1].startswith("OPC UA server 'wago' (opc.tcp://10.0.0.5:4840)")
    assert alarms[:2] == ["Modbus connection lost: wago mb", "OPC UA connection lost: wago"]
    for s in state.server_status.values():
        s.connected = True
    await svc._check()
    assert mails[2].startswith("Modbus server 'wago mb' is back online")
    assert "Modbus connection restored: wago mb" in alarms
