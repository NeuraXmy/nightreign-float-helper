"""Build optional direct upgrade ZIPs from verified release artifacts (standard library only)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen

APP = "nightreign-overlay-helper"
MANIFEST = "runtime-files.json"
REPORT = "patch-report.json"
FIRST_INVENTORY = (1, 1, 3)


def _version(tag: str):
    if re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", tag):
        return tuple(map(int, tag.removeprefix("v").split(".")))
    return ()


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _releases(repo: str) -> list[dict]:
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
        raise ValueError("Expected a GitHub owner/repository")
    releases = []
    page = 1
    while True:
        request = Request(
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}",
            headers={"Accept": "application/vnd.github+json", "User-Agent": APP},
        )
        if token := os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        with urlopen(request, timeout=45) as response:
            batch = json.load(response)
        if not isinstance(batch, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("tag_name"), str)
            or not isinstance(item.get("draft"), bool)
            or not isinstance(item.get("prerelease"), bool)
            for item in batch
        ):
            raise ValueError("Invalid GitHub release list")
        releases.extend(batch)
        if len(batch) < 100:
            return releases
        page += 1


def _inventory(repo: str, release: dict) -> dict:
    base = release["tag_name"]
    filename = f"{APP}-{base}-windows-x64.zip"
    assets = [a for a in release["assets"] if a["name"] == filename]
    if len(assets) != 1:
        raise ValueError(f"Expected exactly one {filename}")
    asset = assets[0]
    if not re.fullmatch("sha256:[0-9a-f]{64}", asset.get("digest") or ""):
        raise ValueError(f"Missing GitHub SHA-256 for {filename}")
    # Published runtime ZIPs are public. Never send API credentials to download redirects.
    request = Request(
        f"https://github.com/{repo}/releases/download/{base}/{filename}", headers={"User-Agent": APP}
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / filename
        with urlopen(request, timeout=120) as response, path.open("xb") as output:
            if not response.url.startswith("https://"):
                raise ValueError("Insecure release download redirect")
            shutil.copyfileobj(response, output, 1024**2)
        if path.stat().st_size != asset["size"] or asset["digest"] != "sha256:" + _digest(path):
            raise ValueError(f"Size or SHA-256 mismatch for {filename}")
        with zipfile.ZipFile(path) as archive:
            raw = archive.read(f"{APP}/{MANIFEST}")
            members = archive.namelist()
        index = json.loads(raw)
        files = index["files"]
        if (
            index["tag"] != base
            or not isinstance(files, dict)
            or f"{APP}.exe" not in files
            or sorted(members) != sorted(f"{APP}/{name}" for name in [*files, MANIFEST])
            or not all(
                isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) for value in files.values()
            )
        ):
            raise ValueError(f"Invalid runtime inventory for {base}")
        index["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        return index


def previous(repo: str, tag: str) -> list[dict]:
    """A missing inventory is expected only for releases before v1.1.3."""
    candidates = [
        r
        for r in _releases(repo)
        if not r["draft"] and not r["prerelease"] and () < _version(r["tag_name"]) < _version(tag)
    ]
    bases = []
    for release in sorted(candidates, key=lambda r: _version(r["tag_name"]), reverse=True)[:3]:
        base = release["tag_name"]
        if _version(base) < FIRST_INVENTORY:
            print(f"{base}: predates runtime inventories")
            continue
        print(f"Reading verified baseline {base}", flush=True)
        try:
            bases.append(_inventory(repo, release))
        except Exception as exc:
            raise RuntimeError(f"Cannot load baseline {base}: {exc}") from exc
    if not bases:
        print("No eligible earlier stable release with a runtime inventory")
    return bases


def build(runtime: Path, tag: str, bases: list[dict], output: Path) -> dict[str, int]:
    output.mkdir()
    sizes = {}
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
            sizes[before] = size
            if size >= full_size * 0.7:
                print(f"{before}: skipped {size} bytes (at least 70% of full ZIP)")
                path.unlink()
                continue
            print(f"{path.name}: {len(changed)} changed files, {size} bytes")

    return sizes


def verify(runtime: Path, tag: str, output: Path, repo: str) -> None:
    """Check the exact attachment set again immediately before upload, without network access."""
    report = json.loads((output / REPORT).read_bytes())
    if (report["repo"], report["tag"], report["runtime"]) != (repo, tag, _digest(runtime)):
        raise ValueError("Patch report does not match this release")
    expected = {}
    for base, size in report["sizes"].items():
        if not FIRST_INVENTORY <= _version(base) < _version(tag) or size <= 0:
            raise ValueError(f"Invalid patch report entry: {base}")
        if size < runtime.stat().st_size * 0.7:
            expected[f"patch-{base}-to-{tag}.zip"] = size
    actual = {p.name: p.stat().st_size for p in output.iterdir() if p.name != REPORT}
    if actual != expected or report["patches"] != {name: _digest(output / name) for name in expected}:
        raise ValueError(f"Patch set, size or checksum mismatch. Expected {expected}, found {actual}")
    print(f"Verified {runtime.name}: {len(expected)} patch(es) from {len(report['sizes'])} baseline(s)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("tag")
    parser.add_argument("output", type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--verify", action="store_true", help="Recheck the completed build before upload")
    args = parser.parse_args()
    if not re.fullmatch(r"v?\d+\.\d+\.\d+([.-]?(?:dev|alpha|beta|preview|pre|rc|a|b)[.-]?\d+)?", args.tag):
        parser.error("Expected a stable version or a recognized prerelease tag")
    runtime = args.directory / f"{APP}-{args.tag}-windows-x64.zip"
    if not args.verify:
        if args.output.exists():
            parser.error("Use a new output directory for each patch build")
        if _version(args.tag):
            bases = previous(args.repo, args.tag)
        else:
            print("Prerelease: full ZIP only")
            bases = []
        sizes = build(runtime, args.tag, bases, args.output)
        if set(sizes) != {base["tag"] for base in bases}:
            raise ValueError("Missing build result for one or more baselines")
        report = dict(
            repo=args.repo,
            tag=args.tag,
            runtime=_digest(runtime),
            sizes=sizes,
            patches={p.name: _digest(p) for p in args.output.glob("patch-*.zip")},
        )
        (args.output / REPORT).write_text(json.dumps(report, indent=2), encoding="utf-8")
    verify(runtime, args.tag, args.output, args.repo)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"Release attachment check failed: {exc}") from exc
