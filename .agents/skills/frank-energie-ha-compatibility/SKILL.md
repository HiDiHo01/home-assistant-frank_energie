---
name: frank-energie-ha-compatibility
description: Check the Frank Energie custom integration against Home Assistant API changes and deprecations. Use for Core and Python upgrades, ConfigEntry and config flows, entity and device registry APIs, DataUpdateCoordinator, manifest categories, HACS validation, migration risks, and release-note impact.
---

# Home Assistant compatibility and deprecation assessment

## Sources and scope

Read the repository's `AGENTS.md`, `AI_POLICY.md`, `home-assistant.md`, manifest, Python constraints, workflow matrix, and relevant integration code. Compare against **current official** Home Assistant release notes, developer documentation, and, when needed, the implementation in [Home Assistant Core](https://github.com/home-assistant/core). Distinguish the stable supported release from a development-branch preview and name the exact versions being compared.

Do not apply obsolete guidance, Core-only `dev` tooling, or general dependency-bump routines without verifying this repository's actual compatibility baseline.

## Compatibility workflow

1. Identify the requested Home Assistant/Python target, the project's declared minimums, and the changed or deprecated API's documented removal/version deadline.
2. Search the integration's real call sites for affected APIs, imports, config flows, entry runtime data, platform forwarding, coordinator calls, event listeners, entity properties, and serialization.
3. Trace the data and lifecycle impact: initial setup, auth failure, reauth, reconfigure, migration, unload/reload, background task cancellation, entity/device registry stability, and contract/site isolation.
4. Identify any provider library compatibility changes separately; do not fix a library defect by introducing unverified duplicate parsing inside the integration.
5. Categorize each finding: `confirmed break`, `deprecation`, `future risk`, `unaffected`, or `unverified`. Verify applicability, then migrate every confirmed repository-owned deprecated API, regardless of its removal deadline, under the mandatory no-deprecated-APIs rule in [AGENTS.md](../../../AGENTS.md). If a supported replacement cannot satisfy the supported versions, report a compatibility blocker instead of retaining a deprecated fallback.
6. For approved changes, preserve existing config entries and unique IDs or provide explicit migrations and tests. Prefer current supported APIs and the smallest complete fix.

## Device registry and setup tests

- Use `async_get_device_by_identifier(identifier, config_entry_id=...)` on Core versions that provide it. Verify the lookup against the supported minimum and the locked test release. The declared minimum Core 2026.11.0 already provides this API; remove deprecated `async_get_device()` fallbacks rather than retaining unsupported-version branches. [Home Assistant device registry](https://developers.home-assistant.io/docs/device_registry_index/)
- Exercise startup-only coordinator refreshes through `hass.config_entries.async_setup()`, which supplies the required `SETUP_IN_PROGRESS` state. For tests with distinct provider mocks per entry, add the second entry after the first is loaded. Initial integration setup can also load entries that are already registered.
- Test discovery, removal, failed inventory reads, and reload using the real entity registry. Include repeated upstream IDs across sites and check that equipment cleanup preserves site and account aggregates. Register discovery listener cleanup with `entry.async_on_unload()`. [Smart heating regression tests](../../../tests/test_smart_hvac.py)
- Use `DeviceInfo(entry_type=None)` for physical equipment and `DeviceEntryType.SERVICE` for service aggregates. When moving existing equipment sensors to a physical device, retain their unique IDs so Home Assistant reattaches their existing registry entries during platform setup. Seed the previous service and entity registrations in a regression test. [Home Assistant device registry](https://developers.home-assistant.io/docs/device_registry_index/)
- Register the service with `register_service_device` and pass its **Home Assistant `DeviceEntry.id`** as `via_device_id` for equipment in the same config entry. Keep the provider's `id`/`_id` only for stable, entry/site-scoped device identifiers; it is not a registry ID. Home Assistant Core 2026.11.0 accepts `via_device_id` in `DeviceInfo` and `DeviceRegistry.async_get_or_create`; verify reviewer claims against the actual Core version rather than switching to legacy `via_device`. Update matching registry entries in place and skip unchanged hardware only when the existing link is correct. Test a missing link on an existing device, reload, discovery, and two entries with the same provider device ID. With `always_update=False`, unchanged snapshots suppress ordinary coordinator listeners; use a separate callback after successful inventory reads and unregister it on config-entry unload. Test recovery after clearing the registry link while keeping all provider responses, including summaries, unchanged. [Smart Heating registry tests](../../../tests/test_smart_hvac.py)

### DeviceInfo dataclass migration (PR #516)

- Home Assistant 2026.11.0 and 2026.12.2 both expose native `DeviceInfo`
  dataclasses. Core 2026.12.2 reports deprecated mapping access, with
  removal scheduled for 2027.12. Use attributes for reads and assignments,
  return native `DeviceInfo` objects, and use `as_dict()` for registry keyword
  expansion and comparisons of explicitly set fields. Do not use
  `dataclasses.asdict()`, which also includes undefined fields.
- Keep the existing minimum Core 2026.11.0 and use `via_device_id` directly;
  remove unreachable legacy `via_device` fallback branches. Preserve all
  registry identifiers, names, unique IDs and existing parent links.
- Check unset fields through membership in `as_dict()` across both versions;
  the old `UNDEFINED` alias is deprecated on 2026.12.2, whereas the new
  `Undefined` sentinel is unavailable on 2026.11.0. Preserve the difference
  between an unset field and an explicit `None`.
- Audit production code and test fixtures/assertions, including registry
  creation via keyword expansion. Preserve assertion semantics and validate
  actual registry behavior using both the locked and latest stable Core
  suites. Do not suppress Home Assistant's deprecation reports.
- The API migration does not implement the separate battery naming and
  identity specification; do not silently change existing device identities
  or metadata during this mechanical migration.

## Manifest category validation

- Match the integration's purpose to an exact documented `categories` key. Frank Energie uses `energy.energy_prices` for its dynamic tariffs. [Home Assistant integration categories](https://contributors.home-assistant.io/core/integrations/categories/)
- Inspect HACS and Hassfest individually on the candidate commit. HACS rejects unknown category values, and a failure can leave the following Hassfest step skipped. [Custom integration category checks](https://contributors.home-assistant.io/blog/2026/10/20/integration-categories/) · [Repository validation workflow](../../../.github/workflows/validate.yml)

## Verify

Inspect the locked and latest-stable suite warning summaries and Home Assistant logs for deprecation reports. Require zero repository-attributable findings; record external dependency warnings separately with upstream remediation. Never suppress diagnostics to pass validation.

Add focused tests that exercise the actual Home Assistant path and failure behavior. Choose relevant `tests/test_init.py`, `tests/test_config_flow.py`, `tests/test_coordinator.py`, and entity-platform tests as appropriate. For Home Assistant `2026.11.0` and newer, use the stable official `pytest-homeassistant` plugin matching the Core version; replace former `pytest_homeassistant_custom_component` imports with `pytest_homeassistant`, allow plugin autodiscovery, and avoid installing both plugins. Run the configured Python and Home Assistant CI matrix, lint/format, and HACS/hassfest checks where relevant. Report commands not executed.

## Output

For each relevant change, provide the official reference, version where it applies, affected file/call site, user-visible consequence, minimal correction, tests, and confidence level. Do not describe a compatibility check as a live Home Assistant test unless one actually ran.

## Adapted learning sources

Learned from [Home Assistant Core's integration-knowledge and deprecation-cleanup skills](https://github.com/HiDiHo01/core/tree/dev/.claude/skills) and [the project's Home Assistant guidance](https://github.com/HiDiHo01/home-assistant-frank_energie/blob/main/home-assistant.md). Core-specific branch, worktree, and PR rules are not inherited.
