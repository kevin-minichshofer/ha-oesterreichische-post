"""Delivered parcels are remembered across restarts and never fetched again."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.oesterreichische_post.const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_EMAIL,
    CONF_PARCELS,
    CONF_PASSWORD,
    CONF_TRACKING_CODE,
    DOMAIN,
)
from custom_components.oesterreichische_post.delivered import DeliveredStore

from .payloads import ACTIVE_CODE, DELIVERED_CODE, active_shipment, delivered_shipment

ACCOUNT = (
    "custom_components.oesterreichische_post.account.OesterreichischePostAccountClient"
)
GET_PARCEL = (
    "custom_components.oesterreichische_post.api."
    "OesterreichischePostApiClient.async_get_parcel"
)
PHOTO = "https://secure.post.at/storage/FMS|1|guid|PLC"
LISTING = [
    {"code": ACTIVE_CODE, "sender": "Shop GmbH", "receiver": "Max Muster"},
    {"code": DELIVERED_CODE, "sender": "Other AG", "receiver": "Max Muster"},
]


async def _public(code):
    shipment = (delivered_shipment if code == DELIVERED_CODE else active_shipment)(code)
    shipment["shipper"] = None
    return shipment


def _options(parcels=None):
    return {
        CONF_PARCELS: parcels or [],
        CONF_DELIVERED_FILTER_TYPE: "parcels",
        CONF_DELIVERED_FILTER_AMOUNT: 100,
    }


def _account_entry(email="me@example.com") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={CONF_EMAIL: email, CONF_PASSWORD: "secret"},
        options=_options(),
    )


def _details():
    return AsyncMock(
        side_effect=lambda code: {
            "alias": "Thing",
            "image_url": PHOTO if code == DELIVERED_CODE else None,
        }
    )


async def _run(hass, entry, *, details=None, public=None, setup=True):
    """Set the entry up once and return the (details, public) mocks used."""
    details = details or _details()
    public = public or AsyncMock(side_effect=_public)
    entry.add_to_hass(
        hass
    ) if entry.entry_id not in hass.config_entries._entries else None
    with (
        patch(f"{ACCOUNT}.async_list_parcels", new=AsyncMock(return_value=LISTING)),
        patch(f"{ACCOUNT}.async_get_details", new=details),
        patch(GET_PARCEL, new=public),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return details, public


async def _flush(hass):
    """Let the store's delayed save run."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()


def _key(entry):
    return f"{DOMAIN}.delivered.{entry.entry_id}"


async def test_a_delivered_parcel_is_not_fetched_again_after_a_restart(
    hass, hass_storage
):
    entry = _account_entry()
    await _run(hass, entry)
    await _flush(hass)
    stored = hass_storage[_key(entry)]["data"]
    # Only the parcel that can no longer change is written.
    assert set(stored["parcels"]) == {DELIVERED_CODE}
    assert stored["parcels"][DELIVERED_CODE]["account"]["image_url"] == PHOTO

    assert await hass.config_entries.async_unload(entry.entry_id)
    details, public = await _run(hass, entry)

    assert [c.args[0] for c in public.await_args_list] == [ACTIVE_CODE]
    assert [c.args[0] for c in details.await_args_list] == [ACTIVE_CODE]
    # …yet it is still published, extras and all.
    delivered = entry.runtime_data.coordinator.delivered[0]
    assert delivered["barcode"] == DELIVERED_CODE
    assert delivered["receiver"] == "Max Muster"
    assert delivered["raw"]["account"]["image_url"] == PHOTO


async def test_without_an_account_delivered_parcels_are_remembered_too(
    hass, hass_storage
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options=_options(
            [
                {CONF_TRACKING_CODE: ACTIVE_CODE},
                {CONF_TRACKING_CODE: DELIVERED_CODE},
            ]
        ),
    )
    entry.add_to_hass(hass)
    public = AsyncMock(side_effect=_public)
    with patch(GET_PARCEL, new=public):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await _flush(hass)
    assert set(hass_storage[_key(entry)]["data"]["parcels"]) == {DELIVERED_CODE}

    assert await hass.config_entries.async_unload(entry.entry_id)
    public = AsyncMock(side_effect=_public)
    with patch(GET_PARCEL, new=public):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert [c.args[0] for c in public.await_args_list] == [ACTIVE_CODE]
    assert entry.runtime_data.coordinator.delivered[0]["barcode"] == DELIVERED_CODE


async def test_extras_stored_for_another_account_are_fetched_again(hass, hass_storage):
    entry = _account_entry()
    await _run(hass, entry)
    await _flush(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)

    hass.config_entries.async_update_entry(
        entry, data={CONF_EMAIL: "other@example.com", CONF_PASSWORD: "secret"}
    )
    details, public = await _run(hass, entry)

    # The payload is reused, but the other account's extras are not trusted.
    assert [c.args[0] for c in public.await_args_list] == [ACTIVE_CODE]
    assert DELIVERED_CODE in [c.args[0] for c in details.await_args_list]


async def test_a_parcel_that_leaves_the_account_leaves_the_store(hass, hass_storage):
    entry = _account_entry()
    await _run(hass, entry)
    await _flush(hass)
    assert DELIVERED_CODE in hass_storage[_key(entry)]["data"]["parcels"]

    coordinator = entry.runtime_data.coordinator
    with (
        patch(
            f"{ACCOUNT}.async_list_parcels",
            new=AsyncMock(return_value=LISTING[:1]),
        ),
        patch(f"{ACCOUNT}.async_get_details", new=_details()),
        patch(GET_PARCEL, new=AsyncMock(side_effect=_public)),
    ):
        await coordinator.async_refresh()
    await _flush(hass)
    assert hass_storage[_key(entry)]["data"]["parcels"] == {}


async def test_removing_the_entry_removes_the_store(hass, hass_storage):
    entry = _account_entry()
    await _run(hass, entry)
    await _flush(hass)
    assert _key(entry) in hass_storage

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _key(entry) not in hass_storage


async def test_a_damaged_file_is_ignored(hass, hass_storage):
    store = DeliveredStore(hass, "abc")
    hass_storage[f"{DOMAIN}.delivered.abc"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.delivered.abc",
        "data": {
            "email": "a@b.c",
            "parcels": {
                "JUNK": "not a dict",
                "NORAW": {"account": {}},
                "OK": {"raw": {"activeIdentityCode": "OK"}, "account": {"x": 1}},
            },
        },
    }
    loaded = await store.async_load("a@b.c")
    assert set(loaded) == {"OK"}
    assert loaded["OK"]["account"] == {"x": 1}
    # Written for another account → the extras are dropped, the payload is kept.
    assert (await DeliveredStore(hass, "abc").async_load("z@z.z"))["OK"][
        "account"
    ] is None


async def test_a_missing_or_non_dict_file_reads_as_empty(hass, hass_storage):
    assert await DeliveredStore(hass, "none").async_load() == {}
    hass_storage[f"{DOMAIN}.delivered.bad"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.delivered.bad",
        "data": {"parcels": ["nope"]},
    }
    assert await DeliveredStore(hass, "bad").async_load() == {}
