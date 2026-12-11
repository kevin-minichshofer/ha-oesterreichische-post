# Working in this repository

Home Assistant custom integration for **Österreichische Post** parcel tracking.
Distributed via HACS; not part of HA core. One carrier in the
[ha-parcel-integrations](https://github.com/ha-parcel-integrations) suite,
**generated from ha-carrier-template** — everything outside *Carrier-specific
notes* is suite-wide; when in doubt check the template or a sibling repo.
No DTO layer.

## Shared conventions — fetch when relevant

Suite-wide rules live in
[`.github/CONVENTIONS.md`](https://github.com/ha-parcel-integrations/.github/blob/main/CONVENTIONS.md)
and are **not** repeated here. Don't fetch it every session — fetch it **before**
you act in one of these areas:

| Before you … | Fetch `CONVENTIONS.md` § |
|---|---|
| touch entities, sensors, config/options flow, coordinator, diagnostics, translations | *Home Assistant developer docs* (its table points on to the canonical HA page — don't rely on memory) |
| add/rename a parcel field, a `ParcelStatus`, or a bus event; change the sort/first-refresh; touch unmapped-status logging | *Parcel contract* — exact key set, units, sort, events + suppression; `test_parcels.py::test_normalize_publishes_exactly_the_canonical_keys` guards the key set |
| ship anything while below 1.0.0 (unconfirmed data) | *Pre-1.0 releases* — one-shot WARNINGs for every guessed shape/code |
| consider "fixing" a lint/pattern the skill flags (poll interval, inline client, sync requests) | *Deliberate skill divergences* — likely intentional, don't re-flag |
| commit, bump, tag, release, or write release notes; add a feature without a test | *Workflow / Commits / Versioning / Testing* |

**Structure, options flow, dynamic polling and module layout are suite-wide**
and identical in every carrier — the authoritative spec is
[`ha-carrier-template/scaffold/CLAUDE.md`](https://github.com/ha-parcel-integrations/ha-carrier-template/blob/main/scaffold/CLAUDE.md).
This repo follows it exactly.

**Suite-wide tripwires, kept inline on purpose:**
- **First refresh in `__init__.py`, before `async_forward_entry_setups`** — from
  a forwarded platform HA can't catch `ConfigEntryNotReady` and half-sets-up the
  entry. Runtime-only; tests don't catch a regression.
- **Setup stale-entity sweep is scoped to `domain == "sensor"` and skips
  `non_parcel_unique_ids`** — else it deletes the refresh button / the
  summary+diagnostic sensors. Add a new non-parcel sensor's unique_id to the set.
- **Per-parcel sensors are removed by the summary sensor** via
  `entity_registry.async_remove` (self-removal races and leaves ghosts).

**API mechanics live in `carrier-research/oesterreichische-post/api/` (private
research repo)** — the keyless GraphQL endpoint, the query, the three-class
error model, the 21-value `TrackingState` vocabulary and the payload mapping, plus
the account-based surface behind Azure AD B2C. Do not duplicate them here.

## Carrier-specific decisions (integration only)

- **Keyless GraphQL, one POST per tracked number.** Without the optional post.at
  account nothing is user-supplied except the number itself, so there is **no
  reauth path** for the keyless calls: an endpoint that stops answering surfaces
  as an API error, not a credential prompt. Only the account calls can raise
  `ConfigEntryAuthFailed` (see the account bullets below).
- **The status comes from the newest event, not from the shipment.** Post's
  shipment-level `status` is display text, so it becomes `raw_status` while the
  canonical status is mapped from the newest `trackingStateKey`.
  **`sendungsEvents` arrives oldest-first** — the opposite of what this
  integration assumed until two real parcels were captured on 2026-10-17, which
  made every parcel report the status of its *first* scan (a delivered parcel
  read as `registered`). `_newest_event` now picks by timestamp rather than by
  position, for both the status and `delivered_at`, and falls back to the last
  qualifying event in wire order when a stamp will not parse.
- **Weight is kilograms, dimensions are centimetres.** Nothing in the payload
  names a unit; a user confirmed both against a real parcel (1.35 kg,
  86×13×8 cm) on 2026-12-09. The `text` string is built by this integration,
  not by Post.
- **No delivery time window has been seen yet.** `estimatedDelivery` was `null`
  on both parcels and `estimatedDeliveryDate` is display text with no year
  (`"Tuesday, 11/08"`, or `"No estimated delivery date available"`), so
  `planned_from`/`planned_to` stay `None` rather than being parsed out of prose.
  When a window does arrive it follows the parcel contract: a date is
  `00:00:00`-`23:59:59` Vienna, a moment ends at `23:59:59` the same day, and
  the window is emptied at `at_pickup_point`, `returning` and `delivered`.
- **A number Post does not know is not an error.** It reads as
  `registered` (Post's own synthesised `PENDING_INFORMATION`), because a printed
  label nobody has scanned is the normal state of a new parcel. Only the
  HTTP 400 `INVALID_ARGUMENT_IDENTITY_CODE` means "malformed", and it is the one
  thing the config flow and `track_parcel` reject — via
  `OesterreichischePostInvalidCodeError`, a subclass so the coordinator's
  existing except clause still catches it.
- **Post's 400 is the only format authority — there is no client-side shape
  check at all.** `valid_tracking_code` just requires a non-empty string;
  real tracking-number formats vary too much to guess a bound worth gating
  on. `async_verify_tracking_code` still calls Post itself and rejects only
  its dedicated `INVALID_ARGUMENT_IDENTITY_CODE` response. Unreachable means
  *accept* — an outage must not block adding a parcel.
- **Naive timestamps are anchored to `Europe/Vienna`, not UTC.** Post stamps in
  local time and Austria is one zone; reading them as UTC would shift every
  event and ETA by an hour or two. `_VIENNA` is resolved at import, never in the
  event loop.
- **`receiver` is always `None`** — the public surface has no recipient name.
  `deliveryAddressText` is free text, not a name, and stays in `raw`.
- **`pickup_point` passes Post's raw `branchkey` through, only while `pickup`
  is set.** Resolving it to a branch name needs a second keyless call to
  `bff/public/branches`; deliberately not made in phase 1. Whether `branchkey`
  is the pickup point's code on every parcel is unconfirmed, which is why a
  home-delivery parcel never publishes it.
- **Pickup points exist, so both pickup sensors exist.** `pickup` has no
  structured source yet (`deliveryType` is queried but its values are unseen):
  it is `True` once the current state or any event maps to `at_pickup_point`,
  and stays `True` after collection. A live parcel (2026-12-11) showed
  `readyForPickUp` then `notified` ("Pick-up code sent by email / SMS", two
  minutes later) and a `branchkey`, which settles `NOTIFIED` as the collection
  notice. Until a parcel is seen *en route* to a pickup point or still waiting,
  `en_route_to_pickup_point` and `awaiting_pickup` stay unverified; the delivery
  window is still awaiting a real parcel.
- **`unknown` is a state key Post really sends, not a vocabulary change.** It
  marks a scan with no state of its own, e.g. "item accepted by delivery person
  abroad" on an international parcel (seen 2026-12-11). It maps to `unknown` for a
  parcel and `None` for a history entry, silently (`_NO_STATE_KEY`); any *other*
  unmapped key still warns once.
- **`DELIVERY_PARKED` counts as delivered** and `DELIVERY_INTERUPTED` keeps
  Post's own typo — both come from the app's own logic, not from inference.
- **Pre-1.0 self-reporting** (`check_shipment_shape` + `_UNCERTAIN_STATUSES`):
  real parcels have not yet settled the remaining vocabulary, so a populated
  shipment missing a mapped field (`status`/`estimatedDelivery`/
  `shipper`/`weight`/`dimensions`) and the first sighting of
  `ALLES_POST` each log a one-shot WARNING with the issue link —
  **keys only, no values** (`shipper` and the address fields are PII).
  Presence is by key, so a present-but-null field stays silent. The pending
  placeholder never warns. Remove all of it once a live parcel settles the
  questions.
- **The post.at account is an optional add-on, not a replacement.** The entry
  stays the keyless hub; `entry.data` holds `email`/`password` only when the user
  signed in (`CONF_EMAIL`/`CONF_PASSWORD`, set in the first config-flow step,
  both fields optional, changeable via reconfigure, reauth asks for the password).
  Mechanics (private research repo has the capture): `account.py` drives the
  website's own B2C **auth-code + PKCE** flow without a browser — authorize page
  → `SelfAsserted` → `confirmed` 302 → `code` → token endpoint with
  `Origin: https://www.post.at` (the SPA client only redeems from there). Tokens
  are **never persisted**: the access token lives an hour, a refresh-token
  grant renews it, and a refused refresh falls back to a full login with the
  stored credentials. **Untested against real credentials by the author** — the
  first live login is the open verification.
- **Account parcels feed the existing keyless pipeline.** The account only
  supplies the *list of codes* (received parcels; sent ones are skipped — there
  are no outgoing sensors) and extras. Status, history, ETA still come from the
  public query per code, so the parcel contract and `normalize_parcel` are
  unchanged except for `receiver`/`sender`/`contents`, read from
  `raw["account"]` (`{sender, receiver, alias, image_url}`). `contents` precedence
  is the user's text, then Post's `shipmentAlias`. The public query's `shipper` is
  `null` on live parcels, so `sender` only exists via the account. The detail call
  also answers for a **hand-tracked number outside the account** (verified
  2026-12-11): it gives `sender` + `shipmentAlias` but `isMatched: false`, no
  recipient and no photo — so those get `raw["account"]` with just those two (cached
  once; an answer with neither is not cached and re-asked at most every 3 h, since
  the parcel may simply not be scanned yet). The authenticated detail call
  (`getShipment`: alias + `shipmentImgUrl`) is made once per account parcel.
  **The photo is taken at a distribution center, not on delivery** (the user's
  statement, 2026-12-11), so it can exist while the parcel is still on its way. An
  account parcel without one is asked about again hourly while active
  (`_PHOTO_RETRY_INTERVAL`), once more on the poll that sees it delivered, and then
  its detail is final (`_detail_settled`) and never asked for again — there is no
  watch period after delivery. An account **never suspends polling** (a new parcel
  can arrive any time), unlike a hand-entered list.
- **Delivered parcels are persisted** (`delivered.py::DeliveredStore`, one file
  `oesterreichische_post.delivered.<entry_id>`), so a restart no longer re-fetches
  every one of them (up to 50 with an account — the burst behind the 429s). What is
  stored: the public payload plus `raw["account"]`, and the account e-mail it was
  gathered for. On load they go straight into `_raw_cache`/`_delivered_codes`
  (and `_detail_settled`), so the first poll only asks about parcels that can still
  change. Only parcels whose detail is final are written (with an account, once
  `_detail_settled`); the file is rewritten only when the *set of codes* changes,
  since a stored parcel can't. A parcel that leaves the account/list leaves the
  file at the next poll. Extras written for a different e-mail are discarded on
  load (payload kept, extras fetched again). The file is deleted in
  `async_remove_entry`. The "N newest" delivered filter still only trims what is
  *shown*; everything delivered stays stored while it is tracked.
- **Parcel photo = one image entity**, unique id `<entry>_delivery_photo` (kept so
  existing dashboards/registry entries survive; the entity is named
  "Parcel photo" via translation key `parcel_photo`), only created with an
  account. It shows the photo of the parcel that **moved most recently** among the
  active *and* the delivered parcels (`image.py::_photo_moment`: newest event or
  delivery stamp). `shipmentImgUrl` is `secure.post.at/storage/FMS|…|PLC`, a public
  unguessable JPEG that Home Assistant fetches itself. The parcel contract has no
  image key, so the URL lives in `raw["account"]["image_url"]`. Diagnostics redact
  `image_url`, `alias`, `password`, `email`.
- **Requests are capped at 3 at a time and a 429 is retried**
  (`_MAX_CONCURRENT_REQUESTS`, a semaphore around the public per-parcel fetch and
  the account detail calls; `_RATE_LIMIT_RETRY_DELAYS` in `api.py`). Post answers
  a burst with HTTP 429 and no `Retry-After`: the first poll after a restart
  fetches every non-delivered parcel and, with an account, can be two dozen
  (seen 2026-12-11; capping at 4 still left two failures). Sequential calls at
  ~1.4/s were fine. A 429 waits 2 s, then 6 s (a `Retry-After`, capped at 15 s,
  wins) before it counts as a failure; a parcel that still fails is skipped until
  the next poll, never cached as empty.
- **The photo URL is percent-encoded before Home Assistant fetches it**
  (`image.py::_fetchable`). Post's URLs contain raw `|` (`.../FMS|id|guid|PLC`) and
  `secure.post.at` resets the connection on those (httpx `ReadError`, curl exit
  000), while `%7C` gets the JPEG. The first live run showed an entity whose state
  was set but whose picture never loaded (HTTP 500 from `image_proxy`, empty error
  in the log). `raw["account"]["image_url"]` keeps Post's own spelling.
- **Reload ownership:** the entry has an update listener, and newer Home Assistant
  warns when a flow also schedules a reload ("has an update listener and should use
  it"). So `_update_and_abort` only uses `async_update_reload_and_abort` when the
  entry has no listener yet (a reauth after a failed setup); otherwise it just
  updates the data and `_async_options_updated` reloads when the email/password
  differ from `runtime_data.credentials`, and merely refreshes for option changes.
- **Session hygiene:** B2C ties its CSRF token to cookies, and aiohttp's cookie jar
  makes B2C answer `400 Bad Request` (found live 2026-12-11; curl on the same
  request gets 200). So the account session is created with
  `aiohttp.DummyCookieJar()` and the sign-in keeps its own cookie dict, sent
  verbatim in a `Cookie` header (`_absorb_cookies`/`_cookie_header`). The `tx` value
  (`StateProperties=<base64>`) goes into the URL unescaped, as the page does
  (`yarl.URL(..., encoded=True)`). `SelfAsserted` can answer with several JSON
  objects back to back (`{"status":"400"}{"status":"400","message":…}`), read with
  `_json_objects`; the last one's `status` decides. The session is released with
  `session.detach()` — never `close()`, which HA flags.

## Running tests

```
python -m pytest tests/ --cov=custom_components.oesterreichische_post
```

Coverage must stay **above 95%** (silver `test-coverage` rule). Run before
committing. A code change updates the README + this file in the same commit;
the API reference lives in the private `carrier-research/oesterreichische-post/api/`,
not in this repo.

`tests/conftest.py` also clears `parcels.py`'s one-shot warning sets between
tests — they are module-level by design, which would otherwise make "does this
warn?" depend on test order.
