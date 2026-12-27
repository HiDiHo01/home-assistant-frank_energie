"""Verify the permissions and trust boundaries of the PR automation."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _workflow(filename: str) -> dict[str, object]:
    """Load one workflow with YAML 1.1's unquoted on key normalized."""
    data = yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))
    if True in data:
        data["on"] = data.pop(True)
    return data


@pytest.mark.parametrize(
    ("filename", "source", "job"),
    [
        ("label.yml", "pr-label-request.yml", "labeler"),
        ("dependabot-auto-merge.yml", "ci.yaml", "dependabot"),
    ],
)
def test_write_jobs_only_follow_known_pr_workflows(
    filename: str, source: str, job: str
) -> None:
    """Keep write access on the default branch and never consume PR code or files."""
    workflow = _workflow(filename)
    events = workflow["on"]
    assert isinstance(events, dict)
    assert "pull_request_target" not in events
    assert "pull_request" not in events
    assert events["workflow_run"] == {
        "workflows": [_workflow(source)["name"]],
        "types": ["completed"],
    }
    assert workflow["permissions"] == {}
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    guard = jobs[job]["if"]
    assert f"github.event.workflow_run.path == '.github/workflows/{source}'" in guard
    assert "github.event.workflow_run.event == 'pull_request'" in guard
    assert "github.event.workflow_run.conclusion == 'success'" in guard
    for step in jobs[job]["steps"]:
        if "uses" in step:
            assert step["uses"].split("@")[0] in {
                "actions/github-script",
                "actions/labeler",
                "step-security/harden-runner",
            }


def test_label_request_has_no_repository_permissions() -> None:
    """Include title edits and closing events without granting the PR any writes."""
    request = _workflow("pr-label-request.yml")
    assert request["permissions"] == {}
    events = request["on"]
    assert isinstance(events, dict)
    assert set(events) == {"pull_request"}
    assert set(events["pull_request"]["types"]) == {
        "opened",
        "edited",
        "reopened",
        "synchronize",
        "closed",
    }
    assert request["run-name"] == "Label PR ${{ github.event.number }}"


def _run_dependabot(
    *,
    updates: tuple[str, ...] = ("patch",),
    run_fields: dict[str, object] | None = None,
    pr_fields: dict[str, object] | None = None,
    verified: bool = True,
    author: str = "dependabot[bot]",
    author_id: int = 49699333,
    sha: str = "tested",
    count: int = 1,
    matches: int = 1,
) -> dict[str, object]:
    """Exercise the job guard and signed YAML parsing with offline API responses."""
    jobs = _workflow("dependabot-auto-merge.yml")["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["dependabot"]
    metadata = next(step for step in job["steps"] if step.get("id") == "update")
    branch = "dependabot/pip/example-1.0.1"
    run = {
        "event": "pull_request",
        "path": ".github/workflows/ci.yaml",
        "conclusion": "success",
        "head_repository": {"id": 42},
        "actor": {"login": "dependabot[bot]", "id": 49699333},
        "head_branch": branch,
        "head_sha": "tested",
        "pull_requests": [],
        **(run_fields or {}),
    }
    pull = {
        "number": 42,
        "user": {"login": "dependabot[bot]", "id": 49699333},
        "base": {"ref": "main"},
        "head": {"repo": {"id": 42}, "ref": branch, "sha": "tested"},
        "state": "open",
        "draft": False,
        **(pr_fields or {}),
    }
    rows = "".join(
        f"- dependency-name: example-{index}\n  update-type: version-update:semver-{kind}\n"
        for index, kind in enumerate(updates)
    )
    message = (
        f"Bump example\n\n---\nupdated-dependencies:\n{rows}...\n\nSigned-off-by: bot"
    )
    commit = {
        "sha": sha,
        "author": {"login": author, "id": author_id},
        "commit": {"message": message, "verification": {"verified": verified}},
    }
    program = f"""
import {{ execFileSync }} from "node:child_process";
const event = {{ workflow_run: {json.dumps(run)}, repository: {{ id: 42, default_branch: "main" }} }};
const context = {{ payload: event, repo: {{ owner: "owner", repo: "repo" }} }};
const calls = {{}};
const core = {{ setOutput: (key, value) => calls[key] = value }};
const exec = {{ getExecOutput: (tool, args, options) => {{
  if (tool !== "yq") throw new Error("Unexpected command");
  return {{ stdout: execFileSync(tool, args, {{ input: options.input, encoding: "utf8", timeout: 5000 }}) }};
}} }};
const github = {{ event, rest: {{ pulls: {{
  list: async params => {{
    calls.list = params;
    return {{ data: {json.dumps([pull] * matches)} }};
  }},
  listCommits: async params => {{
    calls.commits = params;
    return {{ data: {json.dumps([commit] * count)} }};
  }}
}} }} }};
const startsWith = (value, prefix) => value.startsWith(prefix);
async function checkUpdate() {{
{metadata["with"]["script"]}
}}
if ({job["if"]}) await checkUpdate();
process.stdout.write(JSON.stringify(calls));
"""
    result = subprocess.run(
        ["node", "--input-type=module"],
        input=program,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "change",
    [
        {"event": "push"},
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"path": ".github/workflows/other.yml"},
        {"actor": {"login": "contributor"}},
        {"actor": {"login": "dependabot[bot]", "id": "49699333"}},
        {"actor": {"login": "dependabot[bot]", "id": 123}},
        {"actor": {"login": "dependabot[bot]"}},
        {"head_repository": {"id": 43}},
        {"head_branch": "feature"},
    ],
)
def test_ineligible_run_never_calls_api(change: dict[str, object]) -> None:
    """Reject other workflows, unsuccessful runs, forks and non-bot actors."""
    assert _run_dependabot(run_fields=change) == {}


@pytest.mark.parametrize(
    "change",
    [
        {"state": "closed"},
        {"draft": True},
        {"auto_merge": {"enabled_by": "owner"}},
        {"user": {"login": "contributor"}},
        {"user": {"login": "dependabot[bot]", "id": 123}},
        {"user": {"login": "dependabot[bot]"}},
        {"base": {"ref": "release"}},
        {
            "head": {
                "repo": {"id": 42},
                "ref": "dependabot/pip/example-1.0.1",
                "sha": "new",
            }
        },
        {
            "head": {
                "repo": {"id": 43},
                "ref": "dependabot/pip/example-1.0.1",
                "sha": "tested",
            }
        },
    ],
)
def test_changed_pr_is_ignored_before_commit_lookup(change: dict[str, object]) -> None:
    """Only a live bot PR for the tested head may reach metadata inspection."""
    calls = _run_dependabot(pr_fields=change)
    assert "list" in calls
    assert "commits" not in calls
    assert "number" not in calls


def test_unverified_or_ambiguous_sources_cannot_request_merge() -> None:
    """Leave missing, ambiguous, unsigned or changed updates to maintainers."""
    assert "number" not in _run_dependabot(matches=0)
    assert "number" not in _run_dependabot(matches=2)
    assert "number" not in _run_dependabot(count=2)
    assert "number" not in _run_dependabot(verified=False)
    assert "number" not in _run_dependabot(author="contributor")
    assert "number" not in _run_dependabot(author_id=123)
    assert "number" not in _run_dependabot(sha="new")


@pytest.mark.parametrize(
    ("updates", "eligible"),
    [
        (("patch",), True),
        (("minor",), True),
        (("minor", "patch"), True),
        (("major",), False),
        (("patch", "major"), False),
        (("unknown",), False),
        ((), False),
    ],
)
def test_only_verified_minor_and_patch_updates_can_merge(
    updates: tuple[str, ...], eligible: bool
) -> None:
    """Parse the signed document through yq and check every dependency."""
    calls = _run_dependabot(updates=updates)
    assert calls["list"] == {
        "owner": "owner",
        "repo": "repo",
        "state": "open",
        "base": "main",
        "head": "owner:dependabot/pip/example-1.0.1",
        "per_page": 2,
    }
    assert calls["commits"] == {
        "owner": "owner",
        "repo": "repo",
        "pull_number": 42,
        "per_page": 2,
    }
    assert calls.get("number") == (42 if eligible else None)


def test_merge_is_bound_to_the_verified_number_and_head() -> None:
    """The CLI must reject changes between checking metadata and merging."""
    jobs = _workflow("dependabot-auto-merge.yml")["jobs"]
    assert isinstance(jobs, dict)
    step = jobs["dependabot"]["steps"][-1]
    assert step["if"] == "steps.update.outputs.number != ''"
    assert step["env"]["PR_NUMBER"] == "${{ steps.update.outputs.number }}"
    assert step["env"]["HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    assert step["run"] == (
        'gh pr merge "$PR_NUMBER" --repo "$GITHUB_REPOSITORY" '
        '--match-head-commit "$HEAD_SHA" --auto --squash'
    )
