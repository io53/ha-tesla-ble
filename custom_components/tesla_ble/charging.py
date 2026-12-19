"""Charging readings and persistent battery-side and AC energy counters."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .storage import TeslaStore

# Match the reset threshold of Home Assistant's total_increasing statistics.
ENERGY_RESET_RATIO = 0.9
# Bound estimates between sparse charging samples. A longer gap across
# link loss or a change to/from zero power starts a fresh baseline.
AC_ENERGY_MAX_GAP_SECONDS = 300


def charger_power_w(state: dict[str, Any]) -> float | None:
    """Return derived watts, or reported watts when derived fields are absent."""
    derived = "charger_power_w" in state
    value = state.get("charger_power_w" if derived else "charger_power")
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return value if derived else value * 1000


def charge_current_setting(state: dict[str, Any]) -> float | None:
    """Return the charge current the car applies where it is now.

    The car remembers a charge current per charging location and reports the
    one in force as charge_current_request; charging_amps is the last value
    set by command, wherever that was. Fall back to it when the car does not
    report a request.
    """
    request = state.get("charge_current_request")
    value = request if request is not None else state.get("charging_amps")
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


class ChargingEnergy:
    """Track cumulative readings without carrying a power sample across restarts."""

    def __init__(self, store: TeslaStore) -> None:
        self._store = store
        self.total = 0.0
        self.ac_total = 0.0
        self.tracking_since: str | None = None
        self._last_session: float | None = None
        self._last_power: float | None = None
        self._interrupted = False

    def restore(self) -> None:
        """Validate both stored counters before the manager permits any writes."""
        saved_energy = self._store.load("energy")
        if saved_energy is not None:
            try:
                energy = json.loads(saved_energy)
                total, last = energy["total"], energy["last_session"]
                if (
                    not math.isfinite(total)
                    or total < 0
                    or (last is not None and (not math.isfinite(last) or last < 0))
                ):
                    raise ValueError("Invalid energy counter")
                self.total = total
                self._last_session = last
                self.tracking_since = energy["tracking_since"]
            except (ValueError, TypeError, KeyError) as err:
                raise HomeAssistantError(
                    "Could not restore Tesla BLE energy counter; stored data was preserved"
                ) from err
        saved_ac_energy = self._store.load("energy_ac")
        if saved_ac_energy is not None:
            try:
                total = json.loads(saved_ac_energy)["total"]
                if not math.isfinite(total) or total < 0:
                    raise ValueError("Invalid AC energy counter")
                self.ac_total = total
            except (ValueError, TypeError, KeyError) as err:
                raise HomeAssistantError(
                    "Could not restore Tesla BLE AC energy counter; stored data was preserved"
                ) from err

    def start(self) -> None:
        """Create a new baseline only after the manager has validated the key."""
        if self._store.load("energy") is None:
            self.tracking_since = dt_util.utcnow().isoformat()
            self._save_energy()

    def disconnected(self) -> None:
        """Mark the current sampling interval as interrupted."""
        self._interrupted = True

    def observe(self, state: dict[str, Any], elapsed: float) -> None:
        """Process a charge report and the seconds since the previous report."""
        session_energy = state.get("charge_energy_added")
        if isinstance(session_energy, (int, float)) and math.isfinite(session_energy) and session_energy >= 0:
            session_energy = round(session_energy, 2)
            if self._last_session is None:
                self._last_session = session_energy
            else:
                delta = round(session_energy - self._last_session, 2)
                if delta >= 0:
                    self.total = round(self.total + delta, 2)
                    self._last_session = session_energy
                elif session_energy < self._last_session * ENERGY_RESET_RATIO:
                    # New session: the meter restarted well below the previous reading.
                    # A >10% downward revision of an ended session could still
                    # double-count; BLE reports no session ID to distinguish it.
                    self.total = round(self.total + session_energy, 2)
                    self._last_session = session_energy
            self._save_energy()
        self._integrate_ac_energy(state, elapsed)

    def _integrate_ac_energy(self, state: dict[str, Any], elapsed: float) -> None:
        """Accumulate AC (wall-side) energy from the car's own power measurements."""
        power = charger_power_w(state)
        is_ac = state.get("charger_is_ac")
        if is_ac is None and "fast_charger_present" in state:
            is_ac = not state["fast_charger_present"]
        if power is None or (is_ac is not True and state.get("charger_power_source") != "disconnected"):
            self._last_power = None
            return
        if self._last_power is not None:
            continuous = not self._interrupted and self._last_power > 0 and power > 0
            if elapsed > 0 and (elapsed <= AC_ENERGY_MAX_GAP_SECONDS or continuous):
                area = (self._last_power + power) / 2 * min(elapsed, AC_ENERGY_MAX_GAP_SECONDS) / 3_600_000
                self.ac_total = round(self.ac_total + area, 4)
                self._save_ac_energy()
        self._last_power = power
        self._interrupted = False

    def _save_ac_energy(self) -> None:
        self._store.save("energy_ac", json.dumps({"total": self.ac_total}).encode())

    def _save_energy(self) -> None:
        self._store.save(
            "energy",
            json.dumps(
                {
                    "total": self.total,
                    "last_session": self._last_session,
                    "tracking_since": self.tracking_since,
                }
            ).encode(),
        )
