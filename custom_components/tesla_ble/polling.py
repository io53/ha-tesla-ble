"""Vehicle poll cadence, bounded passive refreshes and per-group diagnostics."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

import tesla_ble

from .const import (
    CONF_INFOTAINMENT_POLL_INTERVAL_ACTIVE,
    CONF_INFOTAINMENT_POLL_INTERVAL_AWAKE,
    CONF_INFOTAINMENT_SLEEP_TIMEOUT,
    DEFAULT_INFOTAINMENT_POLL_INTERVAL_ACTIVE,
    DEFAULT_INFOTAINMENT_POLL_INTERVAL_AWAKE,
    DEFAULT_INFOTAINMENT_SLEEP_TIMEOUT,
)

if TYPE_CHECKING:
    from .storage import TeslaStore

PROBE_WINDOW_SECONDS = 180
REFRESH_COOLDOWN_SECONDS = 660

# Infotainment data arrives on the current poll cadence; the vehicle status
# arrives from VCSEC, and update state only refreshes on demand.
INFOTAINMENT_STATES = (
    "charge_state",
    "climate_state",
    "closures_state",
    "drive_state",
    "tire_pressure_state",
)
TELEMETRY_STATES = ("vehicle_status", "software_update_state", *INFOTAINMENT_STATES)
POLL_STATE_NAMES = {
    "VCSEC Poll": "vehicle_status",
    "Charge State Poll": "charge_state",
    "Climate State Poll": "climate_state",
    "Drive State Poll": "drive_state",
    "Closures State Poll": "closures_state",
    "Tire Pressure Poll": "tire_pressure_state",
    "Software Update Poll": "software_update_state",
}


class PollSchedule:
    """Track when to collect telemetry independently of BLE transport and commands."""

    def __init__(self, store: TeslaStore, options: Mapping[str, Any]) -> None:
        self._store = store
        self.refresh_pending = False
        self._probe_pending = False
        self._last_genuine_activity: float | None = None
        self._decision: dict[str, Any] = {}
        self._attempts: dict[str, dict[str, Any]] = {}
        self.last_error: str | None = None
        self.policy = tesla_ble.InfotainmentPollPolicy()
        self.policy.set_awake_interval_ms(
            options.get(CONF_INFOTAINMENT_POLL_INTERVAL_AWAKE, DEFAULT_INFOTAINMENT_POLL_INTERVAL_AWAKE) * 1000
        )
        self.policy.set_active_interval_ms(
            options.get(CONF_INFOTAINMENT_POLL_INTERVAL_ACTIVE, DEFAULT_INFOTAINMENT_POLL_INTERVAL_ACTIVE) * 1000
        )
        self.policy.set_sleep_timeout_ms(
            options.get(CONF_INFOTAINMENT_SLEEP_TIMEOUT, DEFAULT_INFOTAINMENT_SLEEP_TIMEOUT) * 1000
        )

    def start(self, now_ms: int) -> None:
        # A reload is not evidence of activity. Start backed off, allowing only
        # the bounded initial probe until live activity is actually observed.
        self.policy.update((now_ms - self.policy.sleep_timeout_ms - 1) & 0xFFFFFFFF, False, False, False)
        self.policy.on_poll(now_ms)

    def record_activity(self, now: float) -> None:
        """Only live activity or a successful user action restarts idle timing."""
        self._last_genuine_activity = now
        self.policy.reset()

    def request_passive_refresh(self) -> None:
        """Coalesce adverts/links; persist the budget so reloads cannot renew it."""
        saved = self._store.load("passive_refresh_at")
        try:
            last = dt_util.parse_datetime(saved.decode()) if saved else None
            elapsed = (dt_util.utcnow() - last).total_seconds() if last else None
        except ValueError, TypeError, UnicodeError:
            elapsed = None
        if elapsed is not None and 0 <= elapsed < REFRESH_COOLDOWN_SECONDS:
            return
        self._store.save("passive_refresh_at", dt_util.utcnow().isoformat().encode())
        self._probe_pending = True

    def cancel_probes(self, now_ms: int) -> None:
        self.policy.begin_probe_window(now_ms, 0)
        self._probe_pending = False
        self.refresh_pending = False

    def observe_status(self, now_ms: int, *, awake: bool, woke: bool) -> None:
        if not awake:
            self.cancel_probes(now_ms)
            return
        if woke and not self._probe_pending:
            self.request_passive_refresh()
        if self._probe_pending:
            self.policy.begin_probe_window(now_ms, PROBE_WINDOW_SECONDS * 1000)
            self._probe_pending = False
            self.refresh_pending = True

    def infotainment_due(self, now_ms: int, *, asleep: bool, charging: bool, sentry: bool) -> bool:
        if asleep:
            # Unknown or stale status must cancel an active window, but a
            # pending probe still needs its first status after connection.
            self.policy.begin_probe_window(now_ms, 0)
            self.refresh_pending = False
        decision = self.policy.update(now_ms, asleep, charging, sentry)
        self._decision = {
            "effective_interval_seconds": decision["interval_ms"] / 1000,
            "idle_backoff": decision["wake_policy"] == tesla_ble.WakePolicy.NO_WAKE_SKIP and not asleep,
            "asleep": asleep,
            "charging": charging,
            "sentry": sentry,
            "probe_window": self.policy.probe_window_active(now_ms) and not asleep,
            "automatic_wake_policy": "NO_WAKE_SKIP",
        }
        return not asleep and (self.refresh_pending or self.policy.should_poll(now_ms, decision["interval_ms"]))

    def mark_pending(self, states: tuple[str, ...]) -> None:
        self._attempts.update({state: {"outcome": "pending"} for state in states})

    def on_result(self, name: str, result: tesla_ble.CommandResult) -> None:
        if state := POLL_STATE_NAMES.get(name):
            attempt = self._attempts.setdefault(state, {})
            attempt.update(
                outcome=result.outcome,
                reason=result.terminal_reason,
                error=result.error_message,
                completed_at=dt_util.utcnow().isoformat(),
            )

    def diagnostics(
        self,
        now: float,
        observed_at: Mapping[str, datetime],
        fresh: Callable[[str], bool],
        available: Callable[[str], bool],
    ) -> dict[str, Any]:
        """Do not confuse a queued request, a cached value and an observation."""
        utcnow = dt_util.utcnow()
        return {
            "decision": self._decision,
            "probe_window": self.policy.probe_window_active(int(now * 1000) & 0xFFFFFFFF),
            "genuine_activity_age_seconds": (
                now - self._last_genuine_activity if self._last_genuine_activity is not None else None
            ),
            "last_error": self.last_error,
            "groups": {
                state: {
                    "observation_age_seconds": (
                        max(0, (utcnow - observed_at[state]).total_seconds()) if state in observed_at else None
                    ),
                    "fresh": fresh(state),
                    "available": available(state),
                    "poll": self._attempts.get(state),
                }
                for state in TELEMETRY_STATES
            },
        }
