"""End to end against a local Blueping dev server with GOOGLE_MOCK=true.

Skipped unless BLUEPING_INTEGRATION=1. Start the server first, from the repository root:
``npm run db:local && npm run dev``, and point BLUEPING_INTEGRATION_URL at it if it is not on
port 8787. It plays a developer who signs in with a browser, then sets a webhook.
"""

import http.client
import os
import random
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest

import blueping
from blueping import Blueping, WebhookEvent, start_login, verify_webhook

BASE_URL = os.environ.get("BLUEPING_INTEGRATION_URL", "http://localhost:8787")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("BLUEPING_INTEGRATION") != "1",
        reason="set BLUEPING_INTEGRATION=1 with the dev server running (npm run dev)",
    ),
]


def raw_request(
    method: str, path: str, headers: Optional[Dict[str, str]] = None, body: Optional[bytes] = None
) -> Tuple[int, List[str], str, bytes]:
    """One request without following redirects: status, cookies set, Location and body."""
    parts = urllib.parse.urlsplit(BASE_URL)
    connection = http.client.HTTPConnection(parts.hostname or "localhost", parts.port or 80, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        cookies = [value.split(";", 1)[0] for name, value in response.getheaders() if name.lower() == "set-cookie"]
        return response.status, cookies, response.getheader("Location") or "", data
    finally:
        connection.close()


def approve_in_browser(email: str, user_code: str, origin: str) -> None:
    """Sign in through the GOOGLE_MOCK pages and approve the CLI sign-in, as a person would."""
    status, cookies, location, _ = raw_request("GET", f"/auth/google?next={urllib.parse.quote('/cli/' + user_code)}")
    assert 300 <= status < 400, f"the Google sign-in starts ({status})"
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["state"][0]
    status, cookies, _, _ = raw_request(
        "GET",
        f"/auth/google/callback?code={urllib.parse.quote('mock:' + email)}&state={urllib.parse.quote(state)}",
        {"Cookie": "; ".join(cookies)},
    )
    assert 300 <= status < 400, f"the callback signs in and redirects ({status})"
    session = next(cookie for cookie in cookies if cookie.startswith("bp_session="))
    status, _, _, page = raw_request("GET", f"/cli/{user_code}", {"Cookie": session})
    assert status == 200 and user_code.encode() in page, "the approval page shows the code"
    status, _, _, _ = raw_request(
        "POST",
        f"/cli/{user_code}/approve",
        {"Cookie": session, "Origin": origin, "Content-Type": "application/x-www-form-urlencoded"},
        b"",
    )
    assert status < 400, f"approve answered {status}"


def until(probe: Callable[[], Any], timeout: float = 15.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.2)
    return None


class WebhookReceiver:
    """Collects what Blueping posts, raw body and signature header, like a real endpoint would."""

    def __init__(self) -> None:
        self.deliveries: List[Tuple[bytes, Optional[str]]] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                receiver.deliveries.append((raw, self.headers.get("Blueping-Signature")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/blueping"

    def event(self, kind: str, secret: str) -> WebhookEvent:
        def find() -> Optional[WebhookEvent]:
            for raw, signature in list(self.deliveries):
                event = verify_webhook(raw, signature, secret)
                if event["type"] == kind:
                    return event
            return None

        found: Optional[WebhookEvent] = until(find)
        assert found is not None, f"no {kind} webhook arrived"
        return found


@pytest.fixture
def receiver() -> Iterator[WebhookReceiver]:
    hooks = WebhookReceiver()
    yield hooks
    hooks.server.shutdown()
    hooks.server.server_close()


def test_the_sdk_against_the_dev_server(monkeypatch: pytest.MonkeyPatch, receiver: WebhookReceiver) -> None:
    monkeypatch.setattr(blueping._http, "sleep", time.sleep)
    run = f"{random.randint(0, 9_999_999):07d}"

    # Sign in with a browser and approve the CLI, like `blueping login` asks.
    login = start_login(base_url=BASE_URL)
    url = urllib.parse.urlsplit(login.verification_url)
    approve_in_browser(f"python-{run}@example.com", login.user_code, f"{url.scheme}://{url.netloc}")
    key = login.wait(interval=0.2, timeout=30)
    assert key.startswith("bp_live_")

    client = Blueping(api_key=key, base_url=BASE_URL)
    me = client.me.get()
    assert me["status"] == "active" and "phone" not in me
    assert me["user"] is not None and me["user"]["email"] == f"python-{run}@example.com"

    # Webhooks arrive signed, and verify_webhook accepts the server's real signatures.
    hook = client.webhook.set(receiver.url)
    assert hook["secret"].startswith("whsec_")
    client.webhook.test()
    ping = receiver.event("test.ping", hook["secret"])
    assert ping["type"] == "test.ping"

    # A key can list keys but can't make or revoke them: those take the dashboard's session.
    assert client.keys.list()["data"]

    client.webhook.remove()
    assert client.me.get()["webhook"] is None
