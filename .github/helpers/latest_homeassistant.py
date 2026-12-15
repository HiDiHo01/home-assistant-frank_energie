"""Resolve and recheck the official latest stable Home Assistant release."""

import argparse
import json
import re
import sys


def stable_release_version(payload: object) -> str:
    """Reject missing, draft, prerelease, or noncanonical release metadata."""
    if (
        not isinstance(payload, dict)
        or payload.get("draft") is not False
        or payload.get("prerelease") is not False
    ):
        raise ValueError("Expected a published stable Home Assistant release.")
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(
        r"[0-9]{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9][0-9]*)", tag
    ):
        raise ValueError("Invalid stable Home Assistant release tag.")
    return tag


def main() -> None:
    """Read GitHub release JSON from stdin and optionally check freshness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected", help="Stable release already tested")
    args = parser.parse_args()
    try:
        version = stable_release_version(json.load(sys.stdin))
    except ValueError as error:
        parser.error(str(error))
    if args.expected is not None and version != args.expected:
        parser.error(
            f"Stable release changed from {args.expected} to {version}; rerun CI."
        )
    print(version)


if __name__ == "__main__":
    main()
