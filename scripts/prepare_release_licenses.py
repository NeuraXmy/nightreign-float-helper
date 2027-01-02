"""Bundle license texts and pinned source locations without creating source archives."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tomllib
from importlib.metadata import distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPENDENCIES = {
    "pykakasi": "pykakasi-COPYING.txt",
    "pypinyin": "pypinyin-LICENSE.txt",
    "pyqt6": "PyQt6-LICENSE.txt",
    "pyqt6-fluent-widgets": "PyQt6-Fluent-Widgets-LICENSE.txt",
}
LEGAL_FILES = (
    "AGPL-3.0.txt",
    *DEPENDENCIES.values(),
    "comtypes-LICENSE.txt",
    "pykakasi-AUTHORS.txt",
    "MaaWin32Screencap-LICENSE.txt",
    "THIRD-PARTY-NOTICES.md",
    "source-origins.json",
)
MIT_FILES = ("SteamP2PInfo-LICENSE.txt", "Steamworks.NET-LICENSE.txt", "TraceEvent-LICENSE.txt")


def locked_dependencies(root: Path) -> dict[str, dict]:
    packages = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))["package"]
    result = {}
    for name in DEPENDENCIES:
        matches = [package for package in packages if package["name"] == name]
        if len(matches) != 1 or "sdist" not in matches[0]:
            raise ValueError(f"Expected one locked source distribution for {name}")
        result[name] = matches[0]
    return result


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root).decode("utf-8").strip()


def check_tree(root: Path) -> None:
    if git(root, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Release builds require a clean Git worktree; commit source changes first")


def release_label(root: Path) -> str:
    if os.environ.get("GITHUB_REF_TYPE") == "tag":
        return os.environ["GITHUB_REF_NAME"]
    revision = git(root, "rev-parse", "--short=7", "HEAD")
    return f"manual-dev-{revision}-{os.environ.get('GITHUB_RUN_NUMBER', 'local')}"


def source_notice(root: Path) -> str:
    legal = root / "src/nightreign_overlay/resources/licenses"
    project = source_manifest(root)["project"]
    return (legal / "SOURCE.md").read_text(
        encoding="utf-8"
    ) + f"\n## This build / 本次构建\n\n[{project['commit']}]({project['url']})\n"


def source_manifest(root: Path) -> dict:
    revision = git(root, "rev-parse", "HEAD")
    repository = os.environ.get("GITHUB_REPOSITORY", "NeuraXmy/nightreign-overlay-helper")
    packages = locked_dependencies(root)
    supplements = json.loads(
        (root / "src/nightreign_overlay/resources/licenses/source-origins.json").read_bytes()
    )
    for name, record in supplements.items():
        if record["version"] != packages[name]["version"]:
            raise ValueError(f"Upstream resource source version does not match uv.lock: {name}")
    dependencies = {}
    for name, package in packages.items():
        source = package["sdist"]
        if not source["hash"].startswith("sha256:"):
            raise ValueError("Expected SHA-256")
        dependencies[name] = dict(version=package["version"], url=source["url"], sha256=source["hash"][7:])
    return dict(
        project=dict(commit=revision, url=f"https://github.com/{repository}/tree/{revision}"),
        dependencies=dependencies,
        supplements=supplements,
    )


def prepare(root: Path, bundle: Path) -> None:
    check_tree(root)
    packages = locked_dependencies(root)
    legal = root / "src/nightreign_overlay/resources/licenses"
    for name, filename in DEPENDENCIES.items():
        installed = distribution(name)
        if installed.version != packages[name]["version"]:
            raise ValueError(f"Installed {name} does not match uv.lock")
        license_name = {"pykakasi": "COPYING", "pypinyin": "LICENSE.txt"}.get(name, "LICENSE")
        license_file = next(entry for entry in installed.files or () if entry.name == license_name)
        actual = installed.locate_file(license_file).read_text(encoding="utf-8").split()
        if actual != (legal / filename).read_text(encoding="utf-8").split():
            raise ValueError(f"Review and update the bundled license for {name}")
    if (legal / "AGPL-3.0.txt").read_bytes() != (root / "LICENSE").read_bytes():
        raise ValueError("Bundled AGPL text differs from project LICENSE")
    if (legal / "SteamP2PInfo-LICENSE.txt").read_bytes() != (
        root / "native/licenses/SteamP2PInfo-LICENSE.txt"
    ).read_bytes():
        raise ValueError("Offline SteamP2PInfo license differs from native license")

    (bundle / "licenses").mkdir(parents=True, exist_ok=True)
    for filename in LEGAL_FILES:
        shutil.copyfile(legal / filename, bundle / "licenses" / filename)
    (bundle / "SOURCE.md").write_text(source_notice(root), encoding="utf-8")
    shutil.copyfile(root / "LICENSE", bundle / "LICENSE")
    third_party = bundle / "third-party"
    third_party.mkdir(exist_ok=True)
    shutil.copyfile(root / "native/THIRD-PARTY-NOTICES.txt", third_party / "THIRD-PARTY-NOTICES.txt")
    shutil.copytree(root / "native/licenses", third_party / "licenses", dirs_exist_ok=True)

    (bundle / "licenses/source-manifest.json").write_text(
        json.dumps(source_manifest(root), indent=2) + "\n", encoding="utf-8"
    )
    check_tree(root)
    check_bundle(root, bundle)


def check_bundle(root: Path, bundle: Path) -> None:
    legal = root / "src/nightreign_overlay/resources/licenses"
    required = {
        **{f"licenses/{name}": legal / name for name in LEGAL_FILES},
        **{f"third-party/licenses/{name}": root / "native/licenses" / name for name in MIT_FILES},
        "third-party/THIRD-PARTY-NOTICES.txt": root / "native/THIRD-PARTY-NOTICES.txt",
        "LICENSE": root / "LICENSE",
    }
    for relative, original in required.items():
        if (bundle / relative).read_bytes() != original.read_bytes():
            raise ValueError(f"Missing or incorrect release license/notice: {relative}")
    if (bundle / "source").exists():
        raise ValueError("Runtime bundle must not contain source archives")
    if (bundle / "SOURCE.md").read_text(encoding="utf-8") != source_notice(root):
        raise ValueError("Runtime source download notice does not match this build")
    if json.loads((bundle / "licenses/source-manifest.json").read_bytes()) != source_manifest(root):
        raise ValueError("Runtime source manifest does not match pinned source locations")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Verify an existing bundle without networking")
    mode.add_argument("--check-tree", action="store_true", help="Reject uncommitted release source")
    parser.add_argument("--bundle", type=Path, default=ROOT / "dist/nightreign-overlay-helper")
    args = parser.parse_args()
    if args.check_tree:
        check_tree(ROOT)
    elif args.check:
        check_bundle(ROOT, args.bundle)
    else:
        prepare(ROOT, args.bundle)


if __name__ == "__main__":
    main()
