"""The HTTP front: routes, wire limits, JSON answers and the process entry point.

One request per connection (every answer closes it), a bounded number of
connections at once, and nothing from a request ever reaches the log: each
request is logged as its route name, status and duration.
"""

from __future__ import annotations

import http.server
import os
import re
import signal
import socket
import sys
import threading
import time
import typing

from . import __version__, config, logs, protocol, supervisor
from .protocol import ApiError

JOB_RE = re.compile(r"/v1/jobs/([^/]+)")
RESULT_RE = re.compile(r"/v1/jobs/([^/]+)/result")
CANCEL_RE = re.compile(r"/v1/jobs/([^/]+)/cancel")
MAX_CANCEL_BODY = 1024
LINGER_BYTES = 1024 * 1024
LINGER_SECONDS = 1.0
LINGER_TOTAL_SECONDS = 30.0
SOCKET_TIMEOUT_SECONDS = 60
LOGGED_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
SEND_ERROR_CODES = {
    400: "invalid_request",
    408: "request_timeout",
    414: "uri_too_long",
    431: "headers_too_large",
    501: "not_implemented",
    505: "http_version_not_supported",
}


class _Disconnected(Exception):
    """The client went away before sending its whole body."""


def route(method: str, path: str) -> tuple[str, str | None]:
    """The route name and job id for a request line, or ApiError."""
    if "?" in path or "#" in path:
        raise ApiError(400, "invalid_request")
    if path == "/health":
        allowed, name, job_id = "GET", "health", None
    elif path == "/v1/jobs":
        allowed, name, job_id = "POST", "submit", None
    elif match := RESULT_RE.fullmatch(path):
        allowed, name, job_id = "GET", "result", match.group(1)
    elif match := CANCEL_RE.fullmatch(path):
        allowed, name, job_id = "POST", "cancel", match.group(1)
    elif match := JOB_RE.fullmatch(path):
        allowed, name, job_id = "GET", "job", match.group(1)
    else:
        raise ApiError(404, "not_found")
    if method != allowed:
        raise ApiError(405, "method_not_allowed")
    return name, job_id


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "geometry-worker"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_SECONDS

    @property
    def worker(self) -> "WorkerServer":
        return typing.cast(WorkerServer, self.server)

    # --- one request -------------------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_GET

    def _dispatch(self) -> None:
        self.close_connection = True
        self._started = time.monotonic()
        self._body_read = False
        self._route = "unknown"
        try:
            name, job_id = route(self.command, self.path)
            self._route = name
            if name == "health":
                self._answer(200, {"status": "ok", "version": __version__})
            elif name == "submit":
                self._submit()
            elif name == "job":
                self._answer(200, self.worker.supervisor.info(job_id or ""))
            elif name == "result":
                self._result(job_id or "")
            else:
                self._cancel(job_id or "")
        except ApiError as error:
            self._answer(error.status, {"error": error.code})
        except _Disconnected:
            self._log_request(499)
        except (ConnectionError, TimeoutError):
            self._log_request(499)

    def _submit(self) -> None:
        # One submission at a time holds the worker's slot, from before its
        # body is read until its job is handed over or it fails: any other is
        # answered busy at once, unread, so one request body at most is held.
        worker = self.worker
        if not worker.reserve_submission():
            raise ApiError(409, "busy")
        try:
            sup = worker.supervisor
            if sup.busy():
                raise ApiError(409, "busy")
            body = self._read_body(protocol.MAX_REQUEST_BYTES)
            request = protocol.parse_job_request(body)
            del body
            info = sup.submit(request)
        finally:
            worker.release_submission()
        self._answer(202, info)

    def _result(self, job_id: str) -> None:
        with self.worker.supervisor.result(job_id) as view:
            self._log_request(200)
            self._send_head(200, view.length)
            for chunk in view.chunks():
                self.wfile.write(chunk)
            self.wfile.flush()

    def _cancel(self, job_id: str) -> None:
        body = self._read_body(MAX_CANCEL_BODY)
        if body.strip():
            try:
                document = protocol.loads_strict(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise ApiError(400, "invalid_json") from None
            if document != {}:
                raise ApiError(400, "invalid_request")
        self._answer(200, self.worker.supervisor.cancel(job_id))

    # --- reading and writing ------------------------------------------------------

    def _read_body(self, limit: int) -> bytes:
        if self.headers.get("Transfer-Encoding") is not None:
            raise ApiError(400, "invalid_request")
        values = self.headers.get_all("Content-Length") or []
        if not values:
            raise ApiError(400, "length_required")
        value = values[0].strip()
        if len(values) != 1 or not value.isascii() or not value.isdigit() or len(value) > 12:
            raise ApiError(400, "invalid_request")
        length = int(value)
        if length > limit:
            raise ApiError(413, "request_too_large")
        chunks = []
        remaining = length
        while remaining:
            chunk = self.rfile.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise _Disconnected()
            chunks.append(chunk)
            remaining -= len(chunk)
        self._body_read = True
        return b"".join(chunks)

    def _answer(self, status: int, document: dict) -> None:
        data = protocol.dumps(document)
        self._log_request(status)
        self._send_head(status, len(data))
        if self.command != "HEAD":
            self.wfile.write(data)
        self.wfile.flush()
        self._linger_if_unread()

    def _send_head(self, status: int, length: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()

    def _linger_if_unread(self) -> None:
        """Read and drop an unread body before closing, never keeping it.

        Closing a socket with unread data resets the connection, and a reset
        can destroy the answer before the client reads it. A body answered
        before it was read (busy, say) is dropped chunk by chunk: exactly its
        declared length when that is valid (nothing for 0), otherwise (no
        Content-Length, an invalid one, one over the request limit, or a
        Transfer-Encoding) at most LINGER_BYTES. Reading also stops at the
        end of the stream, after LINGER_SECONDS without data and after
        LINGER_TOTAL_SECONDS in all. It goes through rfile, so what the
        header parser has already buffered counts too.
        """
        if getattr(self, "_body_read", False):
            return
        declared = self._declared_length()
        remaining = LINGER_BYTES if declared is None else declared
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(LINGER_SECONDS)
            deadline = time.monotonic() + LINGER_TOTAL_SECONDS
            while remaining > 0 and time.monotonic() < deadline:
                chunk = self.rfile.read1(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _declared_length(self) -> int | None:
        """The body length the request declares, or None when it does not declare a valid one.

        Valid as _read_body takes it: no Transfer-Encoding, and one
        Content-Length of digits within the request limit.
        """
        headers = getattr(self, "headers", None)
        if headers is None or headers.get("Transfer-Encoding") is not None:
            return None
        values = headers.get_all("Content-Length") or []
        if len(values) != 1:
            return None
        value = values[0].strip()
        if not value.isascii() or not value.isdigit() or len(value) > 12:
            return None
        length = int(value)
        return length if length <= protocol.MAX_REQUEST_BYTES else None

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Errors raised by the HTTP parser itself, answered in JSON too."""
        self.close_connection = True
        self._route = "unparsed"
        self._started = getattr(self, "_started", time.monotonic())
        data = protocol.dumps({"error": SEND_ERROR_CODES.get(code, "invalid_request")})
        self._log_request(code)
        try:
            self._send_head(code, len(data))
            if getattr(self, "command", None) != "HEAD" and code >= 200 and code not in (204, 304):
                self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            return
        self._body_read = False
        self._linger_if_unread()

    # --- logging: metadata only -------------------------------------------------

    def _log_request(self, status: int) -> None:
        method = getattr(self, "command", None)
        self.worker.log(
            "request",
            method=method if method in LOGGED_METHODS else "other",
            route=getattr(self, "_route", "unknown"),
            status=status,
            duration_ms=int(round((time.monotonic() - getattr(self, "_started", time.monotonic())) * 1000)),
        )

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the base class's name
        """The base class logs request lines and messages; neither is logged here."""

    def log_request(self, code="-", size="-") -> None:
        """Logged by _log_request instead, without the path."""


class WorkerServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, sup: supervisor.Supervisor, log: logs.Logger, max_connections: int):
        self.supervisor = sup
        self.log = log
        self._slots = threading.BoundedSemaphore(max_connections)
        self._submission = threading.Lock()
        super().__init__(address, Handler)

    def reserve_submission(self) -> bool:
        """Take the one submission slot without waiting; False when it is taken."""
        return self._submission.acquire(blocking=False)

    def release_submission(self) -> None:
        self._submission.release()

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.log("connection_refused", reason="too_many_connections")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        self.log("request_error", exception=type(exc).__name__ if exc is not None else None)


class WorkerServer6(WorkerServer):
    address_family = socket.AF_INET6


def make_server(settings: config.Settings, sup: supervisor.Supervisor, log: logs.Logger) -> WorkerServer:
    cls = WorkerServer6 if ":" in settings.host else WorkerServer
    return cls((settings.host, settings.port), sup, log, settings.max_connections)


def _type_name(exc: BaseException) -> str:
    return type(exc).__name__


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--version"]:
        print(__version__)
        return 0
    if args:
        print("usage: python -m geometry_worker [--version]", file=sys.stderr)
        return 2

    log = logs.make_logger()
    os.umask(0o077)
    try:
        settings = config.Settings.from_env(os.environ)
    except config.ConfigError as error:
        log("config_error", variable=error.variable, reason=error.reason)
        return 2
    try:
        sup = supervisor.Supervisor(settings, log=log)
    except supervisor.StorageInUse:
        log("storage_in_use")
        return 2
    except OSError as error:
        log("storage_error", exception=_type_name(error))
        return 2
    try:
        server = make_server(settings, sup, log)
    except OSError as error:
        sup.close()
        log("bind_failed", exception=_type_name(error))
        return 2

    stop = threading.Event()

    def on_signal(signum, frame) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    serving.start()
    log("listening", host=settings.host, port=server.server_address[1], version=__version__)
    while not stop.wait(1.0):
        if not serving.is_alive():
            break
    log("stopping")
    server.shutdown()
    server.server_close()
    sup.close()
    log("stopped")
    return 0
