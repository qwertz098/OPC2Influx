"""Cooldown applies to latch and repeat rules: a fault that comes and goes
quickly (commissioning) sends one alert, not one per occurrence."""
import asyncio
import types
from datetime import datetime, timedelta, timezone

import pytest

from app.alerting import rule_checker as RC
from app.config import AlarmRuleConfig

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Mail:
    def __init__(self):
        self.sent = []

    async def send_alert(self, key, subject, body, cooldown=None):
        self.sent.append(subject)


@pytest.fixture
def state(minimal_state):
    values = {"sub": 0.0}
    minimal_state.polling_engine = types.SimpleNamespace(live_values=lambda: dict(values))
    minimal_state.alert_manager = _Mail()
    minimal_state._values = values
    return minimal_state


def _rule(state, **kw):
    rule = AlarmRuleConfig(id="r1", name="High", subscription_id="sub", condition=">", threshold="1",
                           quiet_setup=False, **kw)
    state.config.alarm_rules.rules = [rule]


def _run(state, checker, pattern, start=0):
    """pattern: one value per second, starting at T0 + start."""
    async def go():
        for i, v in enumerate(pattern, start):
            state._values["sub"] = v
            await checker.tick(state, now=T0 + timedelta(seconds=i))
    asyncio.run(go())


@pytest.mark.parametrize("latch", [True, False])
def test_flapping_fault_alerts_once_within_the_cooldown(state, latch):
    _rule(state, latch=latch, cooldown_seconds=60)
    checker = RC.AlarmRuleChecker()
    _run(state, checker, [5, 0, 5, 0, 5, 0, 5, 0])
    assert state.alert_manager.sent == ["Alarm: High"]
    again = [a for a in state.active_alarms if "again within the cooldown (60 s)" in a.message]
    assert len(again) == 3                                   # each occurrence still listed


def test_latch_alerts_after_the_cooldown_if_still_active(state):
    _rule(state, latch=True, cooldown_seconds=5)
    checker = RC.AlarmRuleChecker()
    _run(state, checker, [5, 0, 5] + [5] * 6)                # came back at 2 s, still on at 5 s
    assert state.alert_manager.sent == ["Alarm: High", "Alarm: High"]
    assert checker.last_triggered["r1"] == T0 + timedelta(seconds=5)
    _run(state, checker, [5] * 10, 9)                         # stays on: latch, nothing more
    assert len(state.alert_manager.sent) == 2


def test_latch_no_late_alert_when_cleared_again(state):
    _rule(state, latch=True, cooldown_seconds=5)
    checker = RC.AlarmRuleChecker()
    _run(state, checker, [5, 0, 5, 0, 0, 0, 0, 0])
    assert state.alert_manager.sent == ["Alarm: High"]


def test_latch_alerts_at_once_after_the_cooldown(state):
    _rule(state, latch=True, cooldown_seconds=2)
    checker = RC.AlarmRuleChecker()
    _run(state, checker, [5, 0, 0, 5])
    assert state.alert_manager.sent == ["Alarm: High", "Alarm: High"]


def test_occurrences_within_the_cooldown_count_as_incidents(state):
    from app import events_store as ES
    _rule(state, latch=True, cooldown_seconds=60)
    _run(state, RC.AlarmRuleChecker(), [5, 0, 5, 0, 5])
    rows = list(ES._events)
    assert [(r[3], r[5]) for r in rows] == [("High", 1)] * 3
