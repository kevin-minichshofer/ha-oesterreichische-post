"""Coordinator for the Österreichische Post parcel tracker integration.

Fetching and event firing only — the parcel mapping lives in :mod:`.parcels`.
That split is what lets the account-based variant swap this file out without
duplicating the mapping code.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import logging

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .account import OesterreichischePostAccountClient, OesterreichischePostAuthError
from .api import OesterreichischePostApiClient, OesterreichischePostApiError
from .const import (
    CONF_EMAIL,
    CONF_INCLUDE_HISTORY,
    CONF_PARCELS,
    CONF_TRACKING_CODE,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    HOT_INTERVAL_MINUTES,
    HOT_LOOKAHEAD_HOURS,
    MID_INTERVAL_MINUTES,
    QUIET_WINDOW_END_HOUR,
    QUIET_WINDOW_START_HOUR,
    STAGGER_MINUTES,
    ParcelStatus,
)
from .contents import ContentsStore
from .delivered import DeliveredStore
from .parcels import (
    apply_delivered_filter,
    current_state_key,
    map_event_status,
    normalize_parcel,
    sort_parcels_by_ts,
)

# Post answers a burst of requests with HTTP 429, and an account import can
# mean two dozen parcels on the first poll after a restart. Ask for a few at a
# time instead of all at once.
_MAX_CONCURRENT_REQUESTS = 3
# Post photographs a parcel at a distribution center, so the photo can exist
# long before delivery. An account parcel without one is asked about again this
# often while it is on its way; one more time when it is delivered; never after.
_PHOTO_RETRY_INTERVAL = timedelta(hours=1)
# A number Post knows nothing about yet answers the detail call with nothing;
# ask again this often until it does.
_EMPTY_DETAIL_RETRY_INTERVAL = timedelta(hours=3)

_LOGGER = logging.getLogger(__name__)


def _stagger_minutes(entry_id: str) -> int:
    """Deterministic per-install offset, stable across restarts."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % STAGGER_MINUTES


def _in_quiet_window(moment: datetime) -> bool:
    """Whether ``moment`` (local time) falls in the no-polling window."""
    return QUIET_WINDOW_START_HOUR <= moment.hour < QUIET_WINDOW_END_HOUR


def _next_anchor(now: datetime) -> datetime:
    """Return the next of the two daily anchors (00:00 / 06:00 local)."""
    six_today = now.replace(
        hour=QUIET_WINDOW_END_HOUR, minute=0, second=0, microsecond=0
    )
    if now < six_today:
        return six_today
    return (now + timedelta(days=1)).replace(
        hour=QUIET_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )


def _hottest_tier_minutes(active_parcels: list[dict], now: datetime) -> int | None:
    """Tier for the barcode-based model (Section 2.1).

    ``None`` means "stop polling entirely" — nothing is tracked, or every
    tracked parcel is already delivered (already filtered out of
    ``active_parcels`` by the caller).
    """
    if not active_parcels:
        return None

    for parcel in active_parcels:
        if parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
            continue
        planned_from = parcel.get("planned_from")
        if not planned_from:
            return HOT_INTERVAL_MINUTES
        planned_dt = dt_util.parse_datetime(planned_from)
        if planned_dt is None:
            return HOT_INTERVAL_MINUTES
        if dt_util.as_utc(now) >= dt_util.as_utc(planned_dt) - timedelta(
            hours=HOT_LOOKAHEAD_HOURS
        ):
            return HOT_INTERVAL_MINUTES

    return MID_INTERVAL_MINUTES


# Home Assistant floors the loop time when it schedules a refresh, so a poll
# aimed exactly at an anchor can fire up to a second early, land just outside
# the quiet window and reschedule itself for the same anchor in a tight loop.
_ANCHOR_SLACK = timedelta(seconds=2)


def _next_update_interval(
    now: datetime, tier_minutes: int | None, entry_id: str
) -> timedelta | None:
    """Turn a tier into the coordinator's next ``update_interval``.

    ``None`` fully suspends scheduling (``DataUpdateCoordinator`` honours
    this natively). Otherwise, clamp the naive next-due time forward to the
    next anchor whenever it would land inside the quiet window — including
    when ``now`` itself is already inside it (an anchor poll computing its
    own follow-up).
    """
    if tier_minutes is None:
        return None

    if _in_quiet_window(now):
        return _next_anchor(now) - now + _ANCHOR_SLACK

    stagger = timedelta(minutes=_stagger_minutes(entry_id))
    candidate = now + timedelta(minutes=tier_minutes) + stagger
    if _in_quiet_window(candidate):
        return _next_anchor(now) - now + _ANCHOR_SLACK
    return candidate - now


class OesterreichischePostCoordinator(DataUpdateCoordinator[list[dict]]):
    """Polls each tracked parcel and publishes the canonical parcel lists.

    This carrier has no account or parcel feed, so the tracked parcels are the
    tracking codes the user entered (stored in the entry options). Each is
    fetched individually and merged into one list; ``coordinator.data`` is the
    active (not-yet-delivered) parcels, ``self.delivered`` the rest.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: OesterreichischePostApiClient,
        entry: ConfigEntry,
        account: OesterreichischePostAccountClient | None = None,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Passing config_entry makes self.config_entry available on the
            # base class, which every helper below relies on.
            config_entry=entry,
            name=DOMAIN,
            # Recomputed at the end of every refresh — start with the hot
            # cadence so the very first poll, right after setup, happens
            # promptly regardless of what it finds.
            update_interval=timedelta(minutes=HOT_INTERVAL_MINUTES),
        )
        self._client = client
        # Optional post.at account: supplies extra tracking codes and, per
        # parcel, the recipient, item description and delivery photo.
        self._account = account
        # code -> {sender, receiver} from the last good account listing, so a
        # failed listing keeps the account's parcels instead of dropping them.
        self._account_items: dict[str, dict] = {}
        # code -> {alias, sender, image_url} from the per-parcel detail call, and
        # when a parcel was last asked about while that came back incomplete.
        self._account_details: dict[str, dict] = {}
        self._detail_checked_at: dict[str, datetime] = {}
        # Delivered parcels whose detail is final: asked about once after
        # delivery (or already had its photo), so never again.
        self._detail_settled: set[str] = set()
        self.contents_store = ContentsStore(hass, entry.entry_id)
        self.delivered_store = DeliveredStore(hass, entry.entry_id)
        self.delivered: list[dict] = []
        # id(parcel) -> the code the request was made with, so a contents
        # change can find the stored value for a parcel without a barcode or
        # whose reported barcode differs from the requested code.
        self._parcel_codes: dict[int, str] = {}
        # tracking_code -> last successful raw payload, so a transient fetch
        # failure or a not-found blip keeps the parcel visible instead of
        # dropping its sensor. Lives for the integration's lifetime (resets on
        # restart).
        self._raw_cache: dict[str, dict] = {}
        # Tracking codes confirmed delivered on a prior refresh — excluded
        # from the fetch this cycle since a delivered parcel's payload can
        # never change again. Keyed on the code the request was made with,
        # not the barcode (a never-scanned parcel has no barcode). Lives for
        # the integration's lifetime (resets on restart).
        self._delivered_codes: set[str] = set()
        # barcode -> last seen ParcelStatus / (planned_from, planned_to).
        # ``None`` on the first refresh so events are suppressed for parcels
        # that already existed when the integration started — otherwise every
        # restart would flood users with "registered" notifications.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        # Cached device id, attached to every fired event so device-trigger
        # automations can filter to this device.
        self._cached_device_id: str | None = None
        # Timestamp of the last successful poll (diagnostic sensor).
        self.last_success_time: datetime | None = None
        # Last tier computed by _hottest_tier_minutes — surfaced in
        # diagnostics; ``None`` before the first refresh and whenever polling
        # is fully suspended (nothing tracked, or everything delivered).
        self._current_tier_minutes: int | None = None

    @property
    def current_tier_minutes(self) -> int | None:
        """Tier minutes computed on the last refresh (diagnostics only)."""
        return self._current_tier_minutes

    @property
    def delivered_codes(self) -> set[str]:
        """Tracking codes currently skipped from the fetch (diagnostics only)."""
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve (and cache) this entry's device id for event payloads."""
        if self._cached_device_id is not None:
            return self._cached_device_id
        registry = dr.async_get(self.hass)
        device = next(
            iter(
                dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            ),
            None,
        )
        if device is not None:
            self._cached_device_id = device.id
        return self._cached_device_id

    def _tracked(self) -> list[str]:
        """Return the configured tracking codes."""
        return [
            item[CONF_TRACKING_CODE]
            for item in self.config_entry.options.get(CONF_PARCELS, [])
            if item.get(CONF_TRACKING_CODE)
        ]

    @property
    def has_account(self) -> bool:
        """Whether a post.at account is attached to this entry."""
        return self._account is not None

    async def _async_refresh_account(self) -> None:
        """Re-read the account's parcel list; keep the last one if it fails."""
        if self._account is None:
            return
        try:
            items = await self._account.async_list_parcels()
        except OesterreichischePostAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (OesterreichischePostApiError, aiohttp.ClientError) as err:
            _LOGGER.warning("Österreichische Post account listing failed: %s", err)
            return
        self._account_items = {item["code"]: item for item in items}

    def _account_email(self) -> str | None:
        """The post.at e-mail this entry signs in with, if any."""
        return self.config_entry.data.get(CONF_EMAIL) or None

    async def async_load_delivered(self) -> None:
        """Restore parcels that were delivered before the last restart.

        They are treated as already fetched, so the first poll asks Post only
        about parcels that can still change. With an account, their extras come
        back with them and count as final; without one (or after the account
        changed) the extras are fetched again, once.
        """
        stored = await self.delivered_store.async_load(self._account_email())
        for code, entry in stored.items():
            self._raw_cache[code] = entry["raw"]
            self._delivered_codes.add(code)
            account = entry["account"]
            if self._account is not None and account is not None:
                self._account_details[code] = dict(account)
                self._detail_settled.add(code)

    @callback
    def _persist_delivered(self, raws_by_code: dict[str, dict]) -> None:
        """Save the delivered parcels whose data is final."""
        parcels: dict[str, dict] = {}
        for code in self._delivered_codes:
            if self._account is not None and code not in self._detail_settled:
                continue
            raw = raws_by_code.get(code)
            if raw is None:
                continue
            parcels[code] = {
                "raw": {k: v for k, v in raw.items() if k != "account"},
                "account": raw.get("account"),
            }
        self.delivered_store.async_save(parcels, self._account_email())

    async def _async_attach_account(self, raws_by_code: dict[str, dict]) -> None:
        """Put the account's extras on each parcel's raw payload as ``account``.

        Account parcels get the listing's sender and recipient plus the detail
        call's description and photo. A number tracked by hand gets the detail
        call too — it works for any number — but that only yields the sender and
        the description: Post leaves the recipient and the photo to parcels
        matched to the account.

        The photo is taken at a distribution center, so it can appear while the
        parcel is on its way. An account parcel without one is asked about
        hourly until it has one, once more when it is delivered, and then the
        detail is final (``_detail_settled``) and never asked for again.
        """
        if self._account is None:
            return
        for stale in set(self._account_details) - set(raws_by_code):
            self._account_details.pop(stale, None)
            self._detail_checked_at.pop(stale, None)
            self._detail_settled.discard(stale)

        now = datetime.now(UTC)
        wanted: list[str] = []
        for code, raw in raws_by_code.items():
            if code in self._detail_settled:
                continue
            delivered = self._is_delivered(raw)
            detail = self._account_details.get(code)
            if code in self._account_items:
                if detail is None or (
                    not detail.get("image_url")
                    and (
                        delivered
                        or self._may_ask_again(code, now, _PHOTO_RETRY_INTERVAL)
                    )
                ):
                    wanted.append(code)
            elif detail is None and (
                delivered
                or self._may_ask_again(code, now, _EMPTY_DETAIL_RETRY_INTERVAL)
            ):
                wanted.append(code)

        limit = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)

        async def details(code: str) -> dict:
            async with limit:
                return await self._account.async_get_details(code)  # type: ignore[union-attr]

        results = await asyncio.gather(
            *(details(code) for code in wanted),
            return_exceptions=True,
        )
        answered: set[str] = set()
        for code, result in zip(wanted, results, strict=True):
            if isinstance(result, OesterreichischePostAuthError):
                raise ConfigEntryAuthFailed(str(result)) from result
            if isinstance(result, (OesterreichischePostApiError, aiohttp.ClientError)):
                _LOGGER.warning(
                    "Österreichische Post account details failed for %s: %s",
                    code,
                    result,
                )
                continue
            if isinstance(result, BaseException):
                raise result
            answered.add(code)
            self._detail_checked_at[code] = now
            # A number Post knows nothing about yet answers with nothing; do not
            # cache that for a hand-tracked one, or its sender would never show
            # up later. An account parcel always has its listing to go with it.
            if (
                code in self._account_items
                or result.get("alias")
                or result.get("sender")
            ):
                self._account_details[code] = result

        for code, raw in raws_by_code.items():
            if code in self._detail_settled or not self._is_delivered(raw):
                continue
            detail = self._account_details.get(code)
            if code in answered or (
                detail and (detail.get("image_url") or code not in self._account_items)
            ):
                self._detail_settled.add(code)

        for code, raw in raws_by_code.items():
            item = self._account_items.get(code)
            detail = self._account_details.get(code)
            if item is None and detail is None:
                raw.pop("account", None)
                continue
            # The detail call only fills gaps; its empty answers must not wipe
            # what the listing already gave.
            known = {k: v for k, v in (detail or {}).items() if v is not None}
            raw["account"] = {**(item or {}), **known}
            raw["account"].pop("code", None)
            raw["account"].setdefault("image_url", None)

    def _may_ask_again(self, code: str, now: datetime, interval: timedelta) -> bool:
        """Whether ``code`` was last asked about longer than ``interval`` ago."""
        checked = self._detail_checked_at.get(code)
        return checked is None or now - checked >= interval

    @staticmethod
    def _is_delivered(raw: dict) -> bool:
        """Whether a raw payload's newest state is a delivered one."""
        return map_event_status(current_state_key(raw)) is ParcelStatus.DELIVERED

    @property
    def _include_history(self) -> bool:
        """Whether the opt-in per-parcel history option is enabled."""
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    def _apply_contents(self, parcel: dict, code: object) -> dict:
        """Put the user's own contents text over the carrier's, when there is one."""
        user_value = self.contents_store.get(code)
        if user_value is not None:
            parcel["contents"] = user_value
        return parcel

    @callback
    def async_reapply_contents(self) -> None:
        """Re-read the contents store into the published parcels, without a poll."""
        for parcel in [*(self.data or []), *self.delivered]:
            code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
            parcel["contents"] = None
            self._apply_contents(parcel, code)
        self.async_update_listeners()

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            now = dt_util.now()
            tier = _hottest_tier_minutes(self.data or [], now)
            self.update_interval = _next_update_interval(
                now,
                tier if tier is not None else MID_INTERVAL_MINUTES,
                self.config_entry.entry_id,
            )
            raise

    async def _async_poll(self) -> list[dict]:
        """Fetch every tracked parcel and split into active vs delivered."""
        await self._async_refresh_account()
        # The user's own list first, then whatever the account adds.
        codes = list(dict.fromkeys([*self._tracked(), *self._account_items]))

        # Drop cache entries for parcels the user no longer follows, so the
        # cache stays bounded.
        tracked_codes = set(codes)
        self._raw_cache = {
            code: raw for code, raw in self._raw_cache.items() if code in tracked_codes
        }
        self._delivered_codes &= tracked_codes

        # A delivered parcel's payload can never change again, so it is
        # dropped from the fetch — not from ``codes``/the options list, which
        # stays untouched until the user removes it by hand.
        codes_to_fetch = [code for code in codes if code not in self._delivered_codes]

        limit = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)

        async def fetch(code: str) -> dict | None:
            async with limit:
                return await self._client.async_get_parcel(code)

        results = await asyncio.gather(
            *(fetch(code) for code in codes_to_fetch),
            return_exceptions=True,
        )

        raws_by_code: dict[str, dict] = {}
        errors = 0
        for code, result in zip(codes_to_fetch, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(
                    result, (OesterreichischePostApiError, aiohttp.ClientError)
                ):
                    raise result
                errors += 1
                _LOGGER.warning(
                    "Österreichische Post fetch failed for %s: %s", code, result
                )
                cached = self._raw_cache.get(code)
                if cached is not None:
                    raws_by_code[code] = cached
                continue

            if result is None:
                # Unknown code, or not scanned yet. Keep prior data if we have
                # it, otherwise show a pending placeholder so the user still
                # sees the parcel they asked us to track.
                raws_by_code[code] = self._raw_cache.get(code) or {
                    "activeIdentityCode": code
                }
                continue

            # The response's own tracking number can be missing on edge
            # payloads; fall back to the code we asked for so the sensor keeps
            # its key.
            result.setdefault("activeIdentityCode", code)
            self._raw_cache[code] = result
            raws_by_code[code] = result

        # Codes skipped from the fetch above (already confirmed delivered) —
        # re-add their cached payload so the delivered sensor keeps its data
        # until the retention filter drops it.
        for code in self._delivered_codes:
            cached = self._raw_cache.get(code)
            if cached is not None:
                raws_by_code[code] = cached

        if codes_to_fetch and errors == len(codes_to_fetch) and not raws_by_code:
            raise UpdateFailed(
                "Österreichische Post unreachable for all tracked parcels"
            )

        await self._async_attach_account(raws_by_code)

        include_history = self._include_history
        entries = [
            (
                code,
                self._apply_contents(
                    normalize_parcel(raw, include_history=include_history), code
                ),
            )
            for code, raw in raws_by_code.items()
        ]
        self._parcel_codes = {id(parcel): code for code, parcel in entries}
        active = [parcel for _, parcel in entries if not parcel["delivered"]]
        delivered = [parcel for _, parcel in entries if parcel["delivered"]]
        # Rebuilt fresh from this cycle's data — a code whose payload just
        # flipped to delivered is skipped starting next cycle; one that
        # somehow un-delivers (should not happen, but the fetch list must
        # never permanently drop a code) rejoins it automatically.
        self._delivered_codes = {
            code for code, parcel in entries if parcel["delivered"]
        }
        self._persist_delivered(raws_by_code)

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        incoming = normalized_active + delivered_sorted
        self._fire_change_events(incoming)
        self._known_state = {
            parcel["barcode"]: parcel["status"]
            for parcel in incoming
            if parcel.get("barcode")
        }
        self._known_delivery_times = {
            parcel["barcode"]: (parcel.get("planned_from"), parcel.get("planned_to"))
            for parcel in incoming
            if parcel.get("barcode")
        }

        # Only stamp the diagnostic timestamp when at least one fetch actually
        # succeeded (or nothing needed fetching) — a poll served entirely from
        # cache must not present itself as a successful update.
        if not codes_to_fetch or errors < len(codes_to_fetch):
            self.last_success_time = datetime.now(UTC)

        now = dt_util.now()
        self._current_tier_minutes = _hottest_tier_minutes(normalized_active, now)
        if self._current_tier_minutes is None and self._account is not None:
            # An account can hand us a new parcel at any time, so it never
            # fully suspends polling the way a hand-entered list does.
            self._current_tier_minutes = MID_INTERVAL_MINUTES
        self.update_interval = _next_update_interval(
            now, self._current_tier_minutes, self.config_entry.entry_id
        )
        return normalized_active

    def _fire_change_events(self, parcels: list[dict]) -> None:
        """Fire registered / status-changed / delivered / delivery-time events.

        Silent on the very first refresh — we cannot know which parcels are
        genuinely new versus already present before HA started.

        The event contract, identical across the suite:

        * every payload is the full normalised parcel plus ``device_id``;
        * the hop **to** ``delivered`` fires only ``_parcel_delivered``, never
          also ``_parcel_status_changed``;
        * a barcode first seen already-delivered fires nothing;
        * ``registered`` only fires for a new, not-yet-delivered barcode;
        * an ETA going ``value → null`` is intentionally silent — the carrier
          just lost the window, which is not worth waking someone up for.
        """
        if self._known_state is None:
            return

        known_times = self._known_delivery_times or {}
        device_id = self._device_id()

        for parcel in parcels:
            barcode = parcel.get("barcode")
            if not barcode:
                continue
            new_status = parcel["status"]
            if barcode not in self._known_state:
                if new_status != ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_registered",
                        {**parcel, "device_id": device_id},
                    )
                continue

            if self._known_state[barcode] != new_status:
                if new_status == ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_delivered",
                        {**parcel, "device_id": device_id},
                    )
                else:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_status_changed",
                        {
                            **parcel,
                            "device_id": device_id,
                            "old_status": self._known_state[barcode],
                            "new_status": new_status,
                        },
                    )

            old_from, old_to = known_times.get(barcode, (None, None))
            new_from = parcel.get("planned_from")
            new_to = parcel.get("planned_to")
            from_changed = new_from is not None and new_from != old_from
            to_changed = new_to is not None and new_to != old_to
            if from_changed or to_changed:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_parcel_delivery_time_changed",
                    {
                        **parcel,
                        "device_id": device_id,
                        "old_planned_from": old_from,
                        "new_planned_from": new_from,
                        "old_planned_to": old_to,
                        "new_planned_to": new_to,
                    },
                )
