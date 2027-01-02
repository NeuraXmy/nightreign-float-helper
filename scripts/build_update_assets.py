"""Build optional direct upgrade ZIPs from verified release artifacts (standard library only)."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

APP = "nightreign-overlay-helper"
MANIFEST = "runtime-files.json"


def _version(tag: str):
    if re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", tag):
        return tuple(map(int, tag.removeprefix("v").split(".")))
    return ()


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def previous(repo: str, tag: str) -> list[dict]:
    """Read embedded inventories from the last three verified runtime ZIPs."""
    releases = json.loads(
        subprocess.check_output(["gh", "api", f"repos/{repo}/releases?per_page=100"], timeout=45)
    )
    candidates = [
        r
        for r in releases
        if not r["draft"] and not r["prerelease"] and () < _version(r["tag_name"]) < _version(tag)
    ]
    bases = []
    for release in sorted(candidates, key=lambda r: _version(r["tag_name"]), reverse=True)[:3]:
        base = release["tag_name"]
        filename = f"{APP}-{base}-windows-x64.zip"
        asset = next((a for a in release["assets"] if a["name"] == filename), None)
        if not asset:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            try:
                subprocess.run(
                    ["gh", "release", "download", base, "--repo", repo, "--pattern", filename, "--dir", tmp],
                    check=True,
                    timeout=120,
                )
                path = Path(tmp) / filename
                if asset.get("digest") != "sha256:" + _digest(path):
                    raise ValueError("Inventory digest mismatch")
                with zipfile.ZipFile(path) as archive:
                    raw = archive.read(f"{APP}/{MANIFEST}")
                index = json.loads(raw)
                index["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
                if index["tag"] != base or not isinstance(index["files"], dict):
                    raise ValueError("Wrong base inventory")
                bases.append(index)
            except (OSError, zipfile.BadZipFile, ValueError, KeyError, subprocess.SubprocessError) as exc:
                print(f"Skipping {base}: {exc}")
    return bases


def build(runtime: Path, tag: str, bases: list[dict], output: Path) -> None:
    output.mkdir()
    full_size = runtime.stat().st_size
    with zipfile.ZipFile(runtime) as archive:
        raw = archive.read(f"{APP}/{MANIFEST}")
        current = json.loads(raw)
        files = current["files"]
        if current["tag"] != tag or sorted(archive.namelist()) != sorted(
            f"{APP}/{name}" for name in [*files, MANIFEST]
        ):
            raise ValueError("Runtime inventory does not match release")
        for name, expected in files.items():
            with archive.open(f"{APP}/{name}") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Invalid runtime file: {name}")
        for base in bases:
            before = base["tag"]
            if not () < _version(before) < _version(tag):
                raise ValueError("Invalid base version")
            changed = [n for n, h in files.items() if base["files"].get(n) != h]
            path = output / f"patch-{before}-to-{tag}.zip"
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as patch:
                patch.comment = base["manifest_sha256"].encode("ascii")
                for name in [MANIFEST, *changed]:
                    member = f"{APP}/{name}"
                    patch.writestr(member, archive.read(member))
            size = path.stat().st_size
            if size >= full_size * 0.7:
                path.unlink()
                continue
            print(f"{path.name}: {len(changed)} changed files, {size} bytes")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("tag")
    parser.add_argument("output", type=Path)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args()
    try:
        bases = previous(args.repo, args.tag) if _version(args.tag) else []
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"Previous releases unavailable, publishing full update: {exc}")
        bases = []
    build(args.directory / f"{APP}-{args.tag}-windows-x64.zip", args.tag, bases, args.output)


if __name__ == "__main__":
    main()
