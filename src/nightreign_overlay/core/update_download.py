"""Select a matching patch and compare actual transfer speeds on both official mirrors."""

from __future__ import annotations

import errno
import json
import re
import sys
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from http.client import HTTPException
from pathlib import Path
from queue import Empty, Queue
from urllib.request import Request, urlopen

from nightreign_overlay.core.log import get_logger
from nightreign_overlay.core.update_files import MANIFEST, digest
from nightreign_overlay.core.updates import (
    DownloadCancellation,
    DownloadCancelledError,
    Release,
    download_release,
)
from nightreign_overlay.meta import APP_ID, CNB_REPO, GITHUB_REPO

log = get_logger(__name__)
_PREFIXES = {
    "github": f"https://github.com/{GITHUB_REPO}/releases/download",
    "cnb": f"https://cnb.cool/{CNB_REPO}/-/releases/download",
}
_SAMPLE = 1024**2
_HEADERS = {"User-Agent": "NightreignOverlayHelper"}


@dataclass(frozen=True)
class Patch:
    name: str
    checksum: str
    base: str


def asset_url(source: str, tag: str, name: str) -> str:
    return f"{_PREFIXES[source]}/{tag}/{name}"


def canonical(release: Release) -> bool:
    return (
        release.source in _PREFIXES
        and release.filename == f"{APP_ID}-{release.tag}-windows-x64.zip"
        and release.download_url == asset_url(release.source, release.tag, release.filename)
    )


def select_patch(release: Release, manifest: Path) -> Patch | None:
    if not release.patches or manifest.stat().st_size > 8 * 1024**2:
        return None
    before = json.loads(manifest.read_bytes())["tag"]
    name = f"patch-{before}-to-{release.tag}.zip"
    if not re.fullmatch(r"v?[0-9]+[.][0-9]+[.][0-9]+", before) or name not in release.patches:
        return None
    return Patch(name, release.patches[name], digest(manifest))


def _speed(url: str) -> float:
    """Bound traffic even if a CDN ignores Range. Measure payload speed after the first block."""
    request = Request(url, headers={**_HEADERS, "Range": f"bytes=0-{_SAMPLE - 1}"})
    with urlopen(request, timeout=3) as response:
        if not response.url.startswith("https://") or not response.read(4096).startswith(b"PK\x03\x04"):
            raise ValueError("Not a runtime ZIP")
        start = time.monotonic()
        total = 0
        while total < _SAMPLE - 4096 and time.monotonic() - start < 1.5:
            chunk = response.read1(min(65536, _SAMPLE - 4096 - total))
            if not chunk:
                break
            total += len(chunk)
        return total / max(time.monotonic() - start, 0.001)


def _parallel(query: Callable, cancellation: DownloadCancellation) -> dict:
    results = Queue()

    def run(source: str):
        try:
            answer = query(source)
        except Exception as exc:
            log.info("Update probe unavailable: %s (%s: %s)", source, type(exc).__name__, exc)
            answer = None
        results.put((source, answer))

    deadline = time.monotonic() + 4
    for source in _PREFIXES:
        threading.Thread(target=run, args=(source,), daemon=True).start()
    answers = {}
    remaining = len(_PREFIXES)
    while remaining and time.monotonic() < deadline:
        cancellation.check()
        try:
            key, answer = results.get(timeout=0.1)
        except Empty:
            continue
        remaining -= 1
        if answer:
            answers[key] = answer
            deadline = min(deadline, time.monotonic() + 1.5)
    cancellation.check()
    return answers


def find_patch(release: Release) -> Patch | None:
    try:
        return select_patch(release, Path(sys.executable).parent / MANIFEST)
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("Cannot select patch from local inventory; using full ZIP", exc_info=True)
        return None


def local_failure(exc: Exception) -> bool:
    """Changing mirrors or fetching a larger ZIP cannot fix local write errors."""
    return isinstance(
        exc, (PermissionError, FileNotFoundError, FileExistsError, IsADirectoryError, NotADirectoryError)
    ) or (
        isinstance(exc, OSError)
        and (
            exc.errno in {errno.ENOSPC, errno.EROFS, errno.EFBIG, errno.ENAMETOOLONG}
            or getattr(exc, "winerror", None) in {32, 33, 39, 112}
        )
    )


def download_best(
    release: Release,
    destination: Path,
    progress: Callable,
    cancellation: DownloadCancellation,
    status: Callable[[str, str], None],
    patch: Patch | None = None,
) -> Path:
    if not canonical(release):
        raise ValueError("Unexpected update URL")
    name = patch.name if patch else release.filename
    expected = patch.checksum if patch else release.digest
    status("testing", "")
    speeds = _parallel(lambda source: _speed(asset_url(source, release.tag, name)), cancellation)
    log.info("Update transfer probes (bytes/s): %s", speeds)
    sources = sorted(_PREFIXES, key=lambda s: (speeds.get(s, 0), s == release.source), reverse=True)
    for i, source in enumerate(sources):
        cancellation.check()
        asset = replace(
            release,
            source=source,
            filename=name,
            digest=expected,
            download_url=asset_url(source, release.tag, name),
        )
        cancellation.source = source
        log.info("Downloading %s from %s", name, source)
        status("patch" if patch else "full", source)
        try:
            path = download_release(asset, destination, progress, cancellation)
            if patch:
                with zipfile.ZipFile(path) as archive:
                    if archive.comment != patch.base.encode("ascii"):
                        raise zipfile.BadZipFile("Different base inventory")
            return path
        except DownloadCancelledError:
            raise
        except (OSError, HTTPException, zipfile.BadZipFile, ValueError) as exc:
            cancellation.check()
            if i or local_failure(exc):
                log.warning("Transfer stopped: source=%s asset=%s reason=%s", source, name, exc)
                raise
            log.warning("Download from %s failed, trying other mirror: %s", source, exc)
    raise OSError("No update mirrors")
