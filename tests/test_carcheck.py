"""Offline CLI completion and credential safety checks."""

import asyncio
import stat
from types import SimpleNamespace

import pytest
from conftest import TEST_PRIVATE_KEY_PEM
from test_manager import VIN, FakeGattClient

from scripts import carcheck


@pytest.fixture
def cli(sim, monkeypatch, tmp_path):
    class Client(FakeGattClient):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            await self.disconnect()

    client = Client(sim)

    def connect(device, disconnected_callback):
        client._on_disconnect = disconnected_callback
        return client

    async def find(*args):
        return SimpleNamespace(address="AA:BB:CC:DD:EE:FF")

    monkeypatch.setattr(carcheck, "STATE_DIR", tmp_path)
    monkeypatch.setattr(carcheck, "find_device", find)
    monkeypatch.setattr(carcheck, "BleakClient", connect)
    args = SimpleNamespace(
        vin=VIN,
        address=None,
        scan_timeout=1,
        timeout=5.0,
        scan=False,
        debug=False,
        pair=False,
        poll=False,
        wake=False,
        lock=False,
        unlock=False,
        charging=None,
        amps=None,
        limit=None,
    )
    return client, args


@pytest.mark.parametrize("timeout, expected", [(5.0, 0), (0.01, 1)])
async def test_pair_waits_for_result_and_timeout_fails(cli, monkeypatch, tmp_path, timeout, expected):
    client, args = cli
    args.pair = True
    args.timeout = timeout
    requested_roles = []
    pair = carcheck.tesla_ble.Vehicle.pair

    def record_pair(vehicle, role, callback):
        requested_roles.append(role)
        return pair(vehicle, role, callback)

    monkeypatch.setattr(carcheck.tesla_ble.Vehicle, "pair", record_pair)
    assert await carcheck.run(args) == expected
    assert requested_roles == [carcheck.tesla_ble.KeysRole.DRIVER]
    assert not client.is_connected
    assert stat.S_IMODE((tmp_path / f"carcheck-{VIN}.json").stat().st_mode) == 0o600


@pytest.mark.parametrize("outcome", ["success", "failed", "sleeping", "stalled"])
async def test_cli_requires_complete_poll(cli, sim, monkeypatch, tmp_path, capsys, outcome):
    client, args = cli
    storage = carcheck.FileStorage(tmp_path / f"carcheck-{VIN}.json")
    assert storage.save("private_key", TEST_PRIVATE_KEY_PEM.encode() + b"\x00")
    if outcome == "sleeping":
        sim.set_sleeping(True)
    elif outcome == "failed":
        args.poll = True
        write = carcheck.QueueAdapter.write
        set_callback = carcheck.tesla_ble.Vehicle.set_charge_state_callback
        fail_next = False

        def observe_charge(vehicle, callback):
            def receive(state):
                nonlocal fail_next
                fail_next = True
                callback(state)

            set_callback(vehicle, receive)

        def fail_climate(adapter, data):
            nonlocal fail_next
            if fail_next:
                fail_next = False
                return False
            return write(adapter, data)

        monkeypatch.setattr(carcheck.tesla_ble.Vehicle, "set_charge_state_callback", observe_charge)
        monkeypatch.setattr(carcheck.QueueAdapter, "write", fail_climate)
    elif outcome == "stalled":
        args.timeout = 0.3

        async def stall(*args, **kwargs):
            await asyncio.Event().wait()

        client.write_gatt_char = stall

    code = await asyncio.wait_for(carcheck.run(args), 10)
    output = capsys.readouterr()
    assert not client.is_connected
    assert code == (0 if outcome == "success" else 1)
    if outcome == "failed":
        assert '"charge_state"' in output.out and '"climate_state"' not in output.out
        assert "Climate State Poll failed" in output.err
        assert "Missing climate_state" in output.err
    elif outcome == "sleeping":
        assert "vehicle_asleep" in output.err
    elif outcome == "stalled":
        assert "timeout" in output.err


def test_cli_storage_keeps_previous_key_on_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    store = carcheck.FileStorage(path)
    assert store.save("private_key", b"old")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(carcheck.os, "replace", fail)
    assert not store.save("private_key", b"new")
    assert store.load("private_key") == b"old"
    assert carcheck.FileStorage(path).load("private_key") == b"old"
