"""Check CI event guards, checkout recovery, and exact link exclusions."""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"


def _load_workflow(workflow_name: str) -> dict[object, object]:
    """Read a workflow as YAML instead of matching unrelated text fragments."""
    workflow = yaml.safe_load((WORKFLOWS / workflow_name).read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    return workflow


def _workflow_steps(workflow_name: str, job_name: str) -> list[dict[str, object]]:
    """Return the validated step mappings for a named workflow job."""
    jobs = _load_workflow(workflow_name)["jobs"]
    assert isinstance(jobs, dict)
    job = jobs[job_name]
    assert isinstance(job, dict)
    steps = job["steps"]
    assert isinstance(steps, list)
    assert all(isinstance(step, dict) for step in steps)
    return steps


def _named_step(workflow_name: str, job_name: str, step_name: str) -> dict[str, object]:
    """Require exactly one step with the requested name."""
    matching_steps = [
        step
        for step in _workflow_steps(workflow_name, job_name)
        if step.get("name") == step_name
    ]
    assert len(matching_steps) == 1
    return matching_steps[0]


def _step_script(step: dict[str, object]) -> str:
    """Extract an inline GitHub script from validated action inputs."""
    action_inputs = step["with"]
    assert isinstance(action_inputs, dict)
    script = action_inputs["script"]
    assert isinstance(script, str)
    return script


def _matches_event(condition: str, event_context: dict[str, str]) -> bool:
    """Evaluate the equality conjunctions used by these workflow guards."""
    comparisons: list[bool] = []
    for clause in condition.split("&&"):
        comparison = re.fullmatch(
            r"\s*((?:github|steps)\.[\w.]+)\s*(==|!=)\s*'([^']*)'\s*", clause
        )
        assert comparison is not None, f"Unsupported workflow condition: {clause}"
        context_key, comparison_operator, expected_value = comparison.groups()
        actual_value = event_context.get(context_key, "")
        values_equal = actual_value == expected_value
        comparisons.append(
            values_equal if comparison_operator == "==" else not values_equal
        )
    return all(comparisons)


def _run_labeler(
    *,
    issue: bool = False,
    title: str = "",
    initial_state: str = "open",
    live_state: str = "open",
    changes: int = 42,
    previous: tuple[str, ...] = (),
    run_override: dict[str, object] | None = None,
    live_sha: str = "tested",
) -> dict[str, object]:
    """Run both scripts against GitHub responses before and after file sync."""
    resolve = _named_step(
        "label.yml", "labeler", "Check current PR state before file labels"
    )
    apply = _named_step("label.yml", "labeler", "Apply labels")
    final = _named_step("label.yml", "labeler", "Label by title and size")
    run = {
        "display_title": "Label PR 357",
        "head_repository": {"id": 42},
        "head_branch": "patch",
        "head_sha": "tested",
        "pull_requests": [],
        **(run_override or {}),
    }
    item = {
        "number": 357,
        "title": title,
        "state": initial_state,
        "head": {"repo": {"id": 42}, "ref": "patch", "sha": "tested"},
        "additions": changes - 1,
        "deletions": 1,
        "labels": [{"name": name} for name in previous],
    }
    payload = {"issue": item} if issue else {"workflow_run": run}
    event = {"github.event_name": "issues" if issue else "workflow_run"}
    should_resolve = _matches_event(str(resolve["if"]), event)
    program = f"""
const item = {json.dumps(item)};
const context = {{
  payload: {json.dumps(payload)},
  repo: {{ owner: "example", repo: "integration" }},
}};
const calls = {{ labels: [], pulls: [], removed: [], comments: [] }};
const core = {{ setOutput: (key, value) => calls[key] = value }};
const github = {{ rest: {{
  issues: {{
    addLabels: async params => calls.labels.push(params),
    removeLabel: async params => calls.removed.push(params.name),
    createComment: async params => calls.comments.push(params.issue_number),
  }},
  pulls: {{ get: async params => {{
    calls.pulls.push(params);
    return {{ data: item }};
  }} }},
}} }};
async function resolveTarget() {{
{_step_script(resolve)}
}}
async function labelItem() {{
{_step_script(final)}
}}
calls.open = {json.dumps(should_resolve)} && await resolveTarget();
process.env.PR_NUMBER = String(calls.number ?? "");
process.env.WAS_OPEN = String(calls.open);
item.state = {json.dumps(live_state)};
item.head.sha = {json.dumps(live_sha)};
await labelItem();
process.stdout.write(JSON.stringify(calls));
"""
    execution = subprocess.run(
        ["node", "--input-type=module"],
        input=program,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert execution.returncode == 0, execution.stderr
    output = json.loads(execution.stdout)
    event[f"steps.{resolve['id']}.outputs.result"] = json.dumps(output["open"])
    output["files"] = _matches_event(str(apply["if"]), event)
    return output


def test_issue_title_labeling_is_still_enabled() -> None:
    """Require real issue triggers and an unconditional title-labeling step."""
    workflow = _load_workflow("label.yml")
    # PyYAML's YAML 1.1 loader represents the unquoted on key as True.
    events = workflow.get("on", workflow.get(True))
    assert isinstance(events, dict)
    issue_events = events["issues"]
    assert isinstance(issue_events, dict)
    issue_types = issue_events["types"]
    assert isinstance(issue_types, list)
    assert {"opened", "edited"}.issubset(issue_types)
    resolve, apply, final = _workflow_steps("label.yml", "labeler")[-3:]
    assert resolve["id"] == "target"
    assert apply["name"] == "Apply labels"
    assert apply["with"] == {
        "pr-number": "${{ steps.target.outputs.number }}",
        "configuration-path": ".github/labeler.yml",
        "sync-labels": True,
    }
    assert "if" not in final
    assert final["env"] == {
        "PR_NUMBER": "${{ steps.target.outputs.number }}",
        "WAS_OPEN": "${{ steps.target.outputs.result }}",
    }


@pytest.mark.parametrize("payload_kind", ("issue", "closed-pr"))
@pytest.mark.parametrize(
    ("title", "expected_labels"),
    (
        (
            "DEPS CHORE FIX FEAT ENODE GRAPHQL PRICE SENSOR NUMBER BREAKING",
            [
                "dependencies",
                "chore",
                "fixed",
                "feature",
                "enode",
                "graphql",
                "prices",
                "sensor",
                "number",
                "breaking-change",
            ],
        ),
        ('fix: sensor with "quotes" and a newline\n', ["fixed", "sensor"]),
        ("fix: '; process.exit(1); //", ["fixed"]),
        ("Update documentation", []),
    ),
)
def test_title_script_invokes_label_api(
    payload_kind: str, title: str, expected_labels: list[str]
) -> None:
    """Check actual label API calls, including titles containing code-like text."""
    calls = _run_labeler(
        issue=payload_kind == "issue",
        title=title,
        initial_state="closed",
        live_state="closed",
    )
    assert calls["files"] is False
    assert calls["removed"] == []
    assert calls["comments"] == []
    if payload_kind == "issue":
        assert calls["pulls"] == []
    expected_calls = []
    if expected_labels:
        expected_calls.append(
            {
                "owner": "example",
                "repo": "integration",
                "issue_number": 357,
                "labels": expected_labels,
            }
        )
    assert calls["labels"] == expected_calls


@pytest.mark.parametrize(
    "override",
    (
        {"display_title": "Label PR 0"},
        {"display_title": "Label PR 357; exit 1"},
        {"head_repository": None},
        {"head_repository": {"id": 77}},
        {"head_branch": "other"},
        {"head_sha": "stale"},
    ),
)
def test_invalid_or_unrelated_run_cannot_label_a_pr(
    override: dict[str, object],
) -> None:
    """The untrusted run name must match the live repository, ref and SHA."""
    calls = _run_labeler(title="fix", run_override=override)
    assert calls["files"] is False
    assert calls["labels"] == []
    assert "number" not in calls


@pytest.mark.parametrize("live_state,live_sha", [("closed", "tested"), ("open", "new")])
def test_pr_changed_between_labelers_is_checked_again(
    live_state: str, live_sha: str
) -> None:
    """A later close or push must stop size labeling after file labeling."""
    calls = _run_labeler(live_state=live_state, live_sha=live_sha, previous=("size/m",))
    assert calls["files"] is True
    assert (
        calls["pulls"]
        == [{"owner": "example", "repo": "integration", "pull_number": 357}] * 2
    )
    assert calls["labels"] == []
    assert calls["removed"] == []


@pytest.mark.parametrize(
    ("changes", "size"),
    [
        (9, "xs"),
        (10, "s"),
        (49, "s"),
        (50, "m"),
        (199, "m"),
        (200, "l"),
        (499, "l"),
        (500, "xl"),
    ],
)
def test_size_labels_use_both_counts_and_keep_other_labels(
    changes: int, size: str
) -> None:
    """Use strict cutoffs, remove only stale sizes and retain title labels."""
    calls = _run_labeler(title="fix", changes=changes, previous=("size/m", "other"))
    assert calls["files"] is True
    assert calls["number"] == 357
    assert calls["labels"] == [
        {
            "owner": "example",
            "repo": "integration",
            "issue_number": 357,
            "labels": ["fixed", f"size/{size}"],
        }
    ]
    assert calls["removed"] == ([] if size == "m" else ["size/m"])
    assert calls["comments"] == ([357] if size == "xl" else [])


def test_xl_warning_is_not_repeated() -> None:
    """Repeated PR updates must not post duplicate size warnings."""
    calls = _run_labeler(changes=525, previous=("size/xl",))
    assert calls["comments"] == []


@pytest.mark.parametrize(
    "event_name,expected", [("issues", True), ("workflow_run", False)]
)
def test_pr_close_cannot_cancel_active_labeling(
    event_name: str, expected: bool
) -> None:
    """Serialize PR updates including closure and edits to closed PRs."""
    concurrency = _load_workflow("label.yml")["concurrency"]
    assert isinstance(concurrency, dict)
    condition = str(concurrency["cancel-in-progress"])
    expression = condition.removeprefix("${{").removesuffix("}}").strip()
    assert _matches_event(expression, {"github.event_name": event_name}) is expected


def test_ruff_cancels_superseded_commits_for_the_same_pr() -> None:
    """Keep all commits of one PR in the same cancelable concurrency group."""
    concurrency = _load_workflow("ruff.yml")["concurrency"]
    assert isinstance(concurrency, dict)
    assert concurrency["cancel-in-progress"] is True
    assert concurrency["group"] == "${{ github.workflow }}-${{ github.ref }}"


@pytest.mark.parametrize(
    ("checkout_outcome", "expected_retry"),
    (("success", False), ("failure", True), ("cancelled", False)),
)
def test_checkout_retries_failure_before_link_validation(
    checkout_outcome: str, expected_retry: bool
) -> None:
    """Retry checkout itself once and keep a repeated failure blocking."""
    steps = _workflow_steps("link-check.yml", "link-check")
    checkout = _named_step("link-check.yml", "link-check", "Checkout repository")
    retry = _named_step("link-check.yml", "link-check", "Retry repository checkout")
    lychee = _named_step("link-check.yml", "link-check", "Run Lychee")
    assert steps.index(checkout) + 1 == steps.index(retry)
    assert steps.index(retry) < steps.index(lychee)
    assert checkout["id"] == "checkout"
    assert checkout["continue-on-error"] is True
    assert retry.get("continue-on-error", False) is False
    assert checkout["uses"] == retry["uses"]
    assert str(checkout["uses"]).startswith("actions/checkout@")
    assert checkout["with"] == retry["with"] == {"persist-credentials": False}
    condition = retry["if"]
    assert isinstance(condition, str)
    assert (
        _matches_event(condition, {"steps.checkout.outcome": checkout_outcome})
        is expected_retry
    )


def test_ci_executes_workflow_regressions_with_node() -> None:
    """Run the full pytest suite with Node.js after lint when setup succeeds."""
    workflow = _load_workflow("ci.yaml")
    events = workflow.get("on", workflow.get(True))
    assert isinstance(events, dict)
    assert "pull_request" in events
    steps = _workflow_steps("ci.yaml", "run")
    node_step = _named_step(
        "ci.yaml", "run", "Set up Node.js for workflow script regression tests"
    )
    dependencies = _named_step("ci.yaml", "run", "Install dependencies with Poetry")
    pytest_step = _named_step("ci.yaml", "run", "Test with pytest")
    node_inputs = node_step["with"]
    assert isinstance(node_inputs, dict)
    assert node_inputs["node-version"] == "24"
    assert steps.index(node_step) < steps.index(pytest_step)
    assert steps.index(dependencies) < steps.index(pytest_step)
    environment_step = _named_step(
        "ci.yaml", "run", "Verify Home Assistant test environment"
    )
    lint_step = _named_step("ci.yaml", "run", "Lint with flake8")
    assert environment_step["id"] == "environment"
    assert steps.index(environment_step) < steps.index(pytest_step)
    assert steps.index(lint_step) < steps.index(pytest_step)
    assert node_step["if"] == "${{ !matrix.experimental }}"
    assert dependencies["if"] == "${{ !matrix.experimental }}"
    assert environment_step["if"] == "${{ !matrix.experimental }}"
    assert pytest_step["if"] == (
        "${{ !cancelled() && !matrix.experimental && steps.environment.outcome == 'success' }}"
    )
    assert pytest_step.get("continue-on-error", False) is False
    assert str(pytest_step["run"]).strip() == (
        "poetry run python -m pytest tests -ra --junitxml=pytest-results.xml"
    )


@pytest.mark.parametrize(
    ("link_url", "expected"),
    (
        ("https://www.paypal.me/royarx", True),
        ("https://www.paypal.me/royarx-typo", False),
        ("https://wwwXpaypalXme/royarx", False),
        ("https://example.com/https://www.paypal.me/royarx", False),
    ),
)
def test_paypal_exclusion_matches_only_the_intended_url(
    link_url: str, expected: bool
) -> None:
    """Keep malformed donation URLs visible to the documentation link gate."""
    exclusion_patterns = [
        line.strip()
        for line in (REPOSITORY_ROOT / ".lycheeignore")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert (
        any(re.search(pattern, link_url) for pattern in exclusion_patterns) is expected
    )
