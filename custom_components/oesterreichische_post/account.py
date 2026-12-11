"""Client for the optional post.at account (Azure AD B2C + Bearer GraphQL).

The account adds two things the keyless endpoint cannot give: the list of the
user's own parcels (so they do not have to be typed in) and per-parcel extras —
the recipient's name, the item description and the delivery photo.

Login is the website's own single-page-app flow driven without a browser:

1. ``GET authorize`` (code + PKCE) returns B2C's hosted sign-in page, whose
   ``SETTINGS`` blob carries the CSRF token and the transaction id.
2. ``POST SelfAsserted`` checks the e-mail and password.
3. ``GET .../confirmed`` answers with a 302 to the app's redirect URI; the
   ``code`` is read off its ``Location`` without following it.
4. ``POST token`` redeems the code. The SPA client only accepts that from an
   allowed origin, hence the ``Origin`` header.

The access token lives an hour. It is renewed with the refresh token, and a
refresh that fails falls back to a full login with the stored credentials.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp
from yarl import URL

from .api import OesterreichischePostApiError
from .const import (
    ACCOUNT_DETAIL_QUERY,
    ACCOUNT_DETAIL_URL,
    ACCOUNT_LIST_QUERY,
    ACCOUNT_LIST_URL,
    B2C_AUTHORIZE_URL,
    B2C_CLIENT_ID,
    B2C_HOST,
    B2C_ORIGIN,
    B2C_REDIRECT_URI,
    B2C_SCOPE,
    B2C_TOKEN_URL,
)

_LOGGER = logging.getLogger(__name__)

# Renew this long before the access token actually expires.
_EXPIRY_MARGIN_SECONDS = 120

_SETTINGS_RE = re.compile(r"var SETTINGS = (\{.*?\});\s*\n", re.DOTALL)


class OesterreichischePostAuthError(OesterreichischePostApiError):
    """Raised when post.at rejects the account's credentials or token."""


def _absorb_cookies(response: aiohttp.ClientResponse, jar: dict[str, str]) -> None:
    """Fold a response's ``Set-Cookie`` headers into ``jar`` (name -> value)."""
    for header in response.headers.getall("Set-Cookie", []):
        pair, *attrs = (part.strip() for part in header.split(";"))
        name, _, value = pair.partition("=")
        expired = any(a.lower() == "max-age=0" for a in attrs)
        if expired or not value:
            jar.pop(name, None)
        else:
            jar[name] = value


def _cookie_header(jar: dict[str, str]) -> dict[str, str]:
    """Return the ``Cookie`` header for ``jar`` (empty when it holds nothing)."""
    if not jar:
        return {}
    return {"Cookie": "; ".join(f"{name}={value}" for name, value in jar.items())}


def _json_objects(body: str) -> list[dict[str, Any]]:
    """Parse a body that holds one or more JSON objects back to back.

    B2C's sign-in answer is e.g. ``{"status":"400"}{"status":"400","message":…}``.
    """
    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    index = 0
    body = body.strip()
    while index < len(body):
        obj, index = decoder.raw_decode(body, index)
        if isinstance(obj, dict):
            objects.append(obj)
        while index < len(body) and body[index].isspace():
            index += 1
    return objects


def _pkce_pair() -> tuple[str, str]:
    """Return a PKCE ``(verifier, S256 challenge)`` pair."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class OesterreichischePostAccountClient:
    """Logs in to post.at and reads the account's parcels.

    ``session`` must not carry cookies of its own (create it with
    ``aiohttp.DummyCookieJar()``): B2C ties the CSRF token to cookies, and
    aiohttp's jar re-encodes their values so B2C answers ``400 Bad Request``.
    The sign-in therefore keeps its own cookie dict and sends it verbatim, the
    way a browser does.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        language: str | None = None,
    ) -> None:
        """Initialise the client; nothing is requested until first use."""
        self._session = session
        self._email = email
        self._password = password
        self._language = "de" if str(language or "").lower().startswith("de") else "en"
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at = 0.0

    # -- login -------------------------------------------------------------

    async def async_login(self) -> None:
        """Run the full B2C sign-in and store the resulting tokens.

        Raises :class:`OesterreichischePostAuthError` when the credentials are
        refused and :class:`OesterreichischePostApiError` when the flow does
        not look like the one this was written against.
        """
        verifier, challenge = _pkce_pair()
        params = {
            "client_id": B2C_CLIENT_ID,
            "redirect_uri": B2C_REDIRECT_URI,
            "response_type": "code",
            "scope": B2C_SCOPE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": secrets.token_urlsafe(16),
            "nonce": secrets.token_urlsafe(16),
            "response_mode": "query",
        }
        cookies: dict[str, str] = {}
        async with self._session.get(B2C_AUTHORIZE_URL, params=params) as response:
            if response.status != 200:
                raise OesterreichischePostApiError(
                    f"login page answered HTTP {response.status}"
                )
            page = await response.text()
            _absorb_cookies(response, cookies)

        settings = _parse_settings(page)
        tenant = settings["hosts"]["tenant"]
        policy = settings["hosts"]["policy"]
        api = settings["api"]
        csrf = settings["csrf"]
        trans_id = settings["transId"]

        # The transaction id is ``StateProperties=<base64>``; the page puts it in
        # the URL as it is, so it is not re-escaped here either (``encoded``).
        async with self._session.post(
            URL(
                f"{B2C_HOST}{tenant}/SelfAsserted?tx={trans_id}&p={policy}",
                encoded=True,
            ),
            headers={
                "X-CSRF-TOKEN": csrf,
                "X-Requested-With": "XMLHttpRequest",
                **_cookie_header(cookies),
            },
            data={
                "request_type": "RESPONSE",
                "signInName": self._email,
                "password": self._password,
            },
        ) as response:
            body = await response.text()
            _absorb_cookies(response, cookies)
        try:
            verdicts = _json_objects(body)
        except ValueError as err:
            raise OesterreichischePostApiError("unparseable sign-in answer") from err
        if not verdicts:
            raise OesterreichischePostApiError("unparseable sign-in answer")
        if str(verdicts[-1].get("status")) != "200":
            # B2C answers a wrong password, an unknown user and a locked account
            # alike with 400 + a message; none of them is fixable by retrying.
            raise OesterreichischePostAuthError("credentials rejected")

        async with self._session.get(
            URL(
                f"{B2C_HOST}{tenant}/api/{api}/confirmed"
                f"?rememberMe=false&csrf_token={csrf}&tx={trans_id}&p={policy}",
                encoded=True,
            ),
            headers=_cookie_header(cookies),
            allow_redirects=False,
        ) as response:
            location = response.headers.get("Location", "")
        code = parse_qs(urlparse(location).query).get("code", [None])[0]
        if not code:
            raise OesterreichischePostApiError("sign-in did not return a code")

        await self._async_redeem(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": B2C_REDIRECT_URI,
                "code_verifier": verifier,
            }
        )

    async def _async_redeem(self, grant: dict[str, str]) -> None:
        """Exchange a grant at the token endpoint and keep the tokens."""
        async with self._session.post(
            B2C_TOKEN_URL,
            data={"client_id": B2C_CLIENT_ID, "scope": B2C_SCOPE, **grant},
            headers={"Origin": B2C_ORIGIN},
        ) as response:
            status = response.status
            payload = await response.json(content_type=None)
        if (
            status != 200
            or not isinstance(payload, dict)
            or not payload.get("access_token")
        ):
            raise OesterreichischePostAuthError(f"token request failed (HTTP {status})")
        self._access_token = payload["access_token"]
        self._refresh_token = payload.get("refresh_token") or self._refresh_token
        self._expires_at = time.monotonic() + int(payload.get("expires_in") or 3600)

    async def _async_token(self) -> str:
        """Return a valid access token, renewing or logging in as needed."""
        if (
            self._access_token
            and time.monotonic() < self._expires_at - _EXPIRY_MARGIN_SECONDS
        ):
            return self._access_token
        if self._refresh_token:
            try:
                await self._async_redeem(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": self._refresh_token,
                    }
                )
            except OesterreichischePostAuthError:
                _LOGGER.debug("Refresh token refused, signing in again")
            else:
                return self._access_token  # type: ignore[return-value]
        await self.async_login()
        return self._access_token  # type: ignore[return-value]

    # -- data --------------------------------------------------------------

    async def _async_graphql(
        self, url: str, query: str, variables: dict[str, Any] | None, extra: dict
    ) -> dict[str, Any]:
        """POST one authenticated GraphQL request, retrying once on a 401."""
        for attempt in (0, 1):
            token = await self._async_token()
            async with self._session.post(
                url,
                json={"query": query, "variables": variables or {}},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept-Language": self._language,
                    **extra,
                },
            ) as response:
                status = response.status
                payload = await response.json(content_type=None)
            if status == 401 and attempt == 0:
                # A token the server no longer honours: force a new one.
                self._access_token = None
                self._expires_at = 0.0
                continue
            if status == 401:
                raise OesterreichischePostAuthError("access token refused")
            if status != 200 or not isinstance(payload, dict):
                raise OesterreichischePostApiError(f"HTTP {status}")
            if payload.get("errors"):
                raise OesterreichischePostApiError("GraphQL error")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise OesterreichischePostApiError("response carried no data object")
            return data
        raise OesterreichischePostApiError("unreachable")  # pragma: no cover

    async def async_list_parcels(self) -> list[dict[str, Any]]:
        """Return the account's received parcels, newest first.

        Each item is ``{code, sender, receiver}``; sent parcels are skipped.
        """
        data = await self._async_graphql(ACCOUNT_LIST_URL, ACCOUNT_LIST_QUERY, None, {})
        page = data.get("pagedSendungen") or {}
        items: list[dict[str, Any]] = []
        for item in page.get("sendungen") or []:
            if not isinstance(item, dict) or not item.get("sendungsnummer"):
                continue
            if item.get("isRecipient") is False:
                continue
            address = item.get("recipientAddress") or {}
            items.append(
                {
                    "code": str(item["sendungsnummer"]),
                    "sender": item.get("sender") or None,
                    "receiver": address.get("consigneeName") or None,
                }
            )
        return items

    async def async_get_details(self, code: str) -> dict[str, Any]:
        """Return ``{alias, sender, image_url}`` for one parcel (each may be ``None``)."""
        data = await self._async_graphql(
            ACCOUNT_DETAIL_URL,
            ACCOUNT_DETAIL_QUERY,
            {"shipmentNumber": code},
            {"X-Client-Type": "postweb"},
        )
        shipment = data.get("shipment") or {}
        return {
            "alias": shipment.get("shipmentAlias") or None,
            "sender": shipment.get("sender") or None,
            "image_url": shipment.get("shipmentImgUrl") or None,
        }


def _parse_settings(page: str) -> dict[str, Any]:
    """Pull B2C's ``SETTINGS`` blob out of the hosted sign-in page."""
    match = _SETTINGS_RE.search(page)
    if match is None:
        raise OesterreichischePostApiError("sign-in page has no SETTINGS")
    try:
        settings = json.loads(match.group(1))
        usable = (
            all(settings.get(key) for key in ("csrf", "transId", "api"))
            and settings["hosts"]["tenant"]
            and settings["hosts"]["policy"]
        )
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        raise OesterreichischePostApiError("unexpected sign-in page shape") from err
    if not usable:
        raise OesterreichischePostApiError("unexpected sign-in page shape")
    return settings
