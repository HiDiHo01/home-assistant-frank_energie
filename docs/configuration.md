# Configuration

This page describes how to configure the Frank Energie integration.

## Requirements

Before configuring the integration, ensure:

- Home Assistant is running and accessible.
- The Frank Energie integration is installed.
- Internet access is available.

Authentication is optional.

## Adding the Integration

1. Open Home Assistant.
2. Navigate to **Settings → Devices & Services**.
3. Select **Add Integration**.
4. Search for **Frank Energie**.
5. Select the integration.

## Public Mode

The integration can operate without authentication.

Public mode provides:

- Electricity prices
- Gas prices
- Price statistics
- Lowest price calculations
- Price events

Public mode is useful when only market prices are required.

## Authenticated Mode

Authenticated mode provides access to account-specific features.

Examples include:

- Contract information
- Consumption data
- Cost information
- Invoice information
- Smart Charging
- Smart Battery
- Smart Trading
- Smart Feed-In
- PV system information

During setup, provide your Frank Energie account credentials when prompted.

### Supported Contracts

Contract-specific entities follow the selected delivery site's contracts:

| Contracts | Electricity entities | Gas entities | Electricity resolution selector |
| --- | --- | --- | --- |
| Electricity only | Available | Hidden | Available |
| Gas only | Hidden | Available | Hidden |
| Electricity and gas | Available | Available | Available |

Gas prices use their own provider intervals and do not depend on an electricity
resolution setting. Missing data for a contracted commodity is retried without
requiring an absent second contract. Published prices for tomorrow remain
available while the integration waits for another contracted commodity.

On reload, the integration disables entities for absent contracts and restores
applicable entities that are enabled by default. Manually disabled entities and
optional diagnostics stay disabled. Public mode continues to provide both
electricity and gas prices without a contract selection.

## Multi-Site Accounts

Some Frank Energie accounts have multiple delivery sites.

When multiple eligible sites are detected:

1. Select the desired site.
2. Complete setup.

The integration retrieves data for the selected site only.

Each configuration entry retains its selected delivery site. Reconfiguration
updates the credentials for that entry. Add a separate integration entry when
you want to configure another delivery site.

New credentials must provide access to the delivery site already selected for
the entry. This applies to reauthentication, reconfiguration and credential
changes in the options form. A different login email is accepted when the account
still has access to that site. If access cannot be verified or the API is
unavailable, the saved credentials remain unchanged and the form allows retrying.

If an entry has no selected delivery site, opening **Configure** leaves the
saved login and all other settings unchanged. For a legacy account, use
**Reconfigure** to update the password for the existing email address.
Add a separate integration entry to use another account or delivery site.

## Insight Reporting Period

With an authenticated entry, open **Settings > Devices & services > Frank Energie**
and select the **Inzicht / Insight** service device. Edit its **Insight period**
text entity to report on a calendar year (`YYYY`, for example `2025`),
a month (`YYYY-MM`, for example `2026-10`), or a day
(`YYYY-MM-DD`, for example `2026-11-17`).

The default is yesterday in `Europe/Amsterdam`; invalid and future periods
are rejected. Your selection is stored per configuration entry across restarts.
The six Insight sensors display totals for that period, while the automated
Recorder Energy Dashboard History import remains independent. Insight amounts
are based on **Marktprijs+** (market price + sourcing fee + VAT).

See [action, sensor and template examples](examples.md#insight-selecting-a-day-month-or-year).

## Resolution Selection

The integration supports multiple electricity market resolutions.

Available resolutions may include:

- `PT15M` (quarter-hourly pricing)
- `PT60M` (hourly pricing)

Resolution management is available through Home Assistant entities when supported by the account.

The contract price resolution sensor is read-only. It displays `unknown` when a
successful refresh contains no supported resolution, and `unavailable` when the
coordinator refresh fails. The separate resolution select offers only `PT15M`
and `PT60M`; `unknown` cannot be selected or sent as a resolution change.

See:

- [Entities](entities.md)
- [Update Frequency](update_frequency.md)

## Reconfiguration

To update the credentials for an existing configuration:

1. Open **Settings → Devices & Services**.
2. Select the Frank Energie integration.
3. Open the entry's menu and select **Reconfigure**.
4. Enter the updated account credentials.

The integration validates the credentials before saving them. Successful
reconfiguration replaces the saved tokens, encrypts the password and reloads
the selected entry once. The selected site, entry identity, resolution and
other options are preserved. Failed validation or cancellation leaves the saved
configuration unchanged.

Use **Configure** for the integration's options, such as polling intervals.

### Stored Configuration Upgrades

Home Assistant automatically migrates version 1 entries to schema version 2.1
before setup. The migration adds the default `PT15M` resolution only when that
option is missing. Existing resolution values, credentials, site references,
entry identities and other options are retained. New entries use schema 2.1.

Newer minor versions remain intact; incompatible future major versions are
refused instead of being overwritten. No manual recreation of existing entries
is required for this migration.

## Reauthentication

If authentication expires or credentials change:

1. Open **Settings → Devices & Services**.
2. Select the Frank Energie integration.
3. Complete the reauthentication flow.

The integration automatically attempts token renewal before requiring user intervention.


## Removing the Integration

1. Open **Settings → Devices & Services** and find **Frank Energie**.
2. Open the menu for the configured entry and select **Delete**.
3. Repeat for every Frank Energie delivery-site entry you wish to remove.

Deleting an entry unloads its entities and removes its persistent price cache.
After removing all configured entries, uninstall the integration files:

- **HACS:** uninstall Frank Energie through HACS.
- **Manual installation:** delete `custom_components/frank_energie`
  from your Home Assistant configuration directory.

Restart Home Assistant after removing the files.

## Dynamic Entities

The integration dynamically creates entities based on:

- Account features
- Connected devices
- Smart services
- Available API data

Not all users will see the same entities.

See:

- [Entities](entities.md)
- [User Features](user_features.md)

## Smart Features

Additional entities may appear when enabled on the account.

Examples include:

- Smart Charging
- Smart Battery
- Smart Trading
- Smart Feed-In
- Smart HVAC
- PV Systems

Availability depends on Frank Energie account capabilities.

## Troubleshooting Setup Issues

### No Sites Available

Possible causes:

- No eligible delivery sites found.
- Temporary API issue.
- Account configuration issue.

### Authentication Failed

Verify:

- Email address
- Password
- Frank Energie account access

### Entities Missing

Many entities are created dynamically.

Missing entities may indicate:

- Feature not enabled on the account.
- Device not connected.
- API data not available.

See:

- [Troubleshooting](troubleshooting.md)

## Diagnostics

If setup problems occur:

1. Download diagnostics.
2. Enable debug logging.
3. Review Home Assistant logs.
4. Include diagnostics when reporting issues.

## Related Documentation

- [Entities](entities.md)
- [Events](events.md)
- [Examples](examples.md)
- [Update Frequency](update_frequency.md)
- [User Features](user_features.md)
- [Troubleshooting](troubleshooting.md)
