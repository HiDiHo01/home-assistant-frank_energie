"""Guard the beta Home Assistant tests and the reporting of release failures."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_workflow_ci_reliability import ROOT, _named_step, _read_workflow

_BETA = "ha-beta-tests.yml"
_HELPER = ROOT / ".github" / "helpers" / "report_ha_failure.js"


def _run_step(
    name: str, tmp_path: Path, curl: str, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Execute a real step script with a stub curl and capture its outputs."""
    stub = tmp_path / "curl"
    stub.write_text(f"#!/bin/bash\n{curl}\n", encoding="utf-8")
    stub.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-c", _named_step(_BETA, "beta", name)["run"]],
        env=env
        | {
            "PATH": os.pathsep.join([str(tmp_path), os.environ["PATH"]]),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return result, output.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("version", "accepted"),
    [
        ("2026.12.4", True),
        ("2027.1.0b0", True),
        ("null", False),
        ("2027.1.0.dev0", False),
        ("2027.1.0\nfound=true", False),
    ],
)
def test_channel_version_is_validated(
    tmp_path: Path, version: str, accepted: bool
) -> None:
    """Only canonical release versions reach the later steps, over HTTPS only."""
    payload = tmp_path / "channel.json"
    payload.write_text(
        json.dumps({"homeassistant": {"default": version}}), encoding="utf-8"
    )
    result, output = _run_step(
        "Look up the beta channel's Home Assistant version",
        tmp_path,
        f'[[ "$*" == "--disable --proto =https --proto-redir =https "* ]] || exit 64\n'
        f'cat "{payload}"',
        {},
    )
    assert (result.returncode == 0) is accepted, result.stderr
    assert output == (f"version={version}\n" if accepted else "")


@pytest.mark.parametrize(
    ("version", "curl", "status", "output"),
    [
        ("2027.1.0b0", "printf 200", 0, "found=true\n"),
        ("2027.1.0b0", "printf 404", 0, "found=false\n"),
        ("2027.1.0b0", "printf 503", 1, ""),
        ("2027.1.0b0", "exit 28", 1, ""),
        ("2026.12.4", "exit 28", 0, "found=false\n"),  # no beta: ci.yaml has it
    ],
)
def test_only_an_untestable_beta_is_skipped(
    tmp_path: Path, version: str, curl: str, status: int, output: str
) -> None:
    """An unreachable or failing package index must not look like a skip."""
    result, written = _run_step(
        "Check pytest-homeassistant has that version",
        tmp_path,
        f'[[ "$*" == "--disable --proto =https --proto-redir =https "* ]] || exit 64\n'
        f"{curl}",
        {"VERSION": version},
    )
    assert result.returncode == status, result.stderr
    assert written == output


@pytest.mark.parametrize(
    ("workflow", "tested", "report", "channel"),
    [
        (
            "ci.yaml",
            "latest-home-assistant",
            "report-latest-home-assistant-failure",
            "stable",
        ),
        (_BETA, "beta", "report-beta-failure", "beta"),
    ],
)
def test_release_failures_are_reported_from_a_separate_job(
    workflow: str, tested: str, report: str, channel: str
) -> None:
    """The job running the tests never holds the token that writes issues."""
    jobs = _read_workflow(workflow)["jobs"]
    assert jobs[tested]["permissions"] == {"contents": "read"}
    stage = jobs[tested]["outputs"]["stage"]
    assert "steps.resolve.outputs.solving == 'true'" in stage
    for step_id in ("resolve", "install", "verify", "pytest"):
        assert [s.get("id") for s in jobs[tested]["steps"]].count(step_id) == 1
        assert f"steps.{step_id}.outcome == 'failure'" in stage
    job = jobs[report]
    assert job["needs"] == tested
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert f"needs.{tested}.outputs.stage != ''" in job["if"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert job["concurrency"]["group"] == f"ha-{channel}-failure-issue"
    assert job["steps"][-1]["env"]["CHANNEL"] == channel
    assert "report_ha_failure.js" in job["steps"][-1]["with"]["script"]


def test_pull_requests_do_not_file_stable_issues() -> None:
    """Only the nightly and manual runs report a broken stable release."""
    condition = _read_workflow("ci.yaml")["jobs"][
        "report-latest-home-assistant-failure"
    ]["if"]
    assert "github.event_name == 'schedule'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "pull_request" not in condition


@pytest.mark.parametrize(("open_issues", "created"), [([], 1), ([{"number": 7}], 0)])
def test_failure_opens_one_tracking_issue_per_channel(
    open_issues: list[dict[str, int]], created: int
) -> None:
    """Run the real reporting script against a stub GitHub client."""
    harness = f"""
const report = require({json.dumps(str(_HELPER))});
const created = [];
const github = {{ rest: {{ issues: {{
  listForRepo: async () => ({{ data: {json.dumps(open_issues)} }}),
  create: async (issue) => created.push(issue),
}} }} }};
const context = {{ repo: {{ owner: "o", repo: "r" }}, serverUrl: "https://x", runId: 1 }};
report({{ github, context }}).then(
  () => process.stdout.write("\\nRESULT" + JSON.stringify(created)));
"""
    result = subprocess.run(
        ["node", "-e", harness],
        env=os.environ
        | {"CHANNEL": "beta", "HA_VERSION": "2027.1.0b0", "STAGE": "the tests"},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    issues = json.loads(result.stdout.rsplit("RESULT", 1)[1])
    assert len(issues) == created
    if issues:
        assert issues[0]["labels"] == ["ha-beta-failure"]
        assert "2027.1.0b0" in issues[0]["body"]
        assert "during the tests" in issues[0]["body"]
        assert "https://x/o/r/actions/runs/1" in issues[0]["body"]
