---
name: frank-energie-dependency-update
description: Safely update python-frank-energie and other runtime or development dependencies in the Frank Energie Home Assistant integration. Use for library version bumps, manifest and Poetry synchronization, dependency security updates, Smart HVAC release gating, compatibility verification, and dependency-related CI failures.
---

# Frank Energie dependency upgrade

## Confirm scope

Read `AGENTS.md`, `AI_POLICY.md`, `home-assistant.md`, `pyproject.toml`, `custom_components/frank_energie/manifest.json`, `poetry.lock` if present, relevant workflows, and affected tests. Establish the actual dependency version, target version, Python requirement, and installed Home Assistant compatibility.

The integration depends on the separately maintained [python-frank-energie library](https://github.com/HiDiHo01/python-frank-energie); review its changelog, API and data-model changes, and relevant tests before updating. Do not assume that its Python minimum or API contract equals this integration's minimum.

## Change workflow

1. Identify the exact provider-library or dependency change needed; verify the target release exists using trustworthy package/release metadata. Never fabricate a tag, release note, or comparison URL.
2. Inspect the current use sites and API changes: authentication, nullable vehicle/charger/battery fields, price resolution, invoice rate limits, timestamp conversions, and upstream exceptions.
3. Update the runtime requirement in `manifest.json` and the compatible constraint in `pyproject.toml` according to existing repository policy. Keep dependency files consistent; refresh the lockfile only if the project uses one, via the declared dependency manager.
4. Avoid introducing a second API client, speculative compatibility shims, or unrelated feature changes. Separate broad feature work from a dependency bump where feasible.
5. Update tests/fixtures and code only for demonstrated compatibility changes. Use sanitized, mocked responses and preserve electricity-only, gas-only, dual-contract, cache, and config-entry behavior.
6. Validate against the configured Python/Home Assistant CI matrix; include focused regression tests, the full pytest suite when feasible, Ruff/Flake8, HACS/hassfest, and dependency consistency checks as applicable.
7. Inspect the final diff for accidental dependency upgrades, new permissions, changes to public behavior, and secrets.

## Transitive Home Assistant warning remediation

- Trace dependency ownership using the actual resolved lock and installed CI
  versions. The archived `backoff` 2.2.1 is required by Core's
  `aiogithubapi` 26.0.0, not the Frank Energie SDK. Track
  [aiogithubapi #535](https://github.com/ludeeus/aiogithubapi/issues/535),
  [#536](https://github.com/ludeeus/aiogithubapi/pull/536) and
  [#539](https://github.com/ludeeus/aiogithubapi/pull/539). Do not co-install
  `backoff` and `python-backoff` or override Core's dependency pins.
- The latest-release CI resolver must read the tagged Core
  `homeassistant/package_constraints.txt` for AnyIO's exact stable pin and
  verify the installed version. Core 2026.12.2 pins 4.16.0; the older
  integration lock retained 4.14.2, whose pytest plugin uses the deprecated
  `CallSpec2` import ([AnyIO #1271](https://github.com/agronholm/anyio/issues/1271)).
  The isolated lock and official constraints are evidence artifacts; do not
  modify the committed minimum-version lock as a side effect.
- Home Assistant HTTP application inheritance and string-key warnings
  originate in Core. Track compatible upstream fixes; do not patch installed
  packages, downgrade pinned dependencies, replace real HTTP fixtures, or
  suppress warnings to hide them.

## Documentation-only dependencies

For the isolated Zensical/Pages build, follow the documentation dependency-locking policy in `AGENTS.md` and the pinned regeneration procedure in [the developer guide](../../../docs/developer.md#documentation-dependency-lock). Do not modify the runtime manifest or Poetry lock for a documentation-only change. Run the workflow regressions and actual hash-enforced installation and rejection checks; verify the combined Pages build and scanner result on the final candidate.

## Smart HVAC release gate

For the authenticated Smart heating / Slim verwarmen entity, follow
[the documented data contract](../../../docs/smart_hvac_activation.md):

- Verify the **published version pinned in `manifest.json`**, not just
  `python-frank-energie/main`, exposes the site-specific `api.me(site_reference)`
  `Me.user_smart_hvac` response populated from `userSmartHvac(siteReference:)`.
  The released `2026.11.9` client contains the Smart HVAC additions, but
  future version changes require fresh contract and compatibility checks.
- The `2026.11.9` publication satisfies the former missing-client blocker;
  the manifest pins that release and the committed Poetry lock resolves it.
  Before declaring the feature deployment-ready, validate the installed
  published package's `Me.user_smart_hvac` and the expected `isActivated`,
  `isAvailableOnSite`, `hasAcceptedTerms`, and `isAvailableInCountry` fields.
  Mock-only tests do not prove a live site's activation behavior.
- Update `custom_components/frank_energie/manifest.json`,
  `pyproject.toml`, and `poetry.lock` together for the real published
  version. Never guess a version or pin an unreleased branch in production.
- Test both activated and deactivated services, missing data, site isolation,
  authentication/reauthentication, optional-request failures, and the real
  Home Assistant entity presentation. Keep the `smart_hvac` entity's stable
  ID and its deliberate `RUNNING` display class; this class does not mean
  the physical heat pump is running.
- Recheck the release when the dependency version changes. Do not retain a
  draft-only publication gate for the already published `2026.11.9` client;
  track any remaining live-compatibility, CI and review blockers separately.

## Smart Battery enum release gate

- When the SDK gains a verified status member, synchronize the sensor options,
  canonical strings and every locale. Test synthetic values even with the
  older pinned client, including missing data and independent summary states.
  Keep exact SDK enum parity and actual model-parsing tests as release gates.
- Do not use an unreleased SDK branch to unblock downstream work. Keep
  capability-gated sensors and the existing dependency pin until a compatible
  stable wheel is available; record skipped SDK tests as unverified, not
  successful coverage. Coordinate the dependency update with its tracking
  issue and validate the locked and latest stable Home Assistant suites.

## Reporting

Document old and new versions, verified source release/change evidence, all changed dependency declarations, compatibility impact, exact executed checks/results, and any unknowns. Never claim CI or an upstream release was verified without evidence.

## Adapted learning sources

Adapted from [Core's dependency-bump skill](https://github.com/HiDiHo01/core/blob/dev/.claude/skills/bump-dependency/SKILL.md) and [python-frank-energie's repository instructions](https://github.com/HiDiHo01/python-frank-energie/blob/main/AGENTS.md). This repository uses its own Poetry, manifest, PR, and CI conventions rather than Core's requirement-generation scripts.
