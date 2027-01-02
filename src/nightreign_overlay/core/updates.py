"""Public release metadata and downloads; no GUI or credentials in the client."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path
from queue import Empty, Queue
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from nightreign_overlay.core.log import get_logger
from nightreign_overlay.core.runtime_diagnostics import event
from nightreign_overlay.meta import CNB_REPO, GITHUB_REPO

CHECK_TIMEOUT = 10.0
REPOSITORIES = {"github": GITHUB_REPO, "cnb": CNB_REPO}
SOURCE_NAMES = {"github": "GitHub", "cnb": "CNB"}
log = get_logger(__name__)


def stable_version(tag: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag)
    return tuple(map(int, match.groups())) if match else None


def is_newer(tag: str, current: str) -> bool:
    target = stable_version(tag)
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)(.*)", current)
    if target is None or match is None:
        return False
    installed = tuple(map(int, match.groups()[:3]))
    prerelease = re.match(r"[-.]?(?:dev|alpha|beta|preview|pre|rc|a|b)", match.group(4), re.IGNORECASE)
    return target > installed or (target == installed and prerelease is not None)


@dataclass(frozen=True)
class Release:
    tag: str
    body: str
    source: str
    download_url: str
    filename: str
    limited_history: bool = False
    body_is_html: bool = False
    digest: str = ""
    patches: dict[str, str] = field(default_factory=dict, hash=False)

    @property
    def page_url(self) -> str:
        if self.source == "cnb":
            return f"https://cnb.cool/{CNB_REPO}/-/releases"
        return f"https://{self.source}.com/{REPOSITORIES[self.source]}/releases"


def _patches(assets: list, tag: str, runtime: dict) -> dict[str, str]:
    result = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name") or ""
        if not isinstance(name, str) or not re.fullmatch(
            rf"patch-v?[0-9]+[.][0-9]+[.][0-9]+-to-{re.escape(tag)}[.]zip", name
        ):
            continue
        try:
            full_size = int(runtime.get("size") or 0)
            if full_size and int(asset.get("size") or 0) >= 0.7 * full_size:
                continue
        except (TypeError, ValueError):
            continue
        checksum = asset.get("digest") or asset.get("hash_value") or ""
        if checksum:
            if not isinstance(checksum, str) or not re.fullmatch("(sha256:)?[0-9a-f]{64}", checksum):
                continue
            checksum = "sha256:" + checksum.removeprefix("sha256:")
        result[name] = checksum
    return result


class _NextDataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.active = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            self.active = True

    def handle_endtag(self, tag) -> None:
        if tag == "script":
            self.active = False

    def handle_data(self, data) -> None:
        if self.active:
            self.parts.append(data)


def fetch_cnb_releases(deadline: float) -> list[Release]:
    """CNB's API requires authentication; its public page embeds release metadata."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Release check timed out")
    request = Request(
        f"https://cnb.cool/{CNB_REPO}/-/releases",
        headers={"User-Agent": "NightreignOverlayHelper", "Accept": "text/html"},
    )
    with urlopen(request, timeout=remaining) as response:
        payload = response.read(8 * 1024 * 1024 + 1)
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError("Release metadata too large")
    parser = _NextDataParser()
    parser.feed(payload.decode("utf-8"))
    data = json.loads("".join(parser.parts))
    info = data["props"]["pageProps"]["initialState"]["slug"]["repo"]["index"]["releasesInfo"]
    items = info["releases"]
    if not isinstance(items, list):
        raise ValueError("Invalid CNB release response")
    releases = []
    for item in items:
        tag = item.get("tag_ref", "").removeprefix("refs/tags/")
        version = stable_version(tag)
        if item.get("is_draft") or item.get("is_prerelease") or version is None or version < (1, 0, 1):
            continue
        filename = f"nightreign-overlay-helper-{tag}-windows-x64.zip"
        asset = next((a for a in (item.get("assets") or []) if a.get("name") == filename), {})
        path = asset.get("path", "")
        expected = f"/{CNB_REPO}/-/releases/download/{tag}/{filename}"
        url = "https://cnb.cool" + path if path == expected else ""
        checksum = asset.get("hash_value") or ""
        releases.append(
            Release(
                tag,
                item.get("body") or "",
                "cnb",
                url,
                filename,
                digest="sha256:" + checksum if re.fullmatch("[0-9a-f]{64}", checksum) else "",
                patches=_patches(item.get("assets") or [], tag, asset),
                limited_history=info.get("release_count", len(items)) > len(items),
            )
        )
    return sorted(releases, key=lambda r: stable_version(r.tag), reverse=True)


def fetch_github_feed(deadline: float) -> list[Release]:
    """The public Atom feed remains available when the anonymous API is rate limited.

    GitHub exposes only recent releases in this feed, so tell the history UI that
    it must also offer the full release history link.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Release check timed out")
    request = Request(
        f"https://github.com/{GITHUB_REPO}/releases.atom",
        headers={"User-Agent": "NightreignOverlayHelper", "Accept": "application/atom+xml"},
    )
    with urlopen(request, timeout=remaining) as response:
        payload = response.read(8 * 1024 * 1024 + 1)
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError("Release metadata too large")
    root = ElementTree.fromstring(payload)
    namespace = {"atom": "http://www.w3.org/2005/Atom"}
    releases = []
    for entry in root.findall("atom:entry", namespace):
        # GitHub titles can be arbitrary; the stable release tag is in its link.
        link = entry.find("atom:link[@rel='alternate']", namespace)
        if link is None:
            continue
        prefix = f"https://github.com/{GITHUB_REPO}/releases/tag/"
        url = link.get("href", "")
        if not url.startswith(prefix):
            continue
        tag = url.removeprefix(prefix)
        version = stable_version(tag)
        if version is None or version < (1, 0, 1):
            continue
        filename = f"nightreign-overlay-helper-{tag}-windows-x64.zip"
        body = entry.findtext("atom:content", "", namespace)
        download = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/{filename}"
        releases.append(
            Release(tag, body, "github", download, filename, limited_history=True, body_is_html=True)
        )
    return sorted(releases, key=lambda r: stable_version(r.tag), reverse=True)


def fetch_releases(source: str, deadline: float) -> list[Release]:
    if source == "cnb":
        return fetch_cnb_releases(deadline)
    if source != "github":
        raise ValueError(f"Unknown update source: {source}")
    try:
        return _fetch_github_releases(deadline)
    except HTTPError as error:
        if error.code not in (403, 429):
            raise
        log.debug("GitHub API returned HTTP %s; trying the public release feed", error.code)
        return fetch_github_feed(deadline)


def _fetch_github_releases(deadline: float) -> list[Release]:
    releases = []
    page = 1
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Release check timed out")
        request = Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=100&page={page}",
            headers={"User-Agent": "NightreignOverlayHelper", "Accept": "application/json"},
        )
        with urlopen(request, timeout=remaining) as response:
            # Bound metadata memory use as well as request duration.
            payload = response.read(8 * 1024 * 1024 + 1)
        if len(payload) > 8 * 1024 * 1024:
            raise ValueError("Release metadata too large")
        items = json.loads(payload)
        if not isinstance(items, list):
            raise ValueError("Invalid release response")
        for item in items:
            tag = item.get("tag_name", "")
            version = stable_version(tag)
            if item.get("draft") or item.get("prerelease") or version is None or version < (1, 0, 1):
                continue
            filename = f"nightreign-overlay-helper-{tag}-windows-x64.zip"
            assets = item.get("assets") or []
            assets = assets if isinstance(assets, list) else []
            asset = next((a for a in assets if isinstance(a, dict) and a.get("name") == filename), {})
            url = asset.get("browser_download_url") or ""
            if url and not url.startswith("https://"):
                url = ""
            digest = asset.get("digest")
            releases.append(
                Release(
                    tag,
                    item.get("body") or "",
                    "github",
                    url,
                    filename,
                    digest=digest or "",
                    patches=_patches(assets, tag, asset),
                )
            )
        if len(items) < 100:
            break
        page += 1
    releases.sort(key=lambda r: stable_version(r.tag), reverse=True)
    return releases


def check_releases(timeout: float = CHECK_TIMEOUT) -> list[Release]:
    """Probe all sources concurrently; choose newest, then GitHub on ties.

    Daemon network threads cannot delay process exit if an OS DNS call stalls.
    The coordinator never waits for them beyond the shared deadline.
    """
    deadline = time.monotonic() + timeout
    results: Queue = Queue()

    def probe(source: str) -> None:
        started = time.monotonic()
        event("update_probe", source=source)
        try:
            releases = fetch_releases(source, deadline)
            event(
                "update_response",
                source=source,
                releases=len(releases),
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            if releases:
                log.info("%s latest release: %s", SOURCE_NAMES[source], releases[0].tag)
            results.put((source, releases, "No stable releases since v1.0.1" if not releases else ""))
        except Exception as error:
            event(
                "update_probe_failed",
                source=source,
                error=type(error).__name__,
                code=getattr(error, "code", None),
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            log.debug("%s release check failed: %s", source.title(), error)
            results.put((source, None, str(error)))

    for source in REPOSITORIES:
        threading.Thread(target=probe, args=(source,), daemon=True).start()
    received = {}
    errors = dict.fromkeys(REPOSITORIES, "Timed out")
    while len(received) < len(REPOSITORIES):
        try:
            source, releases, error = results.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            break
        received[source] = releases
        errors[source] = error
    event("update_check_complete", timed_out=sorted(set(REPOSITORIES) - set(received)))
    available = [received[source] for source in REPOSITORIES if received.get(source)]
    if available:
        latest = max(
            available,
            key=lambda releases: (
                stable_version(releases[0].tag),
                bool(releases[0].download_url),
                releases[0].source == "github",
            ),
        )
        head = latest[0]
        for mirror in available:
            other = mirror[0]
            if other.tag != head.tag or other.filename != head.filename:
                continue
            patches = dict(head.patches)
            for name, checksum in other.patches.items():
                if not patches.get(name):
                    patches[name] = checksum
            head = replace(head, digest=head.digest or other.digest, patches=patches)
        return [head, *latest[1:]]
    raise ConnectionError("; ".join(f"{source.title()}: {error}" for source, error in errors.items()))


class DownloadCancelledError(Exception):
    """The user closed the download dialog."""


class DownloadCancellation:
    """Cooperative cancellation with socket shutdown to interrupt a blocked read."""

    def __init__(self) -> None:
        self.checksum = ""
        self.source = ""
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._response = None

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            # Never close the buffered response here: it can wait behind read().
            # Close only the unbuffered transport to interrupt Windows recv too.
            raw = getattr(getattr(self._response, "fp", None), "raw", None)
            connection = getattr(raw, "_sock", None)
            if connection is not None:
                with suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
                with suppress(OSError):
                    connection.close()
                if isinstance(raw, socket.SocketIO):
                    with suppress(OSError):
                        raw.close()

    def check(self) -> None:
        if self._cancelled.is_set():
            raise DownloadCancelledError()

    @contextmanager
    def open(self, request: Request):
        self.check()
        with urlopen(request, timeout=10) as response:
            with self._lock:
                self._response = response
            try:
                self.check()
                yield response
            except Exception:
                # Windows can report shutdown as a socket error instead of EOF.
                self.check()
                raise
            finally:
                with self._lock:
                    self._response = None


def download_release(
    release: Release,
    destination: Path,
    progress: Callable[[int, int], None] | None = None,
    cancellation: DownloadCancellation | None = None,
) -> Path:
    """Stream to a temporary file, preserving an existing destination on failure."""
    if not release.download_url:
        raise ValueError("No Windows ZIP attached to this release")
    temporary = None
    checksum = hashlib.sha256()
    cancellation = cancellation or DownloadCancellation()
    total = expected_size = 0
    started = time.monotonic()
    stage = "open"
    event("download_begin", source=release.source)
    try:
        cancellation.check()
        request = Request(release.download_url, headers={"User-Agent": "NightreignOverlayHelper"})
        with (
            cancellation.open(request) as response,
            tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".part", delete=False) as output,
        ):
            temporary = Path(output.name)
            if not getattr(response, "url", request.full_url).startswith("https://"):
                raise OSError("Insecure download redirect")
            stage = "transfer"
            expected = response.headers.get("Content-Length")
            expected_size = int(expected) if expected else 0
            total = 0
            if progress:
                progress(0, expected_size)
            while chunk := response.read(1024 * 1024):
                cancellation.check()
                checksum.update(chunk)
                output.write(chunk)
                total += len(chunk)
                if progress:
                    progress(total, expected_size)
            cancellation.check()
            if expected and total != int(expected):
                raise OSError("Incomplete download")
        stage = "validate"
        cancellation.checksum = checksum.hexdigest()
        if release.digest and release.digest != "sha256:" + cancellation.checksum:
            raise OSError("Release checksum mismatch")
        if not zipfile.is_zipfile(temporary):
            raise OSError("The download is not a ZIP archive")
        cancellation.check()
        stage = "replace"
        temporary.replace(destination)
        event(
            "download_complete",
            source=release.source,
            bytes=total,
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
    except Exception as error:
        event(
            "download_interrupted",
            stage=stage,
            error=type(error).__name__,
            bytes=total,
            expected=expected_size,
            code=getattr(error, "code", None) or getattr(error, "errno", None),
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        cancellation.check()
        raise
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove partial download %s", temporary, exc_info=True)
    return destination
