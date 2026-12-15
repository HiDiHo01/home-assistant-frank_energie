"""Guard the CI workflows against download, lint, and release regressions."""

import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _read_workflow(name: str) -> dict[object, object]:
    """Parse a repository workflow using the installed YAML loader."""
    result = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(result, dict)
    return result


def _named_step(workflow_name: str, job_name: str, name: str) -> dict[str, object]:
    """Return exactly one matching step from the selected GitHub Actions job."""
    workflow = _read_workflow(workflow_name)
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs[job_name]
    assert isinstance(job, dict)
    steps = job["steps"]
    assert isinstance(steps, list)
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1
    return matches[0]


def _load_baseline_checker() -> ModuleType:
    """Import the actual Flake8 baseline checker without executing its entry point."""
    script = ROOT / ".github" / "helpers" / "check_flake8_baseline.py"
    specification = importlib.util.spec_from_file_location(
        "check_flake8_baseline", script
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def test_link_check_retries_and_verifies_a_pinned_binary() -> None:
    """Verify the pinned Lychee binary and keep accepted status codes narrowly scoped."""
    install_step = _named_step(
        "link-check.yml", "link-check", "Install verified Lychee stable release"
    )
    environment = install_step["env"]
    assert isinstance(environment, dict)
    assert environment["LYCHEE_SHA256"] == (
        "1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a"
    )
    script = install_step["run"]
    assert isinstance(script, str)
    assert "curl " in script
    assert "--retry 3 --retry-all-errors" in script
    assert "--connect-timeout 10 --max-time 35" in script
    assert "api.github.com/repos/lycheeverse/lychee/releases/assets/409959156" in script
    assert '--header "Authorization: Bearer $GITHUB_TOKEN"' in script
    assert "sha256sum --check" in script
    assert 'echo "$RUNNER_TEMP/lychee-bin" >> "$GITHUB_PATH"' in script
    assert install_step.get("continue-on-error", False) is False
    harden_step = _named_step("link-check.yml", "link-check", "Harden Runner")
    allowed_endpoints = str(harden_step["with"]["allowed-endpoints"])
    assert "www.frankenergie.nl:443" in allowed_endpoints
    assert "klantenservice.frankenergie.nl:443" in allowed_endpoints
    lychee = _named_step("link-check.yml", "link-check", "Run Lychee")
    assert lychee.get("continue-on-error", False) is False
    assert "lychee --verbose" in str(lychee["run"])
    assert "--max-retries 5 --retry-wait-time 2" in str(lychee["run"])
    assert "--accept 200,403,429" in str(lychee["run"])
    assert "503" not in str(lychee["run"])
    assert "404" not in str(lychee["run"])
    assert "--exclude-file" not in str(lychee["run"])


def test_releases_link_is_verified_through_its_actual_github_api() -> None:
    """Exclude only unreliable HTML and still block when releases are missing."""
    patterns = [
        line.strip()
        for line in (ROOT / ".lycheeignore").read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("^https://github")
    ]
    assert len(patterns) == 1
    assert re.search(
        patterns[0],
        "https://github.com/HiDiHo01/home-assistant-frank_energie/releases/",
    )
    assert not re.search(patterns[0], "https://github.com/another/repo/releases/")
    assert not re.search(
        patterns[0],
        "https://github.com/HiDiHo01/home-assistant-frank_energie/releases/tag/v2026.9.20",
    )
    api_step = _named_step(
        "link-check.yml", "link-check", "Verify GitHub Releases via API"
    )
    assert api_step["env"] == {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
    script = str(api_step["run"])
    assert "gh api" in script
    assert "releases?per_page=1" in script
    assert ".[0].html_url" in script
    assert "exit 1" in script
    assert api_step.get("continue-on-error", False) is False


def test_ruff_checks_main_pushes_and_python_pull_requests() -> None:
    """Keep Ruff active for every main push and relevant changed Python files."""
    workflow = _read_workflow("ruff.yml")
    events = workflow.get("on", workflow.get(True))
    assert isinstance(events, dict)
    assert events["push"]["branches"] == ["main"]
    paths = events["pull_request"]["paths"]
    assert "custom_components/**/*.py" in paths
    assert "tests/**/*.py" in paths
    assert "pyproject.toml" in paths


def test_release_uses_supported_python_and_safe_shell_parameters() -> None:
    """Never interpolate untrusted tag names into a shell command."""
    python_setup = _named_step("release.yml", "release_zip_file", "Set up Python")
    assert python_setup["with"]["python-version"] == "3.14.10"
    version_step = _named_step("release.yml", "release_zip_file", "Set version number")
    asset_step = _named_step("release.yml", "release_zip_file", "Upload Release Asset")
    for step in (version_step, asset_step):
        environment = step["env"]
        assert isinstance(environment, dict)
        assert environment["RELEASE_TAG"] == "${{ github.event.release.tag_name }}"
        script = str(step["run"])
        assert '"$RELEASE_TAG"' in script
        assert "${{" not in script
    zip_step = _named_step("release.yml", "release_zip_file", "Combine ZIP")
    assert '"$RUNNER_TEMP/frank_energie.zip"' in str(zip_step["run"])
    assert "--clobber" in str(asset_step["run"])


def test_quality_workflow_performs_json_validation_without_tier_claims() -> None:
    """Make basic validation real while avoiding a false Platinum assertion."""
    json_step = _named_step(
        "quality_scale.yml", "quality-scale", "Validate manifest and localization JSON"
    )
    script = json_step["run"]
    assert isinstance(script, str)
    assert 'manifest.get("domain")' in script
    assert 'manifest.get("config_flow")' in script
    assert 'json.loads(path.read_text(encoding="utf-8"))' in script
    summary = _named_step("quality_scale.yml", "quality-scale", "Summary")
    assert "not Platinum certification" in str(summary["run"])


def test_ci_blocks_new_full_flake8_violations() -> None:
    """Require stable Python while keeping experimental wheels diagnostic."""
    workflow = _read_workflow("ci.yaml")
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["run"]
    assert isinstance(job, dict)
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["strategy"]["matrix"]["include"] == [
        {"python-version": "3.14.10", "experimental": False},
        {"python-version": "3.15.3", "experimental": True},
        {"python-version": "3.16.0-alpha.2", "experimental": True},
    ]
    assert job["continue-on-error"] == "${{ matrix.experimental }}"
    assert job["strategy"]["fail-fast"] is False
    environment_step = _named_step(
        "ci.yaml", "run", "Verify Home Assistant test environment"
    )
    assert environment_step["if"] == "${{ !matrix.experimental }}"
    assert "(3, 14, 10)" in str(environment_step["run"])
    wheel_step = _named_step(
        "ci.yaml", "run", "Diagnose experimental Python wheel availability"
    )
    assert wheel_step["if"] == (
        "${{ !cancelled() && matrix.experimental && steps.smoke_tooling.outcome == 'success' }}"
    )
    assert "parse_wheel_filename" in str(wheel_step["run"])
    assert "sys_tags" in str(wheel_step["run"])
    install_step = _named_step("ci.yaml", "run", "Install dependencies with Poetry")
    assert install_step["if"] == "${{ !matrix.experimental }}"
    assert install_step["timeout-minutes"] == 10
    assert "poetry sync --with dev --no-root" in str(install_step["run"])
    client_step = _named_step(
        "ci.yaml", "run", "Install experimental upstream client for offline smoke tests"
    )
    assert client_step["if"] == (
        "${{ !cancelled() && matrix.experimental && steps.python.outcome == 'success' }}"
    )
    assert "--only-binary=:all:" in str(client_step["run"])
    assert 'pip install --no-deps "$client_requirement"' in str(client_step["run"])
    assert "importlib.metadata import requires" in str(client_step["run"])
    assert "manifest.json" in str(client_step["run"])
    smoke_step = _named_step(
        "ci.yaml", "run", "Run experimental upstream client smoke tests"
    )
    assert smoke_step["if"] == (
        "${{ !cancelled() && matrix.experimental && steps.smoke_install.outcome == 'success' }}"
    )
    assert "test_python_smoke.py" in str(smoke_step["run"])
    assert "PythonClientSmokeTests" in str(smoke_step["run"])
    assert _named_step("ci.yaml", "run", "Test with pytest")["if"] == (
        "${{ !cancelled() && !matrix.experimental && steps.environment.outcome == 'success' }}"
    )
    summary_step = _named_step(
        "ci.yaml", "run", "Summarize experimental Python compatibility"
    )
    assert summary_step["if"] == "${{ always() && matrix.experimental }}"
    assert "CLIENT_INSTALL_OUTCOME" in summary_step["env"]
    assert "SMOKE_OUTCOME" in summary_step["env"]
    assert "Home Assistant dependencies and pytest: not run" in str(summary_step["run"])

    full_check = _named_step("ci.yaml", "run", "Enforce no new Flake8 violations")
    assert full_check["run"] == (
        "poetry run python .github/helpers/check_flake8_baseline.py"
    )
    assert "|| true" not in full_check["run"]
    assert "--select=E9,F63,F7,F82" in str(
        _named_step("ci.yaml", "run", "Lint with flake8")["run"]
    )


def test_experimental_smoke_reports_independent_outcomes() -> None:
    """Keep syntax and wheel diagnostics available before SDK installation."""
    job = _read_workflow("ci.yaml")["jobs"]["run"]
    names = [step["name"] for step in job["steps"]]
    syntax_name = "Run experimental interpreter and syntax smoke tests"
    audit_name = "Diagnose experimental Python wheel availability"
    client_name = "Install experimental upstream client for offline smoke tests"
    assert names.index(syntax_name) < names.index(audit_name)
    assert names.index(audit_name) < names.index(client_name)

    syntax = _named_step("ci.yaml", "run", syntax_name)
    assert syntax["if"] == "${{ matrix.experimental }}"
    assert syntax["env"]["EXPECTED_PYTHON_VERSION"] == "${{ matrix.python-version }}"
    assert "PythonSyntaxSmokeTests" in syntax["run"]
    assert "-W error::DeprecationWarning" in syntax["run"]

    client = _named_step("ci.yaml", "run", client_name)
    assert '--only-binary=:all: --no-deps "$client_requirement"' in client["run"]
    smoke = _named_step(
        "ci.yaml", "run", "Run experimental upstream client smoke tests"
    )
    assert "-W error::DeprecationWarning" in smoke["run"]
    summary = _named_step(
        "ci.yaml", "run", "Summarize experimental Python compatibility"
    )
    assert summary["env"]["SYNTAX_OUTCOME"] == "${{ steps.syntax.outcome }}"
    assert summary["env"]["WHEEL_AUDIT_OUTCOME"] == "${{ steps.wheel_audit.outcome }}"
    assert "skipped SDK tests are not a pass" in summary["run"]


def test_experimental_syntax_smoke_runs_without_site_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execute the actual syntax suite without loading installed SDK or HA."""
    script = ROOT / ".github" / "helpers" / "test_python_smoke.py"
    command = [sys.executable, "-S", str(script), "PythonSyntaxSmokeTests", "-v"]
    actual = ".".join(str(part) for part in sys.version_info[:3])
    monkeypatch.setenv("EXPECTED_PYTHON_VERSION", actual)
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "Ran 2 tests" in result.stderr

    monkeypatch.setenv("EXPECTED_PYTHON_VERSION", "0.0.0")
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode != 0
    assert "AssertionError" in result.stderr


def test_homeassistant_test_dependencies_match_the_official_plugin() -> None:
    """Ensure Core and the official test plugin share the same locked version."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_dependencies = project["tool"]["poetry"]["group"]["dev"]["dependencies"]
    assert dev_dependencies["homeassistant"] == "==2026.11.0"
    assert dev_dependencies["pytest-homeassistant"] == "==2026.11.0"
    assert "pytest-homeassistant-custom-component" not in dev_dependencies
    assert (
        "pytest-homeassistant"
        in project["tool"]["pytest"]["ini_options"]["required_plugins"]
    )

    lock_data = tomllib.loads((ROOT / "poetry.lock").read_text(encoding="utf-8"))
    locked_versions = {
        package["name"]: package["version"] for package in lock_data["package"]
    }
    assert locked_versions["homeassistant"] == "2026.11.0"
    assert locked_versions["pytest-homeassistant"] == "2026.11.0"
    assert "pytest-homeassistant-custom-component" not in locked_versions


def test_latest_homeassistant_validation_is_blocking_and_isolated() -> None:
    """Preserve the locked suite and require real latest-release test evidence."""
    workflow = _read_workflow("ci.yaml")
    assert workflow[True]["schedule"]
    jobs = workflow["jobs"]
    latest = jobs["latest-home-assistant"]
    assert latest.get("continue-on-error", False) is False
    assert "if" not in latest
    assert latest["permissions"] == {"contents": "read"}
    locked = jobs["run"]
    assert locked["needs"] == "latest-home-assistant"
    assert "!cancelled()" in locked["if"]
    gate = _named_step("ci.yaml", "run", "Require latest-release validation")
    assert "!matrix.experimental" in gate["if"]
    assert "needs.latest-home-assistant.result != 'success'" in gate["if"]
    assert (
        subprocess.run(
            ["bash", "-c", gate["run"]], capture_output=True, timeout=5, check=False
        ).returncode
        == 1
    )

    checkout = _named_step("ci.yaml", "latest-home-assistant", "Checkout candidate")
    assert "github.event.pull_request.head.sha" in checkout["with"]["ref"]
    assert "|| github.sha" in checkout["with"]["ref"]
    assert checkout["with"]["persist-credentials"] is False
    resolve = _named_step(
        "ci.yaml", "latest-home-assistant", "Resolve isolated latest-release lock"
    )
    command = resolve["run"]
    assert 'project="$RUNNER_TEMP/latest-ha"' in command
    assert 'cp pyproject.toml poetry.lock "$project/"' in command
    assert 'cd "$project"' in command
    assert "poetry add --group dev --lock" in command
    assert '"homeassistant==$HA_VERSION" "pytest-homeassistant==$HA_VERSION"' in command
    assert "poetry check --lock" in command
    assert "homeassistant/package_constraints.txt?ref=$HA_VERSION" in command
    assert "--anyio-pin" in command
    assert '"$anyio_pin"' in command
    assert "git diff --exit-code HEAD -- pyproject.toml poetry.lock" in command


def test_latest_homeassistant_runs_full_suite_and_rechecks_release() -> None:
    """Verify release discovery, installation, test execution and evidence."""
    job = "latest-home-assistant"
    discover = _named_step("ci.yaml", job, "Resolve latest stable Core release")
    assert "repos/home-assistant/core/releases/latest" in discover["run"]
    assert "latest_homeassistant.py" in discover["run"]
    install = _named_step(
        "ci.yaml", job, "Install isolated latest-release dependencies"
    )
    assert "poetry sync --with dev --no-root" in install["run"]
    assert "poetry run python -m pip check" in install["run"]
    verify = _named_step("ci.yaml", job, "Verify latest-release environment")
    assert "version(package) != expected" in verify["run"]
    assert "actual_anyio != expected_anyio" in verify["run"]
    assert "anyio-pin.txt" in verify["run"]
    assert "import_module('homeassistant.core')" in verify["run"]
    assert "import_module('pytest_homeassistant')" in verify["run"]
    test = _named_step("ci.yaml", job, "Test latest stable Home Assistant")
    assert '.venv/bin/python" -m pytest tests -ra' in test["run"]
    assert "-W error::RuntimeWarning" in test["run"]
    assert "-W error::pytest.PytestUnraisableExceptionWarning" in test["run"]
    assert "--junitxml=" in test["run"]
    recheck = _named_step("ci.yaml", job, "Verify release is still current")
    assert "repos/home-assistant/core/releases/latest" in recheck["run"]
    assert '--expected "$HA_VERSION"' in recheck["run"]
    evidence = _named_step("ci.yaml", job, "Upload latest-release validation evidence")
    for filename in (
        "poetry.lock",
        "pytest-results.xml",
        "candidate-sha.txt",
        "core-package-constraints.txt",
        "anyio-pin.txt",
    ):
        assert filename in evidence["with"]["path"]


@pytest.mark.parametrize(
    ("payload", "expected", "accepted"),
    [
        ({"tag_name": "2026.12.2", "draft": False, "prerelease": False}, None, True),
        (
            {"tag_name": "2026.12.2", "draft": False, "prerelease": False},
            "2026.12.2",
            True,
        ),
        (
            {"tag_name": "2026.12.3", "draft": False, "prerelease": False},
            "2026.12.2",
            False,
        ),
        ({"tag_name": "2026.12.2", "draft": True, "prerelease": False}, None, False),
        ({"tag_name": "2026.12.2b1", "draft": False, "prerelease": True}, None, False),
        (
            {"tag_name": "2026.12.2rc1", "draft": False, "prerelease": False},
            None,
            False,
        ),
        (
            {"tag_name": "2026.12.2\nversion=bad", "draft": False, "prerelease": False},
            None,
            False,
        ),
        ({"tag_name": "2026.12.2", "prerelease": False}, None, False),
        ({"tag_name": "2026.13.2", "draft": False, "prerelease": False}, None, False),
        ({"message": "API rate limit exceeded"}, None, False),
        ([], None, False),
    ],
)
def test_latest_homeassistant_release_parser(
    payload: object, expected: str | None, accepted: bool
) -> None:
    """Execute the real release selector against stable and invalid metadata."""
    script = ROOT / ".github" / "helpers" / "latest_homeassistant.py"
    command = [sys.executable, str(script)]
    if expected is not None:
        command.extend(["--expected", expected])
    result = subprocess.run(
        command,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if accepted:
        assert result.returncode == 0, result.stderr
        assert result.stdout == "2026.12.2\n"
    else:
        assert result.returncode != 0
        assert not result.stdout


@pytest.mark.parametrize(
    ("constraints", "expected"),
    [
        ("# Core constraints\nanyio==4.16.0\nh11==0.16.0\n", "anyio==4.16.0"),
        ("anyio==4.15.1\n", "anyio==4.15.1"),
        ("# anyio==4.16.0\n", None),
        ("anyio>=4.16.0\n", None),
        ("anyio==4.16.0\nanyio==4.15.1\n", None),
        ("anyio==4.16.0; python_version > '3.13'\n", None),
        ("anyio==4.16.0 --extra-index-url https://example.invalid\n", None),
        ("anyio==4.16.0rc1\n", None),
    ],
)
def test_latest_homeassistant_anyio_constraint(
    constraints: str, expected: str | None
) -> None:
    """Use only the exact official stable AnyIO constraint, failing closed."""
    script = ROOT / ".github" / "helpers" / "latest_homeassistant.py"
    result = subprocess.run(
        [sys.executable, str(script), "--anyio-pin"],
        input=constraints,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert not result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{expected}\n"


def test_flake8_parser_recognizes_diagnostics() -> None:
    """Parse structured Flake8 output rather than inspecting status alone."""
    module = _load_baseline_checker()
    report = (
        "./custom_components/frank_energie/sensor.py:17:3: "
        "C901 'async_setup_entry' is too complex (49)\n"
    )
    findings = module._parse_diagnostics(report)
    assert findings == Counter(
        {
            (
                "custom_components/frank_energie/sensor.py",
                "C901",
                "'async_setup_entry' is too complex (49)",
            ): 1
        }
    )


@pytest.mark.parametrize(
    ("extra_report", "expected_status"),
    (
        ("", 0),
        ("./tests/new_test.py:3:1: E501 line too long (160 > 120 characters)\n", 1),
    ),
)
def test_flake8_baseline_rejects_new_findings(
    extra_report: str, expected_status: int
) -> None:
    """Preserve known debt but block every additional lint finding."""
    module = _load_baseline_checker()
    baseline_data = json.loads(
        (ROOT / ".github" / "flake8-baseline.json").read_text(encoding="utf-8")
    )
    known = baseline_data["allowed"][0]
    report = (
        f"./{known['path']}:1:1: {known['code']} {known['message']}\n{extra_report}"
    )
    result = subprocess.CompletedProcess(
        args=["flake8"], returncode=1, stdout=report, stderr=""
    )
    with patch.object(module.subprocess, "run", return_value=result):
        assert module.main() == expected_status


def test_flake8_baseline_fails_when_scanner_errors() -> None:
    """An unrecognized tool failure must never pass the lint gate."""
    module = _load_baseline_checker()
    result = subprocess.CompletedProcess(
        args=["flake8"], returncode=2, stdout="", stderr="Unknown scanner error"
    )
    with patch.object(module.subprocess, "run", return_value=result):
        assert module.main() == 1


def test_manual_development_validation_is_opt_in() -> None:
    """Keep manual Ruff and repository exports outside normal PR jobs."""
    workflow = _read_workflow("ci.yaml")
    export = workflow[True]["workflow_dispatch"]["inputs"]["export_git_bundle"]
    assert export["type"] == "boolean"
    assert export["default"] is False
    bundle = workflow["jobs"]["export-git-bundle"]
    assert bundle["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.export_git_bundle"
        " && github.event.repository.private == false }}"
    )
    assert bundle["permissions"] == {"contents": "read"}
    checkout = _named_step("ci.yaml", "export-git-bundle", "Checkout full Git history")
    assert checkout["with"] == {
        "ref": "${{ github.sha }}",
        "fetch-depth": 0,
        "persist-credentials": False,
    }
    upload = _named_step("ci.yaml", "export-git-bundle", "Upload offline Git bundle")
    assert upload["with"]["path"] == "${{ runner.temp }}/repository.bundle"
    assert upload["with"]["retention-days"] == 7
    for name, args in (
        ("Manual Ruff lint", "check custom_components tests"),
        ("Manual Ruff format check", "format --check --diff custom_components tests"),
    ):
        step = _named_step("ci.yaml", "run", name)
        assert "github.event_name == 'workflow_dispatch'" in step["if"]
        assert "!matrix.experimental" in step["if"]
        assert step["with"]["version"] == "0.15.18"
        assert step["with"]["args"] == args


def test_offline_git_bundle_restores_selected_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the actual bundle step and restore history without a remote network."""
    source = tmp_path / "source"
    source.mkdir()

    def git(*args: str, cwd: Path = source) -> str:
        """Execute Git only against the synthetic test repository."""
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("commit", "--allow-empty", "-m", "initial")
    (source / "tracked.txt").write_text("tracked", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-m", "selected")
    selected = git("rev-parse", "HEAD")
    git("switch", "-c", "unrelated")
    git("commit", "--allow-empty", "-m", "unrelated")
    unrelated = git("rev-parse", "HEAD")
    git("checkout", "--detach", selected)
    (source / "untracked.txt").write_text("fixture", encoding="utf-8")
    monkeypatch.setenv("GITHUB_SHA", selected)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    step = _named_step("ci.yaml", "export-git-bundle", "Create and verify Git bundle")
    subprocess.run(
        ["bash", "-c", str(step["run"])],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    restored = tmp_path / "restored"
    git("clone", str(tmp_path / "repository.bundle"), str(restored))
    assert git("rev-parse", "HEAD", cwd=restored) == selected
    assert git("rev-list", "--count", "HEAD", cwd=restored) == "2"
    assert (restored / "tracked.txt").read_text(encoding="utf-8") == "tracked"
    assert not (restored / "untracked.txt").exists()
    assert unrelated not in git("rev-list", "--all", cwd=restored).splitlines()
