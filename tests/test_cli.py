import argparse
import io
import json
import os
import re
import stat
import subprocess
import sys
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
from conftest import DROP, MockAPI, Recorded, Reply, api_error

import blueping
from blueping import BluepingError, LoginError, cli, start_login

POLL_TOKEN = "poll_Secret0000000000000000"
VERIFICATION_URL = "https://blueping.dev/cli/WDJB-MJHT"
# Keys as Blueping makes them: bp_live_ and 32 letters and digits.
KEY = "bp_live_Cli" + "0" * 25 + "0001"
SAVED_KEY = "bp_live_Saved" + "0" * 23 + "0002"

AGENT = {"id": "acct_1", "name": "Acme Bot", "user": {"email": "dev@example.com"}}
CLAIMED = {"status": "claimed", "claimed_at": "2026-11-21T10:05:00.000Z", "owner_email": "owner@example.com", "owner_confirmed": True}
UNCLAIMED = {"status": "unclaimed", "claimed_at": None, "owner_email": None, "owner_confirmed": False}
LIMITS: Dict[str, Any] = {
    "plan": "free",
    "plan_name": "Free",
    "plan_period": None,
    "claim": CLAIMED,
    "limits": {
        "inboxes": 3,
        "sends_per_day": 100,
        "sends_per_month": 3000,
        "recipients_per_message": 10,
        "storage_bytes": 3 * 1024**3,
        "replies_only": False,
        "new_recipients": None,
        "new_recipients_per_hour_after_ramp": 20,
        "inbox_creates_per_day": 20,
        "queue_most": 300,
        "footer": True,
        "free_pool": True,
        "code_lookback_seconds": 600,
    },
    "usage": {"inboxes": 2, "sends_today": 85, "sends_this_month": 1200, "storage_bytes": 12 * 1024**2, "queued": 0},
    "resets": {"day": "2026-11-23T00:00:00.000Z", "month": "2026-12-01T00:00:00.000Z"},
    "warnings": [{"code": "daily_limit_near", "message": "85 of 100 sends today.", "next_action": "Sends past it wait in the queue."}],
    "sending": {"allowed": True},
}
PAGE = {
    "plan": "startup",
    "plan_name": "Startup",
    "period": "year",
    "price": "$790 a year",
    "includes": "500 inboxes, 7,500 sends a day and 75,000 a month, 100 GB of storage, and no footer",
    "url": "https://checkout.stripe.com/c/pay/cs_test_1",
    "expires_at": "2026-11-23T10:00:00.000Z",
    "next_action": "Give this page to your owner: they pay in their own browser if they choose. Nothing is bought until then.",
}
OWNER_LINE = "Give this link to your owner: they pay in their own browser if they choose. Nothing is bought until then."


def login_info(**changes: Any) -> Dict[str, Any]:
    expires = datetime.now(timezone.utc) + timedelta(minutes=10)
    info: Dict[str, Any] = {
        "user_code": "WDJB-MJHT",
        "verification_url": VERIFICATION_URL,
        "poll_token": POLL_TOKEN,
        "interval": 2,
        "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }
    info.update(changes)
    return info


def serve_login(api: MockAPI, *statuses: object, **changes: Any) -> None:
    """POST /cli/sessions starts a sign-in; POST /cli/sessions/poll answers the statuses in order."""
    api.on("POST", "/cli/sessions", Reply(200, login_info(**changes)))
    answered: List[object] = []

    def respond(request: Recorded) -> object:
        status = statuses[min(len(answered), len(statuses) - 1)]
        answered.append(status)
        return status if status is DROP or isinstance(status, Reply) else Reply(200, status)

    api.on("POST", "/cli/sessions/poll", respond)


def serve_the_agent(api: MockAPI, limits: Dict[str, Any] = LIMITS) -> None:
    """GET /v1/me names the agent, GET /v1/me/limits says where it stands, POST /v1/me/mail-plan makes a payment page."""
    api.on("GET", "/v1/me", Reply(200, AGENT))
    api.on("GET", "/v1/me/limits", Reply(200, limits))
    api.on("POST", "/v1/me/mail-plan", Reply(200, PAGE))


def never_the_key(output: str, key: str) -> None:
    assert key not in output, "the whole key"
    assert key[8:-4] not in output, "its secret part"


APPROVED = {"status": "approved", "api_key": "bp_live_brandnew01"}


def config_file(home: Path) -> Path:
    return home / ".config" / "blueping" / "config.json"


@pytest.fixture
def logged_in(api: MockAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUEPING_API_KEY", KEY)
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)


# Sign-in, as a library


def test_login_returns_the_key_once_approved(api: MockAPI, sleeps: List[float]) -> None:
    serve_login(api, {"status": "pending"}, APPROVED)

    login = start_login(base_url=api.url)

    assert (login.user_code, login.verification_url) == ("WDJB-MJHT", VERIFICATION_URL)
    assert 500 < login.seconds_left() <= 600
    assert POLL_TOKEN not in repr(login)
    assert login.wait() == "bp_live_brandnew01"
    assert sleeps == [2.0]
    assert api.calls("POST", "/cli/sessions")[0].json()["client"].startswith("blueping for Python on ")


def test_login_names_the_device_it_was_given(api: MockAPI) -> None:
    serve_login(api, APPROVED)

    start_login(base_url=api.url, client="deploy-bot")

    assert api.calls("POST", "/cli/sessions")[0].json() == {"client": "deploy-bot"}


def test_login_survives_a_network_hiccup_and_a_server_error(api: MockAPI) -> None:
    serve_login(api, DROP, api_error(503, "unavailable", "Try again."), APPROVED)

    assert start_login(base_url=api.url).wait() == "bp_live_brandnew01"
    assert len(api.calls("POST", "/cli/sessions/poll")) == 3


@pytest.mark.parametrize(
    "status, code",
    [
        ({"status": "denied"}, "login_denied"),
        ({"status": "expired"}, "login_expired"),
        ({"status": "approved"}, "login_used"),
        (api_error(404, "not_found", "No such sign-in."), "login_missing"),
    ],
)
def test_login_ends_with_a_clear_error(api: MockAPI, status: object, code: str) -> None:
    serve_login(api, {"status": "pending"}, status)

    with pytest.raises(LoginError) as caught:
        start_login(base_url=api.url).wait()

    assert caught.value.code == code


def test_login_wait_can_time_out(api: MockAPI) -> None:
    serve_login(api, {"status": "pending"})

    with pytest.raises(LoginError) as caught:
        start_login(base_url=api.url).wait(timeout=0)

    assert caught.value.code == "login_timeout"


def test_login_keeps_a_sane_pace_whatever_the_server_says(api: MockAPI, sleeps: List[float]) -> None:
    serve_login(api, {"status": "pending"}, {"status": "pending"}, APPROVED, interval=0.01)

    start_login(base_url=api.url).wait()

    assert sleeps == [1.0, 1.0]


def test_a_login_answer_without_its_fields_is_refused(api: MockAPI) -> None:
    api.on("POST", "/cli/sessions", Reply(200, {"user_code": "WDJB-MJHT"}))

    with pytest.raises(BluepingError) as caught:
        start_login(base_url=api.url)

    assert caught.value.code == "invalid_response"


# blueping login


def test_login_saves_the_key_for_the_owner_only(
    at_a_terminal: None, api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], isolated_home: Path, sleeps: List[float]
) -> None:
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    serve_login(api, {"status": "pending"}, {"status": "pending"}, APPROVED)

    assert cli.main(["login"]) == 0

    out = capsys.readouterr().out
    assert VERIFICATION_URL in out and "WDJB-MJHT" in out and "bp_live_brandnew01" not in out and "ends in ew01" in out
    assert "Open the link in a browser" in out, "no browser for a captured terminal"
    assert "The request expires in 10 minutes." in out or "The request expires in 9 minutes." in out
    assert POLL_TOKEN not in out
    assert "You're in." in out
    assert 'inbox = blueping.inboxes.create(client_id="first")' in out, "says how to get the first inbox"
    assert "npx blueping mail --follow" in out
    assert [request.path for request in api.requests if not request.path.startswith("/cli/")] == [], "nothing but the sign-in"
    path = config_file(isolated_home)
    assert json.loads(path.read_text()) == {"api_key": "bp_live_brandnew01", "base_url": api.url}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert len(api.calls("POST", "/cli/sessions/poll")) == 3
    assert sleeps == [2.0, 2.0]
    # The library and the other commands pick the saved key up.
    assert blueping.Blueping().api_key == "bp_live_brandnew01"


def test_login_does_not_save_the_production_url(
    api: MockAPI, monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    blueping._config.save_config("bp_live_brandnew01", "https://blueping.dev/")

    assert json.loads(config_file(isolated_home).read_text()) == {"api_key": "bp_live_brandnew01"}


def test_login_reports_a_denied_sign_in(
    at_a_terminal: None, api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], isolated_home: Path
) -> None:
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    serve_login(api, {"status": "pending"}, {"status": "denied"})

    assert cli.main(["login"]) == 1

    assert "denied" in capsys.readouterr().err
    assert not config_file(isolated_home).exists()


def test_the_browser_opens_only_for_a_web_link_and_a_person_at_the_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: List[str] = []

    def fake_open(url: str, new: int = 0) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(webbrowser, "open", fake_open)

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdout", Terminal())
    monkeypatch.setattr(sys, "platform", "darwin")
    for name in ("CI", "SSH_CONNECTION", "SSH_TTY", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)

    assert cli._open_in_browser(VERIFICATION_URL) is True
    assert cli._open_in_browser("file:///Applications/Calculator.app") is False
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli._open_in_browser(VERIFICATION_URL) is False, "no display"
    monkeypatch.setenv("DISPLAY", ":0")
    assert cli._open_in_browser(VERIFICATION_URL) is True
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 51234 10.0.0.1 22")
    assert cli._open_in_browser(VERIFICATION_URL) is False
    assert opened == [VERIFICATION_URL, VERIFICATION_URL]


def test_bare_command_starts_login_without_a_key(
    at_a_terminal: None, api: MockAPI, monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    serve_login(api, APPROVED)

    assert cli.main([]) == 0

    assert config_file(isolated_home).exists()


@pytest.mark.parametrize("argv", [["login"], [], ["login", "--no-browser"]])
def test_without_a_terminal_a_sign_in_starts_and_returns(
    api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], isolated_home: Path, argv: List[str]
) -> None:
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    serve_login(api, {"status": "pending"})

    assert cli.main(argv) == 0

    captured = capsys.readouterr()
    assert VERIFICATION_URL in captured.out and "WDJB-MJHT" in captured.out and "blueping login --check" in captured.out
    assert POLL_TOKEN not in captured.out + captured.err
    assert not api.calls("POST", "/cli/sessions/poll"), "it doesn't wait"
    assert json.loads((isolated_home / ".config" / "blueping" / "login.json").read_text())["poll_token"] == POLL_TOKEN


@pytest.mark.parametrize("argv", [["login", "--json"], ["--json"]])
def test_login_json_answers_json_and_returns_even_at_a_terminal(
    at_a_terminal: None, api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: List[str]
) -> None:
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    serve_login(api, {"status": "pending"})

    assert cli.main(argv) == 0

    assert json.loads(capsys.readouterr().out)["user_code"] == "WDJB-MJHT"
    assert not api.calls("POST", "/cli/sessions/poll")


def test_a_plain_login_from_a_pipe_never_opens_a_browser_and_start_still_does(api: MockAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    serve_login(api, {"status": "pending"})
    opened: List[str] = []
    monkeypatch.setattr(cli, "_open_in_browser", lambda url, attended=True: opened.append(url) or True)

    assert cli.main(["login"]) == 0
    assert cli.main(["login", "--json"]) == 0
    assert opened == []
    assert cli.main(["login", "--start"]) == 0
    assert opened == [VERIFICATION_URL]


def test_logout_deletes_the_saved_key(isolated_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    blueping._config.save_config(SAVED_KEY)

    assert cli.main(["logout"]) == 0
    assert not config_file(isolated_home).exists()
    assert cli.main(["logout"]) == 0
    out = capsys.readouterr().out
    assert "Deleted the API key saved in ~/.config/blueping/config.json." in out
    assert "no saved API key" in out


def test_logout_as_json(isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    blueping._config.save_config(SAVED_KEY)
    monkeypatch.setenv("BLUEPING_API_KEY", KEY)

    assert cli.main(["logout", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"removed": True, "path": "~/.config/blueping/config.json", "env_key_set": True}
    assert cli.main(["logout", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is False


@pytest.mark.parametrize("argv", [["whoami"], ["limits"], ["upgrade"], ["limits", "--json"]])
def test_commands_without_a_key_say_how_to_get_one(capsys: pytest.CaptureFixture[str], argv: List[str]) -> None:
    assert cli.main(argv) == 1

    captured = capsys.readouterr()
    assert "blueping login" in captured.err
    assert "`blueping login --start`" in captured.err, "with no terminal, the command that returns"
    assert captured.out == ""


def test_a_saved_key_is_read_from_xdg_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "elsewhere"))
    blueping._config.save_config("bp_live_saved0001")

    assert (tmp_path / "elsewhere" / "blueping" / "config.json").exists()
    assert blueping.Blueping().api_key == "bp_live_saved0001"


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["--version"])

    assert exited.value.code == 0
    assert capsys.readouterr().out.strip() == f"blueping {blueping.__version__}"


# The commands and the help


def test_the_cli_has_five_commands_and_no_other() -> None:
    [commands] = [action for action in cli._parser()._actions if isinstance(action, argparse._SubParsersAction)]

    assert sorted(commands.choices) == ["limits", "login", "logout", "upgrade", "whoami"]


def test_an_unknown_command_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["link"])

    assert exited.value.code == 2


def test_help_lists_the_commands_and_where_the_rest_is(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["--help"])

    assert exited.value.code == 0
    out = capsys.readouterr().out
    for command in ("login", "whoami", "limits", "upgrade", "logout"):
        assert re.search(rf"^ +{command} ", out, re.MULTILINE), command
    assert "npx blueping" in out and "BLUEPING_API_KEY" in out


@pytest.mark.parametrize("argv", [["--help"], ["login", "--help"], ["whoami", "--help"], ["limits", "--help"], ["upgrade", "--help"], ["logout", "--help"]])
def test_help_reads_plainly(capsys: pytest.CaptureFixture[str], argv: List[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)

    assert exited.value.code == 0
    assert not re.search("[\u2013\u2014!]", capsys.readouterr().out), "no long dash, no exclamation mark"


# blueping, once a key is here


def test_bare_command_says_where_the_agent_stands_once_logged_in(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main([]) == 0

    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[:2] == ["Free, claimed by owner@example.com. 2 inboxes, 85 of 100 sends today.", "API key bp_live_...0001 from BLUEPING_API_KEY."]
    for command in ("blueping limits", "blueping upgrade", "blueping whoami", "npx blueping mail --follow"):
        assert any(line.startswith(f"  {command} ") for line in lines), command
    assert captured.err == "85 of 100 sends today.\n", "the warnings, on stderr"
    assert [request.path for request in api.requests] == ["/v1/me/limits"]
    never_the_key(captured.out + captured.err, KEY)


def test_bare_command_with_no_inbox_yet_says_how_to_make_one(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api, {**LIMITS, "claim": UNCLAIMED, "usage": {**LIMITS["usage"], "inboxes": 0, "sends_today": 0}, "warnings": []})

    assert cli.main([]) == 0

    captured = capsys.readouterr()
    assert captured.out.startswith("Free, unclaimed. No inbox yet, 0 of 100 sends today.\n")
    assert "npx blueping inbox create" in captured.out
    assert captured.err == ""


def test_bare_command_as_json(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "plan": "free",
        "claim": "claimed",
        "inboxes": 2,
        "usage": LIMITS["usage"],
        "warnings": LIMITS["warnings"],
        "key": {"last4": "0001", "source": "env"},
    }


# blueping whoami


def test_whoami_says_which_agent_and_which_key_never_the_key_itself(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["whoami"]) == 0

    assert capsys.readouterr().out == (
        "Agent      Acme Bot (acct_1)\n"
        "Signed in  dev@example.com\n"
        "Plan       Free, claimed by owner@example.com\n"
        "Inboxes    2\n"
        "Today      85 of 100 sends\n"
        "API key    bp_live_...0001 from BLUEPING_API_KEY\n"
        f"Server     {api.url}\n"
    )
    assert api.calls("GET", "/v1/me/limits")[0].headers["Authorization"] == f"Bearer {KEY}"


def test_whoami_names_the_file_a_saved_key_comes_from(api: MockAPI, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api, {**LIMITS, "plan": "developer", "plan_name": "Developer", "plan_period": "year"})
    blueping._config.save_config(SAVED_KEY, api.url)

    assert cli.main(["whoami"]) == 0

    out = capsys.readouterr().out
    assert "Plan       Developer, billed yearly, claimed by owner@example.com\n" in out
    assert "API key    bp_live_...0002 from ~/.config/blueping/config.json\n" in out
    assert f"Server     {api.url}\n" in out
    never_the_key(out, SAVED_KEY)


def test_whoami_still_answers_when_the_account_cannot_be_read(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)
    api.on("GET", "/v1/me", api_error(503, "unavailable", "Try again."))

    assert cli.main(["whoami"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("Agent      unknown\nPlan       Free, claimed by owner@example.com\n")
    assert "Signed in" not in out


def test_whoami_as_json(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["whoami", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "account_id": "acct_1",
        "name": "Acme Bot",
        "plan": "free",
        "claim": "claimed",
        "inboxes": 2,
        "sends_today": 85,
        "key": {"last4": "0001", "source": "env"},
        "base_url": api.url,
    }


# blueping limits


def test_limits_shows_the_plan_the_claim_today_the_month_and_the_warnings(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["limits"]) == 0

    day, month = cli._local_time("2026-11-23T00:00:00.000Z"), cli._local_time("2026-12-01T00:00:00.000Z")
    assert capsys.readouterr().out == (
        "Plan      Free, claimed by owner@example.com\n"
        "Inboxes   2 of 3\n"
        f"Today     85 of 100 sends, resets {day}\n"
        f"Month     1,200 of 3,000 sends, resets {month}\n"
        "Storage   12 MB of 3 GB\n"
        "Sending   goes out now\n"
        "Warning   85 of 100 sends today. Sends past it wait in the queue.\n"
    )


def test_limits_on_a_paid_plan_with_sends_waiting(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    scale = {
        **LIMITS,
        "plan": "scale",
        "plan_name": "Scale",
        "plan_period": "month",
        "limits": {**LIMITS["limits"], "inboxes": None, "sends_per_day": 30000, "sends_per_month": 300000, "storage_bytes": 500 * 1024**3},
        "usage": {**LIMITS["usage"], "sends_today": 30000, "sends_this_month": 120000, "storage_bytes": 1536 * 1024**2, "queued": 3, "queue_next_at": "2026-11-23T00:00:00.000Z"},
        "warnings": [],
        "sending": {"allowed": False, "reason": "daily_limit_reached", "queues": True},
    }
    serve_the_agent(api, scale)

    assert cli.main(["limits"]) == 0

    out = capsys.readouterr().out
    assert "Plan      Scale, billed monthly, claimed by owner@example.com\n" in out
    assert "Inboxes   2\n" in out
    assert "Today     30,000 of 30,000 sends, resets " in out
    assert "Month     120,000 of 300,000 sends, resets " in out
    assert "Storage   1.5 GB of 500 GB\n" in out
    assert f"Queue     3 waiting, the next at {cli._local_time('2026-11-23T00:00:00.000Z')}\n" in out
    assert "Sending   waits in the queue (daily_limit_reached)\n" in out
    assert "Warning" not in out


def test_limits_before_the_claim_says_who_the_agent_writes_to(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    unclaimed = {
        **LIMITS,
        "claim": UNCLAIMED,
        "limits": {**LIMITS["limits"], "replies_only": True},
        "warnings": [],
        "sending": {"allowed": False, "reason": "suspended"},
    }
    serve_the_agent(api, unclaimed)

    assert cli.main(["limits"]) == 0

    out = capsys.readouterr().out
    assert "Plan      Free, unclaimed\n" in out
    assert "Sending   refused (suspended)\n" in out
    assert "Writes to people who wrote first, echo@blueping.dev and the confirmed owner, until a person claims the agent\n" in out


def test_limits_as_json_is_the_api_answer(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["limits", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == LIMITS


# blueping upgrade


def test_upgrade_asks_for_the_owners_payment_page_and_says_nothing_is_bought(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["upgrade", "--plan", "startup", "--period", "year"]) == 0

    assert api.calls("POST", "/v1/me/mail-plan")[0].json() == {"plan": "startup", "period": "year"}
    until = cli._local_time("2026-11-23T10:00:00.000Z")
    assert capsys.readouterr().out == (
        "Startup, $790 a year: 500 inboxes, 7,500 sends a day and 75,000 a month, 100 GB of storage, and no footer.\n"
        f"Payment page for your owner, open until {until}:\n"
        "\n"
        "  https://checkout.stripe.com/c/pay/cs_test_1\n"
        "\n"
        f"{OWNER_LINE}\n"
    )
    assert cli.main(["upgrade"]) == 0
    assert api.calls("POST", "/v1/me/mail-plan")[1].json() == {"plan": "developer", "period": "month"}, "Developer by the month when not told"
    assert cli.main(["upgrade", "--plan", "Scale", "--period", "YEAR"]) == 0
    assert api.calls("POST", "/v1/me/mail-plan")[2].json() == {"plan": "scale", "period": "year"}


def test_upgrade_without_an_expiry_says_none(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)
    api.on("POST", "/v1/me/mail-plan", Reply(200, {**PAGE, "expires_at": None}))

    assert cli.main(["upgrade"]) == 0

    out = capsys.readouterr().out
    assert "Payment page for your owner:\n" in out and "None" not in out


def test_upgrade_as_json_is_the_api_answer(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)

    assert cli.main(["upgrade", "--json", "--plan", "startup", "--period", "year"]) == 0

    assert json.loads(capsys.readouterr().out) == PAGE


def test_upgrade_before_the_claim_says_to_claim_the_agent_first(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    refusal = api_error(
        403,
        "claim_required",
        "Only a claimed agent can move to a paid plan: its owner pays.",
        next_action="Ask your owner to claim the agent first (POST /v1/signup/owner).",
    )
    api.on("POST", "/v1/me/mail-plan", refusal)

    assert cli.main(["upgrade"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Error: Only a claimed agent can move to a paid plan: its owner pays. (claim_required)\n"
        "Ask your owner to claim the agent first (POST /v1/signup/owner).\n"
        "Claim the agent first: npx blueping claim <owner_email>\n"
    )


@pytest.mark.parametrize("argv", [["upgrade", "--plan", "gold"], ["upgrade", "--period", "week"]])
def test_upgrade_refuses_an_unknown_plan_or_period_before_calling_the_api(
    api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str], argv: List[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)

    assert exited.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
    assert not api.requests


# Errors


def test_an_error_names_its_code(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    api.on("GET", "/v1/me/limits", api_error(403, "account_suspended", "Write to hello@blueping.dev."))

    assert cli.main(["whoami"]) == 1

    assert "Write to hello@blueping.dev. (account_suspended)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra, line, not_line",
    [
        (
            {"owner_message": "Your agent has its 3 Free inboxes. Developer gives 50 for $19 a month: https://blueping.dev/dashboard?agent=acct_1#plan/developer"},
            "For your owner: Your agent has its 3 Free inboxes. Developer gives 50 for $19 a month: https://blueping.dev/dashboard?agent=acct_1#plan/developer",
            "Where your owner lifts it",
        ),
        ({}, "Where your owner lifts it: https://blueping.dev/dashboard?agent=acct_1#plan/developer", "For your owner"),
    ],
    ids=["owner_message", "upgrade_url"],
)
def test_a_limit_the_owner_can_lift_gives_the_line_for_the_owner(
    api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str], extra: Dict[str, str], line: str, not_line: str
) -> None:
    refusal = api_error(
        429,
        "inbox_limit_reached",
        "This agent has its 3 inboxes, the most on Free.",
        next_action="Reuse an inbox: one serves many tasks.",
        upgrade_url="https://blueping.dev/dashboard?agent=acct_1#plan/developer",
        **extra,
    )
    api.on("GET", "/v1/me/limits", refusal)

    assert cli.main(["limits"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: This agent has its 3 inboxes, the most on Free. (inbox_limit_reached)\n" in captured.err
    assert "Reuse an inbox: one serves many tasks.\n" in captured.err
    assert f"{line}\n" in captured.err
    assert not_line not in captured.err


def test_a_reset_time_is_said_in_local_time(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    api.on("GET", "/v1/me/limits", api_error(429, "rate_limited", "Too many requests.", resets_at="2026-11-23T00:00:00.000Z"))

    assert cli.main(["limits"]) == 1

    assert f"Resets at {cli._local_time('2026-11-23T00:00:00.000Z')}.\n" in capsys.readouterr().err


def test_a_refused_key_says_how_to_get_a_new_one(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    api.on("GET", "/v1/me/limits", api_error(401, "unauthorized", "Send your API key as Authorization: Bearer bp_live_...", next_action="Check the key."))

    assert cli.main(["limits"]) == 1

    err = capsys.readouterr().err
    assert "(unauthorized)" in err and "run `blueping login --start` to get a new one" in err
    assert "Check the key." not in err


def test_text_from_the_network_cannot_drive_the_terminal(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)
    api.on("GET", "/v1/me", Reply(200, {**AGENT, "name": "Acme\x1b]0;owned\x07 Bot"}))

    assert cli.main(["whoami"]) == 0

    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "Agent      Acme\ufffd]0;owned\ufffd Bot (acct_1)\n" in out


# --json everywhere, and never the key


@pytest.mark.parametrize("argv", [["--json"], ["whoami", "--json"], ["limits", "--json"], ["upgrade", "--json"], ["logout", "--json"], ["--json", "limits"]])
def test_every_command_answers_json(api: MockAPI, logged_in: None, capsys: pytest.CaptureFixture[str], argv: List[str]) -> None:
    serve_the_agent(api)

    assert cli.main(argv) == 0

    captured = capsys.readouterr()
    assert isinstance(json.loads(captured.out), dict)
    assert captured.err == ""


def test_no_output_ever_holds_the_key(api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    serve_the_agent(api)
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    commands = [[], ["--json"], ["whoami"], ["whoami", "--json"], ["limits"], ["limits", "--json"], ["upgrade"], ["upgrade", "--json"]]

    def printed() -> str:
        captured = capsys.readouterr()
        return captured.out + captured.err

    monkeypatch.setenv("BLUEPING_API_KEY", KEY)
    for argv in commands:
        assert cli.main(argv) == 0, argv
        never_the_key(printed(), KEY)
    monkeypatch.delenv("BLUEPING_API_KEY")
    blueping._config.save_config(SAVED_KEY, api.url)
    for argv in commands:
        assert cli.main(argv) == 0, argv
        never_the_key(printed(), SAVED_KEY)
    # Nor when Blueping refuses the key, nor on the way out.
    api.on("GET", "/v1/me/limits", api_error(401, "unauthorized", "Send your API key as Authorization: Bearer bp_live_..."))
    for argv in ([], ["whoami"], ["limits", "--json"]):
        assert cli.main(argv) == 1, argv
        never_the_key(printed(), SAVED_KEY)
    for argv in (["logout"], ["logout", "--json"]):
        assert cli.main(argv) == 0, argv
        never_the_key(printed(), SAVED_KEY)


def run_the_command(*arguments: str, env: Dict[str, str]) -> "subprocess.Popen[str]":
    """The real CLI as its own process, with stdin left open as an agent's shell may leave it."""
    source = str(Path(blueping.__file__).parent.parent)
    return subprocess.Popen(
        [sys.executable, "-m", "blueping", *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": env.pop("HOME"), "PYTHONPATH": source, "PYTHONDONTWRITEBYTECODE": "1", "CI": "1", **env},
    )


def test_the_command_runs_as_its_own_process_and_never_prints_the_key(api: MockAPI, tmp_path: Path) -> None:
    serve_the_agent(api)
    process = run_the_command("whoami", env={"HOME": str(tmp_path), "BLUEPING_API_KEY": KEY, "BLUEPING_BASE_URL": api.url})
    try:
        output, errors = process.communicate(timeout=20)
    finally:
        process.kill()
    assert process.returncode == 0, errors
    assert "API key    bp_live_...0001 from BLUEPING_API_KEY\n" in output
    never_the_key(output + errors, KEY)


# Sign-in for agents: --start returns at once, --check says where it stands


def test_login_start_prints_the_link_and_keeps_the_token_private(
    api: MockAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    serve_login(api, {"status": "pending"})
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    assert cli.main(["login", "--start", "--no-browser"]) == 0
    captured = capsys.readouterr()
    assert VERIFICATION_URL in captured.out and "WDJB-MJHT" in captured.out
    assert "blueping login --check" in captured.out
    assert POLL_TOKEN not in captured.out + captured.err
    assert not api.calls("POST", "/cli/sessions/poll"), "it doesn't wait"
    state = tmp_path / ".config" / "blueping" / "login.json"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert json.loads(state.read_text())["poll_token"] == POLL_TOKEN


def test_login_check_says_pending_then_approved_and_never_prints_the_key(
    api: MockAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sleeps: List[float]
) -> None:
    serve_login(api, {"status": "pending"}, APPROVED)
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    monkeypatch.setattr(cli, "CHECK_WAIT", 0.0)
    assert cli.main(["login", "--start", "--no-browser"]) == 0
    capsys.readouterr()
    assert cli.main(["login", "--check"]) == 0
    assert capsys.readouterr().out.strip() == "pending"
    assert cli.main(["login", "--check", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "approved"}
    assert APPROVED["api_key"] not in captured.out + captured.err
    assert json.loads(config_file(tmp_path).read_text())["api_key"] == APPROVED["api_key"]
    assert not (tmp_path / ".config" / "blueping" / "login.json").exists()


def test_login_check_with_nothing_started(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["login", "--check"]) == 1
    assert "No sign-in is waiting" in capsys.readouterr().err


def test_login_check_says_denied(
    api: MockAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sleeps: List[float]
) -> None:
    serve_login(api, {"status": "denied"})
    monkeypatch.setenv("BLUEPING_BASE_URL", api.url)
    assert cli.main(["login", "--start", "--no-browser"]) == 0
    capsys.readouterr()
    assert cli.main(["login", "--check"]) == 1
    assert capsys.readouterr().out.strip() == "denied"
