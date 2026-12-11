"""Österreichische Post parcel tracker custom component for Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass
import logging

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)

from .account import OesterreichischePostAccountClient
from .api import OesterreichischePostApiClient
from .const import CONF_EMAIL, CONF_PASSWORD, PLATFORMS
from .contents import ContentsStore
from .coordinator import OesterreichischePostCoordinator
from .delivered import DeliveredStore
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)


@dataclass
class OesterreichischePostData:
    """Runtime data attached to the Österreichische Post config entry."""

    client: OesterreichischePostApiClient
    coordinator: OesterreichischePostCoordinator
    account: OesterreichischePostAccountClient | None = None
    # The login this entry was set up with, so the update listener can tell a
    # changed account (reload) from changed options (refresh only).
    credentials: tuple[str | None, str | None] = (None, None)


type OesterreichischePostConfigEntry = ConfigEntry[OesterreichischePostData]


async def async_setup_entry(
    hass: HomeAssistant, entry: OesterreichischePostConfigEntry
) -> bool:
    """Set up Österreichische Post from a config entry."""
    # Tracking itself needs no auth, so the HA-managed session is fine.
    client = OesterreichischePostApiClient(
        async_get_clientsession(hass), hass.config.language
    )
    # The optional post.at account does need its own cookie jar (B2C ties its
    # CSRF token to a cookie), hence a private session.
    account: OesterreichischePostAccountClient | None = None
    if entry.data.get(CONF_EMAIL) and entry.data.get(CONF_PASSWORD):
        account_session = async_create_clientsession(
            hass, cookie_jar=aiohttp.DummyCookieJar()
        )
        entry.async_on_unload(account_session.detach)
        account = OesterreichischePostAccountClient(
            account_session,
            entry.data[CONF_EMAIL],
            entry.data[CONF_PASSWORD],
            hass.config.language,
        )
    coordinator = OesterreichischePostCoordinator(hass, client, entry, account)

    await coordinator.contents_store.async_load()
    # Delivered parcels never change, so the ones saved by an earlier run are
    # not fetched again.
    await coordinator.async_load_delivered()

    # Fetch initial data here, before forwarding to platforms. Raising
    # ConfigEntryNotReady from a forwarded platform is too late for HA to catch
    # cleanly (it logs a warning and half-sets-up the entry); doing the first
    # refresh here lets a transient failure fail the whole entry so HA retries
    # it with backoff.
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = OesterreichischePostData(
        client=client,
        coordinator=coordinator,
        account=account,
        credentials=(entry.data.get(CONF_EMAIL), entry.data.get(CONF_PASSWORD)),
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Apply option changes (added/removed parcels, history) live via a
    # coordinator refresh — no reload — so per-parcel sensors appear and
    # disappear immediately. The update listener does NOT reload, so it does
    # not trip the config-entry-listener deprecation (only a changed post.at
    # login schedules a reload, here, since the flows must not). This is also the resume
    # path after polling fully suspended: adding a parcel back triggers this
    # refresh, which recomputes the tier and re-arms scheduling.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async_setup_services(hass)

    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: OesterreichischePostConfigEntry
) -> None:
    """Apply changed options by refreshing, or reload when the login changed."""
    data = entry.runtime_data
    if (entry.data.get(CONF_EMAIL), entry.data.get(CONF_PASSWORD)) != data.credentials:
        # The account client is built at setup, so a new login needs a reload.
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    await data.coordinator.async_request_refresh()


async def async_unload_entry(
    hass: HomeAssistant, entry: OesterreichischePostConfigEntry
) -> bool:
    """Unload the Österreichische Post config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    # Single-instance integration (single_config_entry), so the services can
    # always go when the entry unloads.
    async_unload_services(hass)
    return True


async def async_remove_entry(
    hass: HomeAssistant, entry: OesterreichischePostConfigEntry
) -> None:
    """Delete what was stored for the removed entry."""
    await ContentsStore(hass, entry.entry_id).async_remove()
    await DeliveredStore(hass, entry.entry_id).async_remove()
