"""Verify active workflow configuration matches the repository and its events."""

import fnmatch
import json
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"


def _read_configuration(relative_path: str) -> dict[object, object]:
    """Read a YAML configuration as a validated mapping."""
    contents = (REPOSITORY_ROOT / relative_path).read_text(encoding="utf-8")
    configuration = yaml.safe_load(contents)
    assert isinstance(configuration, dict)
    return configuration


def _changed_file_patterns(label_name: str) -> list[str]:
    """Extract the file patterns used by a label's changed-file matcher."""
    rules = _read_configuration(".github/labeler.yml")[label_name]
    assert isinstance(rules, list)
    assert rules
    patterns: list[str] = []
    for rule in rules:
        assert isinstance(rule, dict)
        changed_files = rule["changed-files"]
        assert isinstance(changed_files, list)
        for matcher in changed_files:
            assert isinstance(matcher, dict)
            file_globs = matcher["any-glob-to-any-file"]
            assert isinstance(file_globs, list)
            assert all(isinstance(pattern, str) for pattern in file_globs)
            patterns.extend(file_globs)
    return patterns


def test_labeler_rules_use_recognized_matchers() -> None:
    """Prevent a label rule from being silently ignored by actions/labeler."""
    configuration = _read_configuration(".github/labeler.yml")
    allowed_keys = {"changed-files", "head-branch", "base-branch", "any", "all"}
    for label_name, rules in configuration.items():
        if label_name in {"changed-files-labels-limit", "max-files-changed"}:
            continue
        assert isinstance(rules, list), label_name
        assert rules, label_name
        for rule in rules:
            assert isinstance(rule, dict), label_name
            assert rule, label_name
            assert rule.keys() <= allowed_keys, (label_name, rule)


@pytest.mark.parametrize(
    ("label_name", "changed_path", "expected"),
    (
        ("translation", "custom_components/frank_energie/strings.json", True),
        ("translation", "custom_components/frank_energie/translations/nl.json", True),
        ("diagnostics", "custom_components/frank_energie/diagnostics.py", True),
        ("tests", "tests/test_config_flow.py", True),
        ("tests", "custom_components/frank_energie/sensor.py", False),
        (
            "blueprint",
            "config/blueprints/automation/Frank_Energie/color_from_sensor.yaml",
            True,
        ),
        ("blueprint", "docs/examples.md", False),
        ("dependencies", "pyproject.toml", True),
        ("dependencies", "poetry.lock", True),
    ),
)
def test_label_patterns_match_real_repository_paths(
    label_name: str, changed_path: str, expected: bool
) -> None:
    """Cover root tests, blueprint locations, translations, and Python dependencies."""
    patterns = _changed_file_patterns(label_name)
    assert (
        any(fnmatch.fnmatchcase(changed_path, pattern) for pattern in patterns)
        is expected
    )


def test_dependabot_references_only_defined_registries_and_existing_projects() -> None:
    """Reject undefined registry names and npm updates without a Node project."""
    configuration = _read_configuration(".github/dependabot.yml")
    registry_definitions = configuration.get("registries", {})
    assert isinstance(registry_definitions, dict)
    updates = configuration["updates"]
    assert isinstance(updates, list)
    for update in updates:
        assert isinstance(update, dict)
        registry_names = update.get("registries", [])
        if registry_names != "*":
            assert isinstance(registry_names, list)
            assert set(registry_names) <= registry_definitions.keys()
        if update["package-ecosystem"] == "npm":
            directory = str(update["directory"]).lstrip("/")
            assert (REPOSITORY_ROOT / directory / "package.json").is_file()


def test_pages_deployment_builds_jekyll_and_zensical_together() -> None:
    """Require one Pages deployment to publish the Jekyll site and Zensical docs."""
    deployment_workflows: list[str] = []
    for workflow_path in WORKFLOWS.iterdir():
        if workflow_path.suffix not in {".yml", ".yaml"}:
            continue
        configuration = _read_configuration(
            str(workflow_path.relative_to(REPOSITORY_ROOT))
        )
        jobs = configuration["jobs"]
        assert isinstance(jobs, dict)
        for job_name, job in jobs.items():
            assert isinstance(job, dict)
            steps = job.get("steps", [])
            assert isinstance(steps, list)
            if any(
                str(step.get("uses", "")).startswith("actions/deploy-pages@")
                for step in steps
            ):
                deployment_workflows.append(workflow_path.name)
                build_job = jobs.get("build")
                assert isinstance(build_job, dict)
                build_steps = build_job.get("steps", [])
                assert isinstance(build_steps, list)
                assert any(
                    str(step.get("uses", "")).startswith("actions/jekyll-build-pages@")
                    for step in build_steps
                )
                assert any(
                    "zensical build --clean" in str(step.get("run", ""))
                    for step in build_steps
                )
                assert any(
                    'chown -R "$(id -u):$(id -g)" _site' in str(step.get("run", ""))
                    for step in build_steps
                )
                assert any(
                    "cp -a site/. _site/docs/" in str(step.get("run", ""))
                    for step in build_steps
                )
                assert any(
                    str(step.get("uses", "")).startswith(
                        "actions/upload-pages-artifact@"
                    )
                    for step in build_steps
                )
                assert job_name == "deploy"
                assert job.get("if") == (
                    "github.ref == 'refs/heads/main' && "
                    "github.event_name != 'pull_request'"
                )
    assert deployment_workflows == ["jekyll-gh-pages.yml"]
    for required_path in (
        "_config.yml",
        "mkdocs.yml",
        "requirements-docs.txt",
        "docs/index.md",
    ):
        assert (REPOSITORY_ROOT / required_path).is_file(), required_path
    jekyll_configuration = _read_configuration("_config.yml")
    excluded_paths = jekyll_configuration.get("exclude", [])
    assert isinstance(excluded_paths, list)
    assert "docs" in excluded_paths


@pytest.mark.parametrize(
    ("actor_type", "association", "comment_body", "expected"),
    (
        ("User", "OWNER", "@claude review this change", True),
        ("User", "MEMBER", "@claude review this change", True),
        ("User", "COLLABORATOR", "@claude review this change", True),
        ("User", "CONTRIBUTOR", "@claude review this change", False),
        ("User", "FIRST_TIME_CONTRIBUTOR", "@claude review this change", False),
        ("User", "NONE", "@claude review this change", False),
        ("Bot", "OWNER", "@claude review this change", False),
        ("Bot", "COLLABORATOR", "@claude review this change", False),
        ("User", "OWNER", "Thanks for the update", False),
        ("User", "MEMBER", "No command in this comment", False),
    ),
)
def test_claude_job_requires_an_authorized_command(
    actor_type: str, association: str, comment_body: str, expected: bool
) -> None:
    """Exercise the job guard before any runner step can be scheduled."""
    configuration = _read_configuration(".github/workflows/claude.yml")
    jobs = configuration["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["run-claude"]
    assert isinstance(job, dict)
    condition = job["if"]
    assert isinstance(condition, str)
    event = {
        "comment": {
            "user": {"type": actor_type},
            "author_association": association,
            "body": comment_body,
        }
    }
    # The guard uses JS-compatible boolean comparisons and string contains only.
    program = f"""
const github = {{ event: {json.dumps(event)} }};
function contains(value, fragment) {{
  return String(value).toLowerCase().includes(String(fragment).toLowerCase());
}}
process.stdout.write(JSON.stringify(Boolean({condition})));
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
    assert json.loads(result.stdout) is expected


def _assert_docs_install_command(command: str) -> None:
    """Require the actual pip installation to use the verified binary lock."""
    args = shlex.split(command)
    assert args[:4] == ["python", "-m", "pip", "install"]
    assert "--require-hashes" in args
    assert "--no-deps" not in args
    assert args[args.index("--only-binary") + 1] == ":all:"
    assert args[args.index("-r") + 1] == "requirements-docs.txt"


def _assert_docs_lock(contents: str) -> dict[str, Requirement]:
    """Validate logical requirements and their SHA-256 allowlists."""
    requirements: dict[str, Requirement] = {}
    for raw_line in contents.replace("\\\n", " ").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        requirement_text, *hashes = re.split(r"\s+(?=--hash=)", line)
        requirement = Requirement(requirement_text)
        specifiers = list(requirement.specifier)
        assert len(specifiers) == 1, line
        assert specifiers[0].operator == "==", line
        assert "*" not in specifiers[0].version, line
        assert not requirement.url, line
        assert hashes, line
        assert all(
            re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", item) for item in hashes
        ), line
        name = canonicalize_name(requirement.name)
        assert name not in requirements, line
        requirements[name] = requirement
    assert requirements
    return requirements


def test_pages_install_uses_hash_locked_binary_requirements() -> None:
    """Reject changes that remove hash verification or bypass dependency checks."""
    configuration = _read_configuration(".github/workflows/jekyll-gh-pages.yml")
    steps = configuration["jobs"]["build"]["steps"]
    commands = [
        step["run"]
        for step in steps
        if step.get("name") == "Install documentation dependencies"
    ]
    assert len(commands) == 1
    _assert_docs_install_command(commands[0])


@pytest.mark.parametrize(
    "missing_argument",
    ("--require-hashes", "--only-binary :all:", "-r requirements-docs.txt"),
)
def test_pages_install_rejects_missing_lock_options(missing_argument: str) -> None:
    """Exercise removal of each mandatory installation option."""
    command = (
        "python -m pip install --require-hashes --only-binary :all: "
        "-r requirements-docs.txt"
    )
    with pytest.raises((AssertionError, ValueError)):
        _assert_docs_install_command(command.replace(missing_argument, ""))


def test_documentation_lock_contains_hashed_exact_pins() -> None:
    """Validate the committed lock and match every declared direct dependency."""
    contents = (REPOSITORY_ROOT / "requirements-docs.txt").read_text(encoding="utf-8")
    requirements = _assert_docs_lock(contents)
    for line in (
        (REPOSITORY_ROOT / "requirements-docs.in")
        .read_text(encoding="utf-8")
        .splitlines()
    ):
        source = line.split("#", 1)[0].strip()
        if source:
            direct = Requirement(source)
            assert requirements[canonicalize_name(direct.name)].specifier == (
                direct.specifier
            )


@pytest.mark.parametrize(
    "invalid_requirement",
    (
        "example==1.0",
        "example>=1.0 --hash=sha256:" + "a" * 64,
        "example==1.* --hash=sha256:" + "a" * 64,
        "example==1.0 --hash=sha256:invalid",
    ),
)
def test_documentation_lock_rejects_insecure_requirements(
    invalid_requirement: str,
) -> None:
    """Reject missing hashes, invalid digests and non-exact version pins."""
    with pytest.raises(AssertionError):
        _assert_docs_lock(invalid_requirement)


def test_documentation_lock_accepts_continuations_and_markers() -> None:
    """Parse generated multi-line requirements and environment markers."""
    contents = (
        'example==1.0 ; python_version >= "3.14" \\\n'
        "    --hash=sha256:" + "a" * 64 + " \\\n"
        "    --hash=sha256:" + "b" * 64 + "\n"
        "    # via example-input\n"
    )
    assert set(_assert_docs_lock(contents)) == {"example"}
