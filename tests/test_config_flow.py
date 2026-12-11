"""Tests for the Österreichische Post config and options flow."""

from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.oesterreichische_post.account import (
    OesterreichischePostAuthError,
)
from custom_components.oesterreichische_post.api import (
    OesterreichischePostApiError,
    OesterreichischePostInvalidCodeError,
)
from custom_components.oesterreichische_post.config_flow import (
    async_validate_account,
    async_verify_tracking_code,
    normalize_tracking_code,
    valid_tracking_code,
)
from custom_components.oesterreichische_post.const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_EMAIL,
    CONF_INCLUDE_HISTORY,
    CONF_PARCELS,
    CONF_PASSWORD,
    CONF_TRACKING_CODE,
    DOMAIN,
)

GET_PARCEL = (
    "custom_components.oesterreichische_post.api."
    "OesterreichischePostApiClient.async_get_parcel"
)


def _accepts_any_code():
    """Patch the endpoint into accepting whatever the flow sends it."""
    return patch(GET_PARCEL, new=AsyncMock(return_value=None))


def test_normalize_tracking_code_strips_and_uppercases():
    assert normalize_tracking_code("1234 5678-9012") == "123456789012"
    assert normalize_tracking_code("rr123456789at") == "RR123456789AT"
    assert normalize_tracking_code("") == ""
    assert normalize_tracking_code(None) == ""


def test_valid_tracking_code_accepts_any_non_empty_value():
    """Post's own 400 is the real authority, not a guessed client-side shape."""
    assert valid_tracking_code("123456789012345678")  # 18 digits
    assert valid_tracking_code("RR123456789AT")  # UPU S10
    assert valid_tracking_code("123")
    assert valid_tracking_code("1" * 31)
    assert not valid_tracking_code("")


async def test_verify_accepts_a_number_post_does_not_know_yet(hass):
    """A printed-but-unscanned label is the normal state of a new parcel."""
    with patch(GET_PARCEL, new=AsyncMock(return_value=None)):
        assert await async_verify_tracking_code(hass, "123456789012345678") is True


async def test_verify_rejects_only_a_malformed_number(hass):
    with patch(
        GET_PARCEL, new=AsyncMock(side_effect=OesterreichischePostInvalidCodeError("x"))
    ):
        assert await async_verify_tracking_code(hass, "123") is False


@pytest.mark.parametrize(
    "error", [OesterreichischePostApiError("HTTP 503"), aiohttp.ClientError("boom")]
)
async def test_verify_is_undecided_when_post_is_unreachable(hass, caplog, error):
    """An outage must not stop someone adding a parcel they know is valid."""
    with patch(GET_PARCEL, new=AsyncMock(side_effect=error)):
        assert await async_verify_tracking_code(hass, "123456789012345678") is None
    assert "Could not verify" in caplog.text


async def test_user_flow_creates_hub_without_an_account(hass):
    """Both fields may stay empty — tracking by number needs no account."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    assert result["title"] == "Österreichische Post"
    assert result["data"] == {}
    assert result["options"][CONF_PARCELS] == []


VALIDATE = "custom_components.oesterreichische_post.config_flow.async_validate_account"


async def test_user_flow_signs_in_and_stores_the_login(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(VALIDATE, new=AsyncMock(return_value=None)) as validate:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: " me@example.com ", CONF_PASSWORD: "secret"},
        )
    validate.assert_awaited_once_with(hass, "me@example.com", "secret")
    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "secret"}


@pytest.mark.parametrize(
    ("user_input", "validate_result", "error"),
    [
        ({CONF_EMAIL: "me@example.com"}, None, "credentials_incomplete"),
        ({CONF_PASSWORD: "secret"}, None, "credentials_incomplete"),
        (
            {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "x"},
            "invalid_auth",
            "invalid_auth",
        ),
        (
            {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "x"},
            "cannot_connect",
            "cannot_connect",
        ),
    ],
)
async def test_user_flow_reports_credential_problems(
    hass, user_input, validate_result, error
):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(VALIDATE, new=AsyncMock(return_value=validate_result)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
    assert result["type"] == "form"
    assert result["errors"] == {"base": error}


def _account_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={CONF_EMAIL: "me@example.com", CONF_PASSWORD: "old"},
        options={CONF_PARCELS: []},
    )


async def test_reauth_updates_the_password(hass):
    entry = _account_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"][CONF_EMAIL] == "me@example.com"

    with (
        patch(VALIDATE, new=AsyncMock(return_value=None)),
        patch("homeassistant.config_entries.ConfigEntries.async_reload"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new"}
        )
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data == {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "new"}


async def test_reauth_keeps_asking_while_the_password_is_wrong(hass):
    entry = _account_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    with patch(VALIDATE, new=AsyncMock(return_value="invalid_auth")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "wrong"}
        )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == "old"


async def test_reconfigure_changes_the_login(hass):
    entry = _account_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    with (
        patch(VALIDATE, new=AsyncMock(return_value=None)),
        patch("homeassistant.config_entries.ConfigEntries.async_reload"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "new@example.com", CONF_PASSWORD: "pw"}
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_EMAIL: "new@example.com", CONF_PASSWORD: "pw"}


async def test_reconfigure_with_empty_fields_removes_the_account(hass):
    entry = _account_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    with patch("homeassistant.config_entries.ConfigEntries.async_reload"):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {}


async def test_reconfigure_shows_errors(hass):
    entry = _account_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    with patch(VALIDATE, new=AsyncMock(return_value="invalid_auth")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "a@b.c", CONF_PASSWORD: "x"}
        )
    assert result["errors"] == {"base": "invalid_auth"}


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OesterreichischePostAuthError("no"), "invalid_auth"),
        (OesterreichischePostApiError("down"), "cannot_connect"),
        (aiohttp.ClientError("boom"), "cannot_connect"),
        (None, None),
    ],
)
async def test_validate_account_maps_sign_in_outcomes(hass, error, expected):
    login = "custom_components.oesterreichische_post.account.OesterreichischePostAccountClient.async_login"
    with patch(login, new=AsyncMock(side_effect=error)):
        assert await async_validate_account(hass, "me@example.com", "pw") == expected


async def test_second_hub_rejected(hass):
    MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "abort"
    # single_config_entry in the manifest aborts before the flow runs.
    assert result["reason"] == "single_instance_allowed"


def _hub(parcels: list[dict]) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: parcels},
    )


def _init_input(
    *,
    add="",
    remove=None,
    history=False,
    filter_type="days",
    amount=7,
) -> dict:
    """Build the sectioned options-form submission."""
    parcels: dict = {"add": add}
    if remove is not None:
        parcels["remove"] = remove
    return {
        "parcels": parcels,
        "delivered": {
            CONF_DELIVERED_FILTER_TYPE: filter_type,
            CONF_DELIVERED_FILTER_AMOUNT: amount,
        },
        "history": {CONF_INCLUDE_HISTORY: history},
    }


async def _open_options_step(hass, entry, step_id: str):
    """Start the options flow and select one of its two top-level routes."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "menu"
    assert result["menu_options"] == ["parcels", "settings"]
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step_id}
    )


async def test_options_parcel_list_can_be_cleared(hass):
    """A submitted empty list removes the final manually tracked parcel."""
    entry = MockConfigEntry(
        domain=DOMAIN, options={CONF_PARCELS: [{CONF_TRACKING_CODE: "EXAMPLE111111"}]}
    )
    entry.add_to_hass(hass)
    result = await _open_options_step(hass, entry, "parcels")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"tracking_codes": []}
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_PARCELS] == []


async def test_options_settings_preserve_parcel_list(hass):
    """Saving settings must never replace the manually tracked parcel list."""
    parcels = [{CONF_TRACKING_CODE: "EXAMPLE111111"}]
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_PARCELS: parcels})
    entry.add_to_hass(hass)
    result = await _open_options_step(hass, entry, "settings")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DELIVERED_FILTER_TYPE: "days",
            CONF_DELIVERED_FILTER_AMOUNT: 7,
            CONF_INCLUDE_HISTORY: False,
        },
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_PARCELS] == parcels


async def test_options_parcel_list_rejects_a_code_post_reports_invalid(hass):
    """Post's own 400 is what stops a malformed code being added."""
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_PARCELS: []})
    entry.add_to_hass(hass)
    result = await _open_options_step(hass, entry, "parcels")
    with patch(
        GET_PARCEL, new=AsyncMock(side_effect=OesterreichischePostInvalidCodeError("x"))
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"tracking_codes": ["123456789012345678"]}
        )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_tracking_code"}


async def test_a_loaded_entry_leaves_the_reload_to_its_update_listener(hass):
    """The listener already owns reloading; the flow must not schedule a second one."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    listener = AsyncMock()
    entry.add_update_listener(listener)

    result = await entry.start_reconfigure_flow(hass)
    with (
        patch(VALIDATE, new=AsyncMock(return_value=None)),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_schedule_reload"
        ) as schedule,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "new@example.com", CONF_PASSWORD: "pw"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_EMAIL: "new@example.com", CONF_PASSWORD: "pw"}
    listener.assert_awaited_once()
    schedule.assert_not_called()


async def test_a_loaded_entry_reauth_reports_reauth_successful(hass):
    entry = _account_entry()
    entry.add_to_hass(hass)
    entry.add_update_listener(AsyncMock())

    result = await entry.start_reauth_flow(hass)
    with patch(VALIDATE, new=AsyncMock(return_value=None)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new"}
        )
    assert result["reason"] == "reauth_successful"
    assert entry.data == {CONF_EMAIL: "me@example.com", CONF_PASSWORD: "new"}
