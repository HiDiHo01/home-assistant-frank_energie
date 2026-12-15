"""Offline experimental Python smoke tests without Home Assistant imports."""

import json
import os
import sys
import unittest
from importlib.metadata import distribution, version
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_INTEGRATION_DIR = _ROOT / "custom_components" / "frank_energie"


class PythonSyntaxSmokeTests(unittest.TestCase):
    """Check the selected interpreter and syntax without third-party packages."""

    def test_interpreter(self) -> None:
        """Require the exact matrix interpreter, including prerelease serial."""
        info = sys.version_info
        actual = f"{info.major}.{info.minor}.{info.micro}"
        if info.releaselevel != "final":
            actual += f"-{info.releaselevel}.{info.serial}"
        expected = os.environ.get("EXPECTED_PYTHON_VERSION")
        self.assertIsNotNone(expected, "EXPECTED_PYTHON_VERSION must be set.")
        self.assertEqual(actual, expected)
        print(f"Python: {actual}")

    def test_integration_sources_compile(self) -> None:
        """Compile every integration module without importing Home Assistant."""
        source_files = sorted(_INTEGRATION_DIR.rglob("*.py"))
        self.assertTrue(source_files)
        for source_file in source_files:
            with self.subTest(source_file=source_file.relative_to(_ROOT)):
                compile(source_file.read_bytes(), str(source_file), "exec")


class PythonClientSmokeTests(unittest.TestCase):
    """Exercise the actual SDK and binary dependencies without network calls."""

    def test_client_release(self) -> None:
        """Use the exact declared client release or source revision."""
        from python_frank_energie import FrankEnergie

        manifest = json.loads(
            (_INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8")
        )
        requirements = [
            requirement
            for requirement in manifest["requirements"]
            if requirement.partition(" @ ")[0] == "python-frank-energie"
            or requirement.startswith("python-frank-energie==")
        ]
        self.assertEqual(len(requirements), 1)
        requirement = requirements[0]
        if "==" in requirement:
            self.assertEqual(
                version("python-frank-energie"), requirement.partition("==")[2]
            )
        else:
            requested_revision = requirement.rpartition("@")[2]
            installed_url = json.loads(
                distribution("python-frank-energie").read_text("direct_url.json")
                or "{}"
            )
            self.assertEqual(
                installed_url.get("vcs_info", {}).get("commit_id"), requested_revision
            )
        self.assertTrue(callable(FrankEnergie))
        print(f"python-frank-energie: {version('python-frank-energie')}")

    def test_upstream_models_parse_offline(self) -> None:
        """Exercise actual client models without contacting Frank Energie."""
        from python_frank_energie import ContractPriceResolutionState, PriceData

        resolution = ContractPriceResolutionState.from_dict(
            {
                "activeOption": "PT15M",
                "availableOptions": ["PT15M", "PT60M"],
                "isChangeRequestPossible": True,
            }
        )
        self.assertEqual(resolution.active_option, "PT15M")
        self.assertEqual(resolution.available_options, ["PT15M", "PT60M"])
        self.assertTrue(resolution.is_change_request_possible)

        electricity = PriceData(prices=[], energy_type="electricity")
        self.assertEqual(electricity.price_data, [])

    def test_pydantic_runtime(self) -> None:
        """Confirm the client's Pydantic dependency can validate data."""
        from pydantic import BaseModel, ConfigDict

        class PriceContract(BaseModel):
            """Represent an isolated strict parser sanity check."""

            model_config = ConfigDict(strict=True, extra="forbid")
            total: float

        parsed = PriceContract.model_validate({"total": 0.25})
        self.assertEqual(parsed.model_dump(mode="json"), {"total": 0.25})


if __name__ == "__main__":
    unittest.main()
