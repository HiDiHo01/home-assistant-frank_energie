"""Verify pip rejects insecure documentation locks using an offline wheelhouse."""

import re
import subprocess
import sys
import tempfile
from pathlib import Path


def _pip(*args: str) -> subprocess.CompletedProcess[str]:
    """Run pip with bounded execution and capture its diagnostics."""
    return subprocess.run(
        [sys.executable, "-m", "pip", "--isolated", *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _require_success(result: subprocess.CompletedProcess[str]) -> None:
    """Raise with actionable output if a positive pip check failed."""
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)


def _require_rejection(lock: Path, wheelhouse: Path, expected_message: str) -> None:
    """Require an offline resolver failure for the intended security reason."""
    result = _pip(
        "install",
        "--dry-run",
        "--ignore-installed",
        "--no-index",
        "--find-links",
        str(wheelhouse),
        "--only-binary",
        ":all:",
        "--require-hashes",
        "-r",
        str(lock),
    )
    if result.returncode == 0 or expected_message not in result.stderr.lower():
        raise RuntimeError(
            f"Expected pip rejection ({expected_message}): "
            f"{result.stdout}{result.stderr}"
        )


def main() -> None:
    """Download verified wheels and exercise three invalid temporary locks."""
    source = Path("requirements-docs.txt")
    lines = source.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
    requirements = [
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    ]
    # Jinja2 is a required transitive dependency of Zensical, unlike the root.
    target = next(line for line in requirements if line.startswith("jinja2=="))
    without_hash = re.sub(r"\s+--hash=sha256:[0-9a-f]{64}", "", target)
    wrong_hash = re.sub(r"(?<=--hash=sha256:)[0-9a-f]{64}", "0" * 64, target)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        wheels = root / "wheels"
        wheels.mkdir()
        _require_success(
            _pip(
                "download",
                "--only-binary",
                ":all:",
                "--require-hashes",
                "-r",
                str(source),
                "--dest",
                str(wheels),
            )
        )
        variants = (
            (without_hash, "hashes are required"),
            (wrong_hash, "do not match the hashes"),
            ("", "versions pinned with =="),
        )
        for replacement, message in variants:
            candidate = root / "requirements.txt"
            candidate.write_text(
                "\n".join(
                    replacement if line == target else line for line in requirements
                )
                + "\n",
                encoding="utf-8",
            )
            _require_rejection(candidate, wheels, message)
            print(f"Verified pip rejects invalid lock: {message}")


if __name__ == "__main__":
    main()
