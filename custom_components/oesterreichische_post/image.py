"""Image platform: the photo of the newest parcel that has one.

Post photographs a parcel at a distribution center, so a photo can exist while
the parcel is still on its way, not only after delivery. The entity shows the
newest photo among the active and the delivered parcels.

Only exists with a post.at account — the photo URL comes from the
authenticated per-parcel detail call. One entity with a fixed unique id rather
than one per parcel, so there is no per-parcel lifecycle to keep in step with
the sensors.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import quote

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import OesterreichischePostConfigEntry
from .coordinator import OesterreichischePostCoordinator
from .device import ATTRIBUTION, build_device_info
from .parcels import parse_iso

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OesterreichischePostConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the delivery-photo entity when an account is attached."""
    coordinator = entry.runtime_data.coordinator
    if coordinator.has_account:
        async_add_entities([OesterreichischePostParcelPhoto(hass, coordinator, entry)])


def _photo(parcel: dict) -> str | None:
    """Return the delivery photo URL carried by a normalised parcel, if any."""
    account = (parcel.get("raw") or {}).get("account") or {}
    return account.get("image_url") or None


def _fetchable(url: str | None) -> str | None:
    """Percent-encode a photo URL the way a browser would send it.

    Post's photo URLs contain raw ``|`` (``.../FMS|id|guid|PLC``). The server
    resets the connection when it receives them unescaped, which is exactly what
    Home Assistant's HTTP client sends, so the picture never loaded (seen
    2026-12-11). ``%7C`` is answered with the JPEG. ``%`` stays safe so an
    already-escaped URL is not escaped twice.
    """
    return quote(url, safe=":/?#&=%@+,;~") if url else None


def _photo_moment(parcel: dict) -> datetime:
    """When a parcel last moved: the newest of its events and its delivery."""
    raw = parcel.get("raw") or {}
    stamps = [
        parse_iso(event.get("timestamp"))
        for event in raw.get("sendungsEvents") or []
        if isinstance(event, dict)
    ]
    stamps.append(parse_iso(parcel.get("delivered_at")))
    return max((s for s in stamps if s), default=datetime.min.replace(tzinfo=UTC))


class OesterreichischePostParcelPhoto(
    CoordinatorEntity[OesterreichischePostCoordinator], ImageEntity
):
    """Photo of the parcel that moved most recently and has one."""

    _attr_has_entity_name = True
    _attr_translation_key = "parcel_photo"
    _attr_attribution = ATTRIBUTION

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: OesterreichischePostCoordinator,
        entry: OesterreichischePostConfigEntry,
    ) -> None:
        """Initialise the entity."""
        CoordinatorEntity.__init__(self, coordinator)
        ImageEntity.__init__(self, hass)
        # Not renamed with the entity: the unique id is what ties the entity
        # registry entry (and so every dashboard and automation) to it.
        self._attr_unique_id = f"{entry.entry_id}_delivery_photo"
        self._attr_device_info = build_device_info(entry)
        self._update_from_coordinator()

    def _newest_photo_parcel(self) -> dict | None:
        """The parcel with a photo that moved most recently, in transit or not."""
        candidates = [
            parcel
            for parcel in [*(self.coordinator.data or []), *self.coordinator.delivered]
            if _photo(parcel)
        ]
        return max(candidates, key=_photo_moment, default=None)

    def _update_from_coordinator(self) -> None:
        """Mirror the newest photo into the image entity's own attributes."""
        parcel = self._newest_photo_parcel()
        url = _fetchable(_photo(parcel)) if parcel else None
        if url != self._attr_image_url:
            self._attr_image_url = url
            # A new picture invalidates whatever the base class has cached.
            self._cached_image = None
            moment = _photo_moment(parcel) if parcel else None
            self._attr_image_last_updated = (
                moment if moment and moment.year > 1 else None
            )
        self._attr_extra_state_attributes = (
            {"barcode": parcel.get("barcode")} if parcel else {}
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh the picture when a poll brings a newer delivery."""
        self._update_from_coordinator()
        super()._handle_coordinator_update()
