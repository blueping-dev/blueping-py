from typing import Any, Dict

import pytest
from conftest import MockAPI, Reply, api_error

from blueping import Blueping, BluepingError, BluepingOrg, InboxOutOfScope, PermissionDenied

INBOX: Dict[str, Any] = {
    "id": "inb_4Kd9Wq1Mz5TbX2Vn7RcP",
    "address": "acme-support@blueping.dev",
    "username": "acme-support",
    "display_name": "Acme Support",
    "client_id": None,
    "created_at": "2026-11-21T10:00:00.000Z",
}
HELD = {"count": 1, "reasons": {"suspicious": 1, "unauthenticated": 0}, "show_with": "include=held"}
SENT = {"id": "em_1", "inbox_id": INBOX["id"], "thread_id": "th_1", "status": "sent"}

# Sign-up


def test_signup_posts_without_a_key_and_gives_a_client_with_the_new_one(api: MockAPI) -> None:
    signed_up = {"api_key": "bp_live_new", "account_id": "acct_1", "status": "unclaimed", "inbox": INBOX, "limits": {}, "claim": {"url": "https://blueping.dev/claim?account=acct_1"}, "next_action": "Save api_key now."}
    api.on("POST", "/v1/signup", Reply(201, signed_up))
    api.on("GET", "/v1/inboxes", Reply(200, {"data": [INBOX]}))

    signed = Blueping.signup(name="Acme Support", owner_email="owner@acme.example", username="acme-support", base_url=api.url)

    [request] = api.requests
    assert "Authorization" not in request.headers
    assert request.json() == {"name": "Acme Support", "owner_email": "owner@acme.example", "username": "acme-support"}
    assert signed["api_key"] == "bp_live_new"
    assert signed["inbox"]["address"] == "acme-support@blueping.dev"
    signed.client.inboxes.list()
    assert api.requests[1].headers["Authorization"] == "Bearer bp_live_new"


def test_a_refused_signup_raises_its_code_and_is_never_retried(api: MockAPI) -> None:
    api.on("POST", "/v1/signup", api_error(500, "internal_error", "Oops"))

    with pytest.raises(BluepingError) as raised:
        Blueping.signup(base_url=api.url)

    assert raised.value.code == "internal_error"
    assert len(api.requests) == 1, "a second call would make a second agent"


def test_drafts_create_carries_an_idempotency_key_and_retries_with_it(api: MockAPI, client: Blueping) -> None:
    api.on("POST", f"/v1/inboxes/{INBOX['id']}/drafts", api_error(500, "internal_error", "Oops"), Reply(201, {"id": "dr_1", "status": "draft"}))
    draft = client.drafts.create(INBOX["id"], subject="Hi")
    assert draft["id"] == "dr_1"
    first, second = api.requests[-2:]
    assert first.headers.get("Idempotency-Key") and first.headers.get("Idempotency-Key") == second.headers.get("Idempotency-Key")
    client.drafts.create(INBOX["id"], subject="Mine", idempotency_key="draft-key-1")
    assert api.requests[-1].headers.get("Idempotency-Key") == "draft-key-1"


def test_set_owner_and_verify_signup_are_never_retried(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/signup/owner", api_error(500, "internal_error", "Oops"))
    api.on("POST", "/v1/signup/verify", api_error(500, "internal_error", "Oops"))
    before = len(api.requests)
    for call in (lambda: client.set_owner("owner@acme.example"), lambda: client.verify_signup("482913")):
        try:
            call()
        except BluepingError as error:
            assert error.code == "internal_error"
        else:
            raise AssertionError("a 500 should raise")
    assert len(api.requests) - before == 2


def test_verify_signup_and_set_owner(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/signup/verify", Reply(200, {"status": "claimed"}))
    api.on("POST", "/v1/signup/owner", Reply(200, {"code_sent_to": "owner@acme.example"}))

    assert client.verify_signup("482913")["status"] == "claimed"
    assert client.set_owner("owner@acme.example")["code_sent_to"] == "owner@acme.example"
    assert [request.json() for request in api.requests] == [{"code": "482913"}, {"owner_email": "owner@acme.example"}]


# Inboxes


def test_inboxes_speak_the_api_fields(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes", Reply(201, INBOX))
    api.on("GET", "/v1/inboxes", Reply(200, {"data": [INBOX]}))
    api.on("GET", f"/v1/inboxes/{INBOX['id']}", Reply(200, INBOX))
    api.on("PATCH", f"/v1/inboxes/{INBOX['id']}", Reply(200, INBOX))
    api.on("DELETE", f"/v1/inboxes/{INBOX['id']}", Reply(200, {"id": INBOX["id"], "deleted": True}))

    client.inboxes.create("acme-support", display_name="Acme Support", client_id="c1")
    client.inboxes.list()
    client.inboxes.get(INBOX["id"])
    client.inboxes.update(INBOX["id"], display_name=None)
    client.inboxes.delete(INBOX["id"])

    assert api.requests[0].json() == {"username": "acme-support", "display_name": "Acme Support", "client_id": "c1"}
    assert api.requests[3].json() == {"display_name": None}
    assert [request.method for request in api.requests] == ["POST", "GET", "GET", "PATCH", "DELETE"]


def test_a2a_on_create_and_update_and_the_channel_filter(api: MockAPI, client: Blueping) -> None:
    on = {**INBOX, "a2a": True, "a2a_url": "https://blueping.dev/a2a/acme-support", "a2a_card_url": "https://blueping.dev/a2a/acme-support/.well-known/agent-card.json"}
    api.on("POST", "/v1/inboxes", Reply(201, on))
    api.on("PATCH", f"/v1/inboxes/{INBOX['id']}", Reply(200, on), Reply(200, INBOX))
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/messages", Reply(200, {"data": [], "order": "newest_first", "next_cursor": None, "next_since": None, "held": HELD}))

    client.inboxes.create("acme-support", a2a=True)
    turned_on = client.inboxes.update(INBOX["id"], a2a=True)
    client.inboxes.update(INBOX["id"], display_name="Acme", a2a=False)
    client.inboxes.list_messages(INBOX["id"], channel="a2a")

    assert api.requests[0].json() == {"username": "acme-support", "a2a": True}
    assert api.requests[1].json() == {"a2a": True}, "a field left out stays as it is"
    assert api.requests[2].json() == {"display_name": "Acme", "a2a": False}
    assert api.requests[3].query == {"channel": ["a2a"]}
    assert turned_on["a2a_card_url"] == on["a2a_card_url"]
    with pytest.raises(ValueError):
        client.inboxes.update(INBOX["id"])
    with pytest.raises(ValueError):
        client.inboxes.list_messages(INBOX["id"], channel="sms")


def test_reply_to_an_a2a_message_carries_its_state_and_data(api: MockAPI, client: Blueping) -> None:
    answer = {**SENT, "channel": "a2a", "a2a": {"task_id": "task_1", "context_id": "ctx_1", "task_state": "input_required"}}
    api.on("POST", "/v1/messages/em_1/reply", Reply(202, answer), Reply(202, answer))

    replied = client.messages.reply("em_1", "Which day suits you?", a2a_state="input_required", data={"slots": ["10:00", "14:30"]})
    client.messages.reply("em_1", data=None)

    assert api.requests[0].json() == {"text": "Which day suits you?", "a2a_state": "input_required", "data": {"slots": ["10:00", "14:30"]}}
    assert api.requests[1].json() == {"data": None}, "JSON null is data too"
    assert replied["a2a"]["task_state"] == "input_required"
    with pytest.raises(ValueError):
        client.messages.reply("em_1", "Hi", a2a_state="working")


def test_list_messages_passes_since_wait_search_thread_and_held(api: MockAPI, client: Blueping) -> None:
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/messages", Reply(200, {"data": [], "order": "oldest_first", "next_cursor": None, "next_since": "em_1", "held": HELD}))

    page = client.inboxes.list_messages(INBOX["id"], since="em_1", wait=20, q="invoice", thread_id="th_1", include_held=True, limit=10)

    assert page["held"]["count"] == 1
    assert api.requests[0].query == {"since": ["em_1"], "wait": ["20"], "q": ["invoice"], "thread_id": ["th_1"], "include": ["held"], "limit": ["10"]}


def test_list_messages_refuses_a_wait_past_60_seconds(client: Blueping) -> None:
    with pytest.raises(ValueError):
        client.inboxes.list_messages(INBOX["id"], wait=61)


def test_send_carries_an_idempotency_key_and_keeps_it_for_its_retry(api: MockAPI, client: Blueping) -> None:
    path = f"/v1/inboxes/{INBOX['id']}/messages"
    api.on("POST", path, api_error(500, "internal_error", "Oops"), Reply(202, SENT))

    sent = client.inboxes.send(INBOX["id"], ["Ana <ana@example.com>", {"address": "bo@example.com", "name": "Bo"}], "Hello", "Hi", attachments=[{"filename": "a.txt", "content_type": "text/plain", "content": b"hello"}])

    assert sent["status"] == "sent"
    first, second = api.calls("POST", path)
    assert len(first.headers["Idempotency-Key"]) >= 32
    assert second.headers["Idempotency-Key"] == first.headers["Idempotency-Key"], "the retry reuses the key: never sent twice"
    assert first.json()["attachments"] == [{"filename": "a.txt", "content_type": "text/plain", "content_base64": "aGVsbG8="}]
    assert first.json()["to"] == ["Ana <ana@example.com>", {"address": "bo@example.com", "name": "Bo"}]


def test_wait_for_code_waits_60_seconds_by_default(api: MockAPI, client: Blueping) -> None:
    code = {"code": "482913", "link": None, "message_id": "em_1", "thread_id": "th_1", "from": {"address": "noreply@service.example", "name": None}, "subject": "Your code", "received_at": "2026-11-21T10:00:00.000Z", "codes": [{"value": "482913"}]}
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/code", Reply(200, code))

    assert client.wait_for_code(INBOX["id"], from_="service.example")["code"] == "482913"
    assert api.requests[0].query == {"wait": ["60"], "from": ["service.example"]}


def test_wait_for_code_raises_no_code_yet_with_what_to_do(api: MockAPI, client: Blueping) -> None:
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/code", api_error(404, "no_code_yet", "No message with a code yet.", next_action="Call again.", retry_after=1))

    with pytest.raises(BluepingError) as raised:
        client.inboxes.wait_for_code(INBOX["id"], wait=1)

    assert raised.value.code == "no_code_yet"
    assert raised.value.details["next_action"] == "Call again."
    assert raised.value.details["retry_after"] == 1


# Messages and threads


def test_reply_get_raw_and_attachment(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/messages/em_1/reply", Reply(202, SENT))
    api.on("GET", "/v1/messages/em_1", Reply(200, {"id": "em_1", "text": "Hi"}))
    api.on("GET", "/v1/messages/em_1/raw", Reply(200, raw=b"From: a@b.example\r\n\r\nHi", headers={"Content-Type": "message/rfc822"}))
    api.on("GET", "/v1/messages/em_1/attachments/att_1", Reply(200, raw=b"%PDF", headers={"Content-Type": "application/pdf"}))

    client.messages.reply("em_1", "Thanks", reply_all=True, idempotency_key="reply-1")

    assert api.requests[0].json() == {"text": "Thanks", "reply_all": True}
    assert api.requests[0].headers["Idempotency-Key"] == "reply-1"
    assert client.messages.get("em_1")["text"] == "Hi"
    assert client.messages.raw("em_1") == b"From: a@b.example\r\n\r\nHi"
    assert client.messages.attachment("em_1", "att_1") == b"%PDF"


def test_threads_and_limits(api: MockAPI, client: Blueping) -> None:
    api.on("GET", "/v1/threads/th_1", Reply(200, {"id": "th_1", "messages": [], "held": HELD}))
    api.on("GET", "/v1/me/limits", Reply(200, {"plan": "free"}))
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/threads", Reply(200, {"data": [], "next_cursor": None}))

    client.threads.get("th_1", include_held=True)
    assert api.requests[0].query == {"include": ["held"]}
    assert client.me.limits()["plan"] == "free"
    client.inboxes.list_threads(INBOX["id"], limit=5, cursor="th_9")
    assert api.requests[2].query == {"limit": ["5"], "cursor": ["th_9"]}


def test_a_send_past_a_limit_comes_back_queued_with_its_usage_and_if_limited_goes_through(api: MockAPI, client: Blueping) -> None:
    queued = {**SENT, "status": "queued", "sends_at": "2026-11-23T00:00:00.000Z", "reason": "daily_limit_reached", "next_action": "It goes out by itself."}
    api.on("POST", f"/v1/inboxes/{INBOX['id']}/messages", Reply(202, queued, headers={"Blueping-Usage": "day=100/100; month=1840/3000"}))
    api.on("POST", "/v1/messages/em_1/reply", Reply(202, SENT))

    sent = client.inboxes.send(INBOX["id"], "ana@example.com", "Hi", "Hi")
    assert sent["status"] == "queued" and sent["sends_at"] == queued["sends_at"]
    assert sent["usage"] == {"day": {"used": 100, "allowed": 100}, "month": {"used": 1840, "allowed": 3000}}
    assert "if_limited" not in api.requests[0].json()
    client.inboxes.send(INBOX["id"], "ana@example.com", "Hi", "Hi", if_limited="refuse")
    assert api.requests[1].json()["if_limited"] == "refuse"
    replied = client.messages.reply("em_1", "Thanks", if_limited="queue")
    assert api.requests[2].json()["if_limited"] == "queue" and "usage" not in replied
    with pytest.raises(ValueError):
        client.inboxes.send(INBOX["id"], "ana@example.com", "Hi", "Hi", if_limited="later")


def test_mail_plan_checkout_posts_the_plan_and_the_period(api: MockAPI, client: Blueping) -> None:
    page = {"plan": "startup", "plan_name": "Startup", "period": "year", "price": "$790 a year", "includes": "500 inboxes", "url": "https://checkout.stripe.test/c/pay/cs_1", "expires_at": None, "next_action": "Give this page to your owner."}
    api.on("POST", "/v1/me/mail-plan", Reply(200, page), Reply(200, page))

    assert client.me.mail_plan_checkout("startup", period="year")["url"] == page["url"]
    client.me.mail_plan_checkout()
    assert [request.json() for request in api.requests] == [{"plan": "startup", "period": "year"}, {"plan": "developer", "period": "month"}]
    with pytest.raises(ValueError):
        client.me.mail_plan_checkout("pro")


# Labels, forwards and attachments as text


def test_labels_on_a_message_and_a_thread_send_only_the_lists_given(api: MockAPI, client: Blueping) -> None:
    api.on("PATCH", "/v1/messages/em_1", Reply(200, {"id": "em_1", "inbox_id": INBOX["id"], "thread_id": "th_1", "labels": ["invoices"]}))
    api.on("PATCH", "/v1/threads/th_1", Reply(200, {"id": "th_1", "inbox_id": INBOX["id"], "message_count": 2, "labels": ["signups"]}))

    assert client.messages.label("em_1", add=["invoices"])["labels"] == ["invoices"]
    client.threads.label("th_1", add=["signups"], remove=["todo"])

    assert api.requests[0].json() == {"add_labels": ["invoices"]}
    assert api.requests[1].json() == {"add_labels": ["signups"], "remove_labels": ["todo"]}


def test_forward_carries_its_note_its_recipients_and_an_idempotency_key(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/messages/em_1/forward", Reply(202, {**SENT, "thread_id": "th_9"}))

    sent = client.messages.forward("em_1", "accounting@acme.example", text="For you.", cc=["bo@example.com"], attachments=False, idempotency_key="fwd-1")

    assert sent["thread_id"] == "th_9"
    [request] = api.requests
    assert request.json() == {"to": "accounting@acme.example", "cc": ["bo@example.com"], "text": "For you.", "attachments": False}
    assert request.headers["Idempotency-Key"] == "fwd-1"


def test_attachment_text_asks_for_a_held_message_only_when_told_to(api: MockAPI, client: Blueping) -> None:
    text = {"id": "att_1", "message_id": "em_1", "filename": "a.txt", "content_type": "text/plain", "size": 5, "text": "hello", "truncated": False, "safety": {"verdict": "clear", "reasons": []}}
    api.on("GET", "/v1/messages/em_1/attachments/att_1/text", Reply(200, text))

    assert client.messages.attachment_text("em_1", "att_1")["text"] == "hello"
    client.messages.attachment_text("em_1", "att_1", include_held=True)

    assert api.requests[0].query == {}
    assert api.requests[1].query == {"include": ["held"]}


def test_inbox_search_and_label_filters(api: MockAPI, client: Blueping) -> None:
    api.on("GET", "/v1/inboxes", Reply(200, {"data": [INBOX]}))
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/messages", Reply(200, {"data": [], "order": "newest_first", "next_cursor": None, "next_since": None, "held": HELD}))
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/threads", Reply(200, {"data": [], "next_cursor": None, "held": {"threads": 0, "show_with": "include=held"}}))

    client.inboxes.list("support")
    client.inboxes.list_messages(INBOX["id"], labels=["invoices", "unpaid"])
    client.inboxes.list_threads(INBOX["id"], q="invoice", labels=["invoices"], include_held=True)

    assert [request.query for request in api.requests] == [
        {"q": ["support"]},
        {"labels": ["invoices,unpaid"]},
        {"q": ["invoice"], "labels": ["invoices"], "include": ["held"]},
    ]


def test_thread_delete_says_what_is_left_of_a_long_thread(api: MockAPI, client: Blueping) -> None:
    api.on("DELETE", "/v1/threads/th_1", Reply(200, {"id": "th_1", "deleted": False, "messages": 1000, "remaining": 20, "next_action": "Call again."}))

    assert client.threads.delete("th_1")["remaining"] == 20


# Drafts and scheduled sends

DRAFT: Dict[str, Any] = {"id": "dr_1", "inbox_id": INBOX["id"], "status": "scheduled", "to": [], "cc": [], "bcc": [], "subject": "Hi", "preview": "Hello", "attachments": [], "reply_to_message_id": None, "send_at": "2026-11-22T09:00:00.000Z", "message_id": None, "error": None, "created_at": "2026-11-21T10:00:00.000Z", "updated_at": "2026-11-21T10:00:00.000Z"}


def test_drafts_create_sends_only_the_fields_given_and_a_datetime_in_iso(api: MockAPI, client: Blueping) -> None:
    from datetime import datetime, timezone

    api.on("POST", f"/v1/inboxes/{INBOX['id']}/drafts", Reply(201, DRAFT))

    client.drafts.create(INBOX["id"], to="ana@example.com", subject="Hi", text="Hello", reply_to_message_id="em_1", send_at=datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc), attachments=[{"filename": "a.txt", "content_type": "text/plain", "content": b"hello"}])

    assert api.requests[0].json() == {
        "to": "ana@example.com",
        "subject": "Hi",
        "text": "Hello",
        "attachments": [{"filename": "a.txt", "content_type": "text/plain", "content_base64": "aGVsbG8="}],
        "reply_to_message_id": "em_1",
        "send_at": "2026-11-22T09:00:00Z",
    }


def test_drafts_update_with_send_at_none_unschedules(api: MockAPI, client: Blueping) -> None:
    api.on("PATCH", "/v1/drafts/dr_1", Reply(200, {**DRAFT, "status": "draft", "send_at": None}))

    assert client.drafts.update("dr_1", send_at=None)["status"] == "draft"
    assert api.requests[0].json() == {"send_at": None}


def test_drafts_list_get_send_and_delete(api: MockAPI, client: Blueping) -> None:
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/drafts", Reply(200, {"data": [DRAFT], "next_cursor": None}))
    api.on("GET", "/v1/drafts/dr_1", Reply(200, DRAFT))
    api.on("POST", "/v1/drafts/dr_1/send", Reply(202, {**DRAFT, "status": "sent", "message_id": "em_5", "message": {**SENT, "id": "em_5"}}))
    api.on("DELETE", "/v1/drafts/dr_1", Reply(200, {"id": "dr_1", "inbox_id": INBOX["id"], "deleted": True, "status": "canceled", "next_action": "Nothing more to do."}))

    assert client.drafts.list(INBOX["id"], status="scheduled")["data"][0]["id"] == "dr_1"
    assert client.drafts.get("dr_1")["subject"] == "Hi"
    assert client.drafts.send("dr_1")["message"]["id"] == "em_5"
    assert client.drafts.delete("dr_1")["status"] == "canceled"
    assert api.requests[0].query == {"status": ["scheduled"]}


def test_a_sent_draft_raises_draft_sent(api: MockAPI, client: Blueping) -> None:
    api.on("PATCH", "/v1/drafts/dr_1", api_error(409, "draft_sent", "This draft was sent.", next_action="Write a new draft."))

    with pytest.raises(BluepingError) as raised:
        client.drafts.update("dr_1", subject="New")

    assert raised.value.code == "draft_sent"
    assert raised.value.details["next_action"] == "Write a new draft."


# Allow and block rules


def test_rules_list_add_and_remove(api: MockAPI, client: Blueping) -> None:
    rule = {"id": "rule_1", "inbox_id": INBOX["id"], "direction": "receive", "action": "block", "value": "@spam.example", "created_at": "2026-11-21T10:00:00.000Z"}
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/rules", Reply(200, {"data": [rule]}))
    api.on("POST", f"/v1/inboxes/{INBOX['id']}/rules", Reply(201, rule))
    api.on("DELETE", f"/v1/inboxes/{INBOX['id']}/rules/rule_1", Reply(200, {**rule, "deleted": True}))

    assert client.rules.list(INBOX["id"], direction="receive")["data"][0]["value"] == "@spam.example"
    client.rules.add(INBOX["id"], "receive", "block", "@spam.example")
    client.rules.remove(INBOX["id"], "rule_1")

    assert api.requests[0].query == {"direction": ["receive"]}
    assert api.requests[1].json() == {"direction": "receive", "action": "block", "value": "@spam.example"}
    assert [request.method for request in api.requests] == ["GET", "POST", "DELETE"]


# API 2.0


def test_inboxes_list_pages_and_iterate_follows_next_cursor(api: MockAPI, client: Blueping) -> None:
    second = {**INBOX, "id": "inb_2", "address": "acme-2@blueping.dev"}
    api.on("GET", "/v1/inboxes", lambda request: Reply(200, {"data": [second], "order": "oldest_first", "next_cursor": None}) if request.query.get("cursor") else Reply(200, {"data": [INBOX], "order": "oldest_first", "next_cursor": INBOX["id"]}))

    assert client.inboxes.list("acme", limit=1)["next_cursor"] == INBOX["id"]
    assert api.requests[0].query == {"q": ["acme"], "limit": ["1"]}
    assert [inbox["id"] for inbox in client.inboxes.iterate("acme", limit=1)] == [INBOX["id"], "inb_2"]
    assert api.requests[-1].query == {"q": ["acme"], "limit": ["1"], "cursor": [INBOX["id"]]}


def test_create_many_and_delete_many_post_the_batches_and_a_batch_without_client_ids_is_never_retried(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/inboxes/batch", api_error(500, "internal_error", "Oops"), Reply(200, {"data": [{"index": 0, "status": 201, "inbox": INBOX}], "created": 1, "existing": 0, "failed": 0, "next_action": "Done."}))
    api.on("POST", "/v1/inboxes/batch-delete", Reply(200, {"data": [{"id": INBOX["id"], "status": 200}], "deleted": 1, "failed": 0, "next_action": "Their addresses are retired."}))

    with pytest.raises(BluepingError):
        client.inboxes.create_many([{"username": "acme-1"}])
    assert len(api.requests) == 1, "an item without client_id would be made twice"
    assert client.inboxes.create_many([{"username": "acme-1", "display_name": "Acme", "client_id": "cust_1"}])["created"] == 1
    assert api.requests[1].json() == {"inboxes": [{"username": "acme-1", "display_name": "Acme", "client_id": "cust_1"}]}
    assert client.inboxes.delete_many([INBOX["id"]])["deleted"] == 1
    assert api.requests[2].json() == {"ids": [INBOX["id"]]}


def test_update_renames_once_and_release_posts_once(api: MockAPI, client: Blueping) -> None:
    renamed = {**INBOX, "address": "acme-help@blueping.dev", "previous_addresses": [{"address": INBOX["address"], "receives_until": "2026-12-27T10:00:00.000Z"}]}
    api.on("PATCH", f"/v1/inboxes/{INBOX['id']}", Reply(200, renamed), api_error(500, "internal_error", "Oops"))
    api.on("POST", "/v1/messages/em_9/release", api_error(500, "internal_error", "Oops"))

    assert client.inboxes.update(INBOX["id"], username="acme-help")["previous_addresses"][0]["address"] == INBOX["address"]
    assert api.requests[0].json() == {"username": "acme-help"}
    with pytest.raises(BluepingError):
        client.inboxes.update(INBOX["id"], username="acme-other")
    with pytest.raises(BluepingError):
        client.messages.release("em_9")
    assert [request.path for request in api.requests[1:]] == [f"/v1/inboxes/{INBOX['id']}", "/v1/messages/em_9/release"], "neither a rename nor a release is retried"


def test_permission_denied_and_inbox_out_of_scope_raise_their_own_classes(api: MockAPI, client: Blueping) -> None:
    api.on("POST", "/v1/messages/em_9/release", api_error(403, "permission_denied", "This key lacks held:release.", required="held:release"))
    api.on("GET", "/v1/inboxes/inb_other", api_error(403, "inbox_out_of_scope", "This key reaches one inbox.", key_inbox_id=INBOX["id"]))

    with pytest.raises(PermissionDenied) as denied:
        client.messages.release("em_9")
    assert denied.value.required == "held:release" and isinstance(denied.value, BluepingError)
    with pytest.raises(InboxOutOfScope) as scoped:
        client.inboxes.get("inb_other")
    assert scoped.value.key_inbox_id == INBOX["id"] and scoped.value.code == "inbox_out_of_scope"


def test_suppressions_and_deliverability(api: MockAPI, client: Blueping) -> None:
    entry = {"address": "bob@example.net", "reason": "manual", "scope": "agent", "source": "api", "inbox_id": None, "message_id": None, "detail": None, "read_only": False, "created_at": "2026-11-27T10:00:00.000Z", "expires_at": None}
    api.on("GET", "/v1/suppressions", Reply(200, {"data": [entry], "next_cursor": None}))
    api.on("GET", "/v1/suppressions/bob%40example.net", Reply(200, {"address": entry["address"], "suppressed": True, "entries": [entry]}))
    api.on("POST", "/v1/suppressions", Reply(201, entry))
    api.on("DELETE", "/v1/suppressions/bob%40example.net", Reply(200, {"address": entry["address"], "deleted": True}))
    api.on("GET", f"/v1/inboxes/{INBOX['id']}/deliverability", Reply(200, {"inbox_id": INBOX["id"], "days": 7, "status": "too_few_sends"}))

    assert client.suppressions.list(reason="manual", limit=10)["data"][0]["address"] == "bob@example.net"
    assert client.suppressions.get("bob@example.net")["suppressed"] is True
    assert client.suppressions.add("bob@example.net", note="asked to stop")["reason"] == "manual"
    assert client.suppressions.remove("bob@example.net")["deleted"] is True
    assert client.inboxes.deliverability(INBOX["id"], days=7, series=True)["status"] == "too_few_sends"
    assert api.requests[0].query == {"reason": ["manual"], "limit": ["10"]}
    assert api.requests[2].json() == {"address": "bob@example.net", "note": "asked to stop"}
    assert api.requests[4].query == {"days": ["7"], "series": ["day"]}
    with pytest.raises(ValueError):
        client.inboxes.deliverability(INBOX["id"], days=14)


def test_events_list_and_iterate_without_follow(api: MockAPI, client: Blueping) -> None:
    event = {"id": "evt_1", "type": "email.received", "inbox_id": INBOX["id"], "created_at": "2026-11-27T09:00:12.000Z", "data": {"message_id": "em_1"}}
    api.on("GET", "/v1/events", Reply(200, {"data": [event], "order": "oldest_first", "next_after": "evt_1", "has_more": False, "gap": False}))

    page = client.events.list(types=["email.received", "email.bounced"], inbox_id=INBOX["id"], wait=5)
    assert page["next_after"] == "evt_1"
    assert api.requests[0].query == {"types": ["email.received,email.bounced"], "inbox_id": [INBOX["id"]], "wait": ["5"]}
    assert [item["id"] for item in client.events.iterate(after="evt_0", follow=False)] == ["evt_1"]
    assert api.requests[1].query == {"after": ["evt_0"]}


def test_usage_search_and_feedback(api: MockAPI, client: Blueping) -> None:
    api.on("GET", "/v1/usage", Reply(200, {"account_id": "acct_1", "month": "2026-11", "totals": {"sent": 3}}))
    api.on("GET", "/v1/search", lambda request: Reply(200, {"data": [{"id": "em_2" if request.query.get("cursor") else "em_1"}], "order": "newest_first", "next_cursor": None if request.query.get("cursor") else "em_1", "held": HELD, "index": {"pending": 0}}))
    api.on("POST", "/v1/feedback", api_error(500, "internal_error", "Oops"))

    assert client.usage.get(month="2026-11", inbox_id=INBOX["id"])["totals"]["sent"] == 3
    assert api.requests[0].query == {"month": ["2026-11"], "inbox_id": [INBOX["id"]]}
    found = client.search("invoice november", from_="@billing.example", has_attachment=True, include_held=True, limit=20)
    assert found["index"]["pending"] == 0
    assert api.requests[1].query == {"q": ["invoice november"], "from": ["@billing.example"], "limit": ["20"], "has_attachment": ["true"], "include": ["held"]}
    assert [message["id"] for message in client.search_iterate("invoice")] == ["em_1", "em_2"]
    with pytest.raises(BluepingError):
        client.feedback.send("bug", "GET /v1/inboxes answered 500.", request_id="req_1")
    assert api.calls("POST", "/v1/feedback")[0].json() == {"kind": "bug", "message": "GET /v1/inboxes answered 500.", "request_id": "req_1"}
    assert len(api.calls("POST", "/v1/feedback")) == 1, "each report is new: never retried"


def test_blueping_org_reads_the_admin_key_and_calls_the_organization_routes(api: MockAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    api.on("GET", "/v1/org", Reply(200, {"id": "org_1", "name": "Acme", "created_at": "2026-11-27T10:00:00.000Z", "agents": 1, "admin_keys": 1}))
    api.on("POST", "/v1/org/agents", Reply(201, {"agent": {"id": "acct_7", "status": "active"}, "inbox": INBOX, "api_key": "bp_live_new", "next_action": "Save api_key now."}))
    api.on("POST", "/v1/org/agents/acct_7/keys", Reply(201, {"id": "key_10", "key": "bp_live_x", "permissions": ["email:read"]}))
    api.on("GET", "/v1/org/audit", Reply(200, {"data": [{"id": "aud_1", "action": "key.created"}], "next_cursor": None}))
    monkeypatch.setenv("BLUEPING_ADMIN_KEY", "bp_admin_0123456789abcdefghijklmnopqrstuv")

    org = BluepingOrg(base_url=api.url)
    assert org.get()["name"] == "Acme"
    made = org.agents.create(name="Acme Support", client_id="cust_42", inbox={"username": "acme-support"}, key={"inbox_scoped": True, "permissions": ["email:read", "email:send"]})
    assert made["api_key"] == "bp_live_new"
    assert api.requests[1].json() == {"name": "Acme Support", "client_id": "cust_42", "inbox": {"username": "acme-support"}, "key": {"inbox_scoped": True, "permissions": ["email:read", "email:send"]}}
    assert org.keys.create("acct_7", name="Backend", permissions=["email:read"])["key"] == "bp_live_x"
    assert [entry["action"] for entry in org.audit.iterate(agent_id="acct_7")] == ["key.created"]
    assert api.requests[-1].query == {"agent_id": ["acct_7"]}
    assert all(request.headers["Authorization"] == "Bearer bp_admin_0123456789abcdefghijklmnopqrstuv" for request in api.requests)
    monkeypatch.delenv("BLUEPING_ADMIN_KEY")
    with pytest.raises(BluepingError) as missing:
        BluepingOrg(base_url=api.url)
    assert missing.value.code == "missing_api_key"
