"""HTTP on top of urllib: JSON answers, API errors, and safe retries."""

import http.client
import json
import platform
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message as Headers
from typing import Any, Mapping, NamedTuple, Optional, Union

from ._errors import BluepingConnectionError, BluepingError, InboxOutOfScope, PermissionDenied
from ._version import __version__

USER_AGENT = f"blueping-python/{__version__} (Python {platform.python_version()})"

# Looked up at call time so tests can make waiting instant.
sleep = time.sleep


class Response(NamedTuple):
    status: int
    headers: Headers
    body: bytes


class _Failure(NamedTuple):
    """No answer arrived. ``sent`` is true when the server may have processed the request."""

    error: BaseException
    sent: bool


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    # Following a redirect would replay the request, API key included, somewhere else.
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirects())


def normalize_base_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"base_url must start with https:// or http://, got {base_url!r}")
    return url


def perform(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes] = None,
    *,
    timeout: float,
    max_retries: int,
    idempotent: bool = True,
) -> Response:
    """Send a request and return its 2xx answer, or raise :class:`BluepingError`.

    Retries up to ``max_retries`` times when no answer arrived or the server
    answered 500. A request that may have reached the server is only retried
    when ``idempotent`` is true. Any other answer is final.
    """
    attempt = 0
    while True:
        attempt += 1
        outcome = _send_once(opener, method, url, headers, body, timeout)
        if isinstance(outcome, _Failure):
            retryable = (idempotent or not outcome.sent) and not _is_certificate_error(outcome.error)
            if retryable and attempt <= max_retries:
                sleep(_backoff(attempt))
                continue
            raise _connection_error(url, outcome, attempt) from outcome.error
        if 200 <= outcome.status < 300:
            return outcome
        error = error_from(outcome)
        if outcome.status == 500 and idempotent and attempt <= max_retries:
            sleep(_backoff(attempt))
            continue
        raise error


def _send_once(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    timeout: float,
) -> Union[Response, _Failure]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        answer = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        # urllib raises for any status outside 2xx, but it is an answer all the same.
        try:
            return Response(error.code, error.headers, error.read())
        except (OSError, http.client.HTTPException) as cause:
            return _Failure(cause, sent=True)
        finally:
            error.close()
    except urllib.error.URLError as error:
        # Raised while connecting or sending: the request never reached the server.
        return _Failure(error, sent=False)
    except (OSError, http.client.HTTPException) as error:
        # Raised while waiting for the answer: the server may have processed the request.
        return _Failure(error, sent=True)
    try:
        with answer:
            return Response(answer.status, answer.headers, answer.read())
    except (OSError, http.client.HTTPException) as error:
        return _Failure(error, sent=True)


def _reason(error: BaseException) -> object:
    return error.reason if isinstance(error, urllib.error.URLError) else error


def _is_certificate_error(error: BaseException) -> bool:
    return isinstance(_reason(error), ssl.SSLCertVerificationError)


def _connection_error(url: str, failure: _Failure, attempts: int) -> BluepingConnectionError:
    host = urllib.parse.urlsplit(url).netloc
    what = "No answer from" if failure.sent else "Could not reach"
    message = f"{what} {host}: {_reason(failure.error)}"
    if _is_certificate_error(failure.error):
        message += (
            ". Python could not verify the server certificate. If you installed Python from python.org"
            " on macOS, run Install Certificates.command from its folder in Applications."
        )
    return BluepingConnectionError(0, "network_error", message, {"attempts": attempts})


def _backoff(attempt: int) -> float:
    """Half a second, then one second, with jitter so many clients do not retry in step."""
    return 0.5 * 2.0 ** (attempt - 1) * random.uniform(0.8, 1.2)


def _excerpt(body: bytes) -> str:
    return body[:500].decode("utf-8", "replace").strip()


def error_from(response: Response) -> BluepingError:
    """Turn a non-2xx answer into a :class:`BluepingError`."""
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message")
        details = {key: value for key, value in error.items() if key not in ("code", "message")}
        kind = PermissionDenied if code == "permission_denied" else InboxOutOfScope if code == "inbox_out_of_scope" else BluepingError
        return kind(
            response.status,
            code if isinstance(code, str) and code else "http_error",
            message if isinstance(message, str) and message else f"The server answered HTTP {response.status}.",
            details,
        )
    if 300 <= response.status < 400:
        location = response.headers.get("Location") or ""
        return BluepingError(
            response.status,
            "unexpected_redirect",
            f"The server redirected the request to {location or 'another address'}. Check the base URL.",
            {"location": location} if location else {},
        )
    excerpt = _excerpt(response.body)
    return BluepingError(
        response.status,
        "http_error",
        f"The server answered HTTP {response.status}.",
        {"body": excerpt} if excerpt else {},
    )


def decode_json(response: Response) -> Any:
    """The JSON body of a 2xx answer. Raises :class:`BluepingError` if it is not JSON."""
    try:
        return json.loads(response.body.decode("utf-8"))
    except ValueError:
        excerpt = _excerpt(response.body)
        raise BluepingError(
            response.status,
            "invalid_response",
            "The server answered with something other than JSON.",
            {"body": excerpt} if excerpt else {},
        ) from None
