"""Getting an API key from a terminal: you approve the sign-in in a browser, then the key comes back."""

import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, cast

from . import _http
from ._config import DEFAULT_BASE_URL
from ._dates import parse_iso
from ._errors import BluepingConnectionError, BluepingError, LoginError
from .types import LoginInfo, LoginStatus

REQUEST_LIFETIME = 10 * 60.0
_OS_NAMES = {"darwin": "macOS", "win32": "Windows", "linux": "Linux"}


def start_login(base_url: Optional[str] = None, *, client: Optional[str] = None, timeout: float = 30.0) -> "Login":
    """Start a sign-in from this device and return it.

    Open ``login.verification_url`` in a browser, check that the page shows
    ``login.user_code``, and approve. Then call ``login.wait()`` to get the
    API key. ``client`` names this device on the approval page. ``base_url``
    defaults to ``BLUEPING_BASE_URL``, then to ``https://blueping.dev``.
    """
    base = _http.normalize_base_url(base_url or os.environ.get("BLUEPING_BASE_URL", "").strip() or DEFAULT_BASE_URL)
    response = _http.perform(
        _http.build_opener(),
        "POST",
        base + "/cli/sessions",
        {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": _http.USER_AGENT},
        json.dumps({"client": client or default_client()}).encode("utf-8"),
        timeout=timeout,
        max_retries=2,
    )
    info = _http.decode_json(response)
    fields = ("user_code", "verification_url", "poll_token")
    if not isinstance(info, dict) or not all(isinstance(info.get(field), str) and info[field] for field in fields):
        raise BluepingError(response.status, "invalid_response", "The server did not start a sign-in.")
    return Login(base, cast(LoginInfo, info), timeout=timeout)


def default_client() -> str:
    """How the approval page names this device, such as ``"blueping for Python on macOS"``."""
    system = _OS_NAMES.get(sys.platform) or platform.system() or sys.platform
    who = os.environ.get("BLUEPING_CLIENT", "").strip() or "blueping for Python"
    return f"{who} on {system}"


class Login:
    """A sign-in waiting for its approval. Only this object knows the token that collects the key."""

    def __init__(self, base_url: str, info: LoginInfo, *, timeout: float = 30.0) -> None:
        self.base_url = base_url
        self.user_code = info["user_code"]
        self.verification_url = info["verification_url"]
        self.expires_at: Optional[str] = _as_iso(info.get("expires_at"))
        self.interval = _interval(info.get("interval"))
        """Seconds between checks, as the server asks."""
        self._poll_token = info["poll_token"]
        self._timeout = timeout
        self._opener = _http.build_opener()

    def __repr__(self) -> str:
        return f"Login(user_code={self.user_code!r}, verification_url={self.verification_url!r}, expires_at={self.expires_at!r})"

    def to_state(self) -> Dict[str, Any]:
        """What ``login --check`` needs in a later process. Holds the poll token, so keep it private."""
        return {
            "poll_token": self._poll_token,
            "user_code": self.user_code,
            "verification_url": self.verification_url,
            "interval": self.interval,
            "expires_at": self.expires_at,
            "base_url": self.base_url,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "Login":
        return cls(str(state["base_url"]), cast(LoginInfo, dict(state)))

    def seconds_left(self) -> float:
        """Seconds before the request expires, by this machine's clock."""
        expires = parse_iso(self.expires_at) if self.expires_at else None
        if expires is None:
            return REQUEST_LIFETIME
        return max(0.0, (expires - datetime.now(timezone.utc)).total_seconds())

    def status(self) -> LoginStatus:
        """Ask once whether the sign-in was approved. The key comes back with ``"approved"``, only once."""
        url = f"{self.base_url}/cli/sessions/poll"
        # The token travels in a header: URLs end up in logs.
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._poll_token}", "User-Agent": _http.USER_AGENT}
        # Not retried once sent: the answer that carries the key is never given twice.
        response = _http.perform(
            self._opener, "POST", url, headers, timeout=self._timeout, max_retries=2, idempotent=False
        )
        data = _http.decode_json(response)
        if not isinstance(data, dict) or not isinstance(data.get("status"), str):
            raise BluepingError(response.status, "invalid_response", "The server answered without a sign-in status.")
        return cast(LoginStatus, data)

    def wait(self, *, interval: Optional[float] = None, timeout: Optional[float] = None) -> str:
        """Check every ``interval`` seconds until the sign-in is approved, then return the API key.

        ``interval`` defaults to the pace the server asked for. Stops after
        ``timeout`` seconds, or once the request expired. Raises
        :class:`LoginError` if the sign-in was denied or expired, or if its
        key was already collected.
        """
        pause = self.interval if interval is None else interval
        # The server says when the request expired. This deadline only matters when it can't be
        # reached, so it is generous: this machine's clock may not match the server's.
        budget = timeout if timeout is not None else max(self.seconds_left(), REQUEST_LIFETIME) + 60
        deadline = time.monotonic() + budget
        while True:
            state: Optional[LoginStatus]
            try:
                state = self.status()
            except BluepingConnectionError:
                state = None  # a network hiccup: keep checking until the deadline
            except BluepingError as error:
                if error.status == 404:
                    raise LoginError(0, "login_missing", "The server has no record of this sign-in. Start a new one.") from None
                if error.status != 429 and error.status < 500:
                    raise
                state = None  # asked to slow down, or a passing server error
            if state is not None:
                if state["status"] == "approved":
                    api_key = state.get("api_key")
                    if api_key:
                        return api_key
                    raise _login_error("done")
                if state["status"] != "pending":
                    raise _login_error(state["status"])
            if time.monotonic() >= deadline:
                raise LoginError(0, "login_timeout", "Nobody approved the sign-in in time. Start a new one.")
            _http.sleep(pause)


def _login_error(status: str) -> LoginError:
    if status == "denied":
        return LoginError(0, "login_denied", "The sign-in was denied in the browser. Start a new one to try again.")
    if status == "expired":
        return LoginError(0, "login_expired", "The sign-in request expired before it was approved. Start a new one.")
    if status == "done":
        return LoginError(0, "login_used", "This sign-in already handed out its API key. Start a new one to get another key.")
    return LoginError(0, "login_failed", f"The sign-in ended with an unexpected status: {status}.")


def _interval(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 2.0
    return min(max(float(value), 1.0), 60.0)


def _as_iso(value: Any) -> Optional[str]:
    """The expiry as an ISO date. The API sends one; a number is read as Unix time."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return None
