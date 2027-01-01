# User Features

The Frank Energie integration provides both public and authenticated features.

Public features are available without signing in to a Frank Energie account. Authenticated features become available after providing valid Frank Energie credentials during setup.

## Public Features

The following functionality is available without authentication:

- Electricity prices
- Gas prices
- Price statistics
- Lowest price calculations
- Binary sensor indicating whether the electricity price is today's lowest
- Cheapest price windows
- Tomorrow price availability detection
- Frank Energie events
- Manual price refresh controls

The enabled-by-default **Tomorrow electricity prices available** binary sensor
reports publication through its `on`/`off` state, for public market-data setups and authenticated sites with electricity
contracts. Authenticated gas-only sites do not create the electricity sensor. See [Tomorrow Price Availability](entities.md#tomorrow-price-availability)
for missing-data, failure, and local-midnight behavior.
### Electricity Price Resolution

The integration supports multiple electricity market resolutions:

- `PT15M` (quarter-hourly pricing)
- `PT60M` (hourly pricing)

Resolution selection is available through Home Assistant entities.

## Authentication

Authentication is optional during setup.

Users can choose:

- Public market data only
- Full account integration with customer-specific data

## Contract Features

Authenticated users gain access to contract-related information such as:

- Contract information
- Contract status
- Contract pricing configuration
- Delivery site information
- Resolution configuration

## Consumption Features

Authenticated users may access:

- Electricity consumption
- Gas consumption
- Consumption summaries
- Historical usage information
- Monthly summaries

Authenticated users can also select an **Insight period** (day, month or year)
with full provider `items` under the `electricity`, `gas` or `feed_in`
attributes. The displayed Insight amounts use **Marktprijs+**: the market
price plus the sourcing fee and VAT. See the [Insight examples](examples.md#insight-selecting-a-day-month-or-year)
and [entity reference](entities.md#insight-selected-reporting-period).

## Cost Features

Cost-related entities may include:

- Current costs
- Historical costs
- Energy cost summaries
- Forecast information

## Invoice Features

Authenticated users may access:

- Invoice information
- Invoice summaries
- Billing information
- Historical invoice data

## Multi-Site Support

For customers with multiple delivery sites, the integration supports:

- Automatic delivery site discovery
- Site selection during setup
- Site reconfiguration
- Automatic filtering of active delivery sites

## Smart Charging

Supported accounts may expose Smart Charging information.

Features include:

- Smart Charging status
- Feature availability
- Provider information
- Subscription status information

## Smart Trading

The existing **User → Smart Trading** binary sensor shows whether the
service is activated. A battery can be idle while this sensor is on.
The sensor keeps its device, unique ID, entity ID and customizations.

With an SDK that supports `UserSmartTrading`, each signed-in entry reads
the selected delivery site's status once per settings refresh. Only
`is_activated` controls the sensor. The battery coordinator uses that same
result to request the site's inventory when active. Public entries make
neither request.

| Attribute | Meaning |
| --- | --- |
| `available_in_country` | Frank Energie offers the service in the country. |
| `available_on_site` | The selected delivery site is eligible. |
| `is_app_onboarding_available` | The app offers sign-up. |
| `has_accepted_terms` | The user has accepted the terms. |
| `user_created_at` | Creation time reported by Frank Energie, including the UTC offset and fractional seconds when present. Omitted when null. |

For example, the country and app flags can both be true while the site
flag is false and the sensor is off. A null result makes the state
**unknown**. A failed read makes it **unavailable**. Neither counts as an
empty battery inventory or triggers an account-wide retry. If a settings
refresh has started since a battery poll began, the old site authorization
is not sufficient to publish that inventory or update its cached settings.
Failed or cancelled polls preserve the previously accepted steering history.

SDK 2026.12.16 still uses account-level `Me.smartTrading` and battery
inventory. Once the site query is available, the old optional `user_id`
attribute disappears because the site response contains no user ID.
Remove any dependency on that attribute from templates and automations.

## Smart Feed-In

Supported accounts may expose Smart Feed-In information.

Features include:

- Smart Feed-In status
- Program participation status

## Smart HVAC

Supported accounts may expose the authenticated **Smart heating** binary sensor
(**Slim verwarmen** in Dutch, **Chauffage intelligent** in French). Its state
reflects `UserSmartHvac.isActivated` for the selected delivery site:

- `on`: the Smart HVAC **service** is activated.
- `off`: the service is not activated.
- `unavailable`: the activation value is missing/invalid or the settings
  coordinator is unavailable.

The sensor uses the `RUNNING` device class for the requested localized
active/inactive labels. **It does not mean the heat pump is currently running.**
The separate `available_on_site` attribute indicates service eligibility,
not activation. No device operating or steering status is exposed by this
binary sensor.

When Frank confirms activation for the delivery site, the **Smart heating**
service shows the number of linked devices and the site's profile information.
Each linked device, such as a heat pump, appears separately with its own
statuses, session dates, and total result. The **User** service shows the
account-level connection request count for activated sites. [Smart heating activation and equipment data](smart_hvac_activation.md)

## PV Systems

Supported accounts may expose photovoltaic (PV) system information.

Features include:

- Connected PV systems
- PV system manufacturer information
- PV system model information
- PV system onboarding status
- PV system count

The integration exposes metadata and status information reported by Frank Energie for connected photovoltaic installations.

## Smart Batteries

Supported battery systems expose additional functionality.

### Battery Monitoring

Battery-related entities may include:

- Battery status
- Battery sessions
- Battery configuration
- Self-consumption trading status
- Capacity information
- Maximum charge power
- Maximum discharge power
- Trading configuration

### Battery Mode Control

Users can directly control battery operating modes:

- Self Consumption
- Self Consumption Mix
- Imbalance Trading
- Trading

### Battery Trading Strategies

Available trading strategies may include:

- Balanced
- Conservative
- Aggressive
- Imbalance Only

### Self-Consumption Threshold

For batteries using Self Consumption Mix mode, a configurable electricity price threshold is available.

Supported range:

- Minimum: €0.20/kWh
- Maximum: €0.40/kWh
- Step size: €0.05/kWh

## Manual Refresh Controls

The integration provides manual refresh buttons.

Available refresh actions may include:

- Refresh Prices
- Refresh Battery Sessions

These controls are useful when verifying newly available data or troubleshooting synchronization issues.

## Resolution Management

The integration provides entities for managing electricity price resolution.

Available functionality may include:

- Current resolution
- Available resolutions
- Resolution change requests
- Effective dates
- Pending changes

## User Preferences

Additional user preference information may be available.

Examples include:

- Push notification price alerts
- Haptic feedback preference
- CO₂ compensation participation status

## Events

The integration fires Home Assistant events when important actions occur.

See:

- [Events](events.md)

## Notes

- Available features depend on your Frank Energie account.
- Available features depend on enabled Frank Energie services.
- Some entities are created dynamically based on available account data.
- Smart Charging, Smart Trading, Smart Feed-In, Smart HVAC, PV System, and Smart Battery features may not be available for all users.
- New features may automatically appear as Frank Energie expands API capabilities.
