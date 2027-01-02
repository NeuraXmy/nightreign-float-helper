"""Reject extracted, missing or mismatched ZIPs before creating a GitHub Release."""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path


def validate_assets(directory: Path, tag: str) -> None:
    expected = {
        f"nightreign-overlay-helper-{tag}-windows-x64.zip",
    }
    actual = {path.name for path in directory.iterdir()}
    if actual != expected:
        raise ValueError(f"Expected release ZIPs {sorted(expected)}, got {sorted(actual)}")

    runtime_path = directory / f"nightreign-overlay-helper-{tag}-windows-x64.zip"
    with zipfile.ZipFile(runtime_path) as runtime:
        prefix = "nightreign-overlay-helper/"
        inventory = json.loads(runtime.read(prefix + "runtime-files.json"))
        if inventory["tag"] != tag or sorted(runtime.namelist()) != sorted(
            prefix + n for n in [*inventory["files"], "runtime-files.json"]
        ):
            raise ValueError("Unexpected runtime inventory")
        for name in (
            "nightreign-overlay-helper.exe",
            "bin/NightreignP2PHelper.exe",
            "LICENSE",
            "SOURCE.md",
            "licenses/source-manifest.json",
        ):
            if not runtime.getinfo(prefix + name).file_size:
                raise ValueError(f"Empty runtime file: {name}")
        for name, expected_hash in inventory["files"].items():
            with runtime.open(prefix + name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected_hash:
                    raise ValueError(f"Runtime SHA-256 mismatch: {name}")
    print(f"Verified runtime ZIP for {tag}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("tag")
    args = parser.parse_args()
    validate_assets(args.directory, args.tag)


if __name__ == "__main__":
    main()
