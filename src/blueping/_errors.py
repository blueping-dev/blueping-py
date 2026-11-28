from typing import Any, Dict, Mapping, Optional


class BluepingError(Exception):
    """An error answered by the Blueping API, or a failure to get an answer.

    ``status`` is the HTTP status, or 0 when the error did not come from an
    HTTP answer. ``code`` is a stable machine readable code such as
    ``"daily_limit_reached"``, ``message`` a sentence for humans, and
    ``details`` holds the other fields of the error, such as ``resets_at``,
    ``limit`` or ``next_action``.
    """

    def __init__(self, status: int, code: str, message: str, details: Optional[Mapping[str, Any]] = None) -> None:
        # Passing every field to Exception keeps the error picklable.
        super().__init__(status, code, message, details)
        self.status = status
        self.code = code
        self.message = message
        self.details: Dict[str, Any] = dict(details or {})

    def __str__(self) -> str:
        where = f"HTTP {self.status}, " if self.status else ""
        return f"{self.message} ({where}{self.code})"

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(status={self.status!r}, code={self.code!r}, "
            f"message={self.message!r}, details={self.details!r})"
        )


class PermissionDenied(BluepingError):
    """The key lacks the permission this call needs (403 ``permission_denied``). ``required`` names it, such as
    ``"held:read"``: make a key that holds it, or leave the call to a person."""

    @property
    def required(self) -> Optional[str]:
        value = self.details.get("required")
        return value if isinstance(value, str) else None


class InboxOutOfScope(BluepingError):
    """The key reaches one inbox, and the call named another inbox or the whole agent (403 ``inbox_out_of_scope``).
    ``key_inbox_id`` is the inbox the key reaches, when the answer says it."""

    @property
    def key_inbox_id(self) -> Optional[str]:
        value = self.details.get("key_inbox_id", self.details.get("inbox_id"))
        return value if isinstance(value, str) else None


class BluepingConnectionError(BluepingError):
    """The API could not be reached, even after retrying. ``status`` is 0."""


class LoginError(BluepingError):
    """A sign-in ended without an API key: it was denied or expired, or its key was already handed out."""


class WebhookVerificationError(Exception):
    """A webhook failed verification. Answer it with HTTP 400 and do not trust its content.

    ``code`` says why: ``missing_signature``, ``invalid_signature_header``,
    ``signature_mismatch``, ``timestamp_outside_tolerance`` or
    ``invalid_payload``, the same codes as the Node.js client.
    """

    def __init__(self, message: str, code: str = "signature_mismatch") -> None:
        super().__init__(message, code)
        self.message = message
        self.code = code

    def __str__(self) -> str:
        return self.message
