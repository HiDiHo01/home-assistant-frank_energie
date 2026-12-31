"""Guard the stable and beta Home Assistant channel tests and their reporting."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_workflow_ci_reliability import _named_step, _read_workflow


def _job() -> dict[str, object]:
    """Read the channel test job."""
    return _read_workflow("ha-channel-tests.yml")["jobs"]["test"]


def _step(name: str) -> dict[str, object]:
    """Return exactly one named step."""
    return _named_step("ha-channel-tests.yml", "test", name)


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
        ["bash", "-c", _step(name)["run"]],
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
    """Only canonical stable and beta versions reach the later steps."""
    payload = tmp_path / "channel.json"
    payload.write_text(
        json.dumps({"homeassistant": {"default": version}}), encoding="utf-8"
    )
    result, output = _run_step(
        "Look up the channel's Home Assistant version",
        tmp_path,
        f'cat "{payload}"',
        {"CHANNEL": "beta"},
    )
    assert (result.returncode == 0) is accepted, result.stderr
    assert output == (f"version={version}\n" if accepted else "")


@pytest.mark.parametrize(
    ("curl", "status", "output"),
    [
        ("printf 200", 0, "found=true\n"),
        ("printf 404", 0, "found=false\n"),
        ("printf 503", 1, ""),
        ("exit 28", 1, ""),
    ],
)
def test_only_a_missing_package_skips_the_channel(
    tmp_path: Path, curl: str, status: int, output: str
) -> None:
    """An unreachable or failing package index must not look like a skip."""
    result, written = _run_step(
        "Check pytest-homeassistant has that version",
        tmp_path,
        curl,
        {"VERSION": "2027.1.0b0"},
    )
    assert result.returncode == status, result.stderr
    assert written == output


def test_both_channels_report_independently() -> None:
    """One channel failing must neither cancel the other nor go unreported."""
    job = _job()
    assert job["strategy"] == {
        "fail-fast": False,
        "matrix": {"channel": ["stable", "beta"]},
    }
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert job["steps"][-1]["name"] == "File a tracking issue on failure"
    assert job["steps"][-1]["if"] == "failure()"


@pytest.mark.parametrize(("open_issues", "created"), [([], 1), ([{"number": 7}], 0)])
def test_failure_opens_one_tracking_issue_per_channel(
    open_issues: list[dict[str, int]], created: int
) -> None:
    """Run the real reporting script against a stub GitHub client."""
    script = _step("File a tracking issue on failure")["with"]["script"]
    harness = f"""
const created = [];
const github = {{ rest: {{ issues: {{
  listForRepo: async () => ({{ data: {json.dumps(open_issues)} }}),
  create: async (issue) => created.push(issue),
}} }} }};
const context = {{ repo: {{ owner: "o", repo: "r" }}, serverUrl: "https://x", runId: 1 }};
process.env.CHANNEL = "beta";
process.env.HA_VERSION = "2027.1.0b0";
(async () => {{
{script}
}})().then(() => process.stdout.write("\\nRESULT" + JSON.stringify(created)));
"""
    result = subprocess.run(
        ["node", "-e", harness], capture_output=True, text=True, timeout=10, check=True
    )
    issues = json.loads(result.stdout.rsplit("RESULT", 1)[1])
    assert len(issues) == created
    if issues:
        assert issues[0]["labels"] == ["ha-beta-failure"]
        assert "2027.1.0b0" in issues[0]["body"]
        assert "https://x/o/r/actions/runs/1" in issues[0]["body"]
