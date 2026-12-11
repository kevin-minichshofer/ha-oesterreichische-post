"""Tests for the post.at account client (B2C sign-in + authenticated GraphQL)."""

import json
import time
from unittest.mock import AsyncMock, patch

from homeassistant.helpers.aiohttp_client import async_create_clientsession
import pytest

from custom_components.oesterreichische_post import account as account_module
from custom_components.oesterreichische_post.account import (
    OesterreichischePostAccountClient,
    OesterreichischePostAuthError,
    _parse_settings,
)
from custom_components.oesterreichische_post.api import OesterreichischePostApiError
from custom_components.oesterreichische_post.const import (
    ACCOUNT_DETAIL_URL,
    ACCOUNT_LIST_URL,
    B2C_AUTHORIZE_URL,
    B2C_HOST,
    B2C_TENANT,
    B2C_TOKEN_URL,
)

TENANT_PATH = f"/{B2C_TENANT}/B2C_1A_signup_signin"
SELF_ASSERTED = f"{B2C_HOST}{TENANT_PATH}/SelfAsserted"
CONFIRMED = f"{B2C_HOST}{TENANT_PATH}/api/CombinedSigninAndSignup/confirmed"


def _login_page(**overrides) -> str:
    settings = {
        "csrf": "csrf-token",
        "transId": "StateProperties=abc",
        "api": "CombinedSigninAndSignup",
        "hosts": {"tenant": TENANT_PATH, "policy": "B2C_1A_signup_signin"},
    }
    settings.update(overrides)
    return f"<html><script>\nvar SETTINGS = {json.dumps(settings)};\n</script></html>"


def _token(access="access-1", refresh="refresh-1", expires=3600) -> dict:
    return {"access_token": access, "refresh_token": refresh, "expires_in": expires}


def _mock_login(aioclient_mock, *, token=None, status="200", location=None):
    aioclient_mock.get(B2C_AUTHORIZE_URL, text=_login_page())
    aioclient_mock.post(SELF_ASSERTED, json={"status": status})
    aioclient_mock.get(
        CONFIRMED,
        status=302,
        headers={
            "Location": location
            if location is not None
            else "https://www.post.at/v2/tnt?code=the-code&state=s"
        },
    )
    aioclient_mock.post(B2C_TOKEN_URL, json=token or _token())


def _client(hass, language="de") -> OesterreichischePostAccountClient:
    return OesterreichischePostAccountClient(
        async_create_clientsession(hass), "me@example.com", "secret", language
    )


async def test_login_runs_the_full_flow_and_redeems_the_code(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    client = _client(hass)

    await client.async_login()

    assert client._access_token == "access-1"
    assert client._refresh_token == "refresh-1"
    calls = {str(c[1]).split("?")[0]: c for c in aioclient_mock.mock_calls}
    # The password goes to B2C's SelfAsserted endpoint with the page's CSRF token.
    _, _, body, headers = calls[SELF_ASSERTED]
    assert body["signInName"] == "me@example.com"
    assert body["password"] == "secret"
    assert headers["X-CSRF-TOKEN"] == "csrf-token"
    # The code is redeemed with the PKCE verifier and the SPA's allowed origin.
    _, _, token_body, token_headers = calls[B2C_TOKEN_URL]
    assert token_body["code"] == "the-code"
    assert token_body["grant_type"] == "authorization_code"
    assert token_body["code_verifier"]
    assert token_headers["Origin"] == "https://www.post.at"


async def test_wrong_password_is_an_auth_error(hass, aioclient_mock):
    _mock_login(aioclient_mock, status="400")
    with pytest.raises(OesterreichischePostAuthError):
        await _client(hass).async_login()


async def test_login_page_that_is_not_b2c_is_an_api_error(hass, aioclient_mock):
    aioclient_mock.get(B2C_AUTHORIZE_URL, text="<html>maintenance</html>")
    with pytest.raises(OesterreichischePostApiError):
        await _client(hass).async_login()


async def test_login_page_http_error_is_an_api_error(hass, aioclient_mock):
    aioclient_mock.get(B2C_AUTHORIZE_URL, status=503)
    with pytest.raises(OesterreichischePostApiError):
        await _client(hass).async_login()


async def test_unparseable_sign_in_answer_is_an_api_error(hass, aioclient_mock):
    aioclient_mock.get(B2C_AUTHORIZE_URL, text=_login_page())
    aioclient_mock.post(SELF_ASSERTED, text="<html>oops</html>")
    with pytest.raises(OesterreichischePostApiError):
        await _client(hass).async_login()


async def test_missing_code_on_the_redirect_is_an_api_error(hass, aioclient_mock):
    _mock_login(aioclient_mock, location="https://www.post.at/v2/tnt?error=x")
    with pytest.raises(OesterreichischePostApiError, match="code"):
        await _client(hass).async_login()


async def test_token_endpoint_refusal_is_an_auth_error(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(B2C_AUTHORIZE_URL, text=_login_page())
    aioclient_mock.post(SELF_ASSERTED, json={"status": "200"})
    aioclient_mock.get(
        CONFIRMED, status=302, headers={"Location": "https://www.post.at/v2/tnt?code=c"}
    )
    aioclient_mock.post(B2C_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    with pytest.raises(OesterreichischePostAuthError):
        await _client(hass).async_login()


@pytest.mark.parametrize(
    "settings",
    [
        {"csrf": ""},
        {"hosts": {}},
        {"hosts": {"tenant": "", "policy": ""}},
        {"hosts": None},
    ],
)
def test_parse_settings_rejects_an_unexpected_shape(settings):
    with pytest.raises(OesterreichischePostApiError):
        _parse_settings(_login_page(**settings))


def test_parse_settings_rejects_broken_json():
    with pytest.raises(OesterreichischePostApiError):
        _parse_settings("var SETTINGS = {nope};\n")


async def test_list_parcels_returns_received_ones_only(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    aioclient_mock.post(
        ACCOUNT_LIST_URL,
        json={
            "data": {
                "pagedSendungen": {
                    "sendungen": [
                        {
                            "sendungsnummer": "111",
                            "isRecipient": True,
                            "sender": "Shop",
                            "recipientAddress": {"consigneeName": "Max Muster"},
                        },
                        {"sendungsnummer": "222", "isRecipient": False},
                        {"sendungsnummer": None},
                        "junk",
                        {"sendungsnummer": 333, "recipientAddress": None},
                    ]
                }
            }
        },
    )
    items = await _client(hass).async_list_parcels()
    assert items == [
        {"code": "111", "sender": "Shop", "receiver": "Max Muster"},
        {"code": "333", "sender": None, "receiver": None},
    ]
    # Bearer token and the language header went out.
    headers = aioclient_mock.mock_calls[-1][3]
    assert headers["Authorization"] == "Bearer access-1"
    assert headers["Accept-Language"] == "de"


async def test_list_parcels_tolerates_an_empty_account(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    aioclient_mock.post(ACCOUNT_LIST_URL, json={"data": {"pagedSendungen": None}})
    assert await _client(hass, "en").async_list_parcels() == []


async def test_details_return_alias_and_photo(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    aioclient_mock.post(
        ACCOUNT_DETAIL_URL,
        json={
            "data": {
                "shipment": {
                    "shipmentAlias": "Kopfhörer",
                    "sender": "Shop GmbH",
                    "shipmentImgUrl": "https://secure.post.at/storage/FMS|1|x|PLC",
                }
            }
        },
    )
    details = await _client(hass).async_get_details("111")
    assert details == {
        "alias": "Kopfhörer",
        "sender": "Shop GmbH",
        "image_url": "https://secure.post.at/storage/FMS|1|x|PLC",
    }
    sent = aioclient_mock.mock_calls[-1]
    assert sent[2]["variables"] == {"shipmentNumber": "111"}
    assert sent[3]["X-Client-Type"] == "postweb"


async def test_details_without_a_shipment_are_empty(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    aioclient_mock.post(ACCOUNT_DETAIL_URL, json={"data": {"shipment": None}})
    assert await _client(hass).async_get_details("111") == {
        "alias": None,
        "sender": None,
        "image_url": None,
    }


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (500, {}),
        (200, ["not", "an", "object"]),
        (200, {"errors": [{"message": "boom"}]}),
        (200, {"data": None}),
    ],
)
async def test_graphql_failures_are_api_errors(hass, aioclient_mock, status, payload):
    _mock_login(aioclient_mock)
    aioclient_mock.post(ACCOUNT_LIST_URL, status=status, json=payload)
    with pytest.raises(OesterreichischePostApiError):
        await _client(hass).async_list_parcels()


async def test_a_401_logs_in_again_once_then_gives_up(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    aioclient_mock.post(ACCOUNT_LIST_URL, status=401, json={})
    with pytest.raises(OesterreichischePostAuthError):
        await _client(hass).async_list_parcels()
    # The refresh token got a second chance, so the token endpoint ran twice.
    token_calls = [c for c in aioclient_mock.mock_calls if str(c[1]) == B2C_TOKEN_URL]
    assert len(token_calls) == 2


async def test_expired_token_is_renewed_with_the_refresh_token(hass, aioclient_mock):
    _mock_login(aioclient_mock)
    client = _client(hass)
    await client.async_login()
    client._expires_at = time.monotonic() - 1
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        B2C_TOKEN_URL, json=_token(access="access-2", refresh="refresh-2")
    )

    assert await client._async_token() == "access-2"
    _, _, body, _ = aioclient_mock.mock_calls[0]
    assert body["grant_type"] == "refresh_token"
    assert body["refresh_token"] == "refresh-1"
    assert client._refresh_token == "refresh-2"


async def test_a_refused_refresh_token_falls_back_to_a_full_login(hass, aioclient_mock):
    client = _client(hass)
    client._refresh_token = "stale"
    client._access_token = "old"
    client._expires_at = 0.0
    aioclient_mock.get(B2C_AUTHORIZE_URL, text=_login_page())
    aioclient_mock.post(SELF_ASSERTED, json={"status": "200"})
    aioclient_mock.get(
        CONFIRMED, status=302, headers={"Location": "https://www.post.at/v2/tnt?code=c"}
    )
    # aioclient_mock cannot vary a response per call, so patch the redeem step.
    real = account_module.OesterreichischePostAccountClient._async_redeem
    calls = []

    async def fake_redeem(self, grant):
        calls.append(grant["grant_type"])
        if grant["grant_type"] == "refresh_token":
            raise OesterreichischePostAuthError("refused")
        await real(self, grant)

    aioclient_mock.post(B2C_TOKEN_URL, json=_token(access="fresh"))
    with patch.object(
        account_module.OesterreichischePostAccountClient,
        "_async_redeem",
        fake_redeem,
    ):
        assert await client._async_token() == "fresh"
    assert calls == ["refresh_token", "authorization_code"]


async def test_a_valid_token_is_reused(hass):
    client = _client(hass)
    client._access_token = "kept"
    client._expires_at = time.monotonic() + 3600
    with patch.object(client, "async_login", new=AsyncMock()) as login:
        assert await client._async_token() == "kept"
    login.assert_not_called()


# -- B2C quirks seen against the live site ------------------------------------


def test_json_objects_reads_back_to_back_answers():
    body = '{"status":"400"}{"status":"400","message":"Wrong"}'
    assert account_module._json_objects(body) == [
        {"status": "400"},
        {"status": "400", "message": "Wrong"},
    ]
    assert account_module._json_objects('  {"status":"200"} ') == [{"status": "200"}]
    assert account_module._json_objects("[1]") == []  # not an object
    with pytest.raises(ValueError):
        account_module._json_objects("<html>")


def test_cookie_header_joins_the_jar_verbatim():
    assert account_module._cookie_header({}) == {}
    # ``=``, ``/`` and ``|`` stay exactly as the server issued them.
    jar = {"a|b": "x/y==", "c": "1"}
    assert account_module._cookie_header(jar) == {"Cookie": "a|b=x/y==; c=1"}


async def test_sign_in_sends_the_cookies_it_was_given_untouched(hass, aioclient_mock):
    """aiohttp's own jar re-encodes values and B2C answers 400, so we send them raw."""
    aioclient_mock.get(
        B2C_AUTHORIZE_URL,
        text=_login_page(),
        headers={"Set-Cookie": "x-ms-cpim-csrf=abc/def==; Path=/; Secure; HttpOnly"},
    )
    aioclient_mock.post(
        SELF_ASSERTED,
        text='{"status":"200"}',
        headers={"Set-Cookie": "x-ms-cpim-cache|1=ghi+jkl; Path=/; Secure"},
    )
    aioclient_mock.get(
        CONFIRMED,
        status=302,
        headers={"Location": "https://www.post.at/v2/tnt?code=the-code"},
    )
    aioclient_mock.post(B2C_TOKEN_URL, json=_token())

    await _client(hass).async_login()

    calls = {str(c[1]).split("?")[0]: c for c in aioclient_mock.mock_calls}
    assert calls[SELF_ASSERTED][3]["Cookie"] == "x-ms-cpim-csrf=abc/def=="
    # The confirm step carries the cookies from both earlier answers.
    assert calls[CONFIRMED][3]["Cookie"] == (
        "x-ms-cpim-csrf=abc/def==; x-ms-cpim-cache|1=ghi+jkl"
    )


async def test_a_wrong_password_answer_made_of_two_objects_is_an_auth_error(
    hass, aioclient_mock
):
    aioclient_mock.get(B2C_AUTHORIZE_URL, text=_login_page())
    aioclient_mock.post(
        SELF_ASSERTED,
        text='{"status":"400"}{"status":"400","message":"Wrong password"}',
    )
    with pytest.raises(OesterreichischePostAuthError):
        await _client(hass).async_login()


def test_a_cookie_the_server_expires_is_dropped():
    class Response:
        def __init__(self, headers):
            self.headers = type("H", (), {"getall": lambda _s, _k, _d=None: headers})()

    jar = {"gone": "1", "kept": "2"}
    account_module._absorb_cookies(
        Response(["gone=; Max-Age=0; Path=/", "kept=3; Path=/", "empty="]), jar
    )
    assert jar == {"kept": "3"}


async def test_an_empty_sign_in_answer_is_an_api_error(hass, aioclient_mock):
    aioclient_mock.get(B2C_AUTHORIZE_URL, text=_login_page())
    aioclient_mock.post(SELF_ASSERTED, text="   ")
    with pytest.raises(OesterreichischePostApiError, match="unparseable"):
        await _client(hass).async_login()
