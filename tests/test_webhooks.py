import hashlib
import hmac
import json
import time
from typing import Optional

import pytest

from blueping import WebhookVerificationError, sign_webhook, verify_webhook

SECRET = "whsec_0123456789abcdef0123456789abcdef0123456789abcdef"

EVENT = {
    "id": "evt_8Lq2mP4xW0aTn7Ks1BvQ",
    "type": "email.received",
    "created_at": "2026-11-04T19:42:07.000Z",
    "data": {
        "channel": "email",
        "message": {
            "id": "em_9PzR4fYc1KwM6tDq3VxB",
            "from": {"address": "ana@example.com", "name": "Ana"},
            "text": "Can I move my 7pm to 8? 🙏",
            "created_at": "2026-11-04T19:42:07.000Z",
        }
    },
}

# The server signs JSON.stringify output: compact and with raw UTF-8.
BODY = json.dumps(EVENT, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def server_signature(body: bytes, secret: str = SECRET, timestamp: Optional[int] = None) -> str:
    """Sign like the Blueping server: hex HMAC-SHA256 of "<t>.<raw body>" keyed with the secret."""
    signed_at = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{signed_at}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={signed_at},v1={digest}"


def rejection(body: object, signature: Optional[str], secret: str = SECRET, **options: object) -> str:
    with pytest.raises(WebhookVerificationError) as caught:
        verify_webhook(body, signature, secret, **options)  # type: ignore[arg-type]
    return caught.value.code


def test_a_valid_signature_returns_the_event() -> None:
    event = verify_webhook(BODY, server_signature(BODY), SECRET)

    assert event == EVENT
    assert event["type"] == "email.received"


def test_the_body_may_be_given_as_text() -> None:
    assert verify_webhook(BODY.decode("utf-8"), server_signature(BODY), SECRET) == EVENT


def test_a_tampered_body_is_rejected() -> None:
    tampered = BODY.replace(b"7pm", b"9pm")

    assert rejection(tampered, server_signature(BODY)) == "signature_mismatch"


def test_a_reserialized_body_is_rejected() -> None:
    # Parsing then dumping the JSON changes its bytes: always verify the raw body.
    reserialized = json.dumps(json.loads(BODY), indent=2).encode()

    assert rejection(reserialized, server_signature(BODY)) == "signature_mismatch"


def test_a_tampered_signature_is_rejected() -> None:
    signature = server_signature(BODY)
    flipped = signature[:-1] + ("0" if signature[-1] != "0" else "1")

    assert rejection(BODY, flipped) == "signature_mismatch"


def test_a_tampered_timestamp_is_rejected() -> None:
    signed_at = int(time.time()) - 10
    digest = server_signature(BODY, timestamp=signed_at).split("v1=")[1]

    assert rejection(BODY, f"t={signed_at + 5},v1={digest}") == "signature_mismatch"


def test_a_wrong_secret_is_rejected() -> None:
    assert rejection(BODY, server_signature(BODY, secret="whsec_someone_else")) == "signature_mismatch"


def test_an_expired_signature_is_rejected() -> None:
    old = int(time.time()) - 301

    assert rejection(BODY, server_signature(BODY, timestamp=old)) == "timestamp_outside_tolerance"


def test_a_signature_within_five_minutes_is_accepted() -> None:
    recent = int(time.time()) - 290

    assert verify_webhook(BODY, server_signature(BODY, timestamp=recent), SECRET) == EVENT


def test_the_tolerance_can_change_or_be_turned_off() -> None:
    signature = server_signature(BODY, timestamp=int(time.time()) - 3600)

    assert rejection(BODY, signature, tolerance=600) == "timestamp_outside_tolerance"
    assert verify_webhook(BODY, signature, SECRET, tolerance=None) == EVENT


def test_a_timestamp_far_in_the_future_is_rejected() -> None:
    ahead = int(time.time()) + 3600

    assert rejection(BODY, server_signature(BODY, timestamp=ahead)) == "timestamp_outside_tolerance"


@pytest.mark.parametrize(
    "signature, code",
    [
        (None, "missing_signature"),
        ("", "missing_signature"),
        ("garbage", "invalid_signature_header"),
        ("v1=abcdef", "invalid_signature_header"),
        ("t=1762285329", "invalid_signature_header"),
        ("t=soon,v1=abcdef", "invalid_signature_header"),
        ("t=-5,v1=abcdef", "invalid_signature_header"),
    ],
)
def test_a_missing_or_malformed_header_is_rejected(signature: Optional[str], code: str) -> None:
    assert rejection(BODY, signature) == code


def test_any_matching_v1_is_accepted() -> None:
    timestamp, valid = server_signature(BODY).split(",")

    assert verify_webhook(BODY, f"{timestamp},v1={'0' * 64},{valid}", SECRET) == EVENT


def test_a_signature_with_other_characters_is_rejected_cleanly() -> None:
    assert rejection(BODY, f"t={int(time.time())},v1=é{'0' * 63}") == "signature_mismatch"


def test_a_signed_body_that_is_not_json_is_rejected() -> None:
    body = b"not json"

    assert rejection(body, server_signature(body)) == "invalid_payload"


def test_an_empty_secret_is_a_configuration_error() -> None:
    with pytest.raises(ValueError):
        verify_webhook(BODY, server_signature(BODY), "")


def test_parsed_json_is_refused_with_a_clear_message() -> None:
    with pytest.raises(TypeError, match="raw_body"):
        verify_webhook(EVENT, server_signature(BODY), SECRET)  # type: ignore[arg-type]


def test_sign_webhook_follows_the_server_scheme() -> None:
    assert sign_webhook(BODY, SECRET, timestamp=1762285329) == server_signature(BODY, timestamp=1762285329)
    assert verify_webhook(BODY, sign_webhook(BODY, SECRET), SECRET) == EVENT
