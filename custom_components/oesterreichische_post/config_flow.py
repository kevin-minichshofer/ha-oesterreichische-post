"""Config flow for the Österreichische Post parcel tracker integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

import aiohttp
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
import voluptuous as vol

from .account import OesterreichischePostAccountClient, OesterreichischePostAuthError
from .api import (
    OesterreichischePostApiClient,
    OesterreichischePostApiError,
    OesterreichischePostInvalidCodeError,
)
from .const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_EMAIL,
    CONF_INCLUDE_HISTORY,
    CONF_PARCELS,
    CONF_PASSWORD,
    CONF_TRACKING_CODE,
    DEFAULT_DELIVERED_FILTER_AMOUNT,
    DEFAULT_DELIVERED_FILTER_TYPE,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


def normalize_tracking_code(value: str) -> str:
    """Return the tracking code upper-cased with separators stripped.

    Mirrors what a consumer site's own sanitiser does (uppercase, drop
    everything that is not ``A-Z0-9``), so codes pasted with spaces or dashes
    still work.
    """
    return re.sub(r"[^A-Z0-9]+", "", (value or "").upper())


def valid_tracking_code(value: str) -> bool:
    """Accept every non-empty code.

    Carriers' real tracking-number formats vary too much and differ from any
    one guessed shape, and an invalid code just comes back "not found" from
    the API anyway.
    """
    return bool(value)


async def async_verify_tracking_code(hass: HomeAssistant, code: str) -> bool | None:
    """Ask Post whether it will accept ``code`` as a tracking number.

    Returns ``False`` only when Post rejects the number as **malformed** — the
    one answer that means the user mistyped it. A number Post simply does not
    know yet is ``True``: that is the normal state of a parcel whose label has
    been printed but which nothing has scanned, and refusing to track it would
    be exactly wrong.

    ``None`` means Post could not be reached, and every caller treats that as
    "accept anyway": an outage must not stop someone adding a parcel they know
    is valid.
    """
    client = OesterreichischePostApiClient(async_get_clientsession(hass))
    try:
        await client.async_get_parcel(code)
    except OesterreichischePostInvalidCodeError:
        return False
    except (OesterreichischePostApiError, aiohttp.ClientError) as err:
        _LOGGER.warning("Could not verify %s with Österreichische Post: %s", code, err)
        return None
    return True


async def async_validate_account(
    hass: HomeAssistant, email: str, password: str
) -> str | None:
    """Try a real sign-in; return an error key for the form, or ``None`` if it worked.

    Uses a throwaway session with its own cookie jar and detaches it again (the
    connector is Home Assistant's, so it must not be closed) — the running entry
    makes its own.
    """
    session = async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())
    client = OesterreichischePostAccountClient(session, email, password)
    try:
        await client.async_login()
    except OesterreichischePostAuthError:
        return "invalid_auth"
    except (OesterreichischePostApiError, aiohttp.ClientError) as err:
        _LOGGER.warning("Could not sign in to post.at: %s", err)
        return "cannot_connect"
    finally:
        # Not close(): the connector is Home Assistant's, shared with everyone.
        session.detach()
    return None


def _account_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Optional e-mail + password — leave both empty to track by number only."""
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_EMAIL, description={"suggested_value": defaults.get(CONF_EMAIL)}
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
            ),
            vol.Optional(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }
    )


def _current_parcels(entry: ConfigEntry) -> list[dict[str, str]]:
    """Return a mutable copy of the tracked parcels list."""
    return [dict(item) for item in entry.options.get(CONF_PARCELS, [])]


class OesterreichischePostConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI-driven configuration flow for the Österreichische Post integration."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> OesterreichischePostOptionsFlowHandler:
        """Return the options flow handler."""
        return OesterreichischePostOptionsFlowHandler()

    async def _async_credentials(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Validate the optional account fields; return ``(data, errors)``.

        Both empty is fine (no account). One without the other, or a sign-in
        Post refuses, is an error.
        """
        email = str(user_input.get(CONF_EMAIL) or "").strip()
        password = str(user_input.get(CONF_PASSWORD) or "")
        if not email and not password:
            return {}, {}
        if not email or not password:
            return {}, {"base": "credentials_incomplete"}
        error = await async_validate_account(self.hass, email, password)
        if error:
            return {}, {"base": error}
        return {CONF_EMAIL: email, CONF_PASSWORD: password}, {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the Österreichische Post hub, optionally with a post.at login.

        Tracking by number needs no account, so both fields may stay empty and
        the entry is created straight away; parcels are then added via the
        options flow, the ``oesterreichische_post.track_parcel`` service or a
        dashboard button. Signing in additionally imports the account's own
        parcels and adds recipient names, item descriptions and delivery photos.
        ``single_config_entry`` in the manifest enforces one hub.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            data, errors = await self._async_credentials(user_input)
            if not errors:
                return self.async_create_entry(
                    title="Österreichische Post",
                    data=data,
                    options={
                        CONF_PARCELS: [],
                        CONF_DELIVERED_FILTER_TYPE: DEFAULT_DELIVERED_FILTER_TYPE,
                        CONF_DELIVERED_FILTER_AMOUNT: DEFAULT_DELIVERED_FILTER_AMOUNT,
                        CONF_INCLUDE_HISTORY: DEFAULT_INCLUDE_HISTORY,
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _account_schema(), user_input
            ),
            errors=errors,
        )

    def _update_and_abort(
        self,
        entry: ConfigEntry,
        *,
        data: Mapping[str, Any] | None = None,
        data_updates: Mapping[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Save new entry data and finish, leaving the reload to whoever owns it.

        A loaded entry has the update listener, which reloads when the login
        changed; scheduling a second reload here makes Home Assistant warn. An
        entry whose setup failed (the usual reauth case) has no listener yet,
        so the helper's own reload is what brings it back.
        """
        new_data = (
            dict(data) if data is not None else {**entry.data, **(data_updates or {})}
        )
        if not entry.update_listeners:
            return self.async_update_reload_and_abort(entry, data=new_data)
        self.hass.config_entries.async_update_entry(entry, data=new_data)
        reason = (
            "reauth_successful" if self.source == "reauth" else "reconfigure_successful"
        )
        return self.async_abort(reason=reason)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add, change or remove the post.at login of an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await self._async_credentials(user_input)
            if not errors:
                return self._update_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _account_schema(),
                user_input or {CONF_EMAIL: entry.data.get(CONF_EMAIL)},
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication when post.at stops accepting the stored login."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the current password again."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            email = entry.data[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]
            error = await async_validate_account(self.hass, email, password)
            if error:
                errors["base"] = error
            else:
                return self._update_and_abort(
                    entry, data_updates={CONF_PASSWORD: password}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    )
                }
            ),
            description_placeholders={CONF_EMAIL: entry.data.get(CONF_EMAIL, "")},
            errors=errors,
        )


class OesterreichischePostOptionsFlowHandler(OptionsFlow):
    """Manage tracked parcels, history and polling in one sectioned form.

    Mirrors the other suite carriers' section layout (here: ``parcels`` /
    ``delivered`` / ``history`` / ``polling``). Changes apply live via HA's
    options-update listener (which refreshes the coordinator), so new/removed
    per-parcel sensors appear and disappear immediately.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer parcel management separately from integration settings."""
        return self.async_show_menu(
            step_id="init", menu_options=["parcels", "settings"]
        )

    async def async_step_parcels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and handle the complete tracked-code list."""
        errors: dict[str, str] = {}
        if user_input is not None:
            codes = list(
                dict.fromkeys(
                    normalize_tracking_code(code)
                    for code in user_input.get("tracking_codes", [])
                    if normalize_tracking_code(code)
                )
            )
            if any(not valid_tracking_code(code) for code in codes):
                errors["base"] = "invalid_tracking_code"
            if not errors:
                for code in codes:
                    if (await async_verify_tracking_code(self.hass, code)) is False:
                        errors["base"] = "invalid_tracking_code"
                        break
            if not errors:
                return self.async_create_entry(
                    title="",
                    data={
                        **self.config_entry.options,
                        CONF_PARCELS: [{CONF_TRACKING_CODE: code} for code in codes],
                    },
                )
        current_codes = [
            parcel[CONF_TRACKING_CODE] for parcel in _current_parcels(self.config_entry)
        ]
        schema = vol.Schema(
            {
                vol.Optional("tracking_codes"): selector.TextSelector(
                    selector.TextSelectorConfig(multiple=True)
                )
            }
        )
        return self.async_show_form(
            step_id="parcels",
            data_schema=self.add_suggested_values_to_schema(
                schema, {"tracking_codes": current_codes}
            ),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and handle non-parcel integration settings."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
                    CONF_DELIVERED_FILTER_TYPE: user_input[CONF_DELIVERED_FILTER_TYPE],
                    CONF_DELIVERED_FILTER_AMOUNT: int(
                        user_input[CONF_DELIVERED_FILTER_AMOUNT]
                    ),
                    CONF_INCLUDE_HISTORY: bool(user_input[CONF_INCLUDE_HISTORY]),
                },
            )

        current = self.config_entry.options
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DELIVERED_FILTER_TYPE,
                        default=current.get(
                            CONF_DELIVERED_FILTER_TYPE, DEFAULT_DELIVERED_FILTER_TYPE
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["days", "parcels"],
                            translation_key=CONF_DELIVERED_FILTER_TYPE,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Required(
                        CONF_DELIVERED_FILTER_AMOUNT,
                        default=current.get(
                            CONF_DELIVERED_FILTER_AMOUNT,
                            DEFAULT_DELIVERED_FILTER_AMOUNT,
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=1, max=365, step=1, mode=selector.NumberSelectorMode.BOX
                        )
                    ),
                    vol.Required(
                        CONF_INCLUDE_HISTORY,
                        default=current.get(
                            CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY
                        ),
                    ): selector.BooleanSelector(),
                }
            ),
        )
