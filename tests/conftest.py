"""A scripted stand-in for the Blueping API, served by http.server on a free local port."""

import json
import threading
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union
from urllib.parse import parse_qs, urlsplit

import pytest

import blueping._http
import blueping.cli


@dataclass
class Reply:
    status: int = 200
    body: Any = None
    headers: Dict[str, str] = field(default_factory=dict)
    raw: Optional[bytes] = None


DROP = object()
"""Close the connection without answering, as a crashed server or a lost network would."""


@dataclass
class Recorded:
    method: str
    path: str
    query: Dict[str, List[str]]
    headers: Any
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


Responder = Union[Reply, object, Callable[["Recorded"], Union[Reply, object]]]


class MockAPI:
    def __init__(self) -> None:
        self.requests: List[Recorded] = []
        self._routes: Dict[Tuple[str, str], List[Responder]] = {}
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.mock = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def on(self, method: str, path: str, *responders: Responder) -> None:
        """Answer the next requests in order. The last answer repeats."""
        self._routes[(method, path)] = list(responders)

    def calls(self, method: str, path: str) -> List[Recorded]:
        return [r for r in self.requests if r.method == method and r.path == path]

    def answer(self, request: Recorded) -> Union[Reply, object]:
        with self._lock:
            self.requests.append(request)
            queue = self._routes.get((request.method, urlsplit(request.path).path))
            if not queue:
                return Reply(404, {"error": {"code": "not_found", "message": "No such endpoint."}})
            responder = queue.pop(0) if len(queue) > 1 else queue[0]
        return responder(request) if callable(responder) else responder

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _Handler(BaseHTTPRequestHandler):
    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        parts = urlsplit(self.path)
        request = Recorded(self.command, parts.path, parse_qs(parts.query), self.headers, body)
        reply = self.server.mock.answer(request)  # type: ignore[attr-defined]
        if reply is DROP:
            self.close_connection = True
            return
        assert isinstance(reply, Reply)
        payload = reply.raw if reply.raw is not None else (b"" if reply.body is None else json.dumps(reply.body).encode())
        self.send_response(reply.status)
        if reply.raw is None and reply.body is not None:
            self.send_header("Content-Type", "application/json")
        for name, value in reply.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def api() -> Iterator[MockAPI]:
    mock = MockAPI()
    mock.start()
    yield mock
    mock.stop()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep tests away from the real ~/.config/blueping and environment."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BLUEPING_API_KEY", raising=False)
    monkeypatch.delenv("BLUEPING_BASE_URL", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return tmp_path


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever a test does, nothing opens on the screen of the machine that runs it."""
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: False)


@pytest.fixture
def at_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI believes a person sits at a terminal, so a plain login waits."""
    monkeypatch.setattr(blueping.cli, "_at_a_terminal", lambda: True)


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    """Make retries and polling instant, and record how long they would have waited."""
    waited: List[float] = []
    monkeypatch.setattr(blueping._http, "sleep", waited.append)
    return waited


@pytest.fixture
def client(api: MockAPI) -> blueping.Blueping:
    return blueping.Blueping(api_key="bp_live_test1234", base_url=api.url)


def sent_email() -> Dict[str, Any]:
    return {
        "id": "em_1",
        "status": "sent",
        "inbox_id": "inb_1",
        "to": [{"address": "ana@example.com", "name": None}],
        "created_at": "2026-11-04T19:42:09.000Z",
    }


def api_error(status: int, code: str, message: str = "Something is off.", **extra: Any) -> Reply:
    return Reply(status, {"error": {"code": code, "message": message, **extra}})


ACCOUNT = {
    "id": "acct_1",
    "name": "Acme Bot",
    "named": True,
    "status": "active",
    "first_run_done": True,
    "user": {"email": "ada@example.com", "name": "Ada Lovelace"},
    "livemode": True,
    "webhook": {"id": "we_1", "url": "https://example.com/hook"},
    "webhooks": [{"id": "we_1", "url": "https://example.com/hook", "events": ["*"], "enabled": True, "created_at": "2026-11-04T19:00:00.000Z"}],
    "keys": [
        {"id": "key_1", "name": "Default", "last4": "1234", "created_at": "2026-11-04T19:00:00.000Z", "last_used_at": None}
    ],
}
