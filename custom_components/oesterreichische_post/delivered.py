"""Parcels in a final state, kept on disk so a restart does not fetch them again.

A delivered parcel's payload can never change, but the coordinator used to keep
it in memory only, so every Home Assistant restart asked Post about every
delivered parcel once more — up to fifty with a post.at account, which is also
what made Post answer ``HTTP 429``. This store remembers them instead.

What is stored is exactly what the coordinator already holds in memory: the
public tracking payload and, with an account, the extras gathered for it
(sender, recipient, description, photo). The e-mail of the account those extras
came from is stored next to them, so extras of one account are never shown for
another.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

DELIVERED_STORE_VERSION = 1
# Written a little after the poll that changed it, so a burst of changes is one
# write.
_SAVE_DELAY_SECONDS = 10


def _email_key(email: object) -> str | None:
    """Return the form of an e-mail address used to compare accounts."""
    return str(email).strip().lower() if email else None


class DeliveredStore:
    """The payloads of parcels that reached a final state, one file per entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialise the store for one config entry."""
        self._store: Store[dict[str, Any]] = Store(
            hass, DELIVERED_STORE_VERSION, f"{DOMAIN}.delivered.{entry_id}"
        )
        self._saved: tuple[frozenset[str], str | None] | None = None

    async def async_load(
        self, account_email: object = None
    ) -> dict[str, dict[str, Any]]:
        """Return ``{code: {"raw": payload, "account": extras | None}}``.

        ``account`` is ``None`` when the file was written for another account
        (or none), so the caller fetches the extras again rather than trusting
        someone else's.
        """
        data = await self._store.async_load()
        parcels = data.get("parcels") if isinstance(data, dict) else None
        if not isinstance(parcels, dict):
            return {}
        stored_email = _email_key(data.get("email")) if isinstance(data, dict) else None
        same_account = stored_email == _email_key(account_email)
        loaded: dict[str, dict[str, Any]] = {}
        for code, entry in parcels.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("raw"), dict):
                continue
            account = entry.get("account")
            loaded[str(code)] = {
                "raw": entry["raw"],
                "account": account
                if same_account and isinstance(account, dict)
                else None,
            }
        self._saved = (frozenset(loaded), _email_key(account_email))
        return loaded

    @callback
    def async_save(
        self, parcels: dict[str, dict[str, Any]], account_email: object = None
    ) -> None:
        """Write ``parcels`` unless the same codes were already written.

        A stored parcel is final, so only the set of codes (and the account the
        extras belong to) can change what is on disk.
        """
        marker = (frozenset(parcels), _email_key(account_email))
        if marker == self._saved:
            return
        self._saved = marker
        snapshot = {
            "email": _email_key(account_email),
            "parcels": {code: dict(entry) for code, entry in parcels.items()},
        }
        self._store.async_delay_save(lambda: snapshot, _SAVE_DELAY_SECONDS)

    async def async_remove(self) -> None:
        """Delete the file; used when the config entry is removed."""
        self._saved = None
        await self._store.async_remove()
