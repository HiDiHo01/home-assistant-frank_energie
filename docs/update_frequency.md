# Update Frequency

This page describes how and when the Frank Energie integration retrieves and updates data.

## API Rate Limits

When the client reports `RateLimitException`, the affected resource records
its cooldown. Required requests that cannot use currently valid cached data
cause a temporary coordinator failure; the last successful data is retained,
but affected entities become unavailable until recovery. Current-price data
can remain available from cache only when the cached intervals cover the
current time for the contracted energy types. A throttle on optional tomorrow
prices or contract-resolution metadata does not make today's prices unavailable.

Invoice requests use an independent coordinator with the configured statistics
polling interval. A failed invoice request keeps its last successful result
but makes invoice-derived sensors unavailable without affecting usage, monthly
totals, or prices. An actual empty invoice response remains valid data.

If the API provides a retry delay, automatic polling waits for at least that
delay and does not run faster than its normal polling interval. Manual refreshes,
entry reloads, and setup retries also respect an active server deadline. Other
resources and config entries keep their own schedules. Authentication cooldowns
are shared by the affected entry's authenticated polls, without discarding
tokens or requesting new credentials.

Without a retry hint, normal resource polling applies. Automatic login and
renewal use the [shared authentication delay](#authenticated-data) to prevent
other coordinators from immediately repeating the request. A zero delay permits the
next explicit attempt and does not accelerate automatic polling. Cooldowns are
in memory and survive entry reloads within the running Home Assistant process.

## Seasonal usage history

Setup checks the local cache for previous electricity export. Background
history retrieval starts when a profile entity is enabled. All enabled
profiles share at most one history request per refresh at the statistics
interval (hourly by default, with a 15-minute minimum). The previous
calendar year comes first, followed by this year's closed months and
older years. The usual maintenance window and SDK cooldowns apply.

For a complete year the worker requests `YYYY` once across electricity,
gas and feed-in. A matching, fresh annual Insight result or a fully
verified cache needs no extra history request. The worker leaves the
selected Insight period unchanged. If only one month is due, it can
request that month directly. For example, a missing July in both gas and
electricity needs only one shared `YYYY-07` request after the annual query.

Verified months survive a restart and are due for rechecking after
30 days. A gap in annual data is eligible for a targeted request from
the next refresh. If a monthly request still lacks a stream, the worker
waits one day before retrying. A transient failure of the annual request
defers that batch for one day without triggering separate monthly calls.
A server rate limit follows its own deadline.

Disabled streams never trigger retries. Enabling another stream later
can retrieve a full year for it in one request, even when other streams
are already cached. When a retry omits a stream on
an unchanged invoice, previous verified readings retain their original
timestamps and recheck dates. Corrections invalidate the affected month.
The worker rechecks revisions before saving. Open months remain excluded.

Daily, monthly and yearly usage requests share the provider's cooldown. The
integration also honors a typed rate limit wrapped by the SDK in a usage
error. A token renewal limit still applies to all authenticated calls for
that entry.

With Recorder enabled, a provider delay on a seasonal history request
or a recovery request reserves the affected Amsterdam dates, even if
no poll runs on those days. Each delay can reserve up to 366 days ahead.
This storage limit never shortens the provider's cooldown. A rate limit
on ordinary daily polling alone does not start historical recovery.

Once polling resumes, the integration requests yesterday first. Each
successful daily fetch can then recover one older date for Recorder without
replacing the current Insight values. Recovery dates survive entry reloads
and Home Assistant restarts. Removing the entry deletes them.

## Previous-day price history

On upgrade, legacy price caches without explicit site and connection identity
fields cannot establish ownership and are ignored. If the first live response
lacks the previous-hour interval, that sensor remains temporarily unavailable.
Explicit null identities in a compatible public cache remain valid.

The price coordinator retains available Amsterdam-local previous-day intervals
when promoting tomorrow's prices and when refreshing today's prices. New
compatible intervals replace overlapping cached intervals; retained historical
intervals keep their original resolution. This preserves the previous-hour
and previous-quarter-hour sensors through midnight, including a compatible
resolution transition. History older than yesterday is pruned when merging
prices. If an interval is only partially superseded during a resolution
change, do not manufacture smaller intervals from the older price; uncovered
previous-hour sensor data remains unavailable until valid intervals arrive.
Missing historical data leaves these sensors unavailable; the coordinator
does not fetch additional history solely for these sensors.

## Electricity Prices

Electricity prices are retrieved from the Frank Energie API and updated automatically throughout the day.

The integration supports both:

- Hourly prices (`PT60M`)
- Quarter-hourly prices (`PT15M`)

Depending on the active market resolution, electricity price sensors may contain:

| Resolution | Prices per day |
|------------|---------------|
| PT60M | 24 |
| PT15M | 96 |

## API Maintenance Window

The Frank Energie API has a daily maintenance window between **00:00 and 01:00 UTC**.

During this period:

- API calls are intentionally skipped.
- The integration uses cached data when available.
- Existing sensors continue to use cached values.
- If no cached data exists, entities may temporarily become unavailable.

The integration automatically resumes normal operation after 01:00 UTC.

## Tomorrow's Prices

The integration starts checking for tomorrow's prices at approximately **11:00 UTC**.

A dedicated publication window is used:

| Window | Time (UTC) |
|----------|-----------|
| Publication start | 11:00 UTC |
| Publication end | 13:00 UTC |

Important notes:

- Publication time is controlled by upstream market operators.
- Tomorrow's prices may appear at any point within or after the publication window.
- The integration automatically retries when prices are not yet available.
- Cached prices remain available while waiting.
- The **tomorrow** cache has distinct publication horizons: electricity must cover the entire Amsterdam-local day (00:00–24:00), while gas is published only **from 00:00 through 06:00 local time**. Gas prices beyond 06:00 tomorrow are **not required** and should not trigger retries. All required intervals must be contiguous and non-overlapping. This is checked using the actual start/end timestamps (not entry counts), including spring/autumn DST changes; the gas window can contain 5, 6 or 7 elapsed hours.
- A partial tomorrow response remains cached, but the coordinator keeps retrying the missing intervals at the next eligible refresh. It only records a successful `last_fetch_tomorrow` when the complete day is validated.

When tomorrow's prices become available, the integration fires the following Home Assistant event:

```text
Event: frank_energie_event
Action: tomorrow_prices_available
```

See:

- [Events](events.md)

## Cache Behaviour

The integration maintains local caches for price and customer data.

This means:

- Existing prices remain available during temporary API interruptions.
- Cached data is used during the maintenance window.
- Historical prices are not immediately removed when the API temporarily returns no data.
- Sensor continuity is preserved whenever possible.

## Dynamic Update Intervals

The coordinator dynamically adjusts its refresh interval throughout the day.

Polling becomes more aggressive during important periods such as:

- Tomorrow price publication windows.
- Resolution transitions.
- Smart charging updates.
- Smart battery updates.

Outside these periods, the integration reduces API load by using less frequent updates.

## Monthly Costs and Meter-Reading Freshness

The authenticated MonthSummary sensors use the most recent cost amounts
reported by Frank Energie. A numeric zero is a valid reported amount; an
absent or malformed amount is unknown rather than a fabricated zero.

A returned `last_meter_reading_date` is the **last day processed by the
provider**, not the time the API request completed. It may legitimately lag
the current date. `meter_reading_day_completeness` describes that **one
reading day** (from 0 to 1), not the entire month; incomplete readings do
not suppress valid costs. The existing `Last update` attribute is retained.
The UTC `source_updated_at` attribute identifies the last successful,
non-null MonthSummary retrieval when available.

If the provider temporarily returns no new MonthSummary, an earlier
verified monthly estimate remains in memory for the same configuration entry
and delivery site. The original `source_updated_at` is preserved until
a new summary is successfully received. A month change alone does not
invalidate the previous estimate; this continuity does not turn it into a
newly verified bill or indicate the estimate's billing period.

No billing `period` is inferred from the meter-reading cutoff. The
statistics coordinator does not persist MonthSummary across a restart,
so a fresh process without a provider response cannot recreate an older
estimate. No additional API calls are made.

## Authenticated Data

Customer-specific data requires authentication.

Examples include:

- Contract information
- Consumption data
- Cost calculations
- Invoice information
- Smart charging data
- Smart battery data

The integration saves both replacement tokens when the client renews them,
including when a later data request fails. Home Assistant uses the saved
pair at the next startup.

If Frank Energie rejects the refresh token, the integration tries the saved
login once. Home Assistant asks you to sign in again if those credentials
are missing, unusable or explicitly rejected.

During a temporary authentication outage, account data may be unavailable.
The coordinators share a retry delay for that entry. It starts at 24–30
seconds, doubles after consecutive failures and caps at 15 minutes.
Verifying a replacement login for the same entry clears this local delay.
Changing only polling intervals leaves it in place. Server rate limits
still apply. Public price requests can continue without
account credentials while the integration is loaded. A failed initial setup
uses Home Assistant's setup retry mechanism.

## Resolution Changes

Frank Energie may temporarily expose different market resolutions while market data is being processed.

Examples:

- Configuration requests `PT15M`
- API temporarily returns `PT60M`

This behaviour is normal and temporary.

The integration automatically reconciles resolution differences and switches back when the preferred resolution becomes available.

Messages such as:

```text
Resolution drift detected (config=PT15M api=PT60M)
```

usually indicate a temporary upstream API state.

## Event-Driven Updates

The integration can fire Home Assistant events when important milestones occur.

Examples include:

- `tomorrow_prices_available`
- `lowest_price`
- `lowest_4p_price`
- `lowest_16p_price`

All events are emitted using:

```text
frank_energie_event
```

See:

- [Events](events.md)

## Troubleshooting

### Tomorrow's prices are unavailable

Possible causes:

- Prices have not yet been published.
- Publication is delayed by the market.
- The API is temporarily unavailable.

### Only 24 prices are available

Hourly pricing (`PT60M`) is currently active.

### 96 prices are available

Quarter-hourly pricing (`PT15M`) is currently active.

### No new data between 00:00 and 01:00 UTC

This is expected behaviour during the daily API maintenance window.

### Resolution drift detected

Temporary resolution drift is expected and normally resolves automatically without user intervention.

## Notes

- Publication times are determined by upstream market operators.
- Update frequencies may evolve as Frank Energie expands API capabilities.
- Temporary data delays do not necessarily indicate a problem with the integration.
