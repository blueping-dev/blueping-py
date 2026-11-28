import pathlib
import pickle
import socket
from typing import Any, Dict, List

import pytest
from conftest import ACCOUNT, DROP, MockAPI, Reply, api_error, sent_email

import blueping
from blueping import Blueping, BluepingConnectionError, BluepingError

# Sending


def test_send_posts_json_with_the_key_and_an_idempotency_key(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", Reply(202, sent_email()))

    assert client.inboxes.send("inb_1", "ana@example.com", "Hello", "Hello from my app") == sent_email()

    [request] = api.requests
    assert request.json() == {"to": "ana@example.com", "subject": "Hello", "text": "Hello from my app"}
    assert request.headers["Authorization"] == "Bearer bp_live_test1234"
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["User-Agent"].startswith("blueping-python/")
    assert len(request.headers["Idempotency-Key"]) >= 32


def test_send_uses_the_given_idempotency_key(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", Reply(202, sent_email(), {"idempotent-replayed": "true"}))

    client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi", idempotency_key="order-42")

    assert api.requests[0].headers["Idempotency-Key"] == "order-42"


def test_each_send_gets_its_own_idempotency_key(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", Reply(202, sent_email()))

    client.inboxes.send("inb_1", "ana@example.com", "Hi", "one")
    client.inboxes.send("inb_1", "ana@example.com", "Hi", "two")

    assert len({request.headers["Idempotency-Key"] for request in api.requests}) == 2


# Errors


def test_api_errors_carry_status_code_message_and_details(api: MockAPI, client: Blueping) -> None:
    resets_at = "2026-11-05T00:00:00.000Z"
    api.on(
        "POST",
        "/v1/inboxes/inb_1/messages",
        api_error(
            429,
            "daily_limit_reached",
            "The Free plan sends up to 100 emails a day.",
            limit=100,
            resets_at=resets_at,
            upgrade_url="https://blueping.dev/pricing",
        ),
    )

    with pytest.raises(BluepingError) as caught:
        client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")

    error = caught.value
    assert (error.status, error.code) == (429, "daily_limit_reached")
    assert error.message == "The Free plan sends up to 100 emails a day."
    assert error.details == {"limit": 100, "resets_at": resets_at, "upgrade_url": "https://blueping.dev/pricing"}
    assert str(error) == "The Free plan sends up to 100 emails a day. (HTTP 429, daily_limit_reached)"


@pytest.mark.parametrize(
    "status, code, extra",
    [
        (400, "invalid_request", {}),
        (401, "unauthorized", {}),
        (403, "payment_review", {}),
        (403, "account_suspended", {}),
        (429, "daily_limit_reached", {"resets_at": "2026-11-05T00:00:00.000Z"}),
    ],
)
def test_other_errors_are_raised_without_retrying(
    api: MockAPI, client: Blueping, sleeps: List[float], status: int, code: str, extra: Dict[str, Any]
) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", api_error(status, code, **extra))

    with pytest.raises(BluepingError) as caught:
        client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")

    assert (caught.value.status, caught.value.code, caught.value.details) == (status, code, extra)
    assert len(api.requests) == 1
    assert sleeps == []


def test_an_answer_that_is_not_json_becomes_an_http_error(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", Reply(502, raw=b"<html>Bad gateway</html>", headers={"Content-Type": "text/html"}))

    with pytest.raises(BluepingError) as caught:
        client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")

    assert (caught.value.status, caught.value.code) == (502, "http_error")
    assert caught.value.details == {"body": "<html>Bad gateway</html>"}
    assert len(api.requests) == 1, "only a 500 is retried"


def test_a_success_that_is_not_json_raises(api: MockAPI, client: Blueping) -> None:
    api.on("GET", "/v1/me", Reply(200, raw=b"<html>hello</html>"))

    with pytest.raises(BluepingError) as caught:
        client.me.get()

    assert caught.value.code == "invalid_response"


def test_redirects_are_not_followed(api: MockAPI, client: Blueping) -> None:
    api.on("GET", "/v1/me", Reply(301, headers={"Location": "https://elsewhere.example/v1/me"}))

    with pytest.raises(BluepingError) as caught:
        client.me.get()

    assert (caught.value.status, caught.value.code) == (301, "unexpected_redirect")
    assert caught.value.details == {"location": "https://elsewhere.example/v1/me"}
    assert len(api.requests) == 1


def test_errors_survive_pickling() -> None:
    error = BluepingError(429, "daily_limit_reached", "Wait for tomorrow.", {"limit": 100})
    copy = pickle.loads(pickle.dumps(error))
    assert (copy.status, copy.code, copy.message, copy.details) == (429, "daily_limit_reached", "Wait for tomorrow.", error.details)
    assert isinstance(pickle.loads(pickle.dumps(BluepingConnectionError(0, "network_error", "Down."))), BluepingConnectionError)


# Retries


def test_a_500_is_retried_with_the_same_idempotency_key(api: MockAPI, client: Blueping, sleeps: List[float]) -> None:
    internal = api_error(500, "internal_error", "Something went wrong on our side.")
    api.on("POST", "/v1/inboxes/inb_1/messages", internal, internal, Reply(202, sent_email()))

    assert client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")["id"] == "em_1"

    keys = [request.headers["Idempotency-Key"] for request in api.requests]
    assert len(keys) == 3 and len(set(keys)) == 1
    assert len(sleeps) == 2 and 0 < sleeps[0] < sleeps[1] <= 1.2


def test_gives_up_after_two_retries(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", api_error(500, "internal_error", "Something went wrong on our side."))

    with pytest.raises(BluepingError) as caught:
        client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")

    assert caught.value.code == "internal_error"
    assert len(api.requests) == 3


def test_max_retries_zero_turns_retries_off(api: MockAPI) -> None:
    client = Blueping(api_key="bp_live_test1234", base_url=api.url, max_retries=0)
    api.on("POST", "/v1/inboxes/inb_1/messages", api_error(500, "internal_error"))

    with pytest.raises(BluepingError):
        client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")

    assert len(api.requests) == 1


def test_a_dropped_connection_is_retried_with_the_same_key(
    api: MockAPI, client: Blueping, sleeps: List[float]
) -> None:
    api.on("POST", "/v1/inboxes/inb_1/messages", DROP, Reply(202, sent_email()))

    assert client.inboxes.send("inb_1", "ana@example.com", "Hi", "Hi")["id"] == "em_1"

    first, second = (request.headers["Idempotency-Key"] for request in api.requests)
    assert first == second
    assert len(sleeps) == 1


def test_an_unreachable_server_raises_a_connection_error_after_retries(sleeps: List[float]) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = Blueping(api_key="bp_live_test1234", base_url=f"http://127.0.0.1:{port}")

    with pytest.raises(BluepingConnectionError) as caught:
        client.me.get()

    error = caught.value
    assert isinstance(error, BluepingError)
    assert (error.status, error.code, error.details) == (0, "network_error", {"attempts": 3})
    assert f"127.0.0.1:{port}" in error.message
    assert len(sleeps) == 2


def test_account_and_webhook(api: MockAPI, client: Blueping) -> None:
    deliveries = {
        "data": [
            {
                "id": "evt_1",
                "type": "test.ping",
                "status": "delivered",
                "attempts": 1,
                "last_error": None,
                "created_at": "2026-11-04T19:00:00.000Z",
                "next_at": None,
            }
        ]
    }
    api.on("GET", "/v1/me", Reply(200, ACCOUNT))
    updated = {**ACCOUNT, "name": "Acme Bot"}
    api.on("PATCH", "/v1/me", Reply(200, updated))
    api.on("PUT", "/v1/webhook", Reply(200, {"id": "we_1", "url": "https://example.com/hook", "secret": "whsec_abc"}))
    api.on("POST", "/v1/webhook/test", Reply(202, {"delivery_id": "dlv_1", "event_id": "evt_1"}))
    api.on("GET", "/v1/webhook/deliveries", Reply(200, deliveries))
    api.on("DELETE", "/v1/webhook", Reply(204))

    assert client.me.get() == ACCOUNT
    assert client.me.update("Acme Bot") == updated
    assert client.webhook.set("https://example.com/hook") == {"id": "we_1", "url": "https://example.com/hook", "secret": "whsec_abc"}
    assert client.webhook.test() == {"delivery_id": "dlv_1", "event_id": "evt_1"}
    assert client.webhook.deliveries() == deliveries
    client.webhook.remove()

    assert [(r.method, r.path) for r in api.requests] == [
        ("GET", "/v1/me"),
        ("PATCH", "/v1/me"),
        ("PUT", "/v1/webhook"),
        ("POST", "/v1/webhook/test"),
        ("GET", "/v1/webhook/deliveries"),
        ("DELETE", "/v1/webhook"),
    ]
    assert api.calls("PATCH", "/v1/me")[0].json() == {"name": "Acme Bot"}
    assert api.calls("PUT", "/v1/webhook")[0].json() == {"url": "https://example.com/hook"}
    assert not hasattr(client, "invites")


def test_webhooks(api: MockAPI, client: Blueping) -> None:
    hook = {"id": "we_1", "url": "https://example.com/hook", "events": ["email.received"], "enabled": True, "created_at": "2026-11-04T19:00:00.000Z"}
    deliveries = {"data": [{"id": "dlv_1", "event_id": "evt_1", "endpoint_id": "we_1", "type": "test.ping", "status": "delivered", "attempts": 1, "last_error": None, "created_at": "2026-11-04T19:00:00.000Z", "next_at": None}]}
    api.on("POST", "/v1/webhooks", Reply(201, {**hook, "secret": "whsec_def"}))
    api.on("GET", "/v1/webhooks", Reply(200, {"data": [hook]}))
    api.on("GET", "/v1/webhooks/we_1", Reply(200, hook))
    api.on("PATCH", "/v1/webhooks/we_1", Reply(200, {**hook, "enabled": False}))
    api.on("POST", "/v1/webhooks/we_1/test", Reply(202, {"delivery_id": "dlv_2", "event_id": "evt_2"}))
    api.on("GET", "/v1/webhooks/we_1/deliveries", Reply(200, deliveries))
    api.on("DELETE", "/v1/webhooks/we_1", Reply(204))
    api.on("GET", "/v1/webhooks/we%2F2", Reply(200, hook))

    assert client.webhooks.create("https://example.com/hook", events=["email.received"]) == {**hook, "secret": "whsec_def"}
    assert client.webhooks.list() == {"data": [hook]}
    assert client.webhooks.get("we_1") == hook
    assert client.webhooks.get("we/2")["id"] == "we_1"
    assert client.webhooks.update("we_1", enabled=False)["enabled"] is False
    assert client.webhooks.test("we_1") == {"delivery_id": "dlv_2", "event_id": "evt_2"}
    assert client.webhooks.deliveries("we_1") == deliveries
    client.webhooks.delete("we_1")

    assert api.calls("POST", "/v1/webhooks")[0].json() == {"url": "https://example.com/hook", "events": ["email.received"]}
    assert api.calls("PATCH", "/v1/webhooks/we_1")[0].json() == {"enabled": False}
    with pytest.raises(ValueError):
        client.webhooks.update("we_1")


def test_keys_list(api: MockAPI, client: Blueping) -> None:
    api.on("GET", "/v1/keys", Reply(200, {"data": ACCOUNT["keys"]}))

    assert client.keys.list() == {"data": ACCOUNT["keys"]}
    assert all(r.headers["Authorization"] == "Bearer bp_live_test1234" for r in api.requests)


# Configuration


def test_reads_the_key_and_base_url_from_the_environment(api: MockAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUEPING_API_KEY", "bp_live_fromenv01")
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url + "/")

    client = Blueping()

    assert (client.api_key, client.base_url) == ("bp_live_fromenv01", api.url)


def test_arguments_win_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUEPING_API_KEY", "bp_live_fromenv01")
    monkeypatch.setenv("BLUEPING_BASE_URL", "http://localhost:8787")

    client = Blueping(api_key="bp_live_argument1", base_url="https://example.com")

    assert (client.api_key, client.base_url) == ("bp_live_argument1", "https://example.com")


def test_the_default_base_url_is_production() -> None:
    assert Blueping(api_key="bp_live_test1234").base_url == "https://blueping.dev"


def test_a_missing_key_says_how_to_get_one() -> None:
    with pytest.raises(BluepingError) as caught:
        Blueping()

    assert caught.value.code == "missing_api_key"
    assert "blueping login" in caught.value.message


def test_falls_back_to_the_key_saved_by_login(api: MockAPI) -> None:
    blueping._config.save_config("bp_live_saved0001", api.url)

    client = Blueping()

    assert (client.api_key, client.base_url) == ("bp_live_saved0001", api.url)


def test_a_saved_base_url_never_applies_to_another_key(monkeypatch: pytest.MonkeyPatch) -> None:
    blueping._config.save_config("bp_live_saved0001", "http://localhost:8787")
    monkeypatch.setenv("BLUEPING_API_KEY", "bp_live_fromenv01")

    assert Blueping().base_url == "https://blueping.dev"


def test_refuses_a_base_url_without_a_scheme() -> None:
    with pytest.raises(ValueError):
        Blueping(api_key="bp_live_test1234", base_url="blueping.dev")


def test_repr_does_not_show_the_key() -> None:
    text = repr(Blueping(api_key="bp_live_secret99"))
    assert "bp_live_secret99" not in text
    assert text == "Blueping(base_url='https://blueping.dev', api_key='...et99')"


def test_a_missing_home_directory_still_gives_the_missing_key_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_home() -> Any:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(pathlib.Path, "home", no_home)

    with pytest.raises(BluepingError) as caught:
        Blueping()

    assert caught.value.code == "missing_api_key"
