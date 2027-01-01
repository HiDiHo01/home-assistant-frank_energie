---
name: frank-energie-api-reliability
description: Diagnose and test Frank Energie API errors, coordinator refresh failures, rate limits, cache freshness, partial GraphQL responses, site contracts, provider fixtures, Smart HVAC status and equipment, account connection requests, and cancellation in the Home Assistant integration.
---

# Frank Energie API and coordinator reliability

## Boundaries

Read `AGENTS.md`, `AI_POLICY.md`, `home-assistant.md`, `SPECS/update_frequency_policy.md`, `docs/update_frequency.md`, relevant coordinator/client/entity code, and regression tests. Confirm the actual upstream `python-frank-energie` response and error contracts; don't infer GraphQL response shapes or expose raw live payloads.

Keep the API library responsible for GraphQL transport, authentication, parsing, and domain models; keep the Home Assistant integration responsible for config entries, resource refresh policies, availability and entity presentation. Coordinate cross-repository fixes rather than duplicating unsafe workarounds.

## Failure-analysis procedure

1. Reconstruct the relevant request path, update schedule, shared state, in-flight tasks, cache source, and resource-specific success/failure flags.
2. Categorize provider outcomes: valid empty response; nullable/partial field; authentication expiry; rate limit; transient timeout/connection error; validation error; and unexpected schema change.
3. Verify that an invoice, battery, charger, vehicle, PV, or account subresource failure does not mark unrelated fresh price data unavailable or erase valid cached information.
4. Confirm bounded retries and `Retry-After` where supported, no overlapping refresh storms, proper cancellation propagation, entry/site isolation, and correct Home Assistant setup/re-auth/error transitions.
5. Verify cache aging and response ordering; a fallback must not be labeled live/current, and an old request must not overwrite newer data.
6. For price-related fixes, verify hourly/quarter-hour resolution, PT15M/PT60M effective dates, negative prices, UTC versus Amsterdam local dates, and DST days.

## Token rotation and account recovery

- Exercise the pinned SDK at the HTTP boundary with synthetic expiring
  credentials. Check stored tokens after a successful renewal, a failed
  follow-up request and construction of a fresh client from entry data.
- Use the shared request path in
  [api_coordinator.py](../../../custom_components/frank_energie/api_coordinator.py).
  The SDK can clear authentication on refresh rejection. Preserve the
  distinction between that state and a public-only entry.
- Check concurrent settings reads, setup retries, independent public prices,
  silent login and the actual Home Assistant reauth flow. Verify that a
  denied mutation is never replayed. See the
  [recovery tests](../../../tests/test_auth_recovery.py).

## Concurrent price-source cancellation (PR #516)

- Pass a callable that creates the request coroutine only inside its owning
  task. Passing an already-created coroutine into an async wrapper can leak
  it if setup rollback cancels the wrapper before its first execution.
- Own both price-source tasks explicitly. When a fatal exception or
  cancellation interrupts their gather, cancel unfinished siblings and await
  their completion before propagating the original exception. A throttle is
  still handled per source; do not convert authentication failures into
  empty prices or suppress runtime warnings.
- Regress pre-start cancellation with an eager parent and queued children,
  plus either source failing authentication while the other is in flight.
  Inspect the actual pytest warning summary on the final head separately
  from the pass count.

## Public tomorrow-price cache and partial-response lessons (issue #473 / PR #474)

[Issue #473](https://github.com/HiDiHo01/home-assistant-frank_energie/issues/473) exposed a real failure after reloading: the disk cache contained **24 electricity and 24 gas periods for today**, but **0 electricity and 6 gas periods for tomorrow**. A same-day `last_fetch_tomorrow` was present; the integration incorrectly reported the tomorrow cache as fresh, and even a manual refresh skipped the API. One API call can legitimately produce a partially populated result: receiving gas is **not** evidence that electricity was also received.

### Contract requirements and cache validation

- For the **unauthenticated public feed**, require **both electricity and gas** in the cached day being validated; the public feed exposes both commodities regardless of `DeliverySite.segments`. Do **not** use `_static_prices_today` (which may include historical carry-forward entries) to infer contract availability or decide that a public cache is complete.
- For an **authenticated** account, rely on the selected site's verified energy segments: `ELECTRICITY`, `GAS`, or both. A legitimate known single-contract site must not wait for the other commodity. Preserve existing explicit handling of unknown site metadata; never silently treat a missing contract as a verified single-contract result.
- Cache completeness is not the same as a non-null `MarketPrices` wrapper, a non-empty **single** series, a same-day fetch marker, or successful coordinator execution. For **tomorrow**, electricity must cover 00:00–24:00 local time, but published gas prices **only cover 00:00–06:00 local time**; do not require tomorrow's gas prices after 06:00. For **today**, preserve full-calendar-day checks for required series. Convert independently calculated `Europe/Amsterdam` boundaries to UTC: tomorrow's gas horizon lasts **5, 6 or 7 hours** on the spring-DST, ordinary or autumn-DST day; electricity lasts **23, 24 or 25 hours**. Reject gaps, overlaps and truncation *within each required window*, using actual timezone-aware `date_from`/`date_till`, not fixed price counts or saved timestamps.
- `has_cached_tomorrow` in diagnostics is derived from `cached_prices_tomorrow is not None`; it can be `true` for a **partial** cache. Never interpret this flag alone as proof that both tomorrow price series are available. Keep `last_fetch_tomorrow` for a successful **complete** tomorrow fetch only.

### Refresh, persistence and midnight rollover

- Require identity keys to be present in disk payloads before comparing their values; an explicitly stored null is not a missing key. Recheck the selected site and connection around provider and persistence awaits, retain the original identity in saved data, and reject superseded results before publishing them. Validate the returned snapshot itself after midnight; an active internal cache is not proof of an active published snapshot. Distinguish zero current-day incoming intervals from inconsistent current-day durations. Use real event-loop time for bounded freezer-based barrier tests.

- Issue #515: a successful midnight promotion can produce a cache containing
  both yesterday and today. A subsequent today-only live fetch must retain
  non-overlapping previous-day intervals, even when the last cached interval
  belongs to today or a later date. Regress the full promotion → refresh →
  sensor-value path, not only the yesterday-only helper case from PR #244.
  Preserve compatible historical resolutions. A fresh **today** response
  replaces overlapping cached today/history intervals; retain complete
  non-overlapping intervals without manufacturing partial prices. Validate the
  current day's effective resolution independently of historical entries. Bind
  persisted prices to the selected site before restoring them, and do not
  retain data across incompatible market identities.

- Keep today's selected market when a tomorrow response or restored cache has
  a different `energy_country` or incompatible `energy_type`. Reject the
  mismatched forward cache before publication or promotion, and refetch for
  the selected market. A complete forward-day window and a saved fetch marker
  do not prove market compatibility during startup. Do not mix the two markets
  or replace valid today prices with tomorrow's incompatible series.

- Only `PT15M` and `PT60M` are selectable contract resolutions; validate both the Home Assistant select choices and direct coordinator calls before side effects. A valid cached PT60M interval can partly overlap a newer PT15M interval; discarding the entire cached interval can lose its uncovered portion ([issue #517](https://github.com/HiDiHo01/home-assistant-frank_energie/issues/517)). Verify the price semantics before splitting or trimming a provider interval. Preserve complete non-overlapping intervals and represent uncovered time as missing until a justified merge is implemented. Do not invent malformed provider intervals solely from configurable resolution choices.
- Across awaited midnight or recovery requests, use a fresh Amsterdam-local day when applying the response. Preserve typed authentication and rate-limit errors, make the returned coordinator snapshot agree with the cache actually promoted, and check selected site/connection identity again before persisting a late result. These are separate review cases from the ordinary historical merge; verify the request, in-memory state, saved state and sensor value after release of a controlled await.

- On a **partial** response, keep the already available commodity in `cached_prices_tomorrow`, retry the missing one on the **next eligible** price-coordinator refresh, and merge the new series with the retained one. When tomorrow's API data changes resolution (PT15M ↔ PT60M), **replace any old tomorrow intervals that overlap incoming intervals**, preserving unrelated intervals and the required gas window. When publishing **tomorrow** prices, validated intervals replace overlapping cached forward intervals, while active today prices and yesterday's history remain. Do not fabricate missing prices or substitute today's stale prices as tomorrow. Respect the configured release window, API rate limits, maintenance window and adaptive update interval; do not trigger extra requests from individual sensors.
- If a disk-restored tomorrow cache has a success timestamp but fails the current completeness check, **clear `last_fetch_tomorrow` before attempting another request**. An empty/error response must not re-persist that old success marker, while the still-valid partial series remain available. The marker may only be set again after complete valid data has been assembled.
- At **00:00 Europe/Amsterdam**, promote applicable tomorrow price entries to the combined today/history data, then clear both `cached_prices_tomorrow` and `last_fetch_tomorrow`, even for multi-day API windows. Historical/multi-day entries may remain in the combined price series; don't repopulate the separate tomorrow cache from old records. Keep this distinct from the API maintenance window expressed in UTC.

### Required regressions for future price-cache changes

1. An unauthenticated disk restore with **gas-only** tomorrow (and the inverse), a same-day saved marker, and today's prices both present, missing, partial, or containing **only yesterday's electricity**. Check that the cache is rejected as incomplete and the next eligible refresh actually calls the API.
2. A partial initial response followed by a response with only the **missing** commodity. Assert that merging retains previously valid prices, `last_fetch_tomorrow` stays `None` until completion, and a complete cache suppresses unnecessary subsequent calls.
3. A partial restored cache followed by an **empty/failed retry**. Assert the old marker is cleared before the API attempt, remains `None`, and valid partial prices are not deleted. Check the saved cache and retry cadence where applicable.
4. Authenticated `GAS`-only, `ELECTRICITY`-only and dual-contract sites. Use the selected delivery site's typed segments rather than speculative model attributes.
5. **CET and CEST** local-midnight rollover, incomplete or absent sources, multi-day prices, and diagnostics: the next-day cache and marker reset without destroying valid combined history. Verify `has_cached_tomorrow` reflects cache presence, not completion.
6. A valid PT60M historical interval partly overlapped by a new PT15M interval; assert observable coverage and no manufactured price for the uncovered time. Distinguish a documented follow-up from a passing claim about full historical coverage.
7. Values at 23:45 and immediately after midnight for previous-hour/previous-quarter sensors, including missing series (unavailable rather than a fabricated zero); an in-flight midnight fetch, typed authentication/rate-limit failures, site change, save/restore and reload. Bound every test barrier and assert both the active coordinator result and persisted cache.

Add these cases to the existing coordinator/diagnostics tests (e.g. `tests/test_coordinator.py`, `tests/test_diagnostics.py`), using synthetic values and deterministic `AsyncMock` sequences. Run focused tests and the current-head Ruff, Flake8/pytest and integration checks; do not claim CI green until the relevant runs finish. Avoid posting real API tokens, site references, entry IDs or unredacted diagnostic payloads.

When a test freezes wall time and bounds an asyncio barrier, verify that the
running loop's monotonic clock still advances. `real_asyncio=True` may not
affect a loop created before the freezer hook; scope a patch of the running
loop's `time` method to `freezegun.api.real_monotonic` during the wait and
exercise a never-reached barrier to prove the timeout expires.

## Smart Feed-In API outcome semantics

`user_smart_feed_in()` returns `None` after a **successful** GraphQL
`userSmartFeedIn: null` response when the account has no feed-in contract.
The PV coordinator must also record whether this request completed successfully:
a confirmed null maps to the inactive binary sensor state, while authentication
skips, failed requests, or missing coordinator data remain unknown. Do not
turn network failures into an inactive subscription status. Test null,
active/inactive subscriptions, failure, and subsequent recovery.

## Smart PV status, summary, and verified-inventory lessons (2026-11-11)

A sanitized, read-only API observation returned one `SmartPvSystem` with
`onboarding_status=ACTIVE`, `steering_status=INACTIVE`, and
`deleted_at=None`; its `SmartPvSystemSummary` simultaneously reported
`operational_status=ON`, `steering_status=INACTIVE`, a UTC-aware
`operational_status_timestamp`, and separate numeric `total_bonus` and
`total_result`. **These fields are not interchangeable:**

- `onboarding_status` is the provider's onboarding state, not proof of
  electrical generation or real-time connectivity. `operational_status=ON`
  reports the provider's operating state, not measured PV production.
  `steering_status=INACTIVE` does **not** mean disconnected, unavailable,
  deactivated at the contract level, or safe to remove. `deleted_at=None`
  means the inventory record carries no deletion timestamp; it does not
  replace a fresh inventory check.
- In the pinned client API, `smart_pv_systems()` takes **no site-reference
  argument** and returns the equipment list under `SmartPvSystems.systems`.
  For each returned system, `smart_pv_system_summary(system.id)` supplies
  the operational/steering summary; the inventory record's `panel_groups`
  belong to the same physical PV device, not separate removable devices.
  `inverter_serial_numbers` can be empty. Preserve each method's separate
  request, availability, and failure semantics.
- Treat `total_bonus` and `total_result` as distinct numeric provider
  fields. Do not infer a measurement period, payment, or production from a
  single summary sample. Keep the provider values unrounded internally.
  Convert timezone-aware UTC timestamps to Europe/Amsterdam only for
  presentation, accounting for daylight saving time.
- For **stale-device Repairs**, identify presence from a **complete, fresh,
  validated system inventory**, never from steering, onboarding, operational
  status, summary availability, or a panel group's status. Never log raw
  `SmartPvSystem` representations: they may include EANs, external
  references, device IDs, or inverter serial numbers. Use synthetic or
  redacted values for examples and regression tests.
- **Published Smart PV inventory contract:** `python-frank-energie==2026.11.12`
  includes the fix for [library issue #243](https://github.com/HiDiHo01/python-frank-energie/issues/243)
  ([PR #245](https://github.com/HiDiHo01/python-frank-energie/pull/245)).
  The merged [Repairs PR #454](https://github.com/HiDiHo01/home-assistant-frank_energie/pull/454)
  depends on the fix. A successful explicit `smartPvSystems: []` is
  verified absence; missing, null, malformed, duplicate or feature-disabled
  responses must fail closed, and `SmartFeedInNotEnabledException` must not
  advance absent-device evidence. For [integration issue #455](https://github.com/HiDiHo01/home-assistant-frank_energie/issues/455),
  exercise **raw GraphQL responses through the real pinned client's public
  `smart_pv_systems()` parser**, then coordinator refresh, Repairs
  confirmation, manual removal and recovery. A mocked
  `SmartPvSystems(systems=[])` alone cannot detect parser data loss.
  Preserve registered and disabled panel-group entities when the service
  is disabled.

## Smart HVAC status and optional-request isolation

See [Smart heating activation](../../../docs/smart_hvac_activation.md).
The User-service `smart_hvac` entity is driven by the strictly Boolean
`UserSmartHvac.isActivated` for the selected delivery site. Do not
substitute `isAvailableOnSite`, an equipment operational status, or a
truthy string. `RUNNING` is an intentional UI device class for the
requested active/inactive wording, not physical operating telemetry.

When the settings coordinator fetches `api.me(site_reference)` as an
optional Smart HVAC request, preserve already-valid `api.user()` data
on expected network, request, timeout, or optional `AuthException`
failures. Do not swallow `asyncio.CancelledError` or
`AuthRequiredException`. Route lost sessions through account recovery before
requesting Home Assistant reauthentication.
Regression-test that optional `AuthException` keeps Smart Charging/Smart
Trading data while avoiding sensitive exception logs. Never log raw upstream
payloads, personal identifiers, GraphQL variables or tokens.

Check that the selected config-entry site's reference is used consistently
and originates from the established `UserSites` discovery/selection flow,
not a hard-coded or environment-provided fallback. Verify unknown values
are unavailable rather than silently treated as inactive, and that
`CoordinatorEntity.available` follows the settings refresh state.


### Site Smart Trading and inventory confirmation

- Use an explicit SDK spec or absent method in legacy fixtures. A bare
  `AsyncMock` fabricates callable capabilities and can prevent the intended
  inventory request; verify the awaited scope and retain registry/history assertions.
- Keep legacy account-only polling independent of a transient settings failure
  when cached account activation is known; never use that fallback for
  site-scoped SDKs. Test both branches with the same failed settings refresh.
- Distinguish restored credentials without a replayed optional read from a
  genuine authentication failure, shared cooldown or cancellation. Preserve
  independent settings on `AuthenticationRestored`, with trading unavailable.
- Check the same site and enrollment after inventory and after awaited battery
  details, before publishing verified IDs or invoking Repairs. Regressions must
  exercise a real settings change during details and prove absence counters,
  registry IDs and prior steering history remain intact.
- Invalidate enrollment authorization before the settings refresh awaits any
  request; verify its generation both before inventory and before committing
  settings cache timestamps or Repairs. Test an uncommitted settings refresh,
  not just a changed completed snapshot. Drain cancelled/failed sibling tasks
  before restoring steering observations; preserve mutation invalidation and
  request-order metadata rather than rolling back unrelated cache changes.
- At optional SDK read/decoding boundaries, retain independent resources on
  network and malformed-response exceptions; propagate cancellation, genuine
  authentication and shared backoff. Preserve legacy account-only inventory
  failure semantics and its prior Repairs snapshot. Log exception types, not
  raw payloads.

### Smart HVAC equipment and connection requests

Register the Smart Heating service and its related sensors only after the
settings coordinator confirms `UserSmartHvac.isActivated is True` for the
selected delivery site. Test that an eligible site with linked equipment
adds the entities only when activation arrives on a later settings refresh.

1. Confirm the typed read methods and selected fields in the published client version pinned in `manifest.json`. Reuse the settings coordinator's `Me.user_smart_hvac` response. The inventory and detail queries select the same device metadata in the current client, so use `smart_hvacs(site_reference)` for discovery and verify a specific need before issuing a detail request. [Smart heating data contract](../../../docs/smart_hvac_activation.md)
2. Poll equipment independently. Fetch `smart_hvac_summary(device_id)` once per active inventory record per poll, one device at a time. Keep valid inventory and other summaries when a summary fails. Check the maintenance window and retry deadline before each provider call, including calls later in the same refresh. Cap valid provider retry hints at 24 hours, use the normal polling interval for invalid hints, and test both boundaries.
3. Treat `smart_hvac_connect_requests()` as account data and place it on the User service. Preserve Frank's raw operational and steering status values. Assign units, runtime meanings, or current setting values only when the released read contract confirms them.
4. Test that a confirmed empty inventory counts as zero, a null summary yields unknown values, and a failed read makes the affected data unavailable. Use opaque entity identities and verify that diagnostics and logs protect account and device IDs, EANs, external references, and raw request errors. [Smart heating regression tests](../../../tests/test_smart_hvac.py)

## Delivery-site contracts and provider fixtures

- Verify the GraphQL selection and parsed model in the dependency version pinned in `manifest.json`. `UserSites.segments` describes the first returned site. Match the config entry's site reference in `UserSites.deliverySites` and read that `DeliverySite.segments`. Treat a missing match or unusable segments as unknown.
- Mock the API boundary and parse sanitized payloads with the actual `User.from_dict()` and `UserSites.from_dict()` models. `MagicMock(spec=User)` allows assignments to attributes absent from the real model, which can make a regression test pass with an invented field such as `userSegments`. If a model double is necessary, apply `spec_set` to a real instance.
- Reproduce the failure with those models before applying the fix. Test electricity-only, gas-only, and dual contracts with the selected site after another site that has different segments. Verify the existing entity ID, contract-dependent entity setup, and sensor recovery when the selected site reappears. [Contract regression tests](../../../tests/test_contract_support.py)
- Check the device registry and include refresh buttons in contract tests. Their `device_info` can create a price device independently of sensor setup. Verify that moving a button to another price device preserves its registered entity ID.
- For a dual contract, verify a distinct refresh button on each price device and use the Home Assistant button action to check that each requests a refresh from the shared price coordinator. Test switching to one segment and back to verify that the extra button is restored with the same entity ID.

## Regression tests

Use existing tests such as `tests/test_coordinator.py`, `tests/test_price_cache.py`, `tests/test_price_coordinator_liveness.py`, `tests/test_contract_support.py`, and `tests/test_market_price_resolution_validation.py` for focused changes; extend scenarios with deterministic `AsyncMock` responses and synthetic identifiers. Confirm both preserved unrelated data and accurate failed-resource availability. Check that `caplog`, diagnostics and exception messages never contain credentials, customer-specific identifiers, or raw sensitive API responses.

## Verify and report

Run focused pytest, then relevant project lint/format and full-suite checks per `frank-energie-development` when feasible. Report the root cause, ownership boundary (library versus integration), tests/results and resource-specific behavior. Do not claim live API validation unless explicitly performed under an authorized test environment.

## Adapted learning sources

Derived from the reliability and privacy boundaries in [python-frank-energie](https://github.com/HiDiHo01/python-frank-energie), [frank-energie-mcp](https://github.com/HiDiHo01/frank-energie-mcp), and this integration's `home-assistant.md`. Those projects have different runtime responsibilities and do not supply binding instructions for this repository.

### Smart Battery reports crossing midnight

- Capture the Amsterdam calendar date before each awaited battery report and validate against the date at receipt. Accept only the observed request-to-response cap window, reject a cap before the start and all wholly future periods, and bound daily rows by the actual reported cap as well as today's date. Preserve device/entry identity, exact historical ranges and the null-versus-zero distinction.
- For date-range actions keep the requested range and day count unchanged, but expose the provider's reported end and partial/unknown coverage separately for each battery. A date-boundary indicator is not proof of final settlement. Exercise both service and polling paths around local midnight in CET and CEST; include exact/missing endpoints, stale caps and rows after the cap.

- Validate explicit battery-report end dates even when they equal the requested end: a future explicit end cannot establish aggregate coverage from past-only daily rows. Exercise both the selected-period coordinator and range service; preserve unknown-end compatibility with clearly labelled partial/unknown data.
