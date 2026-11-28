"""Checking the signature Blueping puts on every webhook it sends."""

import hashlib
import hmac
import json
import re
import time
from typing import List, Optional, Union, cast

from ._errors import WebhookVerificationError
from .types import WebhookEvent

SIGNATURE_HEADER = "Blueping-Signature"
DEFAULT_TOLERANCE = 300

_TIMESTAMP = re.compile(r"[0-9]{1,15}")

Body = Union[bytes, bytearray, memoryview, str]


def _as_bytes(raw_body: Body) -> bytes:
    if isinstance(raw_body, str):
        return raw_body.encode("utf-8")
    if isinstance(raw_body, (bytes, bytearray, memoryview)):
        return bytes(raw_body)
    raise TypeError(f"raw_body must be the request body as bytes, before any JSON parsing, not {type(raw_body).__name__}")


def _digest(secret: str, timestamp: str, body: bytes) -> str:
    message = timestamp.encode("ascii") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_webhook(
    raw_body: Body,
    signature: Optional[str],
    secret: str,
    tolerance: Optional[float] = DEFAULT_TOLERANCE,
) -> WebhookEvent:
    """Check a webhook from Blueping and return its event.

    Pass the request body exactly as received (bytes, before any JSON
    parsing), the ``Blueping-Signature`` header, and the secret returned when
    you set the webhook. Events signed more than ``tolerance`` seconds ago
    are refused, which stops replays. ``tolerance=None`` skips that check.

    Raises :class:`WebhookVerificationError` when anything is off.
    """
    if not secret:
        raise ValueError("The webhook secret is empty. Use the secret returned by client.webhook.set().")
    if not signature:
        raise WebhookVerificationError(f"The {SIGNATURE_HEADER} header is missing.", "missing_signature")

    timestamp: Optional[str] = None
    candidates: List[str] = []
    for part in signature.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            timestamp = value.strip()
        elif name == "v1":
            candidates.append(value.strip())
    if timestamp is None or not _TIMESTAMP.fullmatch(timestamp) or not candidates:
        raise WebhookVerificationError(
            f"The {SIGNATURE_HEADER} header should look like t=<seconds>,v1=<hex>.", "invalid_signature_header"
        )

    body = _as_bytes(raw_body)
    expected = _digest(secret, timestamp, body).encode("ascii")
    # Compare bytes: compare_digest refuses str values that are not ASCII.
    if not any(hmac.compare_digest(expected, candidate.encode("utf-8", "replace")) for candidate in candidates):
        raise WebhookVerificationError(
            "The signature does not match. Check the secret, and pass the raw request body.", "signature_mismatch"
        )

    if tolerance is not None:
        age = time.time() - int(timestamp)
        if age > tolerance:
            raise WebhookVerificationError(
                f"The event was signed {int(age)} seconds ago, more than the {tolerance} allowed.", "timestamp_outside_tolerance"
            )
        if -age > tolerance:
            raise WebhookVerificationError(
                "The event is signed with a time in the future. Check this machine's clock.", "timestamp_outside_tolerance"
            )

    try:
        event = json.loads(body.decode("utf-8"))
    except ValueError:
        raise WebhookVerificationError("The body is not valid JSON.", "invalid_payload") from None
    if not isinstance(event, dict):
        raise WebhookVerificationError("The body is not a JSON object.", "invalid_payload")
    return cast(WebhookEvent, event)


def sign_webhook(raw_body: Body, secret: str, timestamp: Optional[int] = None) -> str:
    """Build a ``Blueping-Signature`` header value for ``raw_body``.

    Useful to test your webhook handler. ``timestamp`` defaults to now.
    """
    signed_at = str(int(time.time()) if timestamp is None else int(timestamp))
    return f"t={signed_at},v1={_digest(secret, signed_at, _as_bytes(raw_body))}"
