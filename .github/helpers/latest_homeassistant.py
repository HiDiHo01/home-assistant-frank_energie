"""Resolve and recheck official stable and beta Home Assistant releases."""

import argparse
import json
import re
import sys


_RELEASE = r"\d{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9]\d*)"


def beta_channel_version(payload: object) -> str:
    """Return a canonical stable or beta release from channel metadata."""
    channel = payload.get("homeassistant") if isinstance(payload, dict) else None
    version = channel.get("default") if isinstance(channel, dict) else None
    if not isinstance(version, str) or not re.fullmatch(
        _RELEASE + r"(?:b(?:0|[1-9]\d*))?", version, flags=re.ASCII
    ):
        raise ValueError("Invalid Home Assistant beta channel version.")
    return version


def stable_release_version(payload: object) -> str:
    """Reject missing, draft, prerelease, or noncanonical release metadata."""
    if (
        not isinstance(payload, dict)
        or payload.get("draft") is not False
        or payload.get("prerelease") is not False
    ):
        raise ValueError("Expected a published stable Home Assistant release.")
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(_RELEASE, tag, flags=re.ASCII):
        raise ValueError("Invalid stable Home Assistant release tag.")
    return tag


def anyio_constraint(constraints: str) -> str:
    """Return the single exact stable AnyIO pin from Core's constraints."""
    candidates = [
        line.strip()
        for line in constraints.splitlines()
        if re.match(r"anyio(?:[ \t<>=!~;\[]|$)", line.strip(), re.IGNORECASE)
    ]
    if len(candidates) != 1 or not re.fullmatch(
        r"anyio==[0-9]+\.[0-9]+\.[0-9]+", candidates[0]
    ):
        raise ValueError("Expected exactly one stable AnyIO pin in Core constraints.")
    return candidates[0]


def main() -> None:
    """Read official release metadata or package constraints from stdin."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--expected", help="Release already tested")
    mode.add_argument("--anyio-pin", action="store_true", help="Extract Core AnyIO pin")
    parser.add_argument(
        "--beta", action="store_true", help="Read beta channel metadata"
    )
    args = parser.parse_args()
    try:
        if args.anyio_pin:
            print(anyio_constraint(sys.stdin.read()))
            return
        parse = beta_channel_version if args.beta else stable_release_version
        version = parse(json.load(sys.stdin))
    except ValueError as error:
        parser.error(str(error))
    if args.expected is not None and version != args.expected:
        parser.error(
            f"Home Assistant release changed from {args.expected} to {version}; rerun CI."
        )
    print(version)


if __name__ == "__main__":
    main()
