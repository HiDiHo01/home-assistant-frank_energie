# Architecture

This document describes the architecture of the Frank Energie Home Assistant integration.

The integration uses separate coordinators for prices, settings, statistics, invoices, batteries, chargers, vehicles, and PV systems. They share one API client per config entry while keeping their polling and availability independent.

## Monthly financial insights

The statistics coordinator fetches authenticated `MonthInsights` for the
selected delivery site and the current Amsterdam calendar month. When the
selected-site contract segments are known, the Costs device shares this
single response between one fixed-cost sensor, seven gas sensors for gas
contracts and fourteen import and export sensors for electricity contracts.
The source ID must end in the requested `|YYYY-MM` suffix. Its opaque prefix
stays out of entity attributes and logs. A failed read can retain values
only for the same entry, site and month. The coordinator marks this with
`is_retained` and keeps the original `source_updated_at`.
At Amsterdam month rollover, the existing midnight callback clears the old
comparison and forecasts without requesting data. The coordinator checks the
month again when a poll finishes. The sensors also reject expired snapshots
while the midnight callback is pending.

The pinned SDK preserves zero, signed values, absent comparison blocks and
missing meter dates. Use each comparison's own unit. The monthly forecast
`expectedCostsFeedIn` and the comparison `feedInDifference.expectedCosts`
have separate histories. The new sensors are snapshots without cumulative
statistics. See [monthly feed-in and fixed costs](entities.md#monthly-feed-in-and-fixed-costs).

## Seasonal usage history

`usage_history.py` discovers closed months from the selected site's invoice
start dates across all contracts returned for that site. Both annual Insight
reuse and background retrieval use the same index. A renewal leaves earlier
months eligible, including the month of the change. Multiple bills for one
month identify a single usage period. A fingerprint of unique invoice IDs
and amounts invalidates a changed month. Bill amounts never supply physical usage. A monthly summary
or a single complete meter day cannot establish full coverage.

The optional history coordinator groups closed invoice months by calendar
year. It can reuse a fresh annual Insight result for the same entry, site,
year and invoice revisions. Concurrent consumers share one SDK request
and the invoice revisions captured before it started. If a bill changes
while the request is in flight, only the unaffected months can be saved,
including when a second consumer joined after the correction.
The worker uses the typed data behind the `electricity.items`, `gas.items`
and `feed_in.items` attributes without reading sensor states, changing the
Insight period or writing intervals to Recorder.

An executor groups readings by their local start month in Europe/Amsterdam.
A row can cover a month only when explicit boundaries span exactly one
local calendar month. Otherwise the worker checks continuous days, hours
or quarters on the UTC timeline. This accounts for both clock changes.
Identical readings count once. Gaps, conflicts, ambiguous local times,
invalid amounts and incompatible units prevent verification of the
affected month. Missing months can be fetched individually using `YYYY-MM`.

The worker compares a supplied usage total with the sum for the same
complete request period, using relative and absolute tolerances of
`1e-9`. A conflicting annual total invalidates that stream for the
year. An incomplete year can still supply individually verified closed
months. Annual totals are never divided among months. Monetary amounts
have no effect on physical usage.

The private, versioned Home Assistant store holds monthly volumes and units,
check times, fingerprints and a flag for observed export scoped to the entry
and site. Each fetch retains volumes only for enabled streams.
Reloads reuse the same storage instance to serialize writes for that
entry. Removing the entry releases the instance after pending writes.
A positive daily export can set the flag before a profile is enabled.
No daily record or raw site identifier is saved. Removing the
entry deletes the store. See the [rollback instructions](troubleshooting.md#rolling-back-seasonal-usage-history)
before installing an older version. Only the current runtime may save new results.
`consumption_profile.py` computes the shares and projections when the
calendar or relevant history changes. The sensor platform reads these
snapshots without changing the selected reporting period. A fresh invoice
snapshot after each fetch prevents a superseded revision from contributing
to a newly published forecast.

## High-Level Architecture

```text
┌─────────────────────┐
│ Frank Energie API   │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│ python-frank-energie│
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│ DataUpdateCoordinator
│ coordinator.py      │
└──────────┬──────────┘
           │
           ├───────────── Sensors
           ├───────────── Binary Sensors
           ├───────────── Buttons
           ├───────────── Numbers
           └───────────── Selects
```

## Core Components

### Config Entry

The integration uses Home Assistant config entries.

Responsibilities:

- Setup
- Unload
- Migration
- Reauthentication
- Reconfiguration

The integration does not support YAML configuration.

### Setup lifecycle

Config-entry setup refreshes settings first, then fetches prices, statistics,
invoices, battery, charger, PV, vehicle and (when enabled) Smart HVAC data
concurrently. Only a selected annual Insight request waits for the initial
invoice refresh. Usage history can reuse that response if its original
invoice revisions still match. A failed invoice refresh leaves annual
Insight available for display without allowing reuse for usage history.
If initial setup fails or is cancelled, all outstanding refresh tasks are
cancelled and awaited before propagating the original error. A failure while
forwarding platforms triggers rollback of already forwarded platforms.

After failed setup, `entry.runtime_data` and the per-entry coordinator alias
are cleared. Home Assistant owns successful unload cleanup and registered
callbacks; a refused unload retains its active runtime. Importing this
integration does not alter the host Windows event-loop policy.

### Coordinator

The coordinator is the central component of the integration.

File:

```text
custom_components/frank_energie/coordinator.py
```

Responsibilities include:

- Authentication management
- Token renewal
- Market data retrieval
- User data retrieval
- Smart feature retrieval
- Dynamic polling intervals
- Event generation
- Cache management
- Entity updates

All entities obtain their state from coordinator data.

Entities should never communicate directly with the API.

Invoices have their own coordinator so a billing rate limit cannot make monthly
totals or usage unavailable. Invoice-derived cost sensors retain their existing
unique IDs and service devices. Monthly cost sensors can listen to invoice
updates for optional period descriptions without depending on invoice
availability for their values.

`rate_limit.py` guards public API method calls using the library's typed
`RateLimitException`. Cooldowns belong to a config entry and resource; token
renewal and silent-login cooldowns also gate that entry's subsequent authenticated coordinator polls.
Home Assistant deletes runtime data during unload. Cooldowns and the Recorder
import lock stay in memory outside `entry.runtime_data`. A separate private
store keeps only local dates, retry times and a site fingerprint for each
entry. The statistics coordinator can [recover a throttled day](update_frequency.md#seasonal-usage-history)
even after a restart. It checks the active coordinator and site again after
the last Recorder read, before submitting the batch or changing a retry
date. Daily and recovery requests queue valid hours immediately. They mark a
date complete only after Recorder accepts the batch with at least one valid
hour for each known electricity or gas contract on that local date. An empty
response or failed import leaves the day eligible for recovery.

If storage is unavailable, the integration retains changes in memory. After
a successful read it merges existing reservations before retrying the write.
After an atomic write, a separate reader checks the saved dates and deadlines.
If verification fails, the next queue access retries the write even when the
dates are unchanged. Removing the entry clears both stores and all in-memory
state.

## API Layer

The integration uses:

```text
python-frank-energie
```

The API library handles:

- Login
- Token refresh
- GraphQL communication
- Data parsing
- Data models
- Validation

The Home Assistant integration should remain thin and rely on the library for API-specific behavior.

## Data Flow

### Public Data

```text
Market API
    │
    ▼
Coordinator
    │
    ▼
Price Sensors
```

Examples:

- Electricity prices
- Gas prices
- Price statistics

### Authenticated Data

```text
Authentication
       │
       ▼
User API
       │
       ▼
Coordinator
       │
       ▼
Authenticated Entities
```

Examples:

- Contracts
- Consumption
- Costs
- Invoices
- Smart features

## Dynamic Entity Model

The integration creates entities dynamically.

Entity availability depends on:

- Account features
- Connected devices
- API responses
- Service availability

Examples:

- Smart Battery entities
- Smart Charging entities
- Smart Trading entities
- Smart Feed-In entities
- PV entities

This allows the integration to adapt automatically to account capabilities.

### Smart Battery sensor identity

Per-battery inventory, settings and summary sensors resolve current data by
provider battery ID, not list position. Unique IDs combine the config-entry ID,
a digest of the battery ID and the sensor key. Supported sensors register even
when summary or settings data is temporarily missing. The existing inventory
listener discovers new and returning batteries without requesting extra data.
Removed or missing data makes the corresponding sensor unavailable.

Legacy index-based registry entries are migrated in place only when their
config-entry and device ownership are verified and there is exactly one
candidate. Ambiguous entries are retained rather than deleted or guessed;
no additional sensor is registered for that ambiguous legacy identity. Existing
entity IDs and user registry settings are preserved by the in-place update.
The optional status sensors retain the installed-SDK capability gate.

## Entity Platforms

### Sensor Platform

Provides:

- Prices
- Statistics
- Consumption
- Costs
- Contract information
- Smart feature metadata

### Binary Sensor Platform

Provides:

- Feature availability
- Status indicators
- Configuration state

### Button Platform

Provides:

- Manual refresh actions
- Battery session refresh

### Number Platform

Provides:

- Battery threshold configuration

### Select Platform

Provides:

- Battery modes
- Trading strategies
- Resolution selection

## Authentication Architecture

Authentication is optional.

### Public Mode

No authentication required.

Provides:

- Market prices
- Price statistics
- Events

### Authenticated Mode

Provides:

- Account-specific data
- Smart features
- Battery functionality
- Consumption information

The coordinators share one SDK client per config entry. The common API
coordinator in `api_coordinator.py` serializes SDK authentication checks,
renewal and silent login. Resource reads can still run concurrently. It uses
`get_tokens()` to persist a complete rotation only while the entry still
holds the previous pair. A request that finishes after reconfiguration
cannot overwrite the replacement credentials.
On rotation, an older entry with credentials only in its data moves them
to options in the same update. The password is encrypted and existing
login options take precedence. If encryption is unavailable, the original
credentials stay in place until a later rotation.

## Update Architecture

The integration uses dynamic polling.

### Normal Operation

Polling frequency is adjusted based on:

- Data type
- Market publication windows
- API availability

### Tomorrow Price Publication Window

Tomorrow prices are checked beginning around:

```text
11:00 UTC
```

Polling frequency increases during the publication window to detect newly available prices.

### Maintenance Window

The integration respects the Frank Energie maintenance window:

```text
00:00 UTC - 01:00 UTC
```

During this period:

- API calls are skipped
- Cached data is used

## Event Architecture

The integration generates Home Assistant events.

Event type:

```text
frank_energie_event
```

Examples:

- tomorrow_prices_available
- lowest_price
- lowest_4p_price
- lowest_8p_price
- lowest_16p_price

Events are generated by coordinator state transitions.

See:

- events.md

## Resolution Handling

The integration supports multiple electricity resolutions.

Examples:

```text
PT15M
PT60M
```

The coordinator:

- Detects available resolutions
- Handles fallback behavior
- Detects resolution drift
- Updates related entities

## Smart Battery Architecture

Smart Battery functionality is discovered dynamically.

The coordinator retrieves:

- Battery configuration
- Battery sessions
- Battery summaries
- Trading information
- Self-consumption settings

Battery entities are created only when battery information is available.

## Smart Charging Architecture

Smart Charging functionality is exposed when available from the API.

Examples:

- Availability status
- Provider information
- Configuration state

## Diagnostics Architecture

Diagnostics are generated through:

```text
diagnostics.py
```

Responsibilities:

- Data collection
- Redaction
- Support reporting

Sensitive information is removed before diagnostics are exported.

## Reauthentication Flow

After a rejected refresh clears the SDK session, the next recovery step
is a single login using the saved credentials. A missing or rejected login
raises `ConfigEntryAuthFailed` so Home Assistant can start
`async_step_reauth`. Transient failures use the
[entry's retry policy](update_frequency.md#authenticated-data).
Only explicitly selected reads can repeat after authentication recovery.
The integration never automatically replays a failed settings change.
During price polling, an account failure can start the entry's reauthentication
flow without interrupting public prices. The last verified interval is valid
only for the same site and electricity connection. Smart Heating keeps
successful reads if another device summary fails.
Statistics keep successful results when a separate read needs session
recovery. If a historical request fails, the integration still saves
progress for days already imported into Recorder.

## Reconfiguration Flow

The integration supports:

```text
async_step_reconfigure
```

Used for:

- Site changes
- Configuration updates

## Design Principles

The integration follows these principles:

- Async-first design
- Coordinator-centric architecture
- Dynamic entity creation
- Minimal API requests
- Event-driven automation support
- Robust authentication handling
- Home Assistant Quality Scale compliance

## Related Documentation

- developer.md
- configuration.md
- diagnostics.md
- entities.md
- events.md
- smart_battery.md
- smart_charging.md
- update_frequency.md
