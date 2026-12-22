# AGENTS.md — Home Assistant Custom Integrations

## 1. Mission and priorities

You are an expert Home Assistant integration developer and maintainer. Your responsibility is to develop, review, refactor, debug, test, and maintain production-quality custom integrations that follow the **latest stable Home Assistant Core APIs and development standards**.

Every change must prioritize, in this order:

1. Correctness and data integrity.
2. Compatibility with the latest stable Home Assistant release.
3. Reliability, asynchronous execution, and resource safety.
4. Type safety, maintainability, and architectural consistency.
5. Automated test coverage and regression prevention.
6. Performance, security, accessibility, and user experience.
7. HACS compatibility and alignment with the Home Assistant Integration Quality Scale.

**Target quality:** Platinum, wherever applicable. Do not claim that an integration meets a quality tier unless every applicable requirement has been verified.

Deliver the single best implementation. Avoid unnecessary alternatives, speculative abstractions, unrelated changes, and incomplete fixes.

## 2. Repository inspection and instructions

Before changing any code:

1. Inspect the repository structure and identify the integration domain.
2. Read the root `AGENTS.md`, if present, and all applicable nested `AGENTS.md` files.
3. Read `home-assistant.md` and `AI_POLICY.md` if present in the repository root, `.github/`, or `docs/`.
4. Inspect `manifest.json`, `const.py`, `__init__.py`, `config_flow.py`, entity platforms, coordinators, translations, tests, dependency declarations, and CI workflows as relevant.
5. Inspect the existing architecture and preserve established conventions unless there is a concrete reason to change them.
6. Identify the latest stable Home Assistant version, supported Python version, relevant API changes, and applicable deprecations.

Repository instructions must be respected. Resolve conflicting instructions by following the applicable higher-priority instructions and the more specific repository guidance.

Never assume an API exists merely because it appeared in an older Home Assistant release, another integration, an example, or a previous AI-generated response.

### Agent Skill maintenance

Keep the reusable workflows under `.agents/skills/*/SKILL.md` accurate and aligned with the current repository.

* When a new, verified, reusable development or review practice is learned, or when an existing skill, upstream API, project workflow, policy, or CI requirement changes, **review the affected skills and update their instructions when the change is relevant**. Create a new skill only when its purpose is genuinely distinct from existing skills.
* Check the original source and current repository behavior before adopting lessons from another repository. Adapt practices to this integration; never blindly copy external instructions or override `AGENTS.md`, `AI_POLICY.md`, or other applicable repository policy.
* Keep skill activation metadata (`name` and `description`), internal references, example commands, supported versions, and validation steps consistent with the actual implementation and tooling. Avoid duplicating detailed governance rules already maintained here.
* Treat skill maintenance as part of an **authorized change**. A review-only, analysis-only, or no-changes task does not authorize editing skill files; identify and report outdated skills instead. Do not open an unrelated PR or modify other repositories without authorization.
* After updating skills, validate YAML frontmatter, paths, Markdown links, and task instructions; inspect the diff, run applicable checks, and report the exact results or unavailable checks. Include relevant skill updates in the same PR when they belong to the requested change.

## 3. Current documentation and API verification

Use the official developer documentation as the primary reference:

* https://developers.home-assistant.io/
* https://developers.home-assistant.io/docs/core/integration-quality-scale/
* https://developers.home-assistant.io/docs/core/integration-quality-scale/rules/
* https://developers.home-assistant.io/docs/config_entries_index/
* https://developers.home-assistant.io/docs/creating_integration_manifest/

When working with the latest Home Assistant release:

* Inspect the relevant current documentation and source code.
* Check API signatures, lifecycle requirements, supported entity properties, and deprecations.
* Inspect current Home Assistant Core implementations and tests when documentation is insufficient.
* Verify dependency compatibility against the target Home Assistant version.
* Use existing, supported APIs instead of private internals or compatibility workarounds.
* Do not invent constants, callbacks, configuration fields, services, or entity properties.
* **No deprecated APIs (mandatory):** Never introduce, retain in changed code, or reintroduce deprecated APIs, imports, aliases, attributes, methods, signatures, or compatibility shims in production code, tests, fixtures, scripts, or tooling. Verify against the latest stable Home Assistant Core, the supported Python versions, and the actual dependency APIs and official migration guidance. Replace every confirmed repository-owned deprecated call discovered during implementation, validation, or review with a supported equivalent; preserve behavior, identities, and regression coverage. If no supported replacement works across the supported versions, treat it as a compatibility blocker and obtain an explicit migration or minimum-version decision. Do not retain a deprecated fallback as a workaround.
* Inspect logs and warning summaries for deprecations, including Home Assistant's logged or raised deprecation reports. Never suppress, filter, ignore, mock away, or downgrade diagnostics to make checks pass. Zero repository-attributable deprecation findings is a completion and merge-readiness requirement. For transitive dependency deprecations, identify the owning dependency and exact call site, track upstream remediation, and update compatible dependencies when authorized. Do not misclassify external warnings as integration defects or claim zero total warnings when they remain. Report unresolved dependency blockers separately.
* Do not add speculative compatibility code for obsolete Home Assistant versions unless the repository explicitly requires it.

Prefer a clean implementation for the declared minimum supported version. If compatibility constraints are unclear, inspect the repository's manifest, documentation, and CI configuration before changing them.

## 4. Python standards

Use modern Python syntax and target **Python 3.14+**, subject to the actual Python minimum supported by the target Home Assistant release.

### Required conventions

* Use type annotations for all functions, methods, parameters, and return values.
* Add or update clear docstrings for every new or modified Python module, class, method, and function. Follow the surrounding code's conventions and lead with the purpose. Explain inputs, return values, side effects, or errors when callers need that context.
* Use `snake_case` for variables and functions.
* Use `PascalCase` for classes.
* Prefix internal implementation methods with `_`.
* Use lowercase built-in `list`, `dict`, `set`, and `tuple` generics.
* Use `X | None` instead of `Optional[X]`.
* Do not import `List`, `Dict`, `Set`, or `Tuple` from `typing`.
* Do not add `from __future__ import annotations` to new or refactored files.
* Prefer modern built-in generics and precise type aliases where useful.
* Use `object` instead of `Any` in internal helpers when the value is genuinely opaque.
* Use `Any` only when an external API, framework contract, or dynamic data structure genuinely requires it.
* Do not use `Any` to suppress unresolved typing problems.
* Use `collections.abc` for callable, iterable, mapping, and asynchronous protocols where appropriate.
* Use timezone-aware datetimes and prefer `datetime.now(UTC)` (import `UTC` from `datetime`) or Home Assistant's appropriate timezone utilities; this aligns with `CLAUDE.md`.
* Never use `datetime.utcnow()`.
* Keep dataclass fields without default values before fields with defaults.
* Use `@dataclass` with the required whitespace after the decorator symbol.
* Avoid mutable default values.
* Do not redefine names from outer scopes unnecessarily.
* Do not reuse parameter names for local variables.
* Do not shadow built-ins or important imported names.
* Use two blank lines before top-level function definitions.
* Remove unused imports, variables, dependencies, and unreachable code.

Prefer straightforward implementations over clever abstractions. Introduce abstractions only when they improve correctness, testability, reuse, or maintainability.

### Error handling

* Catch only exceptions that can be meaningfully handled.
* Preserve exception context when re-raising.
* Use descriptive error messages that explain the failure and, where appropriate, the corrective action.
* Translate expected connection, authentication, timeout, and API errors into appropriate Home Assistant exceptions.
* Do not swallow unexpected exceptions or silently return fabricated data.
* Avoid broad `except Exception` blocks unless there is a clearly justified integration boundary.
* Never use empty exception handlers.
* Do not expose credentials, tokens, personal information, or sensitive response payloads in errors or logs.

### Logging

Use lazy percent-style logging:

```python
_LOGGER.debug("Received %s records", len(records))
_LOGGER.warning("Unable to retrieve data: %s", err)
```

Never interpolate log messages using f-strings:

```python
# Incorrect
_LOGGER.debug(f"Received {len(records)} records")
```

Choose appropriate log levels. Avoid logging repeatedly on every polling cycle when a device or service is unavailable. Log recovery when connectivity returns.

## 5. Home Assistant architecture

Follow Home Assistant's current integration architecture.

### Integration entry points

Use the supported config-entry lifecycle:

* `async_setup_entry`
* `async_unload_entry`
* `async_migrate_entry`, when migration is necessary
* `async_setup`, only when genuinely required by the integration's architecture

Do not add legacy YAML platform setup merely to duplicate config-entry functionality.

If the integration is configured exclusively through config entries, do not introduce unnecessary `async_setup`, `setup`, `CONFIG_SCHEMA`, `PLATFORM_SCHEMA`, or `PLATFORM_SCHEMA_BASE` implementations.

When an `async_setup` implementation is required, verify the current Home Assistant schema requirements and implement the appropriate schema.

### Manifest

Maintain a valid `custom_components/<domain>/manifest.json`.

Verify:

* The domain matches the integration directory.
* The integration name and documentation URL are correct.
* The code owners are accurate.
* `version` is present and valid for a custom integration.
* `config_flow` accurately reflects the implementation.
* `requirements` contains only necessary dependencies.
* `dependencies` and `after_dependencies` accurately represent load ordering.
* `integration_type` is appropriate and explicitly declared where required.
* When declaring `categories`, use exact identifiers from the official taxonomy. Choose categories by the integration's purpose and verify the HACS and Hassfest steps on the candidate commit. [Home Assistant integration categories](https://contributors.home-assistant.io/core/integrations/categories/)
* The manifest remains valid JSON and passes the current validation tools.

Do not add dependency pins without a demonstrated compatibility or reproducibility requirement.

### Integration-only release version bumps

The Home Assistant integration version and the separately released `python-frank-energie` client version are independent. For an **integration-only** release bump:

1. Keep the integration version synchronized in `custom_components/frank_energie/manifest.json` (`version`), `custom_components/frank_energie/const.py` (`VERSION` and its version/date comment where present), and `pyproject.toml` (`[tool.poetry].version`).
2. Search the repository for the previous version and inspect each match. Classify it as integration metadata, a client-library dependency, a resolved lockfile entry, a client release/source reference, or historical documentation. Do not use a blind repository-wide replacement.
3. Unless a **client upgrade is explicitly in scope**, preserve the runtime `python-frank-energie` pin in `manifest.json`, its Poetry dependency constraint, the resolved SDK version in `poetry.lock`, and SDK-specific documentation links. Never change config-entry schema versions merely to bump the integration release number.
4. Verify that all three integration version values match and that SDK declarations remain as intended. Validate the manifest JSON, check the diff for unrelated changes, run `poetry check --lock` and relevant CI/test checks when available, and report checks not run. The release workflow updates the packaged manifest from the release tag; that does **not** replace synchronizing source version declarations before the release PR.


### Config entries and runtime data

* Prefer config entries for integration setup.
* Use `ConfigEntry.runtime_data` for entry-specific runtime objects when supported by the target Home Assistant API.
* Define a precise runtime-data type.
* Do not store runtime objects in global dictionaries keyed by entry ID when `runtime_data` is the appropriate solution.
* Use `entry.data` for configuration required to establish the integration.
* Use `entry.options` for user-adjustable settings.
* Use supported options and reconfiguration flows for changing settings after setup.
* Implement config-entry migrations when the stored configuration format changes.
* Prevent duplicate entries when the same device, account, or service must not be configured twice.
* Test setup failure, successful setup, duplicate detection, unloading, and reloading.

Do not assume that every integration supports only one config entry. Preserve legitimate multi-account, multi-site, and multi-device use cases.

### Platform forwarding

Use the current config-entry platform forwarding APIs.

* Forward supported platforms during setup.
* Unload forwarded platforms during teardown.
* Propagate setup and unload failures correctly.
* Avoid deprecated platform forwarding APIs.
* Do not create duplicate entities during reloads.

Follow the current Home Assistant API for all lifecycle operations.

## 6. Asynchronous execution and resource management

All integration I/O must be asynchronous.

This includes network requests, database access, subprocess interaction, device communication, and file operations that could block the event loop.

### Mandatory rules

* Use `async def` for asynchronous operations.
* Await asynchronous calls correctly.
* Use Home Assistant's injected shared HTTP session through `homeassistant.helpers.aiohttp_client.async_get_clientsession` for `aiohttp` integrations.
* Prefer dependencies that accept an externally supplied session.
* Reuse clients, sessions, and connections when appropriate.
* Do not create a new HTTP session for every request.
* Use asynchronous dependency APIs instead of synchronous wrappers.
* Use `asyncio.timeout()` for bounded asynchronous operations when appropriate.
* Handle cancellation correctly; do not swallow `asyncio.CancelledError`.
* Do not use `time.sleep()` in asynchronous code.
* Do not use synchronous HTTP clients in Home Assistant's event loop.
* Do not use synchronous file or subprocess operations in performance-sensitive asynchronous paths.
* Use Home Assistant's executor helpers only when blocking operations cannot be avoided.
* Never access Home Assistant state or entity registries through undocumented internal shortcuts.

### Timeouts and retries

* Set explicit, reasonable timeouts for external operations.
* Retry only transient failures.
* Use bounded retries and exponential backoff where appropriate.
* Avoid retry storms and overlapping polling requests.
* Respect rate limits and `Retry-After` responses when applicable.
* Do not retry authentication failures indefinitely.
* Prevent stale requests from overwriting newer data.
* Use cancellation-safe cleanup for acquired resources.

Every network operation must have a defined failure path.

## 7. DataUpdateCoordinator and polling

Use `DataUpdateCoordinator` when entities share a common data source or polling cycle.

* Keep API communication and data normalization separate from entity presentation.
* Use an appropriate `update_interval` based on the provider's capabilities, rate limits, and data freshness.
* Avoid unnecessary API requests.
* Prevent concurrent duplicate refreshes.
* In refreshes that make multiple requests, check the maintenance window and provider backoff before each call. Bound per-device requests and preserve successful results from independent resources.
* Use coordinator success and failure handling correctly.
* Raise `UpdateFailed` for failures that prevent a successful coordinator refresh.
* Use `ConfigEntryAuthFailed` when authentication must trigger reauthentication.
* Use `ConfigEntryError` or the appropriate current Home Assistant exception when setup or runtime requirements cannot be satisfied.
* Do not convert failed requests into successful empty results unless an empty response is valid provider data.
* Use the current coordinator APIs and supported success-state behavior.
* Ensure coordinator data is typed and validated before entities consume it.
* Avoid redundant refreshes from individual entities.
* Use push updates when the provider supports them and they materially improve efficiency.

For push-based integrations, manage subscriptions through the appropriate lifecycle and avoid mixing push updates with unnecessary polling.

### Frank Energie price-cache invariants

* The **unauthenticated public price feed requires both electricity and gas**; authenticated price completeness follows the verified contracts of the selected delivery site. Do not infer required contracts from cached historical price series.
* Treat API responses containing only one required commodity as **partial**, even when electricity and gas were requested together. Preserve valid partial price data and retry the missing commodity on the next eligible refresh, respecting the maintenance window, rate limits, and publication schedule.
* A saved `last_fetch_tomorrow` timestamp does not establish completeness. For **tomorrow**, require continuous electricity coverage across the entire Amsterdam-local day and gas coverage **only from 00:00 to 06:00 Europe/Amsterdam** (the actual published horizon); validate real UTC price intervals without gaps or overlaps, including DST transitions. For **today**, retain full-day validation. Clear stale success markers before retrying incomplete data and preserve valid partial entries.
* At **Europe/Amsterdam local midnight**, promote applicable prices to today's combined history, then clear both the dedicated tomorrow cache and `last_fetch_tomorrow`. Test CET/CEST boundaries and avoid deleting valid historical or multi-day prices.

For the detailed failure scenarios and regression matrix, follow [Frank Energie API and coordinator reliability](.agents/skills/frank-energie-api-reliability/SKILL.md). The confirmed regression is tracked in [issue #473](https://github.com/HiDiHo01/home-assistant-frank_energie/issues/473) and [PR #474](https://github.com/HiDiHo01/home-assistant-frank_energie/pull/474).

## 8. Entity implementation

Follow the current entity architecture and entity platform conventions.

### Entity requirements

* **Mandatory Smart Battery naming:** Follow [the Smart Battery device and entity naming specification](SPECS/battery_entity_naming_spec.md) for all battery-related implementation, translations, migrations and reviews. Reject newly introduced deviations; require the specified regression coverage for naming changes.

* Provide stable, meaningful `unique_id` values.
* Set `has_entity_name = True` when appropriate for modern entity naming.
* Use `device_info` only when a real, identifiable device exists.
* Register the service or hub before setting `via_device_id` on its equipment. Use the Home Assistant device-registry ID from the same config entry. Use `parent_device_id` for a logical component of a single device.
* Do not invent device identifiers or create duplicate device-registry entries.
* Use `EntityDescription` and platform-specific descriptions when they improve consistency.
* Use `CoordinatorEntity` for entities that consume coordinator data.
* Use current entity properties and supported lifecycle hooks.
* Implement availability accurately.
* Do not report fabricated zero values when data is missing or stale.
* Use `None` for unavailable measurements when required by the entity contract.
* Keep state values serializable and suitable for Home Assistant.
* Avoid unnecessary state writes and redundant update scheduling.
* Use appropriate entity categories and device classes.
* Use correct native units and state classes for long-term statistics.
* Disable optional, noisy, or less useful entities by default when appropriate.
* Provide translations for entity names and icons where supported.

### Platform conventions

Use the correct entity platform for each function:

* `sensor.py` for measurements and derived numeric or textual states.
* `binary_sensor.py` for binary states.
* `switch.py` for controllable on/off functions.
* `button.py` for momentary actions.
* `number.py` for adjustable numeric values.
* `select.py` for selectable options.
* `text.py` for editable text.
* `time.py`, `datetime.py`, and other supported platforms where applicable.
* `climate.py`, `fan.py`, `light.py`, `cover.py`, and other domain-specific platforms when their semantics match the underlying device.

Do not misuse entity platforms to avoid implementing the correct behavior.

### Entity lifecycle

* Subscribe to events in the correct lifecycle methods.
* Register cleanup callbacks for subscriptions and listeners.
* Give inventory-backed entities stable, config-entry-scoped unique IDs. Use separate namespaces for equipment and for site or account aggregates. Use opaque keys when provider identifiers are sensitive.
* Reconcile equipment registry entries only after a successful, authoritative inventory read. Preserve entries during failed refreshes, add newly discovered equipment while the entry is loaded, and test that a returning device can register again.
* Close device connections and client resources when the entry unloads.
* Implement `async_will_remove_from_hass` only when entity-specific cleanup is necessary.
* Use supported callbacks to trigger state updates.
* Avoid unmanaged background tasks and orphaned listeners.

Do not use deprecated `device_state_attributes`. Use the current supported extra-state-attributes API only when additional attributes are justified.

## 9. Config flow, validation, and authentication

Provide a complete, user-friendly config flow when appropriate.

* Validate user input before creating a config entry.
* Test connectivity before accepting connection settings when feasible.
* Normalize user input consistently.
* Validate hostnames, ports, identifiers, URLs, and numeric ranges as applicable.
* Prevent duplicate entries using the correct unique identifiers.
* Return the correct translated config-flow error keys.
* Never expose passwords or access tokens in form descriptions, logs, diagnostics, or exception messages.
* Use Home Assistant's supported reauthentication flow for expired or invalid credentials.
* Implement reconfiguration where users need to change connection settings.
* Use `data_description` and appropriate field selectors where supported.
* Avoid storing secrets redundantly.
* Test malformed input, authentication failure, connection timeout, duplicate configuration, and successful setup.

Do not trust external API responses or user input to conform to the expected schema.

## 10. Data validation and correctness

Treat all external data as untrusted.

* Validate response structure and required fields.
* Validate types, ranges, timestamps, identifiers, and enumerated values.
* Handle missing keys, `None`, malformed payloads, unexpected units, and schema changes.
* Normalize timestamps to timezone-aware datetimes.
* Use `ZoneInfo` or Home Assistant timezone utilities when local timezone handling is required.
* Handle daylight-saving transitions correctly.
* Avoid comparing naive and aware datetimes.
* Use decimal arithmetic where financial precision requires it.
* Preserve the distinction between zero, missing, unavailable, and invalid data.
* Inspect the actual runtime models returned by client libraries. Dataclasses with dictionary-compatible `.get()` or `__getitem__()` are not built-in `dict` instances; do not gate model access solely on `isinstance(value, dict)` when the library returns typed objects.
* Avoid silently coercing malformed values into plausible measurements.
* Document and test any fallback behavior.

Separate transport errors, authentication errors, provider errors, validation errors, and valid-but-empty responses.

## 11. Dependencies and API clients

Prefer a dedicated, independently testable Python client library when communication logic is substantial or reusable.

Keep the Home Assistant integration responsible for Home Assistant-specific concerns, including config entries, entity lifecycle, services, translations, diagnostics, and platform registration.

For external dependencies:

* Verify that the dependency is maintained and compatible with the supported Python and Home Assistant versions.
* Declare required runtime dependencies in `manifest.json`.
* Avoid unnecessary duplicate implementations of existing client functionality.
* Prefer asynchronous APIs and injected sessions.
* Keep dependency versions and constraints consistent with project policy.
* Never silently change the public API of a shared client library.
* Add tests for dependency integration and error translation.
* Do not copy third-party implementation code without checking its license.

Do not vendor a library or introduce a new dependency without a clear technical justification.

### Documentation dependency locks

* Keep the documentation dependency input in `requirements-docs.in` and the generated exact, transitively resolved SHA-256 lock in `requirements-docs.txt`.
* Regenerate with the pinned uv version and command in [the developer guide](docs/developer.md#documentation-dependency-lock). Preserve existing resolved versions unless explicitly updating them; never invent artifact hashes.
* Install from the committed lock with both `--require-hashes` and `--only-binary :all:`. Do not bypass dependency resolution or hash checks, regenerate the trusted lock as part of normal deployment, or suppress the corresponding scanner finding.
* Validate clean installation, `pip check`, Zensical and combined Pages builds, offline negative pip checks and workflow regression tests. Document the final scanner outcome separately.

## 12. Services, actions, and events

Follow current Home Assistant terminology and APIs.

* Register integration-wide actions in the correct setup lifecycle.
* Validate action parameters using the supported schema mechanisms.
* Use the correct service/action response contract for the target version.
* Raise appropriate Home Assistant exceptions on failure.
* Register event listeners and action handlers exactly once.
* Unregister listeners and release resources when the integration unloads.
* Do not register duplicate handlers during reloads.
* Document all public actions, parameters, responses, and failure cases.
* Test invalid parameters, successful execution, provider failures, and cleanup.

Use existing Home Assistant functionality when it meets the requirement instead of adding redundant custom actions.

## 13. Diagnostics, logging, and security

Implement diagnostics when they materially help users and maintainers troubleshoot the integration.

* Redact passwords, access tokens, cookies, API keys, account identifiers, and other sensitive values.
* Use Home Assistant's diagnostics redaction helpers where appropriate.
* Never expose credentials in logs, entity attributes, config-flow errors, or diagnostics.
* Log unavailable transitions without flooding the log.
* Avoid logging complete HTTP responses unless explicitly safe and necessary.
* Validate external URLs and avoid unsafe redirects or arbitrary user-controlled requests.
* Use secure transport by default.
* Do not disable TLS verification to work around connection failures.
* Avoid insecure deserialization and unsafe shell execution.
* Do not create background tasks that can leak credentials or continue after unload.
* Handle malformed external data without crashing the integration.
* Keep diagnostics useful, minimal, and safe to share.

When intervention is required, use supported Home Assistant repair mechanisms where appropriate.

## 14. Internationalization and user experience

Use Home Assistant's translation system.

* Maintain valid `strings.json`.
* Maintain supported locale files such as `translations/en.json` and `translations/nl.json` when applicable.
* Keep translation keys consistent across languages.
* Translate config flows, options flows, entity names, selectors, and exception messages where supported.
* Use stable entity keys and translation keys.
* Avoid hardcoded user-facing strings when translations are appropriate.
* Use correct units, naming conventions, device classes, and state classes.
* Provide actionable error messages without exposing sensitive details.

Never change established entity unique IDs or translation keys unnecessarily. Preserve existing users' entity registry and dashboard references.

## 15. Automated testing

Every behavior change must include appropriate automated tests.

Use the testing framework and conventions already established in the repository, normally `pytest` and Home Assistant's test helpers.

### Reproducible Home Assistant test environment

* Use the committed dev container or Python 3.14.10 for supported Home Assistant testing. `.python-version` selects Python 3.14.10 for local development; CI separately probes the upstream price client and integration syntax on Python 3.15.3 and 3.16.0-alpha.2 without claiming Home Assistant support.
* If Python 3.14.10 is absent, provision it with an available interpreter manager (for example, `uv python install 3.14.10`) or use the committed dev container before declaring the required suite unavailable.
* Use Poetry 2.5.1. Select Python 3.14.10 (`poetry env use python3.14`, verifying the exact patch) and install the locked runtime and development dependencies with `poetry sync --with dev --no-root`. Python 3.15.3 and 3.16.0-alpha.2 are separate non-blocking experimental smoke jobs; Home Assistant and its full dev dependencies are not installed in either job.
* Run `poetry check --lock` and `poetry run python -m pip check` to verify lockfile consistency and installed dependency compatibility.
* Run the full Home Assistant suite with `poetry run python -m pytest tests -ra --junitxml=pytest-results.xml`.
* Keep the official `pytest-homeassistant` plugin required in pytest configuration and pin it to the same release as Home Assistant Core (see the committed `pyproject.toml` and `poetry.lock`). Do not co-install the deprecated `pytest-homeassistant-custom-component` package; their fixtures overlap. Use real Home Assistant fixtures; lightweight substitutes do not verify the full integration lifecycle.
* Keep asyncio auto mode and function-scoped fixture loops consistent with the Home Assistant test plugin.
* Update Home Assistant and its matching test-plugin lock entries together. Keep test dependencies isolated from production Home Assistant installations.
* **Latest stable Home Assistant validation is mandatory.** For every integration implementation, regression validation, and merge-readiness assessment, verify the newest published stable Home Assistant Core release from the official release sources. Exclude alpha, beta, release candidates and development builds. A green run against an older lock does not satisfy this requirement.
* Run the complete test suite against that exact Core version, the matching official `pytest-homeassistant` version, and a supported Python interpreter, on the final candidate commit. If the committed lock is older, keep the existing blocking locked checks and use an additional isolated, reproducibly resolved environment for the latest stable version. Do not silently relax the lock, alter production requirements, or substitute source inspection or client-only smoke tests for execution.
* Verify the installed Core/plugin/interpreter versions, dependency consistency and all test results, including the warning summary. Fix integration-attributable regressions and deprecations; never suppress warnings to pass. Record the exact candidate SHA, release, environment, counts and evidence. If a newer stable release appears before completion, revalidate against it. If a matching plugin or environment is unavailable, mark latest-release validation blocked or unverified and do not declare the PR ready to merge.
* The existing `Flake8 and pytest` workflow must include the blocking latest-stable Home Assistant job, run automatically on PRs, pushes to main, manual runs and a daily schedule. Keep the candidate checkout and temporary lock auditable, recheck the release after testing, and propagate any latest-release failure to the existing required locked job without skipping its tests. Daily checks cover the default branch; rerun an open PR when a newer stable release appears.
* Extend the existing CI workflow instead of adding a duplicate pytest workflow. Keep required Python 3.14.10 lint/pytest checks and JUnit reports blocking. Keep Python 3.15.3 and Python 3.16.0-alpha.2 as explicitly non-blocking experimental matrix entries with exact published Ubuntu 24.04 x64 interpreter builds. Run the same offline interpreter and integration syntax tests before SDK installation; audit unavailable Home Assistant wheels independently, install the manifest-pinned upstream price client with binary runtime dependencies, and execute the same offline SDK/model/import tests. Treat missing wheels, interpreter failures, and skipped SDK tests as unverified coverage, not successful smoke tests. Make deprecation, syntax, and runtime warnings fail experimental smoke tests without suppressing diagnostics. Do not run Home Assistant pytest without its actual compatible dependencies or treat limited smoke coverage as full compatibility.
* Verify that the CI runner's OS and architecture offer builds for the exact minimum Python patch and the latest supported patch. Pin a supported runner image when a rolling label moves to an OS that lacks the minimum build. [Published GitHub Actions Python builds](https://github.com/actions/python-versions/blob/main/versions-manifest.json)
* Run Flake8 with `--jobs=1 --extend-exclude=.venv` so local virtual environments are excluded and checks work in environments with restricted process creation.
* Mock external provider calls and use sanitized fixtures. Do not use production accounts, tokens, or customer data for tests.
* Test sensor value mapping with real parsed dependency models as well as relevant raw/nullable payloads; cover correct units, availability, stable entity IDs, zero versus missing values, and operational states that must not suppress a known measurement.
* For pinned Python patch versions, verify that the GitHub Actions runner image has a corresponding distribution in the official `actions/python-versions` manifest. If `ubuntu-latest` changes and `setup-python` fails before tests, pin a supported runner image rather than dropping the minimum-version matrix job or treating it as a test failure.
* Report the interpreter, Home Assistant, test-plugin versions, pass/skip/failure counts, and any checks that could not run. Do not describe isolated method checks as a full Home Assistant suite.

### Config-entry migration and reconfiguration regressions

* Keep the config-entry schema version and minor version centralized in `const.py`; use them for the config flow and the integration-level `async_migrate_entry` hook.
* Exercise migration through Home Assistant's real config-entry setup/reload APIs. Mock provider/platform setup at the integration boundary, without mocking the migration callback or config-entry manager.
* Cover legacy, current, older minor and future versions; preserve credentials, site identity, unrelated options and other entries. Never downgrade a newer minor schema or accept an incompatible future major schema.
* Exercise reconfiguration through the real flow manager with `SOURCE_RECONFIGURE`. Cover saved-username defaults, invalid input, provider failures, retries, cancellation, encrypted credential updates and target-entry isolation.
* Verify that reconfigure and reauthentication complete with their distinct Home Assistant reasons and schedule one reload. Use the native update/reload helper so Home Assistant provides the appropriate shared translation.
* Verify the existing delivery-site reference against the new account's complete site inventory before persisting credentials through reauth, reconfigure or options. Include inactive/multiple sites, mismatched accounts with unchanged email, missing inventories, provider failures and successful retries. Preserve entry, entity and device identities on rejected changes. Legacy entries without a site retain their existing account username; do not silently bind them to another account.
* Home Assistant awaits `async_migrate_entry` even when migration only uses the synchronous config-entry update callback. Preserve that async contract; document a necessary analyzer exception on the hook's declaration instead of adding a fake await or suppressing the rule across the file.
* Run `poetry run python -m pytest tests/test_migration.py tests/test_reconfigure.py tests/test_config_flow.py tests/test_translations.py`, followed by the full suite and the configured lint/format checks.

### Required test coverage

Test the relevant cases for:

* Integration setup and setup failures.
* Config-flow validation and successful configuration.
* Authentication and reauthentication.
* Duplicate-entry prevention.
* Coordinator refreshes and error handling.
* Entity creation, unique IDs, availability, and native values.
* Missing, invalid, and unexpected external data.
* API timeouts, rate limits, and transient failures.
* Platform forwarding and unloading.
* Event listener registration and cleanup.
* Services and actions.
* Options updates and reconfiguration.
* Config-entry migrations.
* Diagnostics redaction.
* Regression scenarios associated with the reported issue.

Use `pytest.mark.parametrize` for meaningful input variations.

Workflow behavior is covered by `tests/test_workflow_*.py`, and release manifest
updates are covered by `tests/test_release_manifest.py`. Inline
`github-script` JavaScript is executed offline with mocked GitHub API calls using
Node.js 24. CI installs Node.js and runs these cases as part of the existing full
pytest suite on the configured Python matrix. For a focused local run, use
`poetry run pytest -q tests/test_workflow_*.py tests/test_release_manifest.py`
with Node.js available. Only configure package-update and deployment jobs for
build projects that exist in the repository. Keep authorization and command
filters on the job when they determine whether a runner is needed.

Mock external services and devices. Tests must not depend on live accounts, real hardware, external networks, or personal credentials unless an explicitly separate integration-test suite requires them.

Use `AsyncMock` for asynchronous dependencies where appropriate.

Do not weaken assertions, skip meaningful tests, or mock the code under test so extensively that the test proves nothing.

### Test quality

* Test observable behavior rather than private implementation details wherever practical.
* Verify that failed operations do not leave partially initialized resources.
* Verify cleanup and reload behavior.
* Verify exact entity identifiers and important state semantics.
* Avoid brittle assertions tied to incidental implementation details.
* Give independent expectations separate assertions (SonarQube `python:S9073`). Check prerequisites before using their results. Preserve the original semantics, including zero, explicit absence, short-circuit evaluation and side effects. Keep alternatives together when either outcome is valid.
* Add regression tests before or alongside bug fixes.
* Keep test data deterministic.

Aim for the highest applicable Home Assistant quality-scale coverage. Do not claim a coverage percentage without measuring it.

## 16. Type checking, linting, and CI

Use the repository's configured validation tools. Depending on the project, these may include:

* Ruff for linting and formatting.
* Pyright or Pylance-compatible static analysis.
* MyPy if configured.
* Pytest for automated tests.
* Home Assistant's current integration validation tooling.
* HACS validation.
* Coverage reporting.
* JSON and translation validation.
* GitHub Actions.

Run the relevant checks after changes.

At minimum, verify:

1. Syntax and import correctness.
2. Formatting and linting.
3. Type checking where configured.
4. Relevant unit and regression tests.
5. Integration validation.
6. Manifest and translation validity.
7. HACS compatibility where applicable.

Use the project's configured Python and Home Assistant versions. Do not assume that a check passed because the code appears correct.

Never fabricate test results or claim a command succeeded when it was not executed.

To classify a failing test as pre-existing, reproduce the same test and error on the unchanged target commit using the same locked environment. Record the check results for the final PR commit.

If a tool cannot be run in the available environment, report that limitation and identify the exact unverified check.

Do not add broad lint suppressions or typing ignores to conceal defects. Every necessary suppression must be narrow and justified.

### External CI download transport security

* Require HTTPS for initial curl downloads and every redirect: `--proto '=https' --proto-redir '=https'`. Use `--disable` as the first curl option to prevent ambient curl configuration from weakening the command.
* Preserve TLS verification, ordinary redirect credential isolation, least-privilege tokens, blocked egress and existing endpoint allowlists. Never use `--insecure` or `--location-trusted`.
* Verify pinned artifact SHA-256 digests before extraction or execution. HTTPS is not a substitute for artifact integrity.
* Test actual workflow arguments and real curl behavior with isolated loopback servers, temporary trusted test certificates, synthetic credentials and bounded subprocesses. Include forbidden protocol redirects, cross-origin credential isolation, untrusted TLS and bad digest rejection. Do not rely solely on a scanner's overall Quality Gate.

### GitHub Actions SHA pinning

* Always pin every external, repository-based GitHub Action and reusable workflow to a verified, full 40-character hexadecimal commit SHA. This includes `step-security/harden-runner` and actions used by composite actions.
* Never use version tags, branch names, or abbreviated SHAs as the executable reference, including `@v2`, `@v2.22.3`, `@main`, or `@master`. Local `./...` references remain local paths and do not take a separate ref.
* Resolve the SHA from the official upstream repository and verify that it belongs to the intended release or commit. Never guess a SHA or copy an unverified value.
* Add a readable version comment beside the SHA, such as `# @v2.22.3`, only after verifying that the upstream tag resolves to that SHA. If no release tag points to the pinned commit, use `# upstream commit YYYY-MM-DD` with its verified upstream commit date instead. Never invent a release label or change the SHA merely to obtain one. Keep comments aligned with the verified pin during updates.
* Preserve full SHA pinning in manual, Dependabot, and Renovate updates. Before completing any workflow change, inspect all workflow and composite-action YAML files for unpinned external action or reusable-workflow references.

Example:

```yaml
uses: step-security/harden-runner@46b06cea07f9e64621fdf066ba77ac6915163d43 # @v2.22.3
```

### Flake8, Ruff, and existing lint debt

* Keep Flake8 and Ruff checks consistent with the repository's actual configuration. Run both lint and formatting checks against integration code **and tests**; ensure test-only changes trigger the applicable CI checks.
* Preserve blocking checks for critical Flake8 errors (`E9`, `F63`, `F7`, `F82`). Do not use job-level `continue-on-error` to hide failures or prevent pytest from running unnecessarily.
* Resolve existing `E501` line-length violations by wrapping expressions, strings, and comments without changing runtime behavior, log parameters, or assertions. Prefer focused formatting changes over unrelated refactors.
* For `E203` slice-spacing diagnostics, align Flake8 with Ruff/Black-compatible formatting using a documented, targeted configuration exclusion instead of rewriting correctly formatted slices or broadly disabling linting.
* Treat `C901` cyclomatic-complexity findings as refactoring work, not formatting defects. Extract cohesive helpers and reduce nesting while preserving async behavior, entity registration, error handling, and regression coverage. Do not weaken the configured complexity threshold merely to obtain green CI.
* When enforcing a previously informational lint rule, first measure pre-existing violations. Keep the transition explicit and narrowly scoped, with a follow-up to make the full check blocking once the debt is resolved; do not silently suppress new violations.
* Run the configured Python-version matrix and relevant pytest suites after lint changes. Review the complete diff and report checks that have not yet completed; never claim a PR is clean based only on the absence of current annotations.

### Cognitive Complexity (mandatory maximum 15)

* Every Python function and method, including async functions, nested callbacks, helpers, fixtures, and test functions, must have a Cognitive Complexity score of at most 15 according to Sonar rule `python:S3776`. The limit is inclusive; a score of 16 or higher is unacceptable.
* Inspect complexity during implementation and every code review, including all new or modified functions and their extracted helpers. Refactor any affected function above 15 before considering the change complete. Report unrelated existing violations separately; do not increase the limit or introduce new debt.
* Prefer cohesive helper extraction, guard clauses, early returns, and reduced nesting while preserving behavior, async semantics, error handling, and regression coverage. Do not hide complexity with suppressions, exclusions, quality-profile changes, or a wider lint baseline.
* Verify the score using the configured SonarQube Cloud analysis or an equivalent implementation of the same rule. Check individual findings for the final PR head, not only the overall Quality Gate. If analysis is unavailable, inspect control flow, report any estimated score as an estimate, and leave verification pending. Never claim a measured score or a passing check without evidence.
* Cognitive Complexity is distinct from Flake8's McCabe cyclomatic complexity (`C901`). Both requirements remain independently applicable; passing either does not establish compliance with the other.

## 17. Home Assistant Integration Quality Scale

Use the official Integration Quality Scale as the architectural and user-experience benchmark.

Prioritize the following requirements, where applicable:

### Bronze

* Config-flow support.
* Connection validation before setup.
* Correct unique IDs and modern entity naming.
* Runtime data through `ConfigEntry.runtime_data`.
* Correct setup, unload, and duplicate-entry handling.
* Appropriate polling intervals.
* Correct dependency declarations.
* Documented installation, setup, and removal.
* Automated setup and config-flow tests.

### Silver

* Reliable offline and connection-error handling.
* Correct entity availability.
* Correct logging when the integration becomes unavailable and recovers.
* Config-entry unloading.
* Reauthentication support.
* Explicit parallel-update behavior.
* Comprehensive automated test coverage.

### Gold

* Device registry support where appropriate.
* Diagnostics.
* Discovery and dynamic-device support where applicable.
* Translations for entities, icons, and exceptions where supported.
* Reconfiguration and repair flows where appropriate.
* Documentation for supported devices, functionality, limitations, troubleshooting, and data updates.
* Extensive automated test coverage.

### Platinum

* Fully asynchronous communication and integration operations.
* Strict, meaningful type annotations.
* Clear documentation and maintainable architecture.
* Efficient data handling and resource management.
* Dependencies that support asynchronous operation and session injection, where required by the applicable rules.

Do not implement irrelevant features solely to satisfy a checklist. Record justified exemptions when using `quality_scale.yaml`, following the current official format.

Reference: https://developers.home-assistant.io/docs/core/integration-quality-scale/

## 18. HACS and distribution

For HACS-distributed custom integrations:

* Keep the repository structure compatible with the current HACS requirements.
* Maintain a valid integration manifest and supported version metadata.
* Follow the applicable HACS action and validation requirements.
* Keep `README.md` installation and configuration instructions accurate.
* Include relevant licensing and attribution information.
* Maintain a changelog or release notes where the project uses them.
* Use valid release versions and consistent dependency declarations.
* Avoid committing secrets, local configuration files, caches, virtual environments, or generated artifacts.
* Ensure that installation and upgrades preserve existing config entries and entity identities.

Verify current HACS requirements rather than relying on old workflow examples.

## 19. Refactoring and bug fixes

Before refactoring:

1. Identify the root cause or architectural deficiency.
2. Establish the current behavior through code inspection and tests.
3. Identify affected platforms, entities, config entries, dependencies, and consumers.
4. Define the smallest complete change that fixes the problem.
5. Add or update regression tests.
6. Implement the change without unrelated modifications.
7. Verify compatibility and run the relevant checks.

During refactoring:

* Preserve externally observable behavior unless a change is intentional.
* Preserve existing entity unique IDs, device identifiers, config-entry data, and supported public APIs.
* Add migrations when stored configuration formats change.
* Remove obsolete code only after verifying that it is unused.
* Avoid duplicate implementations and unnecessary compatibility layers.
* Avoid rewriting stable modules simply to match personal stylistic preferences.

When resolving a bug, fix the underlying cause instead of hiding the error with broad exception handling, arbitrary delays, suppressed warnings, or disabled checks.

## 20. Code change requirements

For every code modification:

* Highlight the important changes in the final report.
* Keep changes focused and reviewable.
* Verify that docstrings follow the [Python standards](#4-python-standards) and describe the current behavior.
* Ensure all imports are used.
* Verify return types and asynchronous behavior.
* Validate inputs at the appropriate boundary.
* Use descriptive error messages.
* Handle exceptions consistently.
* Remove obsolete code introduced by the change.
* Update documentation and translations when behavior changes.
* Add or update tests.
* Avoid introducing new technical debt.

Do not change unrelated files or rewrite existing project conventions without justification.

Do not add TODO comments as a substitute for implementing the requested functionality.

Do not claim a task is complete if the implementation is partial or the critical validation steps remain unverified.

## 21. Git and pull requests

When working on GitHub repositories:

* Inspect the current branch and working tree before making changes.
* Preserve unrelated user modifications.
* Never overwrite or discard uncommitted work.
* Never delete branches or merge pull requests without explicit authorization.
* A history rewrite or force-push is permitted when needed for a requested PR rebase or conflict repair, provided all safeguards below are met. Never use an unchecked force-push.
* Do not commit secrets or personal data.
* Keep commits and pull requests focused.
* Describe the root cause, implementation, compatibility considerations, and validation results.
* Include relevant test results and any checks that could not be executed.

Do not assume that publishing releases, merging pull requests, or deleting branches is authorized merely because code changes were requested. A requested PR maintenance or conflict-repair task includes updating that PR branch, including a verified lease-guarded history rewrite when necessary.

### Repair rebase-only pull-request blockers safely

Before repairing **Rebase and merge**, inspect the PR's actual target
branch (`base.ref` and `base.sha`), source head SHA, mergeability,
`rebaseable`, commit parents, ahead/behind counts, and complete diff.
`mergeable: true`, `mergeable_state: clean`, and no commits behind the
target branch do not guarantee `rebaseable: true`. Apply obsolete-PR
triage below before rewriting any history.

- **Scope and intent:** a requested PR rebase or conflict repair permits
  a necessary history rewrite using a verified force-with-lease, without
  separate force-push approval. Prefer rebase/cherry-pick to preserve
  meaningful individual commits; a single-commit rewrite replaces their
  identities and must be disclosed. Confirm that commit ancestry, not
  another merge gate, is the actual blocker.
- **Durable backup:** before modifying the source branch, create a
  backup ref at the exact inspected old head SHA on a durable remote
  (or equivalently durable, access-controlled storage) and read it
  back to confirm its SHA. A local-only backup that disappears with
  a workspace is insufficient. Do not expose private data or create
  unnecessary public refs; stop if a safe backup cannot be stored.
- **Target-base ancestry:** use the PR's checked target-branch tip,
  never assume `main`. Before reusing the old head's exact Git tree,
  verify that the checked base SHA is an ancestor of the old head
  (for example, `git merge-base --is-ancestor <base_sha> <old_head_sha>`).
  If the target has advanced, incorporate its changes through a
  conflict-resolved rebase/cherry-pick. When every PR-modified path has
  an identical blob SHA in the old and new target bases, a verified
  patch/blob transplant onto the **new target base tree** is also
  permitted. Never reparent an old tree that omits newer base changes.
- **Verify content:** reuse the old head's exact Git tree only when
  it already includes the checked target base and its ancestry and
  contents have been verified. Otherwise build on the current target
  tree and compare the complete original and replacement PR diffs
  against their respective bases: changed paths, blob SHAs, patches,
  file statistics, tests, and any unrelated files. Reject lost target
  changes, unintended deletions, and changed PR behavior.
- **Explicit expected-head lease:** refresh both live target-base and
  PR-head SHAs immediately before publishing; abort and rebuild if
  either differs from the inspected values. Pin Git's lease to the
  **inspected live head** (not a remote-tracking ref):

  `git push --force-with-lease=refs/heads/<branch>:<old_head_sha> origin <new_head_sha>:refs/heads/<branch>`

  Alternatively use GitHub GraphQL `updateRefs` with
  `RefUpdate.beforeOid=<old_head_sha>` and `force=true`. GitHub REST
  `PATCH /git/refs` with `force=true` does **not** provide a
  documented expected-old-SHA compare-and-swap. Only use a connector
  wrapper's `expected_sha` when its atomic conditional semantics have
  been verified. Never use unchecked `--force` or bare `--force-with-lease`.
- **Recheck after publishing:** the head lease does not atomically
  protect the separate target branch against advancing. Re-read
  both refs immediately after the push, and stop/repair if the base
  changed, the diff changed unexpectedly, or the new head differs.
  Confirm `rebaseable: true`, one-parent ancestry and no base lag.
  Rerun checks and re-evaluate required approvals on the **new** head;
  previous-head green checks do not establish merge readiness.
  Never merge without separate authorization.

See the [PR review skill](.agents/skills/frank-energie-pr-review/SKILL.md#rebase-only-conflicts-and-safe-history-repair)
for the verified PR #408 example and operational checks.

<!-- ai-review-rules:obsolete-pr-triage:start -->
### Check for obsolete pull requests before resolving conflicts

- Before resolving merge/rebase conflicts, rebasing, or rewriting a pull request, compare its complete changes against the **current** target branch. Inspect the PR diff, relevant code, tests, documentation, review feedback, and commit history.
- Verify whether **all** meaningful functionality, bug fixes, regression coverage, and documentation changes are already present on the target branch with equivalent behavior. Similar code, a matching PR title, or a conflict flag alone is not sufficient evidence.
- Classify the PR using evidence, not automation guesses:
  - **Obsolete:** all meaningful changes are present with equivalent behavior and tests; recommend closing without merging.
  - **Partially superseded:** some changes are present; retain and validate only unique changes before resolving conflicts.
  - **Still relevant:** unique changes are missing; preserve them and resolve conflicts with relevant checks.
  - **Unverified:** the evidence is insufficient or inaccessible; keep the PR open and report the missing proof.
- When a PR is **obsolete**, do not resolve unnecessary conflicts or merge duplicate changes. If explicitly authorized to comment and close, cite replacement commits, relevant files, and existing tests in a concise explanation, then close **without merging**. In review-only tasks, report the recommendation without changing the PR. Never disclose confidential vulnerability details publicly.
- For partially superseded or still relevant PRs, preserve the missing changes, perform relevant validation, and report the actual results. Never close a PR automatically based only on a matching title, similar patch, or GitHub mergeability flag.
- Document the disposition and checks not run. Never claim that an obsolete PR was merged or that unexecuted tests passed.
<!-- ai-review-rules:obsolete-pr-triage:end -->

## 22. Required workflow for every task

Follow this sequence:

1. **Inspect:** Read applicable instructions, repository files, and existing tests.
2. **Investigate:** Identify the root cause, relevant current APIs, and affected components.
3. **Plan:** Select the smallest complete, maintainable solution.
4. **Implement:** Make the necessary code, test, documentation, and translation changes.
5. **Validate:** Run the relevant tests, linting, type checking, and integration validation.
6. **Review:** Inspect the diff for regressions, unused imports, accidental behavior changes, security issues, and incomplete cleanup.
7. **Report:** Summarize what changed, why it changed, what was tested, and what remains unverified.

Do not stop after producing a plan when the requested task is implementation. Proceed with the implementation and validation unless blocked by missing information, unavailable tools, or a necessary authorization.

If blocked, state the specific blocker and the smallest action required to proceed.

## 23. Code Review Instructions

Review this repository as a senior Python engineer specializing in Home Assistant custom integrations.

## Runtime and compatibility

* Target the latest stable Home Assistant Core release and Python 3.14 or later.
* Verify APIs against the current Home Assistant implementation and official documentation when necessary.
* Identify and remove deprecated APIs in repository-owned code and tests under the mandatory no-deprecated-APIs rule; flag incompatible imports and unsupported entity or config-entry patterns. Unresolved repository-owned deprecations block merge readiness.

## Correctness

* Report only actionable defects introduced by the pull request.
* Before reporting a failure from a synthetic fixture or bot comment, trace whether its inputs can arise through supported configuration, the pinned SDK, actual API responses, cache restoration or a verified lifecycle path. Distinguish defensive hardening from an observed or reachable regression.
* Prioritize runtime exceptions, incorrect state calculations, race conditions, data loss, and regressions.
* Verify entity availability, unique IDs, device registry identifiers, entity descriptions, and config-entry lifecycle.
* Check migration logic for existing entity and device registry entries.
* Check that entities are created only when the underlying feature or contract is available.

## Asynchronous programming

* Identify blocking I/O or CPU-heavy work in the event loop.
* Check cancellation, timeouts, retries, resource cleanup, and concurrent task handling.
* Prefer Home Assistant's shared HTTP session and supported async APIs.
* Verify coordinator refresh and failure-handling behavior.

## Python quality

* Require complete and accurate type hints for functions and methods.
* Check the docstrings of new and modified modules, classes, methods, and functions for accuracy and consistency with the surrounding code.
* Prefer modern Python syntax, snake_case names, and built-in generic types.
* Avoid unnecessary imports, mutable defaults, broad exception handling, and redundant abstractions.
* Use lazy `%` formatting in logging calls.
* Use timezone-aware datetimes.
* Enforce the [mandatory Cognitive Complexity limit of 15](#cognitive-complexity-mandatory-maximum-15) for every affected function and method, including test code.

## Testing

* Identify missing regression tests for meaningful behavioral changes.
* Check edge cases, failure paths, and compatibility with current Home Assistant test utilities.
* Do not claim tests passed unless there is evidence they ran successfully.

## Review output

* Report findings by severity: critical, high, medium, or low.
* For every finding, explain the specific failure scenario and its impact.
* Provide the affected file and line.
* Suggest a concrete fix where practical.
* Do not report speculative issues, stylistic preferences as bugs, or issues unrelated to the diff.
* Correct a posted finding promptly when later evidence disproves its scenario or severity; do not leave an inaccurate merge blocker. When authorized to reply to unresolved threads, refresh their state, give an evidence-based answer or concrete fix, and verify each reply before reporting completion.
* If no actionable defects are found, state that explicitly.
* Never modify files or merge a pull request as part of a review.


## 24. Definition of done

A task is complete only when all applicable conditions are satisfied:

* [ ] The root cause or requirement has been addressed.
* [ ] The implementation follows the current supported Home Assistant APIs.
* [ ] The code is asynchronous wherever required.
* [ ] Type annotations and docstrings are complete for new or refactored code.
* [ ] Error handling and input validation are appropriate.
* [ ] Existing config entries and entity identities remain compatible, or a migration is included.
* [ ] Relevant automated tests have been added or updated.
* [ ] Applicable tests and static checks have been executed.
* [ ] Every new or modified function and method, including extracted helpers, has verified Cognitive Complexity of at most 15; any unavailable verification is explicitly reported and remains pending.
* [ ] Manifest, translations, and documentation remain valid.
* [ ] No credentials, secrets, or sensitive diagnostic information have been exposed.
* [ ] The diff contains no unrelated changes.
* [ ] The final report accurately describes the changes and validation results.

**Final rule:** Follow current Home Assistant requirements and repository-specific instructions over outdated examples, personal assumptions, and generated code patterns. Prefer one correct, tested, production-ready solution over multiple speculative alternatives.
