"""Runtime ownership, staging and rollback. Never operate on the real installation."""

import io
import json
import os
import stat
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nightreign_overlay.core import update_files as files
from nightreign_overlay.core import update_install, updates
from nightreign_overlay.meta import APP_ID, GITHUB_REPO


def bundle(root, tag, extra):
    for name in files._REQUIRED | {extra, "README.md"}:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(tag if name != "README.md" else "same", encoding="utf-8")
    files.write_inventory(root, tag)
    return files.inventory(root)


def package(folder, dest):
    with zipfile.ZipFile(dest, "w") as z:
        for path in folder.rglob("*"):
            if path.is_file():
                z.write(path, APP_ID + "/" + path.relative_to(folder).as_posix())


@pytest.fixture
def runtime(tmp_path):
    root = tmp_path / "app"
    work = tmp_path / "backup"
    work.mkdir()
    old = bundle(root, "v1.0.1", "bin/obsolete.dll")
    user = root / "bin" / "我的文件.txt"
    user.write_bytes(b"personal")
    files.backup(root, work / "previous", lambda: None)
    new = bundle(tmp_path / "new", "v2.0.0", "_internal/added.dll")
    archive = tmp_path / "release.zip"
    package(tmp_path / "new", archive)
    return SimpleNamespace(
        root=root,
        work=work,
        old=old,
        new=new,
        user=user,
        archive=archive,
        stage=work / "stage",
        data=tmp_path / "data",
        checksum=files.digest(archive),
    )


def stage(r):
    assert files.extract(r.archive, r.stage, "v2.0.0", r.checksum) == r.new
    files.preflight(r.root, r.old, r.new, r.data)


@pytest.mark.parametrize("override", [False, True])
def test_prepare_launches_backup_from_user_data(runtime, monkeypatch, override):
    r = runtime
    r.data.mkdir()
    if override:
        monkeypatch.setenv(update_install.DATA_DIR_ENV, str(r.data))
    else:
        monkeypatch.delenv(update_install.DATA_DIR_ENV, raising=False)
    monkeypatch.setattr(update_install, "user_data_dir", lambda: r.data)
    monkeypatch.setattr(update_install, "sys", SimpleNamespace(executable=str(r.root / files.EXE), argv=[]))
    monkeypatch.setattr(update_install, "supported", lambda: True)
    name = f"{APP_ID}-v99.0.0-windows-x64.zip"
    url = f"https://github.com/{GITHUB_REPO}/releases/download/v99.0.0/{name}"
    release = updates.Release("v99.0.0", "", "github", url, name)
    cancellation = updates.DownloadCancellation()
    cancellation.checksum = r.checksum

    def launch(args, *, cwd, env):
        assert cwd.parent.parent == r.data.resolve() / "backups"
        assert args == [str(cwd / files.EXE), "--install-update"]
        assert env.get(update_install.DATA_DIR_ENV) == (str(r.data.resolve()) if override else None)
        files.verify(cwd, r.old)
        assert not (cwd / r.user.relative_to(r.root)).exists()
        (cwd.parent / "ready").touch()
        return Mock()

    monkeypatch.setattr(update_install.subprocess, "Popen", launch)
    pending = update_install.prepare(release, r.archive, cancellation, "failed")
    assert pending.work.parent == r.data.resolve() / "backups"


def test_transaction_keeps_user_files_and_standalone_backup(runtime):
    r = runtime
    stage(r)
    restart = Mock()
    files.replace_runtime(r.root, r.work, r.old, r.new, restart)
    restart.assert_called_once()
    assert not (r.root / "bin/obsolete.dll").exists()
    files.verify(r.root, r.new)
    files.verify(r.work / "previous", r.old)
    assert not (r.work / "previous" / r.user.relative_to(r.root)).exists()
    assert r.user.read_bytes() == b"personal"
    (r.stage / "personal").write_bytes(b"keep")
    files.discard_generated(r.stage, r.new)
    assert (r.stage / "personal").read_bytes() == b"keep"


@pytest.mark.parametrize("failure", ["locked", "new_file", "restart", "late_change"])
def test_failure_reverses_completed_moves(runtime, monkeypatch, failure):
    r = runtime
    stage(r)
    move = files._move

    def injected(src, dst):
        if failure == "locked" and src == r.root / "bin/obsolete.dll":
            raise PermissionError("locked")
        if failure == "new_file" and dst == r.root / "_internal/added.dll":
            dst.write_bytes(b"personal")
        move(src, dst)

    monkeypatch.setattr(files, "_move", injected)
    if failure == "late_change":
        (r.root / "bin/obsolete.dll").write_bytes(b"edited")
    with pytest.raises((OSError, ValueError)):
        files.replace_runtime(r.root, r.work, r.old, r.new, Mock(side_effect=OSError("restart failed")))
    if failure == "late_change":
        assert (r.root / "bin/obsolete.dll").read_bytes() == b"edited"
        del r.old["bin/obsolete.dll"]
    if failure == "new_file":
        assert (r.root / "_internal/added.dll").read_bytes() == b"personal"
    files.verify(r.root, r.old)
    assert r.user.read_bytes() == b"personal"


def test_rollback_never_overwrites_files_changed_by_new_process(runtime):
    r = runtime
    stage(r)

    def restart():
        (r.root / files.EXE).write_bytes(b"external")
        raise OSError("crash")

    with pytest.raises(files.RollbackError):
        files.replace_runtime(r.root, r.work, r.old, r.new, restart)
    assert (r.root / files.EXE).read_bytes() == b"external"
    files.verify(r.work / "previous", r.old)


@pytest.mark.parametrize(
    "name",
    [
        "bin/../outside",
        "bin/./x",
        "bin/aux.txt",
        "bin/a:ads",
        "bin/COM1",
        "bin/foo. ",
        "bin/a\\b",
        "C:/escape",
        "/absolute",
        "settings.yaml",
        "bin//nested",
        "_internal/ADDED.dll",
    ],
)
def test_invalid_paths_and_duplicates_rejected(runtime, name):
    r = runtime
    with zipfile.ZipFile(r.archive, "a") as z:
        z.writestr(f"{APP_ID}/{name}", b"bad")
    with pytest.raises(ValueError):
        files.extract(r.archive, r.stage, "v2.0.0", files.digest(r.archive))
    files.verify(r.root, r.old)


def test_symlink_member_rejected(runtime):
    r = runtime
    link = zipfile.ZipInfo(f"{APP_ID}/bin/link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(r.archive, "a") as z:
        z.writestr(link, "target")
    with pytest.raises(ValueError):
        files.extract(r.archive, r.stage, "v2.0.0", files.digest(r.archive))


@pytest.mark.parametrize("failure", ["digest", "file", "version", "missing", "unknown", "limit", "space"])
def test_invalid_packages_never_touch_installation(runtime, monkeypatch, failure):
    r = runtime
    src = r.root.parent / "new"
    if failure == "digest":
        r.checksum = "a" * 64
    if failure == "file":
        (src / files.EXE).write_bytes(b"bad")
    if failure == "missing":
        (src / files.MANIFEST).unlink()
    if failure == "unknown":
        (src / "bin/unknown").write_bytes(b"unknown")
    if failure in ("file", "missing", "unknown"):
        package(src, r.archive)
        r.checksum = files.digest(r.archive)
    if failure == "limit":
        monkeypatch.setattr(files, "_MAX_BYTES", 5)
    if failure == "space":
        monkeypatch.setattr(files.shutil, "disk_usage", lambda p: SimpleNamespace(free=0))
    with pytest.raises((OSError, ValueError)):
        files.extract(r.archive, r.stage, "v3.0.0" if failure == "version" else "v2.0.0", r.checksum)
    files.verify(r.root, r.old)
    assert not r.stage.exists()


@pytest.mark.parametrize("failure", ["collision", "edited", "data", "hardlink"])
def test_conflicts_stop_before_exit(runtime, failure):
    r = runtime
    if failure == "data":
        r.data = r.root / "bin"
    if failure == "collision":
        (r.root / "_internal/added.dll").write_bytes(b"personal")
    if failure == "edited":
        (r.root / "README.md").write_bytes(b"personal")
    if failure == "hardlink":
        os.link(r.user, r.root / "_internal/added.dll")
    with pytest.raises((ValueError, OSError)):
        stage(r)
    assert r.user.read_bytes() == b"personal"


def test_untrusted_source_or_wrong_name_cannot_install():
    name = f"{APP_ID}-v99.0.0-windows-x64.zip"
    url = f"https://github.com/{GITHUB_REPO}/releases/download/v99.0.0/{name}"
    assert update_install.official(updates.Release("v99.0.0", "", "github", url, name))
    for path in [url + "?other", url.replace("github.com", "example.com"), url.replace("https", "http")]:
        assert not update_install.official(updates.Release("v99.0.0", "", "github", path, name))


def test_metadata_digest_mismatch_preserves_existing_files(monkeypatch, tmp_path):
    url = "https://example.com/runtime.zip"
    asset = {
        "name": f"{APP_ID}-v2.0.0-windows-x64.zip",
        "browser_download_url": url,
        "digest": "sha256:" + "0" * 64,
    }
    metadata = json.dumps([{"tag_name": "v2.0.0", "assets": [asset]}]).encode()
    monkeypatch.setattr(updates, "urlopen", lambda *a, **k: io.BytesIO(metadata))
    release = updates.fetch_releases("github", updates.time.monotonic() + 2)[0]
    output = tmp_path / "saved.zip"
    partial = tmp_path / "saved.zip.part"
    output.write_bytes(b"existing")
    partial.write_bytes(b"personal")
    response = io.BytesIO(b"wrong")
    response.headers = {}
    monkeypatch.setattr(updates, "urlopen", lambda *a, **k: response)
    with pytest.raises(OSError, match="checksum"):
        updates.download_release(release, output)
    assert output.read_bytes() == b"existing" and partial.read_bytes() == b"personal"
    assert set(tmp_path.iterdir()) == {output, partial}


def test_cancelled_backup_never_publishes_a_partial_installation(runtime):
    r = runtime
    check = Mock(side_effect=[None, updates.DownloadCancelledError()])
    with pytest.raises(updates.DownloadCancelledError):
        files.backup(r.root, r.work / "another", check)
    assert not (r.work / "another").exists()
    assert not (r.work / "another.copying").exists()
    files.verify(r.root, r.old)


@pytest.mark.skipif(os.name != "nt", reason="Windows process and event handles")
def test_installer_waits_for_commit_and_checks_startup_event(tmp_path, monkeypatch):
    from uuid import uuid4

    from nightreign_overlay.platforms import windows_update as updater

    token = uuid4().hex
    ack = updater._event(f"Local\\{APP_ID}-{token}-{updater.APP_VERSION}")
    try:
        monkeypatch.setenv(updater._ACK, token)
        updater.confirm_startup()
        assert updater._kernel.WaitForSingleObject(ack, 0) == 0
        assert updater._ACK not in os.environ
    finally:
        updater._kernel.CloseHandle(ack)
    (tmp_path / "cancel").touch()
    assert not updater._wait_commit(tmp_path, 0)
    assert (tmp_path / "ready").exists()


def saved_backup(r, suffix, signals=("ready", "commit", "complete")):
    work = r.data / "backups" / f"{APP_ID}-backup-1.0.1-{suffix}"
    work.mkdir(parents=True)
    files.backup(r.root, work / "previous", lambda: None)
    for name in signals:
        (work / name).touch()
    return work


def test_only_prior_completed_and_abandoned_backups_are_pruned(runtime):
    r = runtime
    current = saved_backup(r, "current1")
    earlier = saved_backup(r, "earlier1")
    restored = saved_backup(r, "restored", ("ready", "commit", "restored"))
    cancelled = saved_backup(r, "canceled", ("cancel",))
    failed = saved_backup(r, "failed01", ("ready", "commit", "error.txt"))
    pending = saved_backup(r, "pending1", ("ready",))
    unrelated = saved_backup(r, "personal").rename(current.parent / "my-copy")
    files.prune_backups(current, r.root)
    assert not any(path.exists() for path in (earlier, restored, cancelled))
    for work in (current, failed, pending, unrelated):
        files.verify(work / "previous", r.old)


def test_failed_or_damaged_new_backup_keeps_last_good_copy(runtime):
    r = runtime
    earlier = saved_backup(r, "earlier1")
    current = saved_backup(r, "current1", ("ready", "commit"))
    files.prune_backups(current, r.root)
    files.verify(earlier / "previous", r.old)
    (current / "complete").touch()
    (current / "previous" / files.EXE).write_bytes(b"damaged")
    with pytest.raises(ValueError):
        files.prune_backups(current, r.root)
    files.verify(earlier / "previous", r.old)


def test_pruning_preserves_personal_files_active_install_and_unknown_manifests(runtime):
    r = runtime
    current = saved_backup(r, "current1")
    active = saved_backup(r, "active01") / "previous"
    broken = saved_backup(r, "broken01") / "previous"
    (broken / files.MANIFEST).write_bytes(b"invalid")
    old = saved_backup(r, "earlier1") / "previous"
    for name in ("bin/personal.txt", "README.md"):
        (old / name).write_bytes(b"user")
    files.prune_backups(current, active)
    files.verify(active, r.old)
    assert (broken / files.EXE).exists()
    assert not (old / files.EXE).exists()
    for name in ("bin/personal.txt", "README.md"):
        assert (old / name).read_bytes() == b"user"


def test_cancel_cleanup_only_after_worker_exit_without_commit(runtime):
    r = runtime
    for signals in (("cancel",), ("cancel", "commit")):
        work = saved_backup(r, f"cancel0{len(signals)}", signals)
        pending = update_install.PendingInstall(work, r.archive, Mock())
        pending._discard_cancelled()
        pending.process.wait.assert_called_once()
        assert work.exists() == ("commit" in signals)
