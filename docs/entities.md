# Entities

The Frank Energie integration creates Home Assistant entities dynamically based on the data available for your account and enabled features.

The exact entities that are created depend on:

- Whether you are logged in to your Frank Energie account
- Available Frank Energie API features
- Connected smart charging devices
- Connected smart batteries
- Active energy contracts
- Market price resolution (hourly or quarter-hourly)

## Entity Platforms

The integration may create entities from the following Home Assistant platforms.

| Platform | Description |
|-----------|-------------|
| Sensor | Electricity prices, gas prices, costs, contracts, invoices, smart charging and battery information |
| Binary Sensor | Status indicators, feature availability and configuration states |
| Select | Smart charging and smart battery configuration options |
| Date | Start and end of the selected Smart Battery reporting period |
| Text | Editable reporting period for authenticated Insight data |
| Number | Configurable charging and battery settings |
| Button | Actions such as refreshing data or synchronizing connected services |

## Public Entities

These entities are available without logging in.

### Electricity Prices

Electricity price entities provide information such as:

- Current electricity price
- Average electricity price
- Lowest electricity price
- Highest electricity price
- Today's prices
- Tomorrow's prices
- Cheapest consecutive price periods
- Price statistics

The **Electricity price is lowest today** binary sensor is enabled by default
under the electricity prices device, with or without authentication. It is `on`
when the current all-in electricity price equals the lowest all-in price for the
current calendar day in `Europe/Amsterdam`, and `off` during other price periods.
Every period tied for the minimum switches it on, including zero or negative
prices. It follows the available hourly or quarter-hourly intervals without
rounding prices or making additional API requests.

Today's intervals must cover the whole local day without gaps or overlaps.
Changing between hourly and quarter-hourly prices tomorrow does not affect
today's comparison. The state is `unknown` if today's coverage is incomplete or
invalid, the active interval is missing, or any of today's prices is non-finite.
A failed price coordinator makes the entity `unavailable`.

Depending on the market configuration, electricity prices may be available as:

- Hourly prices (24 prices per day)
- Quarter-hourly prices (96 prices per day)

### Tomorrow Price Availability

The **Tomorrow electricity prices available** binary sensor (key
`tomorrow_prices_available`) is enabled by default for public setups and authenticated sites with an
electricity contract. It belongs to the existing **Prices** service device.
It is not created for authenticated gas-only sites.

- `on`: at least one electricity price period for tomorrow is present.
- `off`: electricity data is present, but contains no periods for tomorrow yet.
- `unknown`: electricity data is missing.
- `unavailable`: the price coordinator's last update failed.

Tomorrow follows the Europe/Amsterdam calendar, including daylight-saving changes.
Zero and negative prices count as available. Gas prices alone do not turn this
electricity indicator on. A partial publication can turn it on; it does not
guarantee a complete day of prices.

The sensor follows the existing price coordinator and cached prices without extra
API requests or a separate publication-hour cutoff. It resets at local midnight
unless prices for the new tomorrow are already present. Use an `off` to `on` state
trigger for notifications when tomorrow's electricity prices arrive.

### Gas Prices

Gas price entities provide:

- Current gas price
- Today's gas price
- Tomorrow's gas price (when available)
- Gas price statistics

## Authenticated Entities

After signing in with a Frank Energie account, additional customer-specific entities become available.

### Contract Entities

Contract entities may include:

- Contract information
- Contract status
- Contract type
- Delivery address
- Site information

The **Segments** sensor (NL/NL-BE **Segmenten**) shows the energy types for the
configured delivery site. Its state is `ELECTRICITY`, `GAS`, or
`ELECTRICITY, GAS`. It is unavailable when the API has no usable segments for
that site.

For signed-in entries, the configured delivery site determines where the
**Refresh Prices** buttons appear.

| Site segments | Devices with a refresh button |
|---|---|
| `ELECTRICITY` | Electricity Prices |
| `GAS` | Gas Prices |
| `ELECTRICITY` and `GAS` | Electricity Prices and Gas Prices |

For a combined contract, either button requests a refresh from the same price
coordinator. The original button keeps its registered entity ID when the
integration moves it or adds the second button.

### Consumption Entities

Consumption entities may include:

- Electricity consumption
- Gas consumption
- Monthly usage
- Yearly usage
- Forecast usage

### Insight: Selected Reporting Period

The authenticated **Frank Energie - Inzicht / Insight** device includes an
**Insight period** text entity. Select a year (`YYYY`), a month
(`YYYY-MM`) or a day (`YYYY-MM-DD`), with yesterday in
`Europe/Amsterdam` as the default.

The six existing Insight sensors retain their unique IDs, but use the
selected period's totals. Each pair shares a nested category attribute:

| Sensors | Category attribute | Additional attribute |
| --- | --- | --- |
| Electricity consumption and costs | `electricity` | `selected_period` |
| Gas consumption and costs | `gas` | `selected_period` |
| Feed-in and compensation | `feed_in` | `selected_period` |

New Dutch entity IDs no longer end in `_gisteren`. For example,
`sensor.frank_energie_inzicht_kosten_elektriciteit` replaces
`sensor.frank_energie_inzicht_kosten_elektriciteit_gisteren`. Existing
standard Dutch IDs are renamed when the new ID is available; manually
customized IDs stay unchanged. The display names no longer include a
reporting-period suffix. Update any affected entity ID references and use
`selected_period` to see which period the sensor represents.

Each available category exposes `usage_total`, `costs_total`,
`unit` and the complete provider `items` list for that period.

Electricity consumption is unavailable while the selected period is pending
or the consumption total is missing. A zero total with no intervals and no
cost total is treated as pending. A reading or a cost total (including zero)
confirms zero consumption. Nonzero consumption is shown even if costs are
still pending.

**Pricing basis:** the monetary amounts shown in Insight use **Marktprijs+**:
market price **plus the sourcing fee and VAT**. They do not represent the
market price alone, regardless of whether a day, month, or year is selected.
Previously used attribute labels containing `yesterday`, such as
`Electricity costs yesterday`, are no longer available; update templates
accordingly. Full-year item lists may use considerable Recorder storage.

The old, default-disabled **Electricity costs this month** sensor was removed
because it used yesterday's cost rather than a monthly total. Previously
registered instances of this obsolete sensor are cleaned up automatically
on setup. Select `YYYY-MM` in **Insight period** to retrieve monthly costs
through the supported Insight electricity costs sensor.

These changing snapshots are **not cumulative Energy Dashboard meters**.
The separate Recorder Energy Dashboard History import is unaffected.
See [Insight examples](examples.md#insight-selecting-a-day-month-or-year).

### Seasonal usage profiles

Open the **Insight** device under **Settings → Devices & services → Frank
Energie**. Enable the individual entities you need from the disabled entities
list. The integration offers these four snapshots for each known electricity
or gas contract. Electricity feed-in appears separately after a positive
export reading in kWh. The integration remembers this for the selected site,
so a day without export does not hide these entities after a restart.

| Entity | Meaning |
| --- | --- |
| Share this month | Mean historical share of the calendar month's annual usage, in percent |
| Estimated annual usage | Measured usage since January divided by the historical share of those months |
| Estimated usage this month | Annual estimate multiplied by this month's share |
| Estimated remaining usage | Annual estimate minus measured usage through the last included month |

Electricity and export use kWh. Gas uses the latest verified unit, either
m³ or kWh. The integration never converts between them. The estimates are
independent of your selected Insight period, prices and provider forecasts.
They have no cumulative state class and should stay out of energy meter totals.

The share and current-month estimate sensors show all twelve percentages
in `monthly_weights` (keys `01` to `12`), `first_year`, `year_count`, `excluded_years` and the
most recent 20 `reference_years`. The calculation gives every
eligible year equal weight, including verified years under earlier contracts
at this site. The display limit applies only to the list of years.
The current-month estimate uses closed months only. A refresh during
December can still show a cutoff of November 30. December readings will
enter the history once the complete month has been verified.

Forecast attributes show the included volume (`actual`), percentage
(`covered_weight`), inclusive cutoff (`through`) and whether every closed
month since January is included (`ytd_complete`). All four sensors show the
most recent successful month verification for that stream (`last_verified`).
The `stale` flag indicates a pending source failure or a reading that
has reached its 30-day recheck deadline.

See the [calculation example](examples.md#seasonal-usage-example) and
[availability checks](troubleshooting.md#missing-seasonal-usage-estimates).

### Cost Entities

Cost entities may include:

- Current month costs
- Previous month costs
- Current year costs
- Previous year costs
- Forecast costs

#### Monthly feed-in and fixed costs

Open **Frank Energie - Costs** after signing in. The **Expected fixed costs
this month** sensor works for a gas-only site, too. An electricity contract
adds seven feed-in sensors. Smart Feed-In enrollment is optional.
All eight values come from the existing request for the current calendar
month in Amsterdam. Changing the Insight period leaves them unchanged.

| What you can compare | Actual | Expected | Unit |
| --- | --- | --- | --- |
| Electricity fed into the grid | Exported volume | Estimated volume | kWh |
| Average feed-in price | Price for actual export | Estimated price | €/kWh |
| Feed-in amount in the comparison | Actual amount | Comparison estimate | € |
| Feed-in amount for the whole month | — | Monthly estimate | € |

Compare **Actual feed-in amount (comparison)** with **Expected feed-in
amount (comparison)**. The separate monthly estimate covers the entire
month. Keep the two estimates separate. Frank can report negative volumes
and amounts. A zero is a reported value. A missing comparison leaves its
six fields unavailable even when the monthly estimate is zero. An absent
or unrecognized export unit affects only the volumes and unit prices.

The attributes show the month (`period`), most recent meter reading
(`last_meter_reading_date`, when supplied) and retrieval time
(`source_updated_at`). If the latest read failed, `is_retained` indicates
that you are seeing the previous response for this site and month.
The meter date can precede today. A date-only reading gives no precise
time of day. Use the invoice for final settlement.

This dashboard example compares the two amounts and shows the separate
monthly estimates. Replace the sample IDs with your own from **Settings →
Devices & services → Entities**. Omit the battery row if you have no
[trading strategy](smart_battery.md#strategy-estimates-and-deadlines).

```yaml
type: entities
title: This month
show_header_toggle: false
entities:
  - entity: sensor.frank_energie_costs_actual_feed_in_amount_comparison
    name: Actual feed-in amount
  - entity: sensor.frank_energie_costs_expected_feed_in_amount_comparison
    name: Expected for comparison
  - entity: sensor.frank_energie_costs_expected_feed_in_amount_this_month
    name: Expected for the full month
  - entity: sensor.frank_energie_costs_expected_fixed_costs_this_month
  - type: attribute
    entity: sensor.frank_energie_costs_actual_feed_in_amount_comparison
    attribute: source_updated_at
    name: Last successful refresh
    format: datetime
  - type: attribute
    entity: select.sessy_a1b2c3d4_smart_battery_strategy
    attribute: expected_cycles_per_day
    name: Estimated cycles per day
```

### Invoice Entities

**Costs this year** and **Costs previous year** add up invoices by the year
in which the invoice period starts. Open the `Invoices` attribute to check
which periods are included. A Dutch [annual or final statement](billing.md#comparing-the-statement-with-home-assistant)
can span two calendar years and deducts instalments already invoiced.

## Smart heating entities

The authenticated User-service binary sensor **Smart heating** (NL/NL-BE:
**Slim verwarmen**) retains the `smart_hvac` entity key. Its Boolean
`isActivated` value reflects **service activation**, not whether a
heat pump is currently heating.

| Provider result | Binary sensor | Meaning |
| --- | --- | --- |
| `isActivated = true` | `on` | Service activated |
| `isActivated = false` | `off` | Service not activated |
| Missing or invalid activation value | `unavailable` | Unknown activation |

The `RUNNING` device class is used only for localized active/inactive
presentation. The `available_on_site` attribute shows whether the
provider makes this feature available for the configured delivery site:
it is not the entity's Home Assistant availability or the activation state.

For activated delivery sites, the **Smart heating** service shows the linked
device count and the site's profile information. Each linked heating device
shows its own equipment details, operational and steering statuses, and session
information. The **User** service shows the account-level connection requests.
See [Smart heating activation and equipment data](smart_hvac_activation.md).

## Smart Charging Entities

When smart charging is enabled and a supported charger is connected, additional entities become available.

## Smart Battery Entities

Each connected battery has five sensors for yesterday's finalized trading result,
Frank Slim, result before EPEX, signed EPEX correction and settlement total.
Their attributes identify the settlement date and session status. The site's
**Batteries** device contains the reporting-period selector, editable dates and
inclusive day count. [Smart Battery results](smart_battery.md#finalized-results-for-yesterday)

## Dynamic Entity Creation

The Frank Energie integration dynamically creates entities based on the capabilities available for your account.

## Entity Availability

Entities may temporarily become unavailable when:

- Frank Energie API maintenance is in progress
- Authentication expires
- Tomorrow's prices have not yet been published
- Smart charging providers are unavailable
- Smart battery providers are unavailable
- Connected devices are temporarily offline

## Events

The integration also fires Home Assistant events which can be used in automations.

See:

- [Events](events.md)
