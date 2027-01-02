"""Offline release-to-install tests using the real artifact layout."""

import errno
import hashlib
import io
import json
import random
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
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


def test_previous_versions_only_include_three_older_stable_tags(monkeypatch, tmp_path):
    previous = tmp_path / "previous.zip"
    make_runtime(tmp_path / APP_ID, "v1.0.3")
    create_zip(tmp_path / APP_ID, previous, include_directory=True)
    calls = []
    items = []
    for tag in ["v1.0.0", "v1.0.1", "v1.0.2", "v1.0.3", "v1.0.4-dev", "v2.0.0", "v3.0.0"]:
        items.append(
            dict(
                tag_name=tag,
                draft=False,
                prerelease="dev" in tag,
                assets=[
                    dict(name=f"{APP_ID}-{tag}-windows-x64.zip", digest="sha256:" + files.digest(previous))
                ],
            )
        )
    monkeypatch.setattr(builder.subprocess, "check_output", lambda *a, **k: json.dumps(items))

    def fetch(cmd, **kw):
        calls.append(cmd[3])
        (Path(cmd[-1]) / cmd[cmd.index("--pattern") + 1]).write_bytes(previous.read_bytes())

    monkeypatch.setattr(builder.subprocess, "run", fetch)
    result = builder.previous("repo/app", "v2.0.0")
    assert calls == ["v1.0.3", "v1.0.2", "v1.0.1"]
    assert [r["tag"] for r in result] == ["v1.0.3"]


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
