"""Verified runtime inventories and reversible, file-by-file Windows upgrades."""

from __future__ import annotations

import errno
import hashlib
import json
import re
import shutil
import stat
import time
import zipfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from nightreign_overlay.meta import APP_ID

EXE = APP_ID + ".exe"
MANIFEST = "runtime-files.json"
_MAX_BYTES = 4 * 1024**3
_MAX_MANIFEST = 8 * 1024**2
_REQUIRED = {
    EXE,
    "bin/NightreignP2PHelper.exe",
    "bin/NightreignCaptureProbe.exe",
    "bin/NightreignAudioCapture.exe",
    "_internal/base_library.zip",
}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_inventory(bundle: Path, tag: str) -> None:
    files = {
        p.relative_to(bundle).as_posix(): digest(p)
        for p in sorted(bundle.rglob("*"))
        if p.is_file() and p != bundle / MANIFEST
    }
    (bundle / MANIFEST).write_text(json.dumps({"tag": tag, "files": files}, sort_keys=True), encoding="utf-8")


def _check_name(name: str) -> None:
    parts = name.split("/")
    if name not in {EXE, MANIFEST, "README.md", "SOURCE.md", "LICENSE"} and (
        len(parts) == 1 or parts[0] not in {"bin", "_internal", "third-party", "licenses"}
    ):
        raise ValueError(f"Unexpected runtime path: {name!r}")
    for part in parts:
        if (
            not part
            or part.endswith((" ", "."))
            or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
            or re.fullmatch(
                r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$", part.split(".")[0].rstrip(), re.I
            )
        ):
            raise ValueError(f"Invalid Windows path: {name!r}")


def inventory(root: Path, tag: str | None = None) -> dict[str, str]:
    path = checked_path(root, MANIFEST)
    if path.stat().st_size > _MAX_MANIFEST:
        raise ValueError("Oversized runtime manifest")
    data = path.read_bytes()
    record = json.loads(data)
    files = record["files"]
    if tag is not None and record["tag"] != tag:
        raise ValueError("Unexpected release version")
    if not isinstance(files, dict) or not _REQUIRED.issubset(files) or MANIFEST in files:
        raise ValueError("Incomplete runtime manifest")
    files[MANIFEST] = hashlib.sha256(data).hexdigest()
    if len(files) > 30000 or len({n.casefold() for n in files}) != len(files):
        raise ValueError("Duplicate or excessive files")
    for name, value in files.items():
        _check_name(name)
        if not re.fullmatch("[0-9a-f]{64}", value):
            raise ValueError(f"Invalid checksum: {name}")
    return files


def checked_path(root: Path, name: str) -> Path:
    """Never traverse links or junctions, or modify hard-linked files."""
    current = root
    for part in ["", *name.split("/")]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"Linked path: {current}")
        if current == root / name and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError(f"Not a private regular file: {current}")
    return current


def verify(root: Path, files: dict[str, str]) -> None:
    for name, expected in files.items():
        if digest(checked_path(root, name)) != expected:
            raise ValueError(f"Modified file: {name}")


def backup(root: Path, target: Path, check: Callable[[], None]) -> None:
    files = inventory(root)
    size = sum(checked_path(root, n).stat().st_size for n in files)
    _space(target.parent, size)
    copying = target.with_name(target.name + ".copying")
    copying.mkdir()
    try:
        for name, expected in files.items():
            check()
            dest = copying / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with checked_path(root, name).open("rb") as source, dest.open("xb") as output:
                shutil.copyfileobj(source, output, 1024**2)
            if digest(dest) != expected:
                raise ValueError(f"Modified or incomplete file: {name}")
        check()
        copying.rename(target)
    except Exception:
        discard_generated(copying, files)
        raise


def _space(path: Path, size: int) -> None:
    if shutil.disk_usage(path).free < size + 64 * 1024**2:
        raise OSError(errno.ENOSPC, "Insufficient disk space", str(path))


def extract(
    archive: Path, stage: Path, tag: str, checksum: str, *, base: dict[str, str] | None = None
) -> dict[str, str]:
    """Track the actual bytes written so even a corrupt archive can be cleaned up safely."""
    written = {}
    try:
        return _extract(archive, stage, tag, checksum, base, written)
    except Exception:
        if written:
            discard_generated(stage, written)
        raise


def _extract(
    archive: Path,
    stage: Path,
    tag: str,
    checksum: str,
    base: dict[str, str] | None,
    written: dict[str, str],
) -> dict[str, str]:
    """Read from the same handle we verified. Never extract arbitrary ZIP paths."""
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
            raise ValueError("ZIP checksum mismatch")
        stream.seek(0)
        with zipfile.ZipFile(stream) as z:
            if base is not None and z.comment != base[MANIFEST].encode("ascii"):
                raise ValueError("Patch does not match installed release")
            members = z.infolist()
            size = sum(m.file_size for m in members)
            if len(members) > 30000 or size > _MAX_BYTES:
                raise ValueError("Oversized update")
            _space(stage.parent, size)
            stage.mkdir()
            names = set()
            prefix = APP_ID + "/"
            for member in members:
                name = member.filename.removeprefix(prefix)
                _check_name(name)
                kind = stat.S_IFMT(member.external_attr >> 16)
                if (
                    member.orig_filename != prefix + name
                    or name.casefold() in names
                    or kind not in (0, stat.S_IFREG)
                    or member.flag_bits & 1
                    or (name == MANIFEST and member.file_size > _MAX_MANIFEST)
                ):
                    raise ValueError(f"Unexpected ZIP entry: {name!r}")
                names.add(name.casefold())
                dest = checked_path(stage, name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(member) as source, dest.open("xb") as output:
                    hasher = hashlib.sha256()
                    try:
                        while block := source.read(1024**2):
                            output.write(block)
                            hasher.update(block)
                    finally:
                        written[name] = hasher.hexdigest()
    files = inventory(stage, tag)
    # The other target files already exist and are verified by preflight and after replacement.
    required = {n: h for n, h in files.items() if base is None or base.get(n) != h}
    if required != written or set(required) != {
        p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()
    }:
        raise ValueError("ZIP contents differ from manifest")
    verify(stage, required)
    return files


def preflight(root: Path, old: dict[str, str], new: dict[str, str], data: Path) -> None:
    for name in old.keys() | new.keys():
        path = checked_path(root, name)
        if path.is_relative_to(data) or (name not in old and path.exists()):
            raise FileExistsError(f"User file conflict: {path}")
    verify(root, old)


def _move(source: Path, dest: Path) -> None:
    # Windows rename refuses existing destinations. Retry transient scanner/file locks.
    for attempt in range(21):
        if dest.exists():
            raise FileExistsError(dest)
        try:
            source.rename(dest)
            return
        except PermissionError:
            if attempt == 20:
                raise
            time.sleep(0.25)


class RollbackError(Exception):
    """Do not run a mixed installation. The standalone backup remains available."""


def replace_runtime(
    root: Path, work: Path, old: dict[str, str], new: dict[str, str], restart: Callable[[], None]
) -> None:
    stage, moved = work / "stage", work / "moved"
    removed, installed = [], []
    try:
        # Move the entry point first and install it last.
        for name in sorted(old, key=lambda n: n != EXE):
            if new.get(name) == old[name]:
                continue
            path = checked_path(root, name)
            if digest(path) != old[name]:
                raise ValueError(f"File changed during update: {name}")
            dest = moved / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            _move(path, dest)
            removed.append(name)
        for name in sorted(new, key=lambda n: n == EXE):
            if old.get(name) == new[name]:
                continue
            dest = checked_path(root, name)
            dest.parent.mkdir(exist_ok=True, parents=True)
            _move(checked_path(stage, name), dest)
            installed.append(name)
        verify(root, new)
        restart()
    except Exception as error:
        failures = []
        for name in reversed(installed):
            try:
                path = checked_path(root, name)
                if digest(path) != new[name]:
                    raise ValueError(f"File changed after installation: {name}")
                _move(path, stage / name)
            except Exception as exc:
                failures.append(str(exc))
        for name in reversed(removed):
            try:
                _move(moved / name, checked_path(root, name))
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise RollbackError("; ".join(failures)) from error
        raise


def discard_generated(directory: Path, files: dict[str, str]) -> None:
    """Remove only known, unchanged scratch copies, never a whole directory tree."""
    for name, expected in files.items():
        with suppress(OSError, ValueError):
            path = checked_path(directory, name)
            if path.exists() and digest(path) == expected:
                path.unlink()
            # Successfully moved files leave empty directories in the staging area.
            parent = path.parent
            while parent != directory:
                parent.rmdir()
                parent = parent.parent
    with suppress(OSError):
        directory.rmdir()


def _marker(work: Path, name: str) -> bool:
    path = checked_path(work, name)
    return path.exists() and path.stat().st_size == 0


def discard_backup(work: Path) -> None:
    """Only remove unchanged runtime files and empty installer signals."""
    previous = work / "previous"
    with suppress(OSError, ValueError, KeyError, TypeError):
        if work.resolve() != work:
            return
        owned = inventory(previous)
        manifest = owned.pop(MANIFEST)
        discard_generated(previous, owned)
        # Keep the inventory for a later retry if a file is still locked or modified.
        if any(checked_path(previous, name).exists() for name in owned):
            return
        discard_generated(previous, {MANIFEST: manifest})
        if previous.exists():
            return
        for name in (
            "ready",
            "commit",
            "complete",
            "cancel",
            "patch-invalid",
            "restored",
            "no-space",
            "access-denied",
        ):
            if _marker(work, name):
                (work / name).unlink()
        work.rmdir()


def prune_backups(current: Path, root: Path) -> None:
    """Run under the installer guard, after the new app acknowledges startup."""
    if not _marker(current, "complete") or current.resolve() != current:
        return
    previous = current / "previous"
    verify(previous, inventory(previous))
    root = root.resolve()
    for work in current.parent.iterdir():
        if work == current or root.is_relative_to(work):
            continue
        if not re.fullmatch(rf"{re.escape(APP_ID)}-backup-[0-9][a-zA-Z0-9.+_-]*-[a-z0-9_]{{8}}", work.name):
            continue
        with suppress(OSError, ValueError):
            if work.resolve() != work or not work.is_dir():
                continue
            if _marker(work, "commit"):
                if _marker(work, "ready") and (_marker(work, "complete") or _marker(work, "restored")):
                    discard_backup(work)
            elif not (work / "commit").exists() and _marker(work, "cancel"):
                discard_backup(work)
