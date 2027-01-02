"""Offline release-to-install tests using the real artifact layout."""

import errno
import hashlib
import io
import json
import random
import sys
import threading
import zipfile
from dataclasses import replace
from unittest.mock import Mock

import pytest
from scripts import build_update_assets as builder
from scripts.package_release import create_zip

from nightreign_overlay.core import update_download as downloads
from nightreign_overlay.core import update_files as files
from nightreign_overlay.core import updates
from nightreign_overlay.meta import APP_ID


def release():
    name = f"{APP_ID}-v2.0.0-windows-x64.zip"
    return updates.Release("v2.0.0", "", "github", downloads.asset_url("github", "v2.0.0", name), name)


def make_runtime(root, tag):
    for name in files._REQUIRED:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(tag.encode())
    (root / "_internal/shared").write_bytes(random.Random(12).randbytes(65536))
    files.write_inventory(root, tag)


def test_build_patch_apply_delete_and_preserve_unknown_files(tmp_path):
    oldroot = tmp_path / "old"
    make_runtime(oldroot, "v1.0.0")
    (oldroot / "bin/removed").write_bytes(b"old")
    files.write_inventory(oldroot, "v1.0.0")
    personal = oldroot / "bin/local"
    personal.write_bytes(b"personal")
    original = files.inventory(oldroot)
    base = json.loads((oldroot / files.MANIFEST).read_bytes())
    base["manifest_sha256"] = original[files.MANIFEST]
    target = tmp_path / APP_ID
    make_runtime(target, "v2.0.0")
    (target / "bin/new").write_bytes(b"new")
    files.write_inventory(target, "v2.0.0")
    candidate = release()
    archive = tmp_path / candidate.filename
    create_zip(target, archive, include_directory=True)
    output = tmp_path / "updates"
    builder.build(archive, candidate.tag, [base], output)
    (patch,) = output.iterdir()
    assert patch.name == "patch-v1.0.0-to-v2.0.0.zip"
    assert patch.stat().st_size < archive.stat().st_size * 0.7
    with zipfile.ZipFile(patch) as z:
        assert f"{APP_ID}/_internal/shared" not in z.namelist()
        assert f"{APP_ID}/bin/new" in z.namelist()
    checksum = files.digest(patch)
    candidate = replace(candidate, patches={patch.name: "sha256:" + checksum})
    assert downloads.select_patch(candidate, oldroot / files.MANIFEST).base == original[files.MANIFEST]
    assert downloads.select_patch(candidate, target / files.MANIFEST) is None
    with pytest.raises(ValueError, match="Patch does not match"):
        files.extract(patch, tmp_path / "bad", candidate.tag, checksum, base={files.MANIFEST: "0" * 64})
    with pytest.raises(ValueError, match="contents"):
        files.extract(
            patch,
            tmp_path / "wrong",
            candidate.tag,
            checksum,
            base={files.MANIFEST: original[files.MANIFEST]},
        )
    new = files.extract(patch, tmp_path / "stage", candidate.tag, checksum, base=original)
    files.preflight(oldroot, original, new, tmp_path / "data")
    files.replace_runtime(oldroot, tmp_path, original, new, lambda: None)
    files.verify(oldroot, files.inventory(target))
    assert not (oldroot / "bin/removed").exists()
    assert personal.read_bytes() == b"personal"
    builder.build(archive, candidate.tag, [dict(base, files={})], tmp_path / "large")
    assert not list((tmp_path / "large").iterdir())


@pytest.mark.parametrize("first_fails", [True, False])
def test_download_uses_faster_mirror_and_retries_same_asset(monkeypatch, tmp_path, first_fails):
    barrier = threading.Barrier(2)

    def speed(url):
        barrier.wait(timeout=2)
        return 10 if "cnb.cool" in url else 1

    monkeypatch.setattr(downloads, "_speed", speed)
    attempts = []

    def transfer(asset, destination, *args):
        attempts.append(asset.source)
        if first_fails and len(attempts) == 1:
            raise OSError("offline")
        return destination

    monkeypatch.setattr(downloads, "download_release", transfer)
    path = tmp_path / "app.zip"
    assert downloads.download_best(release(), path, Mock(), updates.DownloadCancellation(), Mock()) == path
    assert attempts == (["cnb", "github"] if first_fails else ["cnb"])


def test_cancel_does_not_try_another_mirror(monkeypatch, tmp_path):
    monkeypatch.setattr(downloads, "_speed", lambda url: 1)
    transfer = Mock(side_effect=updates.DownloadCancelledError())
    monkeypatch.setattr(downloads, "download_release", transfer)
    with pytest.raises(updates.DownloadCancelledError):
        downloads.download_best(
            release(), tmp_path / "app.zip", Mock(), updates.DownloadCancellation(), Mock()
        )
    transfer.assert_called_once()


def test_probe_traffic_bounded_even_if_range_ignored(monkeypatch):
    class Stream(io.BytesIO):
        url = "https://cdn.example/file"

        def close(self):
            self.bytes_read = self.tell()
            super().close()

    response = Stream(b"PK\x03\x04" + bytes(2 * 1024**2))
    request = Mock(return_value=response)
    monkeypatch.setattr(downloads, "urlopen", request)
    assert downloads._speed(response.url) > 0
    assert response.bytes_read == 1024**2
    assert request.call_args.args[0].get_header("Range") == "bytes=0-1048575"


def test_patch_metadata_filters_wrong_version_and_excessive_size():
    name = "patch-v1.0.0-to-v2.0.0.zip"
    checksum = hashlib.sha256(b"patch").hexdigest()
    assets = [
        dict(name=name, hash_value=checksum, size=10),
        dict(name="patch-v1.0.2-to-v2.0.0.zip", size=70),
        dict(name="patch-v1.0.0-to-v2.1.0.zip"),
        dict(name="../" + name),
    ]
    assert updates._patches(assets, "v2.0.0", dict(size=100)) == {name: "sha256:" + checksum}


def test_previous_versions_only_include_three_older_stable_tags(monkeypatch):
    tags = ["v1.1.3", "v1.1.5", "v1.1.4", "v1.1.6", "v1.1.7-dev", "v2.0.0", "v3.0.0"]
    items = [dict(tag_name=tag, draft=False, prerelease="dev" in tag) for tag in tags]
    items.append(dict(tag_name="v1.1.7", draft=True, prerelease=False))
    monkeypatch.setattr(builder, "_releases", lambda repo: items)
    monkeypatch.setattr(builder, "_inventory", lambda repo, r: r)
    assert [r["tag_name"] for r in builder.previous("repo/app", "v2.0.0")] == ["v1.1.6", "v1.1.5", "v1.1.4"]


@pytest.fixture
def history(tmp_path, monkeypatch):
    base = tmp_path / "old"
    make_runtime(base, "v1.1.3")
    previous = tmp_path / "old.zip"
    # Match the top-level folder name of real release ZIPs.
    with zipfile.ZipFile(previous, "w") as archive:
        for name in files.inventory(base):
            archive.write(base / name, f"{APP_ID}/{name}")
    asset = dict(
        name=f"{APP_ID}-v1.1.3-windows-x64.zip",
        size=previous.stat().st_size,
        digest="sha256:" + files.digest(previous),
    )
    items = [dict(tag_name="v1.1.3", draft=False, prerelease=False, assets=[asset])]
    monkeypatch.setenv("GH_TOKEN", "test-only")

    def respond(request, timeout):
        if request.full_url.startswith("https://api.github.com/repos/repo/app/releases?"):
            assert request.get_header("Authorization") == "Bearer test-only"
            assert "Authorization" not in request.headers
            return io.BytesIO(json.dumps(items).encode())
        assert request.full_url == f"https://github.com/repo/app/releases/download/v1.1.3/{asset['name']}"
        assert not request.has_header("Authorization")
        response = io.BytesIO(previous.read_bytes())
        response.url = "https://cdn.example/runtime.zip"
        return response

    monkeypatch.setattr(builder, "urlopen", respond)
    target = tmp_path / APP_ID
    make_runtime(target, "v2.0.0")
    create_zip(target, tmp_path / release().filename, include_directory=True)
    monkeypatch.setattr(
        sys, "argv", ["build", str(tmp_path), "v2.0.0", str(tmp_path / "out"), "--repo", "repo/app"]
    )
    return items, asset, previous


@pytest.mark.parametrize("problem", ["api", "missing", "size", "digest", "manifest", "download", "malformed"])
def test_release_blocks_unavailable_baselines(history, monkeypatch, problem, tmp_path):
    items, asset, archive = history
    if problem == "api":
        monkeypatch.setattr(builder, "urlopen", Mock(side_effect=TimeoutError("offline")))
    if problem == "missing":
        items[0]["assets"].clear()
    if problem == "size":
        asset["size"] += 1
    if problem == "digest":
        asset["digest"] = "sha256:" + "0" * 64
    if problem == "manifest":
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("other", b"not a runtime")
        asset.update(size=archive.stat().st_size, digest="sha256:" + files.digest(archive))
    if problem == "download":
        archive.unlink()
    if problem == "malformed":
        monkeypatch.setattr(builder, "urlopen", lambda *a, **kw: io.BytesIO(b"{}"))
    with pytest.raises((RuntimeError, ValueError, TimeoutError)):
        builder.main()
    assert not (tmp_path / "out" / builder.REPORT).exists()


@pytest.mark.parametrize("change", ["deleted", "modified", "extra", "runtime", "report"])
def test_patch_gate_rechecks_upload_set(history, tmp_path, change):
    builder.main()
    sys.argv.append("--verify")
    builder.main()
    output = tmp_path / "out"
    patch = output / "patch-v1.1.3-to-v2.0.0.zip"
    if change == "deleted":
        patch.unlink()
    if change == "modified":
        patch.write_bytes(b"X" * patch.stat().st_size)
    if change == "extra":
        (output / "unexpected.zip").write_bytes(b"unexpected")
    if change == "runtime":
        (tmp_path / release().filename).write_bytes(b"wrong version")
    if change == "report":
        (output / builder.REPORT).unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        builder.main()


@pytest.mark.parametrize("reason", ["legacy", "none", "large"])
def test_expected_full_only_release(history, tmp_path, reason):
    items, _, _ = history
    if reason == "legacy":
        items[0]["tag_name"] = "v1.1.2"
    if reason == "none":
        items.clear()
    if reason == "large":
        target = tmp_path / APP_ID
        (target / "_internal/shared").write_bytes(random.Random(99).randbytes(65536))
        files.write_inventory(target, "v2.0.0")
        create_zip(target, tmp_path / release().filename, include_directory=True)
    builder.main()
    sys.argv.append("--verify")
    builder.main()
    assert not list((tmp_path / "out").glob("*.zip"))


@pytest.mark.parametrize("error", [PermissionError(), OSError(errno.ENOSPC, "full")])
def test_local_failure_does_not_retry_another_mirror(error, monkeypatch, tmp_path):
    monkeypatch.setattr(downloads, "_speed", lambda url: 1)
    transfer = Mock(side_effect=error)
    monkeypatch.setattr(downloads, "download_release", transfer)
    with pytest.raises(OSError):
        downloads.download_best(
            release(), tmp_path / "app.zip", Mock(), updates.DownloadCancellation(), Mock()
        )
    transfer.assert_called_once()


def test_wrong_base_tries_second_mirror_before_full(monkeypatch, tmp_path):
    monkeypatch.setattr(downloads, "_speed", lambda url: 1)
    sources = []

    def transfer(asset, destination, *args):
        sources.append(asset.source)
        with zipfile.ZipFile(destination, "w") as archive:
            archive.comment = b"other" if asset.source == "github" else b"ours"
        return destination

    monkeypatch.setattr(downloads, "download_release", transfer)
    patch = downloads.Patch("patch-v1.0.0-to-v2.0.0.zip", "", "ours")
    downloads.download_best(
        release(), tmp_path / patch.name, Mock(), updates.DownloadCancellation(), Mock(), patch
    )
    assert sources == ["github", "cnb"]


def test_use_mirror_digests_when_primary_metadata_is_incomplete(monkeypatch):
    name = "patch-v1.0.0-to-v2.0.0.zip"
    github = replace(release(), patches={name: ""})
    cnb = replace(release(), source="cnb", digest="sha256:" + "a" * 64, patches={name: "sha256:" + "b" * 64})
    monkeypatch.setattr(
        updates, "fetch_releases", lambda source, deadline: [github if source == "github" else cnb]
    )
    best = updates.check_releases()[0]
    assert best.source == "github"
    assert best.digest == cnb.digest
    assert best.patches == cnb.patches


def test_anonymous_history_fetch_follows_pages(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    item = dict(tag_name="v1.1.3", draft=False, prerelease=False)

    def respond(request, timeout):
        assert not request.has_header("Authorization")
        if request.full_url.endswith("&page=1"):
            return io.BytesIO(json.dumps([dict(item, draft=True)] * 100).encode())
        assert request.full_url.endswith("&page=2")
        return io.BytesIO(json.dumps([item]).encode())

    monkeypatch.setattr(builder, "urlopen", respond)
    monkeypatch.setattr(builder, "_inventory", lambda repo, r: r)
    assert builder.previous("repo/app", "v1.1.4") == [item]


def test_prerelease_no_network_and_offline_verification(tmp_path, monkeypatch):
    tag = "v1.1.4-dev1"
    make_runtime(tmp_path / APP_ID, tag)
    create_zip(tmp_path / APP_ID, tmp_path / f"{APP_ID}-{tag}-windows-x64.zip", include_directory=True)
    monkeypatch.setattr(
        sys, "argv", ["build", str(tmp_path), tag, str(tmp_path / "out"), "--repo", "repo/app"]
    )
    network = Mock(side_effect=AssertionError("unexpected network request"))
    monkeypatch.setattr(builder, "urlopen", network)
    builder.main()
    sys.argv.append("--verify")
    builder.main()
    network.assert_not_called()
