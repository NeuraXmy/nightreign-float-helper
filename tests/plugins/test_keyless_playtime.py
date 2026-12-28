from __future__ import annotations

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtNetwork import QNetworkReply, QNetworkRequest

from nightreign_overlay.plugins.p2p_latency.models import P2PPeer
from nightreign_overlay.plugins.p2p_latency.playtime import MAX_PAGE_BYTES, PlaytimeService
from nightreign_overlay.plugins.p2p_latency.public_playtime import parse_games_playtime, parse_public_playtime

TARGET = "76561198000000002"
GAMES = b'<script>var g_rgGames = [{"appid":2622380,"hours_forever":"1,234.5"}];</script>'


def profile(hours="12.5", app="2622380") -> bytes:
    return (
        f'<div class="recent_game"><div class="game_info"><a href="https://steamcommunity.com/app/{app}/">Game</a>'
        f'<div class="game_info_details">{hours} hrs on record</div></div></div>'
    ).encode()


@pytest.mark.parametrize(("hours", "minutes"), [("12.5", 750), ("1,234.5", 74070), ("0", 0), ("0.1", 6)])
def test_public_profile_total_playtime(hours, minutes):
    assert parse_public_playtime(profile(hours)) == minutes


@pytest.mark.parametrize(
    "page", [b"Private profile", b"Please log in", b"Rate limited", profile(app="1245620"), profile() * 2]
)
def test_unavailable_or_ambiguous_never_means_zero(page):
    assert parse_public_playtime(page) is None


def test_other_games_cannot_supply_nightreign_hours():
    assert parse_public_playtime(profile("400", "1245620") + profile("12.5")) == 750


def test_localized_profile_and_games_list_totals():
    assert (
        parse_public_playtime(profile().replace(b"12.5 hrs on record", "总时数 859 小时".encode())) == 51540
    )
    assert parse_games_playtime(GAMES) == 74070
    assert parse_games_playtime(GAMES.replace(b"hours_forever", b"hours")) is None
    assert parse_games_playtime(GAMES.replace(b"2622380", b"1245620")) is None


def test_direct_profile_miss_reads_games_list(service):
    service.set_peers([peer()])
    service.set_enabled(True)
    service._network.replies[0].complete(profile(app="1245620"))
    assert service.results[TARGET].state == "loading"
    games = service._network.replies[1]
    assert games.request.url().path().endswith("/games/")
    games.complete(GAMES)
    assert service.results[TARGET].minutes == 74070


def test_browser_profile_miss_reads_games_list(service, monkeypatch):
    jobs = []

    class Browser(QObject):
        finished = pyqtSignal(bytes, str)

        def start(self, executable, target, *, games=False):
            jobs.append((self, games))

    monkeypatch.setattr("nightreign_overlay.plugins.p2p_latency.playtime.BrowserPage", Browser)
    service._browser = "browser"
    service.set_peers([peer()])
    service.set_enabled(True)
    service._network.replies[0].complete(b"", failed=True)
    assert jobs[0][1] is False
    jobs[0][0].finished.emit(profile(app="1245620"), "")
    assert jobs[1][1] is True
    jobs[1][0].finished.emit(GAMES, "")
    assert service.results[TARGET].minutes == 74070


class Reply(QObject):
    readyRead = pyqtSignal()
    finished = pyqtSignal()
    sslErrors = pyqtSignal(list)
    encrypted = pyqtSignal()

    def __init__(self, request, parent):
        super().__init__(parent)
        self.request = request
        self.data = b""
        self.aborted = False
        self.failed = False

    def read(self, size):
        if not self.data:
            return None  # Real PyQt QNetworkReply returns None for some EOF reads.
        result, self.data = self.data[:size], self.data[size:]
        return result

    def error(self):
        return (
            QNetworkReply.NetworkError.OperationCanceledError
            if self.aborted or self.failed
            else QNetworkReply.NetworkError.NoError
        )

    def errorString(self):
        return "test error"

    def attribute(self, key):
        assert key == QNetworkRequest.Attribute.HttpStatusCodeAttribute
        return None if self.failed else 200

    def abort(self):
        if not self.aborted:
            self.aborted = True
            self.finished.emit()

    def complete(self, data, *, failed=False):
        self.data, self.failed = data, failed
        self.readyRead.emit()
        if not self.aborted:
            self.finished.emit()


class Network(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self.replies = []

    def get(self, request):
        reply = Reply(request, self)
        self.replies.append(reply)
        return reply


@pytest.fixture
def service(qapp, monkeypatch):
    monkeypatch.setattr("nightreign_overlay.plugins.p2p_latency.playtime.installed_browser", lambda: None)
    monkeypatch.setattr("nightreign_overlay.plugins.p2p_latency.playtime.QNetworkAccessManager", Network)
    now = [0.0]
    instance = PlaytimeService(clock=lambda: now[0])
    instance.now = now
    yield instance
    instance.stop()
    instance.deleteLater()


def peer(target=TARGET):
    return P2PPeer(target, "Someone", 30, 0.99, "messages", "connected")


def test_disabled_sends_nothing_and_request_is_anonymous(service):
    service.set_peers([peer()])
    assert not service._network.replies
    service.set_enabled(True)
    request = service._network.replies[0].request
    assert request.url().toString() == f"https://steamcommunity.com/profiles/{TARGET}/?l=english"
    assert (
        request.attribute(QNetworkRequest.Attribute.CookieLoadControlAttribute)
        == QNetworkRequest.LoadControl.Manual
    )
    assert (
        request.attribute(QNetworkRequest.Attribute.CookieSaveControlAttribute)
        == QNetworkRequest.LoadControl.Manual
    )
    service._network.replies[0].complete(profile())
    assert service.results[TARGET].minutes == 750
    service.set_enabled(False)
    assert service.results == {} and not service.timer.isActive()


def test_concurrency_cache_and_missing_data_retry(service):
    service.set_peers([peer(str(int(TARGET) + n)) for n in range(3)])
    service.set_enabled(True)
    assert len(service._network.replies) == 2
    service._network.replies[0].complete(b"private")
    assert service.results[TARGET].state == "unavailable"
    assert len(service._network.replies) == 3
    service._query()
    assert len(service._network.replies) == 3
    for reply in service._network.replies[1:]:
        reply.complete(profile())
    service.now[0] = 301
    service._query()
    assert len(service._network.replies) == 4


@pytest.mark.parametrize("action", ["disable", "leave"])
def test_cancel_and_late_completion_do_not_resurrect_results(service, action):
    service.set_peers([peer()])
    service.set_enabled(True)
    reply = service._network.replies[0]
    if action == "disable":
        service.set_enabled(False)
    else:
        service.set_peers([])
    assert reply.aborted
    reply.complete(profile())
    assert service.results == {}


def test_http_failure_and_response_limit_stay_unavailable(service):
    service.set_peers([peer()])
    service.set_enabled(True)
    service._network.replies[-1].complete(profile(), failed=True)
    assert service.results[TARGET].state == "unavailable"
    service.now[0] = 301
    service._query()
    reply = service._network.replies[-1]
    reply.complete(b"x" * (MAX_PAGE_BYTES + 100))
    assert reply.aborted and service.results[TARGET].minutes is None


def test_connection_reset_retries_early_once(service, caplog, monkeypatch):
    service.set_peers([peer()])
    service.set_enabled(True)
    for now, interval in [(0, 30), (30, 300)]:
        reply = service._network.replies[-1]
        monkeypatch.setattr(reply, "error", lambda: QNetworkReply.NetworkError.RemoteHostClosedError)
        with caplog.at_level("INFO"):
            reply.complete(b"")
        assert f"reason=RemoteHostClosedError retry_after={interval}s" in caplog.text
        service.now[0] = now + interval - 1
        service._query()
        assert service._network.replies[-1] is reply
        service.now[0] += 1
        service._query()
        assert service._network.replies[-1] is not reply
    service._network.replies[-1].complete(profile())
    assert service.results[TARGET].minutes == 750


def test_invalid_steam_ids_never_become_urls(service):
    service.set_peers([peer("123"), peer("../../profiles/123")])
    service.set_enabled(True)
    assert not service._network.replies


@pytest.mark.parametrize("action", ["success", "leave", "stop"])
def test_browser_fallback_is_serial_and_ignores_cancelled_results(service, monkeypatch, action):
    jobs = []

    class Browser(QObject):
        finished = pyqtSignal(bytes, str)

        def start(self, executable, target, *, games=False):
            self.target = target
            self.games = games
            self.cancelled = False
            jobs.append(self)

        def abort(self):
            self.cancelled = True

    monkeypatch.setattr("nightreign_overlay.plugins.p2p_latency.playtime.BrowserPage", Browser)
    service._browser = "browser"
    second = str(int(TARGET) + 1)
    service.set_peers([peer(), peer(second)])
    service.set_enabled(True)
    for reply in service._network.replies:
        monkeypatch.setattr(reply, "error", lambda: QNetworkReply.NetworkError.RemoteHostClosedError)
        reply.complete(b"")
    assert len(jobs) == 1 and jobs[0].target == TARGET
    if action == "leave":
        service.set_peers([peer(second)])
    elif action == "stop":
        service.stop()
    assert jobs[0].cancelled == (action != "success")
    jobs[0].finished.emit(profile("340"), "")
    if action == "stop":
        assert len(jobs) == 1 and not service.results
        return
    assert len(jobs) == 2 and jobs[1].target == second
    jobs[1].finished.emit(profile("20"), "")
    if action == "success":
        assert service.results[TARGET].minutes == 20400
    else:
        assert TARGET not in service.results
    assert service.results[second].minutes == 1200
    service._query()
    assert len(service._network.replies) == 2


def test_browser_start_failure_cleans_profile(qapp, tmp_path):
    from pathlib import Path

    from PyQt6.QtTest import QSignalSpy

    from nightreign_overlay.core.steam_public_browser import BrowserPage

    job = BrowserPage(qapp)
    profile_dir = Path(job.profile.path())
    finished = QSignalSpy(job.finished)
    job.start(str(tmp_path / "missing-browser"), TARGET)
    assert finished or finished.wait(2000)
    assert list(finished[0]) == [b"", "browser_start_failed"]
    assert not profile_dir.exists()


@pytest.mark.parametrize("code", [0, 23])
def test_real_process_stderr_is_bounded_and_separate_from_dom(service, monkeypatch, code):
    import sys

    from PyQt6.QtCore import QProcess
    from PyQt6.QtTest import QSignalSpy

    from nightreign_overlay.core import steam_public_browser
    from nightreign_overlay.plugins.p2p_latency import playtime

    events = []

    def collect(kind, **fields):
        events.append({"event": kind, **fields})

    monkeypatch.setattr(playtime, "event", collect)
    monkeypatch.setattr(steam_public_browser, "event", collect)
    script = (
        "import sys\n"
        "print('Access denied: administrator', file=sys.stderr)\n"
        "print('Cookie: private-value', file=sys.stderr)\n"
        "print(r'C:\\Users\\private-user\\temp', file=sys.stderr)\n"
        f"print('https://steamcommunity.com/profiles/{TARGET}/', file=sys.stderr)\n"
        "print('x'*200000, file=sys.stderr)\n"
        "print('This profile is private. Hidden-name')\n"
        f"sys.exit({code})"
    )

    class TestProcess(QProcess):
        def start(self, program, arguments):
            assert "--dump-dom" in arguments
            super().start(sys.executable, ["-c", script])

    monkeypatch.setattr(steam_public_browser, "QProcess", TestProcess)
    monkeypatch.setattr(steam_public_browser, "process_elevated", lambda _pid: False)
    service._browser = "msedge.exe"
    service.set_peers([peer()])
    service.set_enabled(True)
    reply = service._network.replies[0]
    reply.complete(b"", failed=True)
    job = service._browser_job
    finished = QSignalSpy(job.finished)
    assert finished or finished.wait(5000)
    assert len(finished) == 1
    assert len({row["request"] for row in events}) == 1
    assert [row["event"] for row in events] == [
        "playtime_start",
        "playtime_direct",
        "browser_start",
        "browser_started",
        "browser_exit",
        "playtime_result",
    ]
    assert events[1]["browser_queued"] and events[1]["error"] == "OperationCanceledError"
    exit_event = events[-2]
    assert exit_event["exit_code"] == code and exit_event["child_pid"] > 0
    assert exit_event["stderr_bytes"] > 200000 and exit_event["stderr_truncated"]
    assert "administrator" in exit_event["stderr"] and len(exit_event["stderr"]) <= 1024
    for private in (TARGET, "Hidden-name", "private-user", "private-value", "steamcommunity.com"):
        assert private not in str(events)
    if code:
        assert events[-1]["reason"] == "browser_load_failed"
        assert finished[0][0] == b""
    else:
        assert events[-1]["markers"] == ["private"]
        assert finished[0][0].strip() == b"This profile is private. Hidden-name"


def test_ssl_diagnostics_preserve_error_without_browser_or_profile(service, monkeypatch):
    from PyQt6.QtNetwork import QSslError

    from nightreign_overlay.plugins.p2p_latency import playtime

    events = {}
    monkeypatch.setattr(playtime, "event", lambda kind, **fields: events.update({kind: fields}))
    service._browser = "msedge.exe"
    service.set_peers([peer()])
    service.set_enabled(True)
    reply = service._network.replies[0]
    reply.sslErrors.emit([QSslError(QSslError.SslError.CertificateExpired)])
    monkeypatch.setattr(reply, "error", lambda: QNetworkReply.NetworkError.SslHandshakeFailedError)
    monkeypatch.setattr(reply, "errorString", lambda: f"handshake failed https://example.com/{TARGET}")
    reply.complete(b"", failed=True)
    assert events["playtime_ssl_errors"]["errors"] == ["CertificateExpired"]
    assert events["playtime_direct"]["message"] == "handshake failed <redacted>"
    assert not events["playtime_direct"]["browser_queued"]
    assert events["playtime_result"]["reason"] == "SslHandshakeFailedError"


def test_elevated_browser_route_captures_output_and_cleans_up(qapp, monkeypatch):
    import os
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows process handles required")

    import _winapi
    import subprocess
    from pathlib import Path

    from PyQt6.QtTest import QSignalSpy

    from nightreign_overlay.core import steam_public_browser
    from nightreign_overlay.platforms import windows_unelevated

    events = {}
    monkeypatch.setattr(steam_public_browser, "event", lambda kind, **fields: events.update({kind: fields}))
    real_launch = windows_unelevated._launch
    elevated = steam_public_browser.process_elevated(os.getpid())
    if not elevated:
        monkeypatch.setattr(steam_public_browser, "process_elevated", lambda pid: pid == os.getpid())

    def launch(executable, args, startup):
        assert "--dump-dom" in args
        assert any(arg.startswith("--user-data-dir=") for arg in args)
        args = ["-c", "import sys; print('diagnostic', file=sys.stderr); print('page')"]
        if elevated:
            return real_launch(executable, args, startup)
        # Exercise the same real pipe handles and lifecycle on a standard-user runner.
        redirects = subprocess.STARTUPINFO(
            dwFlags=startup.flags,
            wShowWindow=startup.show,
            hStdInput=startup.stdin,
            hStdOutput=startup.stdout,
            hStdError=startup.stderr,
        )
        command = subprocess.list2cmdline([executable, *args])
        process, thread, pid, _ = _winapi.CreateProcess(
            executable,
            command,
            None,
            None,
            True,
            _winapi.CREATE_NO_WINDOW,
            None,
            None,
            redirects,
        )
        _winapi.CloseHandle(thread)
        return process, pid

    monkeypatch.setattr(windows_unelevated, "_launch", launch)
    job = steam_public_browser.BrowserPage(qapp)
    profile = Path(job.profile.path())
    finished = QSignalSpy(job.finished)
    job.start(sys._base_executable, TARGET)
    assert finished or finished.wait(5000)
    assert list(finished[0]) == [b"page\r\n", ""]
    assert events["browser_start"]["parent_elevated"] is True
    assert events["browser_started"]["child_elevated"] is False
    assert events["browser_exit"]["stderr"] == "diagnostic"
    assert not profile.exists()


@pytest.mark.parametrize("body", [profile(), b""])
def test_real_qt_network_completion_after_ready_read(qapp, monkeypatch, body):
    """Exercise Qt's real response/EOF behavior without contacting Steam."""
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from PyQt6.QtCore import QUrl
    from PyQt6.QtNetwork import QNetworkAccessManager

    from tests.support.qt import process_events

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class LocalNetwork(QNetworkAccessManager):
        def get(self, request):
            local = QNetworkRequest(request)
            local.setUrl(QUrl(f"http://127.0.0.1:{server.server_port}/"))
            return super().get(local)

    monkeypatch.setattr("nightreign_overlay.plugins.p2p_latency.playtime.QNetworkAccessManager", LocalNetwork)
    instance = PlaytimeService()
    try:
        instance.set_peers([peer()])
        instance.set_enabled(True)
        until = time.monotonic() + 4
        while instance.results[TARGET].state == "loading" and time.monotonic() < until:
            process_events(20)
        assert instance.results[TARGET].state == ("available" if body else "unavailable")
        assert instance.results[TARGET].minutes == (750 if body else None)
        assert not instance._pending
    finally:
        instance.stop()
        instance.deleteLater()
        server.shutdown()
        server.server_close()
        thread.join(2)
