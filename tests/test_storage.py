"""Credential durability and permissions using HA's real filesystem writer."""

import stat
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import storage
from homeassistant.util.file import WriteError

from custom_components.tesla_ble.storage import TeslaStore

REAL_WRITE = storage.Store._async_write_data
REAL_LOAD = storage.Store._async_load
REAL_REMOVE = storage.Store.async_remove


async def test_quarantined_store_is_not_a_new_install(hass, tmp_path, monkeypatch):
    """HA moves malformed JSON aside. Keep refusing to overwrite it on retries."""
    hass.config.config_dir = str(tmp_path)
    store = TeslaStore(hass, "damaged")
    path = Path(store._store.path)
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"version":1,"data":')
    with monkeypatch.context() as patches:
        patches.setattr(storage.Store, "_async_load", REAL_LOAD)
        with pytest.raises(HomeAssistantError, match="Restore"):
            await store.async_load()
        assert not path.exists()
        assert len(list(path.parent.glob(f"{path.name}.corrupt.*"))) == 1
        with pytest.raises(HomeAssistantError, match="Restore"):
            await TeslaStore(hass, "damaged").async_load()
        path.write_text('{"version":1,"data":{"polling":"MA=="}}')
        restored = TeslaStore(hass, "damaged")
        await restored.async_load()
        assert restored.load("polling") == b"0"


async def test_credentials_are_private_atomic_and_write_failures_surface(hass, tmp_path, monkeypatch):
    with monkeypatch.context() as patches:
        patches.setattr(storage.Store, "_async_write_data", REAL_WRITE)
        patches.setattr(storage.Store, "_async_load", REAL_LOAD)
        patches.setattr(storage.Store, "async_remove", REAL_REMOVE)
        await check_credentials(hass, tmp_path, patches)


async def check_credentials(hass, tmp_path, monkeypatch):
    hass.config.config_dir = str(tmp_path)
    store = TeslaStore(hass, "credentials")
    await store.async_load()
    assert store.save("private_key", b"old key")
    await store.async_flush()
    path = Path(store._store.path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    original = path.read_bytes()

    def fail_write(*args, **kwargs):
        raise WriteError("disk full")

    with monkeypatch.context() as patches:
        patches.setattr(storage, "write_utf8_file_atomic", fail_write)
        store.save("private_key", b"new key")
        with pytest.raises(HomeAssistantError, match="persist"):
            await store.async_flush()
    assert path.read_bytes() == original
    await store.async_flush()
    reloaded = TeslaStore(hass, "credentials")
    await reloaded.async_load()
    assert reloaded.load("private_key") == b"new key"
    await store.async_remove()
    assert not path.exists()
