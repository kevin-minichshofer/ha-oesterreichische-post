"""Tests for the optional post.at account inside the integration.

The account client itself is covered by ``test_account.py``; here its two calls
are patched, and what matters is how the coordinator merges them.
"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import aiohttp
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.oesterreichische_post.account import (
    OesterreichischePostAuthError,
)
from custom_components.oesterreichische_post.api import OesterreichischePostApiError
from custom_components.oesterreichische_post.const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_EMAIL,
    CONF_PARCELS,
    CONF_PASSWORD,
    CONF_TRACKING_CODE,
    DOMAIN,
    MID_INTERVAL_MINUTES,
)
from custom_components.oesterreichische_post.coordinator import _MAX_CONCURRENT_REQUESTS
from custom_components.oesterreichische_post.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.oesterreichische_post.image import _fetchable

from .payloads import ACTIVE_CODE, DELIVERED_CODE, active_shipment, delivered_shipment

ACCOUNT = (
    "custom_components.oesterreichische_post.account.OesterreichischePostAccountClient"
)
GET_PARCEL = (
    "custom_components.oesterreichische_post.api."
    "OesterreichischePostApiClient.async_get_parcel"
)
PHOTO = "https://secure.post.at/storage/FMS|1|guid|PLC"
# What Home Assistant is told to fetch: the server resets raw ``|``.
PHOTO_FETCHED = "https://secure.post.at/storage/FMS%7C1%7Cguid%7CPLC"

LISTING = [
    {"code": ACTIVE_CODE, "sender": "Shop GmbH", "receiver": "Max Muster"},
    {"code": DELIVERED_CODE, "sender": "Other AG", "receiver": "Max Muster"},
]


def _entry(parcels=None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={CONF_EMAIL: "me@example.com", CONF_PASSWORD: "secret"},
        options={
            CONF_PARCELS: parcels or [],
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 100,
        },
    )


async def _public(code):
    shipment = {
        ACTIVE_CODE: active_shipment,
        DELIVERED_CODE: delivered_shipment,
    }[code]()
    # The live public endpoint has no shipper (``null``) — the sender can only
    # come from the account.
    shipment["shipper"] = None
    return shipment


def _details(by_code=None):
    by_code = by_code or {
        ACTIVE_CODE: {"alias": "  Sneakers\nsize 42 ", "image_url": None},
        DELIVERED_CODE: {"alias": None, "image_url": PHOTO},
    }
    return AsyncMock(side_effect=lambda code: dict(by_code[code]))


async def _setup(hass, entry, *, listing=LISTING, details=None):
    entry.add_to_hass(hass)
    with (
        patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(return_value=listing)),
        patch(f"{ACCOUNT}.async_get_details", new=details or _details()),
        patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_account_parcels_are_imported_with_the_extras(hass):
    entry = _entry()
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    coordinator = entry.runtime_data.coordinator
    active = coordinator.data[0]
    assert active["barcode"] == ACTIVE_CODE
    assert active["receiver"] == "Max Muster"
    assert active["contents"] == "Sneakers size 42"
    assert active["raw"]["account"]["sender"] == "Shop GmbH"
    assert "code" not in active["raw"]["account"]
    assert coordinator.delivered[0]["raw"]["account"]["image_url"] == PHOTO


async def test_manual_and_account_codes_are_merged_without_duplicates(hass):
    entry = _entry([{CONF_TRACKING_CODE: ACTIVE_CODE}])
    await _setup(hass, entry)
    fetched = entry.runtime_data.coordinator.data
    assert [p["barcode"] for p in fetched].count(ACTIVE_CODE) == 1


async def test_the_delivery_photo_entity_shows_the_newest_photo(hass):
    entry = _entry()
    await _setup(hass, entry)

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "image", DOMAIN, f"{entry.entry_id}_delivery_photo"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["barcode"] == DELIVERED_CODE


async def test_no_photo_entity_without_an_account(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, options={})
    entry.add_to_hass(hass)
    with patch(GET_PARCEL, new=AsyncMock(return_value=None)):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert not [e for e in registry.entities.values() if e.domain == "image"]
    assert entry.runtime_data.account is None


def _photo_entity(hass, entry):
    entity_id = er.async_get(hass).async_get_entity_id(
        "image", DOMAIN, f"{entry.entry_id}_delivery_photo"
    )
    return hass.data["entity_components"]["image"].get_entity(entity_id)


async def _poll(coordinator, *, details, listing=LISTING, public=_public):
    with (
        patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(return_value=listing)),
        patch(f"{ACCOUNT}.async_get_details", new=details),
        patch(GET_PARCEL, new=AsyncMock(side_effect=public)),
    ):
        await coordinator.async_refresh()


def _calls(details, code):
    return [c for c in details.await_args_list if c.args[0] == code]


NO_PHOTOS = {
    ACTIVE_CODE: {"alias": None, "image_url": None},
    DELIVERED_CODE: {"alias": None, "image_url": None},
}


async def test_the_photo_entity_shows_a_photo_taken_while_in_transit(hass, freezer):
    """Post photographs at a distribution center: no need to wait for delivery."""
    freezer.move_to("2026-04-29T15:00:00+00:00")
    entry = _entry()
    details = _details(NO_PHOTOS)
    await _setup(hass, entry, details=details)
    entity = _photo_entity(hass, entry)
    assert entity.image_url is None

    details.side_effect = lambda code: {
        "alias": None,
        "image_url": PHOTO if code == ACTIVE_CODE else None,
    }
    freezer.tick(timedelta(hours=2))
    await _poll(entry.runtime_data.coordinator, details=details)
    await hass.async_block_till_done()

    assert entity.image_url == PHOTO_FETCHED
    assert entity.extra_state_attributes["barcode"] == ACTIVE_CODE


async def test_the_newest_photo_wins_between_active_and_delivered(hass):
    entry = _entry()
    await _setup(
        hass,
        entry,
        details=_details(
            {
                ACTIVE_CODE: {"alias": None, "image_url": PHOTO},
                DELIVERED_CODE: {"alias": None, "image_url": PHOTO + "2"},
            }
        ),
    )
    # The delivered scan (13:12) is later than the active parcel's last event
    # (08:46), so its photo is the newer one.
    entity = _photo_entity(hass, entry)
    assert entity.extra_state_attributes["barcode"] == DELIVERED_CODE


async def test_a_rejected_login_starts_reauth(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch(
            f"{ACCOUNT}.async_list_parcels",
            new=AsyncMock(side_effect=OesterreichischePostAuthError("nope")),
        ),
        patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_a_rejected_detail_call_starts_reauth_too(hass):
    entry = _entry()
    await _setup(
        hass,
        entry,
        details=AsyncMock(side_effect=OesterreichischePostAuthError("nope")),
    )
    assert entry.state is ConfigEntryState.SETUP_ERROR


@pytest.mark.parametrize(
    "error", [OesterreichischePostApiError("HTTP 500"), aiohttp.ClientError("boom")]
)
async def test_a_failing_listing_keeps_the_last_known_parcels(hass, caplog, error):
    entry = _entry()
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator

    with (
        patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(side_effect=error)),
        patch(f"{ACCOUNT}.async_get_details", new=_details()),
        patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
    ):
        await coordinator.async_refresh()

    assert [p["barcode"] for p in coordinator.data] == [ACTIVE_CODE]
    assert "account listing failed" in caplog.text


async def test_failing_details_do_not_fail_the_poll(hass, caplog):
    entry = _entry()
    await _setup(
        hass,
        entry,
        details=AsyncMock(side_effect=OesterreichischePostApiError("HTTP 500")),
    )
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data.coordinator
    assert coordinator.data[0]["receiver"] == "Max Muster"
    assert coordinator.data[0]["contents"] is None
    assert "account details failed" in caplog.text


async def test_unexpected_detail_errors_propagate(hass):
    entry = _entry()
    await _setup(hass, entry, details=AsyncMock(side_effect=RuntimeError("bug")))
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_photoless_parcel_in_transit_is_asked_again_hourly(hass, freezer):
    freezer.move_to("2026-04-29T15:00:00+00:00")
    entry = _entry()
    details = _details(NO_PHOTOS)
    await _setup(hass, entry, details=details)
    coordinator = entry.runtime_data.coordinator
    assert len(_calls(details, ACTIVE_CODE)) == 1

    freezer.tick(timedelta(minutes=30))
    await _poll(coordinator, details=details)
    assert len(_calls(details, ACTIVE_CODE)) == 1  # too soon

    freezer.tick(timedelta(minutes=40))
    await _poll(coordinator, details=details)
    assert len(_calls(details, ACTIVE_CODE)) == 2

    # Once the photo is there it is never asked about again while in transit.
    details.side_effect = lambda code: {"alias": None, "image_url": PHOTO}
    freezer.tick(timedelta(hours=2))
    await _poll(coordinator, details=details)
    assert coordinator.data[0]["raw"]["account"]["image_url"] == PHOTO
    asked = len(_calls(details, ACTIVE_CODE))
    freezer.tick(timedelta(hours=5))
    await _poll(coordinator, details=details)
    assert len(_calls(details, ACTIVE_CODE)) == asked


async def test_a_delivered_parcel_is_asked_about_once_and_never_again(hass, freezer):
    """The photo is not taken on delivery, so waiting for it afterwards is pointless."""
    freezer.move_to("2026-04-29T15:00:00+00:00")
    entry = _entry()
    details = _details(NO_PHOTOS)
    await _setup(hass, entry, details=details)
    coordinator = entry.runtime_data.coordinator
    assert len(_calls(details, DELIVERED_CODE)) == 1

    for days in (1, 3, 10):
        freezer.tick(timedelta(days=days))
        await _poll(coordinator, details=details)
    assert len(_calls(details, DELIVERED_CODE)) == 1
    assert DELIVERED_CODE in coordinator._detail_settled


async def test_a_parcel_delivered_while_watched_gets_one_final_check(hass, freezer):
    freezer.move_to("2026-04-29T09:00:00+00:00")
    entry = _entry()
    details = _details(NO_PHOTOS)
    await _setup(hass, entry, details=details, listing=LISTING[:1])
    coordinator = entry.runtime_data.coordinator
    assert len(_calls(details, ACTIVE_CODE)) == 1

    async def now_delivered(code):
        shipment = delivered_shipment(code)
        shipment["shipper"] = None
        return shipment

    # It is delivered 5 minutes later — well inside the hourly interval — and a
    # photo has shown up in the meantime.
    details.side_effect = lambda code: {"alias": None, "image_url": PHOTO}
    freezer.tick(timedelta(minutes=5))
    await _poll(coordinator, details=details, listing=LISTING[:1], public=now_delivered)
    assert len(_calls(details, ACTIVE_CODE)) == 2
    assert coordinator.delivered[0]["raw"]["account"]["image_url"] == PHOTO

    freezer.tick(timedelta(days=2))
    await _poll(coordinator, details=details, listing=LISTING[:1], public=now_delivered)
    assert len(_calls(details, ACTIVE_CODE)) == 2


async def test_parcels_that_leave_the_account_drop_their_cached_details(hass):
    entry = _entry()
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    assert set(coordinator._account_details) == {ACTIVE_CODE, DELIVERED_CODE}

    with (
        patch(
            f"{ACCOUNT}.async_list_parcels",
            new=AsyncMock(return_value=LISTING[:1]),
        ),
        patch(f"{ACCOUNT}.async_get_details", new=_details()),
        patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
    ):
        await coordinator.async_refresh()

    assert set(coordinator._account_details) == {ACTIVE_CODE}
    assert [p["barcode"] for p in coordinator.data] == [ACTIVE_CODE]


async def test_an_account_never_suspends_polling(hass):
    """A hand-entered list stops when everything is delivered; an account cannot."""
    entry = _entry()
    await _setup(hass, entry, listing=LISTING[1:])
    coordinator = entry.runtime_data.coordinator
    assert coordinator.data == []
    assert coordinator.current_tier_minutes == MID_INTERVAL_MINUTES
    assert coordinator.update_interval is not None


async def test_diagnostics_redact_the_login(hass):
    entry = _entry()
    await _setup(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["has_account"] is True
    assert result["entry_data"][CONF_PASSWORD] == "**REDACTED**"
    assert result["entry_data"][CONF_EMAIL] == "**REDACTED**"
    dump = str(result)
    assert PHOTO not in dump
    assert "Sneakers" not in dump
    assert "Max Muster" not in dump


async def test_a_hand_tracked_number_outside_the_account_gets_sender_and_description(
    hass,
):
    """The detail call answers for any number — minus recipient and photo."""
    entry = _entry([{CONF_TRACKING_CODE: ACTIVE_CODE}])
    details = _details(
        {ACTIVE_CODE: {"alias": "Sneakers", "sender": "Shop GmbH", "image_url": None}}
    )
    await _setup(hass, entry, listing=[], details=details)
    parcel = entry.runtime_data.coordinator.data[0]
    assert parcel["barcode"] == ACTIVE_CODE
    assert parcel["sender"] == "Shop GmbH"
    assert parcel["contents"] == "Sneakers"
    assert parcel["receiver"] is None
    assert parcel["raw"]["account"] == {
        "alias": "Sneakers",
        "sender": "Shop GmbH",
        "image_url": None,
    }

    # Cached: a further poll does not ask again.
    coordinator = entry.runtime_data.coordinator
    with (
        patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(return_value=[])),
        patch(f"{ACCOUNT}.async_get_details", new=details),
        patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
    ):
        await coordinator.async_refresh()
    assert details.await_count == 1


async def test_the_detail_sender_does_not_wipe_the_listing_sender(hass):
    entry = _entry()
    await _setup(
        hass,
        entry,
        details=_details(
            {
                ACTIVE_CODE: {"alias": None, "sender": None, "image_url": None},
                DELIVERED_CODE: {"alias": None, "sender": None, "image_url": None},
            }
        ),
    )
    assert entry.runtime_data.coordinator.data[0]["sender"] == "Shop GmbH"


async def test_a_number_post_knows_nothing_about_is_retried_not_cached(hass, freezer):
    freezer.move_to("2026-04-29T15:00:00+00:00")
    entry = _entry([{CONF_TRACKING_CODE: ACTIVE_CODE}])
    empty = {ACTIVE_CODE: {"alias": None, "sender": None, "image_url": None}}
    details = _details(empty)
    await _setup(hass, entry, listing=[], details=details)
    coordinator = entry.runtime_data.coordinator
    assert "account" not in coordinator.data[0]["raw"]

    async def poll():
        with (
            patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(return_value=[])),
            patch(f"{ACCOUNT}.async_get_details", new=details),
            patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
        ):
            await coordinator.async_refresh()

    freezer.tick(timedelta(minutes=45))
    await poll()
    assert details.await_count == 1  # too soon to ask again

    # The parcel gets scanned and Post now knows its sender.
    details.side_effect = lambda code: {
        "alias": None,
        "sender": "Shop GmbH",
        "image_url": None,
    }
    freezer.tick(timedelta(hours=4))
    await poll()
    assert details.await_count == 2
    assert coordinator.data[0]["sender"] == "Shop GmbH"


async def test_a_changed_login_reloads_but_changed_options_only_refresh(hass):
    entry = _entry()
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator

    with (
        patch(
            "homeassistant.config_entries.ConfigEntries.async_schedule_reload"
        ) as schedule,
        patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as refresh,
    ):
        hass.config_entries.async_update_entry(entry, options={"x": 1})
        await hass.async_block_till_done()
        schedule.assert_not_called()
        refresh.assert_awaited_once()

        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PASSWORD: "changed"}
        )
        await hass.async_block_till_done()
        schedule.assert_called_once_with(entry.entry_id)
        refresh.assert_awaited_once()  # no further refresh for the login change


async def test_requests_to_post_are_capped_not_fired_all_at_once(hass):
    """A big account import must not burst Post's API (it answers HTTP 429)."""
    codes = [f"AT{i:03d}" for i in range(20)]
    listing = [{"code": c, "sender": None, "receiver": None} for c in codes]
    entry = _entry()
    running = peak = 0

    async def slow_public(*args):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        running -= 1
        # "not scanned yet" keeps the test free of payload details

    details_running = details_peak = 0

    async def slow_details(*args):
        nonlocal details_running, details_peak
        details_running += 1
        details_peak = max(details_peak, details_running)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        details_running -= 1
        return {"alias": None, "sender": None, "image_url": None}

    entry.add_to_hass(hass)
    with (
        patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(return_value=listing)),
        patch(f"{ACCOUNT}.async_get_details", new=slow_details),
        patch(GET_PARCEL, new=slow_public),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # A literal on purpose: the point is "a handful", not "whatever the constant is".
    assert _MAX_CONCURRENT_REQUESTS <= 5
    assert 1 < peak <= 5
    assert 1 < details_peak <= 5


def test_photo_urls_are_escaped_once_and_only_when_needed():
    assert _fetchable(None) is None
    assert _fetchable("") is None
    assert _fetchable(PHOTO) == PHOTO_FETCHED
    assert _fetchable(PHOTO_FETCHED) == PHOTO_FETCHED  # never double-escaped
