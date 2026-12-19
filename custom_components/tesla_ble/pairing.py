"""Pairing evidence and reauthentication state for a single vehicle."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .storage import TeslaStore


class PairingState:
    """Track whether the vehicle accepts the current key across reconnects and repairs."""

    def __init__(self, store: TeslaStore) -> None:
        self._store = store
        self.paired = False
        self.rejected = False
        self.repairing = False
        self.repair_rejection_seen = False

    def restore(self) -> None:
        self.rejected = self._store.load("key_rejected") == b"1"

    def sync(self, has_private_key: bool) -> bool:
        """Check evidence from a verified session and return whether pairing changed."""
        key_id = self._store.key_id() if has_private_key and not self.rejected else None
        confirmed = key_id is not None and self._store.load("paired_key") == key_id
        if self.paired == confirmed:
            return False
        self.paired = confirmed
        if confirmed:
            self._store.remove("key_rejected")
        return True

    def confirm(self) -> None:
        """Record a successful enrollment for this key."""
        key_id = self._store.key_id()
        if key_id is None:
            raise RuntimeError("Cannot confirm pairing without a vehicle key")
        self._store.save("paired_key", key_id)
        self._store.remove("key_rejected")
        self.rejected = False
        self.paired = True

    def forget_confirmation(self) -> None:
        self.paired = False
        self._store.remove("paired_key")

    def reject(self) -> bool:
        """Return whether a new rejection needs a reauthentication prompt."""
        if self.repairing:
            self.repair_rejection_seen = True
            return False
        if self.rejected:
            return False
        self.rejected = True
        self.forget_confirmation()
        self._store.save("key_rejected", b"1")
        return True

    def begin_repair(self) -> None:
        """Allow one probe while retaining the rejection on disk until confirmed."""
        self.repairing = True
        self.repair_rejection_seen = False
        self.rejected = False
        self.forget_confirmation()

    def end_repair(self) -> bool:
        """Return whether the manager must restore a rejection after this attempt."""
        self.repairing = False
        rejected = self.repair_rejection_seen or self._store.load("key_rejected") == b"1"
        self.repair_rejection_seen = False
        return not self.paired and rejected
