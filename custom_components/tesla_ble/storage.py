"""Persistent storage for keys and sessions, backed by Home Assistant's Store."""

from __future__ import annotations

import base64
import hashlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

import tesla_ble

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


class _DurableStore(Store[dict[str, str]]):
    async def _async_write_data(self, data: dict[str, Any]) -> None:
        try:
            await super()._async_write_data(data)
        except (WriteError, SerializationError) as err:
            # Store normally logs and swallows these; pairing must not proceed.
            raise HomeAssistantError("Could not persist Tesla BLE credentials") from err


class TeslaStore(tesla_ble.StorageAdapter):
    """StorageAdapter over HA's Store (base64 in JSON).

    The C++ side calls load/save/remove synchronously from the event loop
    thread; writes update an in-memory dict immediately and persist in the
    background. The manager awaits async_flush before sending a newly staged
    private key to the vehicle; synchronous save acceptance is not durability.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        super().__init__()
        self._store = _DurableStore(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}", private=True, atomic_writes=True)
        self._data: dict[str, str] = {}
        self._dirty = True

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if data is None:
            # HA also returns None after moving a broken JSON file aside.
            # Retrying setup must not turn that into a first-time pairing.
            if await self._store.hass.async_add_executor_job(self._has_storage_file):
                raise HomeAssistantError("Tesla BLE storage is unreadable. Restore it from a backup")
            data = {}
        if not isinstance(data, dict):
            raise HomeAssistantError("Invalid Tesla BLE storage. Restore it from a backup")
        if "private_key" not in data and any(
            key in data for key in ("paired_key", "key_rejected", "session_vcsec", "session_infotainment")
        ):
            raise HomeAssistantError("Paired Tesla BLE key is missing. Restore it from a backup")
        self._data = data

    def _has_storage_file(self) -> bool:
        path = Path(self._store.path)
        return path.exists() or any(path.parent.glob(f"{path.name}.corrupt.*"))

    async def async_flush(self) -> None:
        if not self._dirty:
            return
        data = dict(self._data)
        await self._store.async_save(data)
        self._dirty = self._data != data

    async def async_remove(self) -> None:
        await self._store.async_remove()
        self._data.clear()
        self._dirty = False

    def load(self, key: str) -> bytes | None:
        if key not in self._data:
            return None
        try:
            return base64.b64decode(self._data[key], validate=True)
        except (ValueError, TypeError) as err:
            if key in ("private_key", "energy", "energy_ac"):
                raise HomeAssistantError(f"Could not decode Tesla BLE {key}. Restore it from a backup") from err
            _LOGGER.warning("Corrupt stored value for %s, ignoring", key)
            return None

    def key_id(self) -> bytes | None:
        """Return the identifier used to tie pairing evidence to this key."""
        key = self.load("private_key")
        return hashlib.sha256(key).hexdigest().encode() if key else None

    def save(self, key: str, data: bytes) -> bool:
        if key in ("session_vcsec", "session_infotainment") and (key_id := self.key_id()):
            # Vehicle persists sessions only after HMAC/status verification.
            self.save("paired_key", key_id)
        value = base64.b64encode(data).decode("ascii")
        if self._data.get(key) == value:
            return True
        self._data[key] = value
        self._schedule_save()
        return True

    def remove(self, key: str) -> bool:
        existed = self._data.pop(key, None) is not None
        if existed:
            self._schedule_save()
        return existed

    def _schedule_save(self) -> None:
        self._dirty = True
        self._store.async_delay_save(lambda: dict(self._data), 1)
