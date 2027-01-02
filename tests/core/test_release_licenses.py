"""Release validation must reject missing legal materials and mismatched source."""

import hashlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from scripts import prepare_release_licenses as release


@pytest.fixture
def release_checkout(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    for name in ("LICENSE", "uv.lock", "build.bat", "scripts/prepare_release_licenses.py"):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(release.ROOT / name, target)
    for name in ("src/nightreign_overlay/resources/licenses", "native/licenses"):
        shutil.copytree(release.ROOT / name, root / name)
    shutil.copyfile(release.ROOT / "native/THIRD-PARTY-NOTICES.txt", root / "native/THIRD-PARTY-NOTICES.txt")
    (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Release Test",
            "-c",
            "user.email=test@example.test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "-m",
            "Test source snapshot",
        ],
        cwd=root,
        check=True,
    )
    return root, root / "dist/app"


def test_bundle_includes_verified_source_and_full_licenses(release_checkout, monkeypatch):
    # Match Windows runners where text files default to a legacy code page.
    original_open = Path.open

    def open_with_windows_default(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if "b" not in mode and encoding is None:
            encoding = "cp1252"
        return original_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", open_with_windows_default)
    root, bundle = release_checkout
    release.prepare(root, bundle)
    release.check_bundle(root, bundle)
    manifest = json.loads((bundle / "licenses/source-manifest.json").read_text(encoding="utf-8"))
    assert manifest["project"]["commit"] == release.git(root, "rev-parse", "HEAD")
    assert set(manifest["dependencies"]) == set(release.DEPENDENCIES)
    assert not (bundle / "source").exists()
    assert manifest["project"]["url"] in (bundle / "SOURCE.md").read_text(encoding="utf8")
    assert not (bundle.parent / "release-sources").exists()
    assert all(dep["url"].startswith("https://") for dep in manifest["dependencies"].values())


@pytest.mark.parametrize(
    "filename", ["licenses/PyQt6-LICENSE.txt", "third-party/licenses/SteamP2PInfo-LICENSE.txt"]
)
def test_missing_license_blocks_release(release_checkout, filename):
    root, bundle = release_checkout
    release.prepare(root, bundle)
    (bundle / filename).unlink()
    with pytest.raises(FileNotFoundError):
        release.check_bundle(root, bundle)


def test_uncommitted_source_cannot_be_paired_with_old_snapshot(release_checkout):
    root, bundle = release_checkout
    (root / "build.bat").write_text("modified build script", encoding="utf-8")
    with pytest.raises(ValueError, match="clean Git worktree"):
        release.prepare(root, bundle)


def test_manifest_cannot_substitute_another_dependency_version(release_checkout):
    root, bundle = release_checkout
    release.prepare(root, bundle)
    path = bundle / "licenses/source-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["dependencies"]["pyqt6"]["version"] = "0.0.0"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match"):
        release.check_bundle(root, bundle)


def test_incremental_build_rejects_legacy_embedded_sources(release_checkout):
    root, bundle = release_checkout
    legacy = bundle / "source"
    legacy.mkdir(parents=True)
    (legacy / "old-source.zip").write_bytes(b"old archive")
    with pytest.raises(ValueError, match="source archives"):
        release.prepare(root, bundle)
    assert legacy.exists()


def test_release_only_packages_runtime(release_checkout, monkeypatch):
    from scripts import package_release

    root, bundle = release_checkout
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    monkeypatch.setenv("GITHUB_REF_NAME", "v1.0.0-dev.2")
    monkeypatch.setenv("GITHUB_REPOSITORY", "NeuraXmy/nightreign-overlay-helper")
    release.prepare(root, bundle)
    for filename in package_release.REQUIRED_RUNTIME_FILES:
        path = bundle / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"runtime fixture")
    runtime = package_release.package(root, bundle)
    assert runtime.name == "nightreign-overlay-helper-v1.0.0-dev.2-windows-x64.zip"
    assert list(bundle.parent.glob("*.zip")) == [runtime]
    with zipfile.ZipFile(runtime) as archive:
        assert [name for name in archive.namelist() if name.endswith((".zip", ".tar.gz"))] == [
            "app/_internal/base_library.zip"
        ]
        inventory = json.loads(archive.read("app/runtime-files.json"))
        assert inventory["tag"] == "v1.0.0-dev.2"
        assert inventory["files"] == {
            name.removeprefix("app/"): hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if name != "app/runtime-files.json"
        }
        notice = archive.read("app/SOURCE.md").decode()
        assert "/tree/" in notice and "-sources.zip" not in notice
        assert archive.read("app/licenses/source-manifest.json")
        for cue in (*package_release.BUNDLED_CUES.values(),):
            assert archive.read(f"app/_internal/nightreign_overlay/plugins/audio/sounds/{cue.filename}")
        for filename in package_release.BUNDLED_LOOP_AUDIO.values():
            assert archive.read(f"app/_internal/nightreign_overlay/plugins/audio/sounds/{filename}")
    missing_voice = bundle / "_internal/nightreign_overlay/plugins/audio/sounds/rain_warning.mp3"
    missing_voice.unlink()
    with pytest.raises(FileNotFoundError, match=r"rain_warning\.mp3"):
        package_release.package(root, bundle)


def test_runtime_manifest_cannot_point_at_unrelated_sources(release_checkout):
    root, bundle = release_checkout
    release.prepare(root, bundle)
    (bundle / "licenses/source-manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest does not match"):
        release.check_bundle(root, bundle)
