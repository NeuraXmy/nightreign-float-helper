"""Bounded anonymous public-profile queries; no API key or Steam login required."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from itertools import count

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from nightreign_overlay.core.runtime_diagnostics import event, snapshot_tls
from nightreign_overlay.core.steam import public_profile_url, valid_steam_id
from nightreign_overlay.core.steam_public_browser import (
    MAX_PAGE_BYTES,
    BrowserPage,
    diagnostic_message,
    installed_browser,
)

from .models import P2PPeer
from .public_playtime import parse_games_playtime, parse_public_playtime

logger = logging.getLogger(__name__)
_request_ids = count(1)
TRANSIENT_ERRORS = {
    QNetworkReply.NetworkError.RemoteHostClosedError,
    QNetworkReply.NetworkError.TimeoutError,
    QNetworkReply.NetworkError.OperationCanceledError,
    QNetworkReply.NetworkError.TemporaryNetworkFailureError,
}


@dataclass(frozen=True)
class PlaytimeResult:
    state: str
    minutes: int | None = None


class PlaytimeService(QObject):
    resultsChanged = pyqtSignal(object)
    requestFailed = pyqtSignal()

    def __init__(self, parent: QObject | None = None, *, clock=time.monotonic) -> None:
        super().__init__(parent)
        self.clock = clock
        self.enabled = False
        self._peers: set[str] = set()
        self.results: dict[str, PlaytimeResult] = {}
        self._cache: dict[str, tuple[float, PlaytimeResult]] = {}
        self._pending: dict[str, QNetworkReply] = {}
        self._network = QNetworkAccessManager(self)
        self._browser = installed_browser()
        self._waiting: dict[str, tuple[int, str, bool]] = {}
        self._browser_job: BrowserPage | None = None
        self._browser_target = ""
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(self._query)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if enabled:
            self.timer.start()
            self._query()
        else:
            self.stop()

    def stop(self) -> None:
        self.enabled = False
        self.timer.stop()
        for request_id, _, _ in self._waiting.values():
            event("browser_queue_cancelled", request=request_id)
        self._waiting.clear()
        self._cancel_browser()
        pending, self._pending = self._pending, {}
        for reply in pending.values():
            reply.abort()
        self.results.clear()
        self.resultsChanged.emit({})

    def set_peers(self, peers: list[P2PPeer]) -> None:
        self._peers = {peer.steam_id for peer in peers if valid_steam_id(peer.steam_id)}
        for target in self._waiting.keys() - self._peers:
            request_id, _, _ = self._waiting.pop(target)
            event("browser_queue_cancelled", request=request_id)
        if self._browser_target not in self._peers:
            self._cancel_browser()
        for target in set(self._pending) - self._peers:
            self._pending.pop(target).abort()
        self.results = {key: value for key, value in self.results.items() if key in self._peers}
        self.resultsChanged.emit(dict(self.results))
        self._query()

    def _query(self) -> None:
        if not self.enabled:
            return
        if self._waiting and not self._browser_job and self._browser:
            browser_target = next(iter(self._waiting))
            request_id, original_error, games = self._waiting.pop(browser_target)
            job = self._browser_job = BrowserPage(self)
            job.request_id = request_id
            self._browser_target = browser_target

            def finished(data: bytes, reason: str) -> None:
                active = self._browser_target == browser_target
                self._browser_job = None
                self._browser_target = ""
                if active:
                    minutes = None if reason else _parse(data, games)
                    if not reason and not games and minutes is None and _profile_has_activity(data):
                        self._waiting[browser_target] = request_id, original_error, True
                        self._query()
                        return
                    self._record(
                        browser_target, data, reason, request_id, minutes=minutes, transient=bool(reason)
                    )
                    logger.info(
                        "Steam playtime browser fallback: direct_error=%s state=%s",
                        original_error,
                        self.results[browser_target].state,
                    )
                self._query()

            job.finished.connect(finished)
            job.start(self._browser, browser_target, games=games)
        now = self.clock()
        for target in sorted(self._peers):
            if target in self._pending or target in self._waiting or target == self._browser_target:
                continue
            cached = self._cache.get(target)
            if cached and now < cached[0]:
                self.results[target] = cached[1]
            elif len(self._pending) + len(self._waiting) + bool(self._browser_job) < 2:
                self._start(target)
        self.resultsChanged.emit(dict(self.results))

    def _cancel_browser(self) -> None:
        if self._browser_job and self._browser_target:
            self._browser_target = ""
            self._browser_job.abort()

    def _record(
        self,
        target: str,
        data: bytes,
        reason: str,
        request_id: int,
        *,
        minutes: int | None = None,
        transient: bool = False,
    ) -> None:
        markers = []
        if not reason:
            reason = "no_matching_playtime"
            if minutes is None:
                markers = _page_markers(data)
        previous = self._cache.get(target)
        if minutes is None:
            result = PlaytimeResult("unavailable")
            ttl = 30 if transient and (not previous or previous[1].state == "available") else 300
            logger.info("Steam playtime unavailable: reason=%s retry_after=%ds", reason, ttl)
            if ttl == 30:
                self.requestFailed.emit()
        else:
            result = PlaytimeResult("available", minutes)
            ttl = 600
        event(
            "playtime_result",
            request=request_id,
            state=result.state,
            retry_after_s=ttl,
            reason=reason if minutes is None else "",
            markers=markers,
        )
        self._cache[target] = (self.clock() + ttl, result)
        while len(self._cache) > 64:
            del self._cache[next(iter(self._cache))]
        self.results[target] = result

    def _start(self, target: str, *, request_id: int | None = None, games: bool = False) -> None:
        request = QNetworkRequest(QUrl(public_profile_url(target, games=games) or ""))
        request.setTransferTimeout(10_000)
        request.setRawHeader(b"Accept-Language", b"en-US,en;q=0.8")
        request.setRawHeader(b"User-Agent", b"NightreignOverlayHelper/1.0")
        request.setAttribute(
            QNetworkRequest.Attribute.CookieLoadControlAttribute, QNetworkRequest.LoadControl.Manual
        )
        request.setAttribute(
            QNetworkRequest.Attribute.CookieSaveControlAttribute, QNetworkRequest.LoadControl.Manual
        )
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy,
        )
        if request_id is None:
            request_id = next(_request_ids)
        event(
            "playtime_start",
            request=request_id,
            page="games" if games else "profile",
            browser_available=bool(self._browser),
            timeout_ms=10_000,
        )
        snapshot_tls("before_get")
        started = time.monotonic()
        reply = self._network.get(request)
        snapshot_tls("after_get")
        self._pending[target] = reply
        self.results[target] = PlaytimeResult("loading")
        data = bytearray()
        oversized = False
        deadline = QTimer(reply)
        deadline.setSingleShot(True)
        timed_out = False

        def timeout() -> None:
            nonlocal timed_out
            timed_out = True
            reply.abort()

        deadline.timeout.connect(timeout)

        def ssl_errors(errors) -> None:
            event("playtime_ssl_errors", request=request_id, errors=[e.error().name for e in errors[:8]])
            snapshot_tls("ssl_errors")

        reply.sslErrors.connect(ssl_errors)
        reply.encrypted.connect(lambda: snapshot_tls("encrypted"))

        def read() -> None:
            nonlocal oversized
            if oversized:
                return
            # PyQt can return None at EOF, including the final finished callback
            # after readyRead already consumed the entire response.
            chunk = reply.read(MAX_PAGE_BYTES + 1 - len(data))
            if chunk:
                data.extend(bytes(chunk))
            if len(data) > MAX_PAGE_BYTES:
                oversized = True
                reply.abort()

        def finish() -> None:
            deadline.stop()
            read()
            active = self._pending.get(target) is reply
            error = reply.error()
            fallback = active and not oversized and error in TRANSIENT_ERRORS and bool(self._browser)
            event(
                "playtime_direct",
                request=request_id,
                page="games" if games else "profile",
                active=active,
                error=error.name,
                message=diagnostic_message(reply.errorString())
                if error != QNetworkReply.NetworkError.NoError
                else "",
                http_status=reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute),
                elapsed_ms=round((time.monotonic() - started) * 1000),
                bytes_read=len(data),
                deadline=timed_out,
                oversized=oversized,
                browser_queued=fallback,
            )
            snapshot_tls("first_reply")
            if active:
                del self._pending[target]
                if oversized:
                    self._record(target, b"", "page_too_large", request_id)
                elif fallback:
                    self._waiting[target] = request_id, error.name, games
                else:
                    body = bytes(data)
                    success = error == QNetworkReply.NetworkError.NoError
                    minutes = _parse(body, games) if success else None
                    if success and not games and minutes is None and _profile_has_activity(body):
                        self._start(target, request_id=request_id, games=True)
                    else:
                        self._record(
                            target,
                            body,
                            "" if success else error.name,
                            request_id,
                            minutes=minutes,
                            transient=error in TRANSIENT_ERRORS,
                        )
                self._query()
            reply.deleteLater()

        reply.readyRead.connect(read)
        reply.finished.connect(finish)
        deadline.start(10_000)


def _parse(data: bytes, games: bool) -> int | None:
    try:
        return parse_games_playtime(data) if games else parse_public_playtime(data)
    except ValueError:
        return None


def _profile_has_activity(data: bytes) -> bool:
    return any(marker in data for marker in (b"recent_game", b"profile_gamecount", b"profile_content"))


def _page_markers(data: bytes) -> list[str]:
    """Only retain fixed labels, never the profile, title or response text."""
    if not data:
        return ["empty"]
    sample = data[: 256 * 1024].lower()
    indicators = {
        "browser_error": b"chrome-error://",
        "network_error": b"net::err_",
        "private": b"this profile is private",
        "rate_limit": b"too many requests",
        "steam_error": b"error_ctn",
        "recent_game": b"recent_game",
        "nightreign": b"/app/2622380",
        "hours": b"on record",
    }
    return [label for label, marker in indicators.items() if marker in sample]
