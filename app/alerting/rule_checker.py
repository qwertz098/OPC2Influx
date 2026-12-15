"""
AlarmRuleChecker — evaluates threshold-based alarm rules every second.

A rule with a value history keeps the values of its signals in a ring buffer.
When it fires, the rows before it and the alarm row are stored and the Event
is listed at once with a link to them; the rows after the alarm follow, then
the e-mail (if on) carries all of them. While those rows are collected the rule is not evaluated, so the
next alarm needs the usual latch / cooldown logic after that.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from app.alerting.smtp import send_detached
from app.history_buffer import RingBuffer, side_rows, snapshot

if TYPE_CHECKING:
    from app.config import AlarmRuleConfig
    from app.state import RuntimeState

logger = logging.getLogger(__name__)


def _as_bool(raw) -> bool:
    if isinstance(raw, (bool, int, float)):
        return bool(raw)
    return str(raw).strip().lower() in ("true", "1", "yes")


def parse_threshold(text: str) -> str:
    """A threshold as stored: a number ("80.5"; a decimal comma "80,5" is
    accepted) or true / false. ValueError for anything else."""
    t = str(text).strip()
    if t.lower() in ("true", "false"):
        return t.lower()
    if t.count(",") == 1 and "." not in t:
        t = t.replace(",", ".")
    number = float(t)                       # ValueError for text, also "nan" / "inf" below
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(text)
    return t


def _evaluate(raw, condition: str, threshold_str: str) -> bool:
    """Return True if the alarm condition is met.

    Booleans count as 1 (true) and 0 (false), so a bool signal works with a
    threshold of true/false as well as 1/0, and with every condition:
    "> 0", "= true" and "<> false" all fire while the signal is true.
    """
    t = threshold_str.strip().lower()

    if t in ("true", "false"):
        # Bool threshold: any non-zero number or "true"/"1"/"yes" counts as true
        num_thresh = 1.0 if t == "true" else 0.0
        num_val = 1.0 if _as_bool(raw) else 0.0
    else:
        try:
            num_thresh = float(parse_threshold(t))
            if isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
                num_val = 1.0 if raw.strip().lower() == "true" else 0.0
            else:
                num_val = float(raw)   # bool → 1.0 / 0.0
        except (TypeError, ValueError):
            return False

    if condition == "<":
        return num_val < num_thresh
    if condition == ">":
        return num_val > num_thresh
    if condition == "=":
        return num_val == num_thresh
    if condition == "<>":
        return num_val != num_thresh
    return False


QUIET_SETUP_WINDOW = timedelta(minutes=10)   # how long a saved rule waits for its first value


class AlarmRuleChecker:
    CHECK_INTERVAL = 1.0  # seconds

    def __init__(self) -> None:
        self.last_triggered: dict[str, datetime] = {}
        self.condition_was_active: dict[str, bool] = {}   # latch: was condition True last tick
        self.condition_since: dict[str, datetime] = {}    # alert delay: when condition first became True
        self.pending: set[str] = set()                     # came back within the cooldown, not yet alerted
        self.history = RingBuffer()                        # values before an alarm, per rule
        self.busy: set[str] = set()                        # rules collecting rows after an alarm
        self._tasks: set[asyncio.Task] = set()

    async def run(self, state: "RuntimeState") -> None:
        while True:
            try:
                await asyncio.sleep(self.CHECK_INTERVAL)
                await self.tick(state)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.error("AlarmRuleChecker error: %s", exc)

    def is_active(self, rule: "AlarmRuleConfig", now: datetime | None = None) -> bool:
        """True while the rule's condition holds and has held for its delay
        (published as a coil by the Modbus output)."""
        since = self.condition_since.get(rule.id)
        if not rule.enabled or since is None:
            return False
        now = now or datetime.now(timezone.utc)
        return (now - since).total_seconds() >= rule.alert_delay_seconds

    @staticmethod
    def history_signals(rule: "AlarmRuleConfig") -> list[tuple[str, str]]:
        """(subscription_id, unit): the alarm signal first, then the extra ones."""
        out = [(rule.subscription_id, "")]
        for sig in rule.history.signals:
            if sig.subscription_id and sig.subscription_id not in (x[0] for x in out):
                out.append((sig.subscription_id, sig.unit))
        return out

    @staticmethod
    def has_history(rule: "AlarmRuleConfig") -> bool:
        return rule.enabled and rule.history.enabled

    async def tick(self, state: "RuntimeState", now: datetime | None = None) -> None:
        """Check every enabled rule once against the latest polled values."""
        if not state.polling_engine:
            return
        with_history = {r.id for r in state.config.alarm_rules.rules if self.has_history(r)}
        for rule_id in self.history.owners():               # history switched off, rule removed
            if rule_id not in with_history:
                self.history.forget(rule_id)
        if not any(r.enabled for r in state.config.alarm_rules.rules):
            return
        tick_now = now or datetime.now(timezone.utc)   # one time per tick: buffer and alarm row match

        last_values = state.polling_engine.live_values()
        last_triggered = self.last_triggered
        condition_was_active = self.condition_was_active
        condition_since = self.condition_since

        for rule in state.config.alarm_rules.rules:
            if not rule.enabled:
                continue
            if rule.id in with_history:
                h = rule.history
                self.history.sample(rule.id, tick_now, state,
                                    self.history_signals(rule), h.pre_seconds, h.step_seconds)
            raw = last_values.get(rule.subscription_id)
            if raw is None:
                continue

            condition_met = _evaluate(raw, rule.condition, rule.threshold)
            now = tick_now
            sub = next(
                (s for s in state.config.subscriptions.subscriptions
                 if s.id == rule.subscription_id),
                None,
            )
            label = rule.name or (sub.display_name if sub else rule.subscription_id)

            # Quiet setup: first check after the rule was saved / enabled.
            # A condition that is already met counts as reported: latch
            # waits until it clears, repeat until the cooldown has passed.
            saved_at = state.alarm_quiet_setup.pop(rule.id, None)
            if saved_at is not None and condition_met and now - saved_at < QUIET_SETUP_WINDOW:
                condition_since.setdefault(rule.id, now)
                condition_was_active[rule.id] = True
                last_triggered[rule.id] = now
                state.add_alarm("info", "alarm",
                                f"{label}: condition already met when the rule was saved "
                                f"({raw} {rule.condition} {rule.threshold}), no alert sent",
                                subject=label)
                continue

            # Track how long condition has been continuously True (alert delay)
            if condition_met:
                if rule.id not in condition_since:
                    condition_since[rule.id] = now
            else:
                condition_since.pop(rule.id, None)
                condition_was_active[rule.id] = False  # re-arm latch
                self.pending.discard(rule.id)
                continue

            # Alert delay: condition must hold for alert_delay_seconds before firing
            if rule.alert_delay_seconds > 0:
                since = condition_since.get(rule.id, now)
                if (now - since).total_seconds() < rule.alert_delay_seconds:
                    continue

            # Rows after the last alarm are being collected: the condition is
            # tracked above (Modbus alarm output, latch), but no new alarm yet.
            # A new occurrence meanwhile is listed and alerted afterwards like
            # one within the cooldown.
            if rule.id in self.busy:
                if not condition_was_active.get(rule.id, False):
                    condition_was_active[rule.id] = True
                    self.pending.add(rule.id)
                    state.add_alarm("info", "alarm",
                                    f"{label}: {raw} {rule.condition} {rule.threshold} again while the "
                                    f"value history of the last alarm is collected, no alert sent",
                                    subject=label, incident=True)
                continue

            # Cooldown applies to both modes: after an alert the rule stays
            # quiet this long. A new occurrence meanwhile (condition came
            # back) is listed under Events without an alert; if the condition
            # still holds when the cooldown is over, the alert follows then.
            was_active = condition_was_active.get(rule.id, False)
            condition_was_active[rule.id] = True
            prev = last_triggered.get(rule.id)
            if prev and (now - prev).total_seconds() < rule.cooldown_seconds:
                if not was_active:
                    self.pending.add(rule.id)
                    state.add_alarm("info", "alarm",
                                    f"{label}: {raw} {rule.condition} {rule.threshold} again within "
                                    f"the cooldown ({rule.cooldown_seconds} s), no alert sent",
                                    subject=label, incident=True)
                continue
            if rule.latch and was_active and rule.id not in self.pending:
                continue  # already fired; wait for condition to clear

            self.pending.discard(rule.id)
            last_triggered[rule.id] = now
            msg = f"{label}: {raw} {rule.condition} {rule.threshold}"

            logger.warning("Alarm triggered: %s", msg)

            if rule.id in with_history:
                await self._history_alarm(state, rule, label, msg, now)
                continue
            state.add_alarm("warning", "alarm", msg, subject=label)
            if state.alert_manager and rule.send_email:
                await send_detached(self._tasks, state.alert_manager.send_alert(
                    key=f"alarm:{rule.id}",
                    subject=f"Alarm: {label}",
                    body=msg,
                    cooldown=0,   # latch / cooldown of the rule decided already
                ))

    async def _history_alarm(self, state: "RuntimeState", rule: "AlarmRuleConfig",
                             label: str, msg: str, now: datetime) -> None:
        """Rows before the alarm and the alarm row are stored now, with the
        Event linking to them; the rows after it and the e-mail follow in a task."""
        from app.alerting import history_store
        signals = self.history_signals(rule)
        rows = [(ts, round((ts - now).total_seconds(), 1), vals) for ts, vals in self.history.before(rule.id, now)]
        rows.append((now, 0.0, snapshot(state, signals)))
        title = f"Alarm {now.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}: {msg}"
        step = max(1, rule.history.step_seconds)
        after = side_rows(rule.history.post_seconds, step)
        link = ""
        try:
            hid = history_store.create(rule.id, now, title, rows, complete=not after)
            link = f"/alarm-history/{hid}"
        except Exception as exc:
            hid = None
            logger.error("Alarm %s: storing the value history failed: %s", rule.id, exc)
        state.add_alarm("warning", "alarm", msg, link=link, subject=label)
        self.busy.add(rule.id)
        task = asyncio.create_task(self._finish_history(
            state, rule.id, label, title, signals, rows, now, step, after, hid, rule.send_email))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _finish_history(self, state: "RuntimeState", rule_id: str, label: str, title: str,
                              signals: list[tuple[str, str]], rows: list, t0: datetime,
                              step: int, after: int, hid: int | None, send_email: bool) -> None:
        from app.alerting import history_store
        from app.alerting.history_mail import render
        try:
            for k in range(1, after + 1):
                due = t0 + timedelta(seconds=k * step)
                await asyncio.sleep(max(0.0, (due - datetime.now(timezone.utc)).total_seconds()))
                rows.append((due, float(k * step), snapshot(state, signals)))
            if hid is not None and after:
                history_store.finish(hid, rows)
            if send_email and state.alert_manager:
                text, html, csv_text = render(rows, title)
                await state.alert_manager.send_alert(
                    key=f"alarm:{rule_id}", subject=f"Alarm: {label}", body=text, html=html,
                    attachments=[(f"alarm_{t0.astimezone().strftime('%Y%m%d_%H%M%S')}.csv", csv_text)],
                    cooldown=0,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Alarm %s: value history failed: %s", rule_id, exc)
        finally:
            self.busy.discard(rule_id)
