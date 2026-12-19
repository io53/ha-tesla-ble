"""Charge readings supplied by the vehicle and cached by Home Assistant."""

import pytest

from custom_components.tesla_ble.charging import charge_current_setting, charger_power_w


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"charge_current_request": 0, "charging_amps": 16}, 0),
        ({"charge_current_request": 10.0, "charging_amps": 9}, 10),
        ({"charge_current_request": None, "charging_amps": 10}, 10),
        ({"charger_actual_current": 9}, None),
    ],
)
def test_current_setting(state, expected):
    assert charge_current_setting(state) == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"charger_power": 11}, 11000),
        ({"charger_power": 11, "charger_power_w": 10950}, 10950),
        ({"charger_power": 11, "charger_power_w": None}, None),
        ({"charger_power_w": float("nan")}, None),
        ({"charger_power_w": -1}, None),
    ],
)
def test_power_reading(state, expected):
    assert charger_power_w(state) == expected
